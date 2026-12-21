"""On-demand skill and sectioned knowledge reference loaders."""

import asyncio
import json
import os
import re
from typing import Any

from .common import ToolContext, _err, _is_within, _truncate_text

KNOWLEDGE_DOCS: dict[str, str] = {
    "booksim": "BOOKSIM_KNOWLEDGE.md",
    "platform": "PLATFORM_KNOWLEDGE.md",
}
_MAX_KNOWLEDGE_QUERY_CHARS = 12_000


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


def _match_section(sections: list[dict[str, Any]], raw_section: str) -> dict[str, Any] | None:
    sec_lower = raw_section.lower()
    sec_slug = slugify_heading(raw_section)
    return (
        next((s for s in sections if s["slug"] == sec_slug or s["slug"] == sec_lower), None)
        or next((s for s in sections if s["title"].lower() == sec_lower), None)
        or next(
            (s for s in sections if sec_lower in s["slug"] or sec_lower in s["title"].lower()),
            None,
        )
    )


def _search_sections(
    doc: str, sections: list[dict[str, Any]], raw_query: str, ctx: ToolContext
) -> str:
    terms = re.findall(r"[a-z0-9_]+", raw_query.lower())
    q_lower = raw_query.lower()
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for idx, sec in enumerate(sections):
        title_l = f"{sec['slug']} {sec['title'].lower()}"
        body_l = sec["content"].lower()
        score = (10 if q_lower and q_lower in title_l else 0) + (3 if q_lower and q_lower in body_l else 0)
        for term in terms:
            if term in title_l:
                score += 5
            body_hits = body_l.count(term)
            if body_hits:
                score += min(body_hits, 4)
        if score > 0:
            scored.append((score, -idx, sec))

    if not scored:
        return _err(
            f"No sections in '{doc}' matched query '{raw_query}'.",
            include_success=True,
            available_sections=[s["slug"] for s in sections],
        )

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    all_matched = [sec["slug"] for _, _, sec in scored]
    chunks: list[str] = []
    returned_slugs: list[str] = []
    used_chars = 0
    for _, _, sec in scored[:3]:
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


async def _tool_load_knowledge(args: dict, ctx: ToolContext) -> str:
    doc = str(args.get("doc", "")).strip().lower()
    if doc not in KNOWLEDGE_DOCS:
        return _err(
            f"Unknown knowledge doc '{doc}'." if doc else "Missing required parameter: doc",
            include_success=True,
            available_docs=sorted(KNOWLEDGE_DOCS),
        )

    doc_path = _resolve_knowledge_path(doc, ctx)
    if not doc_path:
        return _err(
            f"Knowledge doc '{doc}' file not found.",
            include_success=True,
            available_docs=sorted(KNOWLEDGE_DOCS),
        )

    def _read() -> str:
        with open(doc_path, "r", encoding="utf-8") as f:
            return f.read()

    sections = parse_markdown_sections(await asyncio.to_thread(_read))

    raw_section = str(args.get("section") or "").strip()
    if raw_section:
        matched = _match_section(sections, raw_section)
        if not matched:
            return _err(
                f"Section '{raw_section}' not found in '{doc}'.",
                include_success=True,
                available_sections=[s["slug"] for s in sections],
            )
        ctx.loaded_knowledge.add(f"{doc}:{matched['slug']}")
        return _truncate_text(
            matched["content"],
            hint=f"Section '{matched['slug']}' truncated to fit context limit.",
        )

    raw_query = str(args.get("query") or "").strip()
    if raw_query:
        return _search_sections(doc, sections, raw_query, ctx)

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
        return _err("Missing required parameter: name")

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
        return _truncate_text(
            strip_yaml_frontmatter(content),
            hint="Skill document truncated to fit context limit.",
        )
    return _err(f"Skill '{name}' not found.")

