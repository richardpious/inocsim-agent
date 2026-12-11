def test_log_message_persistence(client, auth_headers):
    # Create session
    create_resp = client.post("/sessions", json={"title": "Log Session"}, headers=auth_headers)
    session_id = create_resp.json()["id"]

    # Post simulation status message
    log_resp = client.post(
        "/log-message",
        json={
            "sessionId": session_id,
            "sender": "agent",
            "text": "Starting BookSim simulation on topology..."
        },
        headers=auth_headers
    )
    assert log_resp.status_code == 200
    assert log_resp.json()["status"] == "success"

    # Verify message is persisted in database history
    history = client.app.state.chat_db.get_history(session_id)
    assert len(history) == 1
    assert history[0]["sender"] == "agent"
    assert history[0]["message"] == "Starting BookSim simulation on topology..."


def test_log_message_compound_session_id(client, auth_headers):
    # Test with compound key "username:session_id"
    create_resp = client.post("/sessions", json={"title": "Compound Session"}, headers=auth_headers)
    session_id = create_resp.json()["id"]
    compound_id = f"test_user:{session_id}"

    log_resp = client.post(
        "/log-message",
        json={
            "sessionId": compound_id,
            "sender": "agent",
            "text": "Simulation finished successfully."
        },
        headers=auth_headers
    )
    assert log_resp.status_code == 200

    # DB should have parsed the plain session_id
    history = client.app.state.chat_db.get_history(session_id)
    assert len(history) == 1
    assert history[0]["message"] == "Simulation finished successfully."


def test_log_message_requires_auth_and_ownership(client, auth_headers):
    create_resp = client.post("/sessions", json={"title": "OwnedLog"}, headers=auth_headers)
    session_id = create_resp.json()["id"]

    # Unauthenticated request rejected
    unauth = client.post("/log-message", json={"sessionId": session_id, "sender": "agent", "text": "x"})
    assert unauth.status_code in (401, 403)

    # Another user rejected with 403
    client.post("/register", json={"username": "attacker", "password": "pw"})
    other_token = client.post("/login", json={"username": "attacker", "password": "pw"}).json()["access_token"]
    forged = client.post(
        "/log-message",
        json={"sessionId": session_id, "sender": "agent", "text": "tamper"},
        headers={"Authorization": f"Bearer {other_token}"},
    )
    assert forged.status_code == 403
    assert client.app.state.chat_db.get_history(session_id) == []
