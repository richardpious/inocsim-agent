"""Tool registry, execution dispatcher, and backwards-compatible exports for agent tools."""

import asyncio
import json
import logging
from typing import Any

from .common import (
    MAX_OUTPUT_CHARS,
    ToolContext,
    _build_safe_env,
    _sanitize_run_descriptor,
    resolve_safe_session_dir,
)
from .exec_tools import (
    MAX_MAKE_JOBS,
    _terminate_process_group,
    _tool_exec_cmd,
    _validate_exec_cmd,
    _wrap_with_rlimits,
)
from .file_tools import (
    _tool_edit_file,
    _tool_grep_search,
    _tool_list_dir,
    _tool_read_file,
    _tool_write_file,
)
from .knowledge_tools import (
    KNOWLEDGE_DOCS,
    _tool_load_knowledge,
    _tool_load_skill,
    parse_markdown_sections,
    slugify_heading,
    strip_yaml_frontmatter,
)
from .sim_tools import _tool_run_simulation, _tool_validate_config
from .ui_tools import (
    _tool_file_open,
    _tool_open_logs,
    _tool_open_trace_view,
    resolve_preview_filepath,
)
from .vcd_tools import _tool_vcd_inspect_cycles, _tool_vcd_summary, _tool_vcd_trace_flit

logger = logging.getLogger("AgentTools")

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


__all__ = [
    "KNOWLEDGE_DOCS",
    "MAX_MAKE_JOBS",
    "MAX_OUTPUT_CHARS",
    "TOOL_DEFINITIONS",
    "TOOL_SPECS",
    "ToolContext",
    "_TOOL_HANDLERS",
    "_build_safe_env",
    "_sanitize_run_descriptor",
    "_terminate_process_group",
    "_validate_exec_cmd",
    "_wrap_with_rlimits",
    "execute_tool",
    "parse_markdown_sections",
    "resolve_preview_filepath",
    "resolve_safe_session_dir",
    "slugify_heading",
    "strip_yaml_frontmatter",
]

