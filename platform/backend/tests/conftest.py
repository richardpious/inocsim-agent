import os
import sys
from unittest.mock import AsyncMock, MagicMock
import pytest

# Set required environment variables before importing application modules
os.environ["JWT_SECRET_KEY"] = "test-jwt-secret-key-for-unit-tests"

# Add backend directory to sys.path
backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from fastapi.testclient import TestClient
from chat_history import ChatHistoryDB
from main import app


@pytest.fixture
def test_db(tmp_path):
    """Provides an isolated, temporary SQLite database for tests."""
    db_file = str(tmp_path / "test_chat_history.db")
    return ChatHistoryDB(db_path=db_file)


@pytest.fixture
def client(test_db):
    """
    TestClient with isolated temp database and mocked agent harness.
    """
    app.state.chat_db = test_db
    app.state.models_cache = None
    app.state.models_cache_time = 0

    mock_harness = MagicMock()
    mock_harness.ensure_user_workspace = AsyncMock()
    mock_harness.start_run = AsyncMock()
    mock_harness.abort = AsyncMock(return_value=True)
    mock_harness._active_tasks = {}
    app.state.agent_harness = mock_harness

    with TestClient(app, raise_server_exceptions=True) as test_client:
        yield test_client


@pytest.fixture
def auth_headers(client):
    """Registers and logs in a test user, returning authentication headers."""
    username = "test_user"
    password = "test_password_123"

    client.post("/register", json={"username": username, "password": password})
    resp = client.post("/login", json={"username": username, "password": password})
    assert resp.status_code == 200, f"Login failed: {resp.text}"
    token = resp.json()["access_token"]

    return {
        "Authorization": f"Bearer {token}",
        "X-Username": username,
    }
