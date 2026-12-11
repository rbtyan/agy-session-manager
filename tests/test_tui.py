"""Headless Textual TUI tests for workspace grouping and quick-launch."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import data  # noqa: E402
import i18n  # noqa: E402
import tmux_ctrl  # noqa: E402
import tui  # noqa: E402
from tests.test_data import SCHEMA  # noqa: E402
from textual.widgets import ListView, Static  # noqa: E402


class WorkspaceTuiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._saved = {
            name: getattr(data, name)
            for name in (
                "AGY_DIR",
                "DB_PATH",
                "JETBOX_PB_PATH",
                "BRAIN_DIR",
                "CONVERSATIONS_DIR",
                "ANNOTATIONS_DIR",
                "IMPLICIT_DIR",
                "PRESENCE_DIR",
                "LAST_CONV_CACHE_PATH",
                "META_PATH",
            )
        }
        data.AGY_DIR = self.root
        data.DB_PATH = self.root / "conversation_summaries.db"
        data.JETBOX_PB_PATH = self.root / "jetbox_summaries_proto.pb"
        data.BRAIN_DIR = self.root / "brain"
        data.CONVERSATIONS_DIR = self.root / "conversations"
        data.ANNOTATIONS_DIR = self.root / "annotations"
        data.IMPLICIT_DIR = self.root / "implicit"
        data.PRESENCE_DIR = self.root / "presence"
        data.LAST_CONV_CACHE_PATH = self.root / "cache" / "last_conversations.json"
        data.META_PATH = self.root / "meta.json"
        for d in (data.BRAIN_DIR, data.CONVERSATIONS_DIR, data.ANNOTATIONS_DIR, data.PRESENCE_DIR):
            d.mkdir()
        conn = sqlite3.connect(data.DB_PATH)
        conn.executescript(SCHEMA)
        conn.commit()
        conn.close()
        self._orig_no_upd = os.environ.get("AGYM_NO_UPDATE_CHECK")
        os.environ["AGYM_NO_UPDATE_CHECK"] = "1"
        i18n.set_lang("en", persist=False)

        self.ws_a = self.root / "alpha"
        self.ws_b = self.root / "beta"
        self.ws_a.mkdir()
        self.ws_b.mkdir()
        self._add_session("s_a1", "Alpha root", str(self.ws_a), minutes_ago=5)
        self._add_session("s_a2", "Alpha child", str(self.ws_a), minutes_ago=4, parent="s_a1")
        self._add_session("s_b1", "Beta task", str(self.ws_b), minutes_ago=1)

    def tearDown(self) -> None:
        for name, val in self._saved.items():
            setattr(data, name, val)
        if self._orig_no_upd is None:
            os.environ.pop("AGYM_NO_UPDATE_CHECK", None)
        else:
            os.environ["AGYM_NO_UPDATE_CHECK"] = self._orig_no_upd
        i18n.reset_cached_lang()
        self._tmp.cleanup()

    def _add_session(
        self,
        cid: str,
        title: str,
        ws: str,
        minutes_ago: int = 0,
        parent: str = "",
        status: str = "CASCADE_RUN_STATUS_IDLE",
    ) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - minutes_ago * 60)) + ".000000000+00:00"
        conn = sqlite3.connect(data.DB_PATH)
        conn.execute(
            "INSERT INTO conversation_summaries "
            "(conversation_id, title, last_modified_time, workspace_uris, status, parent_conversation_id) "
            "VALUES (?,?,?,?,?,?)",
            (cid, title, ts, json.dumps([f"file://{ws}"]), status, parent),
        )
        conn.commit()
        conn.close()
        (data.CONVERSATIONS_DIR / f"{cid}.db").write_bytes(b"x")
        (data.BRAIN_DIR / cid).mkdir()

    async def test_default_workspace_grouping_tree_compose_and_collapse(self) -> None:
        with (
            mock.patch.object(tmux_ctrl, "get_launch_cwd", return_value=str(self.ws_a)),
            mock.patch.object(tmux_ctrl, "list_session_windows", return_value=[]),
            mock.patch.object(tmux_ctrl, "detect_waiting_prompt", return_value=False),
        ):
            app = tui.AgySessionManagerApp()
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                self.assertTrue(app.group_by_workspace)
                lv = app.query_one("#session-list", ListView)
                items = list(lv.children)
                keys = [it.key_id for it in items]
                ws_a_norm = os.path.realpath(str(self.ws_a))
                ws_b_norm = os.path.realpath(str(self.ws_b))
                # Alpha is launch_cwd so it ranks above Beta when both are history
                self.assertEqual(
                    keys,
                    [
                        f"ws:{ws_a_norm}",
                        "conv:s_a2",
                        "conv:s_a1",
                        f"ws:{ws_b_norm}",
                        "conv:s_b1",
                    ],
                )
                # Initial highlight lands on first session (not header)
                self.assertEqual(app._current_key(), "conv:s_a2")

                # Press left -> jumps to parent workspace header; press left again -> collapses alpha
                await pilot.press("left")
                await pilot.pause()
                self.assertEqual(app._current_key(), f"ws:{ws_a_norm}")
                await pilot.press("left")
                await pilot.pause()
                self.assertIn(ws_a_norm, app.collapsed_workspaces)
                self.assertEqual([it.key_id for it in lv.children], [f"ws:{ws_a_norm}", f"ws:{ws_b_norm}", "conv:s_b1"])

                # Press right -> expands alpha again
                await pilot.press("right")
                await pilot.pause()
                self.assertNotIn(ws_a_norm, app.collapsed_workspaces)

                # Enable tree view while grouped by workspace -> composable!
                await pilot.press("t")
                await pilot.pause()
                self.assertTrue(app.group_by_workspace)
                self.assertTrue(app.tree_view)
                by_key = {it.key_id: it for it in lv.children}
                self.assertEqual(by_key["conv:s_a2"].tree_prefix, "└─ ")

                # Toggle off workspace grouping -> flat tree view
                await pilot.press("g")
                await pilot.pause()
                self.assertFalse(app.group_by_workspace)
                self.assertFalse(data.get_group_by_workspace())
                self.assertFalse(any(it.key_id.startswith("ws:") for it in lv.children))

    async def test_contextual_quick_launch_and_new_modal(self) -> None:
        spawned: list[tuple[str, str, str]] = []

        def fake_spawn(cwd: str, extra_args: str = "", initial_prompt: str = "") -> bool:
            spawned.append((cwd, extra_args, initial_prompt))
            return True

        with (
            mock.patch.object(tmux_ctrl, "get_launch_cwd", return_value=str(self.ws_a)),
            mock.patch.object(tmux_ctrl, "list_session_windows", return_value=[]),
            mock.patch.object(tmux_ctrl, "detect_waiting_prompt", return_value=False),
            mock.patch.object(tmux_ctrl, "spawn_new_session", side_effect=fake_spawn),
        ):
            app = tui.AgySessionManagerApp()
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                ws_b_norm = os.path.realpath(str(self.ws_b))
                lv = app.query_one("#session-list", ListView)
                # Highlight Beta group header
                for idx, child in enumerate(lv.children):
                    if child.key_id == f"ws:{ws_b_norm}":
                        lv.index = idx
                        break
                await pilot.pause()

                # Quick chat bar follows highlighted workspace (beta) in its top border title
                self.assertEqual(app._target_workspace_cwd(), ws_b_norm)
                quick_bar = app.query_one("#quick-chat-bar")
                self.assertIn("beta", str(quick_bar.border_title))
                self.assertEqual(len(quick_bar.children), 1)
                self.assertEqual(quick_bar.children[0].id, "quick-chat-input")

                # Shift+N launches immediately in beta
                await pilot.press("N")
                await pilot.pause()
                self.assertEqual(spawned[-1], (ws_b_norm, "", ""))

                # Quick chat ('i') launches with prompt in beta
                await pilot.press("i")
                await pilot.pause()
                app.query_one("#quick-chat-input").value = "fix tests"
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(spawned[-1], (ws_b_norm, "", "fix tests"))

                # 'n' opens NewSessionModal pre-filled with beta and lists known workspaces
                await pilot.press("n")
                await pilot.pause()
                modal = app.screen
                self.assertIsInstance(modal, tui.NewSessionModal)
                self.assertEqual(modal.query_one("#cwd-input").value, ws_b_norm)
                ws_list = modal.query_one("#known-ws-list", ListView)
                self.assertGreaterEqual(len(ws_list.children), 2)
                # Filter known workspaces by typing "alpha" then pick with Down + Enter
                ws_a_norm = os.path.realpath(str(self.ws_a))
                modal.query_one("#cwd-input").value = "alpha"
                await pilot.pause()
                await pilot.press("down")
                await pilot.pause()
                self.assertEqual(modal.query_one("#cwd-input").value, ws_a_norm)
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(spawned[-1], (ws_a_norm, "", ""))

                # Tab scopes to highlighted workspace (beta), Tab again returns to all
                await pilot.press("tab")
                await pilot.pause()
                self.assertEqual(app.scope_workspace, ws_b_norm)
                self.assertEqual({s.conversation_id for s in app._sessions}, {"s_b1"})
                await pilot.press("tab")
                await pilot.pause()
                self.assertIsNone(app.scope_workspace)
                self.assertEqual(len(app._sessions), 3)

    async def test_group_select_pin_and_waiting_auto_expand(self) -> None:
        self._add_session("s_b_wait", "Beta waiting", str(self.ws_b), minutes_ago=0, status="CASCADE_RUN_STATUS_WAITING")
        ws_b_norm = os.path.realpath(str(self.ws_b))
        data.set_collapsed_workspaces({ws_b_norm})

        with (
            mock.patch.object(tmux_ctrl, "get_launch_cwd", return_value=str(self.ws_a)),
            mock.patch.object(tmux_ctrl, "list_session_windows", return_value=[]),
            mock.patch.object(tmux_ctrl, "detect_waiting_prompt", return_value=False),
        ):
            app = tui.AgySessionManagerApp()
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()
                lv = app.query_one("#session-list", ListView)
                # Beta is collapsed initially
                self.assertNotIn("conv:s_b_wait", [c.key_id for c in lv.children])

                # Press 'w' -> auto-expands Beta and focuses s_b_wait
                await pilot.press("w")
                await pilot.pause()
                self.assertNotIn(ws_b_norm, app.collapsed_workspaces)
                self.assertEqual(app._current_key(), "conv:s_b_wait")

                # Jump to Beta header -> Space selects all sessions in Beta
                await pilot.press("left")
                await pilot.pause()
                self.assertEqual(app._current_key(), f"ws:{ws_b_norm}")
                await pilot.press("space")
                await pilot.pause()
                self.assertEqual(app.selected_ids, {"s_b_wait", "s_b1"})

                # Press 'p' on Beta header -> pins Beta workspace
                await pilot.press("p")
                await pilot.pause()
                self.assertIn(ws_b_norm, data.get_pinned_workspaces())

    async def test_quit_keys_never_exit_manager_window_into_agy(self) -> None:
        with (
            mock.patch.object(tmux_ctrl, "get_launch_cwd", return_value=str(self.ws_a)),
            mock.patch.object(tmux_ctrl, "list_session_windows", return_value=[]),
            mock.patch.object(tmux_ctrl, "detect_waiting_prompt", return_value=False),
            mock.patch.object(tmux_ctrl, "detach_client", return_value=True) as detach_mock,
            mock.patch.object(tmux_ctrl, "open_or_resume_session", return_value=True) as open_mock,
            mock.patch.object(tmux_ctrl, "kill_server") as kill_mock,
        ):
            app = tui.AgySessionManagerApp()
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause()

                # Ctrl+Q opens quit confirm bar instead of exiting the TUI
                await pilot.press("ctrl+q")
                await pilot.pause()
                self.assertTrue(app.is_running)
                self.assertEqual(app._pending_mode, "quit")
                self.assertEqual(detach_mock.call_count, 0)

                # Pressing Enter while quit confirm is visible must NOT jump into an agy session
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(open_mock.call_count, 0)
                self.assertEqual(app._pending_mode, "quit")

                # Second Ctrl+Q detaches cleanly and keeps manager TUI alive
                await pilot.press("ctrl+q")
                await pilot.pause()
                self.assertTrue(app.is_running)
                self.assertIsNone(app._pending_mode)
                self.assertEqual(detach_mock.call_count, 1)

                # Ctrl+C on the list opens quit confirm bar; 'q' confirms detach
                await pilot.press("ctrl+c")
                await pilot.pause()
                self.assertTrue(app.is_running)
                self.assertEqual(app._pending_mode, "quit")
                await pilot.press("q")
                await pilot.pause()
                self.assertTrue(app.is_running)
                self.assertEqual(detach_mock.call_count, 2)

                # Ctrl+Q from inside quick-chat input moves focus to list and opens quit prompt
                await pilot.press("i")
                await pilot.pause()
                await pilot.press("ctrl+q")
                await pilot.pause()
                self.assertEqual(app._pending_mode, "quit")
                self.assertTrue(app.query_one("#session-list", ListView).has_focus)
                await pilot.press("escape")
                await pilot.pause()
                self.assertIsNone(app._pending_mode)

                # Ctrl+Q from inside a modal closes the modal and opens quit prompt
                await pilot.press("n")
                await pilot.pause()
                self.assertIsInstance(app.screen, tui.NewSessionModal)
                await pilot.press("ctrl+q")
                await pilot.pause()
                self.assertEqual(len(app.screen_stack), 1)
                self.assertEqual(app._pending_mode, "quit")
                self.assertTrue(app.is_running)

                # Pressing 'k' from quit confirm stops the tmux server and exits
                await pilot.press("k")
                await pilot.pause()
                self.assertEqual(kill_mock.call_count, 1)
                self.assertFalse(app.is_running)


if __name__ == "__main__":
    unittest.main()
