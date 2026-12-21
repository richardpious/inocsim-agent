import os
from paths import get_project_root


def test_list_files_root(client):
    response = client.get("/files?path=.")
    assert response.status_code == 200
    data = response.json()
    assert "files" in data
    assert isinstance(data["files"], list)


def test_list_files_blocks_escape(client):
    response = client.get("/files?path=../../../../etc")
    assert response.status_code == 200
    data = response.json()
    assert "error" in data


def test_config_parameters_endpoint(client):
    response = client.get("/config-parameters")
    assert response.status_code == 200
    data = response.json()
    assert isinstance(data, (dict, list))


def test_update_rename_delete_lifecycle(client):
    # 1. Update/create a file in configs
    test_rel_path = "configs/unit_test_sample.cfg"
    update_resp = client.post("/update-file", json={
        "path": test_rel_path,
        "content": "sample_config_data = 123;\n"
    })
    assert update_resp.status_code == 200
    assert update_resp.json().get("success") is True

    # 2. Rename the file
    rename_resp = client.post("/rename-item", json={
        "oldPath": test_rel_path,
        "newName": "unit_test_renamed.cfg"
    })
    assert rename_resp.status_code == 200
    rename_data = rename_resp.json()
    assert rename_data.get("success") is True
    assert rename_data.get("newName") == "unit_test_renamed.cfg"

    # Verify new file exists and old file does not
    root = get_project_root()
    old_full = os.path.join(root, test_rel_path)
    new_full = os.path.join(root, "configs", "unit_test_renamed.cfg")
    assert not os.path.exists(old_full)
    assert os.path.exists(new_full)

    # 3. Delete the renamed file
    del_resp = client.post("/delete-item", json={
        "path": "configs/unit_test_renamed.cfg"
    })
    assert del_resp.status_code == 200
    assert del_resp.json().get("success") is True
    assert not os.path.exists(new_full)


def test_rename_item_nonexistent(client):
    response = client.post("/rename-item", json={
        "oldPath": "configs/does_not_exist_123.cfg",
        "newName": "new_name.cfg"
    })
    assert response.status_code == 200
    assert "error" in response.json()


def test_file_watcher_emits_logs_changed_for_run_dirs(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import models.file_watcher as fw

    sent = []

    class _FakeManager:
        async def send_to_user(self, username, msg):
            sent.append((username, msg))

    def _run_sync(coro, loop):
        import asyncio
        asyncio.run(coro)

    monkeypatch.setattr(fw, "get_project_root", lambda: str(tmp_path))
    monkeypatch.setattr(fw.asyncio, "run_coroutine_threadsafe", _run_sync)

    handler = fw.FileChangeHandler(_FakeManager(), loop=None)

    run_dir = str(tmp_path / "logs" / "alice" / "Study" / "run_01_mesh")
    runner_dir = str(tmp_path / "logs" / "alice" / "Study" / "run_02")
    configs_dir = str(tmp_path / "logs" / "alice" / "Study" / "configs")
    booksim_dir = str(tmp_path / "logs" / "alice" / "booksim" / "src")
    hidden_dir = str(tmp_path / "logs" / "alice" / "Study" / ".tmp")
    nested_dir = str(tmp_path / "logs" / "alice" / "Study" / "run_01_mesh" / "sub")

    handler.on_created(SimpleNamespace(is_directory=True, src_path=run_dir))
    handler.on_created(SimpleNamespace(is_directory=True, src_path=configs_dir))
    handler.on_created(SimpleNamespace(is_directory=True, src_path=booksim_dir))
    handler.on_created(SimpleNamespace(is_directory=True, src_path=hidden_dir))
    handler.on_created(SimpleNamespace(is_directory=True, src_path=nested_dir))
    handler.on_modified(SimpleNamespace(is_directory=True, src_path=run_dir))
    handler.on_moved(SimpleNamespace(is_directory=True, src_path=run_dir, dest_path=runner_dir))
    handler.on_deleted(SimpleNamespace(is_directory=True, src_path=runner_dir))

    assert sent == [
        ("alice", {"type": "logs-changed", "path": "logs/alice/Study/run_01_mesh"}),
        ("alice", {"type": "logs-changed", "path": "logs/alice/Study/run_01_mesh"}),
        ("alice", {"type": "logs-changed", "path": "logs/alice/Study/run_02"}),
        ("alice", {"type": "logs-changed", "path": "logs/alice/Study/run_02"}),
    ]


def test_monitor_simulation_emits_simulation_completed(tmp_path, monkeypatch):
    import asyncio
    import routes.simulation_routes as sim_routes

    sent = []

    class _FakeManager:
        async def send_to_user(self, username, msg):
            sent.append((username, msg))

    class _FakeProc:
        returncode = 0

        def wait(self):
            return 0

    log_path = tmp_path / "logs" / "alice" / "Study" / "run_01" / "simulation_output.log"
    log_path.parent.mkdir(parents=True)
    log_file = open(log_path, "w", encoding="utf-8")
    monkeypatch.setattr(sim_routes, "get_project_root", lambda: str(tmp_path))

    active = {"logs/alice/Study/run_01": {}}
    asyncio.run(
        sim_routes.monitor_simulation(
            _FakeProc(),
            "logs/alice/Study/run_01",
            _FakeManager(),
            str(log_path),
            log_file,
            username="alice",
            active_simulations=active,
        )
    )

    assert ("alice", {"type": "simulation-completed", "path": "logs/alice/Study/run_01"}) in sent
    assert active == {}
