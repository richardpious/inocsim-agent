from routes.vcd_routes import VCDIndex, ensure_vcd_index, _vcd_cache


def test_vcd_index_synthetic(tmp_path):
    """
    Test VCDIndex parser on a lightweight synthetic VCD file.
    Tests header parsing, signal maps, and cycle index.
    """
    sample_vcd = """$date
   Tue Oct 13 12:00:00 2026
$end
$version
   BookSim VCD Generator
$end
$timescale
   1ns
$end
$scope module top $end
$var wire 1 ! clk $end
$var wire 32 " router_0.in_0.vc_0.flit_id $end
$var wire 32 # router_0.in_1.vc_0.flit_id $end
$upscope $end
$enddefinitions $end
#0
$dumpvars
0!
b0 "
b0 #
$end
#1000
1!
b101 "
#2000
0!
b101 #
"""
    vcd_file = tmp_path / "sample.vcd"
    vcd_file.write_text(sample_vcd)

    index = VCDIndex(str(vcd_file))

    # Verify signals mapped
    assert b"!" in index.signal_map
    assert index.signal_map[b"!"] == "clk"
    assert b'"' in index.signal_map
    assert "router_0.in_0.vc_0.flit_id" in index.signal_map[b'"']

    # Verify topology derived counts
    assert index.routers >= 1
    assert index.ports >= 1

    # Verify timestamps captured
    assert len(index.byte_offsets) >= 2

    # Verify read_cycles works on plain file
    cycles = index.read_cycles(0, 2000)
    assert 0 in cycles
    assert 1000 in cycles
    assert 2000 in cycles
    index.close()


def test_vcd_gzip_and_read_cycles(tmp_path):
    import gzip

    sample_vcd = """$date
   Tue Oct 13 12:00:00 2026
$end
$version
   BookSim VCD Generator
$end
$timescale
   1ns
$end
$scope module top $end
$var wire 1 ! clk $end
$var wire 32 " router_0.in_0.vc_0.flit_id $end
$var wire 32 # router_0.in_1.vc_0.flit_id $end
$upscope $end
$enddefinitions $end
#0
$dumpvars
0!
b0 "
b0 #
$end
#1000
1!
b101 "
#2000
0!
b101 #
"""
    vcd_gz_file = tmp_path / "sample.vcd.gz"
    with gzip.open(vcd_gz_file, "wb") as f:
        f.write(sample_vcd.encode("ascii"))

    index_gz = VCDIndex(str(vcd_gz_file))

    # Verify signal map and topology match
    assert index_gz.signal_map[b"!"] == "clk"
    assert "router_0.in_0.vc_0.flit_id" in index_gz.signal_map[b'"']
    assert index_gz.routers >= 1

    # Verify random access read_cycles from indexed gzip
    cycles_gz = index_gz.read_cycles(0, 2000)
    assert 0 in cycles_gz
    assert 1000 in cycles_gz
    assert 2000 in cycles_gz

    # Test seek to specific range
    cycles_subset = index_gz.read_cycles(1000, 1000)
    assert 1000 in cycles_subset
    assert 0 not in cycles_subset
    assert 2000 not in cycles_subset

    index_gz.close()


def test_ensure_vcd_index_creates_disk_file_without_ram_cache(tmp_path):
    import os

    sample_vcd = """$date
   Tue Oct 13 12:00:00 2026
$end
$version
   BookSim VCD Generator
$end
$timescale
   1ns
$end
$scope module top $end
$var wire 1 ! clk $end
$upscope $end
$enddefinitions $end
#0
$dumpvars
0!
$end
#100
1!
"""
    vcd_file = tmp_path / "run_test.vcd"
    vcd_file.write_text(sample_vcd)
    abs_vcd = str(vcd_file)
    idx_file = f"{abs_vcd}.idx"

    assert not os.path.exists(idx_file)
    initial_cache_keys = set(_vcd_cache.keys())

    # Run ensure_vcd_index
    ensure_vcd_index(abs_vcd)

    # Verify .idx file exists on disk
    assert os.path.isfile(idx_file)

    # Verify it was NOT added to _vcd_cache in RAM
    assert abs_vcd not in _vcd_cache
    assert set(_vcd_cache.keys()) == initial_cache_keys


def _write_rich_vcd_gz(gz_path):
    import gzip

    sample_vcd = """$date
   Fri Nov 27 12:00:00 2026
$end
$version
   BookSim architectural VCD tracer
$end
$timescale
   1ns
$end
$scope module top $end
$var wire 32 ! cycle $end
$var wire 1 " node_0.gen.valid $end
$var wire 32 # node_0.gen.packet_id $end
$var wire 32 $ node_0.gen.src $end
$var wire 32 % node_0.gen.dest $end
$var wire 32 & node_0.gen.flit_id_start $end
$var wire 32 ' node_0.gen.flit_id_end $end
$var wire 1 ( node_0.link.valid $end
$var wire 32 ) node_0.link.flit_id $end
$var wire 32 * node_0.link.packet_id $end
$var wire 1 + node_1.eject.valid $end
$var wire 32 , node_1.eject.flit_id $end
$var wire 32 - node_1.eject.packet_id $end
$var wire 1 . router_0.link_0.valid $end
$var wire 32 / router_0.link_0.flit_id $end
$var wire 32 0 router_0.link_0.packet_id $end
$var wire 1 1 router_1.link_0.valid $end
$var wire 32 2 router_1.link_0.flit_id $end
$var wire 32 3 router_1.link_0.packet_id $end
$var wire 32 4 router_0.in_0.vc_0.occupancy $end
$var wire 1 5 router_0.pipe.SA.in_0.vc_0.valid $end
$var wire 32 6 router_0.pipe.SA.in_0.vc_0.flit_id $end
$var wire 32 7 router_0.pipe.SA.in_0.vc_0.packet_id $end
$var wire 3 8 router_0.pipe.SA.in_0.vc_0.result $end
$var wire 1 9 router_1.pipe.VA.in_0.vc_0.valid $end
$var wire 32 : router_1.pipe.VA.in_0.vc_0.flit_id $end
$var wire 32 ; router_1.pipe.VA.in_0.vc_0.packet_id $end
$var wire 3 < router_1.pipe.VA.in_0.vc_0.result $end
$upscope $end
$enddefinitions $end
#0
$dumpvars
b0 !
0"
0(
0+
0.
01
b0 4
05
b0 8
09
b0 <
$end
#10
b1010 !
1"
b111 #
b0 $
b1 %
b101010 &
b101010 '
1(
b101010 )
b111 *
b11 4
15
b101010 6
b111 7
b100 8
#20
b10100 !
0"
0(
1.
b101010 /
b111 0
b1111111111111111111111111111111111111111111111111111111111111111 4
05
19
b101010 :
b111 ;
b10 <
#30
b11110 !
0.
09
11
b101010 2
b111 3
1+
b101010 ,
b111 -
"""
    with gzip.open(gz_path, "wb") as f:
        f.write(sample_vcd.encode("ascii"))


def test_vcd_summary_filters_and_flit_trace(tmp_path, client, monkeypatch):
    import routes.vcd_routes as vcd_routes_mod

    vcd_gz = tmp_path / "rich.vcd.gz"
    _write_rich_vcd_gz(vcd_gz)

    # Allow TestClient requests to resolve our tmp_path trace
    monkeypatch.setattr(
        vcd_routes_mod,
        "sanitize_path",
        lambda p, must_exist=True: str(vcd_gz) if p == "rich.vcd.gz" else None,
    )

    # 1. Summary endpoint (builds .idx with v3 fields)
    resp = client.get("/api/vcd/summary?path=rich.vcd.gz&top_n=5")
    assert resp.status_code == 200
    summary = resp.json()
    assert summary["timeline"]["startCycle"] == 0
    assert summary["timeline"]["endCycle"] == 30
    assert summary["trafficCounts"]["generated"] == 1
    assert summary["trafficCounts"]["injected"] == 1
    assert summary["trafficCounts"]["ejected"] == 1
    assert summary["trafficCounts"]["tracedFlits"] == 1
    assert summary["trafficCounts"]["tracedPackets"] == 1
    assert summary["traceSchema"] == {
        "timescale": "1ns",
        "signalCount": 28,
        "hasSubSteps": False,
        "availableTypes": ["links", "vc_occ", "gen", "pipeline", "inject", "eject"],
        "optionalGroups": {
            "vcState": False,
            "pipeline": True,
            "credits": False,
            "speedupXbar": False,
        },
    }

    # Verify stall hotspots (router 0: 1 full stall at #10, not double-counted at #20; router 1: 1 busy stall at #20)
    by_router = {item["router"]: item for item in summary["stallHotspots"]}
    assert by_router[0]["full"] == 1
    assert by_router[0]["total"] == 1
    assert by_router[1]["busy"] == 1
    assert by_router[1]["total"] == 1

    # Verify sentinel ULLONG_MAX ignored for occupancy (max should be 3, not 2^64-1)
    assert summary["peakVcOccupancy"][0] == {"router": 0, "port": 0, "maxOcc": 3}

    # Verify cumulative link utilization (router 0 -> router 1 active on 1 of 4 ticks = 0.25)
    assert summary["linkUtilization"] == [{"from": 0, "to": 1, "count": 1, "utilization": 0.25}]

    # 2. Reload from .idx disk cache after evicting RAM cache
    client.delete("/api/vcd/cache?path=rich.vcd.gz")
    resp_cached = client.get("/api/vcd/summary?path=rich.vcd.gz")
    assert resp_cached.status_code == 200
    assert resp_cached.json()["stallHotspots"] == summary["stallHotspots"]
    assert resp_cached.json()["traceSchema"] == summary["traceSchema"]
    assert resp_cached.json()["linkUtilization"] == summary["linkUtilization"]

    resp_meta = client.get("/api/vcd/meta?path=rich.vcd.gz")
    assert resp_meta.status_code == 200
    meta_json = resp_meta.json()
    assert meta_json["linkUtilization"] == summary["linkUtilization"]
    assert meta_json["stallHotspots"] == summary["stallHotspots"]
    assert meta_json["traceSchema"] == summary["traceSchema"]

    # 3. Filtered cycles: router=0 & stalls_only=true
    resp_r0 = client.get("/api/vcd/cycles?path=rich.vcd.gz&start=0&end=30&router=0&stalls_only=true&types=pipeline")
    assert resp_r0.status_code == 200
    cyc_r0 = resp_r0.json()["cycles"]
    assert list(cyc_r0.keys()) == ["10"]
    assert len(cyc_r0["10"]["pipeline"]) == 1
    assert cyc_r0["10"]["pipeline"][0]["result"] == 4

    # 4. Flit route backwards compatibility + flit-trace by flit and pkt
    resp_route = client.get("/api/vcd/flit-route?path=rich.vcd.gz&flit=42")
    assert resp_route.status_code == 200
    assert resp_route.json()["route"] == [0, 1]

    resp_trace_flit = client.get("/api/vcd/flit-trace?path=rich.vcd.gz&flit=42")
    assert resp_trace_flit.status_code == 200
    trace_flit = resp_trace_flit.json()
    assert trace_flit["timedRoute"] == [{"cycle": 10, "router": 0}, {"cycle": 30, "router": 1}]
    assert trace_flit["inject"] == {"cycle": 10, "node": 0}
    assert trace_flit["eject"] == {"cycle": 30, "node": 1}
    assert trace_flit["routerTimeline"] == [
        {"router": 0, "enterCycle": None, "exitCycle": 20},
        {"router": 1, "enterCycle": None, "exitCycle": 30},
    ]
    assert "10" in trace_flit["events"]

    resp_trace_pkt = client.get("/api/vcd/flit-trace?path=rich.vcd.gz&pkt=7")
    assert resp_trace_pkt.status_code == 200
    assert resp_trace_pkt.json()["flits"] == [42]
    assert len(resp_trace_pkt.json()["timedRoute"]) == 2


def test_vcd_waveform_hierarchy_gz_and_edges(tmp_path, client, monkeypatch):
    import gzip
    import os
    import routes.vcd_routes as vcd_routes_mod

    lines = [
        "$date",
        "   Mon Dec 01 10:30:00 2026",
        "$end",
        "$timescale",
        "   10ns",
        "$end",
        "$scope module top $end",
        "$var wire 1 ! clk $end",
        "$scope module core $end",
        "$var reg 8 \" bus [7:0] $end",
        "$var wire 8 \" bus_alias $end",
        "$var real 64 # temp $end",
        "$var wire 1 , comma_sig $end",
        "$upscope $end",
        "$upscope $end",
        "$enddefinitions $end",
        "#0",
        "$dumpvars",
        "0!",
        "bx \"",
        "r1.5 #",
        "0,",
        "$end",
    ]
    # Emit >260 ticks to cross the 250-tick snapshot boundary with x/z/real states
    for i in range(1, 270):
        t = i * 10
        lines.append(f"#{t}")
        lines.append(f"{i % 2}!")
        if i == 2:
            lines.append("z!")
        elif i == 5:
            lines.append("b10101100 \"")
        elif i == 252:
            lines.append("b1x0z \"")
            lines.append("r2.75 #")
            lines.append("1,")
        elif i == 260:
            lines.append("b11111111 \"")

    gz_path = tmp_path / "wave_test.vcd.gz"
    with gzip.open(gz_path, "wb") as f:
        f.write("\n".join(lines).encode("ascii"))

    monkeypatch.setattr(
        vcd_routes_mod,
        "sanitize_path",
        lambda p, must_exist=True: str(gz_path) if p == "wave_test.vcd.gz" else None,
    )

    # 1. Waveform meta parses nested scopes, timescale, and aliases without extracting .gz
    resp_meta = client.get("/api/vcd/waveform/meta?path=wave_test.vcd.gz")
    assert resp_meta.status_code == 200
    meta = resp_meta.json()
    assert meta["timescale"] == "10ns"
    assert not os.path.exists(tmp_path / "wave_test.vcd")

    sigs = {s["fullName"]: s for s in meta["signals"]}
    assert sigs["top.clk"]["sid"] == "!"
    assert sigs["top.core.bus[7:0]"]["width"] == 8
    assert sigs["top.core.bus[7:0]"]["scope"] == ["top", "core"]
    assert sigs["top.core.bus_alias"]["sid"] == '"'
    assert sigs["top.core.temp"]["type"] == "real"

    # 2. Reload from .idx disk cache and query past snapshot boundary (t=2530..2620)
    client.delete("/api/vcd/cache", params={"path": "wave_test.vcd.gz"})
    resp_data = client.get(
        "/api/vcd/waveform/data",
        params={"path": "wave_test.vcd.gz", "signals": ["!", '"', "#", ","], "start": 2530, "end": 2620, "max_buckets": 0},
    )
    assert resp_data.status_code == 200
    wdata = resp_data.json()
    assert wdata["signals"]['"']["initial"] == "b1x0z"
    assert wdata["signals"]["#"]["initial"] == "r2.75"
    assert wdata["signals"][","]["initial"] == "1"
    assert [2600, "b11111111"] in wdata["signals"]['"']["transitions"]

    # 3. Verify z state at t=20 and downsampling when max_buckets is small
    resp_early = client.get(
        "/api/vcd/waveform/data",
        params={"path": "wave_test.vcd.gz", "signals": "!", "start": 0, "end": 2600, "max_buckets": 20},
    )
    assert resp_early.status_code == 200
    assert resp_early.json()["signals"]["!"]["downsampled"] is True

    resp_z = client.get(
        "/api/vcd/waveform/data",
        params={"path": "wave_test.vcd.gz", "signals": "!", "start": 15, "end": 35, "max_buckets": 0},
    )
    assert resp_z.status_code == 200
    assert [20, "z"] in resp_z.json()["signals"]["!"]["transitions"]

    # 4. Edge navigation (next and prev)
    resp_next = client.get(
        "/api/vcd/waveform/edge",
        params={"path": "wave_test.vcd.gz", "sid": '"', "time": 60, "direction": "next"},
    )
    assert resp_next.status_code == 200
    assert resp_next.json()["time"] == 2520

    resp_prev = client.get(
        "/api/vcd/waveform/edge",
        params={"path": "wave_test.vcd.gz", "sid": '"', "time": 2600, "direction": "prev"},
    )
    assert resp_prev.status_code == 200
    assert resp_prev.json()["time"] == 2520

    # 5. Verify 250-cycle change bitmap skips unchanged blocks, full-trace scan caches, and fallback works
    idx = vcd_routes_mod._get_index(str(gz_path))
    assert len(idx.block_change_masks) == len(idx.snapshots)
    assert idx.find_waveform_edge(b'"', 2600, "prev")["time"] == 2520
    assert idx.find_waveform_edge(b'"', 60, "next")["time"] == 2520

    # Full-trace read populates _wave_sig_cache
    idx._wave_sig_cache.clear()
    full_res = idx.read_waveform_signals([b'"', b","], 0, 2690, max_buckets=0)
    assert [2600, "b11111111"] in full_res["signals"]['"']["transitions"]
    assert b'"' in idx._wave_sig_cache
    assert b"," in idx._wave_sig_cache

    # Windowed read skipping unchanged blocks via bitmap (b',' never changed in [100..2000])
    idx._wave_sig_cache.clear()
    skip_res = idx.read_waveform_signals([b","], 100, 2000, max_buckets=0)
    assert skip_res["signals"][","]["initial"] == "0"
    assert skip_res["signals"][","]["transitions"] == []

    # Cooperative cancellation when req_seq is superseded
    idx._wave_req_seq = 99
    cancelled_res = idx.read_waveform_signals([b"!"], 0, 2600, max_buckets=0, req_seq=1)
    assert cancelled_res.get("cancelled") is True


def test_vcd_meta_traffic_pattern(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import routes.vcd_routes as vcd_routes_mod

    sample_vcd = """$date
   Tue Oct 13 12:00:00 2026
$end
$version
   BookSim VCD Generator
$end
$timescale
   1ns
$end
$scope module top $end
$var wire 1 ! clk $end
$var wire 32 " router_0.in_0.vc_0.flit_id $end
$upscope $end
$enddefinitions $end
#0
$dumpvars
0!
b0 "
$end
#1000
1!
b101 "
"""
    run_dir = tmp_path / "run_1"
    run_dir.mkdir()
    (run_dir / "config.cfg").write_text("topology = mesh;\nk = 4;\ntraffic = transpose;\n")
    vcd_path = run_dir / "booksim.vcd"
    vcd_path.write_text(sample_vcd)

    monkeypatch.setattr(
        vcd_routes_mod,
        "sanitize_path",
        lambda p, must_exist=True: str(vcd_path) if p == "run_1/booksim.vcd" else None,
    )
    vcd_routes_mod._vcd_cache.clear()

    app = FastAPI()
    app.include_router(vcd_routes_mod.router)
    client = TestClient(app)

    resp = client.get("/api/vcd/meta", params={"path": "run_1/booksim.vcd"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["traffic"] == "transpose"

    # When traffic is omitted from config.cfg, it should fall back to "uniform"
    (run_dir / "config.cfg").write_text("topology = mesh;\nk = 4;\n")
    vcd_routes_mod._vcd_cache.clear()
    resp_missing = client.get("/api/vcd/meta", params={"path": "run_1/booksim.vcd"})
    assert resp_missing.status_code == 200
    assert resp_missing.json()["traffic"] == "uniform"




