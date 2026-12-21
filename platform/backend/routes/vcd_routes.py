"""
VCD (Value Change Dump) parser routes for the Network Topology Visualizer.

Provides endpoints:
  GET    /api/vcd/meta       — lightweight header parse + cycle index
  GET    /api/vcd/cycles     — paginated cycle-range event data
  GET    /api/vcd/flit-route — router path taken by a specific flit
  DELETE /api/vcd/cache      — evict a cached VCD index
"""
import bisect
import io
import json
import math
import os
import pickle
import re
import threading
import time
from typing import Dict, List, Optional, Tuple

from fastapi import APIRouter, Query, Response
import indexed_gzip

try:
    import orjson

    def _dumps_bytes(data: dict) -> bytes:
        return orjson.dumps(data, option=orjson.OPT_NON_STR_KEYS)
except ImportError:
    def _dumps_bytes(data: dict) -> bytes:
        return json.dumps(data).encode("utf-8")

from paths import sanitize_path

# Pre-compiled regex patterns for topology derivation
NODE_PATTERN = re.compile(r'node_(\d+)\.')
ROUTER_PORT_PATTERN = re.compile(r'router_(\d+)\.(in|link)_(\d+)\.')
ROUTER_VC_PATTERN = re.compile(r'router_(\d+)\.in_(\d+)\.vc_(\d+)\.')

INDEX_CACHE_VERSION = 8  # Bump if VCDIndex schema changes

STALL_CODE_LABELS = {
    2: "busy",
    3: "conflict",
    4: "full",
    5: "reserved",
    6: "misspec",
}

ALL_EVENT_TYPES = frozenset({
    "links", "router_in", "vc_occ", "gen", "vc_state",
    "pipeline", "xbar", "credits", "inject", "eject", "exp_in", "exp_out",
})

router = APIRouter(prefix="/api/vcd", tags=["vcd"])

# ---------------------------------------------------------------------------
# In-memory LRU cache + per-file build locks
# ---------------------------------------------------------------------------
_vcd_cache: Dict[str, Tuple[float, "VCDIndex"]] = {}
_cache_lock = threading.Lock()
_file_locks: Dict[str, threading.Lock] = {}
MAX_CACHE_ENTRIES = 3
MAX_WAVE_SIG_CACHE = 128
MAX_CACHED_TRANSITIONS_PER_SIG = 200_000


def _decode_state_val(raw_val) -> Optional[int]:
    """Convert a lazy bytes binary string (e.g. b'1010') or int into an int."""
    if raw_val is None or isinstance(raw_val, int):
        return raw_val
    try:
        return int(raw_val, 2) if raw_val != b'0' else 0
    except ValueError:
        return None


def _encode_wave_val(raw_val) -> Optional[str]:
    """Encode raw VCD state (int or bytes) into a self-describing waveform string."""
    if raw_val is None:
        return None
    if isinstance(raw_val, int):
        return "1" if raw_val else "0"
    if isinstance(raw_val, bytes):
        text = raw_val.decode("ascii", errors="replace")
        if not text:
            return None
        if text in ("0", "1", "x", "X", "z", "Z"):
            return text.lower()
        if text[0] in ("r", "R", "s", "S", "b", "B"):
            return text[0].lower() + text[1:]
        return "b" + text
    return str(raw_val)


def _snapshot_wave_val(sid: bytes, snap_dict: Dict[bytes, Optional[int]], non_int_snap: Dict[bytes, str]) -> Optional[str]:
    """Reconstruct a signal's self-describing waveform value from a snapshot."""
    if sid in non_int_snap:
        return non_int_snap[sid]
    val = snap_dict.get(sid)
    if val is None:
        return None
    if val == 0:
        return "0"
    if val == 1:
        return "1"
    return "b" + bin(val)[2:]


class VCDIndex:
    """
    Lightweight index built from a VCD file.
    """

    def _open_file(self):
        if self.filepath.endswith('.gz'):
            gz = indexed_gzip.IndexedGzipFile(self.filepath, spacing=262144)
            if self._gz_index_bytes:
                try:
                    gz.import_index(fileobj=io.BytesIO(self._gz_index_bytes))
                except Exception:
                    self._gz_index_bytes = None
            return gz
        return open(self.filepath, 'rb')


    def close(self):
        with self._lock:
            if self._file_handle is not None:
                try:
                    self._file_handle.close()
                except Exception:
                    pass
                self._file_handle = None

    def __del__(self):
        self.close()

    def _read_chunk(self, start_offset: int, end_offset: Optional[int]) -> bytes:
        with self._lock:
            if self._file_handle is None or getattr(self._file_handle, 'closed', False):
                self._file_handle = self._open_file()
            self._file_handle.seek(start_offset)
            if end_offset is not None:
                return self._file_handle.read(end_offset - start_offset)
            return self._file_handle.read()

    def __init__(self, filepath: str):
        self.filepath = filepath
        self._lock = threading.Lock()
        self._file_handle = None
        self._gz_index_bytes: Optional[bytes] = None
        self._wave_cache_lock = threading.Lock()
        self._wave_sig_cache: Dict[bytes, Tuple[List[int], List[str]]] = {}
        self._wave_req_seq = 0
        self._sid_bit_mask: Dict[bytes, int] = {}
        self.block_change_masks: List[int] = []

        self.signal_map: Dict[bytes, str] = {}
        self.signal_name_to_id: Dict[str, bytes] = {}
        self.timescale: str = "1ns"
        self.vcd_date: str = ""
        self.vcd_version: str = ""
        self.waveform_signals: List[Dict] = []

        self.byte_offsets: List[Tuple[int, int]] = []
        self.cycle_numbers: List[int] = []
        self.activity: List[int] = []
        self.header_end_offset: int = 0

        self.routers = 0
        self.nodes = 0
        self.ports = 0
        self.vcs = 0
        self.k = 0
        self.start_cycle = 0
        self.end_cycle = 0
        self.total_cycles = 0

        self.snapshot_cycles: List[int] = []
        self.snapshots: List[Tuple[int, int, Dict[bytes, Optional[int]]]] = []
        self.non_int_snapshots: List[Dict[bytes, str]] = []
        self.time_tick_displays: List[Dict[str, object]] = []
        self.flit_routes: Dict[int, List[int]] = {}
        self.flit_timed_routes: Dict[int, List[Tuple[int, int]]] = {}
        self.flit_router_timeline: Dict[int, List[Dict[str, Optional[int]]]] = {}
        self.flit_inject_info: Dict[int, Tuple[int, int]] = {}
        self.flit_eject_info: Dict[int, Tuple[int, int]] = {}
        self.pkt_to_flits: Dict[int, List[int]] = {}
        self.stall_summary: Dict[int, Dict[str, int]] = {}
        self.peak_vc_occ: Dict[Tuple[int, int], int] = {}
        self.link_utilization: Dict[Tuple[int, int], int] = {}
        self.traffic_counts: Dict[str, int] = {"generated": 0, "injected": 0, "ejected": 0}

        self.topology_type = "mesh"
        self.network_file: Optional[str] = None
        self.traffic_pattern = "uniform"
        self.vc_buf_size = 8
        self.anynet_router_map: Dict[int, Dict[int, int]] = {}

        self._flat_inject = []
        self._flat_eject = []
        self._flat_gen = []
        self._flat_node_link = []
        self._flat_r_in = []
        self._flat_r_link = []
        self._flat_occ = []
        self._flat_vc_state = []
        self._flat_pipe = []
        self._flat_credits = []
        self._flat_exp_in = []
        self._flat_exp_out = []

        # Try loading pre-built index from disk sidecar (.idx) first
        if not self._load_disk_cache():
            self._parse()
            self._save_disk_cache()

    def _idx_filepath(self) -> str:
        return f"{self.filepath}.idx"

    def _build_sid_bit_mask(self) -> None:
        """Build deterministic signal-ID -> 1-bit mask table for 250-cycle change bitmaps."""
        self._sid_bit_mask = {sid: (1 << i) for i, sid in enumerate(self.signal_map)}

    def _load_disk_cache(self) -> bool:
        """Load cached index from disk if it exists and matches VCD mtime."""
        idx_path = self._idx_filepath()
        if not os.path.isfile(idx_path):
            return False
        try:
            vcd_mtime = os.path.getmtime(self.filepath)
            with open(idx_path, "rb") as f:
                data = pickle.load(f)
            if data.get("version") != INDEX_CACHE_VERSION or data.get("mtime") != vcd_mtime:
                return False

            self.signal_map = data["signal_map"]
            self.signal_name_to_id = data["signal_name_to_id"]
            self.timescale = data.get("timescale", "1ns")
            self.vcd_date = data.get("vcd_date", "")
            self.vcd_version = data.get("vcd_version", "")
            self.waveform_signals = data.get("waveform_signals", [])
            self.block_change_masks = data.get("block_change_masks", [])
            self.byte_offsets = data["byte_offsets"]
            self.cycle_numbers = data["cycle_numbers"]
            self.activity = data["activity"]
            self.header_end_offset = data["header_end_offset"]
            self.start_cycle = data["start_cycle"]
            self.end_cycle = data["end_cycle"]
            self.total_cycles = data["total_cycles"]
            self.snapshot_cycles = data["snapshot_cycles"]
            self.snapshots = data["snapshots"]
            self.non_int_snapshots = data.get("non_int_snapshots", [{} for _ in self.snapshots])
            self.time_tick_displays = data["time_tick_displays"]
            self.flit_routes = data["flit_routes"]
            self.flit_timed_routes = data.get("flit_timed_routes", {})
            self.flit_router_timeline = data.get("flit_router_timeline", {})
            self.flit_inject_info = data.get("flit_inject_info", {})
            self.flit_eject_info = data.get("flit_eject_info", {})
            self.pkt_to_flits = data.get("pkt_to_flits", {})
            self.stall_summary = data.get("stall_summary", {})
            self.peak_vc_occ = data.get("peak_vc_occ", {})
            self.link_utilization = data.get("link_utilization", {})
            self.traffic_counts = data.get("traffic_counts", {"generated": 0, "injected": 0, "ejected": 0})
            self._gz_index_bytes = data.get("gz_index_bytes")

            # Verify gzip index consistency with the physical file
            if self.filepath.endswith('.gz') and self._gz_index_bytes:
                gz = indexed_gzip.IndexedGzipFile(self.filepath, spacing=262144)
                try:
                    gz.import_index(fileobj=io.BytesIO(self._gz_index_bytes))
                finally:
                    gz.close()

            self._build_sid_bit_mask()
            self._derive_topology()
            self._pre_resolve_signals()
            return True
        except Exception:
            self._gz_index_bytes = None
            return False

    def _save_disk_cache(self):
        """Persist parsed VCD index to a lightweight sidecar .idx file."""
        idx_path = self._idx_filepath()
        try:
            vcd_mtime = os.path.getmtime(self.filepath)
            data = {
                "version": INDEX_CACHE_VERSION,
                "mtime": vcd_mtime,
                "signal_map": self.signal_map,
                "signal_name_to_id": self.signal_name_to_id,
                "timescale": self.timescale,
                "vcd_date": self.vcd_date,
                "vcd_version": self.vcd_version,
                "waveform_signals": self.waveform_signals,
                "block_change_masks": self.block_change_masks,
                "byte_offsets": self.byte_offsets,
                "cycle_numbers": self.cycle_numbers,
                "activity": self.activity,
                "header_end_offset": self.header_end_offset,
                "start_cycle": self.start_cycle,
                "end_cycle": self.end_cycle,
                "total_cycles": self.total_cycles,
                "snapshot_cycles": self.snapshot_cycles,
                "snapshots": self.snapshots,
                "non_int_snapshots": self.non_int_snapshots,
                "time_tick_displays": self.time_tick_displays,
                "flit_routes": self.flit_routes,
                "flit_timed_routes": self.flit_timed_routes,
                "flit_router_timeline": self.flit_router_timeline,
                "flit_inject_info": self.flit_inject_info,
                "flit_eject_info": self.flit_eject_info,
                "pkt_to_flits": self.pkt_to_flits,
                "stall_summary": self.stall_summary,
                "peak_vc_occ": self.peak_vc_occ,
                "link_utilization": self.link_utilization,
                "traffic_counts": self.traffic_counts,
                "gz_index_bytes": self._gz_index_bytes,
            }
            tmp_path = f"{idx_path}.tmp.{os.getpid()}"
            with open(tmp_path, "wb") as f:
                pickle.dump(data, f, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp_path, idx_path)
        except Exception:
            pass

    def _parse(self):
        """Parse VCD header and scan body using 8MB chunked reads + lazy int conversion."""
        f = self._open_file()
        self._file_handle = f

        try:
            offset = 0

            # Phase 1: Parse header ($date, $version, $timescale, $scope/$upscope, $var, $enddefinitions)
            scope_stack: List[str] = []
            directive_tokens: List[bytes] = []
            end_definitions = False

            while True:
                raw_line = f.readline()
                if not raw_line:
                    break
                offset += len(raw_line)
                tokens = raw_line.strip().split()
                for tok in tokens:
                    if tok == b'$end':
                        if directive_tokens:
                            cmd = directive_tokens[0]
                            args = directive_tokens[1:]
                            if cmd == b'$enddefinitions':
                                end_definitions = True
                                directive_tokens.clear()
                                break
                            elif cmd == b'$timescale' and args:
                                self.timescale = " ".join(a.decode('ascii', errors='ignore') for a in args)
                            elif cmd == b'$date' and args:
                                self.vcd_date = " ".join(a.decode('ascii', errors='ignore') for a in args)
                            elif cmd == b'$version' and args:
                                self.vcd_version = " ".join(a.decode('ascii', errors='ignore') for a in args)
                            elif cmd == b'$scope' and len(args) >= 2:
                                scope_stack.append(args[1].decode('ascii', errors='ignore'))
                            elif cmd == b'$upscope':
                                if scope_stack:
                                    scope_stack.pop()
                            elif cmd == b'$var' and len(args) >= 4:
                                var_type = args[0].decode('ascii', errors='ignore')
                                try:
                                    width = int(args[1])
                                except ValueError:
                                    width = 1
                                short_id = args[2]
                                sig_name = args[3].decode('ascii', errors='ignore')
                                bit_sel = args[4].decode('ascii', errors='ignore') if len(args) >= 5 else ""
                                display_name = f"{sig_name}{bit_sel}" if bit_sel else sig_name
                                self.signal_map[short_id] = sig_name
                                self.signal_name_to_id[sig_name] = short_id
                                scope_copy = list(scope_stack)
                                full_name = ".".join(scope_copy + [display_name]) if scope_copy else display_name
                                self.waveform_signals.append({
                                    "id": len(self.waveform_signals),
                                    "sid": short_id.decode('ascii', errors='replace'),
                                    "name": display_name,
                                    "fullName": full_name,
                                    "scope": scope_copy,
                                    "type": var_type,
                                    "width": width,
                                })
                        directive_tokens.clear()
                    else:
                        directive_tokens.append(tok)
                if end_definitions:
                    self.header_end_offset = offset
                    break

            self._derive_topology()
            self._pre_resolve_signals()

            self.link_valid_to_info: Dict[bytes, Tuple[int, bytes]] = {}
            link_valid_to_pkt: Dict[bytes, Optional[bytes]] = {}
            router_link_valid_to_info: Dict[bytes, Tuple[int, bytes]] = {}
            router_link_valid_to_edge: Dict[bytes, Tuple[int, int]] = {}
            router_in_valid_to_info: Dict[bytes, Tuple[int, bytes, Optional[bytes]]] = {}
            inject_valid_to_info: Dict[bytes, Tuple[int, bytes]] = {}
            eject_valid_to_info: Dict[bytes, Tuple[int, bytes]] = {}
            for node in range(self.nodes):
                valid_sid = self.node_link_ids[node].get("valid")
                flit_sid = self.node_link_ids[node].get("flit_id")
                pkt_sid = self.node_link_ids[node].get("packet_id")
                if valid_sid and flit_sid:
                    self.link_valid_to_info[valid_sid] = (node, flit_sid)
                    link_valid_to_pkt[valid_sid] = pkt_sid
                    inject_valid_to_info[valid_sid] = (node, flit_sid)
                ej_valid_sid = self.node_eject_ids[node].get("valid")
                ej_flit_sid = self.node_eject_ids[node].get("flit")
                if ej_valid_sid and ej_flit_sid:
                    eject_valid_to_info[ej_valid_sid] = (node, ej_flit_sid)

            for router in range(self.routers):
                for port in range(self.ports):
                    valid_sid = self.router_ids[router]["link"][port].get("valid")
                    flit_sid = self.router_ids[router]["link"][port].get("flit_id")
                    pkt_sid = self.router_ids[router]["link"][port].get("packet_id")
                    if valid_sid and flit_sid:
                        self.link_valid_to_info[valid_sid] = (router, flit_sid)
                        link_valid_to_pkt[valid_sid] = pkt_sid
                        router_link_valid_to_info[valid_sid] = (router, flit_sid)
                        dest_router = self._mesh_neighbor(router, port)
                        if dest_router >= 0 and dest_router != router:
                            router_link_valid_to_edge[valid_sid] = (router, dest_router)

                    in_valid_sid = self.router_ids[router]["in"][port].get("valid")
                    in_flit_sid = self.router_ids[router]["in"][port].get("flit_id")
                    in_pkt_sid = self.router_ids[router]["in"][port].get("packet_id")
                    if in_valid_sid and in_flit_sid:
                        router_in_valid_to_info[in_valid_sid] = (router, in_flit_sid, in_pkt_sid)

            pipe_valid_to_info: Dict[bytes, Tuple[int, bytes]] = {}
            for valid_s, r_id, _port, stage_name, _vc, _flit_s, _pkt_s, _out_s, _out_vc_s, res_s, _is_st in self._flat_pipe:
                if stage_name in ("VA", "SA") and valid_s and res_s:
                    pipe_valid_to_info[valid_s] = (r_id, res_s)

            occ_sid_to_rp: Dict[bytes, Tuple[int, int]] = {
                occ_s: (r_id, port) for occ_s, r_id, port, _vc in self._flat_occ
            }
            inject_valid_sids = {v for v, *_ in self._flat_inject}
            eject_valid_sids = {v for v, *_ in self._flat_eject}
            gen_valid_sids = {v for v, *_ in self._flat_gen}

            # Phase 2: Chunked scan (8MB blocks) + lazy binary string storage
            # Instead of calling int(bits, 2) on millions of 'b...' lines, we store the
            # raw `bits` bytes in `raw_states` and only convert to `int` when taking a
            # snapshot (every 250 cycles) or reading a flit_id on an active link!
            cycle_changes = 0
            raw_states: Dict[bytes, object] = {}  # sid -> 0, 1, None, or bytes (bits)
            current_high_valids = set()
            current_high_r_in = set()
            current_high_pipe_valids = set()
            current_high_inject = set()
            current_high_eject = set()
            current_high_gen = set()
            snapshot_interval = 250
            last_snapshot_idx = -snapshot_interval

            flit_router_first_cycle: Dict[Tuple[int, int], int] = {}
            flit_router_enter_cycle: Dict[Tuple[int, int], int] = {}
            flit_router_exit_cycle: Dict[Tuple[int, int], int] = {}
            flit_inject_info: Dict[int, Tuple[int, int]] = {}
            flit_eject_info: Dict[int, Tuple[int, int]] = {}
            pkt_flit_sets: Dict[int, set] = {}
            stall_summary: Dict[int, Dict[str, int]] = {}
            peak_vc_occ: Dict[Tuple[int, int], int] = {}
            link_counts: Dict[Tuple[int, int], int] = {}
            traffic_counts = {"generated": 0, "injected": 0, "ejected": 0}

            current_cycle_num = None
            cycle_sid = self.signal_name_to_id.get("cycle")
            last_sim_cyc = -1
            sub_idx = 0

            self._build_sid_bit_mask()
            sid_bit_mask = self._sid_bit_mask
            block_mask = 0
            block_change_masks: List[int] = []

            link_valid_to_info = self.link_valid_to_info
            byte_offsets = self.byte_offsets
            cycle_numbers = self.cycle_numbers
            activity = self.activity
            time_tick_displays = self.time_tick_displays

            def _record_cycle_events(cyc_num: int) -> None:
                if current_high_valids:
                    active_edges = set()
                    for sid in current_high_valids:
                        r_id, flit_sid = link_valid_to_info[sid]
                        edge = router_link_valid_to_edge.get(sid)
                        if edge is not None:
                            active_edges.add(edge)
                        flit_id = _decode_state_val(raw_states.get(flit_sid))
                        if flit_id is not None and flit_id >= 0:
                            key = (flit_id, r_id)
                            if key not in flit_router_first_cycle:
                                flit_router_first_cycle[key] = cyc_num
                            if sid in router_link_valid_to_info and key not in flit_router_exit_cycle:
                                flit_router_exit_cycle[key] = cyc_num
                            pkt_sid = link_valid_to_pkt.get(sid)
                            if pkt_sid:
                                pkt_id = _decode_state_val(raw_states.get(pkt_sid))
                                if pkt_id is not None and pkt_id >= 0:
                                    pkt_flit_sets.setdefault(pkt_id, set()).add(flit_id)
                    for edge in active_edges:
                        link_counts[edge] = link_counts.get(edge, 0) + 1

                if current_high_r_in:
                    for sid in current_high_r_in:
                        r_id, flit_sid, pkt_sid = router_in_valid_to_info[sid]
                        flit_id = _decode_state_val(raw_states.get(flit_sid))
                        if flit_id is not None and flit_id >= 0:
                            key = (flit_id, r_id)
                            if key not in flit_router_enter_cycle:
                                flit_router_enter_cycle[key] = cyc_num
                            if pkt_sid:
                                pkt_id = _decode_state_val(raw_states.get(pkt_sid))
                                if pkt_id is not None and pkt_id >= 0:
                                    pkt_flit_sets.setdefault(pkt_id, set()).add(flit_id)

                if current_high_pipe_valids:
                    for sid in current_high_pipe_valids:
                        r_id, res_sid = pipe_valid_to_info[sid]
                        res_val = _decode_state_val(raw_states.get(res_sid))
                        label = STALL_CODE_LABELS.get(res_val) if res_val is not None else None
                        if label:
                            entry = stall_summary.get(r_id)
                            if entry is None:
                                entry = {"busy": 0, "conflict": 0, "full": 0, "reserved": 0, "misspec": 0, "total": 0}
                                stall_summary[r_id] = entry
                            entry[label] += 1
                            entry["total"] += 1

                if current_high_gen:
                    traffic_counts["generated"] += len(current_high_gen)
                if current_high_inject:
                    traffic_counts["injected"] += len(current_high_inject)
                    for sid in current_high_inject:
                        info = inject_valid_to_info.get(sid)
                        if info:
                            node_id, flit_sid = info
                            flit_id = _decode_state_val(raw_states.get(flit_sid))
                            if flit_id is not None and flit_id >= 0 and flit_id not in flit_inject_info:
                                flit_inject_info[flit_id] = (cyc_num, node_id)
                if current_high_eject:
                    traffic_counts["ejected"] += len(current_high_eject)
                    for sid in current_high_eject:
                        info = eject_valid_to_info.get(sid)
                        if info:
                            node_id, flit_sid = info
                            flit_id = _decode_state_val(raw_states.get(flit_sid))
                            if flit_id is not None and flit_id >= 0 and flit_id not in flit_eject_info:
                                flit_eject_info[flit_id] = (cyc_num, node_id)

            def _record_tick_display(cyc_num: int, changes: int) -> None:
                nonlocal last_sim_cyc, sub_idx
                activity.append(changes)
                if cycle_sid:
                    sim_cyc = _decode_state_val(raw_states.get(cycle_sid, 0)) or 0
                    if sim_cyc != last_sim_cyc:
                        sub_idx = 0
                        last_sim_cyc = sim_cyc
                    else:
                        sub_idx += 1
                    display_str = str(sim_cyc) if sub_idx == 0 else f"{sim_cyc}.{sub_idx}"
                    base_cycle = sim_cyc
                    sub_index = sub_idx
                else:
                    display_str = str(cyc_num)
                    base_cycle = cyc_num
                    sub_index = 0
                time_tick_displays.append({
                    "tick": cyc_num,
                    "display": display_str,
                    "baseCycle": base_cycle,
                    "subIndex": sub_index,
                })

            CHUNK_SIZE = 8 * 1024 * 1024  # 8 MB
            leftover = b""

            while True:
                chunk = f.read(CHUNK_SIZE)
                if not chunk:
                    if leftover:
                        lines = [leftover]
                        leftover = b""
                    else:
                        break
                else:
                    buf = leftover + chunk
                    lines = buf.splitlines(True)
                    if lines and not (lines[-1].endswith(b'\n') or lines[-1].endswith(b'\r')):
                        leftover = lines.pop()
                    else:
                        leftover = b""

                for raw_line in lines:
                    line_offset = offset
                    offset += len(raw_line)

                    # Fast strip of trailing \r\n
                    line = raw_line.rstrip(b'\r\n')
                    if not line:
                        continue

                    first_byte = line[0]
                    if first_byte == 98 or first_byte == 66:  # 'b' or 'B' (most common line in VCD)
                        cycle_changes += 1
                        space_idx = line.find(b' ', 1)
                        if space_idx != -1:
                            bits = line[1:space_idx]
                            sid = line[space_idx + 1:]
                            # Store raw bit slice without int(bits, 2)!
                            if raw_states.get(sid) != bits:
                                raw_states[sid] = bits
                                block_mask |= sid_bit_mask.get(sid, 0)
                            if sid in occ_sid_to_rp:
                                occ_val = _decode_state_val(bits)
                                if occ_val is not None and 0 < occ_val < 1_000_000:
                                    rp = occ_sid_to_rp[sid]
                                    if occ_val > peak_vc_occ.get(rp, 0):
                                        peak_vc_occ[rp] = occ_val

                    elif first_byte == 48 or first_byte == 49:  # '0' or '1'
                        cycle_changes += 1
                        val = first_byte - 48
                        sid = line[1:]
                        if raw_states.get(sid) != val:
                            raw_states[sid] = val
                            block_mask |= sid_bit_mask.get(sid, 0)
                        if val == 1:
                            if sid in link_valid_to_info:
                                current_high_valids.add(sid)
                            if sid in router_in_valid_to_info:
                                current_high_r_in.add(sid)
                            if sid in pipe_valid_to_info:
                                current_high_pipe_valids.add(sid)
                            if sid in inject_valid_sids:
                                current_high_inject.add(sid)
                            if sid in eject_valid_sids:
                                current_high_eject.add(sid)
                            if sid in gen_valid_sids:
                                current_high_gen.add(sid)
                        else:
                            current_high_valids.discard(sid)
                            current_high_r_in.discard(sid)
                            current_high_pipe_valids.discard(sid)
                            current_high_inject.discard(sid)
                            current_high_eject.discard(sid)
                            current_high_gen.discard(sid)

                    elif first_byte == 35:  # '#'
                        if current_cycle_num is not None:
                            _record_cycle_events(current_cycle_num)
                        if byte_offsets and current_cycle_num is not None:
                            _record_tick_display(current_cycle_num, cycle_changes)

                        try:
                            current_cycle_num = int(line[1:])
                            curr_idx = len(byte_offsets)
                            byte_offsets.append((current_cycle_num, line_offset))
                            cycle_numbers.append(current_cycle_num)

                            if curr_idx - last_snapshot_idx >= snapshot_interval:
                                if self.snapshots:
                                    block_change_masks.append(block_mask)
                                    block_mask = 0
                                # Materialize ints only once every 250 cycles!
                                snap_dict = {}
                                non_int_snap = {}
                                for k, v in raw_states.items():
                                    decoded = _decode_state_val(v)
                                    snap_dict[k] = decoded
                                    if decoded is None and v is not None:
                                        encoded = _encode_wave_val(v)
                                        if encoded is not None:
                                            non_int_snap[k] = encoded
                                self.snapshot_cycles.append(current_cycle_num)
                                self.snapshots.append((current_cycle_num, line_offset, snap_dict))
                                self.non_int_snapshots.append(non_int_snap)
                                last_snapshot_idx = curr_idx
                        except ValueError:
                            pass
                        cycle_changes = 0

                    elif first_byte in (120, 122, 88, 90):  # x, z, X, Z
                        cycle_changes += 1
                        sid = line[1:]
                        xz_byte = line[:1].lower()
                        if raw_states.get(sid) != xz_byte:
                            raw_states[sid] = xz_byte
                            block_mask |= sid_bit_mask.get(sid, 0)
                        current_high_valids.discard(sid)
                        current_high_r_in.discard(sid)
                        current_high_pipe_valids.discard(sid)
                        current_high_inject.discard(sid)
                        current_high_eject.discard(sid)
                        current_high_gen.discard(sid)

                    elif first_byte in (114, 82, 115, 83):  # r, R, s, S
                        cycle_changes += 1
                        space_idx = line.find(b' ', 1)
                        if space_idx != -1:
                            sid = line[space_idx + 1:]
                            val_tok = line[:space_idx]
                            if raw_states.get(sid) != val_tok:
                                raw_states[sid] = val_tok
                                block_mask |= sid_bit_mask.get(sid, 0)

            # Flush final cycle
            if byte_offsets and current_cycle_num is not None:
                _record_cycle_events(current_cycle_num)
                _record_tick_display(current_cycle_num, cycle_changes)

            if self.snapshots:
                block_change_masks.append(block_mask)
            self.block_change_masks = block_change_masks

            route_entries: Dict[int, List[Tuple[int, int]]] = {}
            for (flit_id, router_id), cycle in flit_router_first_cycle.items():
                route_entries.setdefault(flit_id, []).append((cycle, router_id))

            for flit_id, entries in route_entries.items():
                entries.sort()
                self.flit_routes[flit_id] = [r for _, r in entries]
                self.flit_timed_routes[flit_id] = entries

            # Build accurate per-router enter/exit timelines for flits
            all_flit_router_keys = set(flit_router_enter_cycle.keys()) | set(flit_router_exit_cycle.keys())
            router_timeline_map: Dict[int, List[Tuple[int, int, Optional[int], Optional[int]]]] = {}
            for flit_id, r_id in all_flit_router_keys:
                enter_cyc = flit_router_enter_cycle.get((flit_id, r_id))
                exit_cyc = flit_router_exit_cycle.get((flit_id, r_id))
                sort_cyc = enter_cyc if enter_cyc is not None else (exit_cyc if exit_cyc is not None else 0)
                router_timeline_map.setdefault(flit_id, []).append((sort_cyc, r_id, enter_cyc, exit_cyc))

            for flit_id, r_entries in router_timeline_map.items():
                r_entries.sort()
                self.flit_router_timeline[flit_id] = [
                    {"router": r_id, "enterCycle": enter_cyc, "exitCycle": exit_cyc}
                    for _, r_id, enter_cyc, exit_cyc in r_entries
                ]

            self.flit_inject_info = flit_inject_info
            self.flit_eject_info = flit_eject_info

            self.pkt_to_flits = {pid: sorted(fids) for pid, fids in pkt_flit_sets.items()}
            self.stall_summary = stall_summary
            self.peak_vc_occ = peak_vc_occ
            self.link_utilization = link_counts
            self.traffic_counts = traffic_counts

            if byte_offsets:
                self.start_cycle = byte_offsets[0][0]
                self.end_cycle = byte_offsets[-1][0]
                self.total_cycles = len(byte_offsets)

            if self.filepath.endswith('.gz') and hasattr(f, 'export_index'):
                bio = io.BytesIO()
                f.export_index(fileobj=bio)
                self._gz_index_bytes = bio.getvalue()
        except Exception:
            self.close()
            raise

    def _derive_topology(self):
        """Derive router/node counts from signal names."""
        max_node = -1
        max_router = -1
        max_port = -1
        max_vc = -1

        for name in self.signal_name_to_id:
            m = NODE_PATTERN.match(name)
            if m:
                max_node = max(max_node, int(m.group(1)))

            m = ROUTER_PORT_PATTERN.match(name)
            if m:
                max_router = max(max_router, int(m.group(1)))
                max_port = max(max_port, int(m.group(3)))

            m = ROUTER_VC_PATTERN.match(name)
            if m:
                max_vc = max(max_vc, int(m.group(3)))

        self.nodes = max_node + 1 if max_node >= 0 else 0
        self.routers = max_router + 1 if max_router >= 0 else 0
        self.ports = max_port + 1 if max_port >= 0 else 0
        self.vcs = max_vc + 1 if max_vc >= 0 else 0

        if self.routers > 0:
            self.k = int(math.sqrt(self.routers))
            if self.k * self.k != self.routers:
                self.k = int(math.ceil(math.sqrt(self.routers)))

        run_dir = os.path.dirname(self.filepath)
        config_path = os.path.join(run_dir, "config.cfg")
        if os.path.isfile(config_path):
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    cfg_text = f.read()

                topo_match = re.search(r'^\s*topology\s*=\s*([^;\n]+);', cfg_text, re.MULTILINE)
                if topo_match:
                    self.topology_type = topo_match.group(1).strip().strip('"').strip("'")

                traffic_match = re.search(r'^\s*traffic\s*=\s*([^;\n]+);', cfg_text, re.MULTILINE)
                if traffic_match:
                    self.traffic_pattern = traffic_match.group(1).strip().strip('"').strip("'")

                vc_buf_match = re.search(r'^\s*vc_buf_size\s*=\s*(\d+)\s*;', cfg_text, re.MULTILINE)
                if vc_buf_match and int(vc_buf_match.group(1)) >= 1:
                    self.vc_buf_size = int(vc_buf_match.group(1))
                elif self.peak_vc_occ:
                    self.vc_buf_size = max(8, max(self.peak_vc_occ.values()))

                if self.topology_type == "anynet":
                    net_file_match = re.search(r'^\s*network_file\s*=\s*([^;\n]+);', cfg_text, re.MULTILINE)
                    if net_file_match:
                        net_basename = net_file_match.group(1).strip().strip('"').strip("'")
                        self.network_file = net_basename
                        net_file_path = os.path.join(run_dir, net_basename)
                        if os.path.isfile(net_file_path):
                            self._parse_anynet_file(net_file_path)
            except Exception:
                pass

    def _parse_anynet_file(self, filepath: str):
        """Parse anynet file to build router port mappings."""
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                content = f.read()

            lines = [l.strip() for l in content.splitlines() if l.strip()]
            router_to_nodes: Dict[int, List[int]] = {}
            router_to_routers: Dict[int, List[int]] = {}

            for line in lines:
                tokens = line.split()
                if len(tokens) < 2:
                    continue

                head_type = tokens[0]
                head_id = int(tokens[1])

                if head_type == "router":
                    router_to_nodes.setdefault(head_id, [])
                    router_to_routers.setdefault(head_id, [])

                    i = 2
                    while i < len(tokens):
                        body_type = tokens[i]
                        if body_type not in ("router", "node"):
                            i += 1
                            continue
                        i += 1
                        if i >= len(tokens):
                            break
                        body_id = int(tokens[i])
                        i += 1

                        if i < len(tokens) and tokens[i].isdigit():
                            i += 1

                        if body_type == "node":
                            router_to_nodes[head_id].append(body_id)
                        elif body_type == "router":
                            router_to_routers[head_id].append(body_id)
                elif head_type == "node":
                    i = 2
                    while i < len(tokens):
                        body_type = tokens[i]
                        if body_type not in ("router", "node"):
                            i += 1
                            continue
                        i += 1
                        if i >= len(tokens):
                            break
                        body_id = int(tokens[i])
                        i += 1

                        if i < len(tokens) and tokens[i].isdigit():
                            i += 1

                        if body_type == "router":
                            router_to_nodes.setdefault(body_id, []).append(head_id)

            self.anynet_router_map = {}
            for r in range(self.routers):
                self.anynet_router_map[r] = {}
                port_idx = len(router_to_nodes.get(r, []))
                for neighbor in router_to_routers.get(r, []):
                    self.anynet_router_map[r][port_idx] = neighbor
                    port_idx += 1
        except Exception:
            pass

    def _pre_resolve_signals(self):
        """Pre-resolve all short IDs and build flat tuple tables for fast per-cycle scanning."""
        s2id = self.signal_name_to_id.get

        self.node_gen_ids = []
        for node in range(self.nodes):
            prefix = f"node_{node}.gen"
            d = {
                "valid": s2id(f"{prefix}.valid"),
                "packet_id": s2id(f"{prefix}.packet_id"),
                "src": s2id(f"{prefix}.src"),
                "dest": s2id(f"{prefix}.dest"),
                "flit_id_start": s2id(f"{prefix}.flit_id_start"),
                "flit_id_end": s2id(f"{prefix}.flit_id_end"),
            }
            self.node_gen_ids.append(d)
            if d["valid"]:
                self._flat_gen.append((
                    d["valid"], node, d["packet_id"], d["src"],
                    d["dest"], d["flit_id_start"], d["flit_id_end"]
                ))

        self.node_link_ids = []
        for node in range(self.nodes):
            prefix = f"node_{node}.link"
            d = {
                "valid": s2id(f"{prefix}.valid"),
                "flit_id": s2id(f"{prefix}.flit_id"),
                "packet_id": s2id(f"{prefix}.packet_id"),
                "vc": s2id(f"{prefix}.vc"),
                "src": s2id(f"{prefix}.src"),
                "dest": s2id(f"{prefix}.dest"),
                "head": s2id(f"{prefix}.head"),
                "tail": s2id(f"{prefix}.tail"),
            }
            self.node_link_ids.append(d)
            if d["valid"]:
                self._flat_node_link.append((
                    d["valid"], node, d["flit_id"], d["packet_id"],
                    d["vc"], d["src"], d["dest"], d["head"], d["tail"]
                ))

        self.node_inject_ids = []
        self.node_eject_ids = []
        for node in range(self.nodes):
            inj = {
                "valid": s2id(f"node_{node}.link.valid"),
                "flit": s2id(f"node_{node}.link.flit_id"),
                "pkt": s2id(f"node_{node}.link.packet_id"),
                "vc": s2id(f"node_{node}.link.vc"),
                "src": s2id(f"node_{node}.link.src"),
                "dest": s2id(f"node_{node}.link.dest"),
            }
            ej = {
                "valid": s2id(f"node_{node}.eject.valid"),
                "flit": s2id(f"node_{node}.eject.flit_id"),
                "pkt": s2id(f"node_{node}.eject.packet_id"),
                "vc": s2id(f"node_{node}.eject.vc"),
                "src": s2id(f"node_{node}.eject.src"),
                "dest": s2id(f"node_{node}.eject.dest"),
            }
            self.node_inject_ids.append(inj)
            self.node_eject_ids.append(ej)
            if inj["valid"]:
                self._flat_inject.append((
                    inj["valid"], node, inj["flit"], inj["pkt"], inj["vc"], inj["src"], inj["dest"]
                ))
            if ej["valid"]:
                self._flat_eject.append((
                    ej["valid"], node, ej["flit"], ej["pkt"], ej["vc"], ej["src"], ej["dest"]
                ))

        self.router_ids = []
        self.router_vc_state_ids = []
        self.router_pipe_ids = []
        self.router_xbar_ids = []
        self.router_ds_ids = []

        stages = ["RC", "VA", "SA", "ST"]
        for router in range(self.routers):
            ports_in = []
            ports_link = []
            ports_occ = []
            ports_vc_state = []
            ports_pipe = []
            ports_ds = []

            for port in range(self.ports):
                prefix_in = f"router_{router}.in_{port}"
                in_d = {
                    "valid": s2id(f"{prefix_in}.valid"),
                    "flit_id": s2id(f"{prefix_in}.flit_id"),
                    "packet_id": s2id(f"{prefix_in}.packet_id"),
                    "vc": s2id(f"{prefix_in}.vc"),
                    "src": s2id(f"{prefix_in}.src"),
                    "dest": s2id(f"{prefix_in}.dest"),
                    "head": s2id(f"{prefix_in}.head"),
                    "tail": s2id(f"{prefix_in}.tail"),
                }
                ports_in.append(in_d)
                if in_d["valid"]:
                    self._flat_r_in.append((
                        in_d["valid"], router, port, in_d["flit_id"], in_d["packet_id"],
                        in_d["vc"], in_d["src"], in_d["dest"], in_d["head"], in_d["tail"]
                    ))

                prefix_link = f"router_{router}.link_{port}"
                link_d = {
                    "valid": s2id(f"{prefix_link}.valid"),
                    "flit_id": s2id(f"{prefix_link}.flit_id"),
                    "packet_id": s2id(f"{prefix_link}.packet_id"),
                    "vc": s2id(f"{prefix_link}.vc"),
                    "src": s2id(f"{prefix_link}.src"),
                    "dest": s2id(f"{prefix_link}.dest"),
                    "head": s2id(f"{prefix_link}.head"),
                    "tail": s2id(f"{prefix_link}.tail"),
                }
                ports_link.append(link_d)
                if link_d["valid"]:
                    dest_router = self._mesh_neighbor(router, port)
                    self._flat_r_link.append((
                        link_d["valid"], router, dest_router, port, link_d["flit_id"],
                        link_d["packet_id"], link_d["vc"], link_d["src"], link_d["dest"],
                        link_d["head"], link_d["tail"]
                    ))

                vcs_occ = []
                vcs_state = []
                for vc in range(self.vcs):
                    occ_sid = s2id(f"router_{router}.in_{port}.vc_{vc}.occupancy")
                    vcs_occ.append(occ_sid)
                    if occ_sid:
                        self._flat_occ.append((occ_sid, router, port, vc))

                    prefix_vc = f"router_{router}.in_{port}.vc_{vc}"
                    st_d = {
                        "state": s2id(f"{prefix_vc}.state"),
                        "front_flit": s2id(f"{prefix_vc}.front_flit"),
                        "out_port": s2id(f"{prefix_vc}.out_port"),
                        "out_vc": s2id(f"{prefix_vc}.out_vc"),
                    }
                    vcs_state.append(st_d)
                    if st_d["state"]:
                        self._flat_vc_state.append((
                            st_d["state"], router, port, vc,
                            st_d["front_flit"], st_d["out_port"], st_d["out_vc"]
                        ))
                ports_occ.append(vcs_occ)
                ports_vc_state.append(vcs_state)

                stage_ids = []
                for st in stages:
                    is_st = (st == "ST")
                    vcs_pipe = []
                    for vc in range(self.vcs):
                        prefix_pipe = f"router_{router}.pipe.{st}.in_{port}.vc_{vc}"
                        p_d = {
                            "valid": s2id(f"{prefix_pipe}.valid"),
                            "flit": s2id(f"{prefix_pipe}.flit_id"),
                            "pkt": s2id(f"{prefix_pipe}.packet_id"),
                            "output": s2id(f"{prefix_pipe}.output"),
                            "out_vc": s2id(f"{prefix_pipe}.out_vc"),
                            "result": s2id(f"{prefix_pipe}.result"),
                        }
                        vcs_pipe.append(p_d)
                        if p_d["valid"]:
                            self._flat_pipe.append((
                                p_d["valid"], router, port, st, vc,
                                p_d["flit"], p_d["pkt"], p_d["output"],
                                p_d["out_vc"], p_d["result"], is_st
                            ))
                    stage_ids.append(vcs_pipe)
                ports_pipe.append(stage_ids)

                ds_vcs = []
                for vc in range(self.vcs):
                    prefix_ds = f"router_{router}.ds.out_{port}.vc_{vc}"
                    ds_d = {
                        "occ": s2id(f"{prefix_ds}.occupancy"),
                        "avail": s2id(f"{prefix_ds}.available"),
                    }
                    ds_vcs.append(ds_d)
                    if ds_d["occ"] or ds_d["avail"]:
                        self._flat_credits.append((ds_d["occ"], ds_d["avail"], router, port, vc))
                ports_ds.append(ds_vcs)

            exp_in_ids = []
            ei = 0
            while True:
                prefix = f"router_{router}.xbar.exp_in_{ei}"
                v_sid = s2id(f"{prefix}.valid")
                if v_sid is None:
                    break
                x_in = {
                    "valid": v_sid,
                    "flit": s2id(f"{prefix}.flit_id"),
                    "pkt": s2id(f"{prefix}.packet_id"),
                    "phys_port": s2id(f"{prefix}.phys_input"),
                    "exp_peer": s2id(f"{prefix}.exp_output"),
                }
                exp_in_ids.append(x_in)
                self._flat_exp_in.append((
                    v_sid, router, ei, x_in["phys_port"], x_in["exp_peer"], x_in["flit"], x_in["pkt"]
                ))
                ei += 1

            exp_out_ids = []
            eo = 0
            while True:
                prefix = f"router_{router}.xbar.exp_out_{eo}"
                v_sid = s2id(f"{prefix}.valid")
                if v_sid is None:
                    break
                x_out = {
                    "valid": v_sid,
                    "flit": s2id(f"{prefix}.flit_id"),
                    "pkt": s2id(f"{prefix}.packet_id"),
                    "phys_port": s2id(f"{prefix}.phys_output"),
                    "exp_peer": s2id(f"{prefix}.from_input"),
                }
                exp_out_ids.append(x_out)
                self._flat_exp_out.append((
                    v_sid, router, eo, x_out["phys_port"], x_out["exp_peer"], x_out["flit"], x_out["pkt"]
                ))
                eo += 1

            self.router_ids.append({"in": ports_in, "link": ports_link, "occ": ports_occ})
            self.router_vc_state_ids.append(ports_vc_state)
            self.router_pipe_ids.append(ports_pipe)
            self.router_ds_ids.append(ports_ds)
            self.router_xbar_ids.append({"exp_in": exp_in_ids, "exp_out": exp_out_ids})

    def get_cycle_index(self, cycle: int) -> Optional[int]:
        idx = bisect.bisect_left(self.cycle_numbers, cycle)
        if idx < len(self.cycle_numbers) and self.cycle_numbers[idx] == cycle:
            return idx
        return None

    def read_cycles(self, start: int, end: int) -> Dict:
        if not self.cycle_numbers:
            return {}

        start_idx = bisect.bisect_left(self.cycle_numbers, start)
        end_idx = bisect.bisect_right(self.cycle_numbers, end) - 1

        if start_idx >= len(self.cycle_numbers) or end_idx < start_idx:
            return {}

        snap_pos = bisect.bisect_right(self.snapshot_cycles, start) - 1
        if snap_pos >= 0:
            _, file_start, snap_state = self.snapshots[snap_pos]
            snapshot_state = snap_state.copy()
        else:
            file_start = self.header_end_offset
            snapshot_state = {}

        file_end = (
            self.byte_offsets[end_idx + 1][1]
            if end_idx + 1 < len(self.byte_offsets)
            else None
        )

        raw_bytes = self._read_chunk(file_start, file_end)
        return self._parse_raw_cycles(raw_bytes, start, end, snapshot_state)

    def _parse_raw_cycles(
        self,
        raw_bytes: bytes,
        target_start: int,
        target_end: int,
        initial_state: Dict[bytes, Optional[int]],
    ) -> Dict:
        cycles = {}
        current_cycle = None
        signal_states = initial_state

        for raw_line in raw_bytes.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            first_byte = line[0]
            if first_byte == 48 or first_byte == 49:
                signal_states[line[1:]] = first_byte - 48
            elif first_byte == 98:
                space_idx = line.find(b' ', 1)
                if space_idx != -1:
                    bits = line[1:space_idx]
                    sid = line[space_idx + 1:]
                    try:
                        signal_states[sid] = int(bits, 2) if bits != b'0' else 0
                    except ValueError:
                        signal_states[sid] = None
            elif first_byte == 35:
                if current_cycle is not None and target_start <= current_cycle <= target_end:
                    cycles[current_cycle] = self._build_cycle_events(signal_states)
                try:
                    current_cycle = int(line[1:])
                except ValueError:
                    current_cycle = None
            elif first_byte in (120, 122, 88, 90):
                signal_states[line[1:]] = None

        if current_cycle is not None and target_start <= current_cycle <= target_end:
            cycles[current_cycle] = self._build_cycle_events(signal_states)
        return cycles

    def _build_cycle_events(self, signal_states: Dict[bytes, Optional[int]]) -> Dict:
        links = []
        router_in = []
        vc_occ = []
        gen = []
        vc_state = []
        pipeline = []
        xbar = []
        credits_list = []
        inject = []
        eject = []
        exp_in = []
        exp_out = []

        get = signal_states.get

        for valid_s, node, flit_s, pkt_s, vc_s, src_s, dest_s in self._flat_inject:
            if get(valid_s) == 1:
                inject.append({
                    "node": node,
                    "flit": get(flit_s) or 0,
                    "pkt": get(pkt_s) or 0,
                    "vc": get(vc_s) or 0,
                    "src": get(src_s) or 0,
                    "dest": get(dest_s) or 0,
                })

        for valid_s, node, flit_s, pkt_s, vc_s, src_s, dest_s in self._flat_eject:
            if get(valid_s) == 1:
                eject.append({
                    "node": node,
                    "flit": get(flit_s) or 0,
                    "pkt": get(pkt_s) or 0,
                    "vc": get(vc_s) or 0,
                    "src": get(src_s) or 0,
                    "dest": get(dest_s) or 0,
                })

        for valid_s, node, pkt_s, src_s, dest_s, f_start_s, f_end_s in self._flat_gen:
            if get(valid_s) == 1:
                gen.append({
                    "node": node,
                    "pkt": get(pkt_s) or 0,
                    "src": get(src_s) or 0,
                    "dest": get(dest_s) or 0,
                    "flit_start": get(f_start_s) or 0,
                    "flit_end": get(f_end_s) or 0,
                })

        for valid_s, node, flit_s, pkt_s, vc_s, src_s, dest_s, head_s, tail_s in self._flat_node_link:
            if get(valid_s) == 1:
                links.append({
                    "type": "inject",
                    "node": node,
                    "flit": get(flit_s) or 0,
                    "pkt": get(pkt_s) or 0,
                    "vc": get(vc_s) or 0,
                    "src": get(src_s) or 0,
                    "dest": get(dest_s) or 0,
                    "head": get(head_s) == 1,
                    "tail": get(tail_s) == 1,
                })

        for valid_s, r_id, port, flit_s, pkt_s, vc_s, src_s, dest_s, head_s, tail_s in self._flat_r_in:
            if get(valid_s) == 1:
                flit_val = get(flit_s) or 0
                pkt_val = get(pkt_s) or 0
                vc_val = get(vc_s) or 0
                router_in.append({
                    "router": r_id,
                    "port": port,
                    "flit": flit_val,
                    "pkt": pkt_val,
                    "vc": vc_val,
                    "src": get(src_s) or 0,
                    "dest": get(dest_s) or 0,
                    "head": get(head_s) == 1,
                    "tail": get(tail_s) == 1,
                })
                pipeline.append({
                    "router": r_id,
                    "input": port,
                    "stage": "BW",
                    "flit": flit_val,
                    "pkt": pkt_val,
                    "vc": vc_val,
                    "output": None,
                    "out_vc": None,
                    "result": 1,
                })

        for valid_s, r_id, dest_r, port, flit_s, pkt_s, vc_s, src_s, dest_s, head_s, tail_s in self._flat_r_link:
            if get(valid_s) == 1:
                links.append({
                    "type": "router",
                    "from": r_id,
                    "to": dest_r,
                    "port": port,
                    "flit": get(flit_s) or 0,
                    "pkt": get(pkt_s) or 0,
                    "vc": get(vc_s) or 0,
                    "src": get(src_s) or 0,
                    "dest": get(dest_s) or 0,
                    "head": get(head_s) == 1,
                    "tail": get(tail_s) == 1,
                })

        for occ_s, r_id, port, vc in self._flat_occ:
            occ_val = get(occ_s)
            if occ_val is not None and occ_val > 0:
                vc_occ.append({
                    "router": r_id,
                    "port": port,
                    "vc": vc,
                    "occ": occ_val,
                })

        for state_s, r_id, port, vc, flit_s, out_port_s, out_vc_s in self._flat_vc_state:
            st_val = get(state_s)
            if st_val is not None:
                vc_state.append({
                    "router": r_id,
                    "port": port,
                    "vc": vc,
                    "state": st_val,
                    "flit": get(flit_s),
                    "out_port": get(out_port_s),
                    "out_vc": get(out_vc_s),
                })

        for valid_s, r_id, port, stage_name, vc, flit_s, pkt_s, out_s, out_vc_s, res_s, is_st in self._flat_pipe:
            if get(valid_s) == 1:
                flit_val = get(flit_s) or 0
                pkt_val = get(pkt_s) or 0
                out_val = get(out_s)
                pipeline.append({
                    "router": r_id,
                    "input": port,
                    "stage": stage_name,
                    "flit": flit_val,
                    "pkt": pkt_val,
                    "vc": vc,
                    "output": out_val,
                    "out_vc": get(out_vc_s),
                    "result": get(res_s),
                })
                if is_st:
                    xbar.append({
                        "router": r_id,
                        "output": out_val or 0,
                        "flit": flit_val,
                        "pkt": pkt_val,
                        "input": port,
                        "vc": vc,
                    })

        for occ_s, avail_s, r_id, port, vc in self._flat_credits:
            occ = get(occ_s) if occ_s else None
            avail = get(avail_s) if avail_s else None
            if occ is not None or avail is not None:
                credits_list.append({
                    "router": r_id,
                    "output": port,
                    "vc": vc,
                    "occ": occ,
                    "avail": avail,
                })

        for valid_s, r_id, ei, phys_s, peer_s, flit_s, pkt_s in self._flat_exp_in:
            if get(valid_s) == 1:
                exp_in.append({
                    "router": r_id,
                    "exp_in": ei,
                    "phys_port": get(phys_s) or 0,
                    "exp_out": get(peer_s) or 0,
                    "flit": get(flit_s) or 0,
                    "pkt": get(pkt_s) or 0,
                })

        for valid_s, r_id, eo, phys_s, peer_s, flit_s, pkt_s in self._flat_exp_out:
            if get(valid_s) == 1:
                exp_out.append({
                    "router": r_id,
                    "exp_out": eo,
                    "phys_port": get(phys_s) or 0,
                    "exp_in": get(peer_s) or 0,
                    "flit": get(flit_s) or 0,
                    "pkt": get(pkt_s) or 0,
                })

        return {
            "links": links,
            "router_in": router_in,
            "vc_occ": vc_occ,
            "gen": gen,
            "vc_state": vc_state,
            "pipeline": pipeline,
            "xbar": xbar,
            "credits": credits_list,
            "inject": inject,
            "eject": eject,
            "exp_in": exp_in,
            "exp_out": exp_out,
        }

    def _mesh_neighbor(self, router: int, port: int) -> int:
        if self.topology_type == "anynet":
            if router in self.anynet_router_map and port in self.anynet_router_map[router]:
                return self.anynet_router_map[router][port]
            return -1

        if self.k == 0:
            return -1
        x = router % self.k
        y = router // self.k
        if port == 0:
            nx, ny = x + 1, y
        elif port == 1:
            nx, ny = x - 1, y
        elif port == 2:
            nx, ny = x, y + 1
        elif port == 3:
            nx, ny = x, y - 1
        elif port == 4:
            return router
        else:
            return -1

        if 0 <= nx < self.k and 0 <= ny < self.k:
            return ny * self.k + nx
        return -1

    def get_trace_schema(self) -> Dict:
        """Return schema metadata describing signal groups present in this VCD."""
        has_pipeline_stages = bool(self._flat_pipe)
        has_xbar = any(item[10] for item in self._flat_pipe)
        type_presence = (
            ("links", bool(self._flat_node_link or self._flat_r_link)),
            ("router_in", bool(self._flat_r_in)),
            ("vc_occ", bool(self._flat_occ)),
            ("gen", bool(self._flat_gen)),
            ("vc_state", bool(self._flat_vc_state)),
            ("pipeline", has_pipeline_stages or bool(self._flat_r_in)),
            ("xbar", has_xbar),
            ("credits", bool(self._flat_credits)),
            ("inject", bool(self._flat_inject)),
            ("eject", bool(self._flat_eject)),
            ("exp_in", bool(self._flat_exp_in)),
            ("exp_out", bool(self._flat_exp_out)),
        )
        available_types = [name for name, present in type_presence if present]
        has_sub_steps = any(t.get("subIndex", 0) > 0 for t in self.time_tick_displays)
        return {
            "timescale": self.timescale,
            "signalCount": len(self.waveform_signals),
            "hasSubSteps": has_sub_steps,
            "availableTypes": available_types,
            "optionalGroups": {
                "vcState": bool(self._flat_vc_state),
                "pipeline": has_pipeline_stages,
                "credits": bool(self._flat_credits),
                "speedupXbar": bool(self._flat_exp_in or self._flat_exp_out),
            },
        }

    def get_stall_hotspots(self) -> List[Dict]:
        """Return per-router cumulative stall counts sorted descending."""
        return [
            {"router": r_id, **counts}
            for r_id, counts in sorted(
                self.stall_summary.items(),
                key=lambda item: item[1].get("total", 0),
                reverse=True,
            )
        ]

    def get_link_utilization(self) -> List[Dict]:
        """Return per-directed-link cumulative traversal counts and utilization ratios."""
        total_cyc = max(1, self.total_cycles)
        return [
            {
                "from": r_from,
                "to": r_to,
                "count": count,
                "utilization": round(count / total_cyc, 4),
            }
            for (r_from, r_to), count in sorted(
                self.link_utilization.items(),
                key=lambda item: item[1],
                reverse=True,
            )
        ]

    def get_summary(self, top_n: int = 15) -> Dict:
        """Return a compact trace summary suitable for LLM inspection."""
        tick_displays = self.time_tick_displays
        ranked_cycles = [
            (act, idx) for idx, act in enumerate(self.activity)
            if act > 0 and idx < len(self.cycle_numbers)
        ]
        ranked_cycles.sort(reverse=True)
        top_active = []
        for act, idx in ranked_cycles[:top_n]:
            disp = tick_displays[idx]["display"] if idx < len(tick_displays) else str(self.cycle_numbers[idx])
            top_active.append({
                "cycle": self.cycle_numbers[idx],
                "display": disp,
                "changes": act,
            })

        peak_vc = [
            {"router": r_id, "port": port, "maxOcc": occ}
            for (r_id, port), occ in sorted(
                self.peak_vc_occ.items(),
                key=lambda item: item[1],
                reverse=True,
            )[:20]
        ]

        return {
            "topology": {
                "routers": self.routers,
                "nodes": self.nodes,
                "ports": self.ports,
                "vcs": self.vcs,
                "k": self.k,
                "type": self.topology_type,
                "networkFile": self.network_file,
            },
            "timeline": {
                "startCycle": self.start_cycle,
                "endCycle": self.end_cycle,
                "totalCycles": self.total_cycles,
            },
            "traceSchema": self.get_trace_schema(),
            "trafficCounts": {
                **self.traffic_counts,
                "tracedFlits": len(self.flit_routes),
                "tracedPackets": len(self.pkt_to_flits),
            },
            "topActiveCycles": top_active,
            "stallHotspots": self.get_stall_hotspots(),
            "peakVcOccupancy": peak_vc,
            "linkUtilization": self.get_link_utilization(),
        }

    def read_cycles_filtered(
        self,
        start: int,
        end: int,
        router: Optional[int] = None,
        flit: Optional[int] = None,
        pkt: Optional[int] = None,
        allowed_types: Optional[set] = None,
        stalls_only: bool = False,
    ) -> Dict:
        """Read cycles and optionally filter events server-side."""
        raw_cycles = self.read_cycles(start, end)
        has_filters = any(x is not None for x in (router, flit, pkt, allowed_types)) or stalls_only
        if not has_filters:
            return raw_cycles

        filtered = {}
        for cyc, events in raw_cycles.items():
            cyc_filtered = _filter_cycle_events(
                events,
                router=router,
                flit=flit,
                pkt=pkt,
                allowed_types=allowed_types,
                stalls_only=stalls_only,
            )
            if cyc_filtered:
                filtered[cyc] = cyc_filtered
        return filtered

    def get_flit_trace(
        self,
        flit: Optional[int] = None,
        pkt: Optional[int] = None,
        max_cycles: int = 200,
    ) -> Dict:
        """Return timed router hops and per-cycle events for a flit or packet."""
        if flit is not None:
            target_flits = [flit]
        elif pkt is not None:
            target_flits = self.pkt_to_flits.get(pkt, [])
        else:
            return {"error": "Provide either flit or pkt"}

        if not target_flits:
            return {
                "flit": flit,
                "pkt": pkt,
                "flits": [],
                "timedRoute": [],
                "routerTimeline": [],
                "inject": None,
                "eject": None,
                "events": {},
            }

        primary_flit = target_flits[0]
        timed_entries = self.flit_timed_routes.get(primary_flit, [])
        timed_route = [{"cycle": cyc, "router": r_id} for cyc, r_id in timed_entries]
        router_timeline = self.flit_router_timeline.get(primary_flit, [])
        inject_tuple = self.flit_inject_info.get(primary_flit)
        eject_tuple = self.flit_eject_info.get(primary_flit)

        events: Dict = {}
        truncated = False
        if timed_entries:
            first_cyc = timed_entries[0][0]
            last_cyc = timed_entries[-1][0]
            if last_cyc - first_cyc > max_cycles:
                last_cyc = first_cyc + max_cycles
                truncated = True
            events = self.read_cycles_filtered(
                first_cyc,
                last_cyc,
                flit=primary_flit if flit is not None else None,
                pkt=pkt if flit is None else None,
            )

        return {
            "flit": primary_flit if flit is not None else None,
            "pkt": pkt,
            "flits": target_flits,
            "timedRoute": timed_route,
            "routerTimeline": router_timeline,
            "inject": {"cycle": inject_tuple[0], "node": inject_tuple[1]} if inject_tuple else None,
            "eject": {"cycle": eject_tuple[0], "node": eject_tuple[1]} if eject_tuple else None,
            "events": events,
            "truncated": truncated,
        }

    def get_waveform_meta(self) -> Dict:
        """Return VCD header metadata and hierarchical signal definitions for waveform view."""
        return {
            "timescale": self.timescale,
            "date": self.vcd_date,
            "version": self.vcd_version,
            "timeline": {
                "startTime": self.start_cycle,
                "endTime": self.end_cycle,
                "totalTicks": self.total_cycles,
            },
            "signals": self.waveform_signals,
        }

    def _init_wave_state(self, snap_pos: int, target_sids: set) -> Tuple[int, Dict[bytes, Optional[str]]]:
        """Return (file_start_offset, initial_wave_states) from a snapshot index."""
        if snap_pos >= 0:
            _, file_start, snap_dict = self.snapshots[snap_pos]
            non_int_snap = self.non_int_snapshots[snap_pos] if snap_pos < len(self.non_int_snapshots) else {}
            states = {sid: _snapshot_wave_val(sid, snap_dict, non_int_snap) for sid in target_sids}
            return file_start, states
        return self.header_end_offset, {sid: None for sid in target_sids}

    @staticmethod
    def _parse_targeted_value_line(line: bytes, target_sids: set) -> Optional[Tuple[bytes, str]]:
        """Parse a VCD value-change line only when its signal ID is in target_sids."""
        first_byte = line[0]
        if first_byte == 48 or first_byte == 49:  # '0' or '1'
            sid = line[1:]
            if sid in target_sids:
                return sid, ("1" if first_byte == 49 else "0")
            return None
        if first_byte in (98, 66):  # 'b' or 'B'
            space_idx = line.find(b' ', 1)
            if space_idx != -1:
                sid = line[space_idx + 1:]
                if sid in target_sids:
                    return sid, "b" + line[1:space_idx].decode("ascii", errors="replace").lower()
            return None
        if first_byte in (120, 122, 88, 90):  # x, z, X, Z
            sid = line[1:]
            if sid in target_sids:
                return sid, chr(first_byte).lower()
            return None
        if first_byte in (114, 82, 115, 83):  # r, R, s, S
            space_idx = line.find(b' ', 1)
            if space_idx != -1:
                sid = line[space_idx + 1:]
                if sid in target_sids:
                    return sid, chr(first_byte).lower() + line[1:space_idx].decode("ascii", errors="replace")
            return None
        return None

    @staticmethod
    def _bucket_add(
        bmap: Dict[int, List],
        pt_t: int,
        pt_val: str,
        start: int,
        span: int,
        max_buckets: int,
    ) -> None:
        b = min(max_buckets - 1, max(0, int((pt_t - start) * max_buckets / span)))
        entry = bmap.get(b)
        if entry is None:
            bmap[b] = [pt_t, pt_val, 0]
        else:
            entry[1] = pt_val
            entry[2] = 1

    @classmethod
    def _slice_cached_signal(
        cls,
        times: List[int],
        vals: List[str],
        start: int,
        end: int,
        max_buckets: int,
    ) -> Dict:
        """Slice a cached signal's transition arrays for [start, end] with optional bucketing."""
        lo = bisect.bisect_left(times, start)
        hi = bisect.bisect_right(times, end)
        initial = vals[lo - 1] if lo > 0 else None
        count = hi - lo
        if max_buckets > 0 and count > max_buckets * 2:
            span = max(1, end - start)
            bmap: Dict[int, List] = {}
            for i in range(lo, hi):
                cls._bucket_add(bmap, times[i], vals[i], start, span, max_buckets)
            pts = [bmap[k] for k in sorted(bmap)]
            downsampled = True
        else:
            pts = [[times[i], vals[i]] for i in range(lo, hi)]
            downsampled = False
        return {"initial": initial, "transitions": pts, "downsampled": downsampled}

    def _stream_vcd_lines(
        self,
        file_start: int,
        file_end: Optional[int],
        req_seq: Optional[int] = None,
        sid_suffixes: Optional[Tuple[bytes, ...]] = None,
    ):
        """Yield stripped non-empty VCD lines in bounded 4 MB chunks with fast suffix prefilter."""
        CHUNK_SIZE = 4 * 1024 * 1024
        pos = file_start
        leftover = b""

        while True:
            if req_seq is not None and req_seq != self._wave_req_seq:
                return
            if file_end is not None and pos >= file_end:
                if not leftover:
                    break
                chunk = b""
            else:
                req_end = min(pos + CHUNK_SIZE, file_end) if file_end is not None else (pos + CHUNK_SIZE)
                chunk = self._read_chunk(pos, req_end)
                pos += len(chunk)

            if not chunk:
                if leftover:
                    line = leftover.strip()
                    if line and (sid_suffixes is None or line[0] == 35 or line.endswith(sid_suffixes)):
                        yield line
                break

            buf = leftover + chunk
            lines = buf.splitlines(True)
            if lines and not (lines[-1].endswith(b'\n') or lines[-1].endswith(b'\r')):
                leftover = lines.pop()
            else:
                leftover = b""

            for raw_line in lines:
                line = raw_line.strip()
                if not line:
                    continue
                if sid_suffixes is not None and line[0] != 35 and not line.endswith(sid_suffixes):
                    continue
                yield line

    def _cache_wave_signal(self, sid: bytes, entry: Tuple[List[int], List[str]]) -> None:
        """Insert a full-trace signal transition tuple into _wave_sig_cache with LRU eviction."""
        if len(entry[0]) > MAX_CACHED_TRANSITIONS_PER_SIG:
            return
        with self._wave_cache_lock:
            if sid not in self._wave_sig_cache and len(self._wave_sig_cache) >= MAX_WAVE_SIG_CACHE:
                oldest_sid = next(iter(self._wave_sig_cache))
                self._wave_sig_cache.pop(oldest_sid, None)
            self._wave_sig_cache[sid] = entry

    def read_waveform_signals(
        self,
        sids: List[bytes],
        start: int,
        end: int,
        max_buckets: int = 1200,
        req_seq: Optional[int] = None,
    ) -> Dict:
        """Read initial states and transitions for selected signals in [start, end] using snapshots + change bitmap."""
        if not self.cycle_numbers or not sids:
            return {"range": [start, end], "signals": {}}

        target_sids = {sid for sid in sids if sid in self.signal_map}
        if not target_sids:
            return {"range": [start, end], "signals": {}}

        if end < start:
            start, end = end, start

        signals_out: Dict[str, Dict] = {}
        uncached_sids = set()

        with self._wave_cache_lock:
            for sid in target_sids:
                cached = self._wave_sig_cache.get(sid)
                if cached is not None:
                    self._wave_sig_cache.pop(sid)
                    self._wave_sig_cache[sid] = cached
                    times, vals = cached
                    signals_out[sid.decode("ascii", errors="replace")] = self._slice_cached_signal(
                        times, vals, start, end, max_buckets
                    )
                else:
                    uncached_sids.add(sid)

        if not uncached_sids:
            return {"range": [start, end], "signals": signals_out}

        end_idx = bisect.bisect_right(self.cycle_numbers, end) - 1
        if end_idx < 0:
            for sid in uncached_sids:
                signals_out[sid.decode("ascii", errors="replace")] = {
                    "initial": None, "transitions": [], "downsampled": False
                }
            return {"range": [start, end], "signals": signals_out}

        file_end: Optional[int] = (
            self.byte_offsets[end_idx + 1][1]
            if end_idx + 1 < len(self.byte_offsets)
            else None
        )

        snap_pos = bisect.bisect_right(self.snapshot_cycles, start) - 1
        b_start = max(0, snap_pos)
        b_end = max(0, bisect.bisect_right(self.snapshot_cycles, end) - 1)

        # Use 250-cycle change bitmap to skip unchanged blocks altogether
        use_bitmap = (
            bool(self.block_change_masks)
            and len(self.block_change_masks) == len(self.snapshots)
            and all(sid in self._sid_bit_mask for sid in uncached_sids)
        )
        if use_bitmap:
            needed_mask = 0
            for sid in uncached_sids:
                needed_mask |= self._sid_bit_mask[sid]

            first_active_b = None
            last_active_b = None
            for b in range(b_start, b_end + 1):
                if self.block_change_masks[b] & needed_mask:
                    if first_active_b is None:
                        first_active_b = b
                    last_active_b = b

            if first_active_b is None:
                _, init_vals = self._init_wave_state(b_start, uncached_sids)
                for sid in uncached_sids:
                    signals_out[sid.decode("ascii", errors="replace")] = {
                        "initial": init_vals.get(sid),
                        "transitions": [],
                        "downsampled": False,
                    }
                return {"range": [start, end], "signals": signals_out}

            file_start, current_vals = self._init_wave_state(first_active_b, uncached_sids)
            if last_active_b + 1 < len(self.snapshots):
                last_block_end = self.snapshots[last_active_b + 1][1]
                file_end = last_block_end if file_end is None else min(file_end, last_block_end)
        else:
            file_start, current_vals = self._init_wave_state(snap_pos, uncached_sids)

        span = max(1, end - start)
        is_full_trace_scan = (start <= self.start_cycle and end >= self.end_cycle)
        transitions: Dict[bytes, List[List]] = {sid: [] for sid in uncached_sids}
        bucket_maps: Dict[bytes, Dict[int, List]] = {}
        initial_vals: Optional[Dict[bytes, Optional[str]]] = None
        current_time: Optional[int] = None
        sid_suffixes = tuple(uncached_sids) if len(uncached_sids) <= 16 else None

        for line in self._stream_vcd_lines(file_start, file_end, req_seq=req_seq, sid_suffixes=sid_suffixes):
            if line[0] == 35:  # '#'
                try:
                    t = int(line[1:])
                except ValueError:
                    continue
                if initial_vals is None and t >= start:
                    initial_vals = dict(current_vals)
                current_time = t
                if current_time > end:
                    break
                continue

            parsed = self._parse_targeted_value_line(line, uncached_sids)
            if parsed is None:
                continue
            sid, val_str = parsed
            if current_time is None or current_time < start:
                current_vals[sid] = val_str
            elif current_time <= end:
                if current_vals.get(sid) == val_str:
                    continue
                current_vals[sid] = val_str
                if sid in bucket_maps:
                    self._bucket_add(bucket_maps[sid], current_time, val_str, start, span, max_buckets)
                else:
                    pts = transitions[sid]
                    pts.append([current_time, val_str])
                    if max_buckets > 0 and len(pts) > max_buckets * 2:
                        bmap: Dict[int, List] = {}
                        for pt_t, pt_val in pts:
                            self._bucket_add(bmap, pt_t, pt_val, start, span, max_buckets)
                        bucket_maps[sid] = bmap
                        transitions[sid] = []

        if req_seq is not None and req_seq != self._wave_req_seq:
            return {"range": [start, end], "signals": signals_out, "cancelled": True}

        if initial_vals is None:
            initial_vals = dict(current_vals)

        for sid in uncached_sids:
            sid_str = sid.decode("ascii", errors="replace")
            if sid in bucket_maps:
                bmap = bucket_maps[sid]
                pts = [bmap[k] for k in sorted(bmap)]
                downsampled = True
            else:
                pts = transitions[sid]
                downsampled = False
                if is_full_trace_scan and len(pts) <= MAX_CACHED_TRANSITIONS_PER_SIG:
                    self._cache_wave_signal(sid, ([p[0] for p in pts], [p[1] for p in pts]))
            signals_out[sid_str] = {
                "initial": initial_vals.get(sid),
                "transitions": pts,
                "downsampled": downsampled,
            }

        return {"range": [start, end], "signals": signals_out}

    def find_waveform_edge(
        self,
        sid: bytes,
        time_val: int,
        direction: str = "next",
    ) -> Dict:
        """Find the next (> time_val) or previous (< time_val) value change for a signal."""
        if not self.cycle_numbers or sid not in self.signal_map:
            return {"time": None, "value": None}

        with self._wave_cache_lock:
            cached = self._wave_sig_cache.get(sid)
        if cached is not None:
            times, vals = cached
            if direction == "prev":
                idx = bisect.bisect_left(times, time_val) - 1
                return {"time": times[idx], "value": vals[idx]} if idx >= 0 else {"time": None, "value": None}
            idx = bisect.bisect_right(times, time_val)
            return {"time": times[idx], "value": vals[idx]} if idx < len(times) else {"time": None, "value": None}

        target_sids = {sid}
        sid_suffixes = (sid,)
        sid_bit = self._sid_bit_mask.get(sid, 0)
        use_bitmap = (
            sid_bit != 0
            and bool(self.block_change_masks)
            and len(self.block_change_masks) == len(self.snapshots)
        )

        if direction == "prev":
            upper_idx = bisect.bisect_left(self.cycle_numbers, time_val)
            if upper_idx <= 0:
                return {"time": None, "value": None}
            snap_idx = bisect.bisect_right(self.snapshot_cycles, self.cycle_numbers[upper_idx - 1]) - 1
            upper_offset: Optional[int] = (
                self.byte_offsets[upper_idx][1]
                if upper_idx < len(self.byte_offsets)
                else None
            )

            while snap_idx >= -1:
                if use_bitmap and snap_idx >= 0 and not (self.block_change_masks[snap_idx] & sid_bit):
                    upper_offset = self.snapshots[snap_idx][1]
                    snap_idx -= 1
                    continue

                file_start, cur_states = self._init_wave_state(snap_idx, target_sids)
                cur_val = cur_states.get(sid)
                last_hit: Optional[Tuple[int, str]] = None
                cur_t: Optional[int] = None

                for line in self._stream_vcd_lines(file_start, upper_offset, sid_suffixes=sid_suffixes):
                    if line[0] == 35:
                        try:
                            cur_t = int(line[1:])
                        except ValueError:
                            cur_t = None
                        if cur_t is not None and cur_t >= time_val:
                            break
                        continue
                    parsed = self._parse_targeted_value_line(line, target_sids)
                    if parsed is not None and cur_t is not None and cur_t < time_val:
                        _, val_str = parsed
                        if val_str != cur_val:
                            cur_val = val_str
                            last_hit = (cur_t, val_str)

                if last_hit is not None:
                    return {"time": last_hit[0], "value": last_hit[1]}
                if snap_idx < 0:
                    break
                upper_offset = self.snapshots[snap_idx][1]
                snap_idx -= 1

            return {"time": None, "value": None}

        # direction == "next"
        snap_pos = bisect.bisect_right(self.snapshot_cycles, time_val) - 1
        n_blocks = len(self.snapshots)
        if n_blocks > 0:
            b = max(0, snap_pos)
            cur_val_known = False
            cur_val = None
            while b < n_blocks:
                if use_bitmap and not (self.block_change_masks[b] & sid_bit):
                    if not cur_val_known:
                        _, cur_states = self._init_wave_state(b, target_sids)
                        cur_val = cur_states.get(sid)
                        cur_val_known = True
                    b += 1
                    continue

                if not cur_val_known:
                    _, cur_states = self._init_wave_state(b, target_sids)
                    cur_val = cur_states.get(sid)
                    cur_val_known = True

                b_start = self.snapshots[b][1]
                b_end = self.snapshots[b + 1][1] if b + 1 < n_blocks else None
                cur_t: Optional[int] = None
                for line in self._stream_vcd_lines(b_start, b_end, sid_suffixes=sid_suffixes):
                    if line[0] == 35:
                        try:
                            cur_t = int(line[1:])
                        except ValueError:
                            cur_t = None
                        continue
                    parsed = self._parse_targeted_value_line(line, target_sids)
                    if parsed is not None and cur_t is not None:
                        _, val_str = parsed
                        if cur_t <= time_val:
                            cur_val = val_str
                        elif val_str != cur_val:
                            return {"time": cur_t, "value": val_str}
                b += 1
            return {"time": None, "value": None}

        # Fallback when trace has no snapshots
        cur_val = None
        cur_t = None
        for line in self._stream_vcd_lines(self.header_end_offset, None, sid_suffixes=sid_suffixes):
            if line[0] == 35:
                try:
                    cur_t = int(line[1:])
                except ValueError:
                    cur_t = None
                continue
            parsed = self._parse_targeted_value_line(line, target_sids)
            if parsed is not None and cur_t is not None:
                _, val_str = parsed
                if cur_t <= time_val:
                    cur_val = val_str
                elif val_str != cur_val:
                    return {"time": cur_t, "value": val_str}
        return {"time": None, "value": None}


_ROUTER_FIELD_TYPES = frozenset({
    "router_in", "vc_occ", "vc_state", "pipeline", "xbar", "credits", "exp_in", "exp_out"
})
_FLIT_FIELD_TYPES = frozenset({
    "links", "router_in", "vc_state", "pipeline", "xbar", "inject", "eject", "exp_in", "exp_out"
})
_PKT_FIELD_TYPES = frozenset({
    "links", "router_in", "gen", "pipeline", "xbar", "inject", "eject", "exp_in", "exp_out"
})


def _filter_cycle_events(
    events: Dict,
    router: Optional[int] = None,
    flit: Optional[int] = None,
    pkt: Optional[int] = None,
    allowed_types: Optional[set] = None,
    stalls_only: bool = False,
) -> Dict:
    """Filter a single cycle's event dictionary by router, flit, pkt, type, and stall status."""
    out: Dict = {}
    for ev_type, items in events.items():
        if allowed_types is not None and ev_type not in allowed_types:
            continue
        if not items:
            continue

        filtered_items = items
        if stalls_only and ev_type == "pipeline":
            filtered_items = [
                ev for ev in filtered_items
                if ev.get("result") is not None and ev["result"] >= 2
            ]

        if router is not None:
            if ev_type == "links":
                filtered_items = [
                    ev for ev in filtered_items
                    if ev.get("from") == router or ev.get("to") == router
                ]
            elif ev_type in _ROUTER_FIELD_TYPES:
                filtered_items = [ev for ev in filtered_items if ev.get("router") == router]
            else:
                filtered_items = []

        if flit is not None:
            if ev_type in _FLIT_FIELD_TYPES:
                filtered_items = [ev for ev in filtered_items if ev.get("flit") == flit]
            elif ev_type == "gen":
                filtered_items = [
                    ev for ev in filtered_items
                    if ev.get("flit_start", -1) <= flit <= ev.get("flit_end", -1)
                ]
            else:
                filtered_items = []

        if pkt is not None:
            if ev_type in _PKT_FIELD_TYPES:
                filtered_items = [ev for ev in filtered_items if ev.get("pkt") == pkt]
            else:
                filtered_items = []

        if filtered_items:
            out[ev_type] = filtered_items
    return out


def _resolve_path(path: str) -> Optional[str]:
    abs_path = sanitize_path(path)
    if abs_path is None or not os.path.isfile(abs_path):
        return None
    return abs_path


def _get_file_lock(abs_path: str) -> threading.Lock:
    """Return a per-file lock, pruning idle locks outside the active cache."""
    with _cache_lock:
        lock = _file_locks.get(abs_path)
        if lock is not None:
            return lock
        if len(_file_locks) >= 64:
            stale = [
                p for p, lck in _file_locks.items()
                if p not in _vcd_cache and not lck.locked()
            ]
            for p in stale[:32]:
                _file_locks.pop(p, None)
        lock = threading.Lock()
        _file_locks[abs_path] = lock
        return lock


def ensure_vcd_index(abs_path: str) -> None:
    """Consolidated builder: ensures .idx file exists on disk without keeping it in RAM."""
    idx_path = f"{abs_path}.idx"
    try:
        if os.path.isfile(idx_path) and os.path.getmtime(idx_path) >= os.path.getmtime(abs_path):
            return
    except OSError:
        pass

    file_lock = _get_file_lock(abs_path)
    with file_lock:
        idx = VCDIndex(abs_path)
        idx.close()


def _get_index(abs_path: str) -> VCDIndex:
    """Get or create a cached VCDIndex with per-file locking and disk persistence."""
    mtime = os.path.getmtime(abs_path)
    with _cache_lock:
        cached = _vcd_cache.get(abs_path)
        if cached is not None and cached[0] == mtime:
            _vcd_cache.pop(abs_path)
            _vcd_cache[abs_path] = cached
            return cached[1]
    file_lock = _get_file_lock(abs_path)

    with file_lock:
        with _cache_lock:
            cached = _vcd_cache.get(abs_path)
            if cached is not None and cached[0] == mtime:
                return cached[1]
            if cached is not None:
                cached[1].close()
                del _vcd_cache[abs_path]

        new_index = VCDIndex(abs_path)

        with _cache_lock:
            if len(_vcd_cache) >= MAX_CACHE_ENTRIES:
                oldest_path = next(iter(_vcd_cache))
                _, old_idx = _vcd_cache.pop(oldest_path)
                old_idx.close()
            _vcd_cache[abs_path] = (mtime, new_index)
        return new_index


@router.delete("/cache")
def vcd_cache_evict(path: str = Query(...), purge_disk: bool = Query(False)):
    abs_path = _resolve_path(path)
    with _cache_lock:
        if abs_path and abs_path in _vcd_cache:
            _, idx = _vcd_cache.pop(abs_path)
            idx.close()
        if abs_path and purge_disk:
            idx_file = f"{abs_path}.idx"
            if os.path.isfile(idx_file):
                try:
                    os.remove(idx_file)
                except OSError:
                    pass
    return {"ok": True}



@router.get("/meta")
def vcd_meta(path: str = Query(..., description="Relative path to .vcd file")):
    abs_path = _resolve_path(path)
    if not abs_path:
        return {"error": f"File not found or access denied: {path}"}

    if not abs_path.endswith('.vcd') and not abs_path.endswith('.vcd.gz'):
        return {"error": "Not a VCD file"}

    try:
        t0 = time.time()
        index = _get_index(abs_path)
        parse_time = time.time() - t0

        res_data = {
            "topology": {
                "routers": index.routers,
                "nodes": index.nodes,
                "ports": index.ports,
                "vcs": index.vcs,
                "vcBufSize": max(index.vc_buf_size, max(index.peak_vc_occ.values(), default=0)),
                "k": index.k,
                "n": 2,
                "type": index.topology_type,
                "networkFile": index.network_file,
            },
            "traffic": index.traffic_pattern,
            "timeline": {
                "startCycle": index.start_cycle,
                "endCycle": index.end_cycle,
                "totalCycles": index.total_cycles,
                "ticks": index.time_tick_displays,
            },
            "activityMap": index.activity,
            "traceSchema": index.get_trace_schema(),
            "stallHotspots": index.get_stall_hotspots(),
            "linkUtilization": index.get_link_utilization(),
            "parseTimeMs": round(parse_time * 1000, 1),
        }
        return Response(content=_dumps_bytes(res_data), media_type="application/json")
    except Exception as e:
        return {"error": str(e)}


@router.get("/cycles")
def vcd_cycles(
    path: str = Query(..., description="Relative path to .vcd file"),
    start: int = Query(0, description="Start cycle (inclusive)"),
    end: int = Query(100, description="End cycle (inclusive)"),
    router: Optional[int] = Query(None, description="Optional router ID filter"),
    flit: Optional[int] = Query(None, description="Optional flit ID filter"),
    pkt: Optional[int] = Query(None, description="Optional packet ID filter"),
    types: Optional[str] = Query(None, description="Comma-separated event types filter"),
    stalls_only: bool = Query(False, description="Only include pipeline stall events (result >= 2)"),
):
    abs_path = _resolve_path(path)
    if not abs_path:
        return {"error": f"File not found or access denied: {path}"}

    max_range = 500
    if end - start > max_range:
        end = start + max_range

    allowed_types = None
    if types:
        allowed_types = {t.strip() for t in types.split(",") if t.strip() in ALL_EVENT_TYPES}

    try:
        t0 = time.time()
        index = _get_index(abs_path)
        cycles = index.read_cycles_filtered(
            start,
            end,
            router=router,
            flit=flit,
            pkt=pkt,
            allowed_types=allowed_types,
            stalls_only=stalls_only,
        )
        read_time = time.time() - t0

        res_data = {
            "range": [start, end],
            "cycles": cycles,
            "cycleCount": len(cycles),
            "readTimeMs": round(read_time * 1000, 1),
        }
        return Response(content=_dumps_bytes(res_data), media_type="application/json")
    except Exception as e:
        return {"error": str(e)}


@router.get("/summary")
def vcd_summary(
    path: str = Query(..., description="Relative path to .vcd or .vcd.gz file"),
    top_n: int = Query(15, ge=1, le=50, description="Number of peak active cycles to return"),
):
    abs_path = _resolve_path(path)
    if not abs_path:
        return {"error": f"File not found or access denied: {path}"}

    if not abs_path.endswith('.vcd') and not abs_path.endswith('.vcd.gz'):
        return {"error": "Not a VCD file"}

    try:
        t0 = time.time()
        index = _get_index(abs_path)
        summary = index.get_summary(top_n=top_n)
        summary["parseTimeMs"] = round((time.time() - t0) * 1000, 1)
        return Response(content=_dumps_bytes(summary), media_type="application/json")
    except Exception as e:
        return {"error": str(e)}


@router.get("/flit-route")
def vcd_flit_route(path: str = Query(...), flit: int = Query(...)):
    abs_path = _resolve_path(path)
    if not abs_path:
        return {"error": "File not found"}
    index = _get_index(abs_path)
    route = index.flit_routes.get(flit, [])
    return {"flit": flit, "route": route}


@router.get("/flit-trace")
def vcd_flit_trace(
    path: str = Query(...),
    flit: Optional[int] = Query(None),
    pkt: Optional[int] = Query(None),
    max_cycles: int = Query(200, ge=1, le=500),
):
    abs_path = _resolve_path(path)
    if not abs_path:
        return {"error": f"File not found or access denied: {path}"}
    if flit is None and pkt is None:
        return {"error": "Provide either flit or pkt query parameter"}
    try:
        index = _get_index(abs_path)
        trace = index.get_flit_trace(flit=flit, pkt=pkt, max_cycles=max_cycles)
        return Response(content=_dumps_bytes(trace), media_type="application/json")
    except Exception as e:
        return {"error": str(e)}


@router.get("/waveform/meta")
def vcd_waveform_meta(path: str = Query(..., description="Relative path to .vcd or .vcd.gz file")):
    abs_path = _resolve_path(path)
    if not abs_path:
        return {"error": f"File not found or access denied: {path}"}
    if not abs_path.endswith('.vcd') and not abs_path.endswith('.vcd.gz'):
        return {"error": "Not a VCD file"}
    try:
        t0 = time.time()
        index = _get_index(abs_path)
        meta = index.get_waveform_meta()
        meta["parseTimeMs"] = round((time.time() - t0) * 1000, 1)
        return Response(content=_dumps_bytes(meta), media_type="application/json")
    except Exception as e:
        return {"error": str(e)}


@router.get("/waveform/data")
def vcd_waveform_data(
    path: str = Query(..., description="Relative path to .vcd or .vcd.gz file"),
    signals: List[str] = Query(..., description="VCD signal short IDs (repeated param or comma-separated)"),
    start: int = Query(0, description="Start timestamp (inclusive)"),
    end: int = Query(100, description="End timestamp (inclusive)"),
    max_buckets: int = Query(1200, ge=0, le=5000, description="Max bucket points per signal when zoomed out (0 disables)"),
):
    abs_path = _resolve_path(path)
    if not abs_path:
        return {"error": f"File not found or access denied: {path}"}
    try:
        t0 = time.time()
        index = _get_index(abs_path)
        sids: List[bytes] = []
        for item in signals:
            b_item = item.encode("ascii", errors="ignore")
            if b_item in index.signal_map:
                sids.append(b_item)
            elif "," in item:
                for part in item.split(","):
                    if part:
                        sids.append(part.encode("ascii", errors="ignore"))
        with index._wave_cache_lock:
            index._wave_req_seq += 1
            req_seq = index._wave_req_seq
        data = index.read_waveform_signals(sids, start, end, max_buckets=max_buckets, req_seq=req_seq)
        data["readTimeMs"] = round((time.time() - t0) * 1000, 1)
        return Response(content=_dumps_bytes(data), media_type="application/json")
    except Exception as e:
        return {"error": str(e)}


@router.get("/waveform/edge")
def vcd_waveform_edge(
    path: str = Query(..., description="Relative path to .vcd or .vcd.gz file"),
    sid: str = Query(..., description="VCD signal short ID"),
    time_val: int = Query(..., alias="time", description="Reference timestamp"),
    direction: str = Query("next", pattern="^(next|prev)$"),
):
    abs_path = _resolve_path(path)
    if not abs_path:
        return {"error": f"File not found or access denied: {path}"}
    try:
        index = _get_index(abs_path)
        res = index.find_waveform_edge(sid.encode("ascii", errors="ignore"), time_val, direction=direction)
        return Response(content=_dumps_bytes(res), media_type="application/json")
    except Exception as e:
        return {"error": str(e)}