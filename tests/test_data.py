"""Unit tests for the data layer. Run: .venv/bin/python -m unittest discover -s tests -v"""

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

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import data  # noqa: E402
import i18n  # noqa: E402

SCHEMA = """
CREATE TABLE conversation_summaries (
    conversation_id text, title text NOT NULL DEFAULT '', preview text NOT NULL DEFAULT '',
    step_count integer NOT NULL DEFAULT 0, last_modified_time datetime NOT NULL,
    workspace_uris text NOT NULL, status text NOT NULL DEFAULT '', source text NOT NULL DEFAULT '',
    agent_name text NOT NULL DEFAULT '', parent_conversation_id text NOT NULL DEFAULT '',
    not_fully_idle numeric NOT NULL DEFAULT 0, killed numeric NOT NULL DEFAULT 0,
    app_data_dir text NOT NULL DEFAULT 'antigravity-cli');
CREATE TABLE conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL) WITHOUT ROWID;
CREATE VIRTUAL TABLE conversations_fts USING fts5(
    conversation_id UNINDEXED, title, workspace, user_body, agent_body,
    tokenize = 'unicode61 remove_diacritics 2', prefix = '1 2 3');
"""


class DataTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self._saved = {
            name: getattr(data, name)
            for name in (
                "AGY_DIR", "DB_PATH", "JETBOX_PB_PATH", "BRAIN_DIR", "CONVERSATIONS_DIR",
                "ANNOTATIONS_DIR", "IMPLICIT_DIR", "PRESENCE_DIR", "LAST_CONV_CACHE_PATH", "META_PATH",
            )
        }
        data.AGY_DIR = root
        data.DB_PATH = root / "conversation_summaries.db"
        data.JETBOX_PB_PATH = root / "jetbox_summaries_proto.pb"
        data.BRAIN_DIR = root / "brain"
        data.CONVERSATIONS_DIR = root / "conversations"
        data.ANNOTATIONS_DIR = root / "annotations"
        data.IMPLICIT_DIR = root / "implicit"
        data.PRESENCE_DIR = root / "presence"
        data.LAST_CONV_CACHE_PATH = root / "cache" / "last_conversations.json"
        data.META_PATH = root / "meta.json"
        for d in (data.BRAIN_DIR, data.CONVERSATIONS_DIR, data.ANNOTATIONS_DIR, data.PRESENCE_DIR):
            d.mkdir()
        conn = sqlite3.connect(data.DB_PATH)
        conn.executescript(SCHEMA)
        conn.commit()
        conn.close()
        i18n.set_lang("en", persist=False)

    def tearDown(self) -> None:
        for name, val in self._saved.items():
            setattr(data, name, val)
        i18n.reset_cached_lang()
        self._tmp.cleanup()

    def add(self, cid: str, *, title: str = "", ws: str = "/w", minutes_ago: int = 0,
            status: str = "CASCADE_RUN_STATUS_IDLE", files: bool = True, body: str = "") -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - minutes_ago * 60)) + ".000000000+00:00"
        conn = sqlite3.connect(data.DB_PATH)
        conn.execute(
            "INSERT INTO conversation_summaries (conversation_id, title, last_modified_time, workspace_uris, status)"
            " VALUES (?,?,?,?,?)",
            (cid, title, ts, json.dumps([f"file://{ws}"]), status),
        )
        if body:
            conn.execute(
                "INSERT INTO conversations_fts (conversation_id, title, workspace, user_body, agent_body)"
                " VALUES (?,?,?,?,?)",
                (cid, title, ws, body, ""),
            )
        conn.commit()
        conn.close()
        if files:
            (data.CONVERSATIONS_DIR / f"{cid}.db").write_bytes(b"x")
            (data.BRAIN_DIR / cid).mkdir()


class RenameTests(DataTestCase):
    def test_backslash_and_quote_survive_overwrite(self) -> None:
        name = 'C:\\new "q"'
        self.assertTrue(data._update_annotation_title("a", "first"))
        self.assertTrue(data._update_annotation_title("a", name))
        fresh_ok = data._update_annotation_title("b", name)
        self.assertTrue(fresh_ok)
        over = (data.ANNOTATIONS_DIR / "a.pbtxt").read_text()
        fresh = (data.ANNOTATIONS_DIR / "b.pbtxt").read_text()
        self.assertEqual(over, fresh)
        self.assertEqual(over, 'title:"C:\\\\new \\"q\\""\n')

    def test_other_fields_kept_and_single_quotes_replaced(self) -> None:
        path = data.ANNOTATIONS_DIR / "c.pbtxt"
        path.write_text("pinned: true\ntitle: 'old'\nother: 1\n")
        self.assertTrue(data._update_annotation_title("c", "new"))
        self.assertEqual(path.read_text(), 'pinned: true\ntitle:"new"\nother: 1\n')

    def test_unparseable_title_left_alone(self) -> None:
        path = data.ANNOTATIONS_DIR / "d.pbtxt"
        path.write_text("title: unquoted\n")
        self.assertFalse(data._update_annotation_title("d", "new"))
        self.assertEqual(path.read_text(), "title: unquoted\n")


class FetchTests(DataTestCase):
    def test_filters_apply_before_limit(self) -> None:
        for i in range(30):
            self.add(f"recent-{i:02d}", title="noise", minutes_ago=i)
        self.add("old-match", title="needle in haystack", minutes_ago=5000)
        self.add("old-ws", title="x", ws="/elsewhere", minutes_ago=6000)
        got = data.fetch_sessions(limit=10, search_query="needle")
        self.assertEqual([s.conversation_id for s in got], ["old-match"])
        os.makedirs(os.path.join(self._tmp.name, "elsewhere"), exist_ok=True)
        got = data.fetch_sessions(limit=10, workspace_filter="/elsewhere")
        self.assertEqual([s.conversation_id for s in got], ["old-ws"])
        self.assertEqual(len(data.fetch_sessions(limit=10)), 10)

    def test_ghost_rows_do_not_use_up_the_limit(self) -> None:
        for i in range(20):
            self.add(f"ghost-{i:02d}", minutes_ago=i, files=False)
        self.add("real", minutes_ago=999)
        self.assertEqual([s.conversation_id for s in data.fetch_sessions(limit=5)], ["real"])

    def test_cjk_substring_search(self) -> None:
        self.add("cjk", title="t", body="請檢討這個功能的缺陷", minutes_ago=3)
        self.add("other", title="t", body="hello world", minutes_ago=2)
        self.assertEqual([s.conversation_id for s in data.fetch_sessions(search_query="檢討")], ["cjk"])
        self.assertEqual([s.conversation_id for s in data.fetch_sessions(search_query="wor")], ["other"])

    def test_stale_running_status_is_history(self) -> None:
        self.add("stale", status="CASCADE_RUN_STATUS_RUNNING", minutes_ago=60)
        self.add("fresh", status="CASCADE_RUN_STATUS_RUNNING", minutes_ago=0)
        kinds = {s.conversation_id: s.state_kind for s in data.fetch_sessions()}
        self.assertEqual(kinds, {"stale": "history", "fresh": "running"})


@unittest.skipUnless(os.path.exists("/proc/locks"), "needs /proc/locks")
class LockTests(DataTestCase):
    def test_holder_pid_found_without_touching_lock(self) -> None:
        self.add("locked", status="CASCADE_RUN_STATUS_RUNNING", minutes_ago=60)
        self.add("free", minutes_ago=1)
        (data.PRESENCE_DIR / "free.lock").write_text("")
        lock_path = data.PRESENCE_DIR / "locked.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            holders = data.presence_lock_holders()
            self.assertEqual(holders, {"locked": os.getpid()})
            by_id = {s.conversation_id: s for s in data.fetch_sessions()}
            self.assertTrue(by_id["locked"].is_externally_locked)
            self.assertEqual(by_id["locked"].lock_pid, os.getpid())
            self.assertEqual(by_id["locked"].state_kind, "running")  # live, so status is trusted
            self.assertFalse(by_id["free"].is_externally_locked)
        finally:
            os.close(fd)
        self.assertEqual(data.presence_lock_holders(), {})

    def test_pid_is_descendant(self) -> None:
        self.assertTrue(data.pid_is_descendant(os.getpid(), os.getpid()))
        self.assertTrue(data.pid_is_descendant(os.getpid(), os.getppid()))
        self.assertFalse(data.pid_is_descendant(os.getppid(), os.getpid()))


class DeleteTests(DataTestCase):
    def test_delete_removes_files_rows_and_meta(self) -> None:
        self.add("gone", title="a", body="text")
        self.add("kept", title="b")
        data.toggle_pin("gone")
        deleted, failed = data.delete_sessions(["gone"])
        self.assertEqual((deleted, failed), (["gone"], []))
        self.assertFalse((data.BRAIN_DIR / "gone").exists())
        self.assertFalse((data.CONVERSATIONS_DIR / "gone.db").exists())
        self.assertEqual([s.conversation_id for s in data.fetch_sessions()], ["kept"])
        self.assertEqual(data.load_meta()["pinned"], [])
        conn = sqlite3.connect(data.DB_PATH)
        self.assertEqual(conn.execute("SELECT count(*) FROM conversations_fts").fetchone()[0], 0)
        conn.close()

    @unittest.skipIf(os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory permissions")
    def test_failed_file_removal_keeps_index_row(self) -> None:
        self.add("stuck")
        (data.BRAIN_DIR / "stuck" / "f").write_text("x")
        if os.name == "nt":
            # Windows ignores chmod 0500 on directories; simulate a locked file error directly
            with mock.patch("shutil.rmtree", side_effect=PermissionError("locked")):
                deleted, failed = data.delete_sessions(["stuck"])
        else:
            os.chmod(data.BRAIN_DIR / "stuck", 0o500)
            try:
                deleted, failed = data.delete_sessions(["stuck"])
            finally:
                os.chmod(data.BRAIN_DIR / "stuck", 0o700)
        self.assertEqual(deleted, [])
        self.assertEqual([cid for cid, _ in failed], ["stuck"])
        conn = sqlite3.connect(data.DB_PATH)
        self.assertEqual(conn.execute("SELECT count(*) FROM conversation_summaries").fetchone()[0], 1)
        conn.close()


class TreeTests(unittest.TestCase):
    def test_cycle_and_orphan(self) -> None:
        def mk(cid: str, parent: str = "") -> data.SessionInfo:
            return data.SessionInfo(cid, cid, "", 0, "", 0.0, "", "", False, parent_conversation_id=parent)

        rows = data.build_session_tree([mk("a"), mk("b", "a"), mk("c", "missing"), mk("x", "y"), mk("y", "x")])
        self.assertEqual(sorted(s.conversation_id for s, _ in rows), ["a", "b", "c", "x", "y"])
        self.assertEqual(dict((s.conversation_id, p) for s, p in rows)["b"], "└─ ")


class WorkspaceGroupingTests(DataTestCase):
    def test_normalize_workspace_path(self) -> None:
        real_dir = Path(self._tmp.name) / "real_proj"
        real_dir.mkdir()
        expected = data.normalize_workspace_path(str(real_dir))
        self.assertEqual(data.normalize_workspace_path(str(real_dir) + os.sep), expected)
        self.assertEqual(data.normalize_workspace_path(str(real_dir) + "/"), expected)
        link_dir = Path(self._tmp.name) / "link_proj"
        try:
            link_dir.symlink_to(real_dir)
        except OSError:
            # Windows without Developer Mode / admin privileges cannot create symlinks
            pass
        else:
            self.assertEqual(data.normalize_workspace_path(str(link_dir)), expected)
        self.assertEqual(data.normalize_workspace_path(""), "")
        self.assertEqual(data.normalize_workspace_path("/no/such/dir/"), os.path.normpath("/no/such/dir"))

    def test_meta_workspace_preferences(self) -> None:
        self.assertTrue(data.get_group_by_workspace())
        data.set_group_by_workspace(False)
        self.assertFalse(data.get_group_by_workspace())

        ws_a = str(Path(self._tmp.name) / "proj_a")
        Path(ws_a).mkdir()
        self.assertTrue(data.toggle_pin_workspace(ws_a + "/"))
        self.assertEqual(data.get_pinned_workspaces(), {os.path.realpath(ws_a)})
        self.assertFalse(data.toggle_pin_workspace(ws_a))
        self.assertEqual(data.get_pinned_workspaces(), set())

        data.set_collapsed_workspaces({ws_a, ""})
        self.assertEqual(data.get_collapsed_workspaces(), {os.path.realpath(ws_a), ""})

    def test_group_sessions_sorting_and_empty_pinned(self) -> None:
        root = Path(self._tmp.name)
        d_wait = root / "w_proj"
        d_pin = root / "p_proj"
        d_act = root / "a_proj"
        d_old = root / "o_proj"
        for d in (d_wait, d_pin, d_act, d_old):
            d.mkdir()

        now = time.time()
        s_wait = data.SessionInfo("s1", "wait", "", 1, "", now - 500, str(d_wait), "CASCADE_RUN_STATUS_WAITING", False, waiting_for_user=True)
        s_act = data.SessionInfo("s2", "act", "", 1, "", now - 300, str(d_act), "CASCADE_RUN_STATUS_IDLE", False, tmux_window_id="@1")
        s_old = data.SessionInfo("s3", "old", "", 1, "", now - 10, str(d_old), "CASCADE_RUN_STATUS_IDLE", False)
        s_none = data.SessionInfo("s4", "none", "", 1, "", now - 5, "", "CASCADE_RUN_STATUS_IDLE", False)

        groups = data.group_sessions_by_workspace(
            sessions=[s_old, s_none, s_act, s_wait],
            pinned_workspaces={str(d_pin)},
            launch_cwd=str(d_old),
            include_empty_pinned=True,
        )
        order = [g.norm_path for g in groups]
        self.assertEqual(
            order,
            [
                os.path.realpath(str(d_wait)),
                os.path.realpath(str(d_pin)),
                os.path.realpath(str(d_act)),
                os.path.realpath(str(d_old)),
                "",
            ],
        )
        self.assertEqual(groups[1].total_count, 0)
        self.assertTrue(groups[1].pinned)

    def test_list_known_workspaces(self) -> None:
        root = Path(self._tmp.name)
        d1 = root / "proj1"
        d2 = root / "proj2"
        d_pin = root / "proj_pin"
        for d in (d1, d2, d_pin):
            d.mkdir()
        self.add("c1", ws=str(d1), minutes_ago=10)
        self.add("c2", ws=str(d1), minutes_ago=5)
        self.add("c3", ws=str(d2), minutes_ago=1)
        self.add("c4", ws=str(root / "deleted_dir"), minutes_ago=0)
        data.toggle_pin_workspace(str(d_pin))

        known = data.list_known_workspaces(current_cwd=str(d1), only_existing=True)
        paths = [w.norm_path for w in known]
        self.assertEqual(
            paths,
            [
                os.path.realpath(str(d1)),
                os.path.realpath(str(d_pin)),
                os.path.realpath(str(d2)),
            ],
        )
        self.assertEqual(known[0].session_count, 2)
        self.assertTrue(known[0].is_current)
        self.assertTrue(known[1].pinned)


if __name__ == "__main__":
    unittest.main()
