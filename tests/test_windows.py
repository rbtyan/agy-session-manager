"""Cross-platform & Windows-specific tests for AGY Session Manager."""

from __future__ import annotations

import ctypes
import os
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from textual.content import Content  # noqa: E402
import agym_cli  # noqa: E402
import data  # noqa: E402
import tmux_ctrl  # noqa: E402
import tui  # noqa: E402
import version  # noqa: E402
import win_ctrl  # noqa: E402
import win_daemon  # noqa: E402


class WindowsPathAndUriTests(unittest.TestCase):
    def test_parse_windows_file_uris(self) -> None:
        raw_upper = '["file:///D:/github/agy-session-manager"]'
        raw_encoded = '["file:///d%3A/github/my%20repo"]'
        raw_localhost = '["file://localhost/C:/Users/rbt/proj"]'
        self.assertEqual(data.parse_workspace_uri("[]"), "")
        self.assertEqual(data.parse_workspace_uri('["", ""]'), "")
        if os.name == "nt":
            self.assertEqual(data.parse_workspace_uri(raw_upper), r"D:\github\agy-session-manager")
            self.assertEqual(data.parse_workspace_uri(raw_encoded), r"D:\github\my repo")
            self.assertEqual(data.parse_workspace_uri(raw_localhost), r"C:\Users\rbt\proj")
            self.assertEqual(data.parse_workspace_uri('["file:///d:"]'), "D:\\")
            self.assertEqual(data.normalize_workspace_path("d:"), "D:\\")
        else:
            self.assertEqual(data.parse_workspace_uri(raw_upper), "D:/github/agy-session-manager")
            self.assertEqual(data.parse_workspace_uri(raw_encoded), "d:/github/my repo")
            self.assertEqual(data.parse_workspace_uri(raw_localhost), "C:/Users/rbt/proj")

    def test_shorten_path_backslashes_and_unc(self) -> None:
        long_win = r"D:\very\deeply\nested\workspace\project_alpha\sub_module"
        short = data.shorten_path(long_win, max_len=36)
        self.assertLessEqual(len(short), 36)
        self.assertIn("sub_module", short)
        self.assertTrue(short.startswith("D:\\...\\"))

        unc = r"\\wsl.localhost\Ubuntu\home\rbt\projects\my_app"
        short_unc = data.shorten_path(unc, max_len=36)
        self.assertLessEqual(len(short_unc), 36)
        self.assertTrue(short_unc.startswith("\\\\wsl.localhost\\...\\"))
        self.assertIn("my_app", short_unc)

    def test_markup_helper_no_trailing_backslash_tag_leak(self) -> None:
        # Regression: Textual Content.from_markup turns `[color]D:\\[/]` into literal `D:\[/]`
        drive_root = "D:\\"
        rendered = Content.from_rich_text(tui._mk(f"[#94a3b8]{tui.escape(drive_root)}[/]"))
        self.assertEqual(rendered.plain, "D:\\")
        self.assertNotIn("[/]", rendered.plain)

    def test_split_workspace_label_shows_full_path(self) -> None:
        if os.name == "nt":
            self.assertEqual(tui._split_workspace_label(r"D:\github"), ("github", r"D:\github"))
            self.assertEqual(tui._split_workspace_label("D:\\"), ("D:\\", ""))
            self.assertEqual(
                tui._split_workspace_label(r"D:\github\agy-session-manager"),
                ("agy-session-manager", r"D:\github\agy-session-manager"),
            )

    def test_windows_case_insensitive_workspace_grouping(self) -> None:
        if os.name != "nt":
            return
        s1 = data.SessionInfo("c1", "A", "", 1, "", 100.0, r"D:\NoSuchDir\Proj", "CASCADE_RUN_STATUS_IDLE", False)
        s2 = data.SessionInfo("c2", "B", "", 1, "", 200.0, r"d:\nosuchdir\proj", "CASCADE_RUN_STATUS_IDLE", False)
        groups = data.group_sessions_by_workspace([s1, s2])
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].total_count, 2)

    def test_list_dir_completions_windows_style(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "AlphaProj").mkdir()
            (root / "BetaProj").mkdir()
            prefix = str(root) + os.sep + ("alp" if os.name == "nt" else "Alp")
            parent, name_prefix, matches = tui.list_dir_completions(prefix)
            self.assertEqual(matches, ["AlphaProj"])
            self.assertTrue(parent.endswith(os.sep))
            self.assertEqual(name_prefix, "alp" if os.name == "nt" else "Alp")


class WinCtrlUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_dir = win_ctrl.WIN_SESSIONS_DIR
        win_ctrl.WIN_SESSIONS_DIR = Path(self._tmp.name) / "win_sessions"

    def tearDown(self) -> None:
        win_ctrl.WIN_SESSIONS_DIR = self._orig_dir
        self._tmp.cleanup()

    def test_split_extra_args_preserves_windows_backslashes(self) -> None:
        args = win_ctrl._split_extra_args(r'--add-dir C:\Users\rbt\proj --mode "plan"')
        self.assertEqual(args, ["--add-dir", r"C:\Users\rbt\proj", "--mode", "plan"])

    def test_state_registry_lists_alive_and_prunes_dead(self) -> None:
        win_ctrl.WIN_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        alive_path = win_ctrl._state_path("win-alive")
        dead_path = win_ctrl._state_path("win-dead")
        win_ctrl._write_state(
            alive_path,
            {
                "window_id": "win-alive",
                "window_name": "s-11111111",
                "conv_id": "11111111",
                "cwd": self._tmp.name,
                "title": "Alive",
                "pid": os.getpid(),
                "child_pid": 0,
                "hwnd": 0,
                "mode": "console",
                "created_at": time.time(),
            },
        )
        win_ctrl._write_state(
            dead_path,
            {
                "window_id": "win-dead",
                "window_name": "s-22222222",
                "conv_id": "22222222",
                "cwd": self._tmp.name,
                "title": "Dead",
                "pid": 99999999,
                "child_pid": 0,
                "hwnd": 0,
                "mode": "console",
                "created_at": time.time() - 60,
            },
        )
        with (
            mock.patch.dict(os.environ, {"AGYM_WIN_TERMINAL": "console"}),
            mock.patch.object(win_ctrl, "_is_pid_alive", side_effect=lambda p: p == os.getpid()),
        ):
            listed = win_ctrl.list_session_windows()
            self.assertEqual([s["window_id"] for s in listed], ["win-alive"])
            self.assertFalse(dead_path.exists())

            win_ctrl.link_window("win-alive", "new-cid-99")
            win_ctrl.set_window_title("win-alive", "Renamed")
        updated = win_ctrl._read_state(alive_path)
        self.assertIsNotNone(updated)
        self.assertEqual(updated["conv_id"], "new-cid-99")
        self.assertEqual(updated["title"], "Renamed")

    def test_cli_help_exits_zero(self) -> None:
        self.assertEqual(agym_cli.main(["--help"]), 0)

    def test_cli_version_exits_zero(self) -> None:
        self.assertEqual(agym_cli.main(["--version"]), 0)

    def test_empty_prompt_detection_matches_double_left_rules(self) -> None:
        border = "────────────────────────────────────────"
        # Bare '>' inside prompt box at col 2 -> empty
        self.assertTrue(win_ctrl.is_empty_prompt_lines(2, 10, border, ">   ", border))
        # Styled dim placeholder -> empty
        ansi_dim = "\x1b[2mAccept-edits mode: type a message\x1b[0m"
        self.assertTrue(
            win_ctrl.is_empty_prompt_lines(
                2, 10, border, "> Accept-edits mode: type a message", border, recent_ansi=ansi_dim
            )
        )
        # Muted RGB placeholder -> empty
        ansi_gray = "\x1b[38;2;120;120;130mAsk anything...\x1b[0m"
        self.assertTrue(
            win_ctrl.is_empty_prompt_lines(
                2, 10, border, "> Ask anything...", border, recent_ansi=ansi_gray
            )
        )
        # Fallback dark-gray console attribute -> empty
        self.assertTrue(
            win_ctrl.is_empty_prompt_lines(
                2, 10, border, "> Placeholder", border, recent_ansi="", col2_attr=0x08
            )
        )
        # Typed user text (no dim SGR, normal bright attribute) -> NOT empty
        self.assertFalse(
            win_ctrl.is_empty_prompt_lines(
                2, 10, border, "> hello world", border, recent_ansi="\x1b[0m> hello world", col2_attr=0x07
            )
        )
        # Slash command -> NOT empty
        self.assertFalse(
            win_ctrl.is_empty_prompt_lines(
                2, 10, border, "> /help", border, recent_ansi="\x1b[2m/help"
            )
        )
        # Cursor past prompt start -> NOT empty
        self.assertFalse(win_ctrl.is_empty_prompt_lines(5, 10, border, "> ", border))
        # Missing horizontal box borders -> NOT empty
        self.assertFalse(win_ctrl.is_empty_prompt_lines(2, 10, "plain text", "> ", "plain text"))
        # AGY built-in mode placeholder even without SGR color codes -> empty
        self.assertTrue(
            win_ctrl.is_empty_prompt_lines(
                2,
                12,
                border,
                "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
                border,
            )
        )

    def test_classify_nav_key_vt_and_win32_input_mode(self) -> None:
        self.assertEqual(win_ctrl.classify_nav_key(b"\x1b[D"), "left")
        self.assertEqual(win_ctrl.classify_nav_key(b"\x1bOD"), "left")
        self.assertEqual(win_ctrl.classify_nav_key(b"\x1b[1;3D"), "alt_left")
        self.assertEqual(win_ctrl.classify_nav_key(b"\x1b\x1b[D"), "alt_left")
        # Win32-Input-Mode (?9001h) real physical VK_LEFT (37)
        self.assertEqual(win_ctrl.classify_nav_key(b"\x1b[37;75;0;1;0;1_"), "left")
        self.assertEqual(win_ctrl.classify_nav_key(b"\x1b[37;75;0;1;256;1_"), "left")  # ENHANCED_KEY
        self.assertEqual(win_ctrl.classify_nav_key(b"\x1b[37;75;0;1;2;1_"), "alt_left")  # LEFT_ALT
        self.assertEqual(win_ctrl.classify_nav_key(b"\x1b[37;75;0;1;1;1_"), "alt_left")  # RIGHT_ALT
        self.assertIsNone(win_ctrl.classify_nav_key(b"\x1b[37;75;0;0;0;1_"))  # KeyUp ignored
        self.assertIsNone(win_ctrl.classify_nav_key(b"\x1b[37;75;0;1;8;1_"))  # Ctrl+Left ignored
        # Win32-Input-Mode VT-synthesized records
        self.assertEqual(
            win_ctrl.classify_nav_key(b"\x1b[0;0;27;1;0;1_\x1b[0;0;91;1;0;1_\x1b[0;0;68;1;0;1_"),
            "left",
        )
        self.assertEqual(
            win_ctrl.classify_nav_key(
                b"\x1b[0;0;27;1;0;1_\x1b[0;0;91;1;0;1_\x1b[0;0;49;1;0;1_\x1b[0;0;59;1;0;1_\x1b[0;0;51;1;0;1_\x1b[0;0;68;1;0;1_"
            ),
            "alt_left",
        )


class VersionAndUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_cache = version.UPDATE_CACHE_PATH
        version.UPDATE_CACHE_PATH = Path(self._tmp.name) / "update_check.json"

    def tearDown(self) -> None:
        version.UPDATE_CACHE_PATH = self._orig_cache
        self._tmp.cleanup()

    def test_local_version_info_formats(self) -> None:
        info = version.get_local_version_info()
        self.assertEqual(info.version, version.APP_VERSION)
        self.assertIn(f"v{version.APP_VERSION}", info.short_label())
        self.assertIn(f"v{version.APP_VERSION}", info.full_label())

    def test_check_for_updates_detects_remote_ahead_and_uses_cache(self) -> None:
        fake_local = version.VersionInfo(
            version="0.2.0",
            commit="1111111",
            full_commit="1111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            branch="main",
            commit_date="2026-12-11",
            dirty=False,
            is_git_repo=True,
        )
        remote_sha = "2222222bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        fake_ls = mock.Mock(returncode=0, stdout=f"{remote_sha}\trefs/heads/main\n", stderr="")
        with (
            mock.patch.object(version, "get_local_version_info", return_value=fake_local),
            mock.patch.object(version, "_run_git", return_value=fake_ls) as run_git_mock,
            mock.patch.object(version, "_is_ancestor", return_value=False),
        ):
            st = version.check_for_updates(force=True)
            self.assertTrue(st.update_available)
            self.assertEqual(st.remote_short, "2222222")
            self.assertEqual(run_git_mock.call_count, 1)

            # Second non-forced call hits cache without running git ls-remote again
            st2 = version.check_for_updates(force=False)
            self.assertTrue(st2.update_available)
            self.assertEqual(run_git_mock.call_count, 1)

    def test_check_for_updates_ignores_ancestor_remote(self) -> None:
        fake_local = version.VersionInfo(
            version="0.2.0",
            commit="3333333",
            full_commit="3333333aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            branch="main",
            is_git_repo=True,
        )
        remote_sha = "1111111bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        fake_ls = mock.Mock(returncode=0, stdout=f"{remote_sha}\trefs/heads/main\n", stderr="")
        with (
            mock.patch.object(version, "get_local_version_info", return_value=fake_local),
            mock.patch.object(version, "_run_git", return_value=fake_ls),
            mock.patch.object(version, "_is_ancestor", return_value=True),
        ):
            st = version.check_for_updates(force=True)
            self.assertFalse(st.update_available)

    def test_run_update_refuses_dirty_tree(self) -> None:
        dirty_local = version.VersionInfo(
            version="0.2.0",
            commit="1111111",
            full_commit="1111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            branch="main",
            dirty=True,
            is_git_repo=True,
        )
        with mock.patch.object(version, "get_local_version_info", return_value=dirty_local):
            ok, msg, changed = version.run_update()
            self.assertFalse(ok)
            self.assertFalse(changed)
            self.assertIn("uncommitted changes", msg)

    def test_backend_detection_override(self) -> None:
        with mock.patch.dict(os.environ, {"AGYM_BACKEND": "windows", "AGYM_WIN_TERMINAL": "console"}):
            self.assertTrue(tmux_ctrl.use_windows_backend())
            self.assertEqual(tmux_ctrl.backend_kind(), "windows_console")
            self.assertFalse(tmux_ctrl.supports_live_input())
        with mock.patch.dict(os.environ, {"AGYM_BACKEND": "windows", "AGYM_WIN_TERMINAL": "inline"}):
            self.assertTrue(tmux_ctrl.use_windows_backend())
            self.assertEqual(tmux_ctrl.backend_kind(), "windows_inline")
            self.assertTrue(tmux_ctrl.supports_live_input())


class SimpleVtScreenTests(unittest.TestCase):
    def test_basic_ansi_and_utf8_rendering(self) -> None:
        vt = win_daemon.SimpleVtScreen(cols=40, rows=10)
        # Split a 3-byte UTF-8 CJK char across two feed calls
        raw = "\x1b[32mHello\x1b[0m 世界\r\nDo you want to proceed? [y/N]".encode("utf-8")
        vt.feed(raw[:14])
        vt.feed(raw[14:])
        text = vt.get_lines(10)
        self.assertIn("Hello 世界", text)
        self.assertIn("Do you want to proceed? [y/N]", text)

    def test_clear_and_cursor_positioning(self) -> None:
        vt = win_daemon.SimpleVtScreen(cols=40, rows=6)
        vt.feed(b"old text\x1b[2J\x1b[2;3HNEW")
        lines = vt.get_lines(10).splitlines()
        self.assertGreaterEqual(len(lines), 2)
        self.assertEqual(lines[1], "  NEW")


@unittest.skipUnless(sys.platform == "win32", "Windows-only lock & process tests")
class WindowsNativeSystemTests(unittest.TestCase):
    def test_pid_is_descendant_windows(self) -> None:
        self.assertTrue(data.pid_is_descendant(os.getpid(), os.getpid()))
        self.assertTrue(data.pid_is_descendant(os.getpid(), os.getppid()))
        self.assertFalse(data.pid_is_descendant(os.getppid(), os.getpid()))

    def test_windows_file_lock_probe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / "test.lock"
            lock_path.write_bytes(b"0")
            self.assertFalse(data._check_windows_file_lock(lock_path))

            GENERIC_READ = 0x80000000
            GENERIC_WRITE = 0x40000000
            FILE_SHARE_READ = 0x00000001
            FILE_SHARE_WRITE = 0x00000002
            FILE_SHARE_DELETE = 0x00000004
            OPEN_EXISTING = 3
            LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
            LOCKFILE_FAIL_IMMEDIATELY = 0x00000001

            class OVERLAPPED(ctypes.Structure):
                _fields_ = [
                    ("Internal", ctypes.c_size_t),
                    ("InternalHigh", ctypes.c_size_t),
                    ("Offset", ctypes.c_uint32),
                    ("OffsetHigh", ctypes.c_uint32),
                    ("hEvent", ctypes.c_void_p),
                ]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateFileW.restype = ctypes.c_void_p
            h = k32.CreateFileW(
                str(lock_path),
                GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                None,
                OPEN_EXISTING,
                0x80,
                None,
            )
            self.assertTrue(h and h != ctypes.c_void_p(-1).value)
            ov = OVERLAPPED()
            try:
                ok = k32.LockFileEx(
                    ctypes.c_void_p(h),
                    LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY,
                    0,
                    1,
                    0,
                    ctypes.byref(ov),
                )
                self.assertTrue(ok)
                self.assertTrue(data._check_windows_file_lock(lock_path))
                k32.UnlockFileEx(ctypes.c_void_p(h), 0, 1, 0, ctypes.byref(ov))
            finally:
                k32.CloseHandle(ctypes.c_void_p(h))
            self.assertFalse(data._check_windows_file_lock(lock_path))

    def test_win_daemon_persistent_conpty_lifecycle(self) -> None:
        sock_name = f"agym_test_{uuid.uuid4().hex[:8]}"
        srv = win_daemon.WinDaemonServer(socket_name=sock_name)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not win_daemon.is_daemon_running(sock_name):
                time.sleep(0.05)
            self.assertTrue(win_daemon.is_daemon_running(sock_name))

            with tempfile.TemporaryDirectory() as td:
                win = win_daemon.daemon_spawn(
                    window_name="test-1",
                    conv_id="cid-1234",
                    cwd=td,
                    title="Test ConPTY",
                    argv=["cmd.exe"],
                    cols=80,
                    rows=24,
                    socket_name=sock_name,
                )
                self.assertIsNotNone(win)
                wid = win["window_id"]
                listed = win_daemon.daemon_list(sock_name)
                self.assertEqual([w["window_id"] for w in listed], [wid])

                # Link & rename
                self.assertTrue(win_daemon.daemon_link(wid, "cid-9999", sock_name))
                self.assertTrue(win_daemon.daemon_set_title(wid, "Updated Title", sock_name))
                listed2 = win_daemon.daemon_list(sock_name)
                self.assertEqual(listed2[0]["conv_id"], "cid-9999")
                self.assertEqual(listed2[0]["title"], "Updated Title")

                # Write command into live ConPTY and verify capture_pane sees the output
                marker = f"AGYM_OK_{uuid.uuid4().hex[:6]}"
                with srv._lock:
                    sess = srv._sessions[wid]
                self.assertTrue(sess.write_input(f"echo {marker}\r".encode("utf-8")))
                got = ""
                end = time.monotonic() + 4.0
                while time.monotonic() < end:
                    got = win_daemon.daemon_capture(wid, lines=30, socket_name=sock_name)
                    if marker in got:
                        break
                    time.sleep(0.1)
                self.assertIn(marker, got)

                # Kill single window
                self.assertTrue(win_daemon.daemon_kill_window(wid, sock_name))
                self.assertEqual(win_daemon.daemon_list(sock_name), [])
        finally:
            win_daemon.daemon_shutdown(sock_name)
            t.join(timeout=3.0)
            self.assertFalse(win_daemon.is_daemon_running(sock_name))

    def test_ensure_daemon_spawns_headless_without_window(self) -> None:
        sock_name = f"agym_headless_{uuid.uuid4().hex[:8]}"
        try:
            self.assertTrue(win_daemon.ensure_daemon(sock_name))
            self.assertTrue(win_daemon.is_daemon_running(sock_name))
            info = win_daemon._read_daemon_info(sock_name)
            self.assertIsNotNone(info)
            # Confirm daemon executable prefers pythonw.exe when available
            if Path(sys.executable).with_name("pythonw.exe").is_file():
                self.assertTrue(win_daemon._daemon_python_exe().lower().endswith("pythonw.exe"))
        finally:
            win_daemon.daemon_shutdown(sock_name)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and win_daemon.is_daemon_running(sock_name):
                time.sleep(0.05)
            self.assertFalse(win_daemon.is_daemon_running(sock_name))


if __name__ == "__main__":
    unittest.main()
