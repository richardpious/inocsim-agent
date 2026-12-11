import asyncio
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Optional

from paths import get_project_root

logger = logging.getLogger("BooksimGit")

BOOKSIM_GITIGNORE = "\n".join([
    "*.o",
    "*.d",
    "*.a",
    "*.swp",
    "*~",
    "src/booksim",
    "src/lex.yy.c",
    "src/y.tab.c",
    "src/y.tab.h",
    "*.vcd",
    "*.vcd.gz",
    "*.log",
    "active_packets_out.txt",
    "",
])

_IGNORED_EXTENSIONS = (".o", ".d", ".a", ".swp", ".vcd", ".vcd.gz", ".log", "~")
_IGNORED_FILENAMES = {"lex.yy.c", "y.tab.c", "y.tab.h", "active_packets_out.txt", ".gitignore"}

_USER_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_WATCHER_SUPPRESS_UNTIL: dict[str, float] = {}


def suppress_watcher(username: str, seconds: float = 1.5) -> None:
    """Temporarily suppress auto-branching from filesystem watcher events during controlled ops."""
    with _LOCKS_GUARD:
        _WATCHER_SUPPRESS_UNTIL[username] = max(
            _WATCHER_SUPPRESS_UNTIL.get(username, 0.0),
            time.monotonic() + seconds,
        )


def is_watcher_suppressed(username: str) -> bool:
    """Return True if controlled backend git/file operations are currently mutating this user's repo."""
    with _LOCKS_GUARD:
        return time.monotonic() < _WATCHER_SUPPRESS_UNTIL.get(username, 0.0)


def get_user_booksim_lock(username: str) -> threading.RLock:
    """Return a re-entrant lock scoped to a single user's BookSim repository."""
    with _LOCKS_GUARD:
        lock = _USER_LOCKS.get(username)
        if lock is None:
            lock = threading.RLock()
            _USER_LOCKS[username] = lock
        return lock


def get_user_booksim_dir(username: str) -> str:
    """Return the host path to a user's single BookSim repository."""
    return os.path.join(get_project_root(), "logs", username, "booksim")


def extract_booksim_source_user(filepath: str) -> Optional[str]:
    """
    If `filepath` points to a BookSim source file under `logs/<username>/booksim/`,
    return `<username>`. Build artifacts, `.git` internals, and non-booksim paths return None.
    """
    root_dir = get_project_root()
    abs_path = os.path.abspath(filepath) if os.path.isabs(filepath) else os.path.abspath(os.path.join(root_dir, filepath))
    try:
        rel = os.path.relpath(abs_path, root_dir)
    except ValueError:
        return None

    parts = rel.split(os.sep)
    if len(parts) < 4 or parts[0] != "logs" or parts[2] != "booksim":
        return None

    username = parts[1]
    subparts = parts[3:]
    if ".git" in subparts:
        return None

    filename = subparts[-1]
    if filename in _IGNORED_FILENAMES or filename.startswith(".") and filename.endswith(".swp"):
        return None
    if filename.endswith(_IGNORED_EXTENSIONS):
        return None
    if subparts == ["src", "booksim"]:
        return None

    return username


def _read_current_session(username: str) -> Optional[str]:
    marker_path = os.path.join(get_project_root(), "logs", username, ".current_session")
    if os.path.isfile(marker_path):
        try:
            with open(marker_path, "r", encoding="utf-8") as f:
                title = f.read().strip()
                return title or None
        except OSError:
            pass
    return None


def _run_git(
    repo_dir: str, *args: str, check: bool = True, timeout: float = 30.0
) -> subprocess.CompletedProcess:
    cmd = ["git", "-c", f"safe.directory={repo_dir}", *args]
    res = subprocess.run(
        cmd,
        cwd=repo_dir,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if check and res.returncode != 0:
        err = (res.stderr or res.stdout or "git command failed").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {err}")
    return res


def _sanitize_branch_name(raw: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", (raw or "").strip().lower()).strip("-._")
    if not slug or slug in {"head", "main"}:
        slug = "edit"
    return slug[:60]


def _unique_branch_name(repo_dir: str, base_name: str) -> str:
    res = _run_git(repo_dir, "for-each-ref", "--format=%(refname:short)", "refs/heads/")
    existing = {line.strip() for line in res.stdout.splitlines() if line.strip()}
    if base_name not in existing:
        return base_name
    idx = 2
    while f"{base_name}-{idx}" in existing:
        idx += 1
    return f"{base_name}-{idx}"


def init_user_booksim(username: str) -> str:
    """
    Ensure `logs/<username>/booksim` exists and is initialized as a local Git repo
    on `main` with a baseline commit of BookSim source code.
    """
    root_dir = get_project_root()
    master_booksim = os.path.join(root_dir, "booksim")
    user_booksim = get_user_booksim_dir(username)

    with get_user_booksim_lock(username):
        suppress_watcher(username, 2.0)
        try:
            os.makedirs(os.path.dirname(user_booksim), exist_ok=True)
            if os.path.isdir(master_booksim) and not os.path.exists(user_booksim):
                shutil.copytree(master_booksim, user_booksim, symlinks=True, dirs_exist_ok=True)

            if not os.path.isdir(user_booksim):
                raise RuntimeError(f"Master booksim directory not found at {master_booksim}")

            gitignore_path = os.path.join(user_booksim, ".gitignore")
            if not os.path.isfile(gitignore_path):
                with open(gitignore_path, "w", encoding="utf-8") as f:
                    f.write(BOOKSIM_GITIGNORE)

            git_dir = os.path.join(user_booksim, ".git")
            if not os.path.isdir(git_dir):
                _run_git(user_booksim, "init", "-b", "main")
                _run_git(user_booksim, "config", "user.name", username)
                _run_git(user_booksim, "config", "user.email", f"{username}@bookin.local")
                _run_git(user_booksim, "add", "-A")
                _run_git(user_booksim, "commit", "--allow-empty", "-m", "Initial BookSim baseline")
        finally:
            suppress_watcher(username, 1.0)

    return user_booksim


def _head_info(repo_dir: str) -> tuple[str, str, bool]:
    branch_res = _run_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD")
    branch = branch_res.stdout.strip()
    commit_res = _run_git(repo_dir, "rev-parse", "--short", "HEAD", check=False)
    commit = commit_res.stdout.strip() if commit_res.returncode == 0 else ""
    is_detached = branch == "HEAD"
    return branch, commit, is_detached


def _list_changed_files(repo_dir: str) -> list[str]:
    status_res = _run_git(repo_dir, "status", "--porcelain")
    changed = []
    for line in status_res.stdout.splitlines():
        if len(line) >= 4:
            changed.append(line[3:].strip())
    return changed


def get_git_status(username: str) -> dict:
    """Return current branch, dirty state, and all branches for the user's BookSim repo."""
    repo_dir = init_user_booksim(username)
    with get_user_booksim_lock(username):
        branch, commit, is_detached = _head_info(repo_dir)
        changed_files = _list_changed_files(repo_dir)
        refs_res = _run_git(
            repo_dir,
            "for-each-ref",
            "--sort=-committerdate",
            "--format=%(refname:short)\t%(objectname:short)\t%(committerdate:iso-strict)\t%(subject)",
            "refs/heads/",
        )
        branches = []
        for line in refs_res.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t", 3)
            name = parts[0]
            branches.append({
                "name": name,
                "commit": parts[1] if len(parts) > 1 else "",
                "updated_at": parts[2] if len(parts) > 2 else "",
                "message": parts[3] if len(parts) > 3 else "",
                "is_baseline": name == "main",
            })

        # Keep 'main' pinned at the top for quick baseline access
        branches.sort(key=lambda b: (0 if b["name"] == "main" else 1))
        return {
            "current_branch": branch,
            "commit": commit,
            "is_detached": is_detached,
            "is_dirty": len(changed_files) > 0,
            "changed_files": changed_files,
            "branches": branches,
        }


def ensure_branch_for_edit(username: str, session_title: Optional[str] = None) -> dict:
    """
    Automatic branch-on-edit trigger:
    If HEAD is currently on `main` or detached, fork a new branch automatically
    while keeping any working-tree edits intact.
    """
    repo_dir = init_user_booksim(username)
    with get_user_booksim_lock(username):
        branch, commit, is_detached = _head_info(repo_dir)
        if branch == "main" or is_detached:
            base = _sanitize_branch_name(session_title or _read_current_session(username) or "edit")
            new_branch = _unique_branch_name(repo_dir, base)
            _run_git(repo_dir, "checkout", "-b", new_branch)
            logger.info(f"Auto-created BookSim branch '{new_branch}' for user '{username}' (was '{branch}')")
            return {"branch": new_branch, "commit": commit, "created": True, "previous_branch": branch}
        return {"branch": branch, "commit": commit, "created": False}


def checkpoint_commit(
    username: str,
    message: str = "Auto-checkpoint",
    session_title: Optional[str] = None,
) -> dict:
    """
    Silently commit pending BookSim source changes to the active feature branch
    (auto-branching off `main` / detached HEAD first if needed).
    """
    repo_dir = init_user_booksim(username)
    with get_user_booksim_lock(username):
        changed = _list_changed_files(repo_dir)
        branch, commit, _ = _head_info(repo_dir)
        if not changed:
            return {"committed": False, "branch": branch, "commit": commit, "created_branch": False}

        branch_info = ensure_branch_for_edit(username, session_title=session_title)
        _run_git(repo_dir, "add", "-A")
        # Re-check staged diff in case ignored/empty edge cases cleared everything
        diff_res = _run_git(repo_dir, "diff", "--cached", "--quiet", check=False)
        if diff_res.returncode == 0:
            return {
                "committed": False,
                "branch": branch_info["branch"],
                "commit": branch_info["commit"],
                "created_branch": branch_info["created"],
            }

        _run_git(repo_dir, "commit", "-m", message)
        new_branch, new_commit, _ = _head_info(repo_dir)
        return {
            "committed": True,
            "branch": new_branch,
            "commit": new_commit,
            "created_branch": branch_info["created"],
        }


def build_booksim(username: str, clean: bool = False) -> tuple[bool, str]:
    """Compile `logs/<username>/booksim/src/booksim`, falling back to clean build on failure."""
    repo_dir = get_user_booksim_dir(username)
    src_dir = os.path.join(repo_dir, "src")
    if not os.path.isdir(src_dir):
        return False, f"Source directory not found: {src_dir}"

    jobs = str(max(1, os.cpu_count() or 2))

    def _make(*targets: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["make", f"-j{jobs}", *targets],
            cwd=src_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120.0,
        )

    if clean:
        _make("clean")
    res = _make()
    if res.returncode != 0 and not clean:
        _make("clean")
        res = _make()

    output = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
    return res.returncode == 0, output


def checkout_branch(
    username: str,
    target_branch: str,
    session_title: Optional[str] = None,
    rebuild: bool = True,
) -> dict:
    """
    Switch to `target_branch` (auto-checkpointing any dirty edits on the current branch first)
    and rebuild the BookSim binary when HEAD changes.
    """
    repo_dir = init_user_booksim(username)
    target = (target_branch or "").strip()
    if not target:
        raise ValueError("Target branch is required")

    with get_user_booksim_lock(username):
        current_branch, current_commit, is_detached = _head_info(repo_dir)
        if not is_detached and current_branch == target:
            binary_path = os.path.join(repo_dir, "src", "booksim")
            build_ok = True
            build_out = ""
            if rebuild and not os.path.isfile(binary_path):
                build_ok, build_out = build_booksim(username)
            return {
                "branch": target,
                "commit": current_commit,
                "already_active": True,
                "build_success": build_ok,
                "build_output": build_out,
                "status": get_git_status(username),
            }

        # Verify target ref exists
        verify_res = _run_git(repo_dir, "rev-parse", "--verify", target, check=False)
        if verify_res.returncode != 0:
            raise ValueError(f"Branch or commit '{target}' does not exist")

        # Save uncommitted work on current branch before leaving it
        checkpoint_commit(
            username,
            message="Auto-checkpoint before branch switch",
            session_title=session_title,
        )

        old_full_sha = _run_git(repo_dir, "rev-parse", "HEAD").stdout.strip()
        suppress_watcher(username, 3.0)
        try:
            _run_git(repo_dir, "checkout", target)
        finally:
            suppress_watcher(username, 1.5)
        new_full_sha = _run_git(repo_dir, "rev-parse", "HEAD").stdout.strip()

        binary_path = os.path.join(repo_dir, "src", "booksim")
        build_ok = True
        build_out = ""
        if rebuild and (old_full_sha != new_full_sha or not os.path.isfile(binary_path)):
            build_ok, build_out = build_booksim(username)

        new_branch, new_commit, _ = _head_info(repo_dir)
        return {
            "branch": new_branch,
            "commit": new_commit,
            "already_active": False,
            "build_success": build_ok,
            "build_output": build_out,
            "status": get_git_status(username),
        }


def rename_branch(username: str, old_name: str, new_name: str) -> dict:
    """Rename a non-main branch."""
    repo_dir = init_user_booksim(username)
    old_clean = (old_name or "").strip()
    new_clean = _sanitize_branch_name(new_name)
    if old_clean == "main":
        raise ValueError("Cannot rename the baseline 'main' branch")
    if new_clean == "main":
        raise ValueError("Cannot rename a branch to 'main'")

    with get_user_booksim_lock(username):
        final_name = _unique_branch_name(repo_dir, new_clean)
        _run_git(repo_dir, "branch", "-m", old_clean, final_name)
        return {"old_name": old_clean, "new_name": final_name, "status": get_git_status(username)}


def delete_branch(username: str, branch_name: str) -> dict:
    """Delete a non-main branch (switching to `main` and rebuilding if currently checked out)."""
    repo_dir = init_user_booksim(username)
    target = (branch_name or "").strip()
    if target == "main":
        raise ValueError("Cannot delete the baseline 'main' branch")

    with get_user_booksim_lock(username):
        current_branch, _, is_detached = _head_info(repo_dir)
        build_ok = True
        build_out = ""
        if not is_detached and current_branch == target:
            res = checkout_branch(username, "main", rebuild=True)
            build_ok = res["build_success"]
            build_out = res["build_output"]
        _run_git(repo_dir, "branch", "-D", target)
        return {
            "deleted": target,
            "build_success": build_ok,
            "build_output": build_out,
            "status": get_git_status(username),
        }


def write_run_git_info(username: str, run_dir: str) -> None:
    """Persist current BookSim branch/commit metadata into a simulation run folder."""
    import json

    repo_dir = get_user_booksim_dir(username)
    if not os.path.isdir(os.path.join(repo_dir, ".git")):
        return
    try:
        with get_user_booksim_lock(username):
            branch, commit, is_detached = _head_info(repo_dir)
        info_path = os.path.join(run_dir, "git_info.json")
        with open(info_path, "w", encoding="utf-8") as f:
            json.dump({"branch": branch, "commit": commit, "is_detached": is_detached}, f, indent=2)
    except Exception as e:
        logger.warning(f"Failed to write git_info.json for {run_dir}: {e}")


async def notify_git_status(manager, username: str) -> None:
    """Broadcast updated BookSim Git status to all active WebSocket tabs of `username`."""
    if not manager:
        return
    try:
        status = await asyncio.to_thread(get_git_status, username)
        await manager.send_to_user(username, {"type": "git-status-changed", "status": status})
    except Exception as e:
        logger.debug(f"Failed to broadcast git status for {username}: {e}")
