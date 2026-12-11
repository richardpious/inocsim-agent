from routes.auth_routes import get_current_user


def test_register_success(client):
    response = client.post("/register", json={"username": "alice", "password": "password123"})
    assert response.status_code == 200
    data = response.json()
    assert "access_token" in data
    assert data["token_type"] == "bearer"
    assert "user_id" in data
    assert data["username"] == "alice"


def test_register_duplicate_username(client):
    client.post("/register", json={"username": "bob", "password": "password123"})
    response = client.post("/register", json={"username": "bob", "password": "password123"})
    assert response.status_code == 400
    assert "Username already registered" in response.json()["detail"]


def test_login_success(client):
    client.post("/register", json={"username": "charlie", "password": "mypassword"})
    response = client.post("/login", json={"username": "charlie", "password": "mypassword"})
    assert response.status_code == 200
    data = response.json()
    assert "access_token" in data
    assert data["username"] == "charlie"

    # Verify token decoding
    user_id = get_current_user(data["access_token"])
    assert user_id is not None


def test_login_wrong_password(client):
    client.post("/register", json={"username": "david", "password": "correctpassword"})
    response = client.post("/login", json={"username": "david", "password": "wrongpassword"})
    assert response.status_code == 401
    assert "Incorrect username or password" in response.json()["detail"]


def test_login_nonexistent_user(client):
    response = client.post("/login", json={"username": "nobody", "password": "somepassword"})
    assert response.status_code == 401


def test_invalid_jwt_token():
    assert get_current_user("invalid.jwt.token") is None
    assert get_current_user("") is None


def test_expired_jwt_returns_401_on_optional_auth_routes(client):
    from datetime import datetime, timedelta
    import jwt
    from routes.auth_routes import SECRET_KEY, ALGORITHM

    expired_token = jwt.encode(
        {"sub": "1", "username": "alice", "exp": datetime.utcnow() - timedelta(minutes=5)},
        SECRET_KEY,
        algorithm=ALGORITHM,
    )
    resp = client.get("/search?query=test", headers={"Authorization": f"Bearer {expired_token}"})
    assert resp.status_code == 401


def test_register_invalid_characters(client):
    response = client.post("/register", json={"username": "alice@#", "password": "password123"})
    assert response.status_code == 400
    assert response.json()["detail"] == "Username cannot contain the following: @, #"


def test_register_space_character(client):
    response = client.post("/register", json={"username": "alice smith", "password": "password123"})
    assert response.status_code == 400
    assert response.json()["detail"] == "Username cannot contain the following: space"

