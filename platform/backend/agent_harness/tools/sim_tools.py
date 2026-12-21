"""BookSim config validation and managed simulation execution tools."""

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import shutil
import threading
from typing import Any

from models.booksim_git import checkpoint_commit, get_user_booksim_lock, notify_git_status
from models.config_validator import validate_booksim_config_file

from . import exec_tools
from .common import (
    ToolContext,
    _build_safe_env,
    _err,
    _has_parent_traversal,
    _is_within,
    _normalize_raw_path,
    _sanitize_run_descriptor,
)
from .vcd_tools import _find_vcd_in_dir

logger = logging.getLogger("AgentTools")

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


async def _tool_run_simulation(args: dict, ctx: ToolContext) -> str:
    raw_config = str(args.get("config_filepath", "")).strip()
    run_descriptor = _sanitize_run_descriptor(str(args.get("run_descriptor", "run")))
    if not raw_config:
        return _err("Missing required parameter: config_filepath", include_success=True)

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
        return _err(
            f"Config file not found for '{raw_config}'. Create it under configs/<name>.cfg first.",
            include_success=True,
        )
    if validation and not validation["valid"]:
        return _err(
            f"Config validation failed for '{raw_config}'. Fix the errors below before running.",
            include_success=True,
            indent=2,
            validation=validation,
        )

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
        return _err(f"BookSim binary not found at {booksim_binary}", include_success=True)

    log_path = os.path.join(run_dir, "simulation_output.log")
    sim_argv = exec_tools._wrap_with_rlimits(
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
            exec_tools._terminate_process_group(proc)
            await proc.wait()
            return _err("Simulation timed out after 300s", include_success=True)
        except asyncio.CancelledError:
            exec_tools._terminate_process_group(proc)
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
        return _err(
            f"BookSim failed with exit code {proc.returncode}.",
            include_success=True,
            indent=2,
            run_directory=rel_run_dir,
            log_file=rel_log,
            log_snippet=snippet,
        )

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

