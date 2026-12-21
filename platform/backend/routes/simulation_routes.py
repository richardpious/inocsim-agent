from collections import OrderedDict
from fastapi import APIRouter, Body, Request
import os
import re
import shutil
import subprocess
import logging
import asyncio
from typing import Optional
from models.config_validator import validate_booksim_config_file
from paths import get_project_root, sanitize_path
from models.booksim_git import (
    build_booksim,
    checkpoint_commit,
    get_user_booksim_lock,
    notify_git_status,
    write_run_git_info,
)

logger = logging.getLogger("SimulationRoutes")
router = APIRouter()

# --- PRE-COMPILED REGEXES ---
RUN_DIR_PATTERN = re.compile(r'run_(\d+)')
CONFIG_STR_PATTERN = re.compile(r'AddStrField\s*\(\s*"([^"]+)"\s*,\s*"([^"]*)"\s*\)')
CONFIG_INT_PATTERN = re.compile(r'_int_map\s*\[\s*"([^"]+)"\s*\]\s*=\s*([^;]+);')
CONFIG_FLOAT_PATTERN = re.compile(r'_float_map\s*\[\s*"([^"]+)"\s*\]\s*=\s*([^;]+);')

STATS_TOPOLOGY_PATTERN = re.compile(r'topology\s*=\s*([^;]+);')
STATS_TRAFFIC_PATTERN = re.compile(r'traffic\s*=\s*([^;]+);')

def _get_stat_block_pattern(label):
    return re.compile(
        re.escape(label) + r' average = ([\d\.]+).*?\n'
        r'\s+minimum = ([\d\.]+).*?\n'
        r'\s+maximum = ([\d\.]+)'
    )

STATS_BLOCK_PATTERNS = {
    'packetLatency': _get_stat_block_pattern('Packet latency'),
    'networkLatency': _get_stat_block_pattern('Network latency'),
    'flitLatency': _get_stat_block_pattern('Flit latency'),
    'fragmentation': _get_stat_block_pattern('Fragmentation'),
    'injectedPacketRate': _get_stat_block_pattern('Injected packet rate'),
    'acceptedPacketRate': _get_stat_block_pattern('Accepted packet rate'),
    'injectedFlitRate': _get_stat_block_pattern('Injected flit rate'),
    'acceptedFlitRate': _get_stat_block_pattern('Accepted flit rate'),
}

STATS_SIMPLE_PATTERNS = {
    'cycles': (re.compile(r'Time taken is (\d+) cycles'), int),
    'hopsAvg': (re.compile(r'Hops average = ([\d\.]+)'), float),
    'injectedPacketSizeAvg': (re.compile(r'Injected packet size average = ([\d\.]+)'), float),
    'acceptedPacketSizeAvg': (re.compile(r'Accepted packet size average = ([\d\.]+)'), float),
    'bufferBusyStallRate': (re.compile(r'Buffer busy stall rate = ([\d\.]+)'), float),
    'bufferConflictStallRate': (re.compile(r'Buffer conflict stall rate = ([\d\.]+)'), float),
    'bufferFullStallRate': (re.compile(r'Buffer full stall rate = ([\d\.]+)'), float),
    'bufferReservedStallRate': (re.compile(r'Buffer reserved stall rate = ([\d\.]+)'), float),
    'crossbarConflictStallRate': (re.compile(r'Crossbar conflict stall rate = ([\d\.]+)'), float),
    'totalRunTime': (re.compile(r'Total run time ([\d\.]+)'), float),
}

# --- CACHES ---
MAX_CONFIG_CACHE_ENTRIES = 32
_CONFIG_PARAMS_CACHE: OrderedDict[tuple[str, float], list[dict]] = OrderedDict()


async def monitor_simulation(
    process,
    rel_run_dir,
    manager,
    log_file_path,
    log_file,
    username=None,
    active_simulations=None,
):
    try:
        await asyncio.to_thread(process.wait)

        if not log_file.closed:
            log_file.close()

        if process.returncode != 0:
            error_details = ""
            try:
                with open(log_file_path, "r", errors="ignore") as f:
                    f.seek(0, os.SEEK_END)
                    file_size = f.tell()
                    if file_size > 4096:
                        f.seek(file_size - 4096, os.SEEK_SET)
                    else:
                        f.seek(0, os.SEEK_SET)
                    error_details = f.read().strip()
            except Exception:
                pass

            error_msg = {
                "type": "simulation-error",
                "path": rel_run_dir,
                "message": f"Simulation failed with exit code {process.returncode}.",
                "details": error_details,
            }
            if username:
                await manager.send_to_user(username, error_msg)
            else:
                await manager.broadcast(error_msg)
        else:
            # Pre-generate .idx sidecar file in background so UI loading is instant
            try:
                root_dir = get_project_root()
                run_dir = os.path.join(root_dir, rel_run_dir)
                for vcd_name in ("booksim.vcd.gz", "booksim.vcd"):
                    vcd_path = os.path.join(run_dir, vcd_name)
                    if os.path.isfile(vcd_path):
                        from routes.vcd_routes import ensure_vcd_index
                        asyncio.create_task(asyncio.to_thread(ensure_vcd_index, vcd_path))
                        break
            except Exception as e:
                logger.warning(f"Error initiating background VCD indexing: {e}")

            complete_msg = {"type": "simulation-completed", "path": rel_run_dir}
            if username:
                await manager.send_to_user(username, complete_msg)
            else:
                await manager.broadcast(complete_msg)
    finally:
        if not log_file.closed:
            log_file.close()
        if active_simulations is not None:
            active_simulations.pop(rel_run_dir, None)


@router.post("/run-simulation")
async def run_simulation(request: Request, payload: dict = Body(...)):
    config_path = payload.get("config_path")
    username = payload.get("username")
    session_name = payload.get("session_name", "manual")
    
    if not config_path or not username:
        return {"error": "Missing config_path or username"}
        
    root_dir = get_project_root()
    
    # 1. Resolve source config path safely
    source_path = sanitize_path(config_path, must_exist=True)
    if not source_path or not os.path.isfile(source_path):
        return {"error": f"Invalid config file: {config_path}"}

    # 1b. Validate config before creating a run folder or spawning BookSim
    validation = await asyncio.to_thread(
        validate_booksim_config_file,
        source_path,
        username=username,
        session_name=session_name,
        project_root=root_dir,
    )
    if not validation["valid"]:
        first_err = validation["errors"][0]
        line_prefix = f"Line {first_err['line']}: " if first_err.get("line") else ""
        return {
            "error": f"Invalid config file: {line_prefix}{first_err['message']}",
            "validation": validation,
        }

    # 2. Determine base log directory
    base_log_dir = os.path.join(root_dir, "logs", username, session_name)
    os.makedirs(base_log_dir, exist_ok=True)
    
    # 3. Determine next available run folder
    max_run_num = 0
    try:
        entries = os.listdir(base_log_dir)
        for entry in entries:
            match = RUN_DIR_PATTERN.match(entry)
            if match:
                num = int(match.group(1))
                if num > max_run_num:
                    max_run_num = num
    except OSError:
        pass
        
    next_run_num = str(max_run_num + 1).zfill(2)
    run_folder_name = f"run_{next_run_num}"
    run_dir = os.path.join(base_log_dir, run_folder_name)
    os.makedirs(run_dir, exist_ok=True)
    
    # 4. Copy config file
    target_config_path = os.path.join(run_dir, "config.cfg")
    shutil.copy(source_path, target_config_path)

    # 4b. If network_file parameter exists in config, resolve, copy, and format cleanly for BookSim
    try:
        with open(target_config_path, "r", encoding="utf-8") as f:
            cfg_text = f.read()

        match = re.search(r'^\s*network_file\s*=\s*([^;\n]+);', cfg_text, re.MULTILINE)
        if match:
            raw_net_val = match.group(1).strip().strip('"').strip("'")
            if '//' in raw_net_val:
                raw_net_val = raw_net_val.split('//')[0].strip().strip('"').strip("'")

            if raw_net_val:
                source_dir = os.path.dirname(source_path)
                candidate_paths = [
                    os.path.normpath(os.path.join(root_dir, raw_net_val)),
                    os.path.normpath(os.path.join(source_dir, raw_net_val)),
                    os.path.normpath(raw_net_val)
                ]
                found_net_file = None
                for cp in candidate_paths:
                    if os.path.isfile(cp):
                        found_net_file = cp
                        break

                if found_net_file:
                    net_basename = os.path.basename(found_net_file)
                    dest_net_file = os.path.join(run_dir, net_basename)
                    shutil.copy(found_net_file, dest_net_file)

                    layout_src = f"{found_net_file}.layout.json"
                    if os.path.isfile(layout_src):
                        shutil.copy(layout_src, f"{dest_net_file}.layout.json")

                    # BookSim config parser does NOT support quotes around string parameters.
                    cfg_text = re.sub(
                        r'^\s*network_file\s*=.*$',
                        f'network_file = {net_basename};',
                        cfg_text,
                        flags=re.MULTILINE
                    )
                    with open(target_config_path, "w", encoding="utf-8") as f:
                        f.write(cfg_text)
                else:
                    logger.warning(f"Could not locate network file on disk for path: {raw_net_val}")
    except Exception as e:
        logger.warning(f"Error handling network_file for simulation: {e}")
    
    # 5. Checkpoint any BookSim edits, ensure binary exists, and spawn subprocess
    user_booksim_dir = os.path.join(root_dir, "logs", username, "booksim")
    user_booksim_binary = os.path.join(user_booksim_dir, "src", "booksim")
    manager = request.app.state.manager

    if os.path.isdir(user_booksim_dir):
        git_res = await asyncio.to_thread(
            checkpoint_commit,
            username,
            "Auto-checkpoint before simulation",
            session_name,
        )
        if git_res.get("committed") or git_res.get("created_branch"):
            await notify_git_status(manager, username)
        if not os.path.isfile(user_booksim_binary):
            build_ok, build_out = await asyncio.to_thread(build_booksim, username)
            if not build_ok:
                return {"error": f"BookSim build failed:\n{build_out[-1500:]}"}
        await asyncio.to_thread(write_run_git_info, username, run_dir)

    if os.path.isfile(user_booksim_binary):
        booksim_binary = user_booksim_binary
    else:
        booksim_binary = os.path.join(root_dir, "booksim", "src", "booksim")
    log_file_path = os.path.join(run_dir, "simulation_output.log")
    
    try:
        # Run process asynchronously and redirect output
        # Use open without with so the file stays open for the subprocess
        def _spawn_sim() -> tuple[subprocess.Popen, object]:
            with get_user_booksim_lock(username):
                lf = open(log_file_path, "w")
                p = subprocess.Popen(
                    [booksim_binary, "config.cfg"],
                    cwd=run_dir,
                    stdout=lf,
                    stderr=subprocess.STDOUT,
                )
                return p, lf

        process, log_file = await asyncio.to_thread(_spawn_sim)
        
        # Store process handle for cleanup
        rel_run_dir = os.path.relpath(run_dir, root_dir)
        request.app.state.active_simulations[rel_run_dir] = {
            "process": process,
            "log_file": log_file
        }
        
        asyncio.create_task(
            monitor_simulation(
                process,
                rel_run_dir,
                manager,
                log_file_path,
                log_file,
                username=username,
                active_simulations=request.app.state.active_simulations,
            )
        )
        
        return {"success": True, "run_directory": rel_run_dir}
    except Exception as e:
        return {"error": str(e)}

@router.get("/config-parameters")
async def get_config_parameters(username: Optional[str] = None):
    root_dir = get_project_root()
    user_config_path = os.path.join(root_dir, 'logs', username, 'booksim', 'src', 'booksim_config.cpp') if username else None
    if user_config_path and os.path.isfile(user_config_path):
        config_path = user_config_path
    else:
        config_path = os.path.join(root_dir, 'booksim', 'src', 'booksim_config.cpp')

    if not os.path.isfile(config_path):
        return {"error": "booksim_config.cpp not found"}

    cache_key = (config_path, os.path.getmtime(config_path))
    if cache_key in _CONFIG_PARAMS_CACHE:
        _CONFIG_PARAMS_CACHE.move_to_end(cache_key)
        return {"parameters": _CONFIG_PARAMS_CACHE[cache_key]}
    
    # Parameters to exclude from the UI
    excluded_params = {
        "H_INVD2", "W_INVD2", "H_DFQD1", "W_DFQD1", "H_ND2D1", "W_ND2D1",
        "H_SRAM", "W_SRAM", "Vdd", "R", "IoffSRAM", "IoffP", "IoffN",
        "Cg_pwr", "Cd_pwr", "Cgdl", "Cg", "Cd", "LAMBDA", "MetalPitch",
        "Rw", "Cw_gnd", "Cw_cpl", "wire_length"
    }
        
    try:
        with open(config_path, 'r', encoding='utf-8') as f:
            content = f.read()
            
        parameters = []
        
        # Parse AddStrField
        str_matches = CONFIG_STR_PATTERN.finditer(content)
        for match in str_matches:
            if match.group(1) not in excluded_params:
                parameters.append({
                    "name": match.group(1),
                    "defaultValue": match.group(2),
                    "type": "string"
                })
            
        # Parse _int_map
        int_matches = CONFIG_INT_PATTERN.finditer(content)
        for match in int_matches:
            if match.group(1) not in excluded_params:
                parameters.append({
                    "name": match.group(1),
                    "defaultValue": match.group(2).strip(),
                    "type": "integer"
                })
                
        # Parse _float_map
        float_matches = CONFIG_FLOAT_PATTERN.finditer(content)
        for match in float_matches:
            if match.group(1) not in excluded_params:
                parameters.append({
                    "name": match.group(1),
                    "defaultValue": match.group(2).strip(),
                    "type": "float"
                })
            
        # Merge duplicates
        merged_params = {}
        for p in parameters:
            name = p["name"]
            if name in merged_params:
                existing = merged_params[name]
                if p["type"] not in existing["type"]:
                    existing["type"] = f"{existing['type']} | {p['type']}"
                if existing["defaultValue"] == "" and p["defaultValue"] != "":
                    existing["defaultValue"] = p["defaultValue"]
                elif existing["defaultValue"] == '""' and p["defaultValue"] != '""':
                    existing["defaultValue"] = p["defaultValue"]
            else:
                merged_params[name] = p
                
        final_parameters = list(merged_params.values())
        final_parameters.sort(key=lambda x: x['name'])
            
        while len(_CONFIG_PARAMS_CACHE) >= MAX_CONFIG_CACHE_ENTRIES:
            _CONFIG_PARAMS_CACHE.popitem(last=False)
        _CONFIG_PARAMS_CACHE[cache_key] = final_parameters
        return {"parameters": final_parameters}
    except Exception as e:
        return {"error": str(e)}

@router.get("/run-stats")
async def get_run_stats(path: str):
    root_dir = get_project_root()
    
    # Normalize and resolve path safely
    target_path = sanitize_path(path, must_exist=True)
    if not target_path:
        return {"error": "Access denied"}
        
    if not os.path.isdir(target_path):
        # If passed a file directly, get its parent directory
        if os.path.isfile(target_path):
            target_path = os.path.dirname(target_path)
        else:
            return {"error": "Directory not found"}
            
    try:
        items = os.listdir(target_path)
        log_files = [f for f in items if f.endswith('.log')]
        
        if not log_files:
            return {"stats": None, "message": "No .log file found in run directory"}
            
        # Prefer simulation_output.log
        selected_log = "simulation_output.log" if "simulation_output.log" in log_files else log_files[0]
        log_path = os.path.join(target_path, selected_log)
        
        file_size = os.path.getsize(log_path)
        header_text = ""
        tail_text = ""
        
        with open(log_path, 'r', encoding='utf-8', errors='ignore') as f:
            # Read first 8KB for header configs
            header_text = f.read(8192)
            
            # Seek tail for end statistics
            if file_size > 131072:
                f.seek(file_size - 131072)
            else:
                f.seek(0)
            tail_text = f.read()
            
        full_text = header_text + "\n" + tail_text
        stats = {}
        
        # Parse all stat blocks with avg/min/max
        for key_prefix, pattern in STATS_BLOCK_PATTERNS.items():
            m = pattern.search(tail_text)
            if m:
                stats[key_prefix + 'Avg'] = float(m.group(1))
                stats[key_prefix + 'Min'] = float(m.group(2))
                stats[key_prefix + 'Max'] = float(m.group(3))
        
        # Parse simple single-value stats
        for key, (pattern, cast) in STATS_SIMPLE_PATTERNS.items():
            m = pattern.search(tail_text)
            if m:
                stats[key] = cast(m.group(1))
            
        # Parse header config parameters if present
        top_match = STATS_TOPOLOGY_PATTERN.search(full_text)
        if top_match:
            stats['topology'] = top_match.group(1).strip()
            
        traffic_match = STATS_TRAFFIC_PATTERN.search(full_text)
        if traffic_match:
            stats['traffic'] = traffic_match.group(1).strip()

        return {
            "stats": stats if stats else None,
            "logFile": selected_log
        }
    except Exception as e:
        return {"error": str(e)}

