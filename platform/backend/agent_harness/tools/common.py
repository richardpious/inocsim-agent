"""Shared context, path/security helpers, and JSON formatting for agent tools."""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
from typing import Any

from paths import get_project_root

MAX_OUTPUT_CHARS = 28_000
_ALLOWED_ENV_VARS = ("PATH", "LANG", "LC_ALL", "TERM", "CC", "CXX")
_PROTECTED_FILENAMES = frozenset({
    "Makefile",
    "makefile",
    "GNUmakefile",
    ".current_session",
    "agent_traces.jsonl",
})
_PROTECTED_SUFFIXES = (".mk", ".sh", ".bash", ".zsh")
_STATIC_KNOWLEDGE_FILES = frozenset({
    "SOUL.md",
    "IDENTITY.md",
    "AGENTS.md",
    "BOOKSIM_KNOWLEDGE.md",
    "PLATFORM_KNOWLEDGE.md",
    "PLAYBOOKS.md",
})


@dataclass
class ToolContext:
    username: str
    session_id: str
    session_title: str
    manager: Any
    chat_db: Any
    compound_key: str
    project_root: str = ""
    loaded_skills: set[str] = field(default_factory=set)
    loaded_knowledge: set[str] = field(default_factory=set)
    vcd_hint_shown: bool = False

    def __post_init__(self) -> None:
        if not self.project_root:
            self.project_root = get_project_root()
        self.project_root = str(Path(self.project_root).resolve())

    @property
    def user_dir(self) -> str:
        return os.path.join(self.project_root, "logs", self.username)

    @property
    def session_dir(self) -> str:
        return resolve_safe_session_dir(self.user_dir, self.session_title, self.session_id)

    @property
    def user_booksim_dir(self) -> str:
        return os.path.join(self.user_dir, "booksim")


def _is_within(path: str, base_dir: str) -> bool:
    try:
        return Path(path).resolve().is_relative_to(Path(base_dir).resolve())
    except (OSError, ValueError):
        return False


def _has_parent_traversal(rel_path: str) -> bool:
    return ".." in Path(rel_path.replace("\\", "/")).parts


def _normalize_raw_path(raw_path: str) -> str:
    cleaned = raw_path.strip()
    for prefix in ("/sandbox/runs/", "/sandbox/", "runs/"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix):]
    while cleaned.startswith("../"):
        cleaned = cleaned[3:]
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def resolve_safe_session_dir(user_dir: str, session_title: str, session_id: str = "") -> str:
    """Resolve a session directory strictly contained within `user_dir`."""
    base = str(Path(user_dir).resolve())

    def _safe_candidate(name: str) -> str | None:
        cleaned = (name or "").strip()
        if not cleaned or "/" in cleaned or "\\" in cleaned:
            return None
        if cleaned in {".", ".."} or ".." in Path(cleaned).parts:
            return None
        cand = os.path.join(base, cleaned)
        if _is_within(cand, base):
            resolved = str(Path(cand).resolve())
            if resolved != base and _is_within(resolved, base):
                return resolved
        return None

    for candidate in (session_title, session_id):
        resolved = _safe_candidate(candidate)
        if resolved:
            return resolved
    raise ValueError(f"Invalid session identifiers for user directory: {user_dir}")


def _sanitize_run_descriptor(raw: str) -> str:
    """Sanitize a simulation run descriptor to safe [A-Za-z0-9_-] characters."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", (raw or "").strip())
    cleaned = cleaned.strip("_-")[:64].strip("_-")
    return cleaned or "run"


def _is_protected_write_path(resolved_target: str, ctx: ToolContext) -> str | None:
    """Return a denial reason if `resolved_target` is a protected path, else None."""
    target_path = Path(resolved_target).resolve()
    if ".git" in target_path.parts:
        return f"Write access denied: '{target_path.name}' is inside a .git directory."
    if target_path.name in _PROTECTED_FILENAMES:
        return f"Write access denied: '{target_path.name}' is a protected file."
    if target_path.suffix.lower() in _PROTECTED_SUFFIXES:
        return f"Write access denied: '{target_path.suffix}' files cannot be modified."
    skills_dir = os.path.join(ctx.user_dir, "skills")
    if _is_within(str(target_path), skills_dir):
        return "Write access denied: files inside skills/ are read-only."
    if (
        target_path.name in _STATIC_KNOWLEDGE_FILES
        and target_path.parent == Path(ctx.user_dir).resolve()
    ):
        return f"Write access denied: '{target_path.name}' is a read-only knowledge file."
    booksim_bin = Path(os.path.join(ctx.user_booksim_dir, "src", "booksim")).resolve()
    if target_path == booksim_bin:
        return "Write access denied: the compiled BookSim binary cannot be overwritten directly."
    return None


def _build_safe_env(ctx: ToolContext) -> dict[str, str]:
    """Construct a strict allowlist environment for subprocesses."""
    env = {k: os.environ[k] for k in _ALLOWED_ENV_VARS if k in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    tmp_dir = os.path.join(ctx.user_dir, ".tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    env["HOME"] = ctx.user_dir
    env["TMPDIR"] = tmp_dir
    return env


def _resolve_path(raw_path: str, ctx: ToolContext, *, for_write: bool = False) -> str | None:
    """Resolve a user/model-supplied path safely within the user's workspace."""
    if not raw_path or not raw_path.strip():
        return None

    stripped = raw_path.strip()
    if os.path.isabs(stripped) and not stripped.startswith("/sandbox/"):
        resolved = str(Path(stripped).resolve())
        if for_write:
            return resolved if _is_within(resolved, ctx.user_dir) else None
        allowed_roots = (
            ctx.user_dir,
            os.path.join(ctx.project_root, "docs"),
            os.path.join(ctx.project_root, "configs"),
            os.path.join(ctx.project_root, "booksim"),
        )
        return resolved if any(_is_within(resolved, r) for r in allowed_roots) else None

    rel = _normalize_raw_path(stripped)
    if not rel or rel == ".":
        return str(Path(ctx.session_dir).resolve())
    if _has_parent_traversal(rel):
        return None

    # Strip explicit logs/<username>/ prefix if provided
    user_prefix = f"logs/{ctx.username}/"
    if rel.startswith(user_prefix):
        rel = rel[len(user_prefix):]
        if not rel or rel == ".":
            return str(Path(ctx.session_dir).resolve())
    elif rel == "logs" or rel.startswith("logs/"):
        return None  # Never cross into another user's logs directory

    candidates: list[tuple[str, str]] = []
    if rel == "booksim" or rel.startswith("booksim/"):
        candidates.append((os.path.join(ctx.user_dir, rel), ctx.user_booksim_dir))
        if not for_write:
            candidates.append((os.path.join(ctx.project_root, rel), os.path.join(ctx.project_root, "booksim")))
    elif rel == "configs" or rel.startswith("configs/"):
        candidates.append((os.path.join(ctx.session_dir, rel), ctx.session_dir))
        candidates.append((os.path.join(ctx.user_dir, rel), ctx.user_dir))
        if not for_write:
            candidates.append((os.path.join(ctx.project_root, rel), os.path.join(ctx.project_root, "configs")))
    elif (rel == "docs" or rel.startswith("docs/")) and not for_write:
        candidates.append((os.path.join(ctx.project_root, rel), os.path.join(ctx.project_root, "docs")))
    elif rel in {"MEMORY.md", "USER.md"} or rel.startswith("memory/"):
        candidates.append((os.path.join(ctx.user_dir, rel), ctx.user_dir))
    else:
        candidates.append((os.path.join(ctx.session_dir, rel), ctx.session_dir))
        candidates.append((os.path.join(ctx.user_dir, rel), ctx.user_dir))

    valid: list[str] = []
    for c, base in candidates:
        if _is_within(c, base) and (not for_write or _is_within(c, ctx.user_dir)):
            valid.append(str(Path(c).resolve()))
        elif os.path.lexists(c):
            return None  # Existing symlink/file points outside allowed base; do not fall back
    if not valid:
        return None

    for c in valid:
        if os.path.exists(c):
            return c
    return valid[0]


def _resolve_write_target(raw_path: str, ctx: ToolContext) -> tuple[str | None, str | None]:
    """Resolve and guard a write target path, returning (resolved_path, error_json)."""
    target = _resolve_path(raw_path, ctx, for_write=True)
    if not target:
        return None, _err(f"Write access denied for path: {raw_path}", include_success=True)
    deny_reason = _is_protected_write_path(target, ctx)
    if deny_reason:
        return None, _err(deny_reason, include_success=True)
    return target, None


def _list_session_run_folders(session_dir: str) -> list[str]:
    if not os.path.isdir(session_dir):
        return []
    try:
        return sorted(
            name for name in os.listdir(session_dir)
            if os.path.isdir(os.path.join(session_dir, name))
            and name not in {"configs", ".tmp", "booksim"}
            and not name.startswith(".")
        )
    except OSError:
        return []


def _truncate_text(text: str, limit: int = MAX_OUTPUT_CHARS, hint: str = "") -> str:
    if len(text) <= limit:
        return text
    suffix = f"\n\n... [truncated {len(text) - limit} chars. {hint}]"
    return text[: max(500, limit - len(suffix))] + suffix


def _json_result(payload: Any, truncate_hint: str = "") -> str:
    text = json.dumps(payload, indent=2)
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    truncated = {
        "truncated": True,
        "maxChars": MAX_OUTPUT_CHARS,
        "hint": truncate_hint or "Output exceeded character limit. Narrow the range or apply filters.",
        "preview": text[: MAX_OUTPUT_CHARS - 500],
    }
    return json.dumps(truncated, indent=2)


def _err(message: str, *, include_success: bool = False, indent: int | None = None, **extra: Any) -> str:
    payload: dict[str, Any] = {}
    if include_success:
        payload["success"] = False
    payload["error"] = message
    payload.update(extra)
    return json.dumps(payload, indent=indent)

