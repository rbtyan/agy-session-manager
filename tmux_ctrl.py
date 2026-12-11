"""Session backend controller for AGY Session Manager.

Uses dedicated tmux (`-L agym`) on Linux/macOS, and delegates to the native
Windows controller (`win_ctrl`) on Windows when not running inside tmux.
"""

from __future__ import annotations

import dataclasses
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
from typing import Callable, Optional

TMUX_SOCKET = os.environ.get("AGYM_TMUX_SOCKET") or "agym"
TMUX_SESSION = "main"
MANAGER_WINDOW = "manager"

AGYM_LAUNCHER = Path(__file__).resolve().parent / "agym"
BG_LOG_DIR = Path.home() / ".cache" / "agy-session-manager" / "bg"
BG_LOG_KEEP = 50


def use_windows_backend() -> bool:
    """Return True when running natively on Windows outside tmux."""
    override = (os.environ.get("AGYM_BACKEND") or "").strip().lower()
    if override == "tmux":
        return False
    if override == "windows":
        return True
    return sys.platform == "win32" and not os.environ.get("TMUX")


def backend_kind() -> str:
    """Return 'tmux', 'windows_inline', 'windows_wt', or 'windows_console'."""
    if not use_windows_backend():
        return "tmux"
    import win_ctrl

    mode = win_ctrl.detect_terminal_mode()
    if mode == "wt":
        return "windows_wt"
    if mode == "console":
        return "windows_console"
    return "windows_inline"


def supports_live_input() -> bool:
    """Return True if the active backend can inject text directly into live session panes."""
    return backend_kind() in ("tmux", "windows_inline")


def pop_pending_attach() -> Optional[str]:
    if not use_windows_backend():
        return None
    import win_ctrl

    return win_ctrl.pop_pending_attach()


def attach_inline(window_id: str) -> int:
    if not use_windows_backend():
        return 1
    import win_daemon

    return win_daemon.attach_session(window_id)

WAITING_PROMPT_RE = re.compile(
    r"(?:"
    r"allow\s+once|always\s+allow|allow\s+for\s+this|allow\s+all|yes,\s*allow"
    r"|approve\s+this|requires\s+approval|permission\s+(?:required|request|prompt)"
    r"|do\s+you\s+want\s+to\s+(?:proceed|allow|run|continue|approve)"
    r"|enter\s+to\s+confirm|esc\s+to\s+(?:cancel|deny|reject)"
    r"|\[[yY]/[nN]\]\s*$|\([yY]/[nN]\)\s*$"
    r")",
    re.IGNORECASE,
)


@dataclasses.dataclass
class TmuxSessionWindow:
    window_id: str
    window_name: str
    conv_id: str
    cwd: str
    title: str
    pane_dead: bool = False
    waiting_for_user: bool = False
    pane_id: str = ""
    window_panes: int = 1
    pane_pid: int = 0
    created_at: float = 0.0


def _run_tmux(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.pop("TMUX", None)
    return subprocess.run(
        ["tmux", "-L", TMUX_SOCKET, *args],
        capture_output=True,
        text=True,
        env=env,
        check=check,
    )


def list_session_windows() -> list[TmuxSessionWindow]:
    """Return all active agy session panes/windows (excluding the manager window)."""
    if use_windows_backend():
        import win_ctrl

        windows: list[TmuxSessionWindow] = []
        for st in win_ctrl.list_session_windows():
            wid = str(st.get("window_id") or "")
            if not wid:
                continue
            windows.append(
                TmuxSessionWindow(
                    window_id=wid,
                    window_name=str(st.get("window_name") or wid),
                    conv_id=str(st.get("conv_id") or ""),
                    cwd=str(st.get("cwd") or ""),
                    title=str(st.get("title") or ""),
                    pane_dead=False,
                    waiting_for_user=False,
                    pane_id=wid,
                    window_panes=int(st.get("window_panes") or 1),
                    pane_pid=int(st.get("child_pid") or st.get("pid") or 0),
                    created_at=float(st.get("created_at") or 0.0),
                )
            )
        return windows

    fmt = "#{window_id}\t#{window_name}\t#{pane_id}\t#{window_panes}\t#{@agy_conv_id}\t#{@agy_cwd}\t#{@agy_title}\t#{pane_dead}\t#{pane_pid}"
    res = _run_tmux("list-panes", "-s", "-t", TMUX_SESSION, "-F", fmt)
    if res.returncode != 0:
        return []

    windows: list[TmuxSessionWindow] = []
    for line in res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 9:
            continue
        wid, wname, pid, wpanes, cid, cwd, title, dead, ppid = parts[:9]
        if wname == MANAGER_WINDOW:
            continue
        try:
            pane_count = int(wpanes.strip() or "1")
        except ValueError:
            pane_count = 1
        try:
            pane_pid = int(ppid.strip() or "0")
        except ValueError:
            pane_pid = 0
        windows.append(
            TmuxSessionWindow(
                window_id=wid,
                window_name=wname,
                conv_id=cid.strip(),
                cwd=cwd.strip(),
                title=title.strip(),
                pane_dead=(dead.strip() == "1"),
                pane_id=pid.strip(),
                window_panes=pane_count,
                pane_pid=pane_pid,
            )
        )
    return windows


def link_window(w: TmuxSessionWindow, conversation_id: str) -> None:
    """Tag a pane (and its window, when it is the only pane) with the conversation it runs."""
    if use_windows_backend():
        import win_ctrl

        if w.window_id:
            win_ctrl.link_window(w.window_id, conversation_id)
        w.conv_id = conversation_id
        return
    if w.pane_id:
        _run_tmux("set-option", "-p", "-t", w.pane_id, "@agy_conv_id", conversation_id)
    if w.window_id and w.window_panes <= 1:
        _run_tmux("set-option", "-w", "-t", w.window_id, "@agy_conv_id", conversation_id)
    w.conv_id = conversation_id


def _wrap_agy_command(agy_cmd: str) -> str:
    """Run agy through `agym __run` so a failed launch stays on screen instead of vanishing."""
    if AGYM_LAUNCHER.is_file():
        return f"{shlex.quote(str(AGYM_LAUNCHER))} __run {agy_cmd}"
    return agy_cmd


def select_window(window_id: str, pane_id: str = "") -> bool:
    if use_windows_backend():
        import win_ctrl

        return win_ctrl.select_window(window_id)
    res = _run_tmux("select-window", "-t", window_id)
    if res.returncode != 0:
        return False
    if pane_id:
        _run_tmux("select-pane", "-t", pane_id)
    return True


def select_manager() -> bool:
    if use_windows_backend():
        import win_ctrl

        return win_ctrl.focus_manager()
    res = _run_tmux("select-window", "-t", f"{TMUX_SESSION}:{MANAGER_WINDOW}")
    return res.returncode == 0


def register_manager_window() -> None:
    """Register the Session Manager window/tab on Windows so sessions can jump back."""
    if use_windows_backend():
        import win_ctrl

        win_ctrl.register_manager_window()


def _spawn_conversation_window(
    conversation_id: str,
    cwd: str,
    title: str = "",
    detached: bool = False,
) -> Optional[tuple[str, str]]:
    """Spawn a new tmux window running `agy --conversation <id>` and tag its pane."""
    target_cwd = cwd if (cwd and Path(cwd).is_dir()) else str(Path.home())
    short_id = conversation_id[:8]
    wname = f"s-{short_id}"
    cmd = _wrap_agy_command(f"agy --conversation {shlex.quote(conversation_id)}")

    args = ["new-window"]
    if detached:
        args.append("-d")
    args.extend([
        "-t",
        TMUX_SESSION,
        "-n",
        wname,
        "-c",
        target_cwd,
        "-P",
        "-F",
        "#{window_id}\t#{pane_id}",
        cmd,
    ])
    res = _run_tmux(*args)
    if res.returncode != 0:
        return None

    out = res.stdout.strip().split("\t")
    wid = out[0] if out else ""
    pid = out[1] if len(out) > 1 else ""
    if wid:
        _run_tmux("set-option", "-w", "-t", wid, "@agy_conv_id", conversation_id)
        _run_tmux("set-option", "-w", "-t", wid, "@agy_cwd", target_cwd)
        if title:
            _run_tmux("set-option", "-w", "-t", wid, "@agy_title", title)
    if pid:
        _run_tmux("set-option", "-p", "-t", pid, "@agy_conv_id", conversation_id)
        _run_tmux("set-option", "-p", "-t", pid, "@agy_cwd", target_cwd)
        if title:
            _run_tmux("set-option", "-p", "-t", pid, "@agy_title", title)
    return (wid, pid) if wid else None


def open_or_resume_session(
    conversation_id: str,
    cwd: str,
    title: str = "",
) -> bool:
    """Switch to existing window/pane for conversation_id, or spawn one."""
    if use_windows_backend():
        import win_ctrl

        return win_ctrl.open_or_resume_session(conversation_id, cwd, title)
    for w in list_session_windows():
        if w.conv_id == conversation_id:
            return select_window(w.window_id, w.pane_id)

    return _spawn_conversation_window(conversation_id, cwd, title, detached=False) is not None


def open_split_view(
    sess_a: tuple[str, str, str],
    sess_b: tuple[str, str, str],
) -> bool:
    """Place two sessions side-by-side (tmux split panes, WT split panes, or tiled consoles).

    Each argument is (conversation_id, cwd, title). Reuses existing panes/windows if open.
    """
    if use_windows_backend():
        import win_ctrl

        return win_ctrl.open_split_view(sess_a, sess_b)
    cid_a, cwd_a, title_a = sess_a
    cid_b, cwd_b, title_b = sess_b
    if not cid_a or not cid_b or cid_a == cid_b:
        return False

    existing = {w.conv_id: w for w in list_session_windows() if w.conv_id}

    def _ensure(cid: str, cwd: str, title: str) -> Optional[tuple[str, str]]:
        w = existing.get(cid)
        if w and w.window_id:
            if w.pane_id:
                _run_tmux("set-option", "-p", "-t", w.pane_id, "@agy_conv_id", cid)
                _run_tmux("set-option", "-p", "-t", w.pane_id, "@agy_cwd", w.cwd or cwd)
                if title or w.title:
                    _run_tmux("set-option", "-p", "-t", w.pane_id, "@agy_title", title or w.title)
            return (w.window_id, w.pane_id or w.window_id)
        return _spawn_conversation_window(cid, cwd, title, detached=True)

    a = _ensure(cid_a, cwd_a, title_a)
    if a is None:
        return False
    b = _ensure(cid_b, cwd_b, title_b)
    if b is None:
        return False

    win_a, pane_a = a
    win_b, pane_b = b
    if win_a == win_b:
        _run_tmux("select-layout", "-t", win_a, "even-horizontal")
        return select_window(win_a, pane_a)

    join_res = _run_tmux("join-pane", "-h", "-s", pane_b, "-t", pane_a)
    if join_res.returncode != 0:
        return False
    _run_tmux("select-layout", "-t", win_a, "even-horizontal")
    _run_tmux("rename-window", "-t", win_a, "split")
    return select_window(win_a, pane_a)


def unsplit_pane(pane_id: str) -> bool:
    """Break a pane out of a split window into its own detached window."""
    if use_windows_backend():
        return False
    if not pane_id:
        return False
    res = _run_tmux("break-pane", "-d", "-s", pane_id)
    return res.returncode == 0


def spawn_new_session(cwd: str, extra_args: str = "", initial_prompt: str = "") -> bool:
    """Spawn a brand-new agy session in a new window or tab."""
    if use_windows_backend():
        import win_ctrl

        return win_ctrl.spawn_new_session(cwd, extra_args=extra_args, initial_prompt=initial_prompt)
    target_cwd = cwd if (cwd and Path(cwd).is_dir()) else str(Path.home())
    # Generate unique placeholder name
    existing = {w.window_name for w in list_session_windows()}
    idx = 1
    while f"new-{idx}" in existing:
        idx += 1
    wname = f"new-{idx}"
    prompt = initial_prompt.strip()
    tokens: list[str] = ["agy"]
    raw_fallback = ""
    if extra_args.strip():
        try:
            tokens.extend(shlex.split(extra_args))
        except ValueError:
            raw_fallback = extra_args.strip()
    if prompt:
        tokens.append(f"--prompt-interactive={prompt}")

    if raw_fallback:
        if prompt:
            cmd = f"agy {raw_fallback} {shlex.quote(f'--prompt-interactive={prompt}')}"
        else:
            cmd = f"agy {raw_fallback}"
    else:
        cmd = shlex.join(tokens)
    cmd = _wrap_agy_command(cmd)

    res = _run_tmux(
        "new-window",
        "-t",
        TMUX_SESSION,
        "-n",
        wname,
        "-c",
        target_cwd,
        "-P",
        "-F",
        "#{window_id}\t#{pane_id}",
        cmd,
    )
    if res.returncode != 0:
        return False

    out = res.stdout.strip().split("\t")
    wid = out[0] if out else ""
    pid = out[1] if len(out) > 1 else ""
    if prompt:
        one_line = " ".join(prompt.splitlines()).strip()
        new_title = (one_line[:39] + "…") if len(one_line) > 40 else one_line
    else:
        new_title = f"New Session ({Path(target_cwd).name})"
    if wid:
        _run_tmux("set-option", "-w", "-t", wid, "@agy_conv_id", "")
        _run_tmux("set-option", "-w", "-t", wid, "@agy_cwd", target_cwd)
        _run_tmux("set-option", "-w", "-t", wid, "@agy_title", new_title)
    if pid:
        _run_tmux("set-option", "-p", "-t", pid, "@agy_conv_id", "")
        _run_tmux("set-option", "-p", "-t", pid, "@agy_cwd", target_cwd)
        _run_tmux("set-option", "-p", "-t", pid, "@agy_title", new_title)
    return True


def kill_window(window_id: str, pane_id: str = "") -> bool:
    if use_windows_backend():
        import win_ctrl

        return win_ctrl.kill_window(window_id)
    if pane_id:
        res = _run_tmux("kill-pane", "-t", pane_id)
        if res.returncode == 0:
            return True
    res = _run_tmux("kill-window", "-t", window_id)
    return res.returncode == 0


def set_window_title(window_id: str, title: str, pane_id: str = "") -> None:
    if use_windows_backend():
        import win_ctrl

        win_ctrl.set_window_title(window_id, title)
        return
    _run_tmux("set-option", "-w", "-t", window_id, "@agy_title", title)
    if pane_id:
        _run_tmux("set-option", "-p", "-t", pane_id, "@agy_title", title)


def send_text_to_window(window_id: str, text: str, submit: bool = True) -> bool:
    """Deliver text into a live agy window/ConPTY safely using bracketed paste."""
    if use_windows_backend():
        import win_ctrl

        return win_ctrl.send_text_to_window(window_id, text, submit=submit)
    if not text or not text.strip():
        return False
    # Exit tmux copy-mode if the target pane is currently scrolled back
    _run_tmux("send-keys", "-t", window_id, "-X", "cancel")

    buf_name = f"agym_msg_{uuid.uuid4().hex[:8]}"
    env = os.environ.copy()
    env.pop("TMUX", None)
    try:
        load_res = subprocess.run(
            ["tmux", "-L", TMUX_SOCKET, "load-buffer", "-b", buf_name, "-"],
            input=text,
            capture_output=True,
            text=True,
            env=env,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if load_res.returncode != 0:
        return False

    paste_res = _run_tmux("paste-buffer", "-p", "-r", "-d", "-b", buf_name, "-t", window_id)
    if paste_res.returncode != 0:
        _run_tmux("delete-buffer", "-b", buf_name)
        return False

    if submit:
        # Small pause lets the target TUI process bracketed paste before Enter
        time.sleep(0.15 if (len(text) > 200 or "\n" in text) else 0.08)
        enter_res = _run_tmux("send-keys", "-t", window_id, "Enter")
        return enter_res.returncode == 0
    return True


def _prune_bg_logs() -> None:
    try:
        logs = sorted(BG_LOG_DIR.glob("*.log"), key=lambda q: q.stat().st_mtime)
    except OSError:
        return
    for old in logs[:-BG_LOG_KEEP]:
        try:
            old.unlink()
        except OSError:
            pass


def send_background_prompt(
    conversation_id: str,
    cwd: str,
    text: str,
    on_exit: Optional[Callable[[int, str], None]] = None,
) -> bool:
    """Run a single non-interactive turn on a history session in the background.

    Output goes to a log file under BG_LOG_DIR. `on_exit(returncode, log_path)` is
    called from a helper thread once the turn finishes.
    """
    if not conversation_id or not text or not text.strip():
        return False
    target_cwd = cwd if (cwd and Path(cwd).is_dir()) else str(Path.home())
    env = os.environ.copy()
    env.pop("TMUX", None)
    log_path = BG_LOG_DIR / f"{conversation_id[:8]}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}.log"
    log_f = None
    try:
        BG_LOG_DIR.mkdir(parents=True, exist_ok=True)
        _prune_bg_logs()
        log_f = open(log_path, "wb")
    except OSError:
        log_f = None
    agy_cmd = shutil.which("agy") or "agy"
    if sys.platform == "win32" and agy_cmd == "agy":
        import win_ctrl

        agy_cmd = win_ctrl._find_agy_exe()
    popen_kwargs: dict[str, object] = {
        "cwd": target_cwd,
        "stdin": subprocess.DEVNULL,
        "stdout": log_f if log_f is not None else subprocess.DEVNULL,
        "stderr": subprocess.STDOUT if log_f is not None else subprocess.DEVNULL,
        "env": env,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(
            [agy_cmd, "--conversation", conversation_id, f"--print={text}"],
            **popen_kwargs,
        )
    except OSError:
        if log_f is not None:
            log_f.close()
        return False
    finally_log = log_f

    def _wait() -> None:
        rc = proc.wait()
        if finally_log is not None:
            finally_log.close()
        if on_exit is not None:
            try:
                on_exit(rc, str(log_path) if finally_log is not None else "")
            except Exception:
                pass

    threading.Thread(target=_wait, daemon=True).start()
    return True


def capture_pane(window_id: str, lines: int = 35) -> str:
    if use_windows_backend():
        import win_ctrl

        return win_ctrl.capture_pane(window_id, lines=lines)
    res = _run_tmux("capture-pane", "-p", "-t", window_id, "-S", f"-{lines}")
    if res.returncode != 0:
        return ""
    return res.stdout.rstrip()


def detect_waiting_prompt(window_id: str) -> bool:
    """Return True if the bottom of a pane/ConPTY shows a permission/confirmation prompt."""
    text = capture_pane(window_id, lines=14)
    if not text:
        return False
    non_empty = [ln.strip() for ln in text.splitlines() if ln.strip()]
    tail = non_empty[-10:]
    for line in tail:
        if WAITING_PROMPT_RE.search(line):
            return True
    return False


def detach_client() -> bool:
    if use_windows_backend():
        return False
    res = _run_tmux("detach-client")
    return res.returncode == 0


def kill_server() -> None:
    if use_windows_backend():
        import win_ctrl

        win_ctrl.kill_server()
        return
    _run_tmux("kill-server")


def get_launch_cwd() -> str:
    if use_windows_backend():
        env_cwd = os.environ.get("AGYM_LAUNCH_CWD", "")
        if env_cwd and Path(env_cwd).is_dir():
            return env_cwd
        return os.getcwd()
    res = _run_tmux("show-option", "-gv", "@agym_launch_cwd")
    val = res.stdout.strip()
    if val and Path(val).is_dir():
        return val
    return os.environ.get("AGYM_LAUNCH_CWD", os.getcwd())
