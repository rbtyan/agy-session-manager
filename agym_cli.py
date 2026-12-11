#!/usr/bin/env python3
"""Cross-platform CLI entrypoint for AGY Session Manager (primary launcher on Windows)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


HELP_TEXT = """\
agym - AGY Session Manager

Usage:
  agym                  Open the interactive Session Manager TUI
  agym -l, --list       List recent AGY sessions in plain text
  agym -v, --version    Show version and git commit info
  agym update [--check] Pull latest updates (or --check only)
  agym kill             Stop all managed AGY session windows/tabs
  agym -h, --help       Show this help

Shortcuts inside an agy session:
  ← (empty input)       Return to Session Manager (passes through normally when typing)
  Alt+←                 Return to Session Manager (instant, anytime)

Shortcuts inside Session Manager:
  Enter             Open / resume / focus session (or expand / collapse workspace group)
  ← / →             Collapse / expand workspace group (or jump to parent group)
  Space             Toggle multi-select on session (or all sessions in workspace group)
  a                 Select all / clear selection
  d / Delete        Delete highlighted (or multi-selected): press d again to confirm, Esc to cancel
  m                 Send a message or broadcast to selected session(s)
  c                 Cross-session context handover (editable summary)
  w                 Jump to next session waiting for permission/confirmation (⚠)
  v                 Side-by-side split view (select 2 sessions, or pick 2nd in modal)
  g                 Toggle grouping by workspace directory (on by default; combines with t)
  t                 Toggle fork/subagent tree view (works inside workspace groups too)
  i                 Focus bottom quick-chat input (auto-targets highlighted workspace)
  n / N             n = new session modal (known workspaces + Tab completion); N = instant new in target workspace
  k                 Close an active background session window (press k again to confirm)
  r                 Rename session (synced to AGY annotations & DB)
  p                 Pin / unpin session or workspace group
  /                 Search sessions (title, workspace, and FTS5 full-text)
  Tab               Toggle All Workspaces / Highlighted Workspace
  l                 Toggle UI language (English / Traditional Chinese; auto-detected by default)
  u                 Check for / install updates
  q                 Exit prompt: q = leave sessions running, k = close all & exit, Esc = cancel

Environment:
  AGYM_LANG=en|zh                 Override auto-detected UI language
  AGYM_NO_UPDATE_CHECK=1          Disable automatic background update checks
  AGYM_WIN_TERMINAL=inline|wt|console
                                  Windows mode: inline (default, same terminal + persistent
                                  background daemon), wt (Windows Terminal tabs), or console
"""


def _ensure_utf8_stdio() -> None:
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    args = list(sys.argv[1:] if argv is None else argv)

    if args and args[0] == "__daemon":
        import win_daemon

        sock_name = os.environ.get("AGYM_TMUX_SOCKET") or "agym"
        if len(args) >= 3 and args[1] == "--socket":
            sock_name = args[2]
        elif len(args) >= 2 and args[1].startswith("--socket="):
            sock_name = args[1].split("=", 1)[1]
        return win_daemon.WinDaemonServer(socket_name=sock_name).serve_forever()

    if args and args[0] == "__attach":
        import win_daemon

        if len(args) < 2:
            print("[agym] Missing <window_id> for __attach", file=sys.stderr)
            return 2
        wid = args[1]
        sock_name = None
        if len(args) >= 4 and args[2] == "--socket":
            sock_name = args[3]
        return win_daemon.attach_session(wid, socket_name=sock_name)

    if args and args[0] == "__run":
        import win_ctrl

        state_arg = ""
        if len(args) >= 3 and args[1] == "--state":
            state_arg = args[2]
        elif len(args) >= 2 and args[1].startswith("--state="):
            state_arg = args[1].split("=", 1)[1]
        if not state_arg:
            print("[agym] Missing --state <path> for __run", file=sys.stderr)
            return 2
        return win_ctrl.run_managed_session(Path(state_arg))

    cmd = args[0] if args else ""
    if cmd in ("-h", "--help"):
        print(HELP_TEXT, end="")
        return 0

    if cmd in ("-v", "--version", "version"):
        import tmux_ctrl
        import version

        info = version.get_local_version_info()
        print(f"agym {info.full_label()} [{tmux_ctrl.backend_kind()}]")
        return 0

    if cmd in ("update", "--update", "upgrade"):
        import version

        check_only = "--check" in args[1:] or "-c" in args[1:]
        if check_only:
            st = version.check_for_updates(force=True)
            if st.error:
                print(f"agym {st.local.full_label()} — update check failed: {st.error}", file=sys.stderr)
                return 1
            if st.update_available:
                print(
                    f"Update available: {st.local.short_label()} -> {st.remote_short}\n"
                    "Run 'agym update' to install."
                )
            else:
                print(f"Already up to date: {st.local.full_label()}")
            return 0
        ok, msg, _changed = version.run_update()
        print(msg, file=(sys.stdout if ok else sys.stderr))
        return 0 if ok else 1

    if cmd in ("-l", "--list"):
        import data

        for s in data.fetch_sessions(limit=25):
            st = s.state_kind.upper().ljust(11)
            rel = data.format_relative_time(s.last_modified_ts).rjust(7)
            print(
                f"{s.conversation_id[:8]}  {st}  {rel}  {s.display_title}  "
                f"[{data.shorten_path(s.workspace_path, 35)}]"
            )
        return 0

    if cmd in ("kill", "kill-server"):
        import tmux_ctrl

        tmux_ctrl.kill_server()
        print("Stopped agym server.")
        return 0

    if cmd:
        print(f"Unknown command: {cmd}\nRun 'agym --help' for usage.", file=sys.stderr)
        return 2

    os.environ.setdefault("AGYM_LAUNCH_CWD", os.getcwd())
    import tui

    tui.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
