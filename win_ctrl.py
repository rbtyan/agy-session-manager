"""Native Windows session backend for AGY Session Manager.

Manages AGY sessions in Windows Terminal tabs/split panes (when running in
Windows Terminal or when `AGYM_WIN_TERMINAL=wt`) or dedicated Windows console
windows (with Win32 HWND focus switching and side-by-side tiling).

Inside each managed session, a lightweight Win32 ConPTY proxy (`CreatePseudoConsole`)
forwards I/O transparently while intercepting:
  - `Alt+←` -> instant return to the AGY Session Manager tab/window
  - `←` on an empty `agy` prompt box -> return to the AGY Session Manager
    (passes `←` straight through to `agy` whenever the input box has text).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

WIN_SESSIONS_DIR = Path.home() / ".cache" / "agy-session-manager" / "win_sessions"
MANAGER_STATE_PATH = Path.home() / ".cache" / "agy-session-manager" / "win_manager.json"
MANAGER_TAB_TITLE = "AGY Session Manager"
APP_DIR = Path(__file__).resolve().parent
CLI_ENTRY = APP_DIR / "agym_cli.py"
START_GRACE_SEC = 10.0

LEFT_KEY_SEQS = frozenset({b"\x1b[D", b"\x1bOD", b"\x1b[1;1D"})
ALT_LEFT_KEY_SEQS = frozenset({b"\x1b[1;3D", b"\x1b\x1b[D", b"\x1b\x1bOD"})
_WIN32_INPUT_RE = re.compile(rb"\x1b\[(\d+);(\d+);(\d+);(\d+);(\d+);(\d+)_")
_SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")
_pending_attach_wid: Optional[str] = None


def classify_nav_key(chunk: bytes) -> Optional[str]:
    """Identify Left Arrow or Alt+Left across standard VT and Windows Win32-Input-Mode (?9001h).

    Returns 'alt_left', 'left', or None.
    """
    if not chunk:
        return None
    if chunk in ALT_LEFT_KEY_SEQS:
        return "alt_left"
    if chunk in LEFT_KEY_SEQS:
        return "left"

    # When agy.exe enables Win32-Input-Mode (\x1b[?9001h), keys arrive as
    # \x1b[Vk;Sc;Uc;Kd;Cs;Rc_ records (either real VK_LEFT=37 or VT char records Vk=0).
    matches = list(_WIN32_INPUT_RE.finditer(chunk))
    if not matches:
        return None
    if sum(m.end() - m.start() for m in matches) != len(chunk):
        return None

    vt_chars = bytearray()
    for m in matches:
        vk, _sc, uc, kd, cs, _rc = (int(m.group(i)) for i in range(1, 7))
        if kd != 1:
            continue
        if vk == 37:  # VK_LEFT
            alt = bool(cs & 0x0003)  # RIGHT_ALT_PRESSED (0x1) | LEFT_ALT_PRESSED (0x2)
            ctrl = bool(cs & 0x000C)  # RIGHT_CTRL_PRESSED (0x4) | LEFT_CTRL_PRESSED (0x8)
            shift = bool(cs & 0x0010)  # SHIFT_PRESSED (0x10)
            if alt and not ctrl and not shift:
                return "alt_left"
            if not alt and not ctrl and not shift:
                return "left"
            return None
        if vk == 0 and 0 < uc < 128:
            vt_chars.append(uc)

    if vt_chars:
        recon = bytes(vt_chars)
        if recon in ALT_LEFT_KEY_SEQS:
            return "alt_left"
        if recon in LEFT_KEY_SEQS:
            return "left"
    return None


def pop_pending_attach() -> Optional[str]:
    global _pending_attach_wid
    wid = _pending_attach_wid
    _pending_attach_wid = None
    return wid


def set_pending_attach(window_id: str) -> None:
    global _pending_attach_wid
    _pending_attach_wid = window_id


def _find_wt_exe() -> Optional[str]:
    found = shutil.which("wt") or shutil.which("wt.exe")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        cand = Path(local_app) / "Microsoft" / "WindowsApps" / "wt.exe"
        if cand.is_file():
            return str(cand)
    return None


def _find_agy_exe() -> str:
    found = shutil.which("agy") or shutil.which("agy.exe")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        cand = Path(local_app) / "agy" / "bin" / "agy.exe"
        if cand.is_file():
            return str(cand)
    return "agy"


def detect_terminal_mode() -> str:
    """Return 'inline' (same-terminal persistent ConPTY daemon), 'wt', or 'console'."""
    override = (os.environ.get("AGYM_WIN_TERMINAL") or "").strip().lower()
    if override == "console":
        return "console"
    if override == "wt":
        return "wt" if _find_wt_exe() else "inline"
    return "inline"


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        # Access denied still means the process exists
        return ctypes.get_last_error() == 5
    try:
        code = ctypes.c_uint32(0)
        if kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)):
            return int(code.value) == STILL_ACTIVE
        return False
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


def _kill_pid_tree(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 15)
            return True
        except OSError:
            return False
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=creationflags,
            check=False,
        )
        if res.returncode == 0 or not _is_pid_alive(pid):
            return True
    except (OSError, subprocess.TimeoutExpired):
        pass
    PROCESS_TERMINATE = 0x0001
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
    if not handle:
        return not _is_pid_alive(pid)
    try:
        return bool(kernel32.TerminateProcess(ctypes.c_void_p(handle), 1))
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


def _get_window_class(hwnd: int) -> str:
    if sys.platform != "win32" or hwnd <= 0:
        return ""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        buf = ctypes.create_unicode_buffer(256)
        n = user32.GetClassNameW(wintypes.HWND(hwnd), buf, 256)
        return buf.value[:n] if n > 0 else ""
    except Exception:
        return ""


def _focus_hwnd(hwnd: int) -> bool:
    """Bring `hwnd` to the foreground reliably across processes on Windows."""
    if sys.platform != "win32" or hwnd <= 0:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        target = wintypes.HWND(hwnd)
        if not user32.IsWindow(target):
            return False
        SW_RESTORE = 9
        if user32.IsIconic(target):
            user32.ShowWindow(target, SW_RESTORE)

        if user32.SetForegroundWindow(target):
            return True

        fg = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        tgt_tid = user32.GetWindowThreadProcessId(target, None)
        attached_fg = bool(fg_tid and fg_tid != cur_tid and user32.AttachThreadInput(cur_tid, fg_tid, True))
        attached_tgt = bool(tgt_tid and tgt_tid != cur_tid and user32.AttachThreadInput(cur_tid, tgt_tid, True))
        try:
            user32.BringWindowToTop(target)
            ok = bool(user32.SetForegroundWindow(target))
        finally:
            if attached_tgt:
                user32.AttachThreadInput(cur_tid, tgt_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        return ok
    except Exception:
        return False


def _select_wt_tab_by_title(wt_hwnd: int, title_query: str) -> bool:
    """Select a Windows Terminal tab whose title contains `title_query` via Win32 UI Automation."""
    if sys.platform != "win32" or not wt_hwnd or not title_query:
        return False

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class VARIANT(ctypes.Structure):
        _fields_ = [
            ("vt", wintypes.WORD),
            ("w1", wintypes.WORD),
            ("w2", wintypes.WORD),
            ("w3", wintypes.WORD),
            ("lVal", ctypes.c_longlong),
            ("pad", ctypes.c_longlong),
        ]

    def _guid(s: str) -> GUID:
        h = s.strip("{}").replace("-", "")
        return GUID(
            int(h[0:8], 16),
            int(h[8:12], 16),
            int(h[12:16], 16),
            (ctypes.c_ubyte * 8)(*[int(h[16 + i * 2 : 18 + i * 2], 16) for i in range(8)]),
        )

    def _vt(ptr: ctypes.c_void_p, slot: int) -> int:
        return ctypes.cast(ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))[slot]

    def _release(ptr: ctypes.c_void_p) -> None:
        if ptr and ptr.value:
            try:
                fn = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(_vt(ptr, 2))
                fn(ptr)
            except Exception:
                pass

    ole32 = ctypes.WinDLL("ole32")
    oleaut32 = ctypes.WinDLL("oleaut32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long
    oleaut32.SysFreeString.argtypes = [ctypes.c_wchar_p]

    co_hr = ole32.CoInitializeEx(None, 0x0)  # COINIT_MULTITHREADED
    co_inited = co_hr in (0, 1)  # S_OK or S_FALSE
    uia = ctypes.c_void_p()
    wt_el = ctypes.c_void_p()
    cond = ctypes.c_void_p()
    arr = ctypes.c_void_p()
    try:
        clsid = _guid("{FF48DBA4-60EF-4201-AA87-54103EEF594E}")
        iid = _guid("{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}")
        if ole32.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid), ctypes.byref(uia)) != 0:
            return False
        if not uia.value:
            return False

        elem_from_hwnd = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p)
        )(_vt(uia, 6))
        if elem_from_hwnd(uia, wintypes.HWND(wt_hwnd), ctypes.byref(wt_el)) != 0 or not wt_el.value:
            return False

        create_prop_cond = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_int, VARIANT, ctypes.POINTER(ctypes.c_void_p)
        )(_vt(uia, 23))
        var_tab = VARIANT(vt=3, lVal=50019)  # VT_I4, UIA_TabItemControlTypeId
        if create_prop_cond(uia, 30003, var_tab, ctypes.byref(cond)) != 0 or not cond.value:
            return False

        find_all = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
        )(_vt(wt_el, 6))
        if find_all(wt_el, 4, cond, ctypes.byref(arr)) != 0 or not arr.value:
            return False

        get_len = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(_vt(arr, 3))
        get_el = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
        )(_vt(arr, 4))
        count = ctypes.c_int(0)
        if get_len(arr, ctypes.byref(count)) != 0 or count.value <= 0:
            return False

        needle = title_query.lower()
        for idx in range(count.value):
            el = ctypes.c_void_p()
            if get_el(arr, idx, ctypes.byref(el)) != 0 or not el.value:
                continue
            try:
                get_name = ctypes.WINFUNCTYPE(
                    ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)
                )(_vt(el, 23))
                bstr = ctypes.c_wchar_p()
                if get_name(el, ctypes.byref(bstr)) != 0:
                    continue
                try:
                    tab_name = bstr.value or ""
                finally:
                    if bstr.value is not None:
                        oleaut32.SysFreeString(bstr)
                if needle not in tab_name.lower():
                    continue

                get_pat = ctypes.WINFUNCTYPE(
                    ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
                )(_vt(el, 16))
                # Try SelectionItemPattern (10010) -> Select() (slot 3)
                pat = ctypes.c_void_p()
                if get_pat(el, 10010, ctypes.byref(pat)) == 0 and pat.value:
                    try:
                        sel_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(_vt(pat, 3))
                        if sel_fn(pat) == 0:
                            return True
                    finally:
                        _release(pat)
                # Fallback: InvokePattern (10000) -> Invoke() (slot 3)
                pat2 = ctypes.c_void_p()
                if get_pat(el, 10000, ctypes.byref(pat2)) == 0 and pat2.value:
                    try:
                        inv_fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(_vt(pat2, 3))
                        if inv_fn(pat2) == 0:
                            return True
                    finally:
                        _release(pat2)
                # Last resort for exact index found via UIA: wt -w 0 focus-tab -t <idx>
                wt_exe = _find_wt_exe()
                if wt_exe:
                    subprocess.Popen(
                        [wt_exe, "-w", "0", "focus-tab", "-t", str(idx)],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    return True
            finally:
                _release(el)
        return False
    except Exception:
        return False
    finally:
        _release(arr)
        _release(cond)
        _release(wt_el)
        _release(uia)
        if co_inited:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass


def register_manager_window(tab_title: str = MANAGER_TAB_TITLE) -> None:
    """Record the Session Manager's HWND / terminal mode so sessions can jump back to it."""
    if sys.platform != "win32" or detect_terminal_mode() == "inline":
        return
    hwnd = 0
    cls_name = ""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32.SetConsoleTitleW(tab_title)
        kernel32.GetConsoleWindow.restype = wintypes.HWND
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
        user32.AllowSetForegroundWindow(0xFFFFFFFF)  # ASFW_ANY

        con_hwnd = int(kernel32.GetConsoleWindow() or 0)
        if con_hwnd and user32.IsWindowVisible(wintypes.HWND(con_hwnd)):
            hwnd = con_hwnd
        else:
            hwnd = int(user32.GetForegroundWindow() or 0)
        cls_name = _get_window_class(hwnd)
    except Exception:
        pass

    payload = {
        "pid": os.getpid(),
        "hwnd": hwnd,
        "class_name": cls_name,
        "tab_title": tab_title,
        "wt_session": os.environ.get("WT_SESSION", ""),
        "mode": detect_terminal_mode(),
        "updated_at": time.time(),
    }
    try:
        _write_state(MANAGER_STATE_PATH, payload)
    except OSError:
        pass


def focus_manager() -> bool:
    """Switch focus back to the running AGY Session Manager window or Windows Terminal tab."""
    if sys.platform != "win32":
        return False
    mgr = _read_state(MANAGER_STATE_PATH) or {}
    mode = str(mgr.get("mode") or detect_terminal_mode())
    tab_title = str(mgr.get("tab_title") or MANAGER_TAB_TITLE)
    mgr_hwnd = int(mgr.get("hwnd") or 0)

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND

    if mode == "wt" or os.environ.get("WT_SESSION"):
        fg_hwnd = int(user32.GetForegroundWindow() or 0)
        wt_hwnd = fg_hwnd if _get_window_class(fg_hwnd) == "CASCADIA_HOSTING_WINDOW_CLASS" else 0
        if not wt_hwnd and mgr_hwnd and _get_window_class(mgr_hwnd) == "CASCADIA_HOSTING_WINDOW_CLASS":
            wt_hwnd = mgr_hwnd
        if not wt_hwnd:
            wt_hwnd = int(user32.FindWindowW("CASCADIA_HOSTING_WINDOW_CLASS", None) or 0)
        if wt_hwnd:
            _focus_hwnd(wt_hwnd)
            if _select_wt_tab_by_title(wt_hwnd, tab_title):
                return True
        wt_exe = _find_wt_exe()
        if wt_exe:
            try:
                subprocess.Popen(
                    [wt_exe, "-w", "0", "focus-tab", "-t", "0"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
            except OSError:
                pass

    if mgr_hwnd > 0:
        return _focus_hwnd(mgr_hwnd)
    return False


def _tile_two_hwnds(hwnd_a: int, hwnd_b: int) -> None:
    """Place two console windows side-by-side on the primary monitor work area."""
    if sys.platform != "win32" or hwnd_a <= 0 or hwnd_b <= 0:
        return

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        SPI_GETWORKAREA = 0x0030
        rect = RECT()
        if not user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
            return
        w = max(400, (rect.right - rect.left) // 2)
        h = max(300, rect.bottom - rect.top)
        SW_RESTORE = 9
        for idx, hwnd in enumerate((hwnd_a, hwnd_b)):
            ch = ctypes.c_void_p(hwnd)
            if not user32.IsWindow(ch):
                continue
            if user32.IsIconic(ch):
                user32.ShowWindow(ch, SW_RESTORE)
            user32.MoveWindow(ch, rect.left + idx * w, rect.top, w, h, True)
        user32.SetForegroundWindow(ctypes.c_void_p(hwnd_a))
    except Exception:
        pass


def _state_path(window_id: str) -> Path:
    return WIN_SESSIONS_DIR / f"{window_id}.json"


def _write_state(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def _read_state(path: Path) -> Optional[dict]:
    try:
        with path.open("r", encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _split_extra_args(extra_args: str) -> list[str]:
    if not extra_args.strip():
        return []
    try:
        raw_tokens = shlex.split(extra_args, posix=(os.name != "nt"))
    except ValueError:
        raw_tokens = extra_args.strip().split()
    if os.name != "nt":
        return raw_tokens
    cleaned: list[str] = []
    for tok in raw_tokens:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
            cleaned.append(tok[1:-1])
        else:
            cleaned.append(tok)
    return cleaned


def _safe_wt_title(title: str) -> str:
    clean = " ".join((title or "AGY").replace(";", " ").split())
    return f"agym: {clean[:48]}" if clean else "agym"


def list_session_windows() -> list[dict]:
    """Return active managed Windows session dicts, pruning exited ones."""
    if detect_terminal_mode() == "inline":
        import win_daemon

        return win_daemon.daemon_list()

    if not WIN_SESSIONS_DIR.is_dir():
        return []
    now = time.time()
    active: list[dict] = []
    for p in sorted(WIN_SESSIONS_DIR.glob("*.json")):
        st = _read_state(p)
        if not st:
            try:
                p.unlink()
            except OSError:
                pass
            continue
        pid = int(st.get("pid") or 0)
        child_pid = int(st.get("child_pid") or 0)
        created_at = float(st.get("created_at") or 0.0)
        alive = False
        if pid > 0 or child_pid > 0:
            alive = _is_pid_alive(child_pid) or _is_pid_alive(pid)
        elif (now - created_at) < START_GRACE_SEC:
            alive = True
        if not alive:
            try:
                p.unlink()
            except OSError:
                pass
            continue
        active.append(st)
    return active


def link_window(window_id: str, conversation_id: str) -> None:
    if detect_terminal_mode() == "inline":
        import win_daemon

        win_daemon.daemon_link(window_id, conversation_id)
        return
    p = _state_path(window_id)
    st = _read_state(p)
    if not st:
        return
    st["conv_id"] = conversation_id
    try:
        _write_state(p, st)
    except OSError:
        pass


def set_window_title(window_id: str, title: str) -> None:
    if detect_terminal_mode() == "inline":
        import win_daemon

        win_daemon.daemon_set_title(window_id, title)
        return
    p = _state_path(window_id)
    st = _read_state(p)
    if not st:
        return
    st["title"] = title
    try:
        _write_state(p, st)
    except OSError:
        pass


def select_window(window_id: str) -> bool:
    if detect_terminal_mode() == "inline":
        set_pending_attach(window_id)
        return True
    st = _read_state(_state_path(window_id))
    if not st:
        return False
    mode = str(st.get("mode") or "")
    hwnd = int(st.get("hwnd") or 0)
    if mode == "console" and hwnd > 0:
        return _focus_hwnd(hwnd)
    if mode == "wt":
        tab_title = str(st.get("tab_title") or _safe_wt_title(str(st.get("title") or st.get("window_name") or "")))
        mgr = _read_state(MANAGER_STATE_PATH) or {}
        wt_hwnd = int(mgr.get("hwnd") or 0)
        if not wt_hwnd or _get_window_class(wt_hwnd) != "CASCADIA_HOSTING_WINDOW_CLASS":
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
                user32.FindWindowW.restype = wintypes.HWND
                wt_hwnd = int(user32.FindWindowW("CASCADIA_HOSTING_WINDOW_CLASS", None) or 0)
            except Exception:
                wt_hwnd = 0
        if wt_hwnd and _select_wt_tab_by_title(wt_hwnd, tab_title):
            return True
    return False


def _launch_runner(
    *,
    window_name: str,
    conv_id: str,
    cwd: str,
    title: str,
    argv: list[str],
    mode: Optional[str] = None,
    window_panes: int = 1,
) -> Optional[dict]:
    target_cwd = cwd if (cwd and Path(cwd).is_dir()) else str(Path.home())
    chosen_mode = mode or detect_terminal_mode()
    wid = f"win-{uuid.uuid4().hex[:8]}"
    state_file = _state_path(wid)
    tab_title = _safe_wt_title(title)
    payload = {
        "window_id": wid,
        "window_name": window_name,
        "conv_id": conv_id,
        "cwd": target_cwd,
        "title": title,
        "tab_title": tab_title,
        "argv": argv,
        "pid": 0,
        "child_pid": 0,
        "hwnd": 0,
        "mode": chosen_mode,
        "window_panes": window_panes,
        "created_at": time.time(),
    }
    try:
        _write_state(state_file, payload)
    except OSError:
        return None

    py_exe = sys.executable
    runner_cmd = [py_exe, str(CLI_ENTRY), "__run", "--state", str(state_file)]

    if chosen_mode == "wt":
        wt_exe = _find_wt_exe()
        if wt_exe:
            wt_args = [
                wt_exe,
                "-w",
                "0",
                "new-tab",
                "-d",
                target_cwd,
                "--title",
                tab_title,
                "--suppressApplicationTitle",
                "--",
                *runner_cmd,
            ]
            try:
                subprocess.Popen(
                    wt_args,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return payload
            except OSError:
                pass
        chosen_mode = "console"
        payload["mode"] = "console"
        try:
            _write_state(state_file, payload)
        except OSError:
            pass

    creationflags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    try:
        proc = subprocess.Popen(
            runner_cmd,
            cwd=target_cwd,
            creationflags=creationflags,
        )
        payload["pid"] = proc.pid
        try:
            _write_state(state_file, payload)
        except OSError:
            pass
        return payload
    except OSError:
        try:
            state_file.unlink()
        except OSError:
            pass
        return None


def open_or_resume_session(
    conversation_id: str,
    cwd: str,
    title: str = "",
) -> bool:
    for st in list_session_windows():
        if st.get("conv_id") == conversation_id:
            if select_window(str(st["window_id"])):
                return True
            return st.get("mode") == "wt"

    short_id = conversation_id[:8]
    agy_exe = _find_agy_exe()
    argv = [agy_exe, "--conversation", conversation_id]
    if detect_terminal_mode() == "inline":
        import win_daemon

        cols, rows = win_daemon._get_console_size()
        target_cwd = cwd if (cwd and Path(cwd).is_dir()) else str(Path.home())
        win = win_daemon.daemon_spawn(
            window_name=f"s-{short_id}",
            conv_id=conversation_id,
            cwd=target_cwd,
            title=title or f"s-{short_id}",
            argv=argv,
            cols=cols,
            rows=rows,
        )
        if not win:
            return False
        set_pending_attach(str(win["window_id"]))
        return True

    res = _launch_runner(
        window_name=f"s-{short_id}",
        conv_id=conversation_id,
        cwd=cwd,
        title=title or f"s-{short_id}",
        argv=argv,
    )
    return res is not None


def spawn_new_session(cwd: str, extra_args: str = "", initial_prompt: str = "") -> bool:
    target_cwd = cwd if (cwd and Path(cwd).is_dir()) else str(Path.home())
    existing = {str(st.get("window_name") or "") for st in list_session_windows()}
    idx = 1
    while f"new-{idx}" in existing:
        idx += 1
    wname = f"new-{idx}"
    prompt = initial_prompt.strip()
    agy_exe = _find_agy_exe()
    argv: list[str] = [agy_exe]
    argv.extend(_split_extra_args(extra_args))
    if prompt:
        argv.append(f"--prompt-interactive={prompt}")
        one_line = " ".join(prompt.splitlines()).strip()
        new_title = (one_line[:39] + "…") if len(one_line) > 40 else one_line
    else:
        new_title = f"New Session ({Path(target_cwd).name})"

    if detect_terminal_mode() == "inline":
        import win_daemon

        cols, rows = win_daemon._get_console_size()
        win = win_daemon.daemon_spawn(
            window_name=wname,
            conv_id="",
            cwd=target_cwd,
            title=new_title,
            argv=argv,
            cols=cols,
            rows=rows,
        )
        if not win:
            return False
        set_pending_attach(str(win["window_id"]))
        return True

    res = _launch_runner(
        window_name=wname,
        conv_id="",
        cwd=target_cwd,
        title=new_title,
        argv=argv,
    )
    return res is not None


def open_split_view(
    sess_a: tuple[str, str, str],
    sess_b: tuple[str, str, str],
) -> bool:
    cid_a, cwd_a, title_a = sess_a
    cid_b, cwd_b, title_b = sess_b
    if not cid_a or not cid_b or cid_a == cid_b:
        return False

    existing = {str(st.get("conv_id") or ""): st for st in list_session_windows() if st.get("conv_id")}
    agy_exe = _find_agy_exe()
    wt_exe = _find_wt_exe()
    mode = detect_terminal_mode()

    if mode == "inline":
        import win_daemon

        if not wt_exe:
            return False
        cols, rows = win_daemon._get_console_size()
        half_cols = max(40, cols // 2)
        wids: list[tuple[str, str, str]] = []
        for cid, cwd, title in ((cid_a, cwd_a, title_a), (cid_b, cwd_b, title_b)):
            target_cwd = cwd if (cwd and Path(cwd).is_dir()) else str(Path.home())
            ex = existing.get(cid)
            if ex:
                wids.append((str(ex["window_id"]), target_cwd, str(ex.get("title") or title or f"s-{cid[:8]}")))
            else:
                win = win_daemon.daemon_spawn(
                    window_name=f"s-{cid[:8]}",
                    conv_id=cid,
                    cwd=target_cwd,
                    title=title or f"s-{cid[:8]}",
                    argv=[agy_exe, "--conversation", cid],
                    cols=half_cols,
                    rows=rows,
                )
                if not win:
                    return False
                wids.append((str(win["window_id"]), target_cwd, title or f"s-{cid[:8]}"))
        (wid_a, dir_a, t_a), (wid_b, dir_b, t_b) = wids
        py_exe = sys.executable
        wt_args = [
            wt_exe,
            "-w",
            "0",
            "new-tab",
            "-d",
            dir_a,
            "--title",
            _safe_wt_title(t_a),
            "--suppressApplicationTitle",
            "--",
            py_exe,
            str(CLI_ENTRY),
            "__attach",
            wid_a,
            ";",
            "split-pane",
            "-V",
            "-d",
            dir_b,
            "--title",
            _safe_wt_title(t_b),
            "--suppressApplicationTitle",
            "--",
            py_exe,
            str(CLI_ENTRY),
            "__attach",
            wid_b,
        ]
        try:
            subprocess.Popen(
                wt_args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except OSError:
            return False

    if mode == "wt" and wt_exe and cid_a not in existing and cid_b not in existing:
        dir_a = cwd_a if (cwd_a and Path(cwd_a).is_dir()) else str(Path.home())
        dir_b = cwd_b if (cwd_b and Path(cwd_b).is_dir()) else str(Path.home())
        wid_a = f"win-{uuid.uuid4().hex[:8]}"
        wid_b = f"win-{uuid.uuid4().hex[:8]}"
        path_a = _state_path(wid_a)
        path_b = _state_path(wid_b)
        now = time.time()
        tt_a = _safe_wt_title(title_a or f"s-{cid_a[:8]}")
        tt_b = _safe_wt_title(title_b or f"s-{cid_b[:8]}")
        st_a = {
            "window_id": wid_a,
            "window_name": f"s-{cid_a[:8]}",
            "conv_id": cid_a,
            "cwd": dir_a,
            "title": title_a or f"s-{cid_a[:8]}",
            "tab_title": tt_a,
            "argv": [agy_exe, "--conversation", cid_a],
            "pid": 0,
            "child_pid": 0,
            "hwnd": 0,
            "mode": "wt",
            "window_panes": 2,
            "created_at": now,
        }
        st_b = {
            "window_id": wid_b,
            "window_name": f"s-{cid_b[:8]}",
            "conv_id": cid_b,
            "cwd": dir_b,
            "title": title_b or f"s-{cid_b[:8]}",
            "tab_title": tt_b,
            "argv": [agy_exe, "--conversation", cid_b],
            "pid": 0,
            "child_pid": 0,
            "hwnd": 0,
            "mode": "wt",
            "window_panes": 2,
            "created_at": now,
        }
        try:
            _write_state(path_a, st_a)
            _write_state(path_b, st_b)
            py_exe = sys.executable
            wt_args = [
                wt_exe,
                "-w",
                "0",
                "new-tab",
                "-d",
                dir_a,
                "--title",
                tt_a,
                "--suppressApplicationTitle",
                "--",
                py_exe,
                str(CLI_ENTRY),
                "__run",
                "--state",
                str(path_a),
                ";",
                "split-pane",
                "-V",
                "-d",
                dir_b,
                "--title",
                tt_b,
                "--suppressApplicationTitle",
                "--",
                py_exe,
                str(CLI_ENTRY),
                "__run",
                "--state",
                str(path_b),
            ]
            subprocess.Popen(
                wt_args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except OSError:
            for p in (path_a, path_b):
                try:
                    p.unlink()
                except OSError:
                    pass
            return False

    wids: list[str] = []
    for cid, cwd, title in ((cid_a, cwd_a, title_a), (cid_b, cwd_b, title_b)):
        if cid in existing:
            wids.append(str(existing[cid]["window_id"]))
        else:
            launched = _launch_runner(
                window_name=f"s-{cid[:8]}",
                conv_id=cid,
                cwd=cwd,
                title=title or f"s-{cid[:8]}",
                argv=[agy_exe, "--conversation", cid],
            )
            if launched is None:
                return False
            wids.append(str(launched["window_id"]))

    if mode == "console" and len(wids) == 2:
        deadline = time.monotonic() + 2.0
        hwnd_a = hwnd_b = 0
        while time.monotonic() < deadline:
            sa = _read_state(_state_path(wids[0])) or {}
            sb = _read_state(_state_path(wids[1])) or {}
            hwnd_a = int(sa.get("hwnd") or 0)
            hwnd_b = int(sb.get("hwnd") or 0)
            if hwnd_a > 0 and hwnd_b > 0:
                break
            time.sleep(0.1)
        if hwnd_a > 0 and hwnd_b > 0:
            _tile_two_hwnds(hwnd_a, hwnd_b)
    return True


def capture_pane(window_id: str, lines: int = 35) -> str:
    if detect_terminal_mode() == "inline":
        import win_daemon

        return win_daemon.daemon_capture(window_id, lines=lines)
    return ""


def send_text_to_window(window_id: str, text: str, submit: bool = True) -> bool:
    if detect_terminal_mode() == "inline":
        import win_daemon

        return win_daemon.daemon_send_text(window_id, text, submit=submit)
    return False


def kill_window(window_id: str) -> bool:
    if detect_terminal_mode() == "inline":
        import win_daemon

        return win_daemon.daemon_kill_window(window_id)
    p = _state_path(window_id)
    st = _read_state(p)
    if not st:
        return False
    child_pid = int(st.get("child_pid") or 0)
    pid = int(st.get("pid") or 0)
    ok = False
    if child_pid > 0:
        ok = _kill_pid_tree(child_pid) or ok
    if pid > 0:
        ok = _kill_pid_tree(pid) or ok
    try:
        if p.exists():
            p.unlink()
    except OSError:
        pass
    return ok or (pid == 0 and child_pid == 0)


def kill_server() -> None:
    import win_daemon

    win_daemon.daemon_shutdown()
    if WIN_SESSIONS_DIR.is_dir():
        for p in list(WIN_SESSIONS_DIR.glob("*.json")):
            st = _read_state(p)
            if not st:
                try:
                    p.unlink()
                except OSError:
                    pass
                continue
            wid = str(st.get("window_id") or "")
            if wid:
                child_pid = int(st.get("child_pid") or 0)
                pid = int(st.get("pid") or 0)
                if child_pid > 0:
                    _kill_pid_tree(child_pid)
                if pid > 0:
                    _kill_pid_tree(pid)
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Empty-prompt detection & Win32 ConPTY proxy for `←` / `Alt+←` return
# ---------------------------------------------------------------------------

def _is_muted_sgr(params_str: str) -> bool:
    """Return True if an ANSI SGR sequence represents dimmed/muted placeholder text."""
    if not params_str:
        return False
    parts: list[int] = []
    for tok in params_str.split(";"):
        try:
            parts.append(int(tok) if tok else 0)
        except ValueError:
            return False
    i = 0
    n = len(parts)
    while i < n:
        p = parts[i]
        if p in (2, 90):  # faint/dim or bright-black (gray)
            return True
        if p == 38 and i + 2 < n and parts[i + 1] == 5:
            color_idx = parts[i + 2]
            # 8 = dark gray; 232..250 = grayscale ramp (dark to medium-light gray)
            if color_idx == 8 or 232 <= color_idx <= 250 or color_idx in (59, 60, 102, 103, 145):
                return True
            i += 3
            continue
        if p == 38 and i + 4 < n and parts[i + 1] == 2:
            r, g, b = parts[i + 2], parts[i + 3], parts[i + 4]
            if max(r, g, b) <= 175:
                return True
            i += 5
            continue
        i += 1
    return False


_AGY_PLACEHOLDER_RE = re.compile(
    r"(?:"
    r"\(shift\+tab to cycle\)"
    r"|^(?:auto|accept[- ]edits|plan|review|chat)\s+mode:"
    r"|^(?:ask anything|type (?:a |your )?message|enter a prompt|send a message)"
    r")",
    re.IGNORECASE,
)


def is_empty_prompt_lines(
    cx: int,
    cy: int,
    above: str,
    plain: str,
    below: str,
    recent_ansi: str = "",
    col2_attr: Optional[int] = None,
) -> bool:
    """Mirror `double_left.sh`: return True iff cursor sits inside an empty agy prompt box."""
    if cy < 1:
        return False
    if "───" not in above or "───" not in below:
        return False

    trimmed = plain.rstrip()
    lstripped = trimmed.lstrip()
    lead_spaces = len(trimmed) - len(lstripped)
    if lead_spaces > 2:
        return False
    if cx > lead_spaces + 2:
        return False

    if lstripped in (">", "❯"):
        return True
    if lstripped.startswith(("> /", "❯ /")):
        return False
    if not lstripped.startswith(("> ", "❯ ")):
        return False

    after = lstripped[2:].lstrip()
    if not after:
        return True

    # Built-in AGY prompt placeholder hint (works even when NO_COLOR / monochrome)
    if _AGY_PLACEHOLDER_RE.search(after):
        return True

    # Check whether the text after "> " is a dimmed/muted placeholder (e.g. "Accept-edits mode: ...")
    if recent_ansi:
        probe = after[:16]
        pos = recent_ansi.rfind(probe)
        if pos >= 0:
            prefix_window = recent_ansi[max(0, pos - 300) : pos]
            matches = list(_SGR_RE.finditer(prefix_window))
            if matches:
                last_params = matches[-1].group(1)
                if _is_muted_sgr(last_params):
                    return True

    # Fallback: dark-gray foreground attribute (0x08) in Windows console buffer
    if col2_attr is not None and (col2_attr & 0x0F) == 0x08:
        return True

    return False


class _COORD(ctypes.Structure):
    _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]


class _SMALL_RECT(ctypes.Structure):
    _fields_ = [
        ("Left", ctypes.c_short),
        ("Top", ctypes.c_short),
        ("Right", ctypes.c_short),
        ("Bottom", ctypes.c_short),
    ]


class _CONSOLE_SCREEN_BUFFER_INFO(ctypes.Structure):
    _fields_ = [
        ("dwSize", _COORD),
        ("dwCursorPosition", _COORD),
        ("wAttributes", wintypes.WORD),
        ("srWindow", _SMALL_RECT),
        ("dwMaximumWindowSize", _COORD),
    ]


def _read_console_prompt_context(
    k32: ctypes.WinDLL,
    h_stdout: int,
) -> Optional[tuple[int, int, str, str, str, Optional[int]]]:
    """Read (cx, cy, above, plain, below, col2_attr) from the outer Windows console buffer."""
    csbi = _CONSOLE_SCREEN_BUFFER_INFO()
    if not k32.GetConsoleScreenBufferInfo(wintypes.HANDLE(h_stdout), ctypes.byref(csbi)):
        return None
    cx = int(csbi.dwCursorPosition.X)
    cy = int(csbi.dwCursorPosition.Y)
    width = max(1, int(csbi.dwSize.X))
    if cy < 1 or cy + 1 >= int(csbi.dwSize.Y):
        return (cx, cy, "", "", "", None)

    def _read_row(row_y: int) -> str:
        buf = ctypes.create_unicode_buffer(width)
        n_read = wintypes.DWORD(0)
        ok = k32.ReadConsoleOutputCharacterW(
            wintypes.HANDLE(h_stdout),
            buf,
            width,
            _COORD(0, row_y),
            ctypes.byref(n_read),
        )
        return buf.value[: n_read.value] if ok else ""

    above = _read_row(cy - 1)
    plain = _read_row(cy)
    below = _read_row(cy + 1)

    col2_attr: Optional[int] = None
    if width > 2:
        attr_val = wintypes.WORD(0)
        n_attr = wintypes.DWORD(0)
        if k32.ReadConsoleOutputAttribute(
            wintypes.HANDLE(h_stdout),
            ctypes.byref(attr_val),
            1,
            _COORD(2, cy),
            ctypes.byref(n_attr),
        ) and n_attr.value >= 1:
            col2_attr = int(attr_val.value)

    return (cx, cy, above, plain, below, col2_attr)


def _run_conpty_session(
    argv: list[str],
    cwd: str,
    state_path: Path,
    st: dict,
) -> Optional[int]:
    """Run `argv` inside a Win32 ConPTY proxy that intercepts `←` (empty prompt) & `Alt+←`.

    Returns the child exit code, or None if ConPTY could not be initialized (caller falls back).
    """
    if sys.platform != "win32":
        return None
    if os.environ.get("AGYM_WIN_NO_CONPTY", "").strip() in ("1", "true", "yes"):
        return None

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if not hasattr(k32, "CreatePseudoConsole"):
        return None

    STD_INPUT_HANDLE = -10
    STD_OUTPUT_HANDLE = -11
    ENABLE_PROCESSED_INPUT = 0x0001
    ENABLE_LINE_INPUT = 0x0002
    ENABLE_ECHO_INPUT = 0x0004
    ENABLE_WINDOW_INPUT = 0x0008
    ENABLE_VIRTUAL_TERMINAL_INPUT = 0x0200
    ENABLE_PROCESSED_OUTPUT = 0x0001
    ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
    DISABLE_NEWLINE_AUTO_RETURN = 0x0008
    STARTF_USESTDHANDLES = 0x00000100
    EXTENDED_STARTUPINFO_PRESENT = 0x00080000
    PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016

    class STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
            ("lpAttributeList", ctypes.c_void_p),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    k32.GetStdHandle.argtypes = [wintypes.DWORD]
    k32.GetStdHandle.restype = wintypes.HANDLE
    k32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.GetConsoleScreenBufferInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_CONSOLE_SCREEN_BUFFER_INFO)]
    k32.ReadConsoleOutputCharacterW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        _COORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    k32.ReadConsoleOutputAttribute.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.WORD),
        wintypes.DWORD,
        _COORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    k32.CreatePipe.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    k32.CreatePseudoConsole.argtypes = [
        _COORD,
        wintypes.HANDLE,
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    k32.CreatePseudoConsole.restype = ctypes.c_long
    k32.ResizePseudoConsole.argtypes = [ctypes.c_void_p, _COORD]
    k32.ResizePseudoConsole.restype = ctypes.c_long
    k32.ClosePseudoConsole.argtypes = [ctypes.c_void_p]
    k32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    k32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    k32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    k32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(PROCESS_INFORMATION),
    ]
    k32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]

    h_stdin = k32.GetStdHandle(STD_INPUT_HANDLE & 0xFFFFFFFF)
    h_stdout = k32.GetStdHandle(STD_OUTPUT_HANDLE & 0xFFFFFFFF)
    orig_in_mode = wintypes.DWORD(0)
    orig_out_mode = wintypes.DWORD(0)
    if not k32.GetConsoleMode(h_stdin, ctypes.byref(orig_in_mode)):
        return None
    if not k32.GetConsoleMode(h_stdout, ctypes.byref(orig_out_mode)):
        return None

    csbi = _CONSOLE_SCREEN_BUFFER_INFO()
    if k32.GetConsoleScreenBufferInfo(h_stdout, ctypes.byref(csbi)):
        cols = max(20, int(csbi.srWindow.Right - csbi.srWindow.Left + 1))
        rows = max(5, int(csbi.srWindow.Bottom - csbi.srWindow.Top + 1))
    else:
        cols, rows = 120, 35

    in_r, in_w = wintypes.HANDLE(), wintypes.HANDLE()
    out_r, out_w = wintypes.HANDLE(), wintypes.HANDLE()
    if not k32.CreatePipe(ctypes.byref(in_r), ctypes.byref(in_w), None, 0):
        return None
    if not k32.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), None, 0):
        k32.CloseHandle(in_r)
        k32.CloseHandle(in_w)
        return None

    hpc = ctypes.c_void_p()
    hr = k32.CreatePseudoConsole(_COORD(cols, rows), in_r, out_w, 0, ctypes.byref(hpc))
    if hr != 0 or not hpc.value:
        for h in (in_r, in_w, out_r, out_w):
            k32.CloseHandle(h)
        return None

    attr_size = ctypes.c_size_t(0)
    k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
    attr_buf = ctypes.create_string_buffer(attr_size.value)
    if not k32.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(attr_size)):
        k32.ClosePseudoConsole(hpc)
        for h in (in_r, in_w, out_r, out_w):
            k32.CloseHandle(h)
        return None

    if not k32.UpdateProcThreadAttribute(
        attr_buf,
        0,
        PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
        hpc,
        ctypes.sizeof(ctypes.c_void_p),
        None,
        None,
    ):
        k32.DeleteProcThreadAttributeList(attr_buf)
        k32.ClosePseudoConsole(hpc)
        for h in (in_r, in_w, out_r, out_w):
            k32.CloseHandle(h)
        return None

    si = STARTUPINFOEXW()
    si.cb = ctypes.sizeof(STARTUPINFOEXW)
    si.dwFlags = STARTF_USESTDHANDLES
    si.lpAttributeList = ctypes.addressof(attr_buf)
    pi = PROCESS_INFORMATION()

    cmdline_buf = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
    work_dir = cwd if Path(cwd).is_dir() else str(Path.home())
    if not k32.CreateProcessW(
        None,
        cmdline_buf,
        None,
        None,
        False,
        EXTENDED_STARTUPINFO_PRESENT,
        None,
        work_dir,
        ctypes.byref(si),
        ctypes.byref(pi),
    ):
        k32.DeleteProcThreadAttributeList(attr_buf)
        k32.ClosePseudoConsole(hpc)
        for h in (in_r, in_w, out_r, out_w):
            k32.CloseHandle(h)
        return None

    k32.CloseHandle(in_r)
    k32.CloseHandle(out_w)

    st["child_pid"] = int(pi.dwProcessId)
    try:
        _write_state(state_path, st)
    except OSError:
        pass

    orig_in_cp = k32.GetConsoleCP()
    orig_out_cp = k32.GetConsoleOutputCP()
    k32.SetConsoleCP(65001)
    k32.SetConsoleOutputCP(65001)
    raw_in_mode = ENABLE_VIRTUAL_TERMINAL_INPUT
    vt_out_mode = (
        orig_out_mode.value
        | ENABLE_PROCESSED_OUTPUT
        | ENABLE_VIRTUAL_TERMINAL_PROCESSING
        | DISABLE_NEWLINE_AUTO_RETURN
    )
    k32.SetConsoleMode(h_stdin, raw_in_mode)
    k32.SetConsoleMode(h_stdout, vt_out_mode)

    stop_event = threading.Event()
    ansi_lock = threading.Lock()
    ansi_ring = bytearray()
    ANSI_RING_MAX = 32768

    def _write_all(handle: int, data_bytes: bytes) -> bool:
        view = memoryview(data_bytes)
        total = len(data_bytes)
        sent = 0
        written = wintypes.DWORD(0)
        while sent < total:
            chunk = bytes(view[sent:])
            ok = k32.WriteFile(handle, chunk, len(chunk), ctypes.byref(written), None)
            if not ok or written.value == 0:
                return False
            sent += written.value
        return True

    def _output_pump() -> None:
        buf = ctypes.create_string_buffer(8192)
        n_read = wintypes.DWORD(0)
        while k32.ReadFile(out_r, buf, 8192, ctypes.byref(n_read), None) and n_read.value > 0:
            chunk = buf.raw[: n_read.value]
            with ansi_lock:
                ansi_ring.extend(chunk)
                if len(ansi_ring) > ANSI_RING_MAX:
                    del ansi_ring[:-ANSI_RING_MAX]
            _write_all(h_stdout, chunk)

    def _input_pump() -> None:
        buf = ctypes.create_string_buffer(4096)
        n_read = wintypes.DWORD(0)
        while not stop_event.is_set():
            ok = k32.ReadFile(h_stdin, buf, 4096, ctypes.byref(n_read), None)
            if not ok or n_read.value == 0:
                if stop_event.is_set():
                    break
                time.sleep(0.01)
                continue
            chunk = buf.raw[: n_read.value]
            nav = classify_nav_key(chunk)
            if nav == "alt_left":
                focus_manager()
                continue
            if nav == "left":
                ctx = _read_console_prompt_context(k32, h_stdout)
                if ctx is not None:
                    with ansi_lock:
                        recent_str = ansi_ring.decode("utf-8", errors="replace")
                    if is_empty_prompt_lines(*ctx[:5], recent_ansi=recent_str, col2_attr=ctx[5]):
                        focus_manager()
                        continue
            if not _write_all(in_w, chunk):
                break

    def _resize_watcher() -> None:
        last = (cols, rows)
        while not stop_event.wait(0.15):
            info = _CONSOLE_SCREEN_BUFFER_INFO()
            if k32.GetConsoleScreenBufferInfo(h_stdout, ctypes.byref(info)):
                nc = max(20, int(info.srWindow.Right - info.srWindow.Left + 1))
                nr = max(5, int(info.srWindow.Bottom - info.srWindow.Top + 1))
                if (nc, nr) != last:
                    last = (nc, nr)
                    k32.ResizePseudoConsole(hpc, _COORD(nc, nr))

    t_out = threading.Thread(target=_output_pump, daemon=True)
    t_in = threading.Thread(target=_input_pump, daemon=True)
    t_rsz = threading.Thread(target=_resize_watcher, daemon=True)
    t_out.start()
    t_in.start()
    t_rsz.start()

    rc = 1
    try:
        INFINITE = 0xFFFFFFFF
        k32.WaitForSingleObject(pi.hProcess, INFINITE)
        exit_code = wintypes.DWORD(1)
        if k32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code)):
            rc = int(exit_code.value)
    finally:
        stop_event.set()
        try:
            k32.CancelIoEx(h_stdin, None)
        except Exception:
            pass
        k32.ClosePseudoConsole(hpc)
        t_out.join(timeout=2.0)
        t_rsz.join(timeout=0.5)
        t_in.join(timeout=0.5)
        k32.SetConsoleMode(h_stdin, orig_in_mode.value)
        k32.SetConsoleMode(h_stdout, orig_out_mode.value)
        if orig_in_cp:
            k32.SetConsoleCP(orig_in_cp)
        if orig_out_cp:
            k32.SetConsoleOutputCP(orig_out_cp)
        k32.DeleteProcThreadAttributeList(attr_buf)
        k32.CloseHandle(pi.hThread)
        k32.CloseHandle(pi.hProcess)
        k32.CloseHandle(in_w)
        k32.CloseHandle(out_r)

    return rc


def run_managed_session(state_path: Path) -> int:
    """Entrypoint for `agym_cli.py __run --state <path>` inside a Windows tab/console."""
    st = _read_state(state_path)
    if not st:
        print(f"[agym] Error: session state file not found: {state_path}", file=sys.stderr)
        return 1

    title = str(st.get("title") or st.get("window_name") or "AGY")
    tab_title = str(st.get("tab_title") or _safe_wt_title(title))
    cwd = str(st.get("cwd") or str(Path.home()))
    argv = list(st.get("argv") or [_find_agy_exe()])
    if argv and argv[0] == "agy":
        argv[0] = _find_agy_exe()

    hwnd = 0
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32.SetConsoleTitleW(tab_title)
            kernel32.GetConsoleWindow.restype = wintypes.HWND
            hwnd = int(kernel32.GetConsoleWindow() or 0)
            user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
            user32.AllowSetForegroundWindow(0xFFFFFFFF)
        except Exception:
            hwnd = 0

    st["pid"] = os.getpid()
    st["hwnd"] = hwnd
    try:
        _write_state(state_path, st)
    except OSError:
        pass

    start = time.monotonic()
    rc = 1
    try:
        conpty_rc = _run_conpty_session(argv, cwd, state_path, st)
        if conpty_rc is not None:
            rc = conpty_rc
        else:
            proc = subprocess.Popen(
                argv,
                cwd=cwd if Path(cwd).is_dir() else str(Path.home()),
            )
            st["child_pid"] = proc.pid
            try:
                _write_state(state_path, st)
            except OSError:
                pass
            rc = proc.wait()
    except OSError as exc:
        print(f"[agym] Failed to launch {argv[0]}: {exc}", file=sys.stderr)
        rc = 127
    finally:
        try:
            if state_path.exists():
                state_path.unlink()
        except OSError:
            pass

    elapsed = time.monotonic() - start
    if rc != 0 and elapsed < 5.0:
        print()
        print(f"[agym] '{' '.join(argv)}' exited with status {rc} after {int(elapsed)}s.")
        print("[agym] Press Enter to close this window.")
        try:
            input()
        except EOFError:
            pass
    return rc
