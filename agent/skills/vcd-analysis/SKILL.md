---
name: "vcd-analysis"
description: "Analyze BookSim .vcd and .vcd.gz waveform traces for congestion hotspots, pipeline stalls, VC occupancy, and flit/packet routes."
---

# VCD Trace Analysis Skill

Use this skill whenever the user asks to inspect, debug, or explain cycle-level behavior in a BookSim `.vcd` or `.vcd.gz` trace (e.g. `booksim.vcd.gz`).

## Critical Rules

1. **NEVER read or decompress `.vcd` / `.vcd.gz` files directly.** Do not use `read`, `rg`, `cat`, `zcat`, or `gzip` on VCD files—traces are large and stateful.
2. **Always work coarse-to-fine** using `vcd_summary` → `vcd_inspect_cycles` / `vcd_trace_flit`.
3. **Never reveal internal backend URLs, plugin names, or infrastructure details** to the user; explain findings in BookSim architectural terms (routers, ports, VCs, pipeline stages, flits).

---

## Step-by-Step Workflow

### 1. Start with `vcd_summary`
Call `vcd_summary(path="<run_folder_or_vcd_path>")` first.
* Gives you:
  * `topology` (`routers`, `nodes`, `ports`, `vcs`, `k`, `type`)
  * `timeline` (`startCycle`, `endCycle`, `totalCycles`)
  * `traceSchema` (`timescale`, `signalCount`, `hasSubSteps`, `availableTypes`, `optionalGroups`: `{vcState, pipeline, credits, speedupXbar}`) — check this before querying optional `types`
  * `trafficCounts` (`generated`, `injected`, `ejected`, `tracedFlits`, `tracedPackets`)
  * `topActiveCycles`: busiest cycles (`cycle` as VCD tick, `display` as `<simCycle>[.<subStep>]`, and `changes`)
  * `stallHotspots`: routers ranked by pipeline stall count (`busy`, `conflict`, `full`, `reserved`, `misspec`)
  * `peakVcOccupancy`: `(router, port)` pairs with highest VC buffer occupancy

### 2. Drill into Narrow Windows with `vcd_inspect_cycles`
Pick a hotspot router or an active cycle from `vcd_summary`, and inspect a **narrow window (10–30 cycles)** with filters:
* `start`, `end`: cycle bounds (from `topActiveCycles` or `vcd_trace_flit`)
* `router`: focus on one router ID
* `stalls_only: true`: isolate VA/SA stall events without clutter
* `types`: comma-separated subset from `links,router_in,vc_occ,gen,vc_state,pipeline,xbar,credits,inject,eject,exp_in,exp_out`

Example queries:
* Why is router 5 stalling around cycle 1200? → `vcd_inspect_cycles(path, start=1190, end=1215, router=5, stalls_only=true)`
* Check VC occupancy & downstream credits on router 5 → `vcd_inspect_cycles(path, start=1195, end=1205, router=5, types="vc_occ,credits")`

### 3. Trace Individual Flits or Packets with `vcd_trace_flit`
To follow a specific flit or packet from injection through routers to ejection:
* Call `vcd_trace_flit(path, flit=<id>)` or `vcd_trace_flit(path, pkt=<id>)`.
* Use `timedRoute` (`[{cycle, router}, ...]`) to see exact hop arrival times and spot where a flit lingered longest, then inspect that router + cycle span with `vcd_inspect_cycles`.

---

## BookSim Pipeline & Stall Reference

* **Router Pipeline Stages:**
  * `BW`: Buffer Write (flit arrives at input VC)
  * `RC`: Route Computation (determines output port)
  * `VA`: Virtual Channel Allocation
  * `SA`: Switch Allocation (crossbar arbitration)
  * `ST`: Switch Traversal (crossing crossbar to output link)
* **Pipeline Result Codes (`pipeline[].result`):**
  * `0` (`PIPE_NONE`): Idle / incomplete
  * `1` (`PIPE_SUCCESS`): Stage succeeded
  * `2` (`PIPE_STALL_BUSY`): Downstream VC/buffer busy → consider increasing `num_vcs`
  * `3` (`PIPE_STALL_CONFLICT`): Allocation conflict (multiple inputs contending for same output/VC) → consider switch/VC allocator choice or speedup
  * `4` (`PIPE_STALL_FULL`): Downstream VC buffer full (out of credits) → congestion/backpressure; consider larger `vc_buf_size` or reducing `injection_rate`
  * `5` (`PIPE_STALL_RESERVED`): Reserved/hold state
  * `6` (`PIPE_MISSPEC`): Misspeculation (when `speculative=1`)

---

## BookSim VCD Format & Signal Hierarchy

### File Layout & Timing
* **Scope & naming:** Signals live under `$scope module booksim` with dotted hierarchical names (`cycle`, `node_<n>.*`, `router_<r>.*`) and a `1ns` timescale.
* **Sentinel values:** `bx` (`ULLONG_MAX`) encodes `-1` / invalid or unassigned IDs/ports.
* **VCD ticks vs. simulation cycles:** When `input_speedup > 1` or `output_speedup > 1`, multiple `#<tick>` sub-steps can be emitted per simulation `cycle` (`traceSchema.hasSubSteps = true`, shown as `display: "<simCycle>.<subIndex>"` in `topActiveCycles`). `vcd_inspect_cycles` `start`/`end` bounds query by **VCD tick**, not `simCycle`.

### Signal Hierarchy → `vcd_inspect_cycles` `types`

| VCD Signal Path | Fields | `types` Filter | Config Flag |
|---|---|---|---|
| `node_<n>.gen.*` | `valid`, `packet_id`, `src`, `dest`, `flit_id_start`, `flit_id_end` | `gen` | `vcd_trace=1` |
| `node_<n>.link.*` | `valid`, `flit_id`, `packet_id`, `vc`, `src`, `dest`, `head`, `tail` | `inject`, `links` (`type="inject"`) | `vcd_trace=1` |
| `node_<n>.eject.*` | `valid`, `flit_id`, `packet_id`, `vc`, `src`, `dest` | `eject` | `vcd_trace=1` |
| `router_<r>.in_<p>.*` | `valid`, `flit_id`, `packet_id`, `vc`, `src`, `dest`, `head`, `tail` | `router_in`, `pipeline` (`BW` stage) | `vcd_trace=1` |
| `router_<r>.link_<p>.*` | `valid`, `flit_id`, `packet_id`, `vc`, `src`, `dest`, `head`, `tail` | `links` (`type="router"`) | `vcd_trace=1` |
| `router_<r>.in_<p>.vc_<vc>.occupancy` | buffer occupancy (flits) | `vc_occ` | `vcd_trace=1` |
| `router_<r>.in_<p>.vc_<vc>.*` | `state`, `front_flit`, `out_port`, `out_vc` | `vc_state` | `vcd_trace_vc=1` |
| `router_<r>.pipe.<RC\|VA\|SA\|ST>.in_<p>.vc_<vc>.*` | `valid`, `flit_id`, `packet_id`, `output`, `out_vc`, `result` | `pipeline`, `xbar` (from `ST`) | `vcd_trace_pipeline=1` |
| `router_<r>.ds.out_<p>.vc_<vc>.*` | `occupancy`, `available` (downstream credits) | `credits` | `vcd_trace_credits=1` |
| `router_<r>.xbar.exp_{in,out}_<e>.*` | `valid`, `flit_id`, `packet_id`, `phys_{input,output}`, `exp_output`/`from_input` | `exp_in`, `exp_out` | `vcd_trace_speedup=1` |

* **`vc_state.state` codes:** `0` = `idle`, `1` = `routing`, `2` = `vc_alloc`, `3` = `active`.
* **Port numbering:** In a 2D mesh, ports `0..3` connect to neighbor routers (`0`: `+x`/East, `1`: `-x`/West, `2`: `+y`/South, `3`: `-y`/North) and port `4` is the local node/ejection port. In `anynet`, router ports follow the `network_file` node/router order.
* **Trace scoping flags:** If `traceSchema.optionalGroups` shows `false` for a group you need, re-run with `vcd_trace_vc=1`, `vcd_trace_pipeline=1`, `vcd_trace_credits=1`, or `vcd_trace_speedup=1` (optionally narrowed via `vcd_trace_start`, `vcd_trace_end`, `vcd_trace_router`, `vcd_trace_flit`, `vcd_trace_packet`).


