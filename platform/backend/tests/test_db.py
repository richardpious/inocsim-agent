import json


def test_user_creation_and_verification(test_db):
    user_id = test_db.add_user("testuser", "secret123")
    assert user_id is not None

    # Correct password
    user = test_db.verify_user("testuser", "secret123")
    assert user is not None
    assert user["id"] == user_id
    assert user["username"] == "testuser"

    # Wrong password
    assert test_db.verify_user("testuser", "wrongpassword") is None

    # Nonexistent user
    assert test_db.verify_user("nonexistent", "secret123") is None


def test_session_lifecycle(test_db):
    user_id = test_db.add_user("session_user", "password")
    session_id = "test-session-123"

    # Create session
    test_db.create_session(session_id, user_id, title="My Test Session")

    # Get sessions
    sessions = test_db.get_user_sessions(user_id)
    assert len(sessions) == 1
    assert sessions[0]["id"] == session_id
    assert sessions[0]["title"] == "My Test Session"

    # Get title
    assert test_db.get_session_title(session_id) == "My Test Session"


def test_messages_crud(test_db):
    user_id = test_db.add_user("chat_user", "password")
    session_id = "msg-session-1"
    test_db.create_session(session_id, user_id, title="Chat Session")

    # Add user message
    test_db.add_message(session_id, "user", "Hello agent!")
    # Add agent message
    test_db.add_message(session_id, "agent", "Hello user!")

    history = test_db.get_history(session_id)
    assert len(history) == 2
    assert history[0]["sender"] == "user"
    assert history[0]["message"] == "Hello agent!"
    assert history[1]["sender"] == "agent"
    assert history[1]["message"] == "Hello user!"


def test_update_tool_message(test_db):
    user_id = test_db.add_user("tool_user", "password")
    session_id = "tool-session-1"
    test_db.create_session(session_id, user_id, title="Tool Session")

    tool_call_id = "call_abc123"
    initial_data = {"toolCallId": tool_call_id, "status": "running", "output": None}

    # Add initial tool message
    test_db.add_message(session_id, "tool", json.dumps(initial_data))

    # Update tool message
    test_db.update_tool_message(session_id, tool_call_id, {"status": "completed", "output": "success"})

    history = test_db.get_history(session_id)
    assert len(history) == 1
    updated_data = json.loads(history[0]["message"])
    assert updated_data["toolCallId"] == tool_call_id
    assert updated_data["status"] == "completed"
    assert updated_data["output"] == "success"


def test_reset_and_delete_session(test_db):
    user_id = test_db.add_user("delete_user", "password")
    session_id = "del-session-1"
    test_db.create_session(session_id, user_id, title="To Delete")
    test_db.add_message(session_id, "user", "Some message")

    # Reset clears messages
    test_db.reset_session(session_id)
    assert len(test_db.get_history(session_id)) == 0
    assert len(test_db.get_user_sessions(user_id)) == 1

    # Delete removes session entirely (with cascade)
    test_db.delete_session(session_id)
    assert len(test_db.get_user_sessions(user_id)) == 0


def test_history_preserves_insertion_order_within_same_second(test_db):
    user_id = test_db.add_user("order_user", "password")
    session_id = "order-session-1"
    test_db.create_session(session_id, user_id, title="Order Session")

    test_db.add_message(session_id, "user", "Check trace")
    test_db.add_message(session_id, "thinking", "Let me run vcd_summary.")
    test_db.update_tool_message(session_id, "call-1", {"toolCallId": "call-1", "name": "vcd_summary", "status": "completed"})
    test_db.add_message(session_id, "agent", "Done.")

    history = test_db.get_history(session_id)
    assert [m["sender"] for m in history] == ["user", "thinking", "tool", "agent"]
