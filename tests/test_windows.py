"""Cross-platform & Windows-specific tests for AGY Session Manager."""

from __future__ import annotations

import ctypes
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import agym_cli  # noqa: E402
import data  # noqa: E402
import tmux_ctrl  # noqa: E402
import tui  # noqa: E402
import win_ctrl  # noqa: E402


class WindowsPathAndUriTests(unittest.TestCase):
    def test_parse_windows_file_uris(self) -> None:
        raw_upper = '["file:///D:/github/agy-session-manager"]'
        raw_encoded = '["file:///d%3A/github/my%20repo"]'
        raw_localhost = '["file://localhost/C:/Users/rbt/proj"]'
        if os.name == "nt":
            self.assertEqual(data.parse_workspace_uri(raw_upper), r"D:\github\agy-session-manager")
            self.assertEqual(data.parse_workspace_uri(raw_encoded), r"D:\github\my repo")
            self.assertEqual(data.parse_workspace_uri(raw_localhost), r"C:\Users\rbt\proj")
        else:
            self.assertEqual(data.parse_workspace_uri(raw_upper), "D:/github/agy-session-manager")
            self.assertEqual(data.parse_workspace_uri(raw_encoded), "d:/github/my repo")
            self.assertEqual(data.parse_workspace_uri(raw_localhost), "C:/Users/rbt/proj")

    def test_shorten_path_backslashes(self) -> None:
        long_win = r"D:\very\deeply\nested\workspace\project_alpha\sub_module"
        short = data.shorten_path(long_win, max_len=36)
        self.assertLessEqual(len(short), 36)
        self.assertIn("sub_module", short)
        self.assertTrue(short.startswith("D:\\...\\"))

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
        with mock.patch.object(win_ctrl, "_is_pid_alive", side_effect=lambda p: p == os.getpid()):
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

    def test_backend_detection_override(self) -> None:
        with mock.patch.dict(os.environ, {"AGYM_BACKEND": "windows", "AGYM_WIN_TERMINAL": "console"}):
            self.assertTrue(tmux_ctrl.use_windows_backend())
            self.assertEqual(tmux_ctrl.backend_kind(), "windows_console")
            self.assertFalse(tmux_ctrl.supports_live_input())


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


if __name__ == "__main__":
    unittest.main()
