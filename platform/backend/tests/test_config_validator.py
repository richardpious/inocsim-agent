import json
import os

import pytest

from agent_harness.tools import ToolContext, execute_tool
from models.config_validator import validate_booksim_config
from paths import get_project_root


def test_valid_configs_and_booksim_syntax_features():
    cfg = """
    // Valid torus config with brace array, dual-typed field, and scientific notation
    topology = torus;
    k = 4; n = 2;
    routing_function = dim_order;
    num_vcs = 2;
    vc_buf_size = 8;
    injection_rate = 1e-1;
    fail_seed = time;
    packet_size = {1,2};
    sample_period = 1000;
    """
    res = validate_booksim_config(cfg, project_root=get_project_root())
    assert res["valid"] is True
    assert res["errors"] == []
    assert res["warnings"] == []


def test_syntax_errors_and_warnings():
    cfg = """
    % invalid comment
    /* block comment */
    k = ;
    topology = "mesh";
    num_vcs = 4;
    num_vcs = 8;
    n = 2
    """
    res = validate_booksim_config(cfg, project_root=get_project_root())
    assert res["valid"] is False
    msgs = " | ".join(e["message"] for e in res["errors"])
    assert "'%'" in msgs
    assert "/* ... */" in msgs
    assert "Missing value for parameter 'k'" in msgs
    assert "quoted string" in msgs
    assert "Missing trailing ';'" in msgs
    assert any("Duplicate assignment for 'num_vcs'" in w["message"] for w in res["warnings"])


def test_schema_type_and_semantic_rules(tmp_path):
    root = get_project_root()

    # Unknown param + type mismatch
    res_schema = validate_booksim_config("bogus_param = 1;\nk = 4.5;\n", project_root=root)
    assert res_schema["valid"] is False
    fields = {e["field"] for e in res_schema["errors"]}
    assert "bogus_param" in fields
    assert "k" in fields

    # Unknown topology
    res_topo = validate_booksim_config("topology = hypercube;\n", project_root=root)
    assert res_topo["valid"] is False
    assert any("Unknown topology" in e["message"] for e in res_topo["errors"])

    # Torus + dim_order + num_vcs=1
    res_torus = validate_booksim_config(
        "topology = torus;\nrouting_function = dim_order;\nnum_vcs = 1;\n",
        project_root=root,
    )
    assert res_torus["valid"] is False
    assert any("deadlock" in e["message"] for e in res_torus["errors"])

    # cmesh constraints
    res_cmesh = validate_booksim_config("topology = cmesh;\nc = 2;\nn = 3;\n", project_root=root)
    assert res_cmesh["valid"] is False
    assert len(res_cmesh["errors"]) == 2

    # dragonflynew constraint + warning
    res_df = validate_booksim_config(
        "topology = dragonflynew;\nn = 2;\nrouting_function = dim_order;\n",
        project_root=root,
    )
    assert res_df["valid"] is False
    assert any("dragonflynew requires n = 1" in e["message"] for e in res_df["errors"])
    assert any("ugal" in w["message"] for w in res_df["warnings"])

    # fattree + dest_tag
    res_ft = validate_booksim_config(
        "topology = fattree;\nrouting_function = dest_tag;\n",
        project_root=root,
    )
    assert res_ft["valid"] is False
    assert any("dest_tag" in e["message"] for e in res_ft["errors"])

    # anynet missing and existing network_file
    res_any_missing = validate_booksim_config(
        "topology = anynet;\nnetwork_file = missing_topo.txt;\n",
        config_path=str(tmp_path / "net.cfg"),
        project_root=root,
    )
    assert res_any_missing["valid"] is False
    assert any("not found" in e["message"] for e in res_any_missing["errors"])

    net_file = tmp_path / "valid_topo.txt"
    net_file.write_text("router 0 node 0\n", encoding="utf-8")
    res_any_ok = validate_booksim_config(
        'topology = anynet;\nnetwork_file = "valid_topo.txt";\n',
        config_path=str(tmp_path / "net.cfg"),
        project_root=root,
    )
    assert res_any_ok["valid"] is True
    assert any("quotes" in w["message"] for w in res_any_ok["warnings"])

    # min_adapt warning (<4) & range errors
    res_ranges = validate_booksim_config(
        "routing_function = min_adapt;\nnum_vcs = 2;\ninjection_rate = 1.5;\nvcd_trace_start = 100;\nvcd_trace_end = 50;\n",
        project_root=root,
    )
    assert res_ranges["valid"] is False
    assert any("injection_rate" in e["field"] for e in res_ranges["errors"] if e["field"])
    assert any("vcd_trace_end" in e["field"] for e in res_ranges["errors"] if e["field"])
    assert any("num_vcs >= 4" in w["message"] for w in res_ranges["warnings"])


@pytest.mark.asyncio
async def test_run_simulation_and_validate_config_tools_block_invalid_cfg(tmp_path):
    # Copy real booksim_config.cpp schema location via fallback or local copy
    cfg_dir = tmp_path / "logs" / "alice" / "Study" / "configs"
    cfg_dir.mkdir(parents=True)
    src_schema = os.path.join(get_project_root(), "booksim", "src", "booksim_config.cpp")
    dst_schema = tmp_path / "booksim" / "src" / "booksim_config.cpp"
    dst_schema.parent.mkdir(parents=True)
    dst_schema.write_text(open(src_schema, encoding="utf-8").read(), encoding="utf-8")

    bad_cfg = cfg_dir / "bad.cfg"
    bad_cfg.write_text("topology = torus;\nrouting_function = dim_order;\nnum_vcs = 1;\n", encoding="utf-8")

    ctx = ToolContext(
        username="alice",
        session_id="s1",
        session_title="Study",
        manager=None,
        chat_db=None,
        compound_key="alice:s1",
        project_root=str(tmp_path),
    )

    val_raw, _, val_err = await execute_tool(
        "validate_config", json.dumps({"config_filepath": "configs/bad.cfg"}), ctx
    )
    assert val_err is False
    val_data = json.loads(val_raw)
    assert val_data["valid"] is False
    assert len(val_data["errors"]) == 1

    run_raw, _, run_err = await execute_tool(
        "run_simulation",
        json.dumps({"config_filepath": "configs/bad.cfg", "run_descriptor": "bad_torus"}),
        ctx,
    )
    assert run_err is True
    run_data = json.loads(run_raw)
    assert run_data["success"] is False
    assert run_data["validation"]["valid"] is False
    # No run directory created when validation fails
    session_dir = tmp_path / "logs" / "alice" / "Study"
    assert not any(p.name.startswith("run_") for p in session_dir.iterdir())


def test_run_simulation_route_blocks_invalid_cfg(client):
    root = get_project_root()
    cfg_rel = "configs/unit_test_invalid_validator.cfg"
    cfg_abs = os.path.join(root, cfg_rel)
    username = "_validator_test_user"
    session_name = "val_sess"
    user_dir = os.path.join(root, "logs", username)
    try:
        with open(cfg_abs, "w", encoding="utf-8") as f:
            f.write("topology = bogus_topo;\n")

        resp = client.post(
            "/run-simulation",
            json={"config_path": cfg_rel, "username": username, "session_name": session_name},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "error" in data
        assert data["validation"]["valid"] is False
        assert not os.path.exists(os.path.join(user_dir, session_name))
    finally:
        if os.path.exists(cfg_abs):
            os.remove(cfg_abs)

