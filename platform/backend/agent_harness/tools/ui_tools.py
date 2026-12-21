"""Frontend UI navigation tools: file preview, Logs viewer, and trace viewers."""

import asyncio
import fnmatch
import json
import os
from pathlib import Path
from typing import Any

from .common import (
    ToolContext,
    _err,
    _has_parent_traversal,
    _is_within,
    _list_session_run_folders,
    _normalize_raw_path,
    resolve_safe_session_dir,
)
from .vcd_tools import _resolve_vcd_path

_MAX_WAVEFORM_SIGNALS_ADD = 50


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
    return [s.strip() for s in items if s.strip()], None


def _resolve_waveform_signal_names(
    all_signals: list[dict[str, Any]],
    patterns: list[str],
    *,
    cap: int | None = None,
) -> tuple[list[str], list[str]]:
    """Resolve exact names, glob patterns, or substrings against waveform metadata signals."""
    matched: list[str] = []
    seen: set[str] = set()
    unmatched: list[str] = []
    for pat in patterns:
        pat_l = pat.lower()
        is_glob = ("*" in pat) or ("?" in pat)
        hits = [
            name
            for sig in all_signals
            if (name := str(sig.get("name") or ""))
            and (fnmatch.fnmatch(name.lower(), pat_l) if is_glob else (name.lower() == pat_l or pat_l in name.lower()))
        ]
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


async def _tool_file_open(args: dict, ctx: ToolContext) -> str:
    raw_filepath = str(args.get("filepath", "")).strip()
    if not raw_filepath:
        return _err("Missing required parameter: filepath")

    host_filepath = resolve_preview_filepath(
        raw_filepath, ctx.username, ctx.session_title, ctx.project_root
    )
    if not host_filepath:
        return _err(f"Preview access denied for path: {raw_filepath}", include_success=True)
    if ctx.manager:
        await ctx.manager.send_personal_message(
            {"type": "file-preview", "data": host_filepath},
            ctx.compound_key,
        )
    return json.dumps({"action": "preview_requested", "filepath": host_filepath})


async def _tool_open_logs(args: dict, ctx: ToolContext) -> str:
    raw_folder = str(args.get("run_folder") or "").strip()
    safe_folder: str | None = None
    if raw_folder:
        if "/" in raw_folder or "\\" in raw_folder or ".." in Path(raw_folder).parts:
            return _err(
                f"Invalid run_folder name: '{raw_folder}'. Pass the folder name only (e.g. 'run_01_mesh').",
                include_success=True,
            )
        target = os.path.join(ctx.session_dir, raw_folder)
        if not _is_within(target, ctx.session_dir) or not os.path.isdir(target):
            return _err(
                f"Run folder '{raw_folder}' not found in the current session.",
                include_success=True,
                available_runs=_list_session_run_folders(ctx.session_dir),
            )
        safe_folder = raw_folder

    tab = f"logs-viewer:{ctx.username}/{ctx.session_title}"
    if ctx.manager:
        await ctx.manager.send_personal_message(
            {"type": "open-logs", "tab": tab, "run_folder": safe_folder},
            ctx.compound_key,
        )
    return json.dumps({"success": True, "action": "logs_opened", "run_folder": safe_folder})


async def _tool_open_trace_view(args: dict, ctx: ToolContext) -> str:
    raw_target = str(args.get("run_folder") or args.get("path") or "").strip()
    view = str(args.get("view") or "").strip().lower()
    if view not in {"replay", "waveform"}:
        return _err(
            "Parameter 'view' must be either 'replay' (Network Visualizer) or 'waveform' (Waveform View).",
            include_success=True,
        )
    if not raw_target:
        return _err(
            "Missing required parameter: run_folder (e.g. 'run_01_mesh' or a .vcd/.vcd.gz path).",
            include_success=True,
        )

    cycle, err = _parse_optional_nonneg_int(args, "cycle")
    if not err:
        router, err = _parse_optional_nonneg_int(args, "router")
    if not err:
        flit, err = _parse_optional_nonneg_int(args, "flit")
    if err:
        return _err(err, include_success=True)

    zoom = bool(args.get("zoom", False))
    if zoom and view != "replay":
        return _err("Parameter 'zoom' is only supported when view='replay'.", include_success=True)
    if zoom and router is None and flit is None:
        return _err("Parameter 'zoom' requires 'router' (or 'flit') to zoom into.", include_success=True)

    add_patterns, err = _normalize_signal_list(args.get("add_signals"), "add_signals")
    if not err:
        remove_patterns, err = _normalize_signal_list(args.get("remove_signals"), "remove_signals")
    if err:
        return _err(err, include_success=True)
    if (add_patterns or remove_patterns) and view != "waveform":
        return _err(
            "Parameters 'add_signals' and 'remove_signals' are only supported when view='waveform'.",
            include_success=True,
        )

    abs_vcd = _resolve_vcd_path(raw_target, ctx)
    if not abs_vcd:
        return _err(
            f"No VCD trace (.vcd/.vcd.gz) found for '{raw_target}'.",
            include_success=True,
            available_runs=_list_session_run_folders(ctx.session_dir),
        )

    resolved_add: list[str] = []
    resolved_remove: list[str] = []
    unmatched_add: list[str] = []
    clear_all_signals = "*" in remove_patterns
    if add_patterns or (remove_patterns and not clear_all_signals):
        from routes.vcd_routes import _get_index

        all_signals = await asyncio.to_thread(
            lambda: list(_get_index(abs_vcd).get_waveform_meta().get("signals") or [])
        )
        if add_patterns:
            resolved_add, unmatched_add = _resolve_waveform_signal_names(
                all_signals, add_patterns, cap=_MAX_WAVEFORM_SIGNALS_ADD
            )
            if not resolved_add and not remove_patterns and unmatched_add:
                sample = [str(s.get("name") or "") for s in all_signals[:12] if s.get("name")]
                return _err(
                    f"No signals matched: {', '.join(unmatched_add)}",
                    include_success=True,
                    sample_signals=sample,
                )
        if remove_patterns and not clear_all_signals:
            resolved_remove, _ = _resolve_waveform_signal_names(all_signals, remove_patterns)

    send_remove = ["*"] if clear_all_signals else resolved_remove
    rel_vcd = os.path.relpath(abs_vcd, ctx.project_root).replace(os.sep, "/")
    tab_path = f"waveform:{rel_vcd}" if view == "waveform" else rel_vcd
    has_nav = any(v is not None for v in (cycle, router, flit)) or zoom or bool(resolved_add) or bool(send_remove)
    if ctx.manager:
        await ctx.manager.send_personal_message({"type": "file-preview", "data": tab_path}, ctx.compound_key)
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
    for k, v in (
        ("cycle", cycle),
        ("router", router),
        ("flit", flit),
        ("zoom", True if zoom else None),
        ("added_signals", resolved_add or None),
        ("unmatched_signals", unmatched_add or None),
        ("removed_signals", send_remove or None),
    ):
        if v is not None:
            payload[k] = v
    return json.dumps(payload)

