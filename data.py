"""Data layer for AGY Session Manager.

Browsing is strictly read-only (SQLite `mode=ro`); only rename and delete write to AGY storage.
"""

from __future__ import annotations

import ctypes
import dataclasses
import datetime
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Optional

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

AGY_DIR = Path.home() / ".gemini" / "antigravity-cli"
DB_PATH = AGY_DIR / "conversation_summaries.db"
JETBOX_PB_PATH = AGY_DIR / "jetbox_summaries_proto.pb"
BRAIN_DIR = AGY_DIR / "brain"
CONVERSATIONS_DIR = AGY_DIR / "conversations"
ANNOTATIONS_DIR = AGY_DIR / "annotations"
IMPLICIT_DIR = AGY_DIR / "implicit"
PRESENCE_DIR = AGY_DIR / "presence"
LAST_CONV_CACHE_PATH = AGY_DIR / "cache" / "last_conversations.json"
META_PATH = Path.home() / ".config" / "agy-session-manager" / "meta.json"

STALE_STATUS_GRACE_SEC = 120

USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)


@dataclasses.dataclass
class SessionInfo:
    conversation_id: str
    title: str
    preview: str
    step_count: int
    last_modified_time: str
    last_modified_ts: float
    workspace_path: str
    status: str  # CASCADE_RUN_STATUS_RUNNING, CASCADE_RUN_STATUS_IDLE, etc.
    not_fully_idle: bool
    parent_conversation_id: str = ""
    agent_name: str = ""
    # Enriched runtime fields
    tmux_window_id: Optional[str] = None
    tmux_window_name: Optional[str] = None
    tmux_pane_id: Optional[str] = None
    tmux_window_panes: int = 1
    is_externally_locked: bool = False
    lock_pid: Optional[int] = None
    waiting_for_user: bool = False
    alias: Optional[str] = None
    pinned: bool = False

    @property
    def display_title(self) -> str:
        if self.alias:
            return self.alias
        return self.title.strip() or "(Untitled Session)"

    @property
    def is_active_in_tmux(self) -> bool:
        return self.tmux_window_id is not None

    @property
    def is_live(self) -> bool:
        return self.is_active_in_tmux or self.is_externally_locked

    @property
    def state_kind(self) -> str:
        """Return one of: waiting, running, background, active_idle, external_idle, history."""
        if self.waiting_for_user:
            return "waiting"
        # The DB status goes stale when agy is killed mid-turn; only trust it while a
        # process still owns the session (or it was touched very recently).
        if self.is_live or (time.time() - self.last_modified_ts) < STALE_STATUS_GRACE_SEC:
            if "WAITING" in self.status:
                return "waiting"
            if "RUNNING" in self.status:
                return "running"
            if self.not_fully_idle:
                return "background"
        if self.is_active_in_tmux:
            return "active_idle"
        if self.is_externally_locked:
            return "external_idle"
        return "history"


def _parse_single_uri(uri: str) -> str:
    uri = (uri or "").strip()
    if not uri:
        return ""
    if uri.startswith("file://"):
        rest = urllib.parse.unquote(uri[len("file://") :])
        if rest.lower().startswith("localhost/"):
            rest = rest[len("localhost") :]
        if re.match(r"^/[A-Za-z]:(?:[\\/]|$)", rest):
            rest = rest[1:]
            if len(rest) == 2 and rest[1] == ":":
                rest += "\\" if os.name == "nt" else "/"
            return _normalize_win_drive(os.path.normpath(rest)) if os.name == "nt" else rest
        if os.name == "nt":
            if re.match(r"^[A-Za-z]:(?:[\\/]|$)", rest):
                if len(rest) == 2 and rest[1] == ":":
                    rest += "\\"
                return _normalize_win_drive(os.path.normpath(rest))
            if rest and not rest.startswith("/") and "/" in rest:
                return os.path.normpath("\\\\" + rest.lstrip("/"))
        return rest
    return uri


def parse_workspace_uri(raw: str) -> str:
    if not raw:
        return ""
    text = raw.strip()
    if not text:
        return ""
    try:
        items = json.loads(text)
        if isinstance(items, list):
            for item in items:
                parsed = _parse_single_uri(str(item or ""))
                if parsed:
                    return parsed
            return ""
        if isinstance(items, str):
            return _parse_single_uri(items)
    except Exception:
        pass
    return _parse_single_uri(text)


def parse_timestamp(ts_str: str) -> float:
    if not ts_str:
        return 0.0
    # Format like: 2026-11-26 17:09:19.534763858+00:00
    s = ts_str.strip().replace(" ", "T")
    # Truncate nanoseconds to microseconds for Python fromisoformat
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$", s)
    if m:
        base, frac, tz = m.groups()
        if frac:
            frac = frac[:6].ljust(6, "0")
            s = f"{base}.{frac}{tz}"
        else:
            s = f"{base}{tz}"
    try:
        dt = datetime.datetime.fromisoformat(s)
        return dt.timestamp()
    except Exception:
        return 0.0


def format_relative_time(ts: float) -> str:
    if ts <= 0:
        return ""
    now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    diff = max(0, int(now - ts))
    import i18n

    if diff < 60:
        return i18n.t("rel_s", n=diff)
    if diff < 3600:
        return i18n.t("rel_m", n=diff // 60)
    if diff < 86400:
        return i18n.t("rel_h", n=diff // 3600)
    if diff < 86400 * 30:
        return i18n.t("rel_d", n=diff // 86400)
    if diff < 86400 * 365:
        return i18n.t("rel_mo", n=diff // (86400 * 30))
    return i18n.t("rel_y", n=diff // (86400 * 365))


def _normalize_win_drive(p: str) -> str:
    if os.name == "nt" and len(p) >= 2 and p[1] == ":" and p[0].isalpha():
        fixed = p[0].upper() + p[1:]
        if len(fixed) == 2:
            fixed += "\\"
        return fixed
    return p


def _path_key(norm_path: str) -> str:
    return os.path.normcase(norm_path) if norm_path else ""


def normalize_workspace_path(path: str) -> str:
    """Normalize a workspace path for consistent grouping and comparison."""
    raw = (path or "").strip()
    if not raw:
        return ""
    if os.name == "nt" and len(raw) == 2 and raw[1] == ":" and raw[0].isalpha():
        raw = raw[0].upper() + ":\\"
    expanded = os.path.expanduser(raw)
    try:
        if os.path.exists(expanded):
            return _normalize_win_drive(os.path.realpath(expanded))
    except OSError:
        pass
    return _normalize_win_drive(os.path.normpath(expanded))


def shorten_path(path: str, max_len: int = 36) -> str:
    if not path:
        return "(no workspace)"
    home = str(Path.home())
    sep = "\\" if (os.name == "nt" and "\\" in path) or ("\\" in path and "/" not in path) else "/"
    matched_home = False
    if os.name == "nt":
        p_cmp = path.replace("/", "\\").lower()
        h_cmp = home.replace("/", "\\").lower()
        if p_cmp == h_cmp or p_cmp.startswith(h_cmp + "\\"):
            matched_home = True
    else:
        if path == home or path.startswith(home + "/"):
            matched_home = True
    if matched_home:
        path = "~" + path[len(home) :]
    if len(path) <= max_len:
        return path
    # Preserve UNC server prefix (e.g. \\wsl.localhost\...\tail)
    if path.startswith("\\\\"):
        unc_parts = [p for p in path[2:].split("\\") if p]
        if len(unc_parts) >= 3:
            prefix = f"\\\\{unc_parts[0]}"
            tail = "\\".join(unc_parts[-2:])
            cand = f"{prefix}\\...\\{tail}"
            if len(cand) <= max_len:
                return cand
        return "..." + path[-(max_len - 3) :]
    parts = re.split(r"[\\/]", path)
    if len(parts) <= 3:
        return "..." + path[-(max_len - 3) :]
    tail = sep.join(parts[-2:])
    cand = f"{parts[0]}{sep}...{sep}{tail}"
    if len(cand) <= max_len:
        return cand
    return "..." + path[-(max_len - 3) :]


def load_meta() -> dict:
    defaults = {
        "aliases": {},
        "pinned": [],
        "group_by_workspace": True,
        "pinned_workspaces": [],
        "collapsed_workspaces": [],
    }
    if not META_PATH.exists():
        return dict(defaults)
    try:
        with META_PATH.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return dict(defaults)
        for k, v in defaults.items():
            data.setdefault(k, list(v) if isinstance(v, list) else (dict(v) if isinstance(v, dict) else v))
        return data
    except Exception:
        return dict(defaults)


def save_meta(meta: dict) -> None:
    META_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = META_PATH.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    tmp.replace(META_PATH)


def get_group_by_workspace() -> bool:
    return bool(load_meta().get("group_by_workspace", True))


def set_group_by_workspace(enabled: bool) -> None:
    meta = load_meta()
    meta["group_by_workspace"] = bool(enabled)
    save_meta(meta)


def get_pinned_workspaces() -> set[str]:
    raw = load_meta().get("pinned_workspaces", [])
    if not isinstance(raw, list):
        return set()
    return {normalize_workspace_path(str(p)) for p in raw if str(p).strip()}


def toggle_pin_workspace(workspace_path: str) -> bool:
    norm = normalize_workspace_path(workspace_path)
    if not norm:
        return False
    meta = load_meta()
    pinned = [normalize_workspace_path(str(p)) for p in meta.get("pinned_workspaces", []) if str(p).strip()]
    pinned = list(dict.fromkeys(p for p in pinned if p))
    if norm in pinned:
        pinned.remove(norm)
        is_pinned = False
    else:
        pinned.append(norm)
        is_pinned = True
    meta["pinned_workspaces"] = pinned
    save_meta(meta)
    return is_pinned


def get_collapsed_workspaces() -> set[str]:
    raw = load_meta().get("collapsed_workspaces", [])
    if not isinstance(raw, list):
        return set()
    result: set[str] = set()
    for item in raw:
        s = str(item)
        result.add(normalize_workspace_path(s) if s.strip() else "")
    return result


def set_collapsed_workspaces(collapsed: set[str]) -> None:
    meta = load_meta()
    normalized = sorted({normalize_workspace_path(p) if p.strip() else "" for p in collapsed})
    meta["collapsed_workspaces"] = normalized
    save_meta(meta)


def toggle_pin(conversation_id: str) -> bool:
    meta = load_meta()
    pinned = list(meta.get("pinned", []))
    if conversation_id in pinned:
        pinned.remove(conversation_id)
        is_pinned = False
    else:
        pinned.append(conversation_id)
        is_pinned = True
    meta["pinned"] = pinned
    save_meta(meta)
    return is_pinned


def _escape_pbtxt_string(s: str) -> str:
    return (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def _update_annotation_title(conversation_id: str, new_title: str) -> bool:
    """Update or insert `title:"..."` in annotations/<cid>.pbtxt preserving other fields."""
    ann_path = ANNOTATIONS_DIR / f"{conversation_id}.pbtxt"
    escaped = _escape_pbtxt_string(new_title)
    title_line = f'title:"{escaped}"'
    try:
        ANNOTATIONS_DIR.mkdir(parents=True, exist_ok=True)
        if ann_path.exists():
            content = ann_path.read_text(encoding="utf-8", errors="replace")
            title_re = r"""(?m)^[ \t]*title\s*:\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
            if re.search(title_re, content):
                # Callable replacement: backslashes in the title must not be read as a template
                new_content = re.sub(title_re, lambda _m: title_line, content, count=1)
            elif re.search(r"(?m)^[ \t]*title\s*:", content):
                # A title field in a shape we do not understand: leave the file alone
                return False
            else:
                sep = "\n" if content and not content.endswith("\n") else ""
                new_content = f"{content}{sep}{title_line}\n"
        else:
            new_content = f"{title_line}\n"
        tmp = ann_path.with_suffix(".tmp")
        tmp.write_text(new_content, encoding="utf-8")
        tmp.replace(ann_path)
        return True
    except OSError:
        return False


def _update_db_title(conversation_id: str, new_title: str) -> bool:
    """Update title in conversation_summaries.db (WAL-safe short transaction)."""
    if not DB_PATH.exists():
        return False
    conn = None
    try:
        conn = sqlite3.connect(str(DB_PATH), timeout=5.0)
        conn.execute("PRAGMA busy_timeout = 5000")
        with conn:
            conn.execute(
                "UPDATE conversation_summaries SET title = ? WHERE conversation_id = ?",
                (new_title, conversation_id),
            )
        return True
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            conn.close()


def rename_session(conversation_id: str, new_name: str) -> bool:
    """Rename a session in AGY (annotations + DB) and keep sidecar meta in sync.

    Returns True if AGY's native storage was updated, False if only sidecar alias was saved.
    """
    cleaned = new_name.strip()
    if not cleaned:
        # Clear sidecar override only; do not wipe native AGY title to blank
        set_alias(conversation_id, "")
        return True

    ann_ok = _update_annotation_title(conversation_id, cleaned)
    db_ok = _update_db_title(conversation_id, cleaned)

    if ann_ok and db_ok:
        # Native storage is updated; clear sidecar alias so future /rename inside agy stays in sync
        set_alias(conversation_id, "")
        return True

    # Fallback: store in sidecar alias so agym still displays the new name
    set_alias(conversation_id, cleaned)
    return False


def set_alias(conversation_id: str, alias: str) -> None:
    meta = load_meta()
    aliases = dict(meta.get("aliases", {}))
    cleaned = alias.strip()
    if cleaned:
        aliases[conversation_id] = cleaned
    else:
        aliases.pop(conversation_id, None)
    meta["aliases"] = aliases
    save_meta(meta)


def presence_lock_holders() -> Optional[dict[str, int]]:
    """Map conversation_id -> PID holding presence/<id>.lock, read from /proc/locks.

    Returns None where /proc/locks is unavailable (non-Linux); callers then fall back
    to probing with flock. Reading /proc/locks never touches the lock itself, so it
    cannot race with an agy process that is starting up.
    """
    try:
        with open("/proc/locks", "r", encoding="utf-8", errors="replace") as f:
            lock_lines = f.read().splitlines()
    except OSError:
        return None
    inode_pid: dict[int, int] = {}
    for line in lock_lines:
        parts = line.split()
        # e.g. "1: FLOCK  ADVISORY  WRITE 1234 08:02:5678 0 EOF" (may carry a "->" blocked marker)
        if "->" in parts:
            continue
        try:
            pid = int(parts[-4])
            inode = int(parts[-3].rsplit(":", 1)[1])
        except (IndexError, ValueError):
            continue
        inode_pid.setdefault(inode, pid)
    holders: dict[str, int] = {}
    if not inode_pid:
        return holders
    try:
        with os.scandir(PRESENCE_DIR) as entries:
            for entry in entries:
                if not entry.name.endswith(".lock"):
                    continue
                try:
                    ino = entry.inode()
                except OSError:
                    continue
                if ino in inode_pid:
                    holders[entry.name[: -len(".lock")]] = inode_pid[ino]
    except OSError:
        pass
    return holders


def _win_parent_pid_map() -> dict[int, int]:
    """Snapshot PID -> parent PID on Windows using Toolhelp32."""
    if sys.platform != "win32":
        return {}
    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", ctypes.c_uint32),
            ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_uint32),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == INVALID_HANDLE_VALUE or not snap:
        return {}
    ppid_map: dict[int, int] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                ppid_map[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
                if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)
    return ppid_map


def pid_is_descendant(pid: int, ancestor: int, max_depth: int = 32) -> bool:
    """Return True if `pid` is `ancestor` or one of its descendants."""
    if pid == ancestor:
        return True
    if sys.platform == "win32":
        ppid_map = _win_parent_pid_map()
        cur = pid
        seen: set[int] = set()
        for _ in range(max_depth):
            if cur == ancestor:
                return True
            if cur <= 0 or cur in seen:
                return False
            seen.add(cur)
            nxt = ppid_map.get(cur)
            if nxt is None or nxt == cur:
                return False
            cur = nxt
        return False
    cur = pid
    for _ in range(max_depth):
        if cur == ancestor:
            return True
        if cur <= 1:
            return False
        try:
            with open(f"/proc/{cur}/stat", "r", encoding="utf-8", errors="replace") as f:
                stat = f.read()
            # Field 4 (ppid) follows the parenthesised command name, which may contain spaces
            cur = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            return False
    return False


def _check_windows_file_lock(lock_file: Path) -> bool:
    """Non-blocking probe for an active lock on `lock_file` on Windows."""
    if sys.platform != "win32":
        return False
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    FILE_SHARE_DELETE = 0x00000004
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x80
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    ERROR_SHARING_VIOLATION = 32
    ERROR_LOCK_VIOLATION = 33
    LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
    LOCKFILE_EXCLUSIVE_LOCK = 0x00000002

    class OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", ctypes.c_uint32),
            ("OffsetHigh", ctypes.c_uint32),
            ("hEvent", ctypes.c_void_p),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = kernel32.CreateFileW(
        str(lock_file),
        GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle == INVALID_HANDLE_VALUE or not handle:
        err = ctypes.get_last_error()
        return err in (ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION)

    ov = OVERLAPPED()
    try:
        ok = kernel32.LockFileEx(
            ctypes.c_void_p(handle),
            LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY,
            0,
            1,
            0,
            ctypes.byref(ov),
        )
        if not ok:
            err = ctypes.get_last_error()
            return err in (ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION)
        kernel32.UnlockFileEx(ctypes.c_void_p(handle), 0, 1, 0, ctypes.byref(ov))
        return False
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


def check_presence_lock(conversation_id: str, holders: Optional[dict[str, int]] = None) -> bool:
    """Return True if another process holds a lock on presence/<id>.lock."""
    if holders is None:
        holders = presence_lock_holders()
    if holders is not None:
        return conversation_id in holders
    lock_file = PRESENCE_DIR / f"{conversation_id}.lock"
    if not lock_file.exists():
        return False
    if sys.platform == "win32":
        return _check_windows_file_lock(lock_file)
    if fcntl is None:
        return False
    # Fallback without /proc/locks: probe with a non-blocking flock
    fd = None
    try:
        fd = os.open(str(lock_file), os.O_RDONLY)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Acquired lock -> no active process holds it
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _connect_ro() -> Optional[sqlite3.Connection]:
    if not DB_PATH.exists():
        return None
    try:
        uri = f"{Path(DB_PATH).resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def search_fts_ids(query: str, limit: int = 2000) -> Optional[set[str]]:
    """Run FTS5 full-text search across conversation bodies, titles, and workspaces."""
    q = query.strip()
    if not q:
        return None
    conn = _connect_ro()
    if conn is None:
        return None
    try:
        # Quote tokens safely for FTS5 prefix search
        tokens = [t.replace('"', '""') for t in q.split() if t.strip()]
        if not tokens:
            return None
        fts_expr = " AND ".join(f'"{t}"*' for t in tokens)
        found: set[str] = set()
        try:
            rows = conn.execute(
                "SELECT DISTINCT conversation_id FROM conversations_fts WHERE conversations_fts MATCH ? LIMIT ?",
                (fts_expr, limit),
            ).fetchall()
            found.update(r["conversation_id"] for r in rows)
        except sqlite3.Error:
            if q.isascii():
                return None
        if not q.isascii():
            # AGY's unicode61 tokenizer keeps a whole CJK run as one token, so MATCH misses
            # substrings inside it. Fall back to a plain substring scan for non-ASCII queries.
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            rows = conn.execute(
                "SELECT DISTINCT conversation_id FROM conversations_fts "
                "WHERE user_body LIKE ? ESCAPE '\\' OR agent_body LIKE ? ESCAPE '\\' "
                "OR title LIKE ? ESCAPE '\\' LIMIT ?",
                (like, like, like, limit),
            ).fetchall()
            found.update(r["conversation_id"] for r in rows)
        return found
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def fetch_sessions(
    limit: int = 200,
    workspace_filter: Optional[str] = None,
    search_query: str = "",
) -> list[SessionInfo]:
    """Fetch conversation summaries from SQLite (read-only) merged with sidecar meta."""
    conn = _connect_ro()
    if conn is None:
        return []

    meta = load_meta()
    aliases: dict[str, str] = meta.get("aliases", {})
    pinned_set: set[str] = set(meta.get("pinned", []))

    fts_ids: Optional[set[str]] = None
    q_lower = search_query.strip().lower()
    if q_lower:
        fts_ids = search_fts_ids(q_lower)

    parent_map: dict[str, str] = {}
    try:
        for pr in conn.execute("SELECT conversation_id, parent_id FROM conversation_parents").fetchall():
            if pr["conversation_id"] and pr["parent_id"]:
                parent_map[str(pr["conversation_id"])] = str(pr["parent_id"])
    except sqlite3.Error:
        pass

    try:
        rows = conn.execute(
            """
            SELECT conversation_id, title, preview, step_count,
                   last_modified_time, workspace_uris, status,
                   not_fully_idle, parent_conversation_id, agent_name,
                   source, app_data_dir
            FROM conversation_summaries
            WHERE killed = 0
            ORDER BY last_modified_time DESC
            """
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    norm_filter = os.path.normcase(normalize_workspace_path(workspace_filter)) if workspace_filter else None
    results: list[SessionInfo] = []
    holders = presence_lock_holders()

    # Filters run before the limit, so search and workspace scope cover the whole history
    for r in rows:
        if len(results) >= limit:
            break
        cid = r["conversation_id"]
        if not cid:
            continue
        ws = parse_workspace_uri(r["workspace_uris"] or "")
        if norm_filter:
            if not ws:
                continue
            try:
                if os.path.normcase(normalize_workspace_path(ws)) != norm_filter:
                    continue
            except OSError:
                if ws != workspace_filter:
                    continue

        alias = aliases.get(cid)
        title = r["title"] or ""
        preview = r["preview"] or ""

        if q_lower:
            haystack = f"{cid} {title} {alias or ''} {ws} {preview}".lower()
            in_meta = q_lower in haystack
            in_fts = fts_ids is not None and cid in fts_ids
            if not (in_meta or in_fts):
                continue

        locked = check_presence_lock(cid, holders)
        app_dir = str(r["app_data_dir"] or "")
        # Skip ghost summaries re-hydrated from jetbox_summaries_proto.pb after local files were deleted
        if (
            app_dir in ("", "antigravity-cli")
            and not locked
            and not (CONVERSATIONS_DIR / f"{cid}.db").exists()
            and not (BRAIN_DIR / cid).exists()
        ):
            continue

        status_str = str(r["status"] or "")
        not_idle = bool(r["not_fully_idle"])

        results.append(
            SessionInfo(
                conversation_id=cid,
                title=title,
                preview=preview,
                step_count=int(r["step_count"] or 0),
                last_modified_time=str(r["last_modified_time"] or ""),
                last_modified_ts=parse_timestamp(str(r["last_modified_time"] or "")),
                workspace_path=ws,
                status=status_str,
                not_fully_idle=not_idle,
                parent_conversation_id=str(r["parent_conversation_id"] or "") or parent_map.get(cid, ""),
                agent_name=str(r["agent_name"] or ""),
                is_externally_locked=locked,
                lock_pid=(holders or {}).get(cid),
                waiting_for_user=("WAITING" in status_str),
                alias=alias,
                pinned=(cid in pinned_set),
            )
        )

    return results


@dataclasses.dataclass
class WorkspaceGroup:
    norm_path: str  # "" for sessions without a workspace
    display_path: str
    sessions: list[SessionInfo] = dataclasses.field(default_factory=list)
    unlinked_windows: list[object] = dataclasses.field(default_factory=list)
    pinned: bool = False
    exists: bool = False
    is_launch_cwd: bool = False

    @property
    def display_name(self) -> str:
        if not self.norm_path:
            return ""
        name = Path(self.norm_path).name
        return name or self.norm_path

    @property
    def total_count(self) -> int:
        return len(self.sessions) + len(self.unlinked_windows)

    @property
    def waiting_count(self) -> int:
        s_wait = sum(1 for s in self.sessions if s.state_kind == "waiting")
        u_wait = sum(1 for w in self.unlinked_windows if getattr(w, "waiting_for_user", False))
        return s_wait + u_wait

    @property
    def running_count(self) -> int:
        return sum(1 for s in self.sessions if s.state_kind in ("running", "background"))

    @property
    def active_count(self) -> int:
        s_act = sum(
            1
            for s in self.sessions
            if s.is_active_in_tmux or s.state_kind in ("waiting", "running", "background")
        )
        return s_act + len(self.unlinked_windows)

    @property
    def latest_ts(self) -> float:
        ts = max((s.last_modified_ts for s in self.sessions), default=0.0)
        if self.unlinked_windows and ts <= 0.0:
            return time.time()
        return ts


@dataclasses.dataclass
class WorkspaceSummary:
    norm_path: str
    session_count: int = 0
    latest_ts: float = 0.0
    pinned: bool = False
    is_current: bool = False

    @property
    def display_name(self) -> str:
        name = Path(self.norm_path).name
        return name or self.norm_path


def group_sessions_by_workspace(
    sessions: list[SessionInfo],
    unlinked_windows: Optional[list[object]] = None,
    pinned_workspaces: Optional[set[str]] = None,
    launch_cwd: str = "",
    include_empty_pinned: bool = True,
) -> list[WorkspaceGroup]:
    """Group sessions and unlinked tmux windows by normalized workspace directory."""
    pinned_list = [normalize_workspace_path(p) for p in (pinned_workspaces or set()) if p and p.strip()]
    pinned_keys = {_path_key(p) for p in pinned_list}
    norm_launch = normalize_workspace_path(launch_cwd) if launch_cwd else ""
    launch_key = _path_key(norm_launch)

    groups_by_key: dict[str, WorkspaceGroup] = {}

    def _get_group(raw_path: str) -> WorkspaceGroup:
        norm = normalize_workspace_path(raw_path)
        key = _path_key(norm)
        g = groups_by_key.get(key)
        if g is None:
            g = WorkspaceGroup(
                norm_path=norm,
                display_path=raw_path.strip() or norm,
                pinned=(key in pinned_keys) if key else False,
                exists=(os.path.isdir(norm) if norm else False),
                is_launch_cwd=(bool(launch_key) and key == launch_key),
            )
            groups_by_key[key] = g
        return g

    for s in sessions:
        _get_group(s.workspace_path).sessions.append(s)

    for w in unlinked_windows or []:
        _get_group(str(getattr(w, "cwd", "") or "")).unlinked_windows.append(w)

    if include_empty_pinned:
        for p in pinned_list:
            key = _path_key(p)
            if key and key not in groups_by_key:
                _get_group(p)

    groups = list(groups_by_key.values())
    for g in groups:
        g.sessions.sort(
            key=lambda s: (
                s.state_kind != "waiting",
                not (s.is_active_in_tmux or s.state_kind in ("running", "background")),
                not s.pinned,
                -s.last_modified_ts,
            )
        )
        g.unlinked_windows.sort(key=lambda w: (not getattr(w, "waiting_for_user", False), str(getattr(w, "window_name", ""))))

    groups.sort(
        key=lambda g: (
            g.waiting_count == 0,
            not g.pinned,
            g.active_count == 0,
            g.norm_path == "",
            not g.is_launch_cwd,
            -g.latest_ts,
            g.norm_path.lower(),
        )
    )
    return groups


def list_known_workspaces(
    current_cwd: str = "",
    extra_paths: Optional[list[str]] = None,
    only_existing: bool = True,
) -> list[WorkspaceSummary]:
    """Return known workspaces aggregated from AGY history, pins, and current/extra paths."""
    pinned_set = get_pinned_workspaces()
    pinned_keys = {_path_key(p) for p in pinned_set}
    norm_current = normalize_workspace_path(current_cwd) if current_cwd else ""
    current_key = _path_key(norm_current)

    summaries: dict[str, WorkspaceSummary] = {}

    def _ensure(raw_path: str) -> Optional[WorkspaceSummary]:
        norm = normalize_workspace_path(raw_path)
        if not norm:
            return None
        if only_existing and not os.path.isdir(norm):
            return None
        key = _path_key(norm)
        item = summaries.get(key)
        if item is None:
            item = WorkspaceSummary(
                norm_path=norm,
                pinned=(key in pinned_keys),
                is_current=(bool(current_key) and key == current_key),
            )
            summaries[key] = item
        return item

    conn = _connect_ro()
    if conn is not None:
        try:
            rows = conn.execute(
                """
                SELECT conversation_id, workspace_uris, last_modified_time, app_data_dir
                FROM conversation_summaries
                WHERE killed = 0
                """
            ).fetchall()
            for r in rows:
                cid = r["conversation_id"]
                app_dir = str(r["app_data_dir"] or "")
                if (
                    cid
                    and app_dir in ("", "antigravity-cli")
                    and not (CONVERSATIONS_DIR / f"{cid}.db").exists()
                    and not (BRAIN_DIR / cid).exists()
                ):
                    continue
                ws = parse_workspace_uri(r["workspace_uris"] or "")
                if not ws:
                    continue
                item = _ensure(ws)
                if item is None:
                    continue
                item.session_count += 1
                ts = parse_timestamp(str(r["last_modified_time"] or ""))
                if ts > item.latest_ts:
                    item.latest_ts = ts
        except sqlite3.Error:
            pass
        finally:
            conn.close()

    for p in pinned_set:
        _ensure(p)
    if current_cwd:
        _ensure(current_cwd)
    for p in extra_paths or []:
        if p:
            _ensure(p)

    result = list(summaries.values())
    result.sort(
        key=lambda w: (
            not w.is_current,
            not w.pinned,
            -w.latest_ts,
            w.norm_path.lower(),
        )
    )
    return result


def build_session_tree(sessions: list[SessionInfo]) -> list[tuple[SessionInfo, str]]:
    """Order sessions into a parent->child tree with box-drawing prefixes.

    Orphans (whose parent is not in `sessions`) are treated as roots, and cycles
    are broken safely so every input session appears exactly once.
    """
    by_id = {s.conversation_id: s for s in sessions}
    children: dict[str, list[SessionInfo]] = {}
    roots: list[SessionInfo] = []

    for s in sessions:
        pid = s.parent_conversation_id
        if pid and pid in by_id and pid != s.conversation_id:
            children.setdefault(pid, []).append(s)
        else:
            roots.append(s)

    ordered: list[tuple[SessionInfo, str]] = []
    visited: set[str] = set()

    def _visit(node: SessionInfo, prefix: str, child_indent: str) -> None:
        if node.conversation_id in visited:
            return
        visited.add(node.conversation_id)
        ordered.append((node, prefix))
        kids = [c for c in children.get(node.conversation_id, []) if c.conversation_id not in visited]
        for idx, kid in enumerate(kids):
            is_last = idx == len(kids) - 1
            branch = "└─ " if is_last else "├─ "
            next_indent = child_indent + ("   " if is_last else "│  ")
            _visit(kid, child_indent + branch, next_indent)

    for root in roots:
        _visit(root, "", "")

    # Any remaining nodes involved in a parent cycle become roots
    for s in sessions:
        if s.conversation_id not in visited:
            _visit(s, "", "")

    return ordered


def load_transcript_preview(conversation_id: str, max_messages: int = 8) -> list[tuple[str, str]]:
    """Return list of (role, text) tuples from the tail of transcript.jsonl."""
    path = BRAIN_DIR / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
    if not path.exists():
        return []

    messages: list[tuple[str, str]] = []
    try:
        # Read tail efficiently (up to last 256 KB)
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > 262144:
                f.seek(size - 262144)
                f.readline()  # discard partial first line
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []

    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue

        step_type = obj.get("type", "")
        source = obj.get("source", "")

        if step_type == "USER_INPUT" and source == "USER_EXPLICIT":
            content = str(obj.get("content", ""))
            m = USER_REQ_RE.search(content)
            text = m.group(1).strip() if m else content.strip()
            if text:
                messages.append(("USER", text[:600]))
        elif step_type == "PLANNER_RESPONSE":
            # Look for visible response text across possible keys
            text = (
                obj.get("response")
                or obj.get("content")
                or obj.get("text")
                or obj.get("message")
                or ""
            )
            if isinstance(text, str) and text.strip():
                messages.append(("AGENT", text.strip()[:700]))

    return messages[-max_messages:]


def build_handover_context(session: SessionInfo, max_messages: int = 6) -> str:
    """Build a concise cross-session handover summary from transcript & artifacts."""
    safe_title = " ".join(session.display_title.split())
    lines = [
        f'[Context from AGY Session: "{safe_title}" ({session.conversation_id[:8]})]',
    ]
    if session.workspace_path:
        lines.append(f"Workspace: {session.workspace_path}")

    brain_dir = BRAIN_DIR / session.conversation_id
    if brain_dir.is_dir():
        try:
            artifacts = [
                str(p)
                for p in sorted(brain_dir.iterdir())
                if p.is_file() and not p.name.startswith(".")
            ][:5]
            if artifacts:
                lines.append("Artifacts: " + ", ".join(artifacts))
        except OSError:
            pass

    msgs = load_transcript_preview(session.conversation_id, max_messages=max_messages)
    if msgs:
        lines.append("Recent conversation:")
        for role, text in msgs:
            compact = " ".join(text.split())
            if len(compact) > 260:
                compact = compact[:257] + "..."
            label = "User" if role == "USER" else "AGY"
            lines.append(f"- {label}: {compact}")
    elif session.preview.strip():
        lines.append(f"Preview: {session.preview.strip()[:300]}")

    import i18n

    lines.append("")
    lines.append(i18n.t("handover_prompt_footer"))
    return "\n".join(lines)


def _read_varint(buf: bytes, idx: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while idx < len(buf):
        b = buf[idx]
        idx += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, idx
        shift += 7
    raise ValueError("truncated varint")


def _strip_jetbox_pb(remove_ids: set[str]) -> None:
    """Remove deleted conversation_id entries from jetbox_summaries_proto.pb.

    AGY mirrors conversation summaries in this protobuf map (top-level field 1,
    wire type 2, sub-field 1 = conversation_id string). If not stripped here,
    AGY re-hydrates deleted rows back into conversation_summaries.db on restart.
    """
    if not remove_ids or not JETBOX_PB_PATH.exists():
        return
    try:
        raw = JETBOX_PB_PATH.read_bytes()
    except OSError:
        return

    out = bytearray()
    i = 0
    n = len(raw)
    changed = False
    try:
        while i < n:
            start = i
            tag, i = _read_varint(raw, i)
            field_num = tag >> 3
            wire_type = tag & 7
            if wire_type == 0:
                _, i = _read_varint(raw, i)
                out.extend(raw[start:i])
            elif wire_type == 1:
                i += 8
                out.extend(raw[start:i])
            elif wire_type == 2:
                length, i = _read_varint(raw, i)
                payload_start = i
                i += length
                if i > n:
                    return
                drop = False
                if field_num == 1 and length > 2 and raw[payload_start] == 0x0A:
                    slen, sidx = _read_varint(raw, payload_start + 1)
                    if sidx + slen <= i:
                        cid = raw[sidx : sidx + slen].decode("utf-8", errors="ignore")
                        if cid in remove_ids:
                            drop = True
                            changed = True
                if not drop:
                    out.extend(raw[start:i])
            elif wire_type == 5:
                i += 4
                out.extend(raw[start:i])
            else:
                # Unknown wire type: abort safely without modifying file
                return
    except Exception:
        return

    if changed:
        try:
            tmp = JETBOX_PB_PATH.with_suffix(".tmp")
            tmp.write_bytes(bytes(out))
            tmp.replace(JETBOX_PB_PATH)
        except OSError:
            pass


def delete_sessions(conversation_ids: list[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """Permanently delete sessions from AGY DB, disk artifacts, cache, and sidecar meta.

    Returns (deleted_ids, failed_list[(cid, error_message)]).
    """
    unique_ids = list(dict.fromkeys(cid for cid in conversation_ids if cid))
    if not unique_ids:
        return [], []

    deleted: list[str] = []
    failed: list[tuple[str, str]] = []

    # 1. Remove per-conversation files & directories on disk
    for cid in unique_ids:
        errs: list[str] = []
        # conversations/<cid>.db (+ -wal, -shm)
        for suffix in ("", "-wal", "-shm"):
            p = CONVERSATIONS_DIR / f"{cid}.db{suffix}"
            try:
                if p.exists():
                    p.unlink()
            except OSError as exc:
                errs.append(str(exc))

        # brain/<cid>/
        brain_path = BRAIN_DIR / cid
        try:
            if brain_path.exists():
                shutil.rmtree(brain_path)
        except OSError as exc:
            errs.append(str(exc))

        # annotations/<cid>.pbtxt & presence/<cid>.lock
        for p in (ANNOTATIONS_DIR / f"{cid}.pbtxt", PRESENCE_DIR / f"{cid}.lock"):
            try:
                if p.exists():
                    p.unlink()
            except OSError as exc:
                errs.append(str(exc))

        # implicit/<cid>* if any
        if IMPLICIT_DIR.exists():
            for p in IMPLICIT_DIR.glob(f"{cid}*"):
                try:
                    if p.is_dir():
                        shutil.rmtree(p)
                    else:
                        p.unlink()
                except OSError as exc:
                    errs.append(str(exc))

        if errs:
            failed.append((cid, "; ".join(errs)))
        else:
            deleted.append(cid)

    # 2. Remove DB rows only for sessions whose files are really gone, so a failed file
    #    removal never leaves artifacts on disk with no index entry pointing at them.
    if deleted and DB_PATH.exists():
        conn = None
        try:
            conn = sqlite3.connect(str(DB_PATH), timeout=5.0)
            conn.execute("PRAGMA busy_timeout = 5000")
            with conn:
                for cid in deleted:
                    conn.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (cid,))
                    try:
                        conn.execute("DELETE FROM conversations_fts WHERE conversation_id = ?", (cid,))
                    except sqlite3.Error:
                        pass
                    try:
                        conn.execute(
                            "DELETE FROM conversation_parents WHERE conversation_id = ? OR parent_id = ?",
                            (cid, cid),
                        )
                    except sqlite3.Error:
                        pass
        except sqlite3.Error as exc:
            # Files are gone, so fetch_sessions hides the leftover rows as ghosts; still report it
            failed.extend((cid, f"DB error: {exc}") for cid in deleted)
            deleted = []
        finally:
            if conn is not None:
                conn.close()

    # 2b. Strip entries from jetbox_summaries_proto.pb so AGY doesn't re-hydrate them
    _strip_jetbox_pb(set(unique_ids) - {cid for cid, _ in failed})

    deleted_set = set(deleted)

    # 3. Clean cache/last_conversations.json
    if deleted_set and LAST_CONV_CACHE_PATH.exists():
        try:
            with LAST_CONV_CACHE_PATH.open("r", encoding="utf-8") as f:
                cache = json.load(f)
            if isinstance(cache, dict):
                new_cache = {k: v for k, v in cache.items() if v not in deleted_set}
                if len(new_cache) != len(cache):
                    tmp = LAST_CONV_CACHE_PATH.with_suffix(".tmp")
                    with tmp.open("w", encoding="utf-8") as f:
                        json.dump(new_cache, f, indent=2)
                    tmp.replace(LAST_CONV_CACHE_PATH)
        except Exception:
            pass

    # 4. Clean sidecar metadata (aliases & pinned)
    if deleted_set:
        try:
            meta = load_meta()
            aliases = meta.get("aliases", {})
            pinned = meta.get("pinned", [])
            changed = False
            for cid in deleted_set:
                if cid in aliases:
                    del aliases[cid]
                    changed = True
            new_pinned = [c for c in pinned if c not in deleted_set]
            if len(new_pinned) != len(pinned):
                meta["pinned"] = new_pinned
                changed = True
            if changed:
                meta["aliases"] = aliases
                save_meta(meta)
        except Exception:
            pass

    return deleted, failed

