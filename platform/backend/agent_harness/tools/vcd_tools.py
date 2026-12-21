"""VCD trace discovery, summary, cycle inspection, and flit-tracing tools."""

import asyncio
import os
from typing import Any

from .common import ToolContext, _err, _json_result, _resolve_path

_VCD_SKILL_HINT = (
    "Tip: call load_skill('vcd-analysis') for VCD event semantics and stall-debugging workflow."
)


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


def _get_vcd_target(args: dict, ctx: ToolContext) -> tuple[str | None, str | None]:
    raw_path = str(args.get("path", "")).strip()
    abs_vcd = _resolve_vcd_path(raw_path, ctx)
    if not abs_vcd:
        return None, _err(f"VCD trace not found for '{raw_path}'.", include_success=True)
    return abs_vcd, None


def _maybe_attach_vcd_hint(data: dict[str, Any], ctx: ToolContext) -> None:
    if "vcd-analysis" not in ctx.loaded_skills and not ctx.vcd_hint_shown:
        ctx.vcd_hint_shown = True
        data["hint"] = _VCD_SKILL_HINT


async def _tool_vcd_summary(args: dict, ctx: ToolContext) -> str:
    abs_vcd, err_resp = _get_vcd_target(args, ctx)
    if err_resp or not abs_vcd:
        return err_resp or _err("VCD trace not found.", include_success=True)
    top_n = max(1, min(50, int(args.get("top_n") or 15)))
    from routes.vcd_routes import _get_index

    def _run() -> dict:
        idx = _get_index(abs_vcd)
        return {"file": os.path.relpath(abs_vcd, ctx.project_root), **idx.get_summary(top_n=top_n)}

    data = await asyncio.to_thread(_run)
    return _json_result(data)


async def _tool_vcd_inspect_cycles(args: dict, ctx: ToolContext) -> str:
    abs_vcd, err_resp = _get_vcd_target(args, ctx)
    if err_resp or not abs_vcd:
        return err_resp or _err("VCD trace not found.", include_success=True)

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
    _maybe_attach_vcd_hint(data, ctx)
    return _json_result(
        data,
        "Narrow start/end (10-25 cycles) or pass router, flit, types, or stalls_only=true.",
    )


async def _tool_vcd_trace_flit(args: dict, ctx: ToolContext) -> str:
    abs_vcd, err_resp = _get_vcd_target(args, ctx)
    if err_resp or not abs_vcd:
        return err_resp or _err("VCD trace not found.", include_success=True)
    flit = args.get("flit")
    pkt = args.get("pkt")
    if flit is None and pkt is None:
        return _err("Provide either 'flit' or 'pkt' to trace.", include_success=True)
    max_cycles = max(1, min(500, int(args.get("max_cycles") or 200)))
    from routes.vcd_routes import _get_index

    def _run() -> dict:
        idx = _get_index(abs_vcd)
        trace = idx.get_flit_trace(flit=flit, pkt=pkt, max_cycles=max_cycles)
        return {"file": os.path.relpath(abs_vcd, ctx.project_root), **trace}

    data = await asyncio.to_thread(_run)
    _maybe_attach_vcd_hint(data, ctx)
    return _json_result(data)

