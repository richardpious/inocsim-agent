"""Zero-framework DeepSeek-style ReAct agent harness for iNoCSim."""

import asyncio
from datetime import datetime, timezone
import glob
import hashlib
import json
import logging
import os
import shutil
import time
import uuid
from typing import Any, Callable

from models.booksim_git import checkpoint_commit, init_user_booksim, notify_git_status
from paths import get_project_root

from agent_harness.nvidia_client import (
    ProviderError,
    format_assistant_tool_message,
    resolve_model_id,
    stream_chat_completion,
)
from agent_harness.tools import (
    KNOWLEDGE_DOCS,
    MAX_OUTPUT_CHARS,
    TOOL_DEFINITIONS,
    ToolContext,
    execute_tool,
    parse_markdown_sections,
    resolve_safe_session_dir,
)

logger = logging.getLogger("AgentHarness")

MAX_AGENT_STEPS = 70
MAX_HISTORY_CHARS = 100_000
MAX_CONTEXT_CHARS = 140_000
COMPACTION_LOW_WATER_RATIO = 0.75
TOOL_HISTORY_RESULT_CHARS = 360
TOOL_HISTORY_ARG_CHARS = 100
_BULKY_TOOL_ARGS = frozenset({"content", "old_text", "new_text"})
_KEY_SIM_METRICS = (
    "packet_latency_avg",
    "accepted_packet_rate",
    "injected_packet_rate",
    "hops_avg",
    "total_cycles",
)
_MAX_STEPS_WRAPUP_PROMPT = (
    "You have reached the maximum tool-call step limit for this turn. "
    "No more tools are available right now. Briefly summarize the progress made so far "
    "(completed runs, files changed, key metrics or findings) and clearly state what remains "
    "so the user can ask you to continue."
)
TURN_TIMEOUT_SEC: float | None = None
MAX_CONSECUTIVE_IDENTICAL_FAILURES = 3
MAX_CONTEXT_OVERFLOW_RETRIES = 2
_CONTEXT_OVERFLOW_STATUS_CODES = frozenset({400, 413, 422, None})
_CONTEXT_OVERFLOW_INDICATORS = (
    "context_length_exceeded",
    "context length",
    "context_length",
    "context window",
    "maximum context",
    "too many tokens",
    "token limit",
    "prompt is too long",
    "input is too long",
    "input length",
    "tokens exceed",
    "exceeds the maximum",
    "reduce the length of the messages",
    "reduce your prompt",
    "max_tokens is too large",
    "too large for this model",
)
_COMPACT_SUFFIX = "\n... [compacted for context budget]"
_MIN_TOOL_CONTENT_CHARS = 300
_PRESERVE_EXISTING_USER_FILES = {"USER.md", "MEMORY.md"}
_PROMPT_DOCS = (
    "SOUL.md",
    "IDENTITY.md",
    "AGENTS.md",
    "PLATFORM_KNOWLEDGE.md",
)


def _parse_skill_frontmatter(path: str) -> tuple[str, str]:
    """Parse (name, description) from leading YAML frontmatter without external deps."""
    folder_name = os.path.basename(os.path.dirname(path))
    name = ""
    description = ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return folder_name, ""

    lines = text.splitlines()
    body_lines = lines
    if lines and lines[0].strip() == "---":
        end_idx = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is not None:
            for fm_line in lines[1:end_idx]:
                if ":" not in fm_line:
                    continue
                k, v = fm_line.split(":", 1)
                key = k.strip().lower()
                val = v.strip().strip("\"'")
                if key == "name" and val:
                    name = val
                elif key == "description" and val:
                    description = val
            body_lines = lines[end_idx + 1:]

    if not description:
        for line in body_lines:
            stripped = line.strip()
            if not stripped:
                continue
            description = stripped.lstrip("#").strip()
            break

    return name or folder_name, description


def _list_markdown_sections(path: str) -> list[tuple[str, str]]:
    """Return [(slug, title), ...] for level-2 Markdown headings outside code fences."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return []
    return [(s["slug"], s["title"]) for s in parse_markdown_sections(text)]


MAX_UI_TABS = 15
MAX_UI_STR_CHARS = 160


def _sanitize_ui_text(value: Any, max_chars: int = MAX_UI_STR_CHARS) -> str:
    """Collapse whitespace/newlines and cap length for untrusted client UI strings."""
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:max_chars]


def _normalize_ui_path(raw_path: str, username: str, session_title: str) -> str:
    """Strip user/session workspace prefixes so UI paths stay readable and non-internal."""
    path = raw_path.strip().replace("\\", "/")
    session_prefix = f"logs/{username}/{session_title}/"
    user_prefix = f"logs/{username}/"
    if path.startswith(session_prefix):
        return path[len(session_prefix):]
    if path.startswith(user_prefix):
        return path[len(user_prefix):]
    return path


def _format_ui_tab(raw_path: Any, username: str, session_title: str) -> tuple[str, bool]:
    """Return (display_label, is_virtual_tab) for an open UI tab path."""
    cleaned = _sanitize_ui_text(raw_path)
    if not cleaned:
        return "", True
    if cleaned.startswith("simulation-runner:"):
        return "Simulation Runner", True
    if cleaned.startswith("logs-viewer:"):
        return "Logs", True
    if cleaned.startswith("waveform:"):
        target = _normalize_ui_path(cleaned[len("waveform:"):], username, session_title)
        return (f"Waveform View ({target})" if target else "Waveform View"), True
    if cleaned.endswith((".vcd", ".vcd.gz")):
        target = _normalize_ui_path(cleaned, username, session_title)
        return f"Simulation Replay ({target})", True
    if cleaned.startswith("docs/"):
        return f"Docs ({cleaned[len('docs/'):]})", True
    return _normalize_ui_path(cleaned, username, session_title), False


def _format_ui_context(
    ui_context: dict[str, Any] | None, username: str, session_title: str
) -> str:
    """Format a compact, sanitized summary of the user's open UI state."""
    if not isinstance(ui_context, dict) or not ui_context:
        return ""

    dirty_raw = ui_context.get("dirty_files")
    dirty_set = {
        _sanitize_ui_text(p)
        for p in (dirty_raw[:MAX_UI_TABS] if isinstance(dirty_raw, list) else ())
        if isinstance(p, str) and p.strip()
    }

    lines: list[str] = []
    active_raw = ui_context.get("active_file")
    active_clean = _sanitize_ui_text(active_raw)
    if active_clean:
        label, is_virtual = _format_ui_tab(active_clean, username, session_title)
        if label:
            tags: list[str] = []
            active_line = ui_context.get("active_line")
            if (
                not is_virtual
                and isinstance(active_line, int)
                and not isinstance(active_line, bool)
                and active_line > 0
            ):
                tags.append(f"line {active_line}")
            if active_clean in dirty_set:
                tags.append("unsaved changes")
            suffix = f" ({', '.join(tags)})" if tags else ""
            lines.append(f"- Active tab: {label}{suffix}")

    open_raw = ui_context.get("open_files")
    if isinstance(open_raw, list):
        other_tabs: list[str] = []
        seen: set[str] = {active_clean} if active_clean else set()
        for item in open_raw[:MAX_UI_TABS]:
            cleaned = _sanitize_ui_text(item)
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            label, _ = _format_ui_tab(cleaned, username, session_title)
            if label:
                if cleaned in dirty_set:
                    label = f"{label} (unsaved)"
                other_tabs.append(label)
        if other_tabs:
            lines.append(f"- Other open tabs: {', '.join(other_tabs)}")

    git_branch = _sanitize_ui_text(ui_context.get("git_branch"), max_chars=80)
    if git_branch:
        lines.append(f"- BookSim branch: {git_branch}")

    return "\n".join(lines)


class SessionBusyError(RuntimeError):
    """Raised when a run is requested for a session that already has an active run."""


def _is_context_length_error(exc: ProviderError) -> bool:
    """Return True if a ProviderError represents a context-window / prompt-too-long error."""
    if not isinstance(exc, ProviderError):
        return False
    if exc.kind in ("auth", "rate_limit", "transport"):
        return False
    if exc.status_code not in _CONTEXT_OVERFLOW_STATUS_CODES:
        return False
    if exc.kind == "context_length":
        return True
    msg = f"{getattr(exc, 'message', '') or ''} {exc}".lower()
    return any(marker in msg for marker in _CONTEXT_OVERFLOW_INDICATORS)


def _extract_cache_metrics(usage: dict[str, Any] | None) -> dict[str, Any]:
    """Extract normalized token and prompt-cache telemetry from a provider usage dict."""
    if not isinstance(usage, dict):
        return {
            "prompt_tokens": None,
            "completion_tokens": None,
            "cached_tokens": None,
            "cache_hit_ratio": None,
        }

    prompt_tokens = usage.get("prompt_tokens")
    if prompt_tokens is None:
        prompt_tokens = usage.get("input_tokens")
    completion_tokens = usage.get("completion_tokens")
    if completion_tokens is None:
        completion_tokens = usage.get("output_tokens")

    prompt_details = usage.get("prompt_tokens_details")
    cached_tokens: Any = None
    if isinstance(prompt_details, dict) and prompt_details.get("cached_tokens") is not None:
        cached_tokens = prompt_details.get("cached_tokens")
    elif usage.get("cached_tokens") is not None:
        cached_tokens = usage.get("cached_tokens")
    elif usage.get("prompt_cache_hit_tokens") is not None:
        cached_tokens = usage.get("prompt_cache_hit_tokens")

    def _is_num(val: Any) -> bool:
        return isinstance(val, (int, float)) and not isinstance(val, bool)

    if usage.get("cache_metrics_reported") is False:
        cache_hit_ratio = None
    elif _is_num(cached_tokens) and _is_num(prompt_tokens) and prompt_tokens > 0:
        cache_hit_ratio = round(cached_tokens / prompt_tokens, 4)
    else:
        cache_hit_ratio = None

    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cached_tokens": cached_tokens,
        "cache_hit_ratio": cache_hit_ratio,
    }


def _hash_messages_prefix(messages: list[dict[str, Any]]) -> str:
    """Return a short SHA-256 hex digest of the message prefix (excluding the final message)."""
    prefix = messages[:-1] if len(messages) > 1 else messages
    canonical = json.dumps(prefix, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _snapshot_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return a trace-safe copy of messages with system prompt content truncated."""
    return [
        {k: v for k, v in m.items() if k != "content"} | {"content": str(m.get("content") or "")[:2000]}
        if m.get("role") == "system"
        else m
        for m in messages
    ]


class AgentHarness:
    """In-process streaming tool-calling agent loop backed by NVIDIA NIM."""

    def __init__(
        self,
        stream_fn: Callable[..., Any] | None = None,
        turn_timeout_sec: float | None = TURN_TIMEOUT_SEC,
    ):
        self._stream_fn = stream_fn or stream_chat_completion
        self._turn_timeout_sec = turn_timeout_sec
        self._active_tasks: dict[str, asyncio.Task] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._silent_aborts: set[str] = set()
        self._prepared_users: set[str] = set()
        self._project_root = get_project_root()

    def _get_session_lock(self, compound_key: str) -> asyncio.Lock:
        return self._session_locks.setdefault(compound_key, asyncio.Lock())

    async def ensure_user_workspace(self, username: str) -> str:
        """Ensure per-user logs/<username>, BookSim repo, prompt docs, and skills exist."""
        log_dir = os.path.join(self._project_root, "logs", username)
        if username in self._prepared_users and os.path.isdir(log_dir):
            return log_dir

        def _prepare() -> None:
            os.makedirs(log_dir, exist_ok=True)
            init_user_booksim(username)
            agent_dir = os.path.join(self._project_root, "agent")
            if not os.path.isdir(agent_dir):
                return
            for md_file in glob.glob(os.path.join(agent_dir, "*.md")):
                fname = os.path.basename(md_file)
                dest = os.path.join(log_dir, fname)
                if fname in _PRESERVE_EXISTING_USER_FILES and os.path.exists(dest):
                    continue
                shutil.copy2(md_file, dest)
            skills_src = os.path.join(agent_dir, "skills")
            if os.path.isdir(skills_src):
                shutil.copytree(skills_src, os.path.join(log_dir, "skills"), dirs_exist_ok=True)

        await asyncio.to_thread(_prepare)
        self._prepared_users.add(username)
        return log_dir

    def _build_system_prompt(self, username: str, session_title: str = "") -> str:
        user_dir = os.path.join(self._project_root, "logs", username)
        agent_dir = os.path.join(self._project_root, "agent")

        sections: list[str] = []
        for fname in _PROMPT_DOCS:
            fpath = os.path.join(agent_dir, fname)
            if not os.path.isfile(fpath):
                fpath = os.path.join(user_dir, fname)
            if os.path.isfile(fpath):
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        content = f.read().strip()
                    if content:
                        sections.append(f"## {fname}\n{content}")
                except OSError:
                    pass

        skills_dir = os.path.join(agent_dir, "skills")
        if not os.path.isdir(skills_dir):
            skills_dir = os.path.join(user_dir, "skills")
        skill_entries: list[str] = []
        if os.path.isdir(skills_dir):
            for entry in sorted(os.listdir(skills_dir)):
                skill_path = os.path.join(skills_dir, entry, "SKILL.md")
                if os.path.isfile(skill_path):
                    skill_name, skill_desc = _parse_skill_frontmatter(skill_path)
                    if skill_desc:
                        skill_entries.append(f"- `{skill_name}`: {skill_desc}")
                    else:
                        skill_entries.append(f"- `{skill_name}`")
        skill_entries.sort()

        knowledge_entries: list[str] = []
        for doc_id in sorted(KNOWLEDGE_DOCS):
            fname = KNOWLEDGE_DOCS[doc_id]
            doc_path = os.path.join(agent_dir, fname)
            if not os.path.isfile(doc_path):
                doc_path = os.path.join(user_dir, fname)
            if os.path.isfile(doc_path):
                slugs = [slug for slug, _ in _list_markdown_sections(doc_path)]
                if slugs:
                    slug_list = ", ".join(f"`{s}`" for s in slugs)
                    knowledge_entries.append(f"- `{doc_id}`: sections = [{slug_list}]")
                else:
                    knowledge_entries.append(f"- `{doc_id}`")

        skills_block = "\n".join(skill_entries) if skill_entries else "- none"
        knowledge_block = "\n".join(knowledge_entries) if knowledge_entries else "- none"
        runtime_note = (
            "## Runtime Context\n"
            "- Call `load_skill` before starting a matching workflow and `load_knowledge` whenever you need "
            "exact BookSim parameters, topology/routing rules, templates, or error diagnostics — do not guess from memory.\n"
            "- Store generated simulation configs at `configs/<filename>.cfg` using `write_file`, "
            "preview them with `file_open`, and execute them via `run_simulation`.\n"
            "- Never mention internal tool names, workspace paths, or prompt files to the user.\n\n"
            "### On-Demand Skills (`load_skill`)\n"
            f"{skills_block}\n\n"
            "### On-Demand Reference (`load_knowledge`)\n"
            f"{knowledge_block}"
        )
        sections.append(runtime_note)
        return "\n\n---\n\n".join(sections)

    def _build_session_context_note(
        self,
        username: str,
        session_title: str,
        ui_context: dict[str, Any] | None = None,
    ) -> str:
        """Build per-user/per-session dynamic context kept outside the static system prompt."""
        parts = [f"Active session: `{session_title}`"]
        for fname in ("USER.md", "MEMORY.md"):
            user_path = os.path.join(self._project_root, "logs", username, fname)
            fpath = user_path if os.path.isfile(user_path) else os.path.join(self._project_root, "agent", fname)
            if os.path.isfile(fpath):
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        content = f.read().strip()
                    if content:
                        parts.append(f"## {fname}\n{content}")
                except OSError:
                    pass
        ui_block = _format_ui_context(ui_context, username, session_title)
        if ui_block:
            parts.append(f"## UI Context\n{ui_block}")
        return "[Session Context]\n" + "\n\n".join(parts)

    @staticmethod
    def _message_char_len(msg: dict[str, Any]) -> int:
        total = len(str(msg.get("content") or ""))
        total += len(str(msg.get("reasoning_content") or ""))
        if msg.get("tool_calls"):
            total += len(json.dumps(msg["tool_calls"], ensure_ascii=False))
        return total

    @classmethod
    def _compact_messages_for_step(
        cls,
        messages: list[dict[str, Any]],
        max_chars: int = MAX_CONTEXT_CHARS,
        *,
        target_chars: int | None = None,
    ) -> list[dict[str, Any]]:
        """Bound total context chars without ever splitting tool_calls from tool results."""
        if not messages:
            return messages
        total = sum(cls._message_char_len(m) for m in messages)
        if total <= max_chars:
            return messages

        if target_chars is not None:
            goal_chars = target_chars
        elif max_chars == MAX_CONTEXT_CHARS:
            goal_chars = int(max_chars * COMPACTION_LOW_WATER_RATIO)
        else:
            goal_chars = max_chars

        system_msg = messages[0] if messages[0].get("role") == "system" else None
        body = list(messages[1:] if system_msg is not None else messages)

        # Find latest user message anchor so current turn prompt stays intact
        anchor_idx = 0
        for idx, msg in enumerate(body):
            if msg.get("role") == "user":
                anchor_idx = idx

        # 1. Drop oldest prior-turn messages before anchor_idx, maintaining user-first alternation
        while anchor_idx > 0 and total > goal_chars:
            removed = body.pop(0)
            total -= cls._message_char_len(removed)
            anchor_idx -= 1
            while anchor_idx > 0 and body[0].get("role") in ("assistant", "tool"):
                removed_asst = body.pop(0)
                total -= cls._message_char_len(removed_asst)
                anchor_idx -= 1

        # 2. Group post-anchor messages into atomic step blocks (assistant+tool_calls + its tool msgs)
        prefix = body[: anchor_idx + 1]
        tail = body[anchor_idx + 1 :]
        blocks: list[list[dict[str, Any]]] = []
        i = 0
        while i < len(tail):
            msg = tail[i]
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                expected_ids = {tc.get("id") for tc in msg["tool_calls"] if tc.get("id")}
                block = [msg]
                i += 1
                while i < len(tail) and tail[i].get("role") == "tool":
                    if not expected_ids or tail[i].get("tool_call_id") in expected_ids:
                        block.append(tail[i])
                        i += 1
                    else:
                        break
                blocks.append(block)
            else:
                blocks.append([msg])
                i += 1

        # 2a. If still over budget, strip reasoning_content from older step blocks in tail
        if total > goal_chars and len(blocks) > 1:
            for idx in range(len(blocks) - 1):
                new_block: list[dict[str, Any]] = []
                for m in blocks[idx]:
                    if m.get("role") == "assistant" and m.get("reasoning_content"):
                        rc_len = len(str(m.get("reasoning_content")))
                        m_copy = {k: v for k, v in m.items() if k != "reasoning_content"}
                        total -= rc_len
                        new_block.append(m_copy)
                    else:
                        new_block.append(m)
                blocks[idx] = new_block

        # 2b. Drop oldest completed step blocks while keeping at least the most recent block
        while len(blocks) > 1 and total > goal_chars:
            dropped_block = blocks.pop(0)
            total -= sum(cls._message_char_len(m) for m in dropped_block)

        # 3. Last resort: strip remaining reasoning_content and truncate bulky tool outputs
        if total > goal_chars and blocks:
            new_block = []
            for m in blocks[0]:
                if total > goal_chars and m.get("role") == "assistant" and m.get("reasoning_content"):
                    rc_len = len(str(m.get("reasoning_content")))
                    m = {k: v for k, v in m.items() if k != "reasoning_content"}
                    total -= rc_len
                if total > goal_chars and m.get("role") == "tool":
                    old_content = str(m.get("content") or "")
                    if len(old_content) > _MIN_TOOL_CONTENT_CHARS + len(_COMPACT_SUFFIX):
                        excess = total - goal_chars
                        keep = max(
                            _MIN_TOOL_CONTENT_CHARS,
                            len(old_content) - excess - len(_COMPACT_SUFFIX),
                        )
                        new_content = old_content[:keep] + _COMPACT_SUFFIX
                        if len(new_content) < len(old_content):
                            m = {**m, "content": new_content}
                            total -= len(old_content) - len(new_content)
                new_block.append(m)
            blocks[0] = new_block

        compacted_tail = [m for block in blocks for m in block]
        result = [system_msg] if system_msg is not None else []
        result.extend(prefix)
        result.extend(compacted_tail)
        return result

    @staticmethod
    def _collapse_preview(text: str, limit: int) -> str:
        collapsed = " ".join(text.split())
        if len(collapsed) <= limit:
            return collapsed
        return collapsed[: max(0, limit - 3)].rstrip() + "..."

    @classmethod
    def _format_tool_args(cls, args: Any, max_val_chars: int) -> str:
        if not isinstance(args, dict):
            return ""
        parts: list[str] = []
        for k, v in args.items():
            if k in _BULKY_TOOL_ARGS or v is None:
                continue
            if isinstance(v, str):
                parts.append(f'{k}="{cls._collapse_preview(v, max_val_chars)}"')
            else:
                raw = json.dumps(v, ensure_ascii=False)
                parts.append(f"{k}={cls._collapse_preview(raw, max_val_chars)}")
        return ", ".join(parts)

    @classmethod
    def _format_tool_result_digest(
        cls,
        name: str,
        raw_result: Any,
        is_error: bool,
        status: str,
        *,
        recent: bool = True,
    ) -> str:
        """Format a deterministic, age-independent digest for a persisted tool result."""
        del recent  # kept for backwards compatibility; digests are immutable across turns
        limit = TOOL_HISTORY_RESULT_CHARS
        if status == "running":
            return "interrupted"

        parsed: Any = None
        if isinstance(raw_result, (dict, list)):
            parsed = raw_result
        elif isinstance(raw_result, str) and raw_result.strip():
            try:
                parsed = json.loads(raw_result)
            except Exception:
                parsed = None

        failed = is_error or (
            isinstance(parsed, dict)
            and (parsed.get("success") is False or (parsed.get("error") and not parsed.get("success")))
        )
        if failed:
            if isinstance(parsed, dict) and parsed.get("error"):
                err = str(parsed["error"])
                if parsed.get("log_snippet"):
                    snip = cls._collapse_preview(str(parsed["log_snippet"]), max(120, limit // 2))
                    return cls._collapse_preview(f"error: {err} | log: {snip}", limit)
                return cls._collapse_preview(f"error: {err}", limit)
            return cls._collapse_preview(f"error: {str(raw_result or 'failed')}", limit)

        if name == "run_simulation" and isinstance(parsed, dict):
            parts = ["ok"]
            for key in ("run_directory", "config_file", "vcd_file"):
                if parsed.get(key):
                    parts.append(f"{key}={parsed[key]}")
            metrics = parsed.get("metrics")
            if isinstance(metrics, dict) and metrics:
                ordered_keys = [k for k in _KEY_SIM_METRICS if k in metrics]
                extra_keys = [k for k in metrics if k not in _KEY_SIM_METRICS]
                m_str = ", ".join(f"{k}={metrics[k]}" for k in (*ordered_keys, *extra_keys))
                if m_str:
                    parts.append(m_str)
            return cls._collapse_preview(" | ".join(parts), limit)

        if name in {"write_file", "edit_file"} and isinstance(parsed, dict):
            parts = ["ok"]
            if parsed.get("path"):
                parts.append(f"path={parsed['path']}")
            if name == "write_file" and parsed.get("bytes") is not None:
                parts.append(f"{parsed['bytes']} bytes")
            return " | ".join(parts)

        if name == "file_open" and isinstance(parsed, dict):
            fp = parsed.get("filepath")
            return f"preview requested | filepath={fp}" if fp else "preview requested"

        if name in {"load_skill", "load_knowledge"}:
            return "loaded in earlier turn (content compacted; re-call if still needed)"

        if name == "read_file":
            return "ok"

        if raw_result is None or str(raw_result).strip() == "":
            return "ok"
        raw_str = (
            json.dumps(parsed, ensure_ascii=False)
            if isinstance(parsed, (dict, list))
            else str(raw_result)
        )
        return cls._collapse_preview(raw_str, limit)

    @classmethod
    def _summarize_tool_row(cls, raw_message: str, *, recent: bool = True) -> str | None:
        del recent  # kept for backwards compatibility; digests are immutable across turns
        try:
            obj = json.loads(raw_message)
        except Exception:
            return None
        if not isinstance(obj, dict):
            return None
        name = str(obj.get("name") or obj.get("title") or "tool")
        args = obj.get("meta") if obj.get("meta") is not None else obj.get("args")
        args_str = cls._format_tool_args(args, TOOL_HISTORY_ARG_CHARS)
        is_error = bool(obj.get("isError"))
        status = str(obj.get("status") or ("failed" if is_error else "completed"))
        result_raw = obj.get("result")
        digest = cls._format_tool_result_digest(name, result_raw, is_error, status)
        return f"- {name}({args_str}) -> {digest}"

    @classmethod
    def _reconstruct_tool_messages(
        cls, raw_tools: list[str], turn_idx: int
    ) -> list[dict[str, Any]]:
        """Reconstruct structured assistant(tool_calls) + tool digest messages for history."""
        tool_calls: list[dict[str, Any]] = []
        tool_msgs: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for raw_message in raw_tools:
            try:
                obj = json.loads(raw_message)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            name = str(obj.get("name") or obj.get("title") or "tool")
            args = obj.get("meta") if obj.get("meta") is not None else obj.get("args")
            if isinstance(args, dict):
                compact_args = {
                    k: v for k, v in args.items() if k not in _BULKY_TOOL_ARGS and v is not None
                }
            else:
                compact_args = {}
            raw_id = obj.get("toolCallId")
            tc_id = str(raw_id).strip() if raw_id else f"hist_{turn_idx}_{len(tool_calls)}"
            if tc_id in seen_ids:
                tc_id = f"{tc_id}_{len(tool_calls)}"
            seen_ids.add(tc_id)
            is_error = bool(obj.get("isError"))
            status = str(obj.get("status") or ("failed" if is_error else "completed"))
            digest = cls._format_tool_result_digest(name, obj.get("result"), is_error, status)
            tool_calls.append({
                "id": tc_id,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(compact_args, ensure_ascii=False),
                },
            })
            tool_msgs.append({
                "role": "tool",
                "tool_call_id": tc_id,
                "content": digest,
            })
        if not tool_calls:
            return []
        return [{"role": "assistant", "content": "", "tool_calls": tool_calls}, *tool_msgs]

    def _build_messages(
        self,
        chat_db,
        session_id: str,
        system_prompt: str,
        user_message: str,
        session_context: str = "",
    ) -> list[dict]:
        history = chat_db.get_history(session_id) if chat_db else []
        raw_turns: list[dict[str, Any]] = []
        pending_tools: list[str] = []

        def _flush_pending_tools() -> None:
            nonlocal pending_tools
            if not pending_tools:
                return
            if raw_turns and raw_turns[-1]["role"] == "assistant":
                raw_turns[-1]["tools"].extend(pending_tools)
            else:
                raw_turns.append({"role": "assistant", "content": "", "tools": pending_tools})
            pending_tools = []

        for row in history:
            sender = row.get("sender")
            msg = row.get("message") or ""
            if sender == "tool":
                pending_tools.append(msg)
                continue
            if sender == "user":
                _flush_pending_tools()
                role = "user"
            elif sender == "agent" and not msg.startswith("[Error] "):
                role = "assistant"
            else:
                continue

            if raw_turns and raw_turns[-1]["role"] == role:
                raw_turns[-1]["content"] = (
                    f"{raw_turns[-1]['content']}\n\n{msg}" if raw_turns[-1]["content"] else msg
                )
                if pending_tools:
                    raw_turns[-1]["tools"].extend(pending_tools)
                    pending_tools = []
            else:
                raw_turns.append({"role": role, "content": msg, "tools": pending_tools})
                pending_tools = []

        _flush_pending_tools()

        # ws_routes/chat_routes persist the current user message before starting the run.
        # Only append if it isn't already the final user message (e.g. silent commands).
        if not raw_turns or raw_turns[-1]["role"] != "user" or raw_turns[-1]["content"] != user_message:
            if raw_turns and raw_turns[-1]["role"] == "user":
                raw_turns[-1]["content"] = f"{raw_turns[-1]['content']}\n\n{user_message}"
            else:
                raw_turns.append({"role": "user", "content": user_message, "tools": []})

        turns: list[dict[str, Any]] = []
        for turn_idx, t in enumerate(raw_turns):
            content = t["content"]
            if t["role"] == "assistant" and t["tools"]:
                tool_block = self._reconstruct_tool_messages(t["tools"], turn_idx)
                turns.extend(tool_block)
                if content:
                    turns.append({"role": "assistant", "content": content})
                elif not tool_block:
                    continue
            else:
                turns.append({"role": t["role"], "content": content})

        # Trim oldest messages if total history exceeds high-water budget, dropping to low-water target
        history_budget = min(MAX_HISTORY_CHARS, max(20_000, MAX_CONTEXT_CHARS - len(system_prompt)))
        total_chars = sum(self._message_char_len(m) for m in turns)
        if total_chars > history_budget:
            target_chars = int(history_budget * COMPACTION_LOW_WATER_RATIO)
            while len(turns) > 1 and total_chars > target_chars:
                removed = turns.pop(0)
                total_chars -= self._message_char_len(removed)

        # Ensure conversation starts with a user message and has no orphaned tool results
        while len(turns) > 1 and turns[0]["role"] in ("assistant", "tool"):
            turns.pop(0)

        if session_context and turns and turns[-1]["role"] == "user":
            turns[-1] = {
                "role": "user",
                "content": f"{session_context}\n\n{turns[-1]['content']}",
            }

        return [{"role": "system", "content": system_prompt}, *turns]

    @staticmethod
    def _tool_event_packet(
        phase: str,
        tool_call_id: str,
        name: str,
        args: dict | None = None,
        result: str | None = None,
        is_error: bool = False,
    ) -> dict:
        data: dict[str, Any] = {
            "phase": phase,
            "toolCallId": tool_call_id,
            "name": name,
            "title": name,
            "status": "running" if phase == "start" else ("failed" if is_error else "completed"),
            "isError": is_error,
        }
        if args:
            data["args"] = args
        if result is not None:
            data["result"] = result
        return {
            "type": "gateway_log",
            "payload": {
                "type": "event",
                "event": "agent",
                "payload": {
                    "stream": "tool",
                    "data": data,
                },
            },
        }

    @staticmethod
    async def _db_call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run a synchronous chat_db operation on a worker thread."""
        return await asyncio.to_thread(fn, *args, **kwargs)

    @staticmethod
    async def _bounded_cleanup(
        fn: Callable[..., Any],
        *args: Any,
        timeout: float = 5.0,
        label: str = "cleanup",
        **kwargs: Any,
    ) -> None:
        """Run a non-fatal teardown write off the event loop with a short timeout."""
        try:
            await asyncio.wait_for(asyncio.to_thread(fn, *args, **kwargs), timeout=timeout)
        except Exception as exc:
            logger.warning(f"Failed bounded {label}: {exc}")

    @staticmethod
    def _persist_thinking(chat_db, session_id: str, text: str) -> None:
        cleaned = (text or "").strip()
        if cleaned and chat_db:
            try:
                chat_db.add_message(session_id, "thinking", cleaned)
            except Exception as exc:
                logger.warning(f"Failed to persist thinking for {session_id}: {exc}")

    async def _persist_thinking_async(self, chat_db, session_id: str, text: str) -> None:
        cleaned = (text or "").strip()
        if cleaned and chat_db:
            await self._db_call(self._persist_thinking, chat_db, session_id, cleaned)

    def _append_trace(
        self,
        username: str,
        session_title: str,
        record: dict[str, Any],
        session_id: str = "",
    ) -> None:
        """Append a structured JSONL observability record for a turn/step."""
        try:
            user_dir = os.path.join(self._project_root, "logs", username)
            sid = session_id or str(record.get("session_id") or "")
            session_dir = resolve_safe_session_dir(user_dir, session_title, sid)
            os.makedirs(session_dir, exist_ok=True)
            trace_path = os.path.join(session_dir, "agent_traces.jsonl")
            payload = {"ts": datetime.now(timezone.utc).isoformat(), **record}
            with open(trace_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.debug(f"Failed to write agent trace record: {exc}")

    async def _append_trace_async(
        self,
        username: str,
        session_title: str,
        record: dict[str, Any],
        session_id: str = "",
    ) -> None:
        await asyncio.to_thread(self._append_trace, username, session_title, record, session_id)

    def is_running(self, compound_key: str) -> bool:
        task = self._active_tasks.get(compound_key)
        return bool(task and not task.done())

    async def abort(self, username: str | None, session_id: str, manager, *, notify: bool = True) -> bool:
        compound_key = f"{username}:{session_id}" if username else session_id
        async with self._get_session_lock(compound_key):
            task = self._active_tasks.get(compound_key)
            if task and not task.done():
                if not notify:
                    self._silent_aborts.add(compound_key)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                return True
        if notify and manager:
            await manager.send_personal_message({"type": "aborted"}, compound_key)
        return False

    async def start_run(
        self,
        message: str,
        session_id: str,
        username: str | None,
        manager,
        chat_db,
        busy_sessions: set[str],
        *,
        persist_user_message: bool = False,
        ui_context: dict[str, Any] | None = None,
    ) -> asyncio.Task:
        """Start an agent turn in the background and return its asyncio.Task."""
        uname = username or "default"
        compound_key = f"{username}:{session_id}" if username else session_id

        async with self._get_session_lock(compound_key):
            if self.is_running(compound_key) or compound_key in busy_sessions:
                raise SessionBusyError(
                    "Agent is still processing. Please wait for the current response to finish."
                )

            await self.ensure_user_workspace(uname)
            session_title = (
                (await self._db_call(chat_db.get_session_title, session_id) if chat_db else None)
                or session_id
            )

            marker_path = os.path.join(self._project_root, "logs", uname, ".current_session")

            def _write_marker() -> None:
                try:
                    with open(marker_path, "w", encoding="utf-8") as f:
                        f.write(session_title)
                except OSError as exc:
                    logger.warning(f"Failed to write .current_session marker: {exc}")

            await asyncio.to_thread(_write_marker)

            if persist_user_message and chat_db:
                await self._db_call(chat_db.add_message, session_id, "user", message)

            busy_sessions.add(compound_key)
            task = asyncio.create_task(
                self._run_loop(
                    message=message,
                    session_id=session_id,
                    username=uname,
                    session_title=session_title,
                    compound_key=compound_key,
                    manager=manager,
                    chat_db=chat_db,
                    busy_sessions=busy_sessions,
                    ui_context=ui_context,
                )
            )
            self._active_tasks[compound_key] = task
            return task

    async def _run_loop(
        self,
        message: str,
        session_id: str,
        username: str,
        session_title: str,
        compound_key: str,
        manager,
        chat_db,
        busy_sessions: set[str],
        ui_context: dict[str, Any] | None = None,
    ) -> None:
        turn_id = uuid.uuid4().hex[:12]
        turn_start_t = time.monotonic()
        turn_status = "completed"
        turn_error: str | None = None
        steps_run = 0
        try:
            settings = await self._db_call(chat_db.get_session_settings, session_id) if chat_db else {}
            model = resolve_model_id(settings.get("model"))
            thinking_level = settings.get("thinking_level") or "medium"

            system_prompt = await asyncio.to_thread(self._build_system_prompt, username, session_title)
            session_context = await asyncio.to_thread(
                self._build_session_context_note, username, session_title, ui_context
            )
            messages = await asyncio.to_thread(
                self._build_messages,
                chat_db,
                session_id,
                system_prompt,
                message,
                session_context,
            )
            await self._append_trace_async(
                username,
                session_title,
                {
                    "event": "turn_start",
                    "turn_id": turn_id,
                    "session_id": session_id,
                    "model": model,
                    "thinking_level": thinking_level,
                    "history_messages": len(messages),
                    "system_chars": len(system_prompt),
                },
                session_id,
            )
            ctx = ToolContext(
                username=username,
                session_id=session_id,
                session_title=session_title,
                manager=manager,
                chat_db=chat_db,
                compound_key=compound_key,
                project_root=self._project_root,
            )

            final_text = ""
            loop = asyncio.get_running_loop()
            turn_deadline = (
                loop.time() + self._turn_timeout_sec
                if self._turn_timeout_sec is not None
                else None
            )
            last_fail_sig: tuple[str, str] | None = None
            fail_streak = 0
            circuit_broken = False

            try:
                async with asyncio.timeout(self._turn_timeout_sec):
                    for step in range(1, MAX_AGENT_STEPS + 1):
                        if turn_deadline is not None and loop.time() >= turn_deadline:
                            raise TimeoutError("Turn wall-clock timeout exceeded")

                        steps_run = step
                        messages = self._compact_messages_for_step(messages)
                        trace_full_prompts = os.environ.get("INOCSIM_TRACE_FULL_PROMPTS") == "1"
                        overflow_retries = 0
                        while True:
                            input_snapshot = _snapshot_messages(messages) if trace_full_prompts else None
                            input_chars = sum(self._message_char_len(m) for m in messages)
                            prefix_hash = _hash_messages_prefix(messages)
                            thinking_buf = ""
                            text_buf = ""
                            tool_calls: list[dict] = []
                            finish_reason = None
                            usage = None
                            truncated_tool_calls = False
                            emitted_output = False
                            first_token_t: float | None = None
                            thinking_item_id = f"step-{step}-{uuid.uuid4().hex[:6]}"
                            llm_t0 = time.monotonic()

                            try:
                                async for evt in self._stream_fn(
                                    messages=messages,
                                    tools=TOOL_DEFINITIONS,
                                    model=model,
                                    thinking_level=thinking_level,
                                ):
                                    etype = evt.get("type")
                                    if etype == "thinking_delta":
                                        delta = evt.get("delta", "")
                                        if delta:
                                            if first_token_t is None:
                                                first_token_t = time.monotonic()
                                            emitted_output = True
                                            thinking_buf += delta
                                            if manager:
                                                await manager.send_personal_message(
                                                    {
                                                        "type": "thinking",
                                                        "text": thinking_buf,
                                                        "delta": delta,
                                                        "itemId": thinking_item_id,
                                                    },
                                                    compound_key,
                                                )
                                    elif etype == "text_delta":
                                        delta = evt.get("delta", "")
                                        if delta:
                                            if first_token_t is None:
                                                first_token_t = time.monotonic()
                                            emitted_output = True
                                            text_buf += delta
                                            if manager:
                                                await manager.send_personal_message(
                                                    {"type": "chunk", "message": delta, "replace": False},
                                                    compound_key,
                                                )
                                    elif etype == "tool_calls":
                                        tool_calls = evt.get("calls") or []
                                        if tool_calls and first_token_t is None:
                                            first_token_t = time.monotonic()
                                    elif etype == "finish":
                                        finish_reason = evt.get("finish_reason")
                                        usage = evt.get("usage")
                                        truncated_tool_calls = bool(evt.get("truncated_tool_calls"))
                                break
                            except ProviderError as prov_err:
                                if (
                                    not _is_context_length_error(prov_err)
                                    or emitted_output
                                    or overflow_retries >= MAX_CONTEXT_OVERFLOW_RETRIES
                                ):
                                    raise
                                before_chars = sum(self._message_char_len(m) for m in messages)
                                min_floor = len(system_prompt) + 4_000
                                target_budget = (
                                    max(min_floor, int(before_chars * 0.65))
                                    if before_chars > min_floor
                                    else int(before_chars * 0.65)
                                )
                                compacted = self._compact_messages_for_step(
                                    messages, max_chars=target_budget
                                )
                                after_chars = sum(self._message_char_len(m) for m in compacted)
                                if after_chars >= before_chars:
                                    raise
                                overflow_retries += 1
                                messages = compacted
                                logger.warning(
                                    "Context overflow at step %s for %s (attempt %s/%s): "
                                    "compacted %s -> %s chars; retrying",
                                    step,
                                    compound_key,
                                    overflow_retries,
                                    MAX_CONTEXT_OVERFLOW_RETRIES,
                                    before_chars,
                                    after_chars,
                                )
                                await self._append_trace_async(
                                    username,
                                    session_title,
                                    {
                                        "event": "context_overflow_retry",
                                        "turn_id": turn_id,
                                        "step": step,
                                        "attempt": overflow_retries,
                                        "before_chars": before_chars,
                                        "after_chars": after_chars,
                                        "error": str(prov_err),
                                    },
                                    session_id,
                                )
                                continue

                        llm_ms = round((time.monotonic() - llm_t0) * 1000, 2)
                        ttft_ms = (
                            round((first_token_t - llm_t0) * 1000, 2)
                            if first_token_t is not None
                            else None
                        )
                        llm_trace: dict[str, Any] = {
                            "event": "llm_step",
                            "turn_id": turn_id,
                            "step": step,
                            "llm_duration_ms": llm_ms,
                            "ttft_ms": ttft_ms,
                            "message_count": len(messages),
                            "input_chars": input_chars,
                            "prefix_hash": prefix_hash,
                            "finish_reason": finish_reason,
                            "usage": usage,
                            **_extract_cache_metrics(usage),
                            "thinking_chars": len(thinking_buf),
                            "text_chars": len(text_buf),
                            "tool_calls": tool_calls,
                        }
                        if trace_full_prompts:
                            llm_trace["input_messages"] = input_snapshot
                        await self._append_trace_async(
                            username,
                            session_title,
                            llm_trace,
                            session_id,
                        )

                        if tool_calls:
                            await self._persist_thinking_async(chat_db, session_id, thinking_buf)
                            if text_buf.strip():
                                await self._persist_thinking_async(chat_db, session_id, text_buf)

                            normalized_calls = []
                            for tc in tool_calls:
                                tc_id = tc.get("id") or f"call_{uuid.uuid4().hex[:10]}"
                                fn = tc.get("function") or {}
                                normalized_calls.append({
                                    "id": tc_id,
                                    "type": "function",
                                    "function": {
                                        "name": fn.get("name", ""),
                                        "arguments": fn.get("arguments") or "{}",
                                    },
                                })

                            assistant_msg = format_assistant_tool_message(
                                text_buf, normalized_calls, thinking_buf
                            )
                            messages.append(assistant_msg)

                            for tc in normalized_calls:
                                tc_id = tc["id"]
                                fn_name = tc["function"]["name"]
                                fn_args_raw = tc["function"]["arguments"]

                                try:
                                    preview_args = json.loads(fn_args_raw) if fn_args_raw else {}
                                    if not isinstance(preview_args, dict):
                                        preview_args = {}
                                except Exception:
                                    preview_args = {}

                                if chat_db:
                                    await self._db_call(
                                        chat_db.update_tool_message,
                                        session_id,
                                        tc_id,
                                        {
                                            "toolCallId": tc_id,
                                            "name": fn_name,
                                            "title": fn_name,
                                            "meta": preview_args,
                                            "phase": "start",
                                            "status": "running",
                                        },
                                    )
                                if manager:
                                    await manager.send_personal_message(
                                        self._tool_event_packet("start", tc_id, fn_name, args=preview_args),
                                        compound_key,
                                    )

                                tool_completed = False
                                interrupted_msg = json.dumps({"error": "Tool execution interrupted before completion."})
                                tool_t0 = time.monotonic()
                                try:
                                    result_str, parsed_args, is_error = await execute_tool(
                                        fn_name, fn_args_raw, ctx
                                    )
                                    tool_completed = True
                                finally:
                                    tool_ms = round((time.monotonic() - tool_t0) * 1000, 2)
                                    if not tool_completed:
                                        if chat_db:
                                            await self._bounded_cleanup(
                                                chat_db.update_tool_message,
                                                session_id,
                                                tc_id,
                                                {
                                                    "toolCallId": tc_id,
                                                    "name": fn_name,
                                                    "title": fn_name,
                                                    "meta": preview_args,
                                                    "phase": "result",
                                                    "status": "failed",
                                                    "isError": True,
                                                    "result": interrupted_msg,
                                                },
                                                label=f"finalize interrupted tool {tc_id}",
                                            )
                                        if manager and compound_key not in self._silent_aborts:
                                            try:
                                                await manager.send_personal_message(
                                                    self._tool_event_packet(
                                                        "result",
                                                        tc_id,
                                                        fn_name,
                                                        args=preview_args,
                                                        result=interrupted_msg,
                                                        is_error=True,
                                                    ),
                                                    compound_key,
                                                )
                                            except Exception:
                                                pass

                                if chat_db:
                                    await self._db_call(
                                        chat_db.update_tool_message,
                                        session_id,
                                        tc_id,
                                        {
                                            "toolCallId": tc_id,
                                            "name": fn_name,
                                            "title": fn_name,
                                            "meta": parsed_args,
                                            "phase": "result",
                                            "status": "failed" if is_error else "completed",
                                            "isError": is_error,
                                            "result": result_str,
                                        },
                                    )
                                if manager:
                                    await manager.send_personal_message(
                                        self._tool_event_packet(
                                            "result",
                                            tc_id,
                                            fn_name,
                                            args=parsed_args,
                                            result=result_str,
                                            is_error=is_error,
                                        ),
                                        compound_key,
                                    )

                                messages.append({
                                    "role": "tool",
                                    "tool_call_id": tc_id,
                                    "content": result_str[:MAX_OUTPUT_CHARS],
                                })

                                await self._append_trace_async(
                                    username,
                                    session_title,
                                    {
                                        "event": "tool_exec",
                                        "turn_id": turn_id,
                                        "step": step,
                                        "tool_call_id": tc_id,
                                        "name": fn_name,
                                        "args": parsed_args,
                                        "duration_ms": tool_ms,
                                        "is_error": is_error,
                                        "result_chars": len(result_str),
                                        "result_preview": result_str[:2000],
                                    },
                                    session_id,
                                )

                                if is_error:
                                    canon_args = json.dumps(parsed_args, sort_keys=True) if parsed_args else str(fn_args_raw)
                                    sig = (fn_name, canon_args)
                                    if sig == last_fail_sig:
                                        fail_streak += 1
                                    else:
                                        last_fail_sig = sig
                                        fail_streak = 1
                                    if fail_streak >= MAX_CONSECUTIVE_IDENTICAL_FAILURES:
                                        turn_status = "circuit_broken"
                                        final_text = (
                                            f"Stopped after {fail_streak} consecutive identical failures calling `{fn_name}`. "
                                            "Please review the error details above or clarify how to proceed."
                                        )
                                        if chat_db:
                                            await self._db_call(chat_db.add_message, session_id, "agent", final_text)
                                        circuit_broken = True
                                        break
                                else:
                                    last_fail_sig = None
                                    fail_streak = 0

                            if circuit_broken:
                                break
                            continue

                        # Final response (no tool calls)
                        await self._persist_thinking_async(chat_db, session_id, thinking_buf)
                        final_text = text_buf.strip()
                        if finish_reason == "length":
                            if truncated_tool_calls:
                                note = "[Response truncated: model output token limit reached while generating a tool call.]"
                            else:
                                note = "[Response truncated: model output token limit reached.]"
                            final_text = f"{final_text}\n\n{note}" if final_text else note
                        elif finish_reason == "content_filter" and not final_text:
                            final_text = "Response was stopped by the provider content filter."
                        elif finish_reason in (None, "incomplete"):
                            if not final_text:
                                raise RuntimeError("Model stream ended unexpectedly without output.")
                            if truncated_tool_calls:
                                note = "[Response incomplete: stream ended before tool call completed.]"
                                final_text = f"{final_text}\n\n{note}"

                        if final_text and chat_db:
                            await self._db_call(chat_db.add_message, session_id, "agent", final_text)
                        break
                    else:
                        turn_status = "max_steps"
                        fallback_text = (
                            "Reached the maximum tool-call step limit for this turn. "
                            "Please review the progress above or ask me to continue."
                        )
                        final_text = fallback_text
                        if turn_deadline is None or loop.time() < turn_deadline:
                            wrapup_messages = self._compact_messages_for_step([
                                *messages,
                                {"role": "user", "content": _MAX_STEPS_WRAPUP_PROMPT},
                            ])
                            trace_full_prompts = os.environ.get("INOCSIM_TRACE_FULL_PROMPTS") == "1"
                            wrapup_snapshot = _snapshot_messages(wrapup_messages) if trace_full_prompts else None
                            wrapup_input_chars = sum(self._message_char_len(m) for m in wrapup_messages)
                            wrapup_prefix_hash = _hash_messages_prefix(wrapup_messages)
                            wrapup_thinking = ""
                            wrapup_text = ""
                            wrapup_finish = None
                            wrapup_usage = None
                            wrapup_first_token_t: float | None = None
                            wrapup_item_id = f"step-wrapup-{uuid.uuid4().hex[:6]}"
                            wrapup_t0 = time.monotonic()
                            try:
                                async for evt in self._stream_fn(
                                    messages=wrapup_messages,
                                    tools=[],
                                    model=model,
                                    thinking_level=thinking_level,
                                ):
                                    etype = evt.get("type")
                                    if etype == "thinking_delta":
                                        delta = evt.get("delta", "")
                                        if delta:
                                            if wrapup_first_token_t is None:
                                                wrapup_first_token_t = time.monotonic()
                                            wrapup_thinking += delta
                                            if manager:
                                                await manager.send_personal_message(
                                                    {
                                                        "type": "thinking",
                                                        "text": wrapup_thinking,
                                                        "delta": delta,
                                                        "itemId": wrapup_item_id,
                                                    },
                                                    compound_key,
                                                )
                                    elif etype == "text_delta":
                                        delta = evt.get("delta", "")
                                        if delta:
                                            if wrapup_first_token_t is None:
                                                wrapup_first_token_t = time.monotonic()
                                            wrapup_text += delta
                                            if manager:
                                                await manager.send_personal_message(
                                                    {"type": "chunk", "message": delta, "replace": False},
                                                    compound_key,
                                                )
                                    elif etype == "tool_calls":
                                        if evt.get("calls") and wrapup_first_token_t is None:
                                            wrapup_first_token_t = time.monotonic()
                                    elif etype == "finish":
                                        wrapup_finish = evt.get("finish_reason")
                                        wrapup_usage = evt.get("usage")
                                await self._persist_thinking_async(chat_db, session_id, wrapup_thinking)
                                wrapup_ttft_ms = (
                                    round((wrapup_first_token_t - wrapup_t0) * 1000, 2)
                                    if wrapup_first_token_t is not None
                                    else None
                                )
                                wrapup_trace: dict[str, Any] = {
                                    "event": "llm_step",
                                    "turn_id": turn_id,
                                    "step": "max_steps_wrapup",
                                    "llm_duration_ms": round((time.monotonic() - wrapup_t0) * 1000, 2),
                                    "ttft_ms": wrapup_ttft_ms,
                                    "message_count": len(wrapup_messages),
                                    "input_chars": wrapup_input_chars,
                                    "prefix_hash": wrapup_prefix_hash,
                                    "finish_reason": wrapup_finish,
                                    "usage": wrapup_usage,
                                    **_extract_cache_metrics(wrapup_usage),
                                    "thinking_chars": len(wrapup_thinking),
                                    "text_chars": len(wrapup_text),
                                    "tool_calls": [],
                                }
                                if trace_full_prompts:
                                    wrapup_trace["input_messages"] = wrapup_snapshot
                                await self._append_trace_async(
                                    username,
                                    session_title,
                                    wrapup_trace,
                                    session_id,
                                )
                                cleaned_wrapup = wrapup_text.strip()
                                if cleaned_wrapup:
                                    final_text = (
                                        f"{cleaned_wrapup}\n\n"
                                        "[Reached the maximum tool-call step limit — ask me to continue if more steps are needed.]"
                                    )
                            except asyncio.CancelledError:
                                raise
                            except Exception as wrapup_err:
                                logger.warning(f"Max-steps wrap-up summary failed for {compound_key}: {wrapup_err}")
                        if chat_db:
                            await self._db_call(chat_db.add_message, session_id, "agent", final_text)
            except (TimeoutError, asyncio.TimeoutError):
                turn_status = "timeout"
                final_text = (
                    "Reached the turn execution time limit before completion. "
                    "Please review the progress above or narrow the request."
                )
                if chat_db:
                    await self._db_call(chat_db.add_message, session_id, "agent", final_text)

            # Checkpoint any BookSim C++ edits made during the turn
            try:
                git_res = await asyncio.to_thread(
                    checkpoint_commit, username, "Agent BookSim edit", session_title
                )
                if git_res.get("committed") or git_res.get("created_branch"):
                    await notify_git_status(manager, username)
            except Exception as git_err:
                logger.warning(f"Failed post-turn git checkpoint for {username}: {git_err}")

            if manager:
                done_pkt: dict[str, Any] = {"type": "done"}
                if final_text:
                    done_pkt["finalText"] = final_text
                await manager.send_personal_message(done_pkt, compound_key)

        except asyncio.CancelledError:
            turn_status = "aborted"
            logger.info(f"Agent run cancelled for {compound_key}")
            silent = compound_key in self._silent_aborts
            self._silent_aborts.discard(compound_key)
            if not silent and manager:
                await manager.send_personal_message({"type": "aborted"}, compound_key)
            raise
        except Exception as exc:
            turn_status = "error"
            turn_error = str(exc) or "Agent execution failed"
            err_msg = turn_error
            logger.exception(f"Agent run error for {compound_key}: {err_msg}")
            if chat_db:
                try:
                    await self._db_call(chat_db.add_message, session_id, "agent", f"[Error] {err_msg}")
                except Exception:
                    pass
            if manager:
                await manager.send_personal_message(
                    {"type": "error", "message": err_msg},
                    compound_key,
                )
        finally:
            await self._bounded_cleanup(
                self._append_trace,
                username,
                session_title,
                {
                    "event": "turn_end",
                    "turn_id": turn_id,
                    "session_id": session_id,
                    "status": turn_status,
                    "steps": steps_run,
                    "duration_ms": round((time.monotonic() - turn_start_t) * 1000, 2),
                    **({"error": turn_error} if turn_error else {}),
                },
                session_id,
                label="turn_end trace write",
            )
            self._silent_aborts.discard(compound_key)
            busy_sessions.discard(compound_key)
            if self._active_tasks.get(compound_key) is asyncio.current_task():
                self._active_tasks.pop(compound_key, None)
