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
