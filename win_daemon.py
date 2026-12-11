"""Persistent background ConPTY multiplexer daemon & inline attach client for Windows.

Architecture (mirrors tmux -L <socket> natively on Windows):
- A detached background daemon (`agym_cli.py __daemon`) owns all running Win32
  ConPTY (`CreatePseudoConsole`) sessions running `agy.exe`.
- Clients (`agym` TUI or `agym_cli.py __attach <wid>`) connect over localhost TCP
  authenticated with a per-daemon 256-bit random token stored in
  `~/.cache/agy-session-manager/win_daemon_<socket>.json`.
- Closing `agym` (or closing the terminal window) leaves the daemon and all
  managed `agy.exe` sessions running uninterrupted in the background.
- Attaching runs right inside the SAME terminal window (via Textual `suspend()`),
  intercepting `←` on an empty prompt box or `Alt+←` to detach back to `agym`
  immediately while keeping `agy.exe` alive in the daemon.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import os
import re
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

CACHE_DIR = Path.home() / ".cache" / "agy-session-manager"
APP_DIR = Path(__file__).resolve().parent
CLI_ENTRY = APP_DIR / "agym_cli.py"

FRAME_JSON = b"J"
FRAME_DATA = b"D"
MAX_FRAME_BYTES = 4 * 1024 * 1024
REPLAY_RING_MAX = 131072  # 128 KB


# ---------------------------------------------------------------------------
# Minimal pure-Python VT screen grid (for detached capture_pane & WAITING check)
# ---------------------------------------------------------------------------

class SimpleVtScreen:
    """Lightweight VT100/ANSI screen tracker for live preview & permission prompt detection."""

    def __init__(self, cols: int = 120, rows: int = 35, max_history: int = 200) -> None:
        self.cols = max(20, cols)
        self.rows = max(5, rows)
        self.max_history = max_history
        self.grid: list[list[str]] = [[" "] * self.cols for _ in range(self.rows)]
        self.history: list[str] = []
        self.cx = 0
        self.cy = 0
        self._state = "normal"  # normal | esc | csi | osc | osc_esc
        self._csi_buf = ""
        self._utf8_buf = bytearray()

    def resize(self, cols: int, rows: int) -> None:
        nc = max(20, cols)
        nr = max(5, rows)
        new_grid: list[list[str]] = []
        for r in range(nr):
            if r < len(self.grid):
                row = self.grid[r][:nc]
                if len(row) < nc:
                    row.extend([" "] * (nc - len(row)))
                new_grid.append(row)
            else:
                new_grid.append([" "] * nc)
        self.cols = nc
        self.rows = nr
        self.grid = new_grid
        self.cx = min(self.cx, nc - 1)
        self.cy = min(self.cy, nr - 1)

    def _scroll_up(self) -> None:
        if self.grid:
            top_line = "".join(self.grid.pop(0)).rstrip()
            self.history.append(top_line)
            if len(self.history) > self.max_history:
                del self.history[:-self.max_history]
        self.grid.append([" "] * self.cols)

    def _newline(self) -> None:
        if self.cy + 1 >= self.rows:
            self._scroll_up()
        else:
            self.cy += 1

    def _put_char(self, ch: str) -> None:
        if self.cx >= self.cols:
            self.cx = 0
            self._newline()
        self.grid[self.cy][self.cx] = ch
        self.cx += 1

    def _handle_csi(self, params_raw: str, final: str) -> None:
        private = params_raw.startswith(("?", ">", "="))
        clean = params_raw.lstrip("?>=")
        nums: list[int] = []
        if clean:
            for part in clean.split(";"):
                try:
                    nums.append(int(part) if part else 0)
                except ValueError:
                    nums.append(0)

        def p(idx: int, default: int = 1) -> int:
            if idx < len(nums) and nums[idx] > 0:
                return nums[idx]
            return default

        if private:
            if final in ("h", "l") and (1049 in nums or 47 in nums or 1047 in nums):
                # Alternate screen enter/exit: clear grid
                self.grid = [[" "] * self.cols for _ in range(self.rows)]
                self.cx = 0
                self.cy = 0
            return

        if final in ("H", "f"):
            row = max(1, min(self.rows, p(0, 1))) - 1
            col = max(1, min(self.cols, p(1, 1))) - 1
            self.cy = row
            self.cx = col
        elif final == "A":
            self.cy = max(0, self.cy - p(0, 1))
        elif final == "B":
            self.cy = min(self.rows - 1, self.cy + p(0, 1))
        elif final == "C":
            self.cx = min(self.cols - 1, self.cx + p(0, 1))
        elif final == "D":
            self.cx = max(0, self.cx - p(0, 1))
        elif final == "G":
            self.cx = max(0, min(self.cols - 1, p(0, 1) - 1))
        elif final == "d":
            self.cy = max(0, min(self.rows - 1, p(0, 1) - 1))
        elif final == "J":
            mode = nums[0] if nums else 0
            if mode in (2, 3):
                self.grid = [[" "] * self.cols for _ in range(self.rows)]
                self.cx = 0
                self.cy = 0
            elif mode == 0:
                for x in range(self.cx, self.cols):
                    self.grid[self.cy][x] = " "
                for r in range(self.cy + 1, self.rows):
                    self.grid[r] = [" "] * self.cols
            elif mode == 1:
                for r in range(0, self.cy):
                    self.grid[r] = [" "] * self.cols
                for x in range(0, min(self.cx + 1, self.cols)):
                    self.grid[self.cy][x] = " "
        elif final == "K":
            mode = nums[0] if nums else 0
            if mode == 0:
                for x in range(self.cx, self.cols):
                    self.grid[self.cy][x] = " "
            elif mode == 1:
                for x in range(0, min(self.cx + 1, self.cols)):
                    self.grid[self.cy][x] = " "
            elif mode == 2:
                self.grid[self.cy] = [" "] * self.cols
        elif final == "X":
            cnt = p(0, 1)
            for x in range(self.cx, min(self.cols, self.cx + cnt)):
                self.grid[self.cy][x] = " "

    def feed(self, data: bytes) -> None:
        if not data:
            return
        self._utf8_buf.extend(data)
        # Decode complete UTF-8 prefix, keep trailing incomplete multibyte sequence
        cut = len(self._utf8_buf)
        while cut > 0 and cut > len(self._utf8_buf) - 4:
            try:
                text = self._utf8_buf[:cut].decode("utf-8")
                del self._utf8_buf[:cut]
                break
            except UnicodeDecodeError:
                cut -= 1
        else:
            text = self._utf8_buf.decode("utf-8", errors="replace")
            self._utf8_buf.clear()

        for ch in text:
            st = self._state
            if st == "normal":
                if ch == "\x1b":
                    self._state = "esc"
                elif ch == "\r":
                    self.cx = 0
                elif ch == "\n":
                    self._newline()
                elif ch == "\b":
                    self.cx = max(0, self.cx - 1)
                elif ch == "\t":
                    self.cx = min(self.cols - 1, ((self.cx // 8) + 1) * 8)
                elif ord(ch) >= 32:
                    self._put_char(ch)
            elif st == "esc":
                if ch == "[":
                    self._state = "csi"
                    self._csi_buf = ""
                elif ch == "]":
                    self._state = "osc"
                elif ch in ("(", ")", "*", "+"):
                    self._state = "esc_charset"
                else:
                    self._state = "normal"
            elif st == "esc_charset":
                self._state = "normal"
            elif st == "csi":
                code = ord(ch)
                if 0x40 <= code <= 0x7E:
                    self._handle_csi(self._csi_buf, ch)
                    self._state = "normal"
                else:
                    if len(self._csi_buf) < 64:
                        self._csi_buf += ch
            elif st == "osc":
                if ch == "\x07":
                    self._state = "normal"
                elif ch == "\x1b":
                    self._state = "osc_esc"
            elif st == "osc_esc":
                self._state = "normal"

    def get_lines(self, max_lines: int = 40) -> str:
        cur_lines = ["".join(r).rstrip() for r in self.grid]
        # Trim trailing completely empty screen rows
        while cur_lines and not cur_lines[-1]:
            cur_lines.pop()
        combined = self.history + cur_lines
        if max_lines > 0:
            combined = combined[-max_lines:]
        return "\n".join(combined).rstrip()


# ---------------------------------------------------------------------------
# Framed socket helpers
# ---------------------------------------------------------------------------

def _recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except (OSError, socket.timeout):
            return None
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def send_frame(sock: socket.socket, ftype: bytes, payload: bytes) -> bool:
    header = struct.pack(">I", 1 + len(payload)) + ftype
    try:
        sock.sendall(header + payload)
        return True
    except OSError:
        return False


def send_json(sock: socket.socket, obj: dict[str, Any]) -> bool:
    return send_frame(sock, FRAME_JSON, json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def recv_frame(sock: socket.socket) -> Optional[tuple[bytes, bytes]]:
    hdr = _recv_exact(sock, 4)
    if not hdr:
        return None
    (length,) = struct.unpack(">I", hdr)
    if length < 1 or length > MAX_FRAME_BYTES:
        return None
    body = _recv_exact(sock, length)
    if not body:
        return None
    return body[:1], body[1:]


def daemon_state_path(socket_name: Optional[str] = None) -> Path:
    sock = socket_name or os.environ.get("AGYM_TMUX_SOCKET") or "agym"
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", sock)
    return CACHE_DIR / f"win_daemon_{safe}.json"


def _read_daemon_info(socket_name: Optional[str] = None) -> Optional[dict]:
    p = daemon_state_path(socket_name)
    try:
        with p.open("r", encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _write_daemon_info(payload: dict, socket_name: Optional[str] = None) -> None:
    p = daemon_state_path(socket_name)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    tmp.replace(p)


# ---------------------------------------------------------------------------
# Server-side ConPTY session & Daemon Server
# ---------------------------------------------------------------------------

def _init_kernel32() -> ctypes.WinDLL:
    import win_ctrl

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreatePipe.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    k32.CreatePseudoConsole.argtypes = [
        win_ctrl._COORD,
        wintypes.HANDLE,
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    k32.CreatePseudoConsole.restype = ctypes.c_long
    k32.ResizePseudoConsole.argtypes = [ctypes.c_void_p, win_ctrl._COORD]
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
    k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    return k32


class DaemonConPtySession:
    """Single background ConPTY session hosted inside the Windows daemon."""

    def __init__(
        self,
        *,
        window_id: str,
        window_name: str,
        conv_id: str,
        cwd: str,
        title: str,
        argv: list[str],
        cols: int = 120,
        rows: int = 35,
    ) -> None:
        self.window_id = window_id
        self.window_name = window_name
        self.conv_id = conv_id
        self.cwd = cwd
        self.title = title
        self.argv = list(argv)
        self.cols = max(20, cols)
        self.rows = max(5, rows)
        self.created_at = time.time()
        self.child_pid = 0
        self.alive = False
        self.exit_code: Optional[int] = None
        self.had_attach = False

        self._lock = threading.Lock()
        self._clients: list[socket.socket] = []
        self._replay = bytearray()
        self._vt = SimpleVtScreen(self.cols, self.rows)
        self._k32: Optional[ctypes.WinDLL] = None
        self._hpc: Optional[ctypes.c_void_p] = None
        self._in_w: Optional[wintypes.HANDLE] = None
        self._out_r: Optional[wintypes.HANDLE] = None
        self._h_proc: Optional[wintypes.HANDLE] = None
        self._h_thread: Optional[wintypes.HANDLE] = None
        self._attr_buf: Optional[ctypes.Array] = None
        self._on_exit_cb = None

    def start(self, on_exit=None) -> bool:
        import win_ctrl

        if sys.platform != "win32":
            return False
        self._on_exit_cb = on_exit
        k32 = _init_kernel32()
        self._k32 = k32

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

        in_r, in_w = wintypes.HANDLE(), wintypes.HANDLE()
        out_r, out_w = wintypes.HANDLE(), wintypes.HANDLE()
        if not k32.CreatePipe(ctypes.byref(in_r), ctypes.byref(in_w), None, 0):
            return False
        if not k32.CreatePipe(ctypes.byref(out_r), ctypes.byref(out_w), None, 0):
            k32.CloseHandle(in_r)
            k32.CloseHandle(in_w)
            return False

        hpc = ctypes.c_void_p()
        hr = k32.CreatePseudoConsole(win_ctrl._COORD(self.cols, self.rows), in_r, out_w, 0, ctypes.byref(hpc))
        if hr != 0 or not hpc.value:
            for h in (in_r, in_w, out_r, out_w):
                k32.CloseHandle(h)
            return False

        attr_size = ctypes.c_size_t(0)
        k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
        attr_buf = ctypes.create_string_buffer(attr_size.value)
        if not k32.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(attr_size)):
            k32.ClosePseudoConsole(hpc)
            for h in (in_r, in_w, out_r, out_w):
                k32.CloseHandle(h)
            return False

        PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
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
            return False

        si = STARTUPINFOEXW()
        si.cb = ctypes.sizeof(STARTUPINFOEXW)
        si.dwFlags = 0x00000100  # STARTF_USESTDHANDLES
        si.lpAttributeList = ctypes.addressof(attr_buf)
        pi = PROCESS_INFORMATION()

        argv = list(self.argv)
        if argv and argv[0] == "agy":
            argv[0] = win_ctrl._find_agy_exe()
        cmdline_buf = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
        work_dir = self.cwd if Path(self.cwd).is_dir() else str(Path.home())

        # Ensure child TUI (agy.exe) renders full truecolor ANSI inside ConPTY
        child_env = os.environ.copy()
        child_env.setdefault("TERM", "xterm-256color")
        child_env.setdefault("COLORTERM", "truecolor")
        env_block = "\0".join(f"{k}={v}" for k, v in child_env.items()) + "\0\0"
        env_buf = ctypes.create_unicode_buffer(env_block)

        if not k32.CreateProcessW(
            None,
            cmdline_buf,
            None,
            None,
            False,
            0x00080000 | 0x00000400,  # EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT
            ctypes.byref(env_buf),
            work_dir,
            ctypes.byref(si),
            ctypes.byref(pi),
        ):
            k32.DeleteProcThreadAttributeList(attr_buf)
            k32.ClosePseudoConsole(hpc)
            for h in (in_r, in_w, out_r, out_w):
                k32.CloseHandle(h)
            return False

        k32.CloseHandle(in_r)
        k32.CloseHandle(out_w)

        self._hpc = hpc
        self._in_w = in_w
        self._out_r = out_r
        self._h_proc = pi.hProcess
        self._h_thread = pi.hThread
        self._attr_buf = attr_buf
        self.child_pid = int(pi.dwProcessId)
        self.alive = True

        threading.Thread(target=self._read_loop, daemon=True).start()
        threading.Thread(target=self._wait_loop, daemon=True).start()
        return True

    def _read_loop(self) -> None:
        k32 = self._k32
        out_r = self._out_r
        if k32 is None or out_r is None:
            return
        buf = ctypes.create_string_buffer(8192)
        n_read = wintypes.DWORD(0)
        while True:
            try:
                ok = k32.ReadFile(out_r, buf, 8192, ctypes.byref(n_read), None)
            except OSError:
                break
            if not ok or n_read.value == 0:
                break
            chunk = buf.raw[: n_read.value]
            dead_clients: list[socket.socket] = []
            with self._lock:
                self._replay.extend(chunk)
                if len(self._replay) > REPLAY_RING_MAX:
                    del self._replay[:-REPLAY_RING_MAX]
                self._vt.feed(chunk)
                clients = list(self._clients)
            for c in clients:
                if not send_frame(c, FRAME_DATA, chunk):
                    dead_clients.append(c)
            if dead_clients:
                with self._lock:
                    for dc in dead_clients:
                        if dc in self._clients:
                            self._clients.remove(dc)

    def _wait_loop(self) -> None:
        k32 = self._k32
        h_proc = self._h_proc
        if k32 is None or h_proc is None:
            return
        k32.WaitForSingleObject(h_proc, 0xFFFFFFFF)
        code = wintypes.DWORD(0)
        if k32.GetExitCodeProcess(h_proc, ctypes.byref(code)):
            self.exit_code = int(code.value)
        else:
            self.exit_code = 1
        self.alive = False

        # Close pseudo console so _read_loop finishes cleanly
        self._close_handles()

        elapsed = time.time() - self.created_at
        with self._lock:
            clients = list(self._clients)
            self._clients.clear()
        for c in clients:
            send_json(
                c,
                {
                    "event": "exited",
                    "rc": self.exit_code,
                    "elapsed": elapsed,
                    "cmd": " ".join(self.argv),
                },
            )
        if self._on_exit_cb is not None:
            try:
                self._on_exit_cb(self.window_id)
            except Exception:
                pass

    def _close_handles(self) -> None:
        with self._lock:
            k32 = self._k32
            hpc, self._hpc = self._hpc, None
            in_w, self._in_w = self._in_w, None
            out_r, self._out_r = self._out_r, None
            h_proc, self._h_proc = self._h_proc, None
            h_thread, self._h_thread = self._h_thread, None
            attr_buf, self._attr_buf = self._attr_buf, None
        if k32 is None:
            return
        if hpc is not None:
            try:
                k32.ClosePseudoConsole(hpc)
            except Exception:
                pass
        if attr_buf is not None:
            try:
                k32.DeleteProcThreadAttributeList(attr_buf)
            except Exception:
                pass
        for h in (in_w, out_r, h_thread, h_proc):
            if h is not None:
                try:
                    k32.CloseHandle(h)
                except Exception:
                    pass

    def write_input(self, data: bytes) -> bool:
        if not data or not self.alive:
            return False
        with self._lock:
            k32 = self._k32
            in_w = self._in_w
        if k32 is None or in_w is None:
            return False
        view = memoryview(data)
        sent = 0
        written = wintypes.DWORD(0)
        while sent < len(data):
            chunk = bytes(view[sent:])
            ok = k32.WriteFile(in_w, chunk, len(chunk), ctypes.byref(written), None)
            if not ok or written.value == 0:
                return False
            sent += written.value
        return True

    def resize(self, cols: int, rows: int, force_redraw: bool = False) -> None:
        import win_ctrl

        nc = max(20, cols)
        nr = max(5, rows)
        with self._lock:
            k32 = self._k32
            hpc = self._hpc
            changed = (nc != self.cols or nr != self.rows)
            self.cols = nc
            self.rows = nr
            self._vt.resize(nc, nr)
        if k32 is None or hpc is None:
            return
        if force_redraw and not changed and nc > 21:
            k32.ResizePseudoConsole(hpc, win_ctrl._COORD(nc - 1, nr))
            time.sleep(0.03)
            k32.ResizePseudoConsole(hpc, win_ctrl._COORD(nc, nr))
        elif changed or force_redraw:
            k32.ResizePseudoConsole(hpc, win_ctrl._COORD(nc, nr))

    def attach_client(self, sock: socket.socket, cols: int, rows: int) -> bytes:
        with self._lock:
            was_attached = self.had_attach
            self.had_attach = True
            # Grab replay snapshot from last clear-screen marker if present
            raw = bytes(self._replay)
            if sock not in self._clients:
                self._clients.append(sock)
        # Keep replay compact and start from last clear screen if any
        marker = raw.rfind(b"\x1b[2J")
        replay = raw[marker:] if marker >= 0 else raw[-32768:]
        # Kick resize so TUI apps like agy.exe cleanly repaint at exact client dimensions
        self.resize(cols, rows, force_redraw=was_attached)
        return replay

    def detach_client(self, sock: socket.socket) -> None:
        with self._lock:
            if sock in self._clients:
                self._clients.remove(sock)

    def capture_text(self, lines: int = 35) -> str:
        with self._lock:
            return self._vt.get_lines(lines)

    def kill(self) -> bool:
        self.alive = False
        with self._lock:
            k32 = self._k32
            h_proc = self._h_proc
        if k32 is not None and h_proc is not None:
            try:
                k32.TerminateProcess(h_proc, 1)
                k32.WaitForSingleObject(h_proc, 2000)
            except Exception:
                pass
        self._close_handles()
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "window_name": self.window_name,
            "conv_id": self.conv_id,
            "cwd": self.cwd,
            "title": self.title,
            "pid": self.child_pid,
            "child_pid": self.child_pid,
            "hwnd": 0,
            "mode": "inline",
            "window_panes": 1,
            "created_at": self.created_at,
        }


class WinDaemonServer:
    """Loopback TCP server hosting persistent Windows ConPTY sessions."""

    def __init__(self, socket_name: str = "agym") -> None:
        self.socket_name = socket_name
        self.token = secrets.token_hex(32)
        self._lock = threading.Lock()
        self._sessions: dict[str, DaemonConPtySession] = {}
        self._shutdown_evt = threading.Event()
        self._server_sock: Optional[socket.socket] = None

    def _on_session_exit(self, window_id: str) -> None:
        with self._lock:
            self._sessions.pop(window_id, None)

    def _handle_client(self, conn: socket.socket) -> None:
        attached_sess: Optional[DaemonConPtySession] = None
        try:
            conn.settimeout(5.0)
            first = recv_frame(conn)
            if not first or first[0] != FRAME_JSON:
                return
            auth = json.loads(first[1].decode("utf-8"))
            if not isinstance(auth, dict) or auth.get("token") != self.token:
                send_json(conn, {"ok": False, "error": "unauthorized"})
                return

            cmd = str(auth.get("cmd") or "")
            if cmd == "ping":
                send_json(conn, {"ok": True, "pid": os.getpid()})
                return

            if cmd == "list":
                with self._lock:
                    items = [s.to_dict() for s in self._sessions.values() if s.alive]
                send_json(conn, {"ok": True, "windows": items})
                return

            if cmd == "spawn":
                wid = f"win-{uuid.uuid4().hex[:8]}"
                sess = DaemonConPtySession(
                    window_id=wid,
                    window_name=str(auth.get("window_name") or wid),
                    conv_id=str(auth.get("conv_id") or ""),
                    cwd=str(auth.get("cwd") or str(Path.home())),
                    title=str(auth.get("title") or ""),
                    argv=list(auth.get("argv") or ["agy"]),
                    cols=int(auth.get("cols") or 120),
                    rows=int(auth.get("rows") or 35),
                )
                if not sess.start(on_exit=self._on_session_exit):
                    send_json(conn, {"ok": False, "error": "failed to start ConPTY"})
                    return
                with self._lock:
                    self._sessions[wid] = sess
                send_json(conn, {"ok": True, "window": sess.to_dict()})
                return

            if cmd == "link":
                wid = str(auth.get("window_id") or "")
                cid = str(auth.get("conv_id") or "")
                with self._lock:
                    sess = self._sessions.get(wid)
                    if sess:
                        sess.conv_id = cid
                send_json(conn, {"ok": sess is not None})
                return

            if cmd == "set_title":
                wid = str(auth.get("window_id") or "")
                title = str(auth.get("title") or "")
                with self._lock:
                    sess = self._sessions.get(wid)
                    if sess:
                        sess.title = title
                send_json(conn, {"ok": sess is not None})
                return

            if cmd == "kill":
                wid = str(auth.get("window_id") or "")
                with self._lock:
                    sess = self._sessions.pop(wid, None)
                ok = sess.kill() if sess else False
                send_json(conn, {"ok": ok})
                return

            if cmd == "capture":
                wid = str(auth.get("window_id") or "")
                lines = int(auth.get("lines") or 35)
                with self._lock:
                    sess = self._sessions.get(wid)
                text = sess.capture_text(lines) if sess else ""
                send_json(conn, {"ok": sess is not None, "text": text})
                return

            if cmd == "send_text":
                wid = str(auth.get("window_id") or "")
                text = str(auth.get("text") or "")
                submit = bool(auth.get("submit", True))
                with self._lock:
                    sess = self._sessions.get(wid)
                if not sess or not sess.alive or not text.strip():
                    send_json(conn, {"ok": False})
                    return
                payload = b"\x1b[200~" + text.encode("utf-8") + b"\x1b[201~"
                ok = sess.write_input(payload)
                if ok and submit:
                    time.sleep(0.15 if (len(text) > 200 or "\n" in text) else 0.08)
                    ok = sess.write_input(b"\r")
                send_json(conn, {"ok": ok})
                return

            if cmd == "shutdown":
                send_json(conn, {"ok": True})
                self.stop()
                return

            if cmd == "attach":
                wid = str(auth.get("window_id") or "")
                cols = int(auth.get("cols") or 120)
                rows = int(auth.get("rows") or 35)
                with self._lock:
                    sess = self._sessions.get(wid)
                if not sess or not sess.alive:
                    send_json(conn, {"ok": False, "error": "session not running"})
                    return
                attached_sess = sess
                conn.settimeout(None)
                send_json(conn, {"ok": True, "window": sess.to_dict()})
                replay = sess.attach_client(conn, cols, rows)
                if replay:
                    send_frame(conn, FRAME_DATA, replay)

                while not self._shutdown_evt.is_set() and sess.alive:
                    frame = recv_frame(conn)
                    if frame is None:
                        break
                    ftype, fdata = frame
                    if ftype == FRAME_DATA:
                        sess.write_input(fdata)
                    elif ftype == FRAME_JSON:
                        try:
                            msg = json.loads(fdata.decode("utf-8"))
                        except Exception:
                            continue
                        sub = msg.get("cmd")
                        if sub == "detach":
                            break
                        if sub == "resize":
                            sess.resize(int(msg.get("cols") or cols), int(msg.get("rows") or rows))
                return

            send_json(conn, {"ok": False, "error": f"unknown cmd: {cmd}"})
        except Exception:
            pass
        finally:
            if attached_sess is not None:
                attached_sess.detach_client(conn)
            try:
                conn.close()
            except OSError:
                pass

    def stop(self) -> None:
        if self._shutdown_evt.is_set():
            return
        self._shutdown_evt.set()
        p = daemon_state_path(self.socket_name)
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for s in sessions:
            try:
                s.kill()
            except Exception:
                pass
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass

    def serve_forever(self) -> int:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(32)
        srv.settimeout(0.5)
        self._server_sock = srv

        _write_daemon_info(
            {
                "pid": os.getpid(),
                "port": port,
                "token": self.token,
                "socket": self.socket_name,
                "started_at": time.time(),
            },
            self.socket_name,
        )

        try:
            while not self._shutdown_evt.is_set():
                try:
                    conn, _addr = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()
        finally:
            self.stop()
        return 0


# ---------------------------------------------------------------------------
# Client RPC & Single-Terminal Inline Attach
# ---------------------------------------------------------------------------

def _connect_existing(socket_name: Optional[str] = None, timeout: float = 1.0) -> Optional[tuple[socket.socket, str]]:
    info = _read_daemon_info(socket_name)
    if not info:
        return None
    port = int(info.get("port") or 0)
    token = str(info.get("token") or "")
    if port <= 0 or not token:
        return None
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        return s, token
    except OSError:
        return None


def _rpc_raw(
    payload: dict[str, Any],
    *,
    auto_start: bool = False,
    socket_name: Optional[str] = None,
    timeout: float = 3.0,
) -> Optional[dict[str, Any]]:
    conn_info = _connect_existing(socket_name, timeout=min(timeout, 1.0))
    if conn_info is None:
        if not auto_start:
            return None
        if not ensure_daemon(socket_name):
            return None
        conn_info = _connect_existing(socket_name, timeout=min(timeout, 1.5))
        if conn_info is None:
            return None

    sock, token = conn_info
    try:
        sock.settimeout(timeout)
        msg = dict(payload)
        msg["token"] = token
        if not send_json(sock, msg):
            return None
        resp = recv_frame(sock)
        if not resp or resp[0] != FRAME_JSON:
            return None
        obj = json.loads(resp[1].decode("utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None
    finally:
        try:
            sock.close()
        except OSError:
            pass


def is_daemon_running(socket_name: Optional[str] = None) -> bool:
    resp = _rpc_raw({"cmd": "ping"}, auto_start=False, socket_name=socket_name, timeout=0.6)
    return bool(resp and resp.get("ok"))


def _daemon_python_exe() -> str:
    """Prefer pythonw.exe on Windows so the background daemon never allocates a console window."""
    exe = Path(sys.executable)
    if sys.platform == "win32" and exe.name.lower() == "python.exe":
        pyw = exe.with_name("pythonw.exe")
        if pyw.is_file():
            return str(pyw)
    return str(exe)


def ensure_daemon(socket_name: Optional[str] = None) -> bool:
    if is_daemon_running(socket_name):
        return True
    sock_arg = socket_name or os.environ.get("AGYM_TMUX_SOCKET") or "agym"
    # Never combine DETACHED_PROCESS with CREATE_NO_WINDOW: on Windows the conflict
    # causes CreateProcess to ignore CREATE_NO_WINDOW and pop up a visible console window.
    creationflags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    startupinfo = None
    if sys.platform == "win32":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0  # SW_HIDE
    try:
        subprocess.Popen(
            [_daemon_python_exe(), str(CLI_ENTRY), "__daemon", "--socket", sock_arg],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            startupinfo=startupinfo,
            close_fds=True,
        )
    except OSError:
        return False

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if is_daemon_running(socket_name):
            return True
        time.sleep(0.08)
    return False


def daemon_list(socket_name: Optional[str] = None) -> list[dict]:
    resp = _rpc_raw({"cmd": "list"}, auto_start=False, socket_name=socket_name, timeout=1.0)
    if not resp or not resp.get("ok"):
        return []
    wins = resp.get("windows")
    return wins if isinstance(wins, list) else []


def daemon_spawn(
    *,
    window_name: str,
    conv_id: str,
    cwd: str,
    title: str,
    argv: list[str],
    cols: int = 120,
    rows: int = 35,
    socket_name: Optional[str] = None,
) -> Optional[dict]:
    resp = _rpc_raw(
        {
            "cmd": "spawn",
            "window_name": window_name,
            "conv_id": conv_id,
            "cwd": cwd,
            "title": title,
            "argv": argv,
            "cols": cols,
            "rows": rows,
        },
        auto_start=True,
        socket_name=socket_name,
        timeout=5.0,
    )
    if not resp or not resp.get("ok"):
        return None
    w = resp.get("window")
    return w if isinstance(w, dict) else None


def daemon_link(window_id: str, conv_id: str, socket_name: Optional[str] = None) -> bool:
    resp = _rpc_raw(
        {"cmd": "link", "window_id": window_id, "conv_id": conv_id},
        auto_start=False,
        socket_name=socket_name,
    )
    return bool(resp and resp.get("ok"))


def daemon_set_title(window_id: str, title: str, socket_name: Optional[str] = None) -> bool:
    resp = _rpc_raw(
        {"cmd": "set_title", "window_id": window_id, "title": title},
        auto_start=False,
        socket_name=socket_name,
    )
    return bool(resp and resp.get("ok"))


def daemon_kill_window(window_id: str, socket_name: Optional[str] = None) -> bool:
    resp = _rpc_raw(
        {"cmd": "kill", "window_id": window_id},
        auto_start=False,
        socket_name=socket_name,
    )
    return bool(resp and resp.get("ok"))


def daemon_capture(window_id: str, lines: int = 35, socket_name: Optional[str] = None) -> str:
    resp = _rpc_raw(
        {"cmd": "capture", "window_id": window_id, "lines": lines},
        auto_start=False,
        socket_name=socket_name,
        timeout=1.5,
    )
    if not resp or not resp.get("ok"):
        return ""
    return str(resp.get("text") or "")


def daemon_send_text(
    window_id: str,
    text: str,
    submit: bool = True,
    socket_name: Optional[str] = None,
) -> bool:
    resp = _rpc_raw(
        {"cmd": "send_text", "window_id": window_id, "text": text, "submit": submit},
        auto_start=False,
        socket_name=socket_name,
        timeout=5.0,
    )
    return bool(resp and resp.get("ok"))


def daemon_shutdown(socket_name: Optional[str] = None) -> None:
    _rpc_raw({"cmd": "shutdown"}, auto_start=False, socket_name=socket_name, timeout=2.0)


def _get_console_size() -> tuple[int, int]:
    try:
        sz = os.get_terminal_size()
        return max(20, sz.columns), max(5, sz.lines)
    except OSError:
        return 120, 35


_last_attach_error: str = ""


def last_attach_error() -> str:
    return _last_attach_error


def attach_session(window_id: str, socket_name: Optional[str] = None) -> int:
    """Attach the current terminal inline to a daemon-hosted ConPTY session.

    Returns 0 on clean detach (← on empty prompt or Alt+←) or normal exit,
    or -1 on attachment error (reason recorded in last_attach_error()).
    """
    global _last_attach_error
    import win_ctrl

    _last_attach_error = ""
    if sys.platform != "win32":
        _last_attach_error = "inline ConPTY attach is Windows-only"
        return -1

    conn_info = _connect_existing(socket_name, timeout=2.0)
    if conn_info is None:
        _last_attach_error = "could not connect to background daemon"
        return -1
    sock, token = conn_info

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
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

    k32.GetStdHandle.argtypes = [wintypes.DWORD]
    k32.GetStdHandle.restype = wintypes.HANDLE
    k32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.GetConsoleScreenBufferInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(win_ctrl._CONSOLE_SCREEN_BUFFER_INFO),
    ]
    k32.ReadConsoleOutputCharacterW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        win_ctrl._COORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    k32.ReadConsoleOutputAttribute.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.WORD),
        wintypes.DWORD,
        win_ctrl._COORD,
        ctypes.POINTER(wintypes.DWORD),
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
    k32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]

    h_stdin = k32.GetStdHandle(STD_INPUT_HANDLE & 0xFFFFFFFF)
    h_stdout = k32.GetStdHandle(STD_OUTPUT_HANDLE & 0xFFFFFFFF)
    orig_in_mode = wintypes.DWORD(0)
    orig_out_mode = wintypes.DWORD(0)
    has_console = bool(
        k32.GetConsoleMode(h_stdin, ctypes.byref(orig_in_mode))
        and k32.GetConsoleMode(h_stdout, ctypes.byref(orig_out_mode))
    )
    if not has_console:
        _last_attach_error = "current terminal has no interactive Windows console handle"
        sock.close()
        return -1

    cols, rows = _get_console_size()
    csbi = win_ctrl._CONSOLE_SCREEN_BUFFER_INFO()
    if k32.GetConsoleScreenBufferInfo(h_stdout, ctypes.byref(csbi)):
        cols = max(20, int(csbi.srWindow.Right - csbi.srWindow.Left + 1))
        rows = max(5, int(csbi.srWindow.Bottom - csbi.srWindow.Top + 1))

    if not send_json(
        sock,
        {
            "token": token,
            "cmd": "attach",
            "window_id": window_id,
            "cols": cols,
            "rows": rows,
        },
    ):
        _last_attach_error = "failed to send attach request to daemon"
        sock.close()
        return -1
    first = recv_frame(sock)
    if not first or first[0] != FRAME_JSON:
        _last_attach_error = "daemon closed connection during attach"
        sock.close()
        return -1
    ack = json.loads(first[1].decode("utf-8"))
    if not ack.get("ok"):
        _last_attach_error = str(ack.get("error") or "daemon rejected attach")
        sock.close()
        return -1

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

    def _write_out(data_bytes: bytes) -> None:
        view = memoryview(data_bytes)
        sent = 0
        written = wintypes.DWORD(0)
        while sent < len(data_bytes):
            chunk = bytes(view[sent:])
            ok = k32.WriteFile(h_stdout, chunk, len(chunk), ctypes.byref(written), None)
            if not ok or written.value == 0:
                break
            sent += written.value

    # Clear current screen cleanly before replaying the session output
    _write_out(b"\x1b[0m\x1b[2J\x1b[H\x1b[?25h")

    stop_evt = threading.Event()
    ansi_lock = threading.Lock()
    ansi_ring = bytearray()
    exited_info: dict[str, Any] = {}

    def _net_reader() -> None:
        sock.settimeout(None)
        while not stop_evt.is_set():
            frame = recv_frame(sock)
            if frame is None:
                break
            ftype, fdata = frame
            if ftype == FRAME_DATA:
                with ansi_lock:
                    ansi_ring.extend(fdata)
                    if len(ansi_ring) > 32768:
                        del ansi_ring[:-32768]
                _write_out(fdata)
            elif ftype == FRAME_JSON:
                try:
                    ev = json.loads(fdata.decode("utf-8"))
                except Exception:
                    continue
                if ev.get("event") == "exited":
                    exited_info.update(ev)
                    break
        stop_evt.set()
        try:
            k32.CancelIoEx(h_stdin, None)
        except Exception:
            pass

    def _resize_watcher() -> None:
        last = (cols, rows)
        while not stop_evt.wait(0.15):
            info = win_ctrl._CONSOLE_SCREEN_BUFFER_INFO()
            if k32.GetConsoleScreenBufferInfo(h_stdout, ctypes.byref(info)):
                nc = max(20, int(info.srWindow.Right - info.srWindow.Left + 1))
                nr = max(5, int(info.srWindow.Bottom - info.srWindow.Top + 1))
                if (nc, nr) != last:
                    last = (nc, nr)
                    send_json(sock, {"cmd": "resize", "cols": nc, "rows": nr})

    t_net = threading.Thread(target=_net_reader, daemon=True)
    t_rsz = threading.Thread(target=_resize_watcher, daemon=True)
    t_net.start()
    t_rsz.start()

    try:
        buf = ctypes.create_string_buffer(4096)
        n_read = wintypes.DWORD(0)
        while not stop_evt.is_set():
            ok = k32.ReadFile(h_stdin, buf, 4096, ctypes.byref(n_read), None)
            if not ok or n_read.value == 0:
                if stop_evt.is_set():
                    break
                time.sleep(0.01)
                continue
            chunk = buf.raw[: n_read.value]
            nav = win_ctrl.classify_nav_key(chunk)
            if nav == "alt_left":
                send_json(sock, {"cmd": "detach"})
                break
            if nav == "left":
                ctx = win_ctrl._read_console_prompt_context(k32, h_stdout)
                if ctx is not None:
                    with ansi_lock:
                        recent_str = ansi_ring.decode("utf-8", errors="replace")
                    if win_ctrl.is_empty_prompt_lines(*ctx[:5], recent_ansi=recent_str, col2_attr=ctx[5]):
                        send_json(sock, {"cmd": "detach"})
                        break
            if not send_frame(sock, FRAME_DATA, chunk):
                break
    finally:
        stop_evt.set()
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
        t_net.join(timeout=1.0)
        t_rsz.join(timeout=0.5)

        # If the session crashed right after launch, pause briefly so the error is readable
        rc_val = exited_info.get("rc")
        elapsed_val = float(exited_info.get("elapsed") or 99.0)
        if rc_val is not None and int(rc_val) != 0 and elapsed_val < 5.0:
            _write_out(
                b"\x1b[?9001l\x1b[?1004l\x1b[?2004l\x1b[<u"
                b"\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[0m\x1b[?25h"
            )
            k32.SetConsoleMode(h_stdin, orig_in_mode.value)
            k32.SetConsoleMode(h_stdout, orig_out_mode.value)
            msg = (
                f"\r\n[agym] '{exited_info.get('cmd', 'agy')}' exited with status {rc_val} "
                f"after {int(elapsed_val)}s.\r\n[agym] Press Enter to return to Session Manager.\r\n"
            )
            _write_out(msg.encode("utf-8", errors="replace"))
            try:
                input()
            except EOFError:
                pass
        else:
            # Reset Win32-Input-Mode (?9001l), focus/paste/mouse/kitty modes & cursor before returning to Textual TUI
            _write_out(
                b"\x1b[?9001l\x1b[?1004l\x1b[?2004l\x1b[<u"
                b"\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[0m\x1b[?25h"
            )
            k32.SetConsoleMode(h_stdin, orig_in_mode.value)
            k32.SetConsoleMode(h_stdout, orig_out_mode.value)

        if orig_in_cp:
            k32.SetConsoleCP(orig_in_cp)
        if orig_out_cp:
            k32.SetConsoleOutputCP(orig_out_cp)

    return int(exited_info.get("rc") or 0)
