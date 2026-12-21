from unittest.mock import AsyncMock

import pytest

from agent_harness.nvidia_client import DEFAULT_NEMOTRON_MODEL, fetch_nemotron_models


@pytest.mark.asyncio
async def test_fetch_nemotron_models_restricts_to_allowed_models(monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    models = await fetch_nemotron_models(api_key="")
    assert models == [
        {"id": "header-nvidia", "name": "NVIDIA", "isHeader": True},
        {"id": "nvidia/nemotron-3.5-super-vl-120b-a12b", "name": "Nemotron 3.5 Super VL 120B"},
        {"id": "nvidia/nemotron-3.5-lightning-30b-a3b", "name": "Nemotron 3.5 Lightning 30B"},
        {"id": "nvidia/nemotron-3-ultra-550b-a55b", "name": "Nemotron 3 Ultra 550B"},
    ]


def test_available_models_and_session_settings_persistence(client, auth_headers, monkeypatch):
    from main import app

    monkeypatch.setattr(
        "routes.model_routes.fetch_nemotron_models",
        AsyncMock(
            return_value=[
                {"id": "header-nvidia", "name": "NVIDIA", "isHeader": True},
                {"id": "nvidia/nemotron-3.5-super-vl-120b-a12b", "name": "Nemotron 3.5 Super VL 120B"},
                {"id": "nvidia/nemotron-3.5-lightning-30b-a3b", "name": "Nemotron 3.5 Lightning 30B"},
            ]
        ),
    )

    resp = client.get("/available-models", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.json() == {
        "models": [
            {"id": "header-nvidia", "name": "NVIDIA", "isHeader": True},
            {"id": "nvidia/nemotron-3.5-super-vl-120b-a12b", "name": "Nemotron 3.5 Super VL 120B"},
            {"id": "nvidia/nemotron-3.5-lightning-30b-a3b", "name": "Nemotron 3.5 Lightning 30B"},
        ]
    }

    create_resp = client.post("/sessions", json={"title": "ModelTest"}, headers=auth_headers)
    session_id = create_resp.json()["id"]

    init_resp = client.get(f"/init-session?session_id={session_id}", headers=auth_headers)
    assert init_resp.status_code == 200
    init_data = init_resp.json()
    assert init_data["model"] == DEFAULT_NEMOTRON_MODEL
    assert init_data["thinkingLevel"] == "medium"

    set_model_resp = client.post(
        "/set-model",
        json={"sessionId": session_id, "model": "nvidia/nemotron-3.5-lightning-30b-a3b"},
        headers=auth_headers,
    )
    assert set_model_resp.status_code == 200
    assert set_model_resp.json()["ok"] is True

    bad_model_resp = client.post(
        "/set-model",
        json={"sessionId": session_id, "model": "google/gemini-3.5-flash-lite"},
        headers=auth_headers,
    )
    assert bad_model_resp.status_code == 200
    assert bad_model_resp.json()["ok"] is False

    set_think_resp = client.post(
        "/set-thinking-level",
        json={"key": f"agent:test_user:{session_id}", "thinkingLevel": "high"},
        headers=auth_headers,
    )
    assert set_think_resp.status_code == 200
    assert set_think_resp.json()["ok"] is True

    settings = app.state.chat_db.get_session_settings(session_id)
    assert settings["model"] == "nvidia/nemotron-3.5-lightning-30b-a3b"
    assert settings["thinking_level"] == "high"


def test_session_settings_routes_enforce_ownership(client, auth_headers):
    create_resp = client.post("/sessions", json={"title": "PrivateSettings"}, headers=auth_headers)
    session_id = create_resp.json()["id"]

    client.post("/register", json={"username": "other_settings_user", "password": "pw"})
    other_token = client.post(
        "/login", json={"username": "other_settings_user", "password": "pw"}
    ).json()["access_token"]
    other_headers = {"Authorization": f"Bearer {other_token}"}

    assert client.get(f"/init-session?session_id={session_id}").status_code in (401, 403)
    assert client.get(f"/init-session?session_id={session_id}", headers=other_headers).status_code == 403

    assert (
        client.post(
            "/set-model",
            json={"sessionId": session_id, "model": "nvidia/nemotron-3.5-lightning-30b-a3b"},
            headers=other_headers,
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/set-thinking-level",
            json={"sessionId": session_id, "thinkingLevel": "low"},
        ).status_code
        in (401, 403)
    )
    assert (
        client.post(
            "/set-thinking-level",
            json={"sessionId": session_id, "thinkingLevel": "low"},
            headers=other_headers,
        ).status_code
        == 403
    )
