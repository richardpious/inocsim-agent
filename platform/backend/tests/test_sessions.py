def test_list_sessions_unauthorized(client):
    response = client.get("/sessions")
    assert response.status_code == 403 or response.status_code == 401


def test_create_and_list_sessions(client, auth_headers):
    # Create session
    create_resp = client.post(
        "/sessions",
        json={"title": "Session Alpha"},
        headers=auth_headers
    )
    assert create_resp.status_code == 200
    session_data = create_resp.json()
    assert "id" in session_data
    assert session_data["title"] == "Session Alpha"

    # List sessions
    list_resp = client.get("/sessions", headers=auth_headers)
    assert list_resp.status_code == 200
    sessions = list_resp.json()["sessions"]
    assert len(sessions) == 1
    assert sessions[0]["id"] == session_data["id"]
    assert sessions[0]["title"] == "Session Alpha"


def test_delete_session(client, auth_headers):
    # Create session
    create_resp = client.post(
        "/sessions",
        json={"title": "Session to Delete"},
        headers=auth_headers
    )
    session_id = create_resp.json()["id"]

    # Delete session
    del_resp = client.post(
        f"/delete_session/{session_id}",
        headers=auth_headers
    )
    assert del_resp.status_code == 200
    assert del_resp.json()["status"] == "success"

    # Verify no sessions left
    list_resp = client.get("/sessions", headers=auth_headers)
    assert len(list_resp.json()["sessions"]) == 0


def test_delete_unowned_session_forbidden(client, auth_headers):
    # Create a second user
    client.post("/register", json={"username": "other_user", "password": "password"})
    login_resp = client.post("/login", json={"username": "other_user", "password": "password"})
    other_token = login_resp.json()["access_token"]
    other_headers = {"Authorization": f"Bearer {other_token}"}

    # User 1 creates session
    create_resp = client.post(
        "/sessions",
        json={"title": "User1 Private Session"},
        headers=auth_headers
    )
    session_id = create_resp.json()["id"]

    # Other user tries to delete User 1's session
    del_resp = client.post(
        f"/delete_session/{session_id}",
        headers=other_headers
    )
    assert del_resp.status_code == 403


def test_session_configs_initialized(client, auth_headers):
    create_resp = client.post(
        "/sessions",
        json={"title": "TestConfigSession"},
        headers=auth_headers
    )
    assert create_resp.status_code == 200

    from routes.auth_routes import get_current_username
    token = auth_headers["Authorization"].split(" ")[1]
    username = get_current_username(token)

    files_resp = client.get(f"/files?path=logs/{username}/TestConfigSession/configs")
    assert files_resp.status_code == 200
    files = files_resp.json().get("files", [])
    cfg_files = [f for f in files if f["name"].endswith(".cfg")]
    assert len(cfg_files) > 0
