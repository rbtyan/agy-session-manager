"""Native Windows session backend for AGY Session Manager.

Manages AGY sessions in Windows Terminal tabs/split panes (when running in
Windows Terminal or when `AGYM_WIN_TERMINAL=wt`) or dedicated Windows console
windows (with Win32 HWND focus switching and side-by-side tiling).
"""

from __future__ import annotations

import ctypes
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Optional

WIN_SESSIONS_DIR = Path.home() / ".cache" / "agy-session-manager" / "win_sessions"
APP_DIR = Path(__file__).resolve().parent
CLI_ENTRY = APP_DIR / "agym_cli.py"
START_GRACE_SEC = 10.0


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
    """Return 'wt' (Windows Terminal tabs) or 'console' (dedicated console windows)."""
    override = (os.environ.get("AGYM_WIN_TERMINAL") or "").strip().lower()
    if override == "console":
        return "console"
    if override == "wt":
        return "wt" if _find_wt_exe() else "console"
    if os.environ.get("WT_SESSION") and _find_wt_exe():
        return "wt"
    return "console"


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
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
    if not handle:
        return not _is_pid_alive(pid)
    try:
        return bool(kernel32.TerminateProcess(ctypes.c_void_p(handle), 1))
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


def _focus_hwnd(hwnd: int) -> bool:
    if sys.platform != "win32" or hwnd <= 0:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        h = ctypes.c_void_p(hwnd)
        if not user32.IsWindow(h):
            return False
        SW_RESTORE = 9
        if user32.IsIconic(h):
            user32.ShowWindow(h, SW_RESTORE)
        user32.SetForegroundWindow(h)
        return True
    except Exception:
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
    st = _read_state(_state_path(window_id))
    if not st:
        return False
    mode = str(st.get("mode") or "")
    hwnd = int(st.get("hwnd") or 0)
    if mode == "console" and hwnd > 0:
        return _focus_hwnd(hwnd)
    # Windows Terminal manages tabs inside one host window; cannot select tab by ID via CLI.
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
    payload = {
        "window_id": wid,
        "window_name": window_name,
        "conv_id": conv_id,
        "cwd": target_cwd,
        "title": title,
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
                _safe_wt_title(title),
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
            if st.get("mode") == "console":
                return select_window(str(st["window_id"]))
            # Already open in a Windows Terminal tab: avoid spawning a conflicting duplicate
            return True

    short_id = conversation_id[:8]
    agy_exe = _find_agy_exe()
    argv = [agy_exe, "--conversation", conversation_id]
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

    # In Windows Terminal mode, when neither session is already running in another tab,
    # launch both together in a real side-by-side vertical split-pane tab.
    if mode == "wt" and wt_exe and cid_a not in existing and cid_b not in existing:
        dir_a = cwd_a if (cwd_a and Path(cwd_a).is_dir()) else str(Path.home())
        dir_b = cwd_b if (cwd_b and Path(cwd_b).is_dir()) else str(Path.home())
        wid_a = f"win-{uuid.uuid4().hex[:8]}"
        wid_b = f"win-{uuid.uuid4().hex[:8]}"
        path_a = _state_path(wid_a)
        path_b = _state_path(wid_b)
        now = time.time()
        st_a = {
            "window_id": wid_a,
            "window_name": f"s-{cid_a[:8]}",
            "conv_id": cid_a,
            "cwd": dir_a,
            "title": title_a or f"s-{cid_a[:8]}",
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
                _safe_wt_title(st_a["title"]),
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
                _safe_wt_title(st_b["title"]),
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

    # Console mode (or when one session is already open): ensure both are open, and tile if HWNDs exist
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
        # Wait briefly for console HWNDs to appear so we can tile them left/right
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


def kill_window(window_id: str) -> bool:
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
    for st in list_session_windows():
        wid = str(st.get("window_id") or "")
        if wid:
            kill_window(wid)


def run_managed_session(state_path: Path) -> int:
    """Entrypoint for `agym_cli.py __run --state <path>` inside a Windows tab/console."""
    st = _read_state(state_path)
    if not st:
        print(f"[agym] Error: session state file not found: {state_path}", file=sys.stderr)
        return 1

    title = str(st.get("title") or st.get("window_name") or "AGY")
    cwd = str(st.get("cwd") or str(Path.home()))
    argv = list(st.get("argv") or [_find_agy_exe()])
    if argv and argv[0] == "agy":
        argv[0] = _find_agy_exe()

    hwnd = 0
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.SetConsoleTitleW(_safe_wt_title(title))
            kernel32.GetConsoleWindow.restype = ctypes.c_void_p
            hwnd = int(kernel32.GetConsoleWindow() or 0)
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
