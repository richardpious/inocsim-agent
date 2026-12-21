"""Direct Python tool implementations for BookSim, files, VCD analysis, and shell commands."""

import asyncio
from dataclasses import dataclass, field
import fnmatch
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import threading
from typing import Any

from models.booksim_git import (
    checkpoint_commit,
    get_user_booksim_lock,
    notify_git_status,
    suppress_watcher,
)
from models.config_validator import validate_booksim_config_file
from models.search_engine import SearchEngine
from paths import get_project_root

logger = logging.getLogger("AgentTools")

MAX_OUTPUT_CHARS = 28_000
_SHELL_META_RE = re.compile(r"[;&|`><\n\r]|\$\(")
_SAFE_MAKE_TARGETS = frozenset({"all", "clean", "booksim"})
_SAFE_MAKE_FLAGS = frozenset({"-B", "-s", "-n", "--silent", "--always-make", "--dry-run"})
_SAFE_GIT_SUBCOMMANDS = frozenset({"status", "diff", "log", "branch", "show"})
_BLOCKED_GIT_FLAGS = (
    "--output",
    "--ext-diff",
    "--textconv",
    "--exec",
    "-c",
    "--git-dir",
    "--work-tree",
    "-D",
    "-d",
    "-m",
    "-M",
    "-f",
    "--delete",
    "--move",
    "--copy",
    "--force",
)
_ALLOWED_ENV_VARS = ("PATH", "LANG", "LC_ALL", "TERM", "CC", "CXX")
MAX_MAKE_JOBS = max(1, min(os.cpu_count() or 2, 4))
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
KNOWLEDGE_DOCS: dict[str, str] = {
    "booksim": "BOOKSIM_KNOWLEDGE.md",
    "platform": "PLATFORM_KNOWLEDGE.md",
}
_MAX_KNOWLEDGE_QUERY_CHARS = 12_000
_MAX_WAVEFORM_SIGNALS_ADD = 50
_VCD_SKILL_HINT = (
    "Tip: call load_skill('vcd-analysis') for VCD event semantics and stall-debugging workflow."
)

_METRIC_PATTERNS: tuple[tuple[str, re.Pattern[str], type], ...] = (
    ("packet_latency_avg", re.compile(r"Packet latency average\s*=\s*([\d\.]+)"), float),
    ("packet_latency_min", re.compile(r"Packet latency average[\s\S]*?\tminimum\s*=\s*([\d\.]+)"), float),
    ("packet_latency_max", re.compile(r"Packet latency average[\s\S]*?\tmaximum\s*=\s*([\d\.]+)"), float),
    ("network_latency_avg", re.compile(r"Network latency average\s*=\s*([\d\.]+)"), float),
    ("flit_latency_avg", re.compile(r"Flit latency average\s*=\s*([\d\.]+)"), float),
    ("injected_packet_rate", re.compile(r"Injected packet rate average\s*=\s*([\d\.]+)"), float),
    ("accepted_packet_rate", re.compile(r"Accepted packet rate average\s*=\s*([\d\.]+)"), float),
    ("injected_flit_rate", re.compile(r"Injected flit rate average\s*=\s*([\d\.]+)"), float),
    ("accepted_flit_rate", re.compile(r"Accepted flit rate average\s*=\s*([\d\.]+)"), float),
    ("hops_avg", re.compile(r"Hops average\s*=\s*([\d\.]+)"), float),
    ("total_run_time_sec", re.compile(r"Total run time\s*([\d\.]+)"), float),
    ("total_cycles", re.compile(r"Time taken is\s*(\d+)\s*cycles"), int),
)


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


def _wrap_with_rlimits(
    argv: list[str],
    *,
    max_as_bytes: int,
    max_fsize_bytes: int,
    max_cpu_sec: int,
) -> list[str]:
    """Wrap argv with OS resource limits via prlimit when available."""
    prlimit_bin = shutil.which("prlimit")
    if not prlimit_bin:
        return argv
    return [
        prlimit_bin,
        f"--as={max_as_bytes}",
        f"--fsize={max_fsize_bytes}",
        f"--cpu={max_cpu_sec}",
        "--core=0",
        "--",
        *argv,
    ]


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


def resolve_preview_filepath(
    raw_filepath: str, username: str, session_title: str, root_dir: str
) -> str | None:
    """Resolve a path to a project-root-relative path suitable for frontend file preview."""
    safe_filepath = _normalize_raw_path(raw_filepath).lstrip("/")
    if not safe_filepath or _has_parent_traversal(safe_filepath):
        return None

    docs_root = os.path.join(root_dir, "docs")
    user_root = os.path.join(root_dir, "logs", username)
    if safe_filepath.startswith("docs/"):
        return safe_filepath if _is_within(os.path.join(root_dir, safe_filepath), docs_root) else None

    user_prefix = f"logs/{username}/"
    if safe_filepath.startswith(user_prefix):
        return safe_filepath if _is_within(os.path.join(root_dir, safe_filepath), user_root) else None
    if safe_filepath == "logs" or safe_filepath.startswith("logs/"):
        return None

    session_dir = os.path.basename(resolve_safe_session_dir(user_root, session_title, "session"))
    if safe_filepath.startswith(f"{session_dir}/"):
        chosen = f"logs/{username}/{safe_filepath}"
    elif safe_filepath.startswith("booksim/") or safe_filepath == "booksim":
        user_path = f"logs/{username}/{safe_filepath}"
        session_path = f"logs/{username}/{session_dir}/{safe_filepath}"
        if os.path.isfile(os.path.join(root_dir, user_path)):
            chosen = user_path
        elif os.path.isfile(os.path.join(root_dir, session_path)):
            chosen = session_path
        else:
            chosen = user_path
    else:
        session_path = f"logs/{username}/{session_dir}/{safe_filepath}"
        user_path = f"logs/{username}/{safe_filepath}"
        if os.path.isfile(os.path.join(root_dir, session_path)):
            chosen = session_path
        elif os.path.isfile(os.path.join(root_dir, user_path)):
            chosen = user_path
        else:
            chosen = session_path

    return chosen if _is_within(os.path.join(root_dir, chosen), user_root) else None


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


async def _maybe_checkpoint_booksim(target_path: str, ctx: ToolContext, message: str) -> None:
    if not _is_within(target_path, ctx.user_booksim_dir):
        return
    git_res = await asyncio.to_thread(
        checkpoint_commit, ctx.username, message, ctx.session_title
    )
    if git_res.get("committed") or git_res.get("created_branch"):
        await notify_git_status(ctx.manager, ctx.username)


def _find_vcd_in_dir(dir_path: str) -> str | None:
    for preferred in ("booksim.vcd.gz", "booksim.vcd", "booksim_trace.vcd.gz"):
        candidate = os.path.join(dir_path, preferred)
        if os.path.isfile(candidate):
            return candidate
    try:
        for entry in sorted(os.listdir(dir_path)):
            if entry.endswith((".vcd.gz", ".vcd")):
                candidate = os.path.join(dir_path, entry)
                if os.path.isfile(candidate):
                    return candidate
    except OSError:
        pass
    return None


def _resolve_vcd_path(raw_path: str, ctx: ToolContext) -> str | None:
    target = _resolve_path(raw_path, ctx, for_write=False)
    if not target:
        return None
    if os.path.isfile(target):
        return target
    if os.path.isdir(target):
        return _find_vcd_in_dir(target)
    return None


def _resolve_config_for_sim(raw_path: str, ctx: ToolContext) -> str | None:
    rel = _normalize_raw_path(raw_path)
    if _has_parent_traversal(rel):
        return None
    candidates = [
        os.path.join(ctx.session_dir, "configs", os.path.basename(rel)),
        os.path.join(ctx.session_dir, rel),
        os.path.join(ctx.user_dir, "configs", os.path.basename(rel)),
        os.path.join(ctx.user_dir, rel),
    ]
    if os.path.isabs(raw_path.strip()) and _is_within(raw_path.strip(), ctx.user_dir):
        candidates.insert(0, raw_path.strip())
    for c in candidates:
        if _is_within(c, ctx.user_dir) and os.path.isfile(c):
            return str(Path(c).resolve())
    return None


def _stage_auxiliary_network_file(
    target_config_path: str, source_config_path: str, run_dir: str, ctx: ToolContext
) -> None:
    try:
        with open(target_config_path, "r", encoding="utf-8") as f:
            cfg_text = f.read()
        match = re.search(r"^\s*network_file\s*=\s*([^;\n]+);", cfg_text, re.MULTILINE)
        if not match:
            return
        net_file = match.group(1).split("//")[0].strip().strip("'\"").strip()
        if not net_file:
            return
        src_dir = os.path.dirname(source_config_path)
        for cand, base in (
            (os.path.join(src_dir, net_file), ctx.user_dir),
            (os.path.join(ctx.session_dir, "configs", net_file), ctx.session_dir),
            (os.path.join(ctx.session_dir, net_file), ctx.session_dir),
            (os.path.join(ctx.project_root, "configs", net_file), os.path.join(ctx.project_root, "configs")),
        ):
            if _is_within(cand, base) and os.path.isfile(cand):
                dest_name = os.path.basename(net_file)
                shutil.copy2(cand, os.path.join(run_dir, dest_name))
                layout = f"{cand}.layout.json"
                if os.path.isfile(layout):
                    shutil.copy2(layout, os.path.join(run_dir, f"{dest_name}.layout.json"))
                # BookSim parser expects unquoted string parameter
                updated = re.sub(
                    r"^\s*network_file\s*=.*$",
                    f"network_file = {dest_name};",
                    cfg_text,
                    flags=re.MULTILINE,
                )
                with open(target_config_path, "w", encoding="utf-8") as f:
                    f.write(updated)
                return
    except Exception as exc:
        logger.debug(f"Non-fatal error staging network_file: {exc}")


def _parse_booksim_metrics(log_content: str) -> dict[str, Any]:
    metrics: dict[str, Any] = {}
    for key, pattern, caster in _METRIC_PATTERNS:
        m = pattern.search(log_content)
        if m:
            metrics[key] = caster(m.group(1))
    return metrics


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------


async def _tool_read_file(args: dict, ctx: ToolContext) -> str:
    path = str(args.get("path", "")).strip()
    if not path:
        return json.dumps({"error": "Missing required parameter: path"})
    if path.endswith((".vcd", ".vcd.gz")):
        return json.dumps({"error": "Do not read .vcd/.vcd.gz files directly. Use vcd_summary, vcd_inspect_cycles, or vcd_trace_flit."})

    target = _resolve_path(path, ctx, for_write=False)
    if not target or not os.path.isfile(target):
        return json.dumps({"error": f"File not found: {path}"})

    start_line = max(1, int(args.get("start_line") or 1))
    end_line = int(args.get("end_line") or (start_line + 199))
    if end_line < start_line:
        end_line = start_line

    def _read() -> str:
        sliced: list[str] = []
        total = 0
        collected_chars = 0
        with open(target, "r", encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f, start=1):
                total = idx
                if idx < start_line or idx > end_line:
                    continue
                if collected_chars <= MAX_OUTPUT_CHARS + 2000:
                    formatted = f"{idx}: {line.rstrip()}"
                    sliced.append(formatted)
                    collected_chars += len(formatted) + 1
        rel = os.path.relpath(target, ctx.project_root)
        shown_end = min(end_line, total)
        header = f"File: {rel} (lines {start_line}-{shown_end} of {total})\n"
        return _truncate_text(header + "\n".join(sliced), hint="Use smaller start_line/end_line range.")

    return await asyncio.to_thread(_read)


async def _tool_write_file(args: dict, ctx: ToolContext) -> str:
    path = str(args.get("path", "")).strip()
    content = args.get("content")
    if not path or content is None:
        return json.dumps({"error": "Missing required parameters: path and content"})

    target = _resolve_path(path, ctx, for_write=True)
    if not target:
        return json.dumps({"success": False, "error": f"Write access denied for path: {path}"})
    deny_reason = _is_protected_write_path(target, ctx)
    if deny_reason:
        return json.dumps({"success": False, "error": deny_reason})

    is_booksim = _is_within(target, ctx.user_booksim_dir)
    if is_booksim:
        suppress_watcher(ctx.username, 2.0)

    def _write() -> None:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(str(content))

    await asyncio.to_thread(_write)
    await _maybe_checkpoint_booksim(target, ctx, f"Edit {os.path.basename(target)}")
    rel = os.path.relpath(target, ctx.project_root)
    return json.dumps({"success": True, "path": rel, "bytes": len(str(content))})


async def _tool_edit_file(args: dict, ctx: ToolContext) -> str:
    path = str(args.get("path", "")).strip()
    old_text = args.get("old_text")
    new_text = args.get("new_text")
    if not path or old_text is None or new_text is None:
        return json.dumps({"error": "Missing required parameters: path, old_text, new_text"})

    target = _resolve_path(path, ctx, for_write=True)
    if not target:
        return json.dumps({"success": False, "error": f"Write access denied for path: {path}"})
    deny_reason = _is_protected_write_path(target, ctx)
    if deny_reason:
        return json.dumps({"success": False, "error": deny_reason})
    if not os.path.isfile(target):
        return json.dumps({"success": False, "error": f"Editable file not found: {path}"})

    def _edit() -> tuple[bool, str]:
        with open(target, "r", encoding="utf-8") as f:
            text = f.read()
        count = text.count(str(old_text))
        if count == 0:
            return False, "old_text was not found in the file."
        if count > 1:
            return False, f"old_text matched {count} times; provide more surrounding context."
        updated = text.replace(str(old_text), str(new_text), 1)
        with open(target, "w", encoding="utf-8") as f:
            f.write(updated)
        return True, "ok"

    if _is_within(target, ctx.user_booksim_dir):
        suppress_watcher(ctx.username, 2.0)
    ok, msg = await asyncio.to_thread(_edit)
    if not ok:
        return json.dumps({"success": False, "error": msg})
    await _maybe_checkpoint_booksim(target, ctx, f"Edit {os.path.basename(target)}")
    return json.dumps({"success": True, "path": os.path.relpath(target, ctx.project_root)})


async def _tool_list_dir(args: dict, ctx: ToolContext) -> str:
    path = str(args.get("path", ".")).strip() or "."
    target = _resolve_path(path, ctx, for_write=False)
    if not target or not os.path.isdir(target):
        return json.dumps({"error": f"Directory not found: {path}"})

    def _list() -> list[str]:
        entries = []
        for name in sorted(os.listdir(target)):
            if name in {".git", "__pycache__"} or name.endswith((".o", ".d")):
                continue
            full = os.path.join(target, name)
            entries.append(f"{name}/" if os.path.isdir(full) else name)
        return entries

    entries = await asyncio.to_thread(_list)
    return json.dumps({
        "directory": os.path.relpath(target, ctx.project_root),
        "entries": entries[:200],
        "truncated": len(entries) > 200,
    }, indent=2)


async def _tool_grep_search(args: dict, ctx: ToolContext) -> str:
    query = str(args.get("query", "")).strip()
    if not query:
        return json.dumps({"error": "Missing required parameter: query"})

    raw_path = str(args.get("path", "")).strip()
    if raw_path:
        search_target = _resolve_path(raw_path, ctx, for_write=False)
        if not search_target:
            return json.dumps({"error": f"Path not accessible: {raw_path}"})
    else:
        search_target = ctx.user_booksim_dir
    if not os.path.exists(search_target):
        search_target = ctx.session_dir

    engine = SearchEngine()
    matches = await engine.search(query, path=search_target, username=ctx.username)
    compact: dict[str, list[dict]] = {}
    total_entries = 0
    for fpath, hits in matches.items():
        compact[fpath] = [{"line": h["line"], "text": h["text"][:200]} for h in hits[:10]]
        total_entries += len(compact[fpath])
        if total_entries >= 80:
            break
    return _json_result({"query": query, "results": compact})


def _validate_exec_cmd(
    command: str, cwd_arg: str, ctx: ToolContext
) -> tuple[list[str] | None, str | None, str | None]:
    """Validate and parse an allowlisted exec_cmd invocation without a shell."""
    if _SHELL_META_RE.search(command):
        return None, None, "Shell operators and command chaining are not permitted."

    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return None, None, f"Invalid command syntax: {exc}"

    if not argv:
        return None, None, "Missing required parameter: command"

    prog = argv[0]
    if prog not in {"make", "git"}:
        return None, None, f"Command '{prog}' is not permitted. Only 'make' and read-only 'git' are allowed."

    if prog == "make":
        default_cwd = os.path.join(ctx.user_booksim_dir, "src")
        if not os.path.isdir(default_cwd):
            default_cwd = ctx.user_booksim_dir
        cwd = _resolve_path(cwd_arg, ctx, for_write=True) if cwd_arg else default_cwd
        if not cwd or not _is_within(cwd, ctx.user_booksim_dir) or not os.path.isdir(cwd):
            return None, None, "cwd outside your booksim workspace is not permitted for make."

        for arg in argv[1:]:
            if "=" in arg:
                return None, None, f"Makefile variable overrides ('{arg}') are not permitted."
            if arg in _SAFE_MAKE_FLAGS or arg in _SAFE_MAKE_TARGETS:
                continue
            if arg == "-j":
                return (
                    None,
                    None,
                    f"Unbounded 'make -j' is not permitted; specify -j1 through -j{MAX_MAKE_JOBS}.",
                )
            j_match = re.fullmatch(r"-j(\d+)", arg)
            if j_match:
                jobs = int(j_match.group(1))
                if jobs < 1 or jobs > MAX_MAKE_JOBS:
                    return (
                        None,
                        None,
                        f"make parallelism '-j{jobs}' is not permitted; allowed range is 1..{MAX_MAKE_JOBS}.",
                    )
                continue
            return None, None, f"make argument '{arg}' is not permitted."
        return argv, cwd, None

    # prog == "git"
    cwd = _resolve_path(cwd_arg, ctx, for_write=True) if cwd_arg else ctx.user_booksim_dir
    if not cwd or not _is_within(cwd, ctx.user_booksim_dir) or not os.path.isdir(cwd):
        return None, None, "cwd outside your booksim workspace is not permitted for git."
    if len(argv) < 2 or argv[1] not in _SAFE_GIT_SUBCOMMANDS:
        return None, None, "git subcommand is not permitted; only status, diff, log, branch, show are allowed."
    for arg in argv[2:]:
        if any(arg == flag or arg.startswith(f"{flag}=") for flag in _BLOCKED_GIT_FLAGS):
            return None, None, f"git flag '{arg}' is not permitted."
    return argv, cwd, None


def _terminate_process_group(proc: Any) -> None:
    """Terminate an entire subprocess group so grandchildren do not outlive timeout/cancel."""
    pid = getattr(proc, "pid", None)
    if pid:
        try:
            os.killpg(pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


async def _read_capped_stream(stream: asyncio.StreamReader | None, max_bytes: int = 262_144) -> bytes:
    if stream is None:
        return b""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await stream.read(16_384)
        if not chunk:
            break
        if total < max_bytes:
            take = chunk[: max_bytes - total]
            chunks.append(take)
        total += len(chunk)
    return b"".join(chunks)


def _read_capped_stream_sync(stream: Any, bucket: list[bytes], max_bytes: int = 262_144) -> None:
    if stream is None:
        return
    total = 0
    try:
        while True:
            chunk = stream.read(16_384)
            if not chunk:
                break
            if total < max_bytes:
                bucket.append(chunk[: max_bytes - total])
            total += len(chunk)
    finally:
        stream.close()


async def _tool_exec_cmd(args: dict, ctx: ToolContext) -> str:
    command = str(args.get("command", "")).strip()
    if not command:
        return json.dumps({"error": "Missing required parameter: command"})

    cwd_arg = str(args.get("cwd", "")).strip()
    argv, cwd, err = _validate_exec_cmd(command, cwd_arg, ctx)
    if err or not argv or not cwd:
        return json.dumps({"success": False, "error": err or "Command is not permitted."})

    safe_env = await asyncio.to_thread(_build_safe_env, ctx)
    timeout = min(180, max(5, int(args.get("timeout_sec") or 60)))

    if argv[0] == "make":
        wrapped_argv = _wrap_with_rlimits(
            argv,
            max_as_bytes=4 * 1024**3,
            max_fsize_bytes=256 * 1024**2,
            max_cpu_sec=timeout,
        )
        cancel_evt = threading.Event()
        proc_guard = threading.Lock()
        proc_holder: dict[str, subprocess.Popen | None] = {"proc": None}

        def _run_make_locked() -> tuple[int, bytes, bytes] | None:
            with get_user_booksim_lock(ctx.username):
                if cancel_evt.is_set():
                    return None
                p = subprocess.Popen(
                    wrapped_argv,
                    cwd=cwd,
                    env=safe_env,
                    start_new_session=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                with proc_guard:
                    proc_holder["proc"] = p
                    cancelled = cancel_evt.is_set()
                if cancelled:
                    _terminate_process_group(p)
                out_chunks: list[bytes] = []
                err_chunks: list[bytes] = []
                t_out = threading.Thread(target=_read_capped_stream_sync, args=(p.stdout, out_chunks))
                t_err = threading.Thread(target=_read_capped_stream_sync, args=(p.stderr, err_chunks))
                t_out.start()
                t_err.start()
                rc = p.wait()
                t_out.join()
                t_err.join()
                return rc, b"".join(out_chunks), b"".join(err_chunks)

        def _abort_make() -> None:
            cancel_evt.set()
            with proc_guard:
                p = proc_holder["proc"]
            if p is not None:
                _terminate_process_group(p)

        try:
            res = await asyncio.wait_for(asyncio.to_thread(_run_make_locked), timeout=timeout)
        except asyncio.TimeoutError:
            _abort_make()
            return json.dumps({"success": False, "error": f"Command timed out after {timeout}s"})
        except asyncio.CancelledError:
            _abort_make()
            raise

        if res is None:
            return json.dumps({"success": False, "error": "Command cancelled before execution."})
        returncode, stdout_b, stderr_b = res
    else:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=safe_env,
            start_new_session=True,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b, _ = await asyncio.wait_for(
                asyncio.gather(
                    _read_capped_stream(proc.stdout),
                    _read_capped_stream(proc.stderr),
                    proc.wait(),
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            _terminate_process_group(proc)
            await proc.wait()
            return json.dumps({"success": False, "error": f"Command timed out after {timeout}s"})
        except asyncio.CancelledError:
            _terminate_process_group(proc)
            await proc.wait()
            raise
        returncode = proc.returncode

    stdout = _truncate_text(stdout_b.decode("utf-8", errors="replace"), 14_000)
    stderr = _truncate_text(stderr_b.decode("utf-8", errors="replace"), 6_000)
    return json.dumps({
        "success": returncode == 0,
        "exit_code": returncode,
        "stdout": stdout,
        "stderr": stderr,
    }, indent=2)


async def _tool_file_open(args: dict, ctx: ToolContext) -> str:
    raw_filepath = str(args.get("filepath", "")).strip()
    if not raw_filepath:
        return json.dumps({"error": "Missing required parameter: filepath"})

    host_filepath = resolve_preview_filepath(
        raw_filepath, ctx.username, ctx.session_title, ctx.project_root
    )
    if not host_filepath:
        return json.dumps({
            "success": False,
            "error": f"Preview access denied for path: {raw_filepath}",
        })
    if ctx.manager:
        await ctx.manager.send_personal_message(
            {"type": "file-preview", "data": host_filepath},
            ctx.compound_key,
        )
    return json.dumps({"action": "preview_requested", "filepath": host_filepath})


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


async def _tool_open_logs(args: dict, ctx: ToolContext) -> str:
    raw_folder = str(args.get("run_folder") or "").strip()
    safe_folder: str | None = None
    if raw_folder:
        if "/" in raw_folder or "\\" in raw_folder or ".." in Path(raw_folder).parts:
            return json.dumps({
                "success": False,
                "error": f"Invalid run_folder name: '{raw_folder}'. Pass the folder name only (e.g. 'run_01_mesh').",
            })
        target = os.path.join(ctx.session_dir, raw_folder)
        if not _is_within(target, ctx.session_dir) or not os.path.isdir(target):
            return json.dumps({
                "success": False,
                "error": f"Run folder '{raw_folder}' not found in the current session.",
                "available_runs": _list_session_run_folders(ctx.session_dir),
            })
        safe_folder = raw_folder

    tab = f"logs-viewer:{ctx.username}/{ctx.session_title}"
    if ctx.manager:
        await ctx.manager.send_personal_message(
            {"type": "open-logs", "tab": tab, "run_folder": safe_folder},
            ctx.compound_key,
        )
    return json.dumps({"success": True, "action": "logs_opened", "run_folder": safe_folder})


def _parse_optional_nonneg_int(args: dict, key: str) -> tuple[int | None, str | None]:
    raw = args.get(key)
    if raw is None or raw == "":
        return None, None
    if isinstance(raw, bool):
        return None, f"Parameter '{key}' must be a non-negative integer."
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None, f"Parameter '{key}' must be a non-negative integer."
    if val < 0:
        return None, f"Parameter '{key}' must be >= 0."
    return val, None


def _normalize_signal_list(raw: Any, key: str) -> tuple[list[str], str | None]:
    if raw is None:
        return [], None
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, list) and all(isinstance(x, str) for x in raw):
        items = raw
    else:
        return [], f"Parameter '{key}' must be a list of signal name/pattern strings."
    cleaned = [s.strip() for s in items if s.strip()]
    return cleaned, None


def _resolve_waveform_signal_names(
    all_signals: list[dict[str, Any]],
    patterns: list[str],
    *,
    cap: int | None = None,
) -> tuple[list[str], list[str]]:
    """Resolve exact names or glob patterns against waveform metadata signals."""
    matched: list[str] = []
    seen: set[str] = set()
    unmatched: list[str] = []
    for pat in patterns:
        pat_l = pat.lower()
        is_glob = ("*" in pat) or ("?" in pat)
        hits = []
        for sig in all_signals:
            name = str(sig.get("name") or "")
            if not name:
                continue
            name_l = name.lower()
            if is_glob:
                if fnmatch.fnmatch(name_l, pat_l):
                    hits.append(name)
            elif name_l == pat_l or pat_l in name_l:
                hits.append(name)
        if not hits:
            unmatched.append(pat)
            continue
        for h in hits:
            if h not in seen:
                if cap is not None and len(matched) >= cap:
                    break
                seen.add(h)
                matched.append(h)
    return matched, unmatched


async def _tool_open_trace_view(args: dict, ctx: ToolContext) -> str:
    raw_target = str(args.get("run_folder") or args.get("path") or "").strip()
    view = str(args.get("view") or "").strip().lower()
    if view not in {"replay", "waveform"}:
        return json.dumps({
            "success": False,
            "error": "Parameter 'view' must be either 'replay' (Network Visualizer) or 'waveform' (Waveform View).",
        })
    if not raw_target:
        return json.dumps({
            "success": False,
            "error": "Missing required parameter: run_folder (e.g. 'run_01_mesh' or a .vcd/.vcd.gz path).",
        })

    cycle, err = _parse_optional_nonneg_int(args, "cycle")
    if err:
        return json.dumps({"success": False, "error": err})
    router, err = _parse_optional_nonneg_int(args, "router")
    if err:
        return json.dumps({"success": False, "error": err})
    flit, err = _parse_optional_nonneg_int(args, "flit")
    if err:
        return json.dumps({"success": False, "error": err})
    zoom = bool(args.get("zoom", False))
    if zoom and view != "replay":
        return json.dumps({
            "success": False,
            "error": "Parameter 'zoom' is only supported when view='replay'.",
        })
    if zoom and router is None and flit is None:
        return json.dumps({
            "success": False,
            "error": "Parameter 'zoom' requires 'router' (or 'flit') to zoom into.",
        })

    add_patterns, err = _normalize_signal_list(args.get("add_signals"), "add_signals")
    if err:
        return json.dumps({"success": False, "error": err})
    remove_patterns, err = _normalize_signal_list(args.get("remove_signals"), "remove_signals")
    if err:
        return json.dumps({"success": False, "error": err})
    if (add_patterns or remove_patterns) and view != "waveform":
        return json.dumps({
            "success": False,
            "error": "Parameters 'add_signals' and 'remove_signals' are only supported when view='waveform'.",
        })

    abs_vcd = _resolve_vcd_path(raw_target, ctx)
    if not abs_vcd:
        return json.dumps({
            "success": False,
            "error": f"No VCD trace (.vcd/.vcd.gz) found for '{raw_target}'.",
            "available_runs": _list_session_run_folders(ctx.session_dir),
        })

    resolved_add: list[str] = []
    resolved_remove: list[str] = []
    unmatched_add: list[str] = []
    clear_all_signals = "*" in remove_patterns
    if add_patterns or (remove_patterns and not clear_all_signals):
        from routes.vcd_routes import _get_index

        def _load_meta_signals() -> list[dict[str, Any]]:
            idx = _get_index(abs_vcd)
            return list(idx.get_waveform_meta().get("signals") or [])

        all_signals = await asyncio.to_thread(_load_meta_signals)
        if add_patterns:
            resolved_add, unmatched_add = _resolve_waveform_signal_names(
                all_signals, add_patterns, cap=_MAX_WAVEFORM_SIGNALS_ADD
            )
            if not resolved_add and not remove_patterns and unmatched_add:
                sample = [str(s.get("name") or "") for s in all_signals[:12] if s.get("name")]
                return json.dumps({
                    "success": False,
                    "error": f"No signals matched: {', '.join(unmatched_add)}",
                    "sample_signals": sample,
                })
        if remove_patterns and not clear_all_signals:
            resolved_remove, _ = _resolve_waveform_signal_names(all_signals, remove_patterns)

    send_remove = ["*"] if clear_all_signals else resolved_remove
    rel_vcd = os.path.relpath(abs_vcd, ctx.project_root).replace(os.sep, "/")
    tab_path = f"waveform:{rel_vcd}" if view == "waveform" else rel_vcd
    has_nav = any(v is not None for v in (cycle, router, flit)) or zoom or bool(resolved_add) or bool(send_remove)
    if ctx.manager:
        await ctx.manager.send_personal_message(
            {"type": "file-preview", "data": tab_path},
            ctx.compound_key,
        )
        if has_nav:
            await ctx.manager.send_personal_message(
                {
                    "type": "trace-navigate",
                    "tab": tab_path,
                    "filepath": rel_vcd,
                    "view": view,
                    "cycle": cycle,
                    "router": router,
                    "flit": flit,
                    "zoom": zoom,
                    "add_signals": resolved_add,
                    "remove_signals": send_remove,
                },
                ctx.compound_key,
            )
    payload: dict[str, Any] = {
        "success": True,
        "action": "trace_view_opened",
        "view": view,
        "filepath": rel_vcd,
    }
    if cycle is not None:
        payload["cycle"] = cycle
    if router is not None:
        payload["router"] = router
    if flit is not None:
        payload["flit"] = flit
    if zoom:
        payload["zoom"] = True
    if resolved_add:
        payload["added_signals"] = resolved_add
    if unmatched_add:
        payload["unmatched_signals"] = unmatched_add
    if send_remove:
        payload["removed_signals"] = send_remove
    return json.dumps(payload)


async def _tool_run_simulation(args: dict, ctx: ToolContext) -> str:
    raw_config = str(args.get("config_filepath", "")).strip()
    run_descriptor = _sanitize_run_descriptor(str(args.get("run_descriptor", "run")))
    if not raw_config:
        return json.dumps({"success": False, "error": "Missing required parameter: config_filepath"})

    def _locate_and_validate() -> tuple[str | None, dict[str, Any] | None]:
        os.makedirs(ctx.session_dir, exist_ok=True)
        src = _resolve_config_for_sim(raw_config, ctx)
        if not src:
            return None, None
        val = validate_booksim_config_file(
            src,
            username=ctx.username,
            session_name=ctx.session_title,
            project_root=ctx.project_root,
        )
        return src, val

    source_cfg, validation = await asyncio.to_thread(_locate_and_validate)
    if not source_cfg:
        return json.dumps({
            "success": False,
            "error": f"Config file not found for '{raw_config}'. Create it under configs/<name>.cfg first.",
        })
    if validation and not validation["valid"]:
        return json.dumps({
            "success": False,
            "error": f"Config validation failed for '{raw_config}'. Fix the errors below before running.",
            "validation": validation,
        }, indent=2)

    def _stage_run() -> tuple[str, str, str]:
        max_num = 0
        existing_folder = None
        for entry in os.listdir(ctx.session_dir):
            m = re.match(r"^run_(\d+)_(.+)$", entry)
            if m:
                max_num = max(max_num, int(m.group(1)))
                if m.group(2) == run_descriptor:
                    existing_folder = entry

        folder = existing_folder or f"run_{(max_num + 1):02d}_{run_descriptor}"
        r_dir = os.path.join(ctx.session_dir, folder)
        if not _is_within(r_dir, ctx.session_dir):
            raise ValueError(f"Simulation run directory escapes session directory: {folder}")
        os.makedirs(r_dir, exist_ok=True)

        t_cfg = os.path.join(r_dir, "config.cfg")
        shutil.copy2(source_cfg, t_cfg)
        _stage_auxiliary_network_file(t_cfg, source_cfg, r_dir, ctx)
        return folder, r_dir, t_cfg

    run_folder, run_dir, target_cfg = await asyncio.to_thread(_stage_run)

    # Checkpoint any BookSim C++ edits & record git_info.json
    if os.path.isdir(os.path.join(ctx.user_booksim_dir, ".git")):
        try:
            git_res = await asyncio.to_thread(
                checkpoint_commit,
                ctx.username,
                "Auto-checkpoint before simulation",
                ctx.session_title,
            )
            if git_res.get("committed") or git_res.get("created_branch"):
                await notify_git_status(ctx.manager, ctx.username)

            def _write_git_info() -> None:
                with open(os.path.join(run_dir, "git_info.json"), "w", encoding="utf-8") as f:
                    json.dump(
                        {"branch": git_res.get("branch", ""), "commit": git_res.get("commit", "")},
                        f,
                        indent=2,
                    )

            await asyncio.to_thread(_write_git_info)
        except Exception as exc:
            logger.warning(f"Non-fatal git checkpoint error before simulation: {exc}")

    user_binary = os.path.join(ctx.user_booksim_dir, "src", "booksim")
    booksim_binary = user_binary if os.path.isfile(user_binary) else os.path.join(
        ctx.project_root, "booksim", "src", "booksim"
    )
    if not os.path.isfile(booksim_binary):
        return json.dumps({"success": False, "error": f"BookSim binary not found at {booksim_binary}"})

    log_path = os.path.join(run_dir, "simulation_output.log")
    sim_argv = _wrap_with_rlimits(
        [booksim_binary, "config.cfg"],
        max_as_bytes=2 * 1024**3,
        max_fsize_bytes=512 * 1024**2,
        max_cpu_sec=300,
    )

    safe_env = await asyncio.to_thread(_build_safe_env, ctx)
    log_file = await asyncio.to_thread(open, log_path, "w", encoding="utf-8")
    loop = asyncio.get_running_loop()
    acquired_fut: asyncio.Future[None] = loop.create_future()
    lock_release = threading.Event()
    lock_acquired_flag = False

    def _hold_booksim_lock() -> None:
        nonlocal lock_acquired_flag
        lock = get_user_booksim_lock(ctx.username)
        try:
            lock.acquire()
        except BaseException as exc:
            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(
                        lambda e=exc: None if acquired_fut.done() else acquired_fut.set_exception(e)
                    )
                except RuntimeError:
                    pass
            return
        lock_acquired_flag = True
        try:
            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(
                        lambda: None if acquired_fut.done() else acquired_fut.set_result(None)
                    )
                except RuntimeError:
                    pass
            lock_release.wait()
        finally:
            lock.release()

    lock_thread = threading.Thread(target=_hold_booksim_lock, daemon=True)
    lock_thread.start()
    proc = None
    try:
        try:
            await acquired_fut
            proc = await asyncio.create_subprocess_exec(
                *sim_argv,
                cwd=run_dir,
                env=safe_env,
                stdout=log_file,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        finally:
            lock_release.set()
            if lock_acquired_flag:
                await asyncio.to_thread(lock_thread.join, 1.0)

        try:
            await asyncio.wait_for(proc.wait(), timeout=300.0)
        except asyncio.TimeoutError:
            _terminate_process_group(proc)
            await proc.wait()
            return json.dumps({"success": False, "error": "Simulation timed out after 300s"})
        except asyncio.CancelledError:
            _terminate_process_group(proc)
            await proc.wait()
            raise
    finally:
        if not log_file.closed:
            await asyncio.to_thread(log_file.close)

    def _read_log() -> str:
        size = os.path.getsize(log_path)
        if size <= 262_144:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
        with open(log_path, "rb") as f:
            head = f.read(65_536).decode("utf-8", errors="replace")
            f.seek(max(0, size - 131_072))
            tail = f.read(131_072).decode("utf-8", errors="replace")
        return f"{head}\n... [log truncated in middle] ...\n{tail}"

    log_content = await asyncio.to_thread(_read_log)

    rel_run_dir = os.path.relpath(run_dir, ctx.project_root)
    rel_cfg = os.path.relpath(target_cfg, ctx.project_root)
    rel_log = os.path.relpath(log_path, ctx.project_root)

    if proc.returncode != 0 and "Total run time" not in log_content:
        if len(log_content) > 3000:
            snippet = (
                f"--- START OF LOG ---\n{log_content[:1500]}\n\n"
                f"... [TRUNCATED] ...\n\n--- END OF LOG ---\n{log_content[-1500:]}"
            )
        else:
            snippet = log_content
        return json.dumps({
            "success": False,
            "run_directory": rel_run_dir,
            "log_file": rel_log,
            "error": f"BookSim failed with exit code {proc.returncode}.",
            "log_snippet": snippet,
        }, indent=2)

    # Pre-build VCD index in background & notify UI
    vcd_file = _find_vcd_in_dir(run_dir)
    if vcd_file:
        from routes.vcd_routes import ensure_vcd_index
        asyncio.create_task(asyncio.to_thread(ensure_vcd_index, vcd_file))

    if ctx.manager:
        await ctx.manager.send_personal_message(
            {"type": "simulation-completed", "path": log_path},
            ctx.compound_key,
        )

    metrics = _parse_booksim_metrics(log_content)
    result_payload: dict[str, Any] = {
        "success": True,
        "run_folder": run_folder,
        "run_directory": rel_run_dir,
        "config_file": rel_cfg,
        "log_file": rel_log,
        "vcd_file": os.path.relpath(vcd_file, ctx.project_root) if vcd_file else None,
        "metrics": metrics,
    }
    if validation and validation.get("warnings"):
        result_payload["warnings"] = validation["warnings"]
    return json.dumps(result_payload, indent=2)


async def _tool_validate_config(args: dict, ctx: ToolContext) -> str:
    raw_config = str(args.get("config_filepath", "")).strip()
    if not raw_config:
        return json.dumps({"valid": False, "error": "Missing required parameter: config_filepath"})
    source_cfg = _resolve_config_for_sim(raw_config, ctx)
    if not source_cfg:
        return json.dumps({"valid": False, "error": f"Config file not found for '{raw_config}'."})
    result = await asyncio.to_thread(
        validate_booksim_config_file,
        source_cfg,
        username=ctx.username,
        session_name=ctx.session_title,
        project_root=ctx.project_root,
    )
    return json.dumps(
        {"config_file": os.path.relpath(source_cfg, ctx.project_root), **result},
        indent=2,
    )


async def _tool_vcd_summary(args: dict, ctx: ToolContext) -> str:
    raw_path = str(args.get("path", "")).strip()
    abs_vcd = _resolve_vcd_path(raw_path, ctx)
    if not abs_vcd:
        return json.dumps({"success": False, "error": f"VCD trace not found for '{raw_path}'."})
    top_n = max(1, min(50, int(args.get("top_n") or 15)))
    from routes.vcd_routes import _get_index

    def _run() -> dict:
        idx = _get_index(abs_vcd)
        return {"file": os.path.relpath(abs_vcd, ctx.project_root), **idx.get_summary(top_n=top_n)}

    data = await asyncio.to_thread(_run)
    return _json_result(data)


async def _tool_vcd_inspect_cycles(args: dict, ctx: ToolContext) -> str:
    raw_path = str(args.get("path", "")).strip()
    abs_vcd = _resolve_vcd_path(raw_path, ctx)
    if not abs_vcd:
        return json.dumps({"success": False, "error": f"VCD trace not found for '{raw_path}'."})

    start = int(args.get("start") or 0)
    end = int(args.get("end") if args.get("end") is not None else start + 20)
    if end < start:
        end = start
    if end - start > 100:
        end = start + 100

    types_raw = args.get("types")
    from routes.vcd_routes import ALL_EVENT_TYPES, _get_index
    allowed_types = None
    if types_raw:
        allowed_types = {t.strip() for t in str(types_raw).split(",") if t.strip() in ALL_EVENT_TYPES}

    def _run() -> dict:
        idx = _get_index(abs_vcd)
        cycles = idx.read_cycles_filtered(
            start,
            end,
            router=args.get("router"),
            flit=args.get("flit"),
            pkt=args.get("pkt"),
            allowed_types=allowed_types,
            stalls_only=bool(args.get("stalls_only", False)),
        )
        return {
            "file": os.path.relpath(abs_vcd, ctx.project_root),
            "range": [start, end],
            "cycleCount": len(cycles),
            "cycles": cycles,
        }

    data = await asyncio.to_thread(_run)
    if "vcd-analysis" not in ctx.loaded_skills and not ctx.vcd_hint_shown:
        ctx.vcd_hint_shown = True
        data["hint"] = _VCD_SKILL_HINT
    return _json_result(
        data,
        "Narrow start/end (10-25 cycles) or pass router, flit, types, or stalls_only=true.",
    )


async def _tool_vcd_trace_flit(args: dict, ctx: ToolContext) -> str:
    raw_path = str(args.get("path", "")).strip()
    abs_vcd = _resolve_vcd_path(raw_path, ctx)
    if not abs_vcd:
        return json.dumps({"success": False, "error": f"VCD trace not found for '{raw_path}'."})
    flit = args.get("flit")
    pkt = args.get("pkt")
    if flit is None and pkt is None:
        return json.dumps({"success": False, "error": "Provide either 'flit' or 'pkt' to trace."})
    max_cycles = max(1, min(500, int(args.get("max_cycles") or 200)))
    from routes.vcd_routes import _get_index

    def _run() -> dict:
        idx = _get_index(abs_vcd)
        trace = idx.get_flit_trace(flit=flit, pkt=pkt, max_cycles=max_cycles)
        return {"file": os.path.relpath(abs_vcd, ctx.project_root), **trace}

    data = await asyncio.to_thread(_run)
    if "vcd-analysis" not in ctx.loaded_skills and not ctx.vcd_hint_shown:
        ctx.vcd_hint_shown = True
        data["hint"] = _VCD_SKILL_HINT
    return _json_result(data)


def strip_yaml_frontmatter(text: str) -> str:
    """Remove a leading YAML frontmatter block (`--- ... ---`) if present."""
    match = re.match(r"^---\r?\n.*?\r?\n---(?:\r?\n|$)", text, flags=re.DOTALL)
    return text[match.end():].lstrip("\r\n") if match else text


def slugify_heading(title: str) -> str:
    """Convert a Markdown heading (optionally numbered like '1. Topologies') into a URL slug."""
    cleaned = re.sub(r"^\d+\.\s*", "", (title or "").strip()).lower()
    cleaned = re.sub(r"[^a-z0-9]+", "-", cleaned).strip("-")
    return cleaned or "section"


def parse_markdown_sections(text: str) -> list[dict[str, Any]]:
    """Split Markdown text into level-2 (`## `) sections, ignoring fenced code blocks."""
    lines = text.splitlines()
    sections: list[dict[str, Any]] = []
    current_title: str | None = None
    current_lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0

    def _flush() -> None:
        if current_title is None:
            return
        body = "\n".join(current_lines).strip()
        sections.append({
            "slug": slugify_heading(current_title),
            "title": current_title,
            "content": body,
            "line_count": len(body.splitlines()) if body else 0,
        })

    for line in lines:
        stripped = line.lstrip()
        fence_match = re.match(r"^(`{3,}|~{3,})", stripped)
        if fence_match:
            marker = fence_match.group(1)
            if fence_char is None:
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and not stripped[len(marker):].strip():
                fence_char = None
                fence_len = 0
        elif fence_char is None and re.match(r"^##\s+\S", line):
            _flush()
            current_title = re.sub(r"^##\s+", "", line).strip()
            current_lines = [line]
            continue

        if current_title is not None:
            current_lines.append(line)

    _flush()
    return sections


def _resolve_knowledge_path(doc_id: str, ctx: ToolContext) -> str | None:
    fname = KNOWLEDGE_DOCS.get(doc_id)
    if not fname:
        return None
    agent_root = os.path.join(ctx.project_root, "agent")
    for base in (agent_root, ctx.user_dir):
        candidate = os.path.join(base, fname)
        if _is_within(candidate, base) and os.path.isfile(candidate):
            return candidate
    return None


async def _tool_load_knowledge(args: dict, ctx: ToolContext) -> str:
    doc = str(args.get("doc", "")).strip().lower()
    if doc not in KNOWLEDGE_DOCS:
        return json.dumps({
            "success": False,
            "error": f"Unknown knowledge doc '{doc}'." if doc else "Missing required parameter: doc",
            "available_docs": sorted(KNOWLEDGE_DOCS),
        })

    doc_path = _resolve_knowledge_path(doc, ctx)
    if not doc_path:
        return json.dumps({
            "success": False,
            "error": f"Knowledge doc '{doc}' file not found.",
            "available_docs": sorted(KNOWLEDGE_DOCS),
        })

    def _read() -> str:
        with open(doc_path, "r", encoding="utf-8") as f:
            return f.read()

    raw_text = await asyncio.to_thread(_read)
    sections = parse_markdown_sections(raw_text)
    available_slugs = [s["slug"] for s in sections]

    raw_section = str(args.get("section") or "").strip()
    if raw_section:
        sec_lower = raw_section.lower()
        sec_slug = slugify_heading(raw_section)
        matched = (
            next((s for s in sections if s["slug"] == sec_slug or s["slug"] == sec_lower), None)
            or next((s for s in sections if s["title"].lower() == sec_lower), None)
            or next(
                (s for s in sections if sec_lower in s["slug"] or sec_lower in s["title"].lower()),
                None,
            )
        )
        if not matched:
            return json.dumps({
                "success": False,
                "error": f"Section '{raw_section}' not found in '{doc}'.",
                "available_sections": available_slugs,
            })
        ctx.loaded_knowledge.add(f"{doc}:{matched['slug']}")
        return _truncate_text(
            matched["content"],
            hint=f"Section '{matched['slug']}' truncated to fit context limit.",
        )

    raw_query = str(args.get("query") or "").strip()
    if raw_query:
        terms = re.findall(r"[a-z0-9_]+", raw_query.lower())
        q_lower = raw_query.lower()
        scored: list[tuple[int, int, dict[str, Any]]] = []
        for idx, sec in enumerate(sections):
            title_l = f"{sec['slug']} {sec['title'].lower()}"
            body_l = sec["content"].lower()
            score = 0
            if q_lower and q_lower in title_l:
                score += 10
            if q_lower and q_lower in body_l:
                score += 3
            for term in terms:
                if term in title_l:
                    score += 5
                body_hits = body_l.count(term)
                if body_hits:
                    score += min(body_hits, 4)
            if score > 0:
                scored.append((score, -idx, sec))

        if not scored:
            return json.dumps({
                "success": False,
                "error": f"No sections in '{doc}' matched query '{raw_query}'.",
                "available_sections": available_slugs,
            })

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        all_matched = [sec["slug"] for _, _, sec in scored]
        top_sections = [sec for _, _, sec in scored[:3]]
        chunks: list[str] = []
        returned_slugs: list[str] = []
        used_chars = 0
        for sec in top_sections:
            remaining = _MAX_KNOWLEDGE_QUERY_CHARS - used_chars
            if remaining <= 200 and chunks:
                break
            chunk = _truncate_text(
                sec["content"],
                limit=max(500, remaining),
                hint=f"Query result truncated. Call load_knowledge(doc='{doc}', section='{sec['slug']}') for full section.",
            )
            chunks.append(chunk)
            returned_slugs.append(sec["slug"])
            ctx.loaded_knowledge.add(f"{doc}:{sec['slug']}")
            used_chars += len(chunk) + 2

        return json.dumps({
            "doc": doc,
            "query": raw_query,
            "matching_sections": all_matched,
            "returned_sections": returned_slugs,
            "content": "\n\n".join(chunks),
        }, indent=2)

    return json.dumps({
        "doc": doc,
        "sections": [
            {"slug": s["slug"], "title": s["title"], "lines": s["line_count"]}
            for s in sections
        ],
    }, indent=2)


async def _tool_load_skill(args: dict, ctx: ToolContext) -> str:
    name = os.path.basename(str(args.get("name", "")).strip())
    if not name or name in {".", ".."}:
        return json.dumps({"error": "Missing required parameter: name"})

    def _read_skill() -> str | None:
        for base in (ctx.user_dir, os.path.join(ctx.project_root, "agent")):
            skills_root = os.path.join(base, "skills")
            skill_path = os.path.join(skills_root, name, "SKILL.md")
            if _is_within(skill_path, skills_root) and os.path.isfile(skill_path):
                with open(skill_path, "r", encoding="utf-8") as f:
                    return f.read()
        return None

    content = await asyncio.to_thread(_read_skill)
    if content is not None:
        ctx.loaded_skills.add(name)
        cleaned = strip_yaml_frontmatter(content)
        return _truncate_text(cleaned, hint="Skill document truncated to fit context limit.")
    return json.dumps({"error": f"Skill '{name}' not found."})


# ---------------------------------------------------------------------------
# OpenAI-format tool registry
# ---------------------------------------------------------------------------

TOOL_SPECS: list[tuple[dict, Any]] = [
    (
        {
            "type": "function",
            "function": {
                "name": "file_open",
                "description": "Opens a file in the user's UI editor tab for preview/approval.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filepath": {"type": "string", "description": "Path to file (e.g. 'configs/mesh4x4.cfg')."},
                    },
                    "required": ["filepath"],
                },
            },
        },
        _tool_file_open,
    ),
    (
        {
            "type": "function",
            "function": {
                "name": "open_logs",
                "description": "Opens the Logs viewer tab in the UI and optionally expands and scrolls to a specific simulation run folder to display its results and stats.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "run_folder": {"type": "string", "description": "Optional run folder name in the current session (e.g. 'run_01_mesh4x4')."},
                    },
                },
            },
        },
        _tool_open_logs,
    ),
    (
        {
            "type": "function",
            "function": {
                "name": "open_trace_view",
                "description": "Opens either the Network Visualizer ('replay') or Waveform View ('waveform') tab for a simulation run containing a .vcd/.vcd.gz trace. Supports seeking to a cycle, selecting/zooming a router or flit (replay), and adding/removing waveform signals (waveform).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "run_folder": {"type": "string", "description": "Run folder name (e.g. 'run_01_mesh4x4') or path to a .vcd/.vcd.gz file."},
                        "view": {"type": "string", "enum": ["replay", "waveform"], "description": "'replay' for Simulation Replay / Network Visualizer, or 'waveform' for Waveform View."},
                        "cycle": {"type": "integer", "description": "Optional cycle/tick to seek to."},
                        "router": {"type": "integer", "description": "Optional router ID to select and focus (replay view)."},
                        "flit": {"type": "integer", "description": "Optional flit ID to highlight and trace (replay view)."},
                        "zoom": {"type": "boolean", "description": "If true, zoom into the router's high-detail internal view (replay view; requires 'router' or 'flit')."},
                        "add_signals": {"type": "array", "items": {"type": "string"}, "description": "Optional signal names or glob/substring patterns to add to Waveform View (capped at 50 per call)."},
                        "remove_signals": {"type": "array", "items": {"type": "string"}, "description": "Optional signal names, patterns, or ['*'] (clear all) to remove from Waveform View."},
                    },
                    "required": ["run_folder", "view"],
                },
            },
        },
        _tool_open_trace_view,
    ),
    (
        {
            "type": "function",
            "function": {
                "name": "validate_config",
                "description": "Validates a BookSim .cfg file for syntax, unknown parameters, type mismatches, and topology/routing constraints without running a simulation.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "config_filepath": {"type": "string", "description": "Path to .cfg file (e.g. 'configs/mesh4x4.cfg')."},
                    },
                    "required": ["config_filepath"],
                },
            },
        },
        _tool_validate_config,
    ),
    (
        {
            "type": "function",
            "function": {
                "name": "run_simulation",
                "description": "Creates a run_XX_<descriptor> folder, stages config.cfg, runs BookSim, and returns parsed KPI metrics or failure logs.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "config_filepath": {"type": "string", "description": "Path to prepared .cfg file (e.g. 'configs/mesh4x4.cfg')."},
                        "run_descriptor": {"type": "string", "description": "Short descriptor for the run folder (e.g. 'mesh4x4_uniform')."},
                    },
                    "required": ["config_filepath", "run_descriptor"],
                },
            },
        },
        _tool_run_simulation,
    ),
    (
        {
            "type": "function",
            "function": {
                "name": "vcd_summary",
                "description": "Returns a compact summary of a .vcd/.vcd.gz trace (topology, cycle range, busiest cycles, stall hotspots, peak VC occupancy). Call this first before inspecting cycles.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Path to .vcd/.vcd.gz file or run folder (e.g. 'run_01_mesh')."},
                        "top_n": {"type": "integer", "description": "Number of busiest cycles (1-50, default 15)."},
                    },
                    "required": ["path"],
                },
            },
        },
        _tool_vcd_summary,
    ),
    (
        {
            "type": "function",
            "function": {
                "name": "vcd_inspect_cycles",
                "description": "Queries a narrow cycle window (<=100 cycles) from a .vcd/.vcd.gz trace with optional router, flit, pkt, types, and stalls_only filters.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start": {"type": "integer"},
                        "end": {"type": "integer"},
                        "router": {"type": "integer"},
                        "flit": {"type": "integer"},
                        "pkt": {"type": "integer"},
                        "types": {"type": "string", "description": "Comma-separated: links,router_in,vc_occ,gen,vc_state,pipeline,xbar,credits,inject,eject,exp_in,exp_out"},
                        "stalls_only": {"type": "boolean"},
                    },
                    "required": ["path", "start", "end"],
                },
            },
        },
        _tool_vcd_inspect_cycles,
    ),
    (
        {
            "type": "function",
            "function": {
                "name": "vcd_trace_flit",
                "description": "Traces a specific flit or packet through the network, returning timed router hops and per-cycle events.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "flit": {"type": "integer"},
                        "pkt": {"type": "integer"},
                        "max_cycles": {"type": "integer"},
                    },
                    "required": ["path"],
                },
            },
        },
        _tool_vcd_trace_flit,
    ),
    (
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Reads lines from a text file (logs, configs, C++ source, docs). Never use on .vcd/.vcd.gz files.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "start_line": {"type": "integer"},
                        "end_line": {"type": "integer"},
                    },
                    "required": ["path"],
                },
            },
        },
        _tool_read_file,
    ),
    (
        {
            "type": "function",
            "function": {
                "name": "write_file",
                "description": "Writes a file in the user workspace (e.g. 'configs/mesh4x4.cfg' or 'booksim/src/...').",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["path", "content"],
                },
            },
        },
        _tool_write_file,
    ),
    (
        {
            "type": "function",
            "function": {
                "name": "edit_file",
                "description": "Replaces an exact text snippet inside an existing file in the user workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "old_text": {"type": "string"},
                        "new_text": {"type": "string"},
                    },
                    "required": ["path", "old_text", "new_text"],
                },
            },
        },
        _tool_edit_file,
    ),
    (
        {
            "type": "function",
            "function": {
                "name": "list_dir",
                "description": "Lists files and folders inside the session directory, configs, or booksim source.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                    },
                },
            },
        },
        _tool_list_dir,
    ),
    (
        {
            "type": "function",
            "function": {
                "name": "grep_search",
                "description": "Searches text across the user's BookSim codebase or session logs using ripgrep.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "path": {"type": "string"},
                    },
                    "required": ["query"],
                },
            },
        },
        _tool_grep_search,
    ),
    (
        {
            "type": "function",
            "function": {
                "name": "exec_cmd",
                "description": "Runs allowlisted build/inspection commands ('make', 'make clean', 'make -jN', or read-only 'git status/diff/log/branch/show') inside the user's booksim workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "cwd": {"type": "string"},
                        "timeout_sec": {"type": "integer"},
                    },
                    "required": ["command"],
                },
            },
        },
        _tool_exec_cmd,
    ),
    (
        {
            "type": "function",
            "function": {
                "name": "load_skill",
                "description": "Loads detailed workflow instructions for an on-demand skill (see Runtime Context manifest, e.g. 'run-simulation', 'vcd-analysis').",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                    },
                    "required": ["name"],
                },
            },
        },
        _tool_load_skill,
    ),
    (
        {
            "type": "function",
            "function": {
                "name": "load_knowledge",
                "description": "Loads a section, keyword search results, or table of contents from an on-demand reference doc (e.g. doc='booksim' or 'platform').",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "doc": {"type": "string", "description": "Reference doc ID (e.g. 'booksim', 'platform')."},
                        "section": {"type": "string", "description": "Optional section slug or title to load."},
                        "query": {"type": "string", "description": "Optional keyword query when section is omitted."},
                    },
                    "required": ["doc"],
                },
            },
        },
        _tool_load_knowledge,
    ),
]

TOOL_DEFINITIONS = [spec for spec, _ in TOOL_SPECS]
_TOOL_HANDLERS = {spec["function"]["name"]: fn for spec, fn in TOOL_SPECS}
DEFAULT_TOOL_TIMEOUT_SEC = 60.0
_TOOL_TIMEOUTS = {
    "run_simulation": 310.0,
    "exec_cmd": 190.0,
}


async def execute_tool(
    name: str, arguments_json: str, ctx: ToolContext, *, timeout_sec: float | None = None
) -> tuple[str, dict, bool]:
    """Parse tool arguments, execute handler, and return (result_str, parsed_args, is_error)."""
    try:
        parsed_args = json.loads(arguments_json) if arguments_json else {}
        if not isinstance(parsed_args, dict):
            return (
                json.dumps({"error": f"Tool '{name}' arguments must be a JSON object."}),
                {},
                True,
            )
    except json.JSONDecodeError as exc:
        err = {"error": f"Invalid JSON arguments for tool '{name}': {exc}"}
        return json.dumps(err), {}, True

    handler = _TOOL_HANDLERS.get(name)
    if not handler:
        return json.dumps({"error": f"Unknown tool: {name}"}), parsed_args, True

    effective_timeout = timeout_sec if timeout_sec is not None else _TOOL_TIMEOUTS.get(name, DEFAULT_TOOL_TIMEOUT_SEC)
    try:
        output = await asyncio.wait_for(handler(parsed_args, ctx), timeout=effective_timeout)
        is_error = False
        try:
            maybe = json.loads(output)
            if isinstance(maybe, dict) and (maybe.get("success") is False or ("error" in maybe and "success" not in maybe)):
                is_error = True
        except Exception:
            pass
        return output, parsed_args, is_error
    except asyncio.TimeoutError:
        return (
            json.dumps({"error": f"Tool '{name}' timed out after {effective_timeout:g}s"}),
            parsed_args,
            True,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception(f"Tool '{name}' failed")
        return json.dumps({"error": f"Tool '{name}' raised {type(exc).__name__}: {exc}"}), parsed_args, True

