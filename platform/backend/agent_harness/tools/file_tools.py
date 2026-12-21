"""Workspace file read, write, edit, directory listing, and search tools."""

import asyncio
import json
import os

from models.booksim_git import checkpoint_commit, notify_git_status, suppress_watcher
from models.search_engine import SearchEngine

from .common import (
    MAX_OUTPUT_CHARS,
    ToolContext,
    _err,
    _is_within,
    _json_result,
    _resolve_path,
    _resolve_write_target,
    _truncate_text,
)


async def _maybe_checkpoint_booksim(target_path: str, ctx: ToolContext, message: str) -> None:
    if not _is_within(target_path, ctx.user_booksim_dir):
        return
    git_res = await asyncio.to_thread(
        checkpoint_commit, ctx.username, message, ctx.session_title
    )
    if git_res.get("committed") or git_res.get("created_branch"):
        await notify_git_status(ctx.manager, ctx.username)


async def _tool_read_file(args: dict, ctx: ToolContext) -> str:
    path = str(args.get("path", "")).strip()
    if not path:
        return _err("Missing required parameter: path")
    if path.endswith((".vcd", ".vcd.gz")):
        return _err("Do not read .vcd/.vcd.gz files directly. Use vcd_summary, vcd_inspect_cycles, or vcd_trace_flit.")

    target = _resolve_path(path, ctx, for_write=False)
    if not target or not os.path.isfile(target):
        return _err(f"File not found: {path}")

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
        return _err("Missing required parameters: path and content")

    target, err_resp = _resolve_write_target(path, ctx)
    if err_resp or not target:
        return err_resp or _err(f"Write access denied for path: {path}", include_success=True)

    if _is_within(target, ctx.user_booksim_dir):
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
        return _err("Missing required parameters: path, old_text, new_text")

    target, err_resp = _resolve_write_target(path, ctx)
    if err_resp or not target:
        return err_resp or _err(f"Write access denied for path: {path}", include_success=True)
    if not os.path.isfile(target):
        return _err(f"Editable file not found: {path}", include_success=True)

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
        return _err(msg, include_success=True)
    await _maybe_checkpoint_booksim(target, ctx, f"Edit {os.path.basename(target)}")
    return json.dumps({"success": True, "path": os.path.relpath(target, ctx.project_root)})


async def _tool_list_dir(args: dict, ctx: ToolContext) -> str:
    path = str(args.get("path", ".")).strip() or "."
    target = _resolve_path(path, ctx, for_write=False)
    if not target or not os.path.isdir(target):
        return _err(f"Directory not found: {path}")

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
        return _err("Missing required parameter: query")

    raw_path = str(args.get("path", "")).strip()
    if raw_path:
        search_target = _resolve_path(raw_path, ctx, for_write=False)
        if not search_target:
            return _err(f"Path not accessible: {raw_path}")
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

