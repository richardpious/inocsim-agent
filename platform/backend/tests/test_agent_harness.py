import asyncio
import json
from types import SimpleNamespace

import pytest

from agent_harness.harness import AgentHarness
from agent_harness.tools import ToolContext, execute_tool


class _DummyManager:
    def __init__(self, chat_db, client_id="alice:sess-1"):
        self.active_connections = {client_id: [object()]}
        self.sent = []
        self.app = SimpleNamespace(state=SimpleNamespace(chat_db=chat_db))

    async def send_personal_message(self, message, client_id):
        self.sent.append((client_id, message))

    async def send_to_user(self, username, message):
        self.sent.append((username, message))


@pytest.mark.asyncio
async def test_harness_react_loop_streams_thinking_tools_and_final_reply(
    test_db, tmp_path, monkeypatch
):
    user_id = test_db.add_user("alice", "pw")
    test_db.create_session("sess-1", user_id, title="MeshStudy")
    manager = _DummyManager(test_db, client_id="alice:sess-1")
    busy = set()

    call_count = 0

    async def fake_stream(messages, tools, model, thinking_level):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            yield {"type": "thinking_delta", "delta": "Need to inspect directory first."}
            yield {"type": "text_delta", "delta": "Checking workspace."}
            yield {
                "type": "tool_calls",
                "calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps({
                                "path": "configs/mesh4x4.cfg",
                                "content": "topology = mesh;\nk = 4;\nn = 2;\n",
                            }),
                        },
                    }
                ],
            }
            yield {"type": "finish", "finish_reason": "tool_calls"}
        else:
            # Verify tool result was appended cleanly to conversation context
            assert messages[-1]["role"] == "tool"
            assert messages[-1]["tool_call_id"] == "call_1"
            yield {"type": "thinking_delta", "delta": "Config is ready."}
            yield {"type": "text_delta", "delta": "Created configs/mesh4x4.cfg."}
            yield {"type": "finish", "finish_reason": "stop"}

    harness = AgentHarness(stream_fn=fake_stream)
    monkeypatch.setattr(harness, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")
    monkeypatch.setattr("agent_harness.harness.checkpoint_commit", lambda *a, **kw: {})

    # Create minimal booksim stub so init/prompt doesn't fail
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "SOUL.md").write_text("You are Bookin.", encoding="utf-8")

    task = await harness.start_run(
        message="Create a 4x4 mesh config",
        session_id="sess-1",
        username="alice",
        manager=manager,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await task

    assert "alice:sess-1" not in busy
    cfg_file = tmp_path / "logs" / "alice" / "MeshStudy" / "configs" / "mesh4x4.cfg"
    assert cfg_file.is_file()
    assert "topology = mesh;" in cfg_file.read_text(encoding="utf-8")

    history = test_db.get_history("sess-1")
    assert [m["sender"] for m in history] == [
        "thinking",
        "thinking",
        "tool",
        "thinking",
        "agent",
    ]
    assert history[0]["message"] == "Need to inspect directory first."
    assert history[1]["message"] == "Checking workspace."
    tool_rec = json.loads(history[2]["message"])
    assert tool_rec["toolCallId"] == "call_1"
    assert tool_rec["status"] == "completed"
    assert history[4]["message"] == "Created configs/mesh4x4.cfg."

    ws_types = [msg["type"] for _, msg in manager.sent]
    assert "thinking" in ws_types
    assert "gateway_log" in ws_types
    assert "chunk" in ws_types
    done_msgs = [msg for _, msg in manager.sent if msg.get("type") == "done"]
    assert done_msgs[-1]["finalText"] == "Created configs/mesh4x4.cfg."


@pytest.mark.asyncio
async def test_harness_abort_cancels_active_task_and_unlocks(test_db, tmp_path, monkeypatch):
    user_id = test_db.add_user("bob", "pw")
    test_db.create_session("sess-2", user_id, title="AbortTest")
    manager = _DummyManager(test_db, client_id="bob:sess-2")
    busy = set()

    started = asyncio.Event()

    async def slow_stream(messages, tools, model, thinking_level):
        started.set()
        await asyncio.sleep(10)
        yield {"type": "text_delta", "delta": "never"}

    harness = AgentHarness(stream_fn=slow_stream)
    monkeypatch.setattr(harness, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")

    await harness.start_run(
        message="Run something long",
        session_id="sess-2",
        username="bob",
        manager=manager,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await started.wait()
    assert "bob:sess-2" in busy

    aborted = await harness.abort("bob", "sess-2", manager)
    assert aborted is True
    assert "bob:sess-2" not in busy
    assert any(msg.get("type") == "aborted" for _, msg in manager.sent)


@pytest.mark.asyncio
async def test_tools_guardrails_and_path_isolation(tmp_path):
    ctx = ToolContext(
        username="alice",
        session_id="sess-1",
        session_title="Study",
        manager=None,
        chat_db=None,
        compound_key="alice:sess-1",
        project_root=str(tmp_path),
    )
    (tmp_path / "logs" / "alice" / "Study").mkdir(parents=True)
    (tmp_path / "logs" / "bob").mkdir(parents=True)
    (tmp_path / "logs" / "bob" / "secret.txt").write_text("top secret", encoding="utf-8")

    # Destructive command blocked
    res_str, _, is_err = await execute_tool(
        "exec_cmd", json.dumps({"command": "rm -rf configs/"}), ctx
    )
    assert is_err is True
    assert "not permitted" in res_str

    # Cross-user path read blocked
    res_read, _, is_err_read = await execute_tool(
        "read_file", json.dumps({"path": "logs/bob/secret.txt"}), ctx
    )
    assert is_err_read is True
    assert "File not found" in res_read

    # Write + edit within user session works
    _, _, err_w = await execute_tool(
        "write_file",
        json.dumps({"path": "configs/test.cfg", "content": "k = 4;\nn = 2;\n"}),
        ctx,
    )
    assert err_w is False

    _, _, err_e = await execute_tool(
        "edit_file",
        json.dumps({"path": "configs/test.cfg", "old_text": "k = 4;", "new_text": "k = 8;"}),
        ctx,
    )
    assert err_e is False
    assert "k = 8;" in (tmp_path / "logs" / "alice" / "Study" / "configs" / "test.cfg").read_text()


@pytest.mark.asyncio
async def test_tools_block_midpath_traversal_and_symlink_escape(tmp_path):
    ctx = ToolContext(
        username="alice",
        session_id="sess-1",
        session_title="Study",
        manager=None,
        chat_db=None,
        compound_key="alice:sess-1",
        project_root=str(tmp_path),
    )
    (tmp_path / "logs" / "alice" / "Study" / "configs").mkdir(parents=True)
    (tmp_path / "logs" / "bob").mkdir(parents=True)
    (tmp_path / "docs").mkdir()
    (tmp_path / ".env").write_text("NVIDIA_API_KEY=secret-key\n", encoding="utf-8")
    (tmp_path / "logs" / "bob" / "secret.txt").write_text("bob-secret", encoding="utf-8")
    (tmp_path / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")

    # Symlink inside user's session pointing to .env outside workspace
    symlink_escape = tmp_path / "logs" / "alice" / "Study" / "leak.txt"
    symlink_escape.symlink_to(tmp_path / ".env")
    dir_escape = tmp_path / "logs" / "alice" / "Study" / "escape_dir"
    dir_escape.symlink_to(tmp_path)

    # Mid-path '..' traversal escapes must be blocked
    for bad_path in (
        "docs/../.env",
        "booksim/../.env",
        "configs/../../.env",
        "docs/../logs/bob/secret.txt",
        "leak.txt",
        "escape_dir/.env",
    ):
        res, _, is_err = await execute_tool("read_file", json.dumps({"path": bad_path}), ctx)
        assert is_err is True, f"Expected error for {bad_path}, got: {res}"
        assert "secret-key" not in res
        assert "bob-secret" not in res

    # Writing through symlink escape or mid-path '..' must be blocked
    for bad_write in ("leak.txt", "escape_dir/.env", "configs/../../.env"):
        res_w, _, err_w = await execute_tool(
            "write_file",
            json.dumps({"path": bad_write, "content": "overwritten"}),
            ctx,
        )
        assert err_w is True, f"Expected write error for {bad_write}, got: {res_w}"
    assert "NVIDIA_API_KEY=secret-key" in (tmp_path / ".env").read_text(encoding="utf-8")

    # Valid docs/ read still works
    ok_res, _, ok_err = await execute_tool("read_file", json.dumps({"path": "docs/guide.md"}), ctx)
    assert ok_err is False
    assert "# Guide" in ok_res

    # grep_search rejects disallowed paths instead of falling back silently
    grep_res, _, grep_err = await execute_tool(
        "grep_search", json.dumps({"query": "NVIDIA_API_KEY", "path": "docs/../.env"}), ctx
    )
    assert grep_err is True
    assert "not accessible" in grep_res

    # load_skill rejects '..'
    skill_res, _, skill_err = await execute_tool("load_skill", json.dumps({"name": ".."}), ctx)
    assert skill_err is True
    assert "Missing required parameter" in skill_res


@pytest.mark.asyncio
async def test_exec_cmd_allowlist_and_secret_stripping(tmp_path, monkeypatch):
    ctx = ToolContext(
        username="alice",
        session_id="sess-1",
        session_title="Study",
        manager=None,
        chat_db=None,
        compound_key="alice:sess-1",
        project_root=str(tmp_path),
    )
    booksim_src = tmp_path / "logs" / "alice" / "booksim" / "src"
    booksim_src.mkdir(parents=True)
    (booksim_src / "Makefile").write_text(
        "all:\n\t@echo \"built:key=$${NVIDIA_API_KEY:-unset}:jwt=$${JWT_SECRET_KEY:-unset}\"\n",
        encoding="utf-8",
    )
    (tmp_path / "logs" / "alice" / "Study").mkdir(parents=True)

    monkeypatch.setenv("NVIDIA_API_KEY", "super-secret-nvidia")
    monkeypatch.setenv("JWT_SECRET_KEY", "super-secret-jwt")

    # Arbitrary binaries, shell metacharacters, make overrides, and mutating git subcommands are blocked
    for bad_cmd in (
        "cat ../../.env",
        "python3 -c 'print(1)'",
        "make; id",
        "make && id",
        "make SHELL=/bin/sh",
        "make -f /tmp/evil.mk",
        "git -c core.pager=cat status",
        "git push origin main",
        "git branch -D main",
    ):
        res, _, is_err = await execute_tool("exec_cmd", json.dumps({"command": bad_cmd}), ctx)
        assert is_err is True, f"Expected block for {bad_cmd}, got: {res}"
        assert "not permitted" in res

    # make outside booksim workspace is blocked
    res_cwd, _, err_cwd = await execute_tool(
        "exec_cmd", json.dumps({"command": "make", "cwd": "configs"}), ctx
    )
    assert err_cwd is True
    assert "not permitted" in res_cwd

    # Allowlisted make runs cleanly inside user's booksim/src with sensitive env vars stripped
    res_ok, _, err_ok = await execute_tool("exec_cmd", json.dumps({"command": "make -j2"}), ctx)
    assert err_ok is False
    parsed = json.loads(res_ok)
    assert parsed["success"] is True
    assert "built:key=unset:jwt=unset" in parsed["stdout"]


@pytest.mark.asyncio
async def test_nvidia_stream_parses_reasoning_text_and_tool_calls(monkeypatch):
    from agent_harness.nvidia_client import stream_chat_completion

    sse_lines = [
        'data: {"choices":[{"delta":{"reasoning_content":"Thinking..."}}]}',
        'data: {"choices":[{"delta":{"content":"Working on it."}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"tc_1","function":{"name":"vcd_summary","arguments":"{\\"path\\":"}}]}}]}',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"run_01\\"}"}}]},"finish_reason":"tool_calls"}]}',
        "data: [DONE]",
    ]

    class _FakeResp:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            for line in sse_lines:
                yield line

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, headers=None, json=None):
            return _FakeResp()

    monkeypatch.setattr("agent_harness.nvidia_client.httpx.AsyncClient", _FakeClient)

    events = []
    async for evt in stream_chat_completion(
        messages=[{"role": "user", "content": "hi"}],
        tools=[],
        model="nvidia/nemotron-3-ultra-550b-a55b",
        thinking_level="medium",
        api_key="test-key",
    ):
        events.append(evt)

    assert events == [
        {"type": "thinking_delta", "delta": "Thinking..."},
        {"type": "text_delta", "delta": "Working on it."},
        {
            "type": "tool_calls",
            "calls": [
                {
                    "id": "tc_1",
                    "type": "function",
                    "function": {"name": "vcd_summary", "arguments": '{"path":"run_01"}'},
                }
            ],
        },
        {"type": "finish", "finish_reason": "tool_calls"},
    ]


@pytest.mark.asyncio
async def test_harness_rejects_concurrent_start_run_atomically(test_db, tmp_path, monkeypatch):
    from agent_harness.harness import SessionBusyError

    user_id = test_db.add_user("carol", "pw")
    test_db.create_session("sess-race", user_id, title="RaceStudy")
    manager = _DummyManager(test_db, client_id="carol:sess-race")
    busy = set()
    gate = asyncio.Event()

    async def gated_stream(messages, tools, model, thinking_level):
        await gate.wait()
        yield {"type": "text_delta", "delta": "done"}
        yield {"type": "finish", "finish_reason": "stop"}

    harness = AgentHarness(stream_fn=gated_stream)
    monkeypatch.setattr(harness, "_project_root", str(tmp_path))

    async def slow_ensure(username):
        await asyncio.sleep(0.05)
        d = tmp_path / "logs" / username
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    monkeypatch.setattr(harness, "ensure_user_workspace", slow_ensure)

    r1, r2 = await asyncio.gather(
        harness.start_run(
            message="first",
            session_id="sess-race",
            username="carol",
            manager=manager,
            chat_db=test_db,
            busy_sessions=busy,
            persist_user_message=True,
        ),
        harness.start_run(
            message="second",
            session_id="sess-race",
            username="carol",
            manager=manager,
            chat_db=test_db,
            busy_sessions=busy,
            persist_user_message=True,
        ),
        return_exceptions=True,
    )

    tasks = [r for r in (r1, r2) if isinstance(r, asyncio.Task)]
    errors = [r for r in (r1, r2) if isinstance(r, SessionBusyError)]
    assert len(tasks) == 1
    assert len(errors) == 1

    gate.set()
    await tasks[0]
    assert "carol:sess-race" not in busy

    history = test_db.get_history("sess-race")
    user_msgs = [m["message"] for m in history if m["sender"] == "user"]
    assert user_msgs == ["first"]


def test_chat_endpoint_returns_409_when_session_busy(client, auth_headers):
    from unittest.mock import AsyncMock
    from agent_harness.harness import SessionBusyError
    from main import app

    sess_resp = client.post("/sessions", json={"title": "BusyChat"}, headers=auth_headers)
    assert sess_resp.status_code == 200
    session_id = sess_resp.json()["id"]

    app.state.agent_harness.start_run = AsyncMock(side_effect=SessionBusyError("Busy"))
    resp = client.post(
        "/chat",
        json={"session_id": session_id, "message": "hello"},
        headers=auth_headers,
    )
    assert resp.status_code == 409
    assert app.state.chat_db.get_history(session_id) == []


def test_websocket_rejects_unowned_session(client, auth_headers):
    from starlette.websockets import WebSocketDisconnect

    create_resp = client.post("/sessions", json={"title": "OwnerWS"}, headers=auth_headers)
    assert create_resp.status_code == 200
    session_id = create_resp.json()["id"]

    client.post("/register", json={"username": "ws_intruder", "password": "pw"})
    other_token = client.post("/login", json={"username": "ws_intruder", "password": "pw"}).json()["access_token"]

    with client.websocket_connect(f"/ws/{session_id}?token={other_token}") as ws:
        err_msg = json.loads(ws.receive_text())
        assert err_msg["type"] == "error"
        assert "Forbidden" in err_msg["message"]
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == 1008


def test_build_messages_coalesces_and_preserves_user_first(test_db, monkeypatch):
    import agent_harness.harness as harness_mod

    user_id = test_db.add_user("dave", "pw")
    test_db.create_session("sess-hist", user_id, title="HistTest")
    test_db.add_message("sess-hist", "agent", "Welcome")
    test_db.add_message("sess-hist", "user", "Q1 " + ("a" * 300))
    test_db.add_message("sess-hist", "agent", "A1")
    test_db.add_message("sess-hist", "agent", "A1 extra")  # consecutive assistant
    test_db.add_message("sess-hist", "user", "Q2")

    monkeypatch.setattr(harness_mod, "MAX_HISTORY_CHARS", 50)
    h = AgentHarness()
    msgs = h._build_messages(test_db, "sess-hist", "SYS", "Q2")
    assert msgs[0] == {"role": "system", "content": "SYS"}
    assert msgs[1]["role"] == "user"
    assert msgs[-1] == {"role": "user", "content": "Q2"}


def test_compact_messages_preserves_tool_call_pairs():
    sys_msg = {"role": "system", "content": "S" * 100}
    prior_user = {"role": "user", "content": "old question " + ("x" * 200)}
    prior_asst = {"role": "assistant", "content": "old answer " + ("y" * 200)}
    cur_user = {"role": "user", "content": "current task"}

    step1_asst = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}],
    }
    step1_tool = {"role": "tool", "tool_call_id": "c1", "content": "T1 " * 400}

    step2_asst = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}],
    }
    step2_tool = {"role": "tool", "tool_call_id": "c2", "content": "T2 " * 100}

    messages = [sys_msg, prior_user, prior_asst, cur_user, step1_asst, step1_tool, step2_asst, step2_tool]
    compacted = AgentHarness._compact_messages_for_step(messages, max_chars=900)

    assert compacted[0] == sys_msg
    assert any(m.get("content") == "current task" for m in compacted)
    # Every assistant tool_call in compacted has its matching tool_call_id response
    expected_ids = {
        tc["id"]
        for m in compacted
        if m.get("role") == "assistant"
        for tc in (m.get("tool_calls") or [])
    }
    actual_ids = {m["tool_call_id"] for m in compacted if m.get("role") == "tool"}
    assert expected_ids == actual_ids
    assert "c2" in actual_ids
    assert sum(AgentHarness._message_char_len(m) for m in compacted) <= 900


@pytest.mark.asyncio
async def test_run_simulation_does_not_block_event_loop_on_booksim_lock(tmp_path):
    import threading
    from models.booksim_git import get_user_booksim_lock

    ctx = ToolContext(
        username="lock_tester",
        session_id="sess-lock",
        session_title="LockStudy",
        manager=None,
        chat_db=None,
        compound_key="lock_tester:sess-lock",
        project_root=str(tmp_path),
    )
    cfg_dir = tmp_path / "logs" / "lock_tester" / "LockStudy" / "configs"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "mesh.cfg").write_text("topology = mesh;\n", encoding="utf-8")

    # Provide a tiny executable stub for booksim
    bin_dir = tmp_path / "logs" / "lock_tester" / "booksim" / "src"
    bin_dir.mkdir(parents=True)
    stub = bin_dir / "booksim"
    stub.write_text("#!/bin/sh\necho 'Total run time 0.1'\n", encoding="utf-8")
    stub.chmod(0o755)

    lock = get_user_booksim_lock("lock_tester")
    held = threading.Event()
    release = threading.Event()

    def _hold_lock():
        with lock:
            held.set()
            release.wait(timeout=2.0)

    t = threading.Thread(target=_hold_lock)
    t.start()
    held.wait(timeout=2.0)

    sim_task = asyncio.create_task(
        execute_tool(
            "run_simulation",
            json.dumps({"config_filepath": "configs/mesh.cfg", "run_descriptor": "nonblock"}),
            ctx,
        )
    )
    # Event loop stays responsive while background thread holds RLock
    await asyncio.sleep(0.05)
    assert not sim_task.done()

    release.set()
    t.join(timeout=2.0)
    res_str, _, is_err = await sim_task
    assert is_err is False
    assert json.loads(res_str)["success"] is True


@pytest.mark.asyncio
async def test_exec_cmd_cancellation_kills_process_group(tmp_path):
    import os
    import signal

    ctx = ToolContext(
        username="alice",
        session_id="sess-pg",
        session_title="PgStudy",
        manager=None,
        chat_db=None,
        compound_key="alice:sess-pg",
        project_root=str(tmp_path),
    )
    booksim_src = tmp_path / "logs" / "alice" / "booksim" / "src"
    booksim_src.mkdir(parents=True)
    pid_file = booksim_src / "child.pid"
    (booksim_src / "Makefile").write_text(
        f"all:\n\t@sh -c 'sleep 30 & echo $$! > {pid_file}; wait'\n",
        encoding="utf-8",
    )

    task = asyncio.create_task(execute_tool("exec_cmd", json.dumps({"command": "make"}), ctx))
    for _ in range(50):
        if pid_file.is_file() and pid_file.read_text().strip():
            break
        await asyncio.sleep(0.05)

    assert pid_file.is_file()
    child_pid = int(pid_file.read_text().strip())

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await asyncio.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


@pytest.mark.asyncio
async def test_harness_abort_mid_tool_finalizes_db_tool_record(test_db, tmp_path, monkeypatch):
    user_id = test_db.add_user("eve", "pw")
    test_db.create_session("sess-midtool", user_id, title="MidTool")
    manager = _DummyManager(test_db, client_id="eve:sess-midtool")
    busy = set()
    tool_started = asyncio.Event()

    async def tool_stream(messages, tools, model, thinking_level):
        yield {
            "type": "tool_calls",
            "calls": [
                {
                    "id": "call_mid",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'},
                }
            ],
        }
        yield {"type": "finish", "finish_reason": "tool_calls"}

    async def slow_execute_tool(name, args_raw, ctx):
        tool_started.set()
        await asyncio.sleep(10)
        return "{}", {}, False

    monkeypatch.setattr("agent_harness.harness.execute_tool", slow_execute_tool)

    harness = AgentHarness(stream_fn=tool_stream)
    monkeypatch.setattr(harness, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")

    await harness.start_run(
        message="Run tool",
        session_id="sess-midtool",
        username="eve",
        manager=manager,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await tool_started.wait()
    aborted = await harness.abort("eve", "sess-midtool", manager)
    assert aborted is True

    history = test_db.get_history("sess-midtool")
    tool_rows = [json.loads(m["message"]) for m in history if m["sender"] == "tool"]
    assert len(tool_rows) == 1
    assert tool_rows[0]["toolCallId"] == "call_mid"
    assert tool_rows[0]["phase"] == "result"
    assert tool_rows[0]["status"] == "failed"
    assert tool_rows[0]["isError"] is True


@pytest.mark.asyncio
async def test_execute_tool_enforces_per_tool_timeout(tmp_path, monkeypatch):
    import agent_harness.tools as tools_mod

    ctx = ToolContext(
        username="alice",
        session_id="sess-to",
        session_title="ToStudy",
        manager=None,
        chat_db=None,
        compound_key="alice:sess-to",
        project_root=str(tmp_path),
    )

    async def slow_handler(args, c):
        await asyncio.sleep(5)
        return "{}"

    monkeypatch.setitem(tools_mod._TOOL_HANDLERS, "read_file", slow_handler)
    res_str, _, is_err = await execute_tool(
        "read_file", json.dumps({"path": "a.txt"}), ctx, timeout_sec=0.05
    )
    assert is_err is True
    assert "timed out" in res_str


@pytest.mark.asyncio
async def test_harness_circuit_breaks_repeated_identical_failures(test_db, tmp_path, monkeypatch):
    user_id = test_db.add_user("frank", "pw")
    test_db.create_session("sess-cb", user_id, title="CBTest")
    manager = _DummyManager(test_db, client_id="frank:sess-cb")
    busy = set()
    calls = 0

    async def repeating_fail_stream(messages, tools, model, thinking_level):
        nonlocal calls
        calls += 1
        yield {
            "type": "tool_calls",
            "calls": [
                {
                    "id": f"call_{calls}",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"missing.txt"}'},
                }
            ],
        }
        yield {"type": "finish", "finish_reason": "tool_calls"}

    harness = AgentHarness(stream_fn=repeating_fail_stream)
    monkeypatch.setattr(harness, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")

    task = await harness.start_run(
        message="Read missing file",
        session_id="sess-cb",
        username="frank",
        manager=manager,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await task

    assert calls == 3
    done_msgs = [msg for _, msg in manager.sent if msg.get("type") == "done"]
    assert "consecutive identical failures" in done_msgs[-1]["finalText"]


@pytest.mark.asyncio
async def test_harness_turn_timeout_stops_gracefully(test_db, tmp_path, monkeypatch):
    user_id = test_db.add_user("grace", "pw")
    test_db.create_session("sess-tt", user_id, title="TTTest")
    manager = _DummyManager(test_db, client_id="grace:sess-tt")
    busy = set()

    async def slow_stream(messages, tools, model, thinking_level):
        await asyncio.sleep(2.0)
        yield {"type": "text_delta", "delta": "late"}

    harness = AgentHarness(stream_fn=slow_stream, turn_timeout_sec=0.05)
    monkeypatch.setattr(harness, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")

    task = await harness.start_run(
        message="Slow turn",
        session_id="sess-tt",
        username="grace",
        manager=manager,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await task

    assert "grace:sess-tt" not in busy
    done_msgs = [msg for _, msg in manager.sent if msg.get("type") == "done"]
    assert "time limit" in done_msgs[-1]["finalText"]


@pytest.mark.asyncio
async def test_nvidia_stream_retries_on_429_and_reports_length_truncation(test_db, tmp_path, monkeypatch):
    from agent_harness.nvidia_client import stream_chat_completion
    import agent_harness.nvidia_client as nc_mod

    attempts = 0

    class _Resp429:
        status_code = 429
        headers = {"retry-after": "0"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aread(self):
            return b"rate limited"

    class _Resp200:
        status_code = 200
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"content":"Partial answer"}}]}'
            yield 'data: {"choices":[{"delta":{},"finish_reason":"length"}]}'
            yield "data: [DONE]"

    class _RetryClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, headers=None, json=None):
            nonlocal attempts
            attempts += 1
            return _Resp429() if attempts == 1 else _Resp200()

    async def _fast_sleep(_):
        return None

    monkeypatch.setattr("agent_harness.nvidia_client.httpx.AsyncClient", _RetryClient)
    monkeypatch.setattr(nc_mod.asyncio, "sleep", _fast_sleep)

    events = []
    async for evt in stream_chat_completion(
        messages=[{"role": "user", "content": "hi"}],
        tools=[],
        model="nvidia/nemotron-3-ultra-550b-a55b",
        thinking_level="medium",
        api_key="test-key",
    ):
        events.append(evt)

    assert attempts == 2
    assert events[-1] == {"type": "finish", "finish_reason": "length"}

    # Verify harness surfaces truncation note on finish_reason == "length"
    user_id = test_db.add_user("heidi", "pw")
    test_db.create_session("sess-len", user_id, title="LenTest")
    manager = _DummyManager(test_db, client_id="heidi:sess-len")
    busy = set()

    async def len_stream(messages, tools, model, thinking_level):
        yield {"type": "text_delta", "delta": "Partial answer"}
        yield {"type": "finish", "finish_reason": "length"}

    harness = AgentHarness(stream_fn=len_stream)
    monkeypatch.setattr(harness, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")

    task = await harness.start_run(
        message="Long output",
        session_id="sess-len",
        username="heidi",
        manager=manager,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await task

    done_msgs = [msg for _, msg in manager.sent if msg.get("type") == "done"]
    assert "truncated" in done_msgs[-1]["finalText"]


def test_websocket_sends_run_state_and_pong_heartbeat(client, auth_headers):
    from main import app

    create_resp = client.post("/sessions", json={"title": "HeartbeatWS"}, headers=auth_headers)
    session_id = create_resp.json()["id"]
    token = auth_headers["Authorization"].split(" ")[1]

    app.state.agent_harness.is_running = lambda key: True
    with client.websocket_connect(f"/ws/{session_id}?token={token}") as ws:
        state_msg = json.loads(ws.receive_text())
        assert state_msg == {"type": "run_state", "running": True}

        ws.send_text(json.dumps({"type": "ping"}))
        pong_msg = json.loads(ws.receive_text())
        assert pong_msg == {"type": "pong"}


@pytest.mark.asyncio
async def test_harness_writes_structured_jsonl_trace(test_db, tmp_path, monkeypatch):
    user_id = test_db.add_user("ivan", "pw")
    test_db.create_session("sess-trace", user_id, title="TraceStudy")
    manager = _DummyManager(test_db, client_id="ivan:sess-trace")
    busy = set()
    step = 0

    async def traced_stream(messages, tools, model, thinking_level):
        nonlocal step
        step += 1
        if step == 1:
            yield {
                "type": "tool_calls",
                "calls": [
                    {
                        "id": "call_tr",
                        "type": "function",
                        "function": {"name": "list_dir", "arguments": '{"path": "."}'},
                    }
                ],
            }
            yield {"type": "finish", "finish_reason": "tool_calls", "usage": {"total_tokens": 42}}
        else:
            yield {"type": "text_delta", "delta": "Listed workspace."}
            yield {"type": "finish", "finish_reason": "stop", "usage": {"total_tokens": 55}}

    harness = AgentHarness(stream_fn=traced_stream)
    monkeypatch.setattr(harness, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")
    monkeypatch.setattr("agent_harness.harness.checkpoint_commit", lambda *a, **kw: {})

    task = await harness.start_run(
        message="List files",
        session_id="sess-trace",
        username="ivan",
        manager=manager,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await task

    trace_file = tmp_path / "logs" / "ivan" / "TraceStudy" / "agent_traces.jsonl"
    assert trace_file.is_file()
    records = [json.loads(line) for line in trace_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    events = [r["event"] for r in records]
    assert events == ["turn_start", "llm_step", "tool_exec", "llm_step", "turn_end"]
    assert records[1]["usage"] == {"total_tokens": 42}
    assert records[1]["finish_reason"] == "tool_calls"
    assert "llm_duration_ms" in records[1]
    assert records[2]["name"] == "list_dir"
    assert "duration_ms" in records[2]
    assert records[4]["status"] == "completed"


@pytest.mark.asyncio
async def test_stream_null_index_load_skill_cap_and_static_system_prompt(tmp_path, monkeypatch):
    from agent_harness.nvidia_client import stream_chat_completion
    from agent_harness.tools import MAX_OUTPUT_CHARS

    # F-14: index: null in tool_calls delta does not raise TypeError
    class _NullIdxResp:
        status_code = 200
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            yield 'data: {"choices":[{"delta":{"tool_calls":[{"index":null,"id":"tc_n","function":{"name":"list_dir","arguments":"{}"}}]}}]}'
            yield 'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}'
            yield "data: [DONE]"

    class _NullIdxClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, headers=None, json=None):
            return _NullIdxResp()

    monkeypatch.setattr("agent_harness.nvidia_client.httpx.AsyncClient", _NullIdxClient)
    evts = [
        e
        async for e in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="nvidia/nemotron-3-ultra-550b-a55b",
            api_key="test-key",
        )
    ]
    assert evts[0]["type"] == "tool_calls"
    assert evts[0]["calls"][0]["id"] == "tc_n"

    # F-15: load_skill caps huge skill documents
    skill_dir = tmp_path / "logs" / "alice" / "skills" / "big"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("x" * (MAX_OUTPUT_CHARS + 5000), encoding="utf-8")
    ctx = ToolContext(
        username="alice",
        session_id="s1",
        session_title="SessA",
        manager=None,
        chat_db=None,
        compound_key="alice:s1",
        project_root=str(tmp_path),
    )
    skill_out, _, skill_err = await execute_tool("load_skill", json.dumps({"name": "big"}), ctx)
    assert skill_err is False
    assert len(skill_out) <= MAX_OUTPUT_CHARS
    assert "truncated" in skill_out

    # F-16: system prompt is invariant across users/sessions; MEMORY.md & session_title go to session context
    (tmp_path / "agent" / "skills" / "big").mkdir(parents=True)
    (tmp_path / "agent" / "skills" / "big" / "SKILL.md").write_text("skill", encoding="utf-8")
    (tmp_path / "agent" / "SOUL.md").write_text("Static soul", encoding="utf-8")
    (tmp_path / "logs" / "alice" / "MEMORY.md").write_text("Alice private memory", encoding="utf-8")
    (tmp_path / "logs" / "bob").mkdir(parents=True)
    (tmp_path / "logs" / "bob" / "MEMORY.md").write_text("Bob private memory", encoding="utf-8")

    h = AgentHarness()
    monkeypatch.setattr(h, "_project_root", str(tmp_path))
    sys_a = h._build_system_prompt("alice", "SessionA")
    sys_b = h._build_system_prompt("bob", "SessionB")
    assert sys_a == sys_b
    assert "SessionA" not in sys_a
    assert "Alice private memory" not in sys_a

    ctx_note = h._build_session_context_note("alice", "SessionA")
    assert "SessionA" in ctx_note
    assert "Alice private memory" in ctx_note


@pytest.mark.asyncio
async def test_monitor_simulation_cleans_active_simulations():
    from routes.simulation_routes import monitor_simulation
    import io

    class _FakeProc:
        returncode = 0

        def wait(self):
            return 0

    class _FakeMgr:
        async def send_to_user(self, *args, **kwargs):
            pass

        async def broadcast(self, *args, **kwargs):
            pass

    active = {"logs/u/s/run_01": {"process": _FakeProc(), "log_file": io.StringIO()}}
    await monitor_simulation(
        _FakeProc(),
        "logs/u/s/run_01",
        _FakeMgr(),
        "/nonexistent/sim.log",
        active["logs/u/s/run_01"]["log_file"],
        username="u",
        active_simulations=active,
    )
    assert "logs/u/s/run_01" not in active


def _tool_row(
    tc_id: str,
    name: str,
    args: dict,
    result: str,
    *,
    is_error: bool = False,
    status: str | None = None,
) -> dict:
    return {
        "toolCallId": tc_id,
        "name": name,
        "title": name,
        "meta": args,
        "phase": "result",
        "status": status or ("failed" if is_error else "completed"),
        "isError": is_error,
        "result": result,
    }


def test_build_messages_immutable_tool_history(test_db):
    from agent_harness.harness import TOOL_HISTORY_RESULT_CHARS

    user_id = test_db.add_user("tier_user", "pw")
    sid = "sess-tier"
    test_db.create_session(sid, user_id, title="TierTest")

    sim_metrics = {
        "packet_latency_avg": 24.3,
        "network_latency_avg": 19.1,
        "accepted_packet_rate": 0.34,
        "injected_packet_rate": 0.35,
        "hops_avg": 5.3,
        "total_cycles": 10000,
    }
    sim_ok = json.dumps({
        "success": True,
        "run_directory": "logs/tier_user/TierTest/run_01",
        "config_file": "configs/mesh.cfg",
        "metrics": sim_metrics,
    })

    # Turn 1 (older)
    test_db.add_message(sid, "user", "Run old mesh")
    test_db.update_tool_message(sid, "t1", _tool_row("t1", "run_simulation", {"config_filepath": "configs/old.cfg", "run_descriptor": "old"}, sim_ok))
    test_db.update_tool_message(sid, "t2", _tool_row("t2", "exec_cmd", {"command": "make"}, json.dumps({"stdout": "OK " * 200})))
    test_db.add_message(sid, "agent", "Old sim finished.")

    # Turn 2 (middle)
    test_db.add_message(sid, "user", "Write and run new mesh")
    test_db.update_tool_message(sid, "t3", _tool_row("t3", "write_file", {"path": "configs/new.cfg", "content": "SECRET_FILE_CONTENT_XYZ"}, json.dumps({"success": True, "path": "configs/new.cfg", "bytes": 412})))
    test_db.update_tool_message(sid, "t4", _tool_row("t4", "edit_file", {"path": "booksim/src/x.cpp", "old_text": "OLD_SNIPPET", "new_text": "NEW_SNIPPET"}, json.dumps({"success": True, "path": "logs/tier_user/booksim/src/x.cpp"})))
    test_db.update_tool_message(sid, "t5", _tool_row("t5", "read_file", {"path": "configs/new.cfg", "start_line": 1, "end_line": 20}, "RAW_BODY_SHOULD_NOT_APPEAR"))
    test_db.update_tool_message(sid, "t6", _tool_row("t6", "run_simulation", {"config_filepath": "configs/new.cfg", "run_descriptor": "new"}, sim_ok))
    test_db.add_message(sid, "agent", "New sim finished.")

    # Turn 3 (latest assistant turn): identical exec_cmd result + failed sim + malformed JSON skipped
    test_db.add_message(sid, "user", "Check build")
    test_db.add_message(sid, "tool", "{not valid json")
    test_db.update_tool_message(sid, "t7", _tool_row("t7", "exec_cmd", {"command": "make"}, json.dumps({"stdout": "OK " * 200})))
    test_db.update_tool_message(sid, "t8", _tool_row("t8", "run_simulation", {"config_filepath": "configs/bad.cfg", "run_descriptor": "bad"}, json.dumps({"success": False, "error": "BookSim failed with exit code 1.", "log_snippet": "FATAL syntax error line 42"}), is_error=True))
    test_db.add_message(sid, "agent", "Build checked.")

    # Current user prompt
    test_db.add_message(sid, "user", "Compare runs")

    h = AgentHarness()
    msgs = h._build_messages(test_db, sid, "SYS", "Compare runs")

    # Never inject synthetic '[Previous turn actions ...]' text into assistant prose
    assert all("Previous turn actions" not in (m.get("content") or "") for m in msgs)

    # Past tool calls are reconstructed as structured assistant(tool_calls) + tool messages
    tool_call_msgs = [m for m in msgs if m["role"] == "assistant" and m.get("tool_calls")]
    assert len(tool_call_msgs) == 3
    tool_by_id = {m["tool_call_id"]: m["content"] for m in msgs if m["role"] == "tool"}

    # Clean final assistant replies stay free of tool digests
    plain_asst = [m["content"] for m in msgs if m["role"] == "assistant" and not m.get("tool_calls")]
    assert plain_asst == ["Old sim finished.", "New sim finished.", "Build checked."]

    # Older and newer run_simulation digests carry the same canonical fields and metrics
    for tc_id in ("t1", "t6"):
        digest = tool_by_id[tc_id]
        assert "config_file=configs/mesh.cfg" in digest
        assert "packet_latency_avg=24.3" in digest
        assert "accepted_packet_rate=0.34" in digest
        assert "injected_packet_rate=0.35" in digest
        assert "hops_avg=5.3" in digest
        assert "total_cycles=10000" in digest
        assert len(digest) <= TOOL_HISTORY_RESULT_CHARS

    # Identical tool call produces byte-identical digest regardless of turn age
    assert tool_by_id["t2"] == tool_by_id["t7"]

    # Bulky args stripped from reconstructed tool_calls, and read_file body omitted
    mid_calls = {tc["id"]: tc["function"] for tc in tool_call_msgs[1]["tool_calls"]}
    assert "SECRET_FILE_CONTENT_XYZ" not in mid_calls["t3"]["arguments"]
    assert "OLD_SNIPPET" not in mid_calls["t4"]["arguments"]
    assert "NEW_SNIPPET" not in mid_calls["t4"]["arguments"]
    assert "RAW_BODY_SHOULD_NOT_APPEAR" not in tool_by_id["t5"]
    assert "412 bytes" in tool_by_id["t3"]

    # Malformed tool row skipped, error + log_snippet preserved
    assert len(tool_call_msgs[2]["tool_calls"]) == 2
    assert "BookSim failed with exit code 1." in tool_by_id["t8"]
    assert "FATAL syntax error line 42" in tool_by_id["t8"]

    # Backwards-compatible recent kwarg is accepted and ignored
    raw_row = json.dumps(_tool_row("tb", "exec_cmd", {"command": "make"}, json.dumps({"stdout": "Z " * 300})))
    assert h._summarize_tool_row(raw_row, recent=True) == h._summarize_tool_row(raw_row, recent=False)
    assert h._format_tool_result_digest("exec_cmd", json.dumps({"stdout": "Z " * 300}), False, "completed", recent=True) == (
        h._format_tool_result_digest("exec_cmd", json.dumps({"stdout": "Z " * 300}), False, "completed", recent=False)
    )


def test_build_messages_flushes_orphan_tools_and_respects_budget(test_db, monkeypatch):
    import agent_harness.harness as harness_mod

    user_id = test_db.add_user("orphan_user", "pw")
    sid = "sess-orphan"
    test_db.create_session(sid, user_id, title="OrphanTest")

    test_db.add_message(sid, "user", "Attempt edit")
    test_db.update_tool_message(sid, "o1", _tool_row("o1", "edit_file", {"path": "booksim/src/a.cpp", "old_text": "x", "new_text": "y"}, json.dumps({"success": True, "path": "logs/orphan_user/booksim/src/a.cpp"})))
    test_db.update_tool_message(sid, "o2", _tool_row("o2", "exec_cmd", {"command": "make"}, "", status="running"))
    test_db.add_message(sid, "agent", "[Error] Stream timeout")
    test_db.add_message(sid, "user", "Try again")
    test_db.add_message(sid, "agent", "Retried cleanly.")
    test_db.add_message(sid, "user", "Final question")

    h = AgentHarness()
    msgs = h._build_messages(test_db, sid, "SYS", "Final question")
    # Structured tool_calls + tool messages stay paired before the next user turn
    roles = [m["role"] for m in msgs]
    assert roles == ["system", "user", "assistant", "tool", "tool", "user", "assistant", "user"]
    # Orphan tools attached to turn 1's tool block, NOT turn 2
    assert [tc["function"]["name"] for tc in msgs[2]["tool_calls"]] == ["edit_file", "exec_cmd"]
    assert msgs[3]["tool_call_id"] == "o1"
    assert msgs[4]["tool_call_id"] == "o2"
    assert msgs[4]["content"] == "interrupted"
    assert msgs[6]["content"] == "Retried cleanly."

    # Budget trimming still enforces oldest-turn dropping and user-first alternation
    monkeypatch.setattr(harness_mod, "MAX_HISTORY_CHARS", 100)
    trimmed = h._build_messages(test_db, sid, "SYS", "Final question")
    assert trimmed[0] == {"role": "system", "content": "SYS"}
    assert trimmed[1]["role"] == "user"
    assert trimmed[-1] == {"role": "user", "content": "Final question"}


@pytest.mark.asyncio
async def test_protected_write_paths_blocked_for_write_and_edit(tmp_path):
    ctx = ToolContext(
        username="alice",
        session_id="sess-prot",
        session_title="ProtStudy",
        manager=None,
        chat_db=None,
        compound_key="alice:sess-prot",
        project_root=str(tmp_path),
    )
    user_dir = tmp_path / "logs" / "alice"
    sess_dir = user_dir / "ProtStudy"
    booksim_src = user_dir / "booksim" / "src"
    git_hooks = user_dir / "booksim" / ".git" / "hooks"
    skills_dir = user_dir / "skills" / "vcd-analysis"
    for d in (sess_dir / "configs", booksim_src, git_hooks, skills_dir):
        d.mkdir(parents=True)

    protected_paths = [
        "booksim/src/Makefile",
        "booksim/.git/config",
        "booksim/.git/hooks/pre-commit",
        "skills/vcd-analysis/SKILL.md",
        "booksim/src/booksim",
        ".current_session",
        "agent_traces.jsonl",
        "configs/helper.sh",
        "booksim/src/extra.mk",
    ]
    # Pre-create files so edit_file actually hits the protection check instead of "not found"
    for rel in protected_paths:
        target = (
            user_dir / rel
            if rel.startswith(("booksim/", "skills/", ".current_session"))
            else sess_dir / rel
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("original-content\n", encoding="utf-8")

    for rel in protected_paths:
        res_w, _, err_w = await execute_tool(
            "write_file", json.dumps({"path": rel, "content": "pwned"}), ctx
        )
        assert err_w is True, f"write_file should block {rel}, got: {res_w}"
        assert json.loads(res_w)["success"] is False

        res_e, _, err_e = await execute_tool(
            "edit_file",
            json.dumps({"path": rel, "old_text": "original", "new_text": "pwned"}),
            ctx,
        )
        assert err_e is True, f"edit_file should block {rel}, got: {res_e}"
        assert json.loads(res_e)["success"] is False

    # Normal edits to BookSim C++ source and session configs still succeed
    (booksim_src / "routefunc.cpp").write_text("void route() {}\n", encoding="utf-8")
    _, _, err_cpp = await execute_tool(
        "edit_file",
        json.dumps({"path": "booksim/src/routefunc.cpp", "old_text": "route()", "new_text": "route_xy()"}),
        ctx,
    )
    assert err_cpp is False
    assert "route_xy()" in (booksim_src / "routefunc.cpp").read_text(encoding="utf-8")

    _, _, err_cfg = await execute_tool(
        "write_file",
        json.dumps({"path": "configs/test.cfg", "content": "k = 4;\n"}),
        ctx,
    )
    assert err_cfg is False
    assert (sess_dir / "configs" / "test.cfg").read_text(encoding="utf-8") == "k = 4;\n"


@pytest.mark.asyncio
async def test_sanitize_run_descriptor_and_session_dir_containment(tmp_path, monkeypatch):
    from agent_harness.tools import _sanitize_run_descriptor, resolve_safe_session_dir

    assert _sanitize_run_descriptor("../../escape") == "escape"
    assert _sanitize_run_descriptor("a/b\\c d") == "a_b_c_d"
    assert _sanitize_run_descriptor("") == "run"
    assert _sanitize_run_descriptor("___---") == "run"
    assert len(_sanitize_run_descriptor("x" * 120)) == 64

    # ToolContext.session_dir falls back to session_id when session_title escapes
    ctx = ToolContext(
        username="alice",
        session_id="safe-sess-1",
        session_title="../other",
        manager=None,
        chat_db=None,
        compound_key="alice:safe-sess-1",
        project_root=str(tmp_path),
    )
    expected_sess = str((tmp_path / "logs" / "alice" / "safe-sess-1").resolve())
    assert ctx.session_dir == expected_sess

    with pytest.raises(ValueError):
        resolve_safe_session_dir(str(tmp_path / "logs" / "alice"), "../bob", "../carol")

    # _append_trace also cannot escape logs/<username>
    h = AgentHarness()
    monkeypatch.setattr(h, "_project_root", str(tmp_path))
    h._append_trace("alice", "../other", {"event": "turn_start", "session_id": "safe-sess-1"})
    assert not (tmp_path / "logs" / "alice" / "other").exists()
    assert not (tmp_path / "logs" / "other").exists()
    assert (tmp_path / "logs" / "alice" / "safe-sess-1" / "agent_traces.jsonl").is_file()

    # _tool_run_simulation never creates directories outside ctx.session_dir
    cfg_dir = tmp_path / "logs" / "alice" / "safe-sess-1" / "configs"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "mesh.cfg").write_text("topology = mesh;\n", encoding="utf-8")
    bin_dir = tmp_path / "logs" / "alice" / "booksim" / "src"
    bin_dir.mkdir(parents=True)
    stub = bin_dir / "booksim"
    stub.write_text("#!/bin/sh\necho 'Total run time 0.1'\n", encoding="utf-8")
    stub.chmod(0o755)

    res_str, _, is_err = await execute_tool(
        "run_simulation",
        json.dumps({"config_filepath": "configs/mesh.cfg", "run_descriptor": "../../escape"}),
        ctx,
    )
    assert is_err is False
    parsed = json.loads(res_str)
    run_dir = (tmp_path / parsed["run_directory"]).resolve()
    assert run_dir.is_relative_to((tmp_path / "logs" / "alice" / "safe-sess-1").resolve())
    assert not (tmp_path / "logs" / "alice" / "escape").exists()
    assert not (tmp_path / "logs" / "escape").exists()


@pytest.mark.asyncio
async def test_resolve_preview_filepath_and_file_open_block_traversal(tmp_path):
    from agent_harness.tools import resolve_preview_filepath

    root = str(tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")
    (tmp_path / "logs" / "alice" / "Study" / "configs").mkdir(parents=True)
    (tmp_path / "logs" / "alice" / "Study" / "configs" / "a.cfg").write_text("k=4;\n", encoding="utf-8")
    (tmp_path / "logs" / "bob" / "s1").mkdir(parents=True)
    (tmp_path / "logs" / "bob" / "s1" / "a.cfg").write_text("secret", encoding="utf-8")

    assert resolve_preview_filepath("configs/../../etc/passwd", "alice", "Study", root) is None
    assert resolve_preview_filepath("logs/bob/s1/a.cfg", "alice", "Study", root) is None
    assert resolve_preview_filepath("logs/alice/../bob/s1/a.cfg", "alice", "Study", root) is None
    assert resolve_preview_filepath("", "alice", "Study", root) is None
    assert resolve_preview_filepath("configs/a.cfg", "alice", "Study", root) == "logs/alice/Study/configs/a.cfg"
    assert resolve_preview_filepath("docs/guide.md", "alice", "Study", root) == "docs/guide.md"

    mgr = _DummyManager(None, client_id="alice:sess-prev")
    ctx = ToolContext(
        username="alice",
        session_id="sess-prev",
        session_title="Study",
        manager=mgr,
        chat_db=None,
        compound_key="alice:sess-prev",
        project_root=root,
    )
    res_str, _, is_err = await execute_tool(
        "file_open", json.dumps({"filepath": "logs/bob/s1/a.cfg"}), ctx
    )
    assert is_err is True
    assert "denied" in res_str.lower()
    assert mgr.sent == []


@pytest.mark.asyncio
async def test_build_safe_env_allowlist_and_run_simulation_scrubs_env(tmp_path, monkeypatch):
    from agent_harness.tools import _build_safe_env

    ctx = ToolContext(
        username="alice",
        session_id="sess-env",
        session_title="EnvStudy",
        manager=None,
        chat_db=None,
        compound_key="alice:sess-env",
        project_root=str(tmp_path),
    )
    monkeypatch.setenv("NVIDIA_API_KEY", "nv-secret")
    monkeypatch.setenv("JWT_SECRET_KEY", "jwt-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "oai-secret")
    monkeypatch.setenv("DATABASE_PASSWORD", "db-secret")

    env = _build_safe_env(ctx)
    for forbidden in ("NVIDIA_API_KEY", "JWT_SECRET_KEY", "OPENAI_API_KEY", "DATABASE_PASSWORD"):
        assert forbidden not in env
    assert env["HOME"] == ctx.user_dir
    assert env["TMPDIR"] == str(tmp_path / "logs" / "alice" / ".tmp")
    assert "PATH" in env

    # Verify _tool_run_simulation passes scrubbed env to booksim subprocess
    cfg_dir = tmp_path / "logs" / "alice" / "EnvStudy" / "configs"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "mesh.cfg").write_text("topology = mesh;\n", encoding="utf-8")
    bin_dir = tmp_path / "logs" / "alice" / "booksim" / "src"
    bin_dir.mkdir(parents=True)
    stub = bin_dir / "booksim"
    stub.write_text(
        "#!/bin/sh\n"
        "echo \"LEAK:${NVIDIA_API_KEY:-clean}:${JWT_SECRET_KEY:-clean}:${OPENAI_API_KEY:-clean}:${DATABASE_PASSWORD:-clean}\"\n"
        "echo 'Total run time 0.1'\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)

    res_str, _, is_err = await execute_tool(
        "run_simulation",
        json.dumps({"config_filepath": "configs/mesh.cfg", "run_descriptor": "envcheck"}),
        ctx,
    )
    assert is_err is False
    parsed = json.loads(res_str)
    log_text = (tmp_path / parsed["log_file"]).read_text(encoding="utf-8")
    assert "LEAK:clean:clean:clean:clean" in log_text


def test_validate_exec_cmd_make_jobs_and_wrap_with_rlimits(tmp_path, monkeypatch):
    from agent_harness.tools import MAX_MAKE_JOBS, _validate_exec_cmd, _wrap_with_rlimits

    ctx = ToolContext(
        username="alice",
        session_id="sess-rl",
        session_title="RlStudy",
        manager=None,
        chat_db=None,
        compound_key="alice:sess-rl",
        project_root=str(tmp_path),
    )
    (tmp_path / "logs" / "alice" / "booksim" / "src").mkdir(parents=True)

    for bad_make in ("make -j", "make -j0", "make -j999"):
        argv, _, err = _validate_exec_cmd(bad_make, "", ctx)
        assert argv is None
        assert err and "not permitted" in err

    valid_j = min(2, MAX_MAKE_JOBS)
    argv_ok, _, err_ok = _validate_exec_cmd(f"make -j{valid_j}", "", ctx)
    assert err_ok is None
    assert argv_ok == ["make", f"-j{valid_j}"]

    # _wrap_with_rlimits with prlimit present
    monkeypatch.setattr("agent_harness.tools.exec_tools.shutil.which", lambda name: "/usr/bin/prlimit" if name == "prlimit" else None)
    wrapped = _wrap_with_rlimits(
        ["/bin/booksim", "config.cfg"],
        max_as_bytes=1024,
        max_fsize_bytes=2048,
        max_cpu_sec=300,
    )
    assert wrapped == [
        "/usr/bin/prlimit",
        "--as=1024",
        "--fsize=2048",
        "--cpu=300",
        "--core=0",
        "--",
        "/bin/booksim",
        "config.cfg",
    ]
    assert not any(flag.startswith("--nproc") for flag in wrapped)

    # _wrap_with_rlimits fallback when prlimit is absent
    monkeypatch.setattr("agent_harness.tools.exec_tools.shutil.which", lambda name: None)
    unwrapped = _wrap_with_rlimits(
        ["/bin/booksim", "config.cfg"],
        max_as_bytes=1024,
        max_fsize_bytes=2048,
        max_cpu_sec=300,
    )
    assert unwrapped == ["/bin/booksim", "config.cfg"]


@pytest.mark.asyncio
async def test_run_simulation_async_subprocess_success_timeout_and_cancel(tmp_path, monkeypatch):
    import agent_harness.tools as tools_mod
    from models.booksim_git import get_user_booksim_lock

    ctx = ToolContext(
        username="async_sim",
        session_id="sess-asim",
        session_title="AsyncSim",
        manager=None,
        chat_db=None,
        compound_key="async_sim:sess-asim",
        project_root=str(tmp_path),
    )
    cfg_dir = tmp_path / "logs" / "async_sim" / "AsyncSim" / "configs"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "mesh.cfg").write_text("topology = mesh;\n", encoding="utf-8")
    bin_dir = tmp_path / "logs" / "async_sim" / "booksim" / "src"
    bin_dir.mkdir(parents=True)
    stub = bin_dir / "booksim"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)

    captured_handles = []
    killed = []
    mode = {"behavior": "ok"}

    class _FakeAsyncProc:
        def __init__(self):
            self.pid = 424242
            self.returncode = 0
            self._waited = False

        async def wait(self):
            if mode["behavior"] == "hang" and not self._waited:
                self._waited = True
                await asyncio.sleep(30)
            return self.returncode

    async def _fake_create_subprocess_exec(*argv, stdout=None, **kwargs):
        captured_handles.append(stdout)
        if mode["behavior"] == "ok":
            stdout.write("Packet latency average = 12.5\nTotal run time 0.2\n")
            stdout.flush()
        return _FakeAsyncProc()

    def _fake_terminate(proc):
        killed.append(proc.pid)

    import agent_harness.tools.exec_tools as exec_tools_mod
    monkeypatch.setattr(tools_mod.asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)
    monkeypatch.setattr(exec_tools_mod, "_terminate_process_group", _fake_terminate)

    # 1. Success path parses metrics and closes log file
    res_ok, _, err_ok = await execute_tool(
        "run_simulation",
        json.dumps({"config_filepath": "configs/mesh.cfg", "run_descriptor": "ok"}),
        ctx,
    )
    assert err_ok is False
    parsed = json.loads(res_ok)
    assert parsed["success"] is True
    assert parsed["metrics"]["packet_latency_avg"] == 12.5
    assert captured_handles[-1].closed is True

    # 2. Timeout terminates process group and closes log file
    mode["behavior"] = "hang"
    orig_wait_for = asyncio.wait_for

    async def _short_wait_for(coro, timeout=None):
        if timeout == 300.0:
            return await orig_wait_for(coro, timeout=0.05)
        return await orig_wait_for(coro, timeout=timeout)

    monkeypatch.setattr(tools_mod.asyncio, "wait_for", _short_wait_for)
    res_to, _, err_to = await execute_tool(
        "run_simulation",
        json.dumps({"config_filepath": "configs/mesh.cfg", "run_descriptor": "timeout"}),
        ctx,
    )
    assert err_to is True
    assert "timed out" in res_to
    assert killed == [424242]
    assert captured_handles[-1].closed is True

    # 3. Cancellation terminates process group, closes log file, releases lock, and re-raises
    monkeypatch.setattr(tools_mod.asyncio, "wait_for", orig_wait_for)
    killed.clear()
    task = asyncio.create_task(
        execute_tool(
            "run_simulation",
            json.dumps({"config_filepath": "configs/mesh.cfg", "run_descriptor": "cancel"}),
            ctx,
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert killed == [424242]
    assert captured_handles[-1].closed is True
    lock = get_user_booksim_lock("async_sim")
    assert lock.acquire(blocking=False) is True
    lock.release()


@pytest.mark.asyncio
async def test_harness_offloads_db_and_turn_end_trace_off_event_loop(tmp_path, monkeypatch):
    import threading

    loop_thread_id = threading.get_ident()
    recorded: list[tuple[str, int]] = []

    class _ThreadRecordingDB:
        def get_session_title(self, session_id):
            recorded.append(("get_session_title", threading.get_ident()))
            return "OffloadStudy"

        def get_session_settings(self, session_id):
            recorded.append(("get_session_settings", threading.get_ident()))
            return {}

        def get_history(self, session_id):
            recorded.append(("get_history", threading.get_ident()))
            return []

        def add_message(self, session_id, sender, message):
            recorded.append((f"add_message:{sender}", threading.get_ident()))

        def update_tool_message(self, session_id, tc_id, data):
            recorded.append((f"update_tool_message:{data.get('phase')}", threading.get_ident()))

    db = _ThreadRecordingDB()
    mgr = _DummyManager(db, client_id="alice:sess-off")
    busy = set()
    step = 0

    async def tool_then_reply(messages, tools, model, thinking_level):
        nonlocal step
        step += 1
        if step == 1:
            yield {"type": "thinking_delta", "delta": "Checking."}
            yield {
                "type": "tool_calls",
                "calls": [
                    {
                        "id": "call_off",
                        "type": "function",
                        "function": {"name": "list_dir", "arguments": '{"path":"."}'},
                    }
                ],
            }
            yield {"type": "finish", "finish_reason": "tool_calls"}
        else:
            yield {"type": "text_delta", "delta": "All done."}
            yield {"type": "finish", "finish_reason": "stop"}

    h = AgentHarness(stream_fn=tool_then_reply)
    monkeypatch.setattr(h, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")
    monkeypatch.setattr("agent_harness.harness.checkpoint_commit", lambda *a, **kw: {})

    orig_append = h._append_trace

    def _recording_trace(username, session_title, record, session_id=""):
        recorded.append((f"trace:{record.get('event')}", threading.get_ident()))
        return orig_append(username, session_title, record, session_id)

    monkeypatch.setattr(h, "_append_trace", _recording_trace)

    task = await h.start_run(
        message="List workspace",
        session_id="sess-off",
        username="alice",
        manager=mgr,
        chat_db=db,
        busy_sessions=busy,
        persist_user_message=True,
    )
    await task

    names = [name for name, _ in recorded]
    for expected in (
        "get_session_title",
        "add_message:user",
        "update_tool_message:start",
        "update_tool_message:result",
        "add_message:thinking",
        "add_message:agent",
        "trace:turn_end",
    ):
        assert expected in names
    assert all(tid != loop_thread_id for _, tid in recorded), f"Blocking call ran on loop thread: {recorded}"

    # Verify abort/cancellation also offloads interrupted tool cleanup and turn_end trace
    recorded.clear()
    started = asyncio.Event()

    async def slow_tool_stream(messages, tools, model, thinking_level):
        yield {
            "type": "tool_calls",
            "calls": [
                {
                    "id": "call_cancel",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'},
                }
            ],
        }
        yield {"type": "finish", "finish_reason": "tool_calls"}

    async def blocking_exec(name, args_raw, ctx):
        started.set()
        await asyncio.sleep(10)
        return "{}", {}, False

    monkeypatch.setattr("agent_harness.harness.execute_tool", blocking_exec)
    h2 = AgentHarness(stream_fn=slow_tool_stream)
    monkeypatch.setattr(h2, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")
    monkeypatch.setattr(h2, "_append_trace", _recording_trace)

    await h2.start_run(
        message="Abort me",
        session_id="sess-off-cancel",
        username="alice",
        manager=mgr,
        chat_db=db,
        busy_sessions=busy,
    )
    await started.wait()
    await h2.abort("alice", "sess-off-cancel", mgr)

    cancel_names = [name for name, _ in recorded]
    assert "update_tool_message:result" in cancel_names
    assert "trace:turn_end" in cancel_names
    assert all(tid != loop_thread_id for _, tid in recorded), f"Cancel cleanup ran on loop thread: {recorded}"


def test_ws_routes_offloads_ownership_and_startup_error_persistence(client, auth_headers):
    import threading
    from main import app

    create_resp = client.post("/sessions", json={"title": "WsOffload"}, headers=auth_headers)
    assert create_resp.status_code == 200
    session_id = create_resp.json()["id"]
    token = auth_headers["Authorization"].split(" ")[1]

    called_threads: dict[str, list[int]] = {"belongs": [], "add_message": []}
    orig_belongs = app.state.chat_db.session_belongs_to_user
    orig_add_msg = app.state.chat_db.add_message
    orig_start_run = app.state.agent_harness.start_run

    def _wrapped_belongs(sid, uid):
        called_threads["belongs"].append(threading.get_ident())
        return orig_belongs(sid, uid)

    def _wrapped_add_msg(sid, sender, msg):
        called_threads["add_message"].append(threading.get_ident())
        return orig_add_msg(sid, sender, msg)

    loop_thread: list[int] = []

    async def _failing_start_run(**kwargs):
        loop_thread.append(threading.get_ident())
        raise RuntimeError("boom on start")

    app.state.chat_db.session_belongs_to_user = _wrapped_belongs
    app.state.chat_db.add_message = _wrapped_add_msg
    app.state.agent_harness.start_run = _failing_start_run
    try:
        with client.websocket_connect(f"/ws/{session_id}?token={token}") as ws:
            _ = json.loads(ws.receive_text())  # run_state
            ws.send_text("trigger error")
            err_msg = json.loads(ws.receive_text())
            assert err_msg == {"type": "error", "message": "boom on start"}
    finally:
        app.state.chat_db.session_belongs_to_user = orig_belongs
        app.state.chat_db.add_message = orig_add_msg
        app.state.agent_harness.start_run = orig_start_run

    assert loop_thread and called_threads["belongs"] and called_threads["add_message"]
    assert all(tid != loop_thread[0] for tid in called_threads["belongs"])
    assert all(tid != loop_thread[0] for tid in called_threads["add_message"])


@pytest.mark.asyncio
async def test_max_steps_constant_and_graceful_wrapup(test_db, tmp_path, monkeypatch):
    import agent_harness.harness as harness_mod

    assert harness_mod.MAX_AGENT_STEPS == 70
    assert harness_mod.TURN_TIMEOUT_SEC is None
    monkeypatch.setattr(harness_mod, "MAX_AGENT_STEPS", 2)

    user_id = test_db.add_user("wrap_user", "pw")
    test_db.create_session("sess-wrap", user_id, title="WrapStudy")
    mgr = _DummyManager(test_db, client_id="wrap_user:sess-wrap")
    busy = set()
    calls = []

    async def sweep_then_wrapup(messages, tools, model, thinking_level):
        calls.append({"tools_len": len(tools), "last_content": messages[-1].get("content", "")})
        if tools:
            idx = len(calls)
            yield {
                "type": "tool_calls",
                "calls": [
                    {
                        "id": f"call_w{idx}",
                        "type": "function",
                        "function": {"name": "list_dir", "arguments": '{"path":"."}'},
                    }
                ],
            }
            yield {"type": "finish", "finish_reason": "tool_calls"}
        else:
            yield {"type": "text_delta", "delta": "Completed 2 steps; 1 remaining."}
            yield {"type": "finish", "finish_reason": "stop"}

    h = AgentHarness(stream_fn=sweep_then_wrapup)
    monkeypatch.setattr(h, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")
    monkeypatch.setattr("agent_harness.harness.checkpoint_commit", lambda *a, **kw: {})

    task = await h.start_run(
        message="Run sweep",
        session_id="sess-wrap",
        username="wrap_user",
        manager=mgr,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await task

    assert len(calls) == 3
    assert calls[0]["tools_len"] > 0
    assert calls[1]["tools_len"] > 0
    assert calls[2]["tools_len"] == 0
    assert "maximum tool-call step limit" in calls[2]["last_content"]

    done_msgs = [msg for _, msg in mgr.sent if msg.get("type") == "done"]
    assert "Completed 2 steps; 1 remaining." in done_msgs[-1]["finalText"]
    assert "ask me to continue" in done_msgs[-1]["finalText"]

    history = test_db.get_history("sess-wrap")
    agent_msgs = [m["message"] for m in history if m["sender"] == "agent"]
    assert len(agent_msgs) == 1
    assert "Completed 2 steps; 1 remaining." in agent_msgs[0]

    trace_path = tmp_path / "logs" / "wrap_user" / "WrapStudy" / "agent_traces.jsonl"
    records = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(r.get("step") == "max_steps_wrapup" for r in records)
    assert records[-1]["status"] == "max_steps"

    # Fallback message still saved cleanly if wrap-up stream raises
    test_db.create_session("sess-wrap-fb", user_id, title="WrapFallback")
    mgr_fb = _DummyManager(test_db, client_id="wrap_user:sess-wrap-fb")

    async def failing_wrapup(messages, tools, model, thinking_level):
        if tools:
            yield {
                "type": "tool_calls",
                "calls": [
                    {
                        "id": f"call_fb_{len(messages)}",
                        "type": "function",
                        "function": {"name": "list_dir", "arguments": '{"path":"."}'},
                    }
                ],
            }
            yield {"type": "finish", "finish_reason": "tool_calls"}
        else:
            raise RuntimeError("wrap-up API failure")

    h_fb = AgentHarness(stream_fn=failing_wrapup)
    monkeypatch.setattr(h_fb, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")
    monkeypatch.setattr("agent_harness.harness.checkpoint_commit", lambda *a, **kw: {})

    task_fb = await h_fb.start_run(
        message="Run sweep",
        session_id="sess-wrap-fb",
        username="wrap_user",
        manager=mgr_fb,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await task_fb

    done_fb = [msg for _, msg in mgr_fb.sent if msg.get("type") == "done"]
    assert "Reached the maximum tool-call step limit for this turn." in done_fb[-1]["finalText"]


def test_is_context_length_error_classification():
    from agent_harness.harness import _is_context_length_error
    from agent_harness.nvidia_client import ProviderError

    # Positive matches
    positives = [
        ProviderError(
            "400 NVIDIA API context length exceeded: This model's maximum context length is 131072 tokens.",
            kind="context_length",
            status_code=400,
        ),
        ProviderError("400 prompt is too long: 150000 tokens > 131072 maximum", kind="bad_request", status_code=400),
        ProviderError("413 payload too large: too many tokens in prompt", kind="bad_request", status_code=413),
        ProviderError("422 token limit exceeded", kind="bad_request", status_code=422),
        ProviderError("NVIDIA stream error: context_length_exceeded", kind="stream_error", status_code=None),
        ProviderError("input length exceeds the maximum allowed", status_code=400),
        ProviderError("Context Window overflow", status_code=None),
    ]
    for err in positives:
        assert _is_context_length_error(err) is True, f"Expected True for {err!r}"

    # Negative matches
    negatives = [
        ProviderError("401 unauthorized: invalid api key", kind="auth", status_code=401),
        ProviderError("403 forbidden: context length", kind="auth", status_code=403),
        ProviderError("429 rate limit exceeded: too many tokens per minute", kind="rate_limit", status_code=429),
        ProviderError("429 context length", kind="rate_limit", status_code=None),
        ProviderError("500 internal server error: context length", kind="server", status_code=500),
        ProviderError("503 service unavailable", kind="server", status_code=503),
        ProviderError("NVIDIA API transport error: timed out", kind="transport", status_code=None),
        ProviderError("400 NVIDIA API bad request: unknown field temperature", kind="bad_request", status_code=400),
        ProviderError("400 invalid json body", kind="bad_request", status_code=400),
    ]
    for err in negatives:
        assert _is_context_length_error(err) is False, f"Expected False for {err!r}"


def test_compact_messages_emergency_strips_reasoning_and_shrinks_below_2000():
    sys_msg = {"role": "system", "content": "SYS"}
    cur_user = {"role": "user", "content": "Analyze output"}
    step1_asst = {
        "role": "assistant",
        "content": "",
        "reasoning_content": "R" * 1200,
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}],
    }
    step1_tool = {"role": "tool", "tool_call_id": "c1", "content": "A" * 1500}
    step2_asst = {
        "role": "assistant",
        "content": "",
        "reasoning_content": "Q" * 1000,
        "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}],
    }
    step2_tool = {"role": "tool", "tool_call_id": "c2", "content": "B" * 1200}

    messages = [sys_msg, cur_user, step1_asst, step1_tool, step2_asst, step2_tool]
    before = sum(AgentHarness._message_char_len(m) for m in messages)
    compacted = AgentHarness._compact_messages_for_step(messages, max_chars=700)
    after = sum(AgentHarness._message_char_len(m) for m in compacted)

    assert after < before
    assert compacted[0] == sys_msg
    assert compacted[1] == cur_user
    # reasoning_content stripped without mutating original dicts
    assert "reasoning_content" in step2_asst
    assert all(not m.get("reasoning_content") for m in compacted if m.get("role") == "assistant")
    # Tool pair intact and shrunk below 2000 chars down toward safe 300-char floor
    tool_msgs = [m for m in compacted if m.get("role") == "tool"]
    assert len(tool_msgs) == 1
    assert tool_msgs[0]["tool_call_id"] == "c2"
    assert len(tool_msgs[0]["content"]) < 600
    assert "[compacted for context budget]" in tool_msgs[0]["content"]


@pytest.mark.asyncio
async def test_harness_context_overflow_retries_and_succeeds_same_step(
    test_db, tmp_path, monkeypatch
):
    from agent_harness.nvidia_client import ProviderError

    user_id = test_db.add_user("ovf_user", "pw")
    sid = "sess-ovf-ok"
    test_db.create_session(sid, user_id, title="OverflowOK")
    test_db.add_message(sid, "user", "Old turn " + ("x" * 6000))
    test_db.add_message(sid, "agent", "Old answer " + ("y" * 6000))
    test_db.add_message(sid, "user", "Latest question")

    mgr = _DummyManager(test_db, client_id=f"ovf_user:{sid}")
    busy = set()
    attempt_sizes: list[int] = []

    async def overflow_then_ok(messages, tools, model, thinking_level):
        size = sum(AgentHarness._message_char_len(m) for m in messages)
        attempt_sizes.append(size)
        if len(attempt_sizes) == 1:
            raise ProviderError(
                "400 NVIDIA API context length exceeded: prompt is too long",
                kind="context_length",
                status_code=400,
            )
        yield {"type": "text_delta", "delta": "Recovered after compaction."}
        yield {"type": "finish", "finish_reason": "stop"}

    h = AgentHarness(stream_fn=overflow_then_ok)
    monkeypatch.setattr(h, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")
    monkeypatch.setattr("agent_harness.harness.checkpoint_commit", lambda *a, **kw: {})

    task = await h.start_run(
        message="Latest question",
        session_id=sid,
        username="ovf_user",
        manager=mgr,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await task

    assert len(attempt_sizes) == 2
    assert attempt_sizes[1] < attempt_sizes[0]
    done_msgs = [msg for _, msg in mgr.sent if msg.get("type") == "done"]
    assert done_msgs[-1]["finalText"] == "Recovered after compaction."

    trace_path = tmp_path / "logs" / "ovf_user" / "OverflowOK" / "agent_traces.jsonl"
    records = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    retries = [r for r in records if r.get("event") == "context_overflow_retry"]
    assert len(retries) == 1
    assert retries[0]["step"] == 1
    assert retries[0]["attempt"] == 1
    assert retries[0]["before_chars"] == attempt_sizes[0]
    assert retries[0]["after_chars"] == attempt_sizes[1]
    assert records[-1]["status"] == "completed"
    assert records[-1]["steps"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("delta_type", ["text_delta", "thinking_delta"])
async def test_harness_context_overflow_after_partial_output_does_not_retry(
    test_db, tmp_path, monkeypatch, delta_type
):
    from agent_harness.nvidia_client import ProviderError

    user_id = test_db.add_user(f"ovf_part_{delta_type}", "pw")
    sid = f"sess-ovf-part-{delta_type}"
    test_db.create_session(sid, user_id, title=f"OverflowPart_{delta_type}")
    test_db.add_message(sid, "user", "Old turn " + ("x" * 6000))
    test_db.add_message(sid, "agent", "Old answer " + ("y" * 6000))
    test_db.add_message(sid, "user", "Latest question")

    mgr = _DummyManager(test_db, client_id=f"ovf_part_{delta_type}:{sid}")
    busy = set()
    calls = 0

    async def partial_then_overflow(messages, tools, model, thinking_level):
        nonlocal calls
        calls += 1
        yield {"type": delta_type, "delta": "Partial output"}
        raise ProviderError(
            "400 NVIDIA API context length exceeded",
            kind="context_length",
            status_code=400,
        )

    h = AgentHarness(stream_fn=partial_then_overflow)
    monkeypatch.setattr(h, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")

    task = await h.start_run(
        message="Latest question",
        session_id=sid,
        username=f"ovf_part_{delta_type}",
        manager=mgr,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await task

    assert calls == 1
    err_msgs = [msg for _, msg in mgr.sent if msg.get("type") == "error"]
    assert len(err_msgs) == 1
    assert "context length" in err_msgs[0]["message"].lower()


@pytest.mark.asyncio
async def test_harness_context_overflow_stops_when_irreducible_or_exhausted(
    test_db, tmp_path, monkeypatch
):
    from agent_harness.nvidia_client import ProviderError

    # 1. Irreducible payload (only system + latest user message): stops after 1 call
    user_id = test_db.add_user("ovf_stop", "pw")
    sid_irr = "sess-ovf-irr"
    test_db.create_session(sid_irr, user_id, title="OverflowIrr")
    mgr_irr = _DummyManager(test_db, client_id=f"ovf_stop:{sid_irr}")
    busy = set()
    irr_calls = 0

    async def always_overflow_irr(messages, tools, model, thinking_level):
        nonlocal irr_calls
        irr_calls += 1
        raise ProviderError(
            "400 NVIDIA API context length exceeded",
            kind="context_length",
            status_code=400,
        )
        yield  # pragma: no cover

    h_irr = AgentHarness(stream_fn=always_overflow_irr)
    monkeypatch.setattr(h_irr, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")

    t1 = await h_irr.start_run(
        message="Short prompt",
        session_id=sid_irr,
        username="ovf_stop",
        manager=mgr_irr,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await t1
    assert irr_calls == 1
    assert any(m.get("type") == "error" for _, m in mgr_irr.sent)

    # 2. Reducible across retries, then exhausted at MAX_CONTEXT_OVERFLOW_RETRIES (2 -> 3 total calls)
    sid_exh = "sess-ovf-exh"
    test_db.create_session(sid_exh, user_id, title="OverflowExh")
    for idx in range(4):
        test_db.add_message(sid_exh, "user", f"Turn {idx} " + ("u" * 3000))
        test_db.add_message(sid_exh, "agent", f"Reply {idx} " + ("a" * 3000))
    test_db.add_message(sid_exh, "user", "Final prompt")
    mgr_exh = _DummyManager(test_db, client_id=f"ovf_stop:{sid_exh}")
    exh_calls = 0

    async def always_overflow_exh(messages, tools, model, thinking_level):
        nonlocal exh_calls
        exh_calls += 1
        raise ProviderError(
            "400 NVIDIA API context length exceeded",
            kind="context_length",
            status_code=400,
        )
        yield  # pragma: no cover

    h_exh = AgentHarness(stream_fn=always_overflow_exh)
    monkeypatch.setattr(h_exh, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")

    t2 = await h_exh.start_run(
        message="Final prompt",
        session_id=sid_exh,
        username="ovf_stop",
        manager=mgr_exh,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await t2
    assert exh_calls == 3  # 1 initial + 2 retries
    assert any(m.get("type") == "error" for _, m in mgr_exh.sent)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,status_code,msg",
    [
        ("rate_limit", 429, "429 NVIDIA API rate limit exceeded"),
        ("server", 500, "500 NVIDIA API server error"),
    ],
)
async def test_harness_non_overflow_provider_error_fails_without_retry(
    test_db, tmp_path, monkeypatch, kind, status_code, msg
):
    from agent_harness.nvidia_client import ProviderError

    user_id = test_db.add_user(f"non_ovf_{status_code}", "pw")
    sid = f"sess-non-ovf-{status_code}"
    test_db.create_session(sid, user_id, title=f"NonOvf_{status_code}")
    test_db.add_message(sid, "user", "Old turn " + ("x" * 6000))
    test_db.add_message(sid, "agent", "Old answer " + ("y" * 6000))
    test_db.add_message(sid, "user", "Latest question")

    mgr = _DummyManager(test_db, client_id=f"non_ovf_{status_code}:{sid}")
    busy = set()
    calls = 0

    async def non_overflow_stream(messages, tools, model, thinking_level):
        nonlocal calls
        calls += 1
        raise ProviderError(msg, kind=kind, status_code=status_code)
        yield  # pragma: no cover

    h = AgentHarness(stream_fn=non_overflow_stream)
    monkeypatch.setattr(h, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")

    task = await h.start_run(
        message="Latest question",
        session_id=sid,
        username=f"non_ovf_{status_code}",
        manager=mgr,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await task

    assert calls == 1
    err_msgs = [m for _, m in mgr.sent if m.get("type") == "error"]
    assert len(err_msgs) == 1
    assert err_msgs[0]["message"] == msg

    trace_path = tmp_path / "logs" / f"non_ovf_{status_code}" / f"NonOvf_{status_code}" / "agent_traces.jsonl"
    records = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert not any(r.get("event") == "context_overflow_retry" for r in records)


def test_ws_startup_error_persisted_with_bracket_prefix_and_filtered(client, auth_headers):
    from main import app

    create_resp = client.post("/sessions", json={"title": "WsErrPrefix"}, headers=auth_headers)
    assert create_resp.status_code == 200
    session_id = create_resp.json()["id"]
    token = auth_headers["Authorization"].split(" ")[1]

    orig_start_run = app.state.agent_harness.start_run

    async def _failing_start_run(**kwargs):
        raise RuntimeError("startup kaboom")

    app.state.agent_harness.start_run = _failing_start_run
    try:
        with client.websocket_connect(f"/ws/{session_id}?token={token}") as ws:
            _ = json.loads(ws.receive_text())  # run_state
            ws.send_text("hello")
            err_msg = json.loads(ws.receive_text())
            assert err_msg == {"type": "error", "message": "startup kaboom"}
    finally:
        app.state.agent_harness.start_run = orig_start_run

    history = app.state.chat_db.get_history(session_id)
    assert history[-1]["sender"] == "agent"
    assert history[-1]["message"] == "[Error] startup kaboom"

    msgs = AgentHarness()._build_messages(app.state.chat_db, session_id, "SYS", "follow-up")
    assert all("startup kaboom" not in str(m.get("content", "")) for m in msgs)


def test_prefix_immutability_and_session_context_placement(test_db, tmp_path, monkeypatch):
    user_id = test_db.add_user("cache_user", "pw")
    sid = "sess-cache"
    test_db.create_session(sid, user_id, title="CacheStudy")

    user_dir = tmp_path / "logs" / "cache_user"
    user_dir.mkdir(parents=True)
    mem_file = user_dir / "MEMORY.md"
    mem_file.write_text("Memory v1", encoding="utf-8")

    sim_ok = json.dumps({
        "success": True,
        "run_directory": "logs/cache_user/CacheStudy/run_01",
        "config_file": "configs/mesh.cfg",
        "metrics": {
            "packet_latency_avg": 18.2,
            "network_latency_avg": 14.0,
            "accepted_packet_rate": 0.4,
            "hops_avg": 4.0,
            "total_cycles": 5000,
        },
    })

    # Turn 1 (with tool call) and Turn 2
    test_db.add_message(sid, "user", "Turn 1 prompt")
    test_db.update_tool_message(sid, "tc1", _tool_row("tc1", "run_simulation", {"config_filepath": "configs/mesh.cfg"}, sim_ok))
    test_db.update_tool_message(sid, "tc2", _tool_row("tc2", "exec_cmd", {"command": "make"}, json.dumps({"stdout": "OK " * 150})))
    test_db.add_message(sid, "agent", "Turn 1 reply")

    test_db.add_message(sid, "user", "Turn 2 prompt")
    test_db.add_message(sid, "agent", "Turn 2 reply")

    # Turn 3 prompt
    test_db.add_message(sid, "user", "Turn 3 prompt")

    h = AgentHarness()
    monkeypatch.setattr(h, "_project_root", str(tmp_path))
    sys_prompt = "STATIC_SYS"
    ctx_v1 = h._build_session_context_note("cache_user", "CacheStudy")
    msgs_t3 = h._build_messages(test_db, sid, sys_prompt, "Turn 3 prompt", ctx_v1)

    # Session context attached only to latest user turn (turns[-1]), not turns[0]
    assert "[Session Context]" not in msgs_t3[1]["content"]
    assert "[Session Context]" in msgs_t3[-1]["content"]
    assert "Memory v1" in msgs_t3[-1]["content"]
    assert all("[Session Context]" not in m["content"] for m in msgs_t3[:-1])

    # Finish Turn 3, update MEMORY.md, start Turn 4
    test_db.add_message(sid, "agent", "Turn 3 reply")
    mem_file.write_text("Memory v2 updated", encoding="utf-8")
    test_db.add_message(sid, "user", "Turn 4 prompt")

    ctx_v2 = h._build_session_context_note("cache_user", "CacheStudy")
    msgs_t4 = h._build_messages(test_db, sid, sys_prompt, "Turn 4 prompt", ctx_v2)

    # System prompt and every turn prior to Turn 3 user message are byte-identical
    assert msgs_t4[0] == msgs_t3[0]
    assert msgs_t4[:-3] == msgs_t3[:-1]
    assert "Memory v2 updated" in msgs_t4[-1]["content"]
    assert all("[Session Context]" not in m["content"] for m in msgs_t4[:-1])


def test_hysteresis_trimming_and_compaction(test_db, monkeypatch):
    import agent_harness.harness as harness_mod

    # 1. _build_messages hysteresis: trims to <= int(history_budget * 0.75)
    user_id = test_db.add_user("hyst_user", "pw")
    sid = "sess-hyst"
    test_db.create_session(sid, user_id, title="HystTest")
    for i in range(30):
        test_db.add_message(sid, "user", f"U{i} " + ("u" * 980))
        test_db.add_message(sid, "agent", f"A{i} " + ("a" * 980))
    test_db.add_message(sid, "user", "Latest short prompt")

    monkeypatch.setattr(harness_mod, "MAX_HISTORY_CHARS", 25_000)
    h = AgentHarness()
    msgs = h._build_messages(test_db, sid, "SYS", "Latest short prompt")
    hist_chars = sum(len(m["content"]) for m in msgs[1:])
    assert hist_chars <= int(25_000 * harness_mod.COMPACTION_LOW_WATER_RATIO)
    assert msgs[1]["role"] == "user"
    assert msgs[-1]["content"] == "Latest short prompt"

    # 2. _compact_messages_for_step hysteresis at MAX_CONTEXT_CHARS
    sys_msg = {"role": "system", "content": "S" * 1_000}
    conv = [sys_msg]
    for i in range(20):
        conv.append({"role": "user", "content": f"U{i} " + ("x" * 3_500)})
        conv.append({"role": "assistant", "content": f"A{i} " + ("y" * 3_500)})
    conv.append({"role": "user", "content": "Current anchor"})
    assert sum(AgentHarness._message_char_len(m) for m in conv) > harness_mod.MAX_CONTEXT_CHARS

    compacted = AgentHarness._compact_messages_for_step(conv)
    low_water = int(harness_mod.MAX_CONTEXT_CHARS * harness_mod.COMPACTION_LOW_WATER_RATIO)
    compacted_len = sum(AgentHarness._message_char_len(m) for m in compacted)
    assert compacted_len <= low_water

    # Adding a small step stays within runway and does not trigger another front pop
    next_step = [
        *compacted,
        {"role": "assistant", "content": "small step " + ("z" * 1_000)},
        {"role": "user", "content": "follow up"},
    ]
    assert AgentHarness._compact_messages_for_step(next_step) == next_step

    # 3. Explicit smaller max_chars compacts directly to max_chars (not 0.75 * max_chars)
    small_conv = [
        {"role": "system", "content": "S" * 100},
        {"role": "user", "content": "U1 " + ("x" * 400)},
        {"role": "assistant", "content": "A1 " + ("y" * 400)},
        {"role": "user", "content": "U2 " + ("x" * 400)},
        {"role": "assistant", "content": "A2 " + ("y" * 400)},
        {"role": "user", "content": "Final"},
    ]
    # Total ~1715; max_chars=1000 drops only oldest pair (~806) -> ~909 (> 750)
    emergency = AgentHarness._compact_messages_for_step(small_conv, max_chars=1000)
    emergency_len = sum(AgentHarness._message_char_len(m) for m in emergency)
    assert 750 < emergency_len <= 1000


def test_extract_cache_metrics_and_prefix_hash():
    from agent_harness.harness import _extract_cache_metrics, _hash_messages_prefix

    assert _extract_cache_metrics(None) == {
        "prompt_tokens": None,
        "completion_tokens": None,
        "cached_tokens": None,
        "cache_hit_ratio": None,
    }
    assert _extract_cache_metrics({
        "prompt_tokens": 1000,
        "completion_tokens": 200,
        "prompt_tokens_details": {"cached_tokens": 750},
    }) == {
        "prompt_tokens": 1000,
        "completion_tokens": 200,
        "cached_tokens": 750,
        "cache_hit_ratio": 0.75,
    }
    assert _extract_cache_metrics({
        "prompt_tokens": 800,
        "completion_tokens": 50,
        "prompt_cache_hit_tokens": 200,
    }) == {
        "prompt_tokens": 800,
        "completion_tokens": 50,
        "cached_tokens": 200,
        "cache_hit_ratio": 0.25,
    }
    assert _extract_cache_metrics({
        "input_tokens": 500,
        "output_tokens": 100,
        "cached_tokens": 0,
        "cache_metrics_reported": False,
    }) == {
        "prompt_tokens": 500,
        "completion_tokens": 100,
        "cached_tokens": 0,
        "cache_hit_ratio": None,
    }
    assert _extract_cache_metrics({"prompt_tokens": 0, "cached_tokens": 0}) == {
        "prompt_tokens": 0,
        "completion_tokens": None,
        "cached_tokens": 0,
        "cache_hit_ratio": None,
    }

    h1 = _hash_messages_prefix([{"role": "system", "content": "S"}, {"role": "user", "content": "A"}])
    h2 = _hash_messages_prefix([{"role": "system", "content": "S"}, {"role": "user", "content": "B"}])
    h3 = _hash_messages_prefix([{"role": "system", "content": "S2"}, {"role": "user", "content": "B"}])
    assert len(h1) == 16
    assert h1 == h2
    assert h2 != h3


@pytest.mark.asyncio
async def test_llm_step_trace_telemetry_and_full_prompt_flag(test_db, tmp_path, monkeypatch):
    import agent_harness.harness as harness_mod

    monkeypatch.setattr(harness_mod, "MAX_AGENT_STEPS", 1)
    monkeypatch.delenv("INOCSIM_TRACE_FULL_PROMPTS", raising=False)

    user_id = test_db.add_user("tel_user", "pw")
    sid = "sess-tel"
    test_db.create_session(sid, user_id, title="TelemetryStudy")
    mgr = _DummyManager(test_db, client_id=f"tel_user:{sid}")
    busy = set()

    async def telemetry_stream(messages, tools, model, thinking_level):
        if tools:
            yield {
                "type": "tool_calls",
                "calls": [
                    {
                        "id": "call_tel",
                        "type": "function",
                        "function": {"name": "list_dir", "arguments": '{"path":"."}'},
                    }
                ],
            }
            yield {
                "type": "finish",
                "finish_reason": "tool_calls",
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 50,
                    "prompt_tokens_details": {"cached_tokens": 600},
                    "cache_metrics_reported": True,
                },
            }
        else:
            yield {"type": "text_delta", "delta": "Wrapup summary."}
            yield {
                "type": "finish",
                "finish_reason": "stop",
                "usage": {
                    "prompt_tokens": 1200,
                    "completion_tokens": 40,
                    "cached_tokens": 0,
                    "cache_metrics_reported": False,
                },
            }

    h = AgentHarness(stream_fn=telemetry_stream)
    monkeypatch.setattr(h, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")
    monkeypatch.setattr("agent_harness.harness.checkpoint_commit", lambda *a, **kw: {})

    task = await h.start_run(
        message="Check telemetry",
        session_id=sid,
        username="tel_user",
        manager=mgr,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await task

    trace_path = tmp_path / "logs" / "tel_user" / "TelemetryStudy" / "agent_traces.jsonl"
    records = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    llm_steps = [r for r in records if r.get("event") == "llm_step"]
    assert len(llm_steps) == 2

    step1, wrapup = llm_steps
    assert step1["step"] == 1
    assert isinstance(step1["ttft_ms"], float)
    assert step1["message_count"] >= 2
    assert step1["input_chars"] > 0
    assert len(step1["prefix_hash"]) == 16
    assert step1["prompt_tokens"] == 1000
    assert step1["completion_tokens"] == 50
    assert step1["cached_tokens"] == 600
    assert step1["cache_hit_ratio"] == 0.6
    assert "input_messages" not in step1

    assert wrapup["step"] == "max_steps_wrapup"
    assert isinstance(wrapup["ttft_ms"], float)
    assert wrapup["message_count"] > step1["message_count"]
    assert wrapup["input_chars"] > step1["input_chars"]
    assert len(wrapup["prefix_hash"]) == 16
    assert wrapup["prompt_tokens"] == 1200
    assert wrapup["completion_tokens"] == 40
    assert wrapup["cached_tokens"] == 0
    assert wrapup["cache_hit_ratio"] is None
    assert "input_messages" not in wrapup

    # Opt-in full prompt tracing includes input_messages
    monkeypatch.setenv("INOCSIM_TRACE_FULL_PROMPTS", "1")
    sid2 = "sess-tel-full"
    test_db.create_session(sid2, user_id, title="TelemetryFull")
    mgr2 = _DummyManager(test_db, client_id=f"tel_user:{sid2}")
    t2 = await h.start_run(
        message="Check full trace",
        session_id=sid2,
        username="tel_user",
        manager=mgr2,
        chat_db=test_db,
        busy_sessions=busy,
    )
    await t2
    trace_full = tmp_path / "logs" / "tel_user" / "TelemetryFull" / "agent_traces.jsonl"
    full_steps = [
        json.loads(line)
        for line in trace_full.read_text(encoding="utf-8").splitlines()
        if line.strip() and json.loads(line).get("event") == "llm_step"
    ]
    assert all("input_messages" in s for s in full_steps)


def test_ui_context_formatting_and_sanitization(tmp_path, monkeypatch):
    h = AgentHarness()
    monkeypatch.setattr(h, "_project_root", str(tmp_path))

    # Empty or invalid payload omits section
    note_empty = h._build_session_context_note("alice", "Study", None)
    assert "## UI Context" not in note_empty
    note_bad = h._build_session_context_note("alice", "Study", "not-a-dict")  # type: ignore[arg-type]
    assert "## UI Context" not in note_bad

    # File active tab with line, unsaved changes, virtual tabs, path stripping, and newline sanitization
    note = h._build_session_context_note(
        "alice",
        "Study",
        {
            "active_file": "logs/alice/Study/configs/mesh4x4.cfg",
            "active_line": 12,
            "open_files": [
                "logs/alice/Study/configs/mesh4x4.cfg",  # duplicate of active
                "logs/alice/booksim/src/routers/iq_router.cpp",
                "waveform:logs/alice/Study/run_01_mesh/booksim.vcd.gz",
                "logs/alice/Study/run_01_mesh/booksim.vcd.gz",
                "logs-viewer:Study",
                "simulation-runner:",
                "docs/booksim_manual.md",
            ],
            "dirty_files": [
                "logs/alice/Study/configs/mesh4x4.cfg",
                "logs/alice/booksim/src/routers/iq_router.cpp",
            ],
            "git_branch": "exp\nfeature-vc",
        },
    )
    assert "## UI Context" in note
    assert "- Active tab: configs/mesh4x4.cfg (line 12, unsaved changes)" in note
    assert (
        "- Other open tabs: booksim/src/routers/iq_router.cpp (unsaved), "
        "Waveform View (run_01_mesh/booksim.vcd.gz), "
        "Simulation Replay (run_01_mesh/booksim.vcd.gz), "
        "Logs, Simulation Runner, Docs (booksim_manual.md)"
    ) in note
    assert "- BookSim branch: exp feature-vc" in note
    assert "logs/alice/" not in note

    # Virtual tab ignores active_line; bool line ignored
    v_note = h._build_session_context_note(
        "alice",
        "Study",
        {
            "active_file": "simulation-runner:",
            "active_line": 7,
        },
    )
    assert "- Active tab: Simulation Runner" in v_note
    assert "line 7" not in v_note


@pytest.mark.asyncio
async def test_ui_context_injected_only_into_latest_llm_user_message(test_db, tmp_path, monkeypatch):
    user_id = test_db.add_user("ui_user", "pw")
    sid = "sess-ui"
    test_db.create_session(sid, user_id, title="UIStudy")
    manager = _DummyManager(test_db, client_id=f"ui_user:{sid}")
    busy = set()
    captured = {}

    async def fake_stream(messages, tools, model, thinking_level):
        captured["messages"] = list(messages)
        yield {"type": "text_delta", "delta": "Looks good."}
        yield {"type": "finish", "finish_reason": "stop"}

    h = AgentHarness(stream_fn=fake_stream)
    monkeypatch.setattr(h, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")
    monkeypatch.setattr("agent_harness.harness.checkpoint_commit", lambda *a, **kw: {})

    task = await h.start_run(
        message="Check this config",
        session_id=sid,
        username="ui_user",
        manager=manager,
        chat_db=test_db,
        busy_sessions=busy,
        persist_user_message=True,
        ui_context={
            "active_file": "logs/ui_user/UIStudy/configs/torus.cfg",
            "dirty_files": ["logs/ui_user/UIStudy/configs/torus.cfg"],
            "git_branch": "main",
        },
    )
    await task

    assert "## UI Context" not in captured["messages"][0]["content"]
    assert "configs/torus.cfg (unsaved changes)" in captured["messages"][-1]["content"]
    assert "BookSim branch: main" in captured["messages"][-1]["content"]
    # Persisted chat history stays clean
    user_rows = [m["message"] for m in test_db.get_history(sid) if m["sender"] == "user"]
    assert user_rows == ["Check this config"]


def test_ws_routes_forwards_ui_context_for_chat_and_internal_command(client, auth_headers):
    from main import app

    create_resp = client.post("/sessions", json={"title": "WsUiCtx"}, headers=auth_headers)
    assert create_resp.status_code == 200
    session_id = create_resp.json()["id"]
    token = auth_headers["Authorization"].split(" ")[1]

    calls = []
    orig_start_run = app.state.agent_harness.start_run

    async def _recording_start_run(**kwargs):
        calls.append(kwargs)

    app.state.agent_harness.start_run = _recording_start_run
    try:
        with client.websocket_connect(f"/ws/{session_id}?token={token}") as ws:
            _ = json.loads(ws.receive_text())  # run_state
            ctx = {"active_file": "logs/u/WsUiCtx/configs/a.cfg", "open_files": []}
            ws.send_text(json.dumps({"type": "chat", "text": "hello", "ui_context": ctx}))
            ws.send_text(json.dumps({"type": "internal-command", "text": "run", "ui_context": ctx}))
            ws.send_text("plain")
            # Send a ping/pong as a sync barrier so all prior frames are processed
            ws.send_text(json.dumps({"type": "ping"}))
            assert json.loads(ws.receive_text()) == {"type": "pong"}
    finally:
        app.state.agent_harness.start_run = orig_start_run

    assert len(calls) == 3
    assert calls[0]["message"] == "hello"
    assert calls[0]["persist_user_message"] is True
    assert calls[0]["ui_context"] == {"active_file": "logs/u/WsUiCtx/configs/a.cfg", "open_files": []}
    assert calls[1]["message"] == "run"
    assert calls[1]["persist_user_message"] is False
    assert calls[1]["ui_context"] == {"active_file": "logs/u/WsUiCtx/configs/a.cfg", "open_files": []}
    assert calls[2]["message"] == "plain"
    assert calls[2]["persist_user_message"] is True
    assert calls[2]["ui_context"] is None


@pytest.mark.asyncio
async def test_progressive_knowledge_manifest_and_user_md(tmp_path, monkeypatch):
    h = AgentHarness()
    sys_a = h._build_system_prompt("alice", "SessionA")
    sys_b = h._build_system_prompt("bob", "SessionB")

    # Deterministic and excludes BOOKSIM_KNOWLEDGE.md and PLAYBOOKS.md inline
    assert sys_a == sys_b
    assert "## BOOKSIM_KNOWLEDGE.md" not in sys_a
    assert "## PLAYBOOKS.md" not in sys_a
    assert "### On-Demand Skills (`load_skill`)" in sys_a
    assert "### On-Demand Reference (`load_knowledge`)" in sys_a

    # Parsed skill manifest with frontmatter descriptions
    for slug in ("vcd-analysis", "run-simulation", "compare-runs", "parameter-sweep"):
        assert f"- `{slug}`:" in sys_a
    assert "Load BEFORE inspecting .vcd/.vcd.gz traces" in sys_a

    # BookSim reference section index
    assert "`booksim`: sections = [" in sys_a
    for sec_slug in (
        "`topologies`",
        "`routing-algorithms`",
        "`traffic-patterns`",
        "`router-architecture-allocation`",
        "`common-errors-debugging`",
        "`performance-interpretation-guide`",
        "`working-configuration-templates`",
    ):
        assert sec_slug in sys_a

    # USER.md and MEMORY.md go into session context without changing system prompt
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "SOUL.md").write_text("Static soul", encoding="utf-8")
    (tmp_path / "agent" / "USER.md").write_text("Default user profile", encoding="utf-8")
    (tmp_path / "logs" / "alice").mkdir(parents=True)
    (tmp_path / "logs" / "alice" / "USER.md").write_text("Alice prefers terse answers.", encoding="utf-8")
    (tmp_path / "logs" / "alice" / "MEMORY.md").write_text("Alice prefers 4x4 torus.", encoding="utf-8")

    monkeypatch.setattr(h, "_project_root", str(tmp_path))
    sp_before = h._build_system_prompt("alice", "S1")
    ctx_note = h._build_session_context_note("alice", "S1")
    assert "## USER.md\nAlice prefers terse answers." in ctx_note
    assert "## MEMORY.md\nAlice prefers 4x4 torus." in ctx_note
    assert "Alice prefers terse answers." not in sp_before
    assert "Alice prefers 4x4 torus." not in sp_before
    assert h._build_system_prompt("bob", "S2") == sp_before


@pytest.mark.asyncio
async def test_load_knowledge_and_skills_and_fence_parsing(tmp_path):
    from agent_harness.tools import parse_markdown_sections
    from paths import get_project_root

    # Heading inside fenced code block must not create a fake section
    sample_md = "## Real One\n```md\n## Fake Inside Fence\n```\nBody.\n## 2. Second\nText.\n"
    parsed_secs = parse_markdown_sections(sample_md)
    assert [s["slug"] for s in parsed_secs] == ["real-one", "second"]

    ctx = ToolContext(
        username="alice",
        session_id="s1",
        session_title="Study",
        manager=None,
        chat_db=None,
        compound_key="alice:s1",
        project_root=get_project_root(),
    )

    # TOC when neither section nor query is given
    toc_raw, _, toc_err = await execute_tool("load_knowledge", json.dumps({"doc": "booksim"}), ctx)
    assert toc_err is False
    toc = json.loads(toc_raw)
    assert toc["doc"] == "booksim"
    assert len(toc["sections"]) == 7
    assert len(toc_raw) < 2000

    # Valid section returns only that section and records loaded_knowledge
    sec_raw, _, sec_err = await execute_tool(
        "load_knowledge", json.dumps({"doc": "booksim", "section": "topologies"}), ctx
    )
    assert sec_err is False
    assert "## 1. Topologies" in sec_raw
    assert "## 2. Routing Algorithms" not in sec_raw
    assert "booksim:topologies" in ctx.loaded_knowledge

    # Invalid section returns is_error=True with available_sections
    bad_sec_raw, _, bad_sec_err = await execute_tool(
        "load_knowledge", json.dumps({"doc": "booksim", "section": "nonexistent"}), ctx
    )
    assert bad_sec_err is True
    bad_sec = json.loads(bad_sec_raw)
    assert "topologies" in bad_sec["available_sections"]

    # Query returns ranked relevant sections
    q_raw, _, q_err = await execute_tool(
        "load_knowledge", json.dumps({"doc": "booksim", "query": "dragonfly ugal"}), ctx
    )
    assert q_err is False
    q_data = json.loads(q_raw)
    assert "topologies" in q_data["returned_sections"]
    assert "dragonfly" in q_data["content"].lower()

    # Unknown doc returns is_error=True with available_docs
    bad_doc_raw, _, bad_doc_err = await execute_tool(
        "load_knowledge", json.dumps({"doc": "unknown_doc"}), ctx
    )
    assert bad_doc_err is True
    assert json.loads(bad_doc_raw)["available_docs"] == ["booksim", "platform"]

    # Every playbook skill + vcd-analysis loads cleanly with frontmatter stripped
    for skill_name in ("vcd-analysis", "run-simulation", "compare-runs", "parameter-sweep"):
        out, _, err = await execute_tool("load_skill", json.dumps({"name": skill_name}), ctx)
        assert err is False, f"Failed loading skill {skill_name}: {out}"
        assert not out.lstrip().startswith("---\n")
        assert skill_name in ctx.loaded_skills


def test_cross_turn_digest_warns_compacted_for_skills_and_knowledge():
    h = AgentHarness()
    skill_digest = h._format_tool_result_digest("load_skill", "full skill text", False, "completed")
    know_digest = h._format_tool_result_digest("load_knowledge", "full section text", False, "completed")
    assert "compacted" in skill_digest.lower()
    assert "re-call" in skill_digest.lower()
    assert "compacted" in know_digest.lower()
    assert "re-call" in know_digest.lower()
    assert h._format_tool_result_digest("read_file", "file body", False, "completed") == "ok"


@pytest.mark.asyncio
async def test_static_knowledge_and_skills_protected_from_writes(tmp_path):
    ctx = ToolContext(
        username="alice",
        session_id="s1",
        session_title="Study",
        manager=None,
        chat_db=None,
        compound_key="alice:s1",
        project_root=str(tmp_path),
    )
    (tmp_path / "logs" / "alice" / "Study" / "configs").mkdir(parents=True)
    (tmp_path / "logs" / "alice" / "skills" / "vcd-analysis").mkdir(parents=True)
    (tmp_path / "logs" / "alice" / "BOOKSIM_KNOWLEDGE.md").write_text("orig", encoding="utf-8")
    (tmp_path / "logs" / "alice" / "AGENTS.md").write_text("orig", encoding="utf-8")
    (tmp_path / "logs" / "alice" / "skills" / "vcd-analysis" / "SKILL.md").write_text("orig", encoding="utf-8")

    for blocked in (
        "logs/alice/BOOKSIM_KNOWLEDGE.md",
        "logs/alice/AGENTS.md",
        "logs/alice/skills/vcd-analysis/SKILL.md",
    ):
        res, _, is_err = await execute_tool(
            "write_file", json.dumps({"path": blocked, "content": "hacked"}), ctx
        )
        assert is_err is True, f"Expected write block for {blocked}, got {res}"

    # MEMORY.md and configs/*.cfg remain writable
    for allowed in ("MEMORY.md", "configs/mesh4x4.cfg"):
        res, _, is_err = await execute_tool(
            "write_file", json.dumps({"path": allowed, "content": "ok content"}), ctx
        )
        assert is_err is False, f"Expected write allowed for {allowed}, got {res}"


@pytest.mark.asyncio
async def test_vcd_tools_emit_soft_skill_hint_once_per_turn(tmp_path, monkeypatch):
    import routes.vcd_routes as vcd_routes

    vcd_file = tmp_path / "logs" / "alice" / "Study" / "run_01" / "booksim.vcd"
    vcd_file.parent.mkdir(parents=True)
    vcd_file.write_text("$enddefinitions $end\n", encoding="utf-8")

    class _FakeIndex:
        def read_cycles_filtered(self, *args, **kwargs):
            return []

        def get_flit_trace(self, *args, **kwargs):
            return {"timedRoute": [], "events": []}

    monkeypatch.setattr(vcd_routes, "_get_index", lambda path: _FakeIndex())

    ctx = ToolContext(
        username="alice",
        session_id="s1",
        session_title="Study",
        manager=None,
        chat_db=None,
        compound_key="alice:s1",
        project_root=str(tmp_path),
    )

    # First call without vcd-analysis loaded includes hint
    r1_raw, _, err1 = await execute_tool(
        "vcd_inspect_cycles", json.dumps({"path": "run_01", "start": 0, "end": 5}), ctx
    )
    assert err1 is False
    assert "load_skill('vcd-analysis')" in json.loads(r1_raw).get("hint", "")

    # Second call in same turn does not repeat hint
    r2_raw, _, err2 = await execute_tool(
        "vcd_trace_flit", json.dumps({"path": "run_01", "flit": 1}), ctx
    )
    assert err2 is False
    assert "hint" not in json.loads(r2_raw)


@pytest.mark.asyncio
async def test_open_logs_and_open_trace_view_tools(test_db, tmp_path, monkeypatch):
    import routes.vcd_routes as vcd_routes

    manager = _DummyManager(test_db, client_id="alice:s1")
    session_dir = tmp_path / "logs" / "alice" / "Study"
    run_with_vcd = session_dir / "run_01_mesh"
    run_without_vcd = session_dir / "run_02_novcd"
    run_with_vcd.mkdir(parents=True)
    run_without_vcd.mkdir(parents=True)
    (run_with_vcd / "booksim.vcd.gz").write_bytes(b"fake")

    fake_signals = [
        {"name": "router_0.in_0.vc_0.occupancy", "sid": "s1", "id": "s1"},
        {"name": "router_5.in_0.vc_0.occupancy", "sid": "s2", "id": "s2"},
        {"name": "router_5.in_0.vc_1.occupancy", "sid": "s3", "id": "s3"},
        {"name": "node_0.link.valid", "sid": "s4", "id": "s4"},
    ]

    class _FakeWaveIndex:
        def get_waveform_meta(self):
            return {"signals": fake_signals}

    monkeypatch.setattr(vcd_routes, "_get_index", lambda path: _FakeWaveIndex())

    ctx = ToolContext(
        username="alice",
        session_id="s1",
        session_title="Study",
        manager=manager,
        chat_db=test_db,
        compound_key="alice:s1",
        project_root=str(tmp_path),
    )

    # open_logs without folder
    r0, _, err0 = await execute_tool("open_logs", json.dumps({}), ctx)
    assert err0 is False
    assert json.loads(r0)["run_folder"] is None
    assert manager.sent[-1] == (
        "alice:s1",
        {"type": "open-logs", "tab": "logs-viewer:alice/Study", "run_folder": None},
    )

    # open_logs with valid run folder
    r1, _, err1 = await execute_tool("open_logs", json.dumps({"run_folder": "run_01_mesh"}), ctx)
    assert err1 is False
    assert manager.sent[-1] == (
        "alice:s1",
        {"type": "open-logs", "tab": "logs-viewer:alice/Study", "run_folder": "run_01_mesh"},
    )

    # open_logs rejects traversal and unknown folder (returning available_runs)
    _, _, err_trav = await execute_tool("open_logs", json.dumps({"run_folder": "../other"}), ctx)
    assert err_trav is True
    bad_raw, _, err_bad = await execute_tool("open_logs", json.dumps({"run_folder": "run_99"}), ctx)
    assert err_bad is True
    assert "run_01_mesh" in json.loads(bad_raw)["available_runs"]

    # open_trace_view: replay (Network Visualizer)
    rr, _, err_r = await execute_tool(
        "open_trace_view",
        json.dumps({"run_folder": "run_01_mesh", "view": "replay"}),
        ctx,
    )
    assert err_r is False
    assert manager.sent[-1] == (
        "alice:s1",
        {"type": "file-preview", "data": "logs/alice/Study/run_01_mesh/booksim.vcd.gz"},
    )

    # open_trace_view: waveform (Waveform View)
    rw, _, err_w = await execute_tool(
        "open_trace_view",
        json.dumps({"run_folder": "run_01_mesh", "view": "waveform"}),
        ctx,
    )
    assert err_w is False
    assert manager.sent[-1] == (
        "alice:s1",
        {"type": "file-preview", "data": "waveform:logs/alice/Study/run_01_mesh/booksim.vcd.gz"},
    )

    # open_trace_view with cycle, router, flit, and zoom emits trace-navigate
    rn_raw, _, err_n = await execute_tool(
        "open_trace_view",
        json.dumps({"run_folder": "run_01_mesh", "view": "replay", "cycle": 142, "router": 5, "flit": 18, "zoom": True}),
        ctx,
    )
    assert err_n is False
    rn = json.loads(rn_raw)
    assert rn["cycle"] == 142
    assert rn["router"] == 5
    assert rn["flit"] == 18
    assert rn["zoom"] is True
    assert manager.sent[-1] == (
        "alice:s1",
        {
            "type": "trace-navigate",
            "tab": "logs/alice/Study/run_01_mesh/booksim.vcd.gz",
            "filepath": "logs/alice/Study/run_01_mesh/booksim.vcd.gz",
            "view": "replay",
            "cycle": 142,
            "router": 5,
            "flit": 18,
            "zoom": True,
            "add_signals": [],
            "remove_signals": [],
        },
    )

    # open_trace_view waveform with cycle
    rw_nav, _, err_wnav = await execute_tool(
        "open_trace_view",
        json.dumps({"run_folder": "run_01_mesh", "view": "waveform", "cycle": 80}),
        ctx,
    )
    assert err_wnav is False
    assert json.loads(rw_nav)["cycle"] == 80
    assert manager.sent[-1] == (
        "alice:s1",
        {
            "type": "trace-navigate",
            "tab": "waveform:logs/alice/Study/run_01_mesh/booksim.vcd.gz",
            "filepath": "logs/alice/Study/run_01_mesh/booksim.vcd.gz",
            "view": "waveform",
            "cycle": 80,
            "router": None,
            "flit": None,
            "zoom": False,
            "add_signals": [],
            "remove_signals": [],
        },
    )

    # open_trace_view waveform add_signals (glob + exact) & remove_signals (clear all)
    rsig_raw, _, err_sig = await execute_tool(
        "open_trace_view",
        json.dumps({
            "run_folder": "run_01_mesh",
            "view": "waveform",
            "remove_signals": ["*"],
            "add_signals": ["router_5.*.occupancy", "node_0.link.valid"],
        }),
        ctx,
    )
    assert err_sig is False
    rsig = json.loads(rsig_raw)
    assert rsig["removed_signals"] == ["*"]
    assert rsig["added_signals"] == [
        "router_5.in_0.vc_0.occupancy",
        "router_5.in_0.vc_1.occupancy",
        "node_0.link.valid",
    ]
    assert manager.sent[-1][1]["add_signals"] == rsig["added_signals"]
    assert manager.sent[-1][1]["remove_signals"] == ["*"]

    # open_trace_view waveform remove specific signal by substring
    rrem_raw, _, err_rem = await execute_tool(
        "open_trace_view",
        json.dumps({
            "run_folder": "run_01_mesh",
            "view": "waveform",
            "remove_signals": ["vc_1.occupancy"],
        }),
        ctx,
    )
    assert err_rem is False
    assert json.loads(rrem_raw)["removed_signals"] == ["router_5.in_0.vc_1.occupancy"]

    # unmatched add_signals returns error + sample_signals
    rmiss_raw, _, err_miss = await execute_tool(
        "open_trace_view",
        json.dumps({"run_folder": "run_01_mesh", "view": "waveform", "add_signals": ["no_such_sig"]}),
        ctx,
    )
    assert err_miss is True
    assert "router_0.in_0.vc_0.occupancy" in json.loads(rmiss_raw)["sample_signals"]

    # rejects add/remove signals on replay view
    _, _, err_sig_rep = await execute_tool(
        "open_trace_view",
        json.dumps({"run_folder": "run_01_mesh", "view": "replay", "add_signals": ["node_0"]}),
        ctx,
    )
    assert err_sig_rep is True

    # open_trace_view rejects zoom on waveform or without router/flit
    _, _, err_zwave = await execute_tool(
        "open_trace_view",
        json.dumps({"run_folder": "run_01_mesh", "view": "waveform", "router": 0, "zoom": True}),
        ctx,
    )
    assert err_zwave is True
    _, _, err_zno = await execute_tool(
        "open_trace_view",
        json.dumps({"run_folder": "run_01_mesh", "view": "replay", "zoom": True}),
        ctx,
    )
    assert err_zno is True

    # open_trace_view rejects invalid negative/bool cycle
    _, _, err_neg = await execute_tool(
        "open_trace_view",
        json.dumps({"run_folder": "run_01_mesh", "view": "replay", "cycle": -5}),
        ctx,
    )
    assert err_neg is True
    _, _, err_bool = await execute_tool(
        "open_trace_view",
        json.dumps({"run_folder": "run_01_mesh", "view": "replay", "cycle": True}),
        ctx,
    )
    assert err_bool is True

    # open_trace_view rejects invalid view and run without VCD
    _, _, err_view = await execute_tool(
        "open_trace_view",
        json.dumps({"run_folder": "run_01_mesh", "view": "invalid"}),
        ctx,
    )
    assert err_view is True
    novcd_raw, _, err_novcd = await execute_tool(
        "open_trace_view",
        json.dumps({"run_folder": "run_02_novcd", "view": "waveform"}),
        ctx,
    )
    assert err_novcd is True
    assert "No VCD trace" in json.loads(novcd_raw)["error"]






