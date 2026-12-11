"""Version tracking, background update checks, and self-update for AGY Session Manager."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

APP_VERSION = "0.2.0"
APP_DIR = Path(__file__).resolve().parent
UPDATE_CACHE_PATH = Path.home() / ".cache" / "agy-session-manager" / "update_check.json"
UPDATE_CHECK_TTL_SEC = 6 * 3600  # 6 hours


@dataclasses.dataclass
class VersionInfo:
    version: str = APP_VERSION
    commit: str = ""
    full_commit: str = ""
    branch: str = ""
    commit_date: str = ""
    dirty: bool = False
    is_git_repo: bool = False

    def short_label(self) -> str:
        if self.commit:
            dirty_s = "*" if self.dirty else ""
            return f"v{self.version} ({self.commit}{dirty_s})"
        return f"v{self.version}"

    def full_label(self) -> str:
        parts = [f"v{self.version}"]
        meta: list[str] = []
        if self.commit:
            meta.append(self.commit + ("-dirty" if self.dirty else ""))
        if self.branch:
            meta.append(self.branch)
        if self.commit_date:
            meta.append(self.commit_date)
        if meta:
            parts.append(f"({', '.join(meta)})")
        return " ".join(parts)


@dataclasses.dataclass
class UpdateStatus:
    local: VersionInfo
    remote_commit: str = ""
    update_available: bool = False
    error: str = ""
    checked_at: float = 0.0

    @property
    def remote_short(self) -> str:
        return self.remote_commit[:7] if self.remote_commit else ""


def _git_cmd(*args: str, network: bool = False) -> list[str]:
    cmd = ["git", "-C", str(APP_DIR)]
    # On Windows, Schannel ignores GIT_SSL_CAINFO; switch to OpenSSL when a custom CA bundle is configured.
    if network and sys.platform == "win32" and os.environ.get("GIT_SSL_CAINFO"):
        cmd.extend(["-c", "http.sslBackend=openssl"])
    cmd.extend(args)
    return cmd


def _run_git(
    *args: str,
    timeout: float = 5.0,
    network: bool = False,
) -> subprocess.CompletedProcess:
    kwargs: dict[str, object] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "check": False,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        return subprocess.run(_git_cmd(*args, network=network), **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(args, returncode=1, stdout="", stderr=str(exc))


def get_local_version_info() -> VersionInfo:
    """Inspect APP_VERSION and local git metadata (never touches network)."""
    info = VersionInfo(version=APP_VERSION)
    if not (APP_DIR / ".git").exists():
        return info

    res_full = _run_git("rev-parse", "HEAD", timeout=2.0)
    if res_full.returncode != 0:
        return info

    info.is_git_repo = True
    info.full_commit = res_full.stdout.strip()
    info.commit = info.full_commit[:7]

    res_branch = _run_git("rev-parse", "--abbrev-ref", "HEAD", timeout=2.0)
    if res_branch.returncode == 0:
        info.branch = res_branch.stdout.strip()

    res_date = _run_git("log", "-1", "--format=%cs", timeout=2.0)
    if res_date.returncode == 0:
        info.commit_date = res_date.stdout.strip()

    res_dirty = _run_git("status", "--porcelain", timeout=2.0)
    if res_dirty.returncode == 0:
        info.dirty = bool(res_dirty.stdout.strip())

    return info


def _load_cache() -> Optional[dict]:
    try:
        with UPDATE_CACHE_PATH.open("r", encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _save_cache(payload: dict) -> None:
    try:
        UPDATE_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = UPDATE_CACHE_PATH.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        tmp.replace(UPDATE_CACHE_PATH)
    except OSError:
        pass


def _is_ancestor(commit_sha: str) -> bool:
    """Return True if commit_sha is already in local HEAD history."""
    if not commit_sha:
        return True
    res = _run_git("merge-base", "--is-ancestor", commit_sha, "HEAD", timeout=2.0)
    return res.returncode == 0


def check_for_updates(force: bool = False, timeout: float = 6.0) -> UpdateStatus:
    """Check whether `origin/<branch>` has commits ahead of local HEAD.

    Uses a 6-hour cache unless `force=True`. Never modifies the working tree.
    """
    local = get_local_version_info()
    if not local.is_git_repo or not local.branch or local.branch == "HEAD":
        return UpdateStatus(local=local, error="not a tracked git branch")

    if not force and os.environ.get("AGYM_NO_UPDATE_CHECK", "").strip() in ("1", "true", "yes"):
        return UpdateStatus(local=local)

    now = time.time()
    if not force:
        cached = _load_cache()
        if (
            cached
            and cached.get("branch") == local.branch
            and (now - float(cached.get("checked_at") or 0.0)) < UPDATE_CHECK_TTL_SEC
        ):
            remote_sha = str(cached.get("remote_commit") or "")
            avail = bool(remote_sha and remote_sha != local.full_commit and not _is_ancestor(remote_sha))
            return UpdateStatus(
                local=local,
                remote_commit=remote_sha,
                update_available=avail,
                checked_at=float(cached.get("checked_at") or now),
            )

    res = _run_git("ls-remote", "origin", f"refs/heads/{local.branch}", timeout=timeout, network=True)
    if res.returncode != 0:
        return UpdateStatus(local=local, error=(res.stderr or "network error").strip(), checked_at=now)

    remote_sha = ""
    for line in res.stdout.splitlines():
        parts = line.split()
        if parts:
            remote_sha = parts[0].strip()
            break

    if not remote_sha:
        return UpdateStatus(local=local, error="remote branch not found", checked_at=now)

    _save_cache(
        {
            "checked_at": now,
            "branch": local.branch,
            "remote_commit": remote_sha,
        }
    )
    avail = remote_sha != local.full_commit and not _is_ancestor(remote_sha)
    return UpdateStatus(
        local=local,
        remote_commit=remote_sha,
        update_available=avail,
        checked_at=now,
    )


def _sync_venv_deps() -> tuple[bool, str]:
    req = APP_DIR / "requirements.txt"
    if not req.is_file():
        return True, ""
    if sys.platform == "win32":
        venv_py = APP_DIR / ".venv" / "Scripts" / "python.exe"
    else:
        venv_py = APP_DIR / ".venv" / "bin" / "python"
    py = str(venv_py) if venv_py.is_file() else sys.executable
    kwargs: dict[str, object] = {
        "capture_output": True,
        "text": True,
        "timeout": 120,
        "check": False,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run([py, "-m", "pip", "install", "--quiet", "-r", str(req)], **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if res.returncode != 0:
        return False, (res.stderr or res.stdout or "pip install failed").strip()
    return True, ""


def run_update() -> tuple[bool, str, bool]:
    """Pull latest fast-forward commits from origin and sync Python dependencies.

    Returns (ok, message, updated_changed).
    """
    local = get_local_version_info()
    if not local.is_git_repo:
        return False, f"Cannot auto-update: {APP_DIR} is not a git repository.", False
    if not local.branch or local.branch == "HEAD":
        return False, "Cannot auto-update on a detached HEAD. Checkout a branch first.", False
    if local.dirty:
        return False, "Working tree has uncommitted changes. Commit or stash them before updating.", False

    fetch = _run_git("fetch", "origin", local.branch, timeout=30.0, network=True)
    if fetch.returncode != 0:
        return False, f"git fetch failed: {(fetch.stderr or fetch.stdout).strip()}", False

    remote_ref = f"origin/{local.branch}"
    log_res = _run_git("log", "--oneline", f"HEAD..{remote_ref}", timeout=5.0)
    incoming = [ln.strip() for ln in log_res.stdout.splitlines() if ln.strip()]
    if not incoming:
        _save_cache({"checked_at": time.time(), "branch": local.branch, "remote_commit": local.full_commit})
        return True, f"Already up to date ({local.full_label()}).", False

    pull = _run_git("pull", "--ff-only", "origin", local.branch, timeout=30.0, network=True)
    if pull.returncode != 0:
        return False, f"git pull --ff-only failed: {(pull.stderr or pull.stdout).strip()}", False

    dep_ok, dep_err = _sync_venv_deps()
    if not dep_ok:
        return False, f"Pulled commits, but dependency sync failed: {dep_err}", True

    if sys.platform != "win32":
        for fname in ("agym", "double_left.sh", "tui.py", "install.sh", "agym_cli.py"):
            fp = APP_DIR / fname
            if fp.is_file():
                try:
                    os.chmod(fp, fp.stat().st_mode | 0o111)
                except OSError:
                    pass

    after = get_local_version_info()
    _save_cache({"checked_at": time.time(), "branch": after.branch, "remote_commit": after.full_commit})
    summary = "\n".join(f"  - {ln}" for ln in incoming[:10])
    if len(incoming) > 10:
        summary += f"\n  ... (+{len(incoming) - 10} more)"
    msg = (
        f"Updated {local.commit} -> {after.commit} ({len(incoming)} commit(s)):\n"
        f"{summary}\n"
        "Restart agym to load the new version."
    )
    return True, msg, True
