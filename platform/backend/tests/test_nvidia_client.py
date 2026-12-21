import asyncio
import json
import logging

import httpx
import pytest
import pytest_asyncio

import agent_harness.nvidia_client as nc_mod
from agent_harness.nvidia_client import (
    DEFAULT_MAX_TOKENS,
    ProviderError,
    _build_payload,
    close_http_client,
    fetch_nemotron_models,
    get_http_client,
    stream_chat_completion,
)


class _ChunkedByteStream(httpx.AsyncByteStream):
    def __init__(self, lines: list[str], delay_sec: float = 0.0, exc_after: int | None = None):
        self._lines = lines
        self._delay_sec = delay_sec
        self._exc_after = exc_after

    async def __aiter__(self):
        for idx, line in enumerate(self._lines):
            if self._delay_sec > 0:
                await asyncio.sleep(self._delay_sec)
            if self._exc_after is not None and idx >= self._exc_after:
                raise httpx.RemoteProtocolError("peer closed connection mid-stream")
            yield (line + "\n").encode("utf-8")


def _sse_response(
    lines: list[str],
    status_code: int = 200,
    delay_sec: float = 0.0,
    exc_after: int | None = None,
) -> httpx.Response:
    return httpx.Response(
        status_code=status_code,
        headers={"content-type": "text/event-stream"},
        stream=_ChunkedByteStream(lines, delay_sec=delay_sec, exc_after=exc_after),
    )


@pytest_asyncio.fixture(autouse=True)
async def _isolate_nvidia_client(monkeypatch):
    nc_mod._MODEL_CAPABILITIES.clear()
    await close_http_client()
    monkeypatch.setattr(nc_mod, "_compute_retry_delay", lambda *a, **kw: 0.0)
    yield
    nc_mod._MODEL_CAPABILITIES.clear()
    await close_http_client()


def _install_mock_transport(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(30.0))
    monkeypatch.setattr(nc_mod, "_http_client", client)
    monkeypatch.setattr(nc_mod, "_http_client_loop", asyncio.get_running_loop())
    monkeypatch.setattr(nc_mod, "_http_client_factory", httpx.AsyncClient)
    return client


@pytest.mark.asyncio
async def test_dropped_stream_mid_tool_call_retries_cleanly(monkeypatch):
    calls_made = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls_made
        calls_made += 1
        if calls_made == 1:
            return _sse_response(
                [
                    'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"tc_1","function":{"name":"write_file","arguments":"{\\"path\\":\\"a"}}]}}]}',
                ]
            )
        return _sse_response(
            [
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"tc_1","function":{"name":"write_file","arguments":"{\\"path\\":\\"a.txt\\"}"}}]},"finish_reason":"tool_calls"}]}',
                "data: [DONE]",
            ]
        )

    _install_mock_transport(monkeypatch, handler)

    events = [
        evt
        async for evt in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="nvidia/nemotron-3-ultra-550b-a55b",
            api_key="test-key",
            base_url="https://mock.nim/v1",
        )
    ]

    assert calls_made == 2
    assert events == [
        {
            "type": "tool_calls",
            "calls": [
                {
                    "id": "tc_1",
                    "type": "function",
                    "function": {"name": "write_file", "arguments": '{"path":"a.txt"}'},
                }
            ],
        },
        {"type": "finish", "finish_reason": "tool_calls"},
    ]


@pytest.mark.asyncio
async def test_finish_length_drops_truncated_tool_calls(monkeypatch, caplog):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _sse_response(
            [
                'data: {"choices":[{"delta":{"content":"Calling tool..."}}]}',
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"tc_trunc","function":{"name":"write_file","arguments":"{\\"path\\":\\"broken"}}]},"finish_reason":"length"}]}',
                "data: [DONE]",
            ]
        )

    _install_mock_transport(monkeypatch, handler)

    with caplog.at_level(logging.WARNING, logger="NvidiaClient"):
        events = [
            evt
            async for evt in stream_chat_completion(
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                model="nvidia/nemotron-3-ultra-550b-a55b",
                api_key="test-key",
                base_url="https://mock.nim/v1",
            )
        ]

    assert [e["type"] for e in events] == ["text_delta", "finish"]
    assert events[-1] == {
        "type": "finish",
        "finish_reason": "length",
        "truncated_tool_calls": True,
    }
    assert any("Dropping truncated tool call(s)" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_finish_incomplete_after_partial_text_drops_truncated_tool_calls(monkeypatch):
    calls_made = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls_made
        calls_made += 1
        return _sse_response(
            [
                'data: {"choices":[{"delta":{"reasoning_content":"Thinking..."}}]}',
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"tc_bad","function":{"name":"read_file","arguments":""}}]}}]}',
            ]
        )

    _install_mock_transport(monkeypatch, handler)
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "parameters": {"type": "object", "required": ["path"], "properties": {}},
            },
        }
    ]

    events = [
        evt
        async for evt in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=tools,
            model="nvidia/nemotron-3-ultra-550b-a55b",
            api_key="test-key",
            base_url="https://mock.nim/v1",
        )
    ]

    # Partial thinking already emitted, so no retry and broken empty-args required tool is dropped.
    assert calls_made == 1
    assert [e["type"] for e in events] == ["thinking_delta", "finish"]
    assert events[-1] == {
        "type": "finish",
        "finish_reason": "incomplete",
        "truncated_tool_calls": True,
    }


@pytest.mark.asyncio
async def test_in_stream_error_raises_provider_error_and_logs_malformed_json(monkeypatch, caplog):
    long_garbage = "{" + ("x" * 300)

    async def handler(request: httpx.Request) -> httpx.Response:
        return _sse_response(
            [
                f"data: {long_garbage}",
                'data: {"error":{"message":"Upstream engine crashed","code":503}}',
                "data: [DONE]",
            ]
        )

    _install_mock_transport(monkeypatch, handler)

    with caplog.at_level(logging.WARNING, logger="NvidiaClient"):
        with pytest.raises(ProviderError) as exc_info:
            async for _ in stream_chat_completion(
                messages=[{"role": "user", "content": "hi"}],
                tools=[],
                model="nvidia/nemotron-3-ultra-550b-a55b",
                api_key="test-key",
                base_url="https://mock.nim/v1",
            ):
                pass

    err = exc_info.value
    assert err.kind == "stream_error"
    assert err.status_code == 503
    assert "Upstream engine crashed" in err.message
    malformed_logs = [r.message for r in caplog.records if "Skipping malformed SSE JSON chunk" in r.message]
    assert len(malformed_logs) == 1
    assert "x" * 205 not in malformed_logs[0]


@pytest.mark.asyncio
async def test_400_chat_template_kwargs_cached_while_preserving_stream_options(monkeypatch):
    seen_payloads: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(payload)
        if "chat_template_kwargs" in payload:
            return httpx.Response(
                400,
                json={"detail": "Extra inputs are not permitted: chat_template_kwargs"},
            )
        return _sse_response(
            [
                'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}',
                "data: [DONE]",
            ]
        )

    _install_mock_transport(monkeypatch, handler)

    # First call: hits 400 on chat_template_kwargs, retries keeping stream_options & reasoning_budget
    events1 = [
        evt
        async for evt in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="nvidia/nemotron-3-ultra-550b-a55b",
            thinking_level="medium",
            api_key="test-key",
            base_url="https://mock.nim/v1",
        )
    ]
    assert events1[-1]["finish_reason"] == "stop"
    assert len(seen_payloads) == 2
    assert "chat_template_kwargs" in seen_payloads[0]
    assert "chat_template_kwargs" not in seen_payloads[1]
    assert seen_payloads[1]["stream_options"] == {"include_usage": True}
    assert seen_payloads[1]["reasoning_budget"] == 4096

    # Second call for same (base_url, model): uses cached capability and skips 400 round-trip
    events2 = [
        evt
        async for evt in stream_chat_completion(
            messages=[{"role": "user", "content": "hi again"}],
            tools=[],
            model="nvidia/nemotron-3-ultra-550b-a55b",
            thinking_level="high",
            api_key="test-key",
            base_url="https://mock.nim/v1",
        )
    ]
    assert events2[-1]["finish_reason"] == "stop"
    assert len(seen_payloads) == 3
    assert "chat_template_kwargs" not in seen_payloads[2]
    assert seen_payloads[2]["stream_options"] == {"include_usage": True}
    assert seen_payloads[2]["reasoning_budget"] == 12288


@pytest.mark.asyncio
async def test_provider_error_classifications(monkeypatch):
    async def auth_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid api key"})

    _install_mock_transport(monkeypatch, auth_handler)
    with pytest.raises(ProviderError) as auth_exc:
        async for _ in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="m",
            api_key="bad",
            base_url="https://mock.nim/v1",
        ):
            pass
    assert isinstance(auth_exc.value, RuntimeError)
    assert auth_exc.value.kind == "auth"
    assert auth_exc.value.status_code == 401
    assert auth_exc.value.retryable is False

    async def ctx_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": "This model's maximum context length is 131072 tokens."}},
        )

    _install_mock_transport(monkeypatch, ctx_handler)
    with pytest.raises(ProviderError) as ctx_exc:
        async for _ in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="m",
            api_key="k",
            base_url="https://mock.nim/v1",
        ):
            pass
    assert ctx_exc.value.kind == "context_length"
    assert ctx_exc.value.status_code == 400
    assert ctx_exc.value.retryable is False

    rate_calls = 0

    async def rate_handler(request: httpx.Request) -> httpx.Response:
        nonlocal rate_calls
        rate_calls += 1
        return httpx.Response(429, headers={"retry-after": "0"}, text="too many requests")

    _install_mock_transport(monkeypatch, rate_handler)
    with pytest.raises(ProviderError) as rate_exc:
        async for _ in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="m",
            api_key="k",
            base_url="https://mock.nim/v1",
        ):
            pass
    assert rate_calls == nc_mod.MAX_STREAM_RETRIES + 1
    assert rate_exc.value.kind == "rate_limit"
    assert rate_exc.value.status_code == 429
    assert rate_exc.value.retryable is True

    async def transport_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _install_mock_transport(monkeypatch, transport_handler)
    with pytest.raises(ProviderError) as tx_exc:
        async for _ in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="m",
            api_key="k",
            base_url="https://mock.nim/v1",
        ):
            pass
    assert tx_exc.value.kind == "transport"
    assert tx_exc.value.status_code is None
    assert tx_exc.value.retryable is True


@pytest.mark.asyncio
async def test_usage_normalization_variants(monkeypatch):
    # Variant 1: prompt_tokens_details.cached_tokens + completion_tokens_details.reasoning_tokens
    async def openai_usage_handler(request: httpx.Request) -> httpx.Response:
        return _sse_response(
            [
                'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}',
                'data: {"choices":[],"usage":{"prompt_tokens":1200,"completion_tokens":350,"total_tokens":1550,"prompt_tokens_details":{"cached_tokens":800},"completion_tokens_details":{"reasoning_tokens":200}}}',
                "data: [DONE]",
            ]
        )

    _install_mock_transport(monkeypatch, openai_usage_handler)
    evts1 = [
        evt
        async for evt in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="m",
            api_key="k",
            base_url="https://mock.nim/v1",
        )
    ]
    u1 = evts1[-1]["usage"]
    assert u1["input_tokens"] == 1200
    assert u1["output_tokens"] == 350
    assert u1["cached_tokens"] == 800
    assert u1["cache_metrics_reported"] is True
    assert u1["reasoning_tokens"] == 200
    assert u1["prompt_tokens"] == 1200
    assert u1["completion_tokens"] == 350
    assert u1["total_tokens"] == 1550

    # Variant 2: prompt_cache_hit_tokens
    async def ds_usage_handler(request: httpx.Request) -> httpx.Response:
        return _sse_response(
            [
                'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}',
                'data: {"choices":[],"usage":{"prompt_tokens":900,"completion_tokens":100,"prompt_cache_hit_tokens":600}}',
                "data: [DONE]",
            ]
        )

    _install_mock_transport(monkeypatch, ds_usage_handler)
    evts2 = [
        evt
        async for evt in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="m",
            api_key="k",
            base_url="https://mock.nim/v1",
        )
    ]
    u2 = evts2[-1]["usage"]
    assert u2["input_tokens"] == 900
    assert u2["output_tokens"] == 100
    assert u2["cached_tokens"] == 600
    assert u2["reasoning_tokens"] == 0


@pytest.mark.asyncio
async def test_parallel_tool_calls_with_missing_index_stay_separated(monkeypatch):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _sse_response(
            [
                'data: {"choices":[{"delta":{"tool_calls":[{"id":"call_a","function":{"name":"read_file","arguments":"{\\"path\\":"}}]}}]}',
                'data: {"choices":[{"delta":{"tool_calls":[{"function":{"arguments":"\\"a.txt\\"}"}}]}}]}',
                'data: {"choices":[{"delta":{"tool_calls":[{"id":"call_b","function":{"name":"list_dir","arguments":"{\\"path\\":\\".\\"}"}},{"index":5,"function":{"name":"","arguments":""}}]}}]}',
                'data: {"choices":[{"delta":{"tool_calls":[{"index":6,"function":{"name":"get_status","arguments":"{}"}}]},"finish_reason":"tool_calls"}]}',
                "data: [DONE]",
            ]
        )

    _install_mock_transport(monkeypatch, handler)

    events = [
        evt
        async for evt in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="m",
            api_key="k",
            base_url="https://mock.nim/v1",
        )
    ]

    tool_evt = next(e for e in events if e["type"] == "tool_calls")
    assert tool_evt["calls"] == [
        {
            "id": "call_a",
            "type": "function",
            "function": {"name": "read_file", "arguments": '{"path":"a.txt"}'},
        },
        {
            "id": "call_b",
            "type": "function",
            "function": {"name": "list_dir", "arguments": '{"path":"."}'},
        },
        {
            "id": "call_6",
            "type": "function",
            "function": {"name": "get_status", "arguments": "{}"},
        },
    ]


@pytest.mark.asyncio
async def test_cancelled_error_aborts_immediately_without_retries(monkeypatch):
    calls_made = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls_made
        calls_made += 1
        raise asyncio.CancelledError()

    _install_mock_transport(monkeypatch, handler)

    with pytest.raises(asyncio.CancelledError):
        async for _ in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="m",
            api_key="k",
            base_url="https://mock.nim/v1",
        ):
            pass

    assert calls_made == 1


@pytest.mark.asyncio
async def test_total_timeout_sec_aborts_slow_trickle_stream(monkeypatch):
    async def handler(request: httpx.Request) -> httpx.Response:
        return _sse_response(
            [
                'data: {"choices":[{"delta":{"content":"tick1"}}]}',
                'data: {"choices":[{"delta":{"content":"tick2"}}]}',
                'data: {"choices":[{"delta":{"content":"tick3"}}]}',
                "data: [DONE]",
            ],
            delay_sec=0.05,
        )

    _install_mock_transport(monkeypatch, handler)

    with pytest.raises(ProviderError) as exc_info:
        async for _ in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="m",
            api_key="k",
            base_url="https://mock.nim/v1",
            total_timeout_sec=0.07,
        ):
            pass

    assert exc_info.value.kind == "transport"


def test_thinking_level_budgets_and_payload_overrides():
    p_off = _build_payload([], [], "m", "off")
    assert p_off["chat_template_kwargs"] == {"enable_thinking": False}
    assert "reasoning_budget" not in p_off
    assert p_off["max_tokens"] == DEFAULT_MAX_TOKENS
    assert p_off["temperature"] == 0.2

    p_low = _build_payload([], [], "m", "low")
    assert p_low["chat_template_kwargs"] == {"enable_thinking": True}
    assert p_low["reasoning_budget"] == 1024
    assert p_low["max_tokens"] == DEFAULT_MAX_TOKENS

    p_med = _build_payload([], [], "m", "medium")
    assert p_med["reasoning_budget"] == 4096
    assert p_med["max_tokens"] == DEFAULT_MAX_TOKENS

    p_high = _build_payload([], [], "m", "high")
    assert p_high["reasoning_budget"] == 12288
    assert p_high["max_tokens"] == 12288 + 4096

    p_override = _build_payload([], [], "m", "high", max_tokens=512, temperature=0.0)
    assert p_override["max_tokens"] == 512
    assert p_override["temperature"] == 0.0


@pytest.mark.asyncio
async def test_shared_http_client_pooling_and_fetch_models(monkeypatch):
    c1 = get_http_client()
    c2 = get_http_client()
    assert c1 is c2
    assert not c1.is_closed

    async def models_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/models")
        return httpx.Response(
            200,
            json={"data": [{"id": "nvidia/nemotron-3.5-lightning-30b-a3b"}]},
        )

    _install_mock_transport(monkeypatch, models_handler)
    models = await fetch_nemotron_models(api_key="k", base_url="https://mock.nim/v1")
    assert [m["id"] for m in models] == [
        "header-nvidia",
        "nvidia/nemotron-3.5-lightning-30b-a3b",
    ]

    await close_http_client()
    assert nc_mod._http_client is None


@pytest.mark.asyncio
async def test_400_reasoning_budget_cached_independently_and_overrides_sent(monkeypatch):
    seen_payloads: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(payload)
        if "reasoning_budget" in payload:
            return httpx.Response(
                400,
                json={"detail": "Unknown field 'reasoning_budget'"},
            )
        return _sse_response(
            [
                'data: {"choices":[{"delta":{"content":"summary"},"finish_reason":"stop"}]}',
                "data: [DONE]",
            ]
        )

    _install_mock_transport(monkeypatch, handler)

    events = [
        evt
        async for evt in stream_chat_completion(
            messages=[{"role": "user", "content": "summarize"}],
            tools=[],
            model="nvidia/nemotron-3.5-lightning-30b-a3b",
            thinking_level="low",
            api_key="test-key",
            base_url="https://mock.nim/v1",
            max_tokens=256,
            temperature=0.0,
        )
    ]
    assert events[-1]["finish_reason"] == "stop"
    assert len(seen_payloads) == 2
    assert seen_payloads[0]["reasoning_budget"] == 1024
    assert "reasoning_budget" not in seen_payloads[1]
    assert seen_payloads[1]["chat_template_kwargs"] == {"enable_thinking": True}
    assert seen_payloads[1]["stream_options"] == {"include_usage": True}
    assert seen_payloads[1]["max_tokens"] == 256
    assert seen_payloads[1]["temperature"] == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_body",
    [
        {"detail": "unexpected keyword argument"},
        {"detail": [{"msg": "Extra inputs are not permitted", "type": "extra_forbidden"}]},
    ],
)
async def test_400_generic_extra_wording_degrades_reasoning_budget_first(monkeypatch, error_body):
    seen_payloads: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(payload)
        if "reasoning_budget" in payload:
            return httpx.Response(400, json=error_body)
        return _sse_response(
            [
                'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}',
                "data: [DONE]",
            ]
        )

    _install_mock_transport(monkeypatch, handler)

    events = [
        evt
        async for evt in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="nvidia/nemotron-3.5-super-vl-120b-a12b",
            thinking_level="medium",
            api_key="test-key",
            base_url="https://mock.nim/v1",
        )
    ]
    assert events[-1]["finish_reason"] == "stop"
    assert len(seen_payloads) == 2
    assert "reasoning_budget" in seen_payloads[0]
    assert "reasoning_budget" not in seen_payloads[1]
    assert seen_payloads[1]["chat_template_kwargs"] == {"enable_thinking": True}
    assert seen_payloads[1]["stream_options"] == {"include_usage": True}


@pytest.mark.asyncio
async def test_408_and_503_retries_and_classification(monkeypatch):
    attempts_408 = 0

    async def handler_408(request: httpx.Request) -> httpx.Response:
        nonlocal attempts_408
        attempts_408 += 1
        if attempts_408 == 1:
            return httpx.Response(408, text="request timeout")
        return _sse_response(
            [
                'data: {"choices":[{"delta":{"content":"recovered"},"finish_reason":"stop"}]}',
                "data: [DONE]",
            ]
        )

    _install_mock_transport(monkeypatch, handler_408)
    events = [
        evt
        async for evt in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="m",
            api_key="k",
            base_url="https://mock.nim/v1",
        )
    ]
    assert attempts_408 == 2
    assert events[-1]["finish_reason"] == "stop"

    async def handler_503(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="service unavailable")

    _install_mock_transport(monkeypatch, handler_503)
    with pytest.raises(ProviderError) as exc_503:
        async for _ in stream_chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            model="m",
            api_key="k",
            base_url="https://mock.nim/v1",
        ):
            pass
    assert exc_503.value.kind == "server"
    assert exc_503.value.status_code == 503
    assert exc_503.value.retryable is True


def test_fastapi_lifespan_closes_shared_http_client(test_db):
    from fastapi.testclient import TestClient
    from main import app

    app.state.chat_db = test_db
    created_client = None
    with TestClient(app, raise_server_exceptions=True):
        created_client = get_http_client()
        assert not created_client.is_closed

    assert created_client is not None
    assert created_client.is_closed
    assert nc_mod._http_client is None


@pytest.mark.asyncio
async def test_harness_does_not_dispatch_truncated_tool_call_on_length(test_db, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from agent_harness.harness import AgentHarness

    user_id = test_db.add_user("trunc_user", "pw")
    test_db.create_session("sess-trunc", user_id, title="TruncStudy")
    sent = []

    class _Mgr:
        async def send_personal_message(self, msg, key):
            sent.append(msg)

    async def handler(request: httpx.Request) -> httpx.Response:
        return _sse_response(
            [
                'data: {"choices":[{"delta":{"content":"Working"}}]}',
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"tc_cut","function":{"name":"write_file","arguments":"{\\"path\\":\\"cut"}}]},"finish_reason":"length"}]}',
                "data: [DONE]",
            ]
        )

    _install_mock_transport(monkeypatch, handler)

    async def _fail_if_called(*args, **kwargs):
        raise AssertionError("execute_tool must not be called for truncated tool call")

    monkeypatch.setattr("agent_harness.harness.execute_tool", _fail_if_called)

    async def _stream_wrapper(messages, tools, model, thinking_level):
        async for evt in stream_chat_completion(
            messages=messages,
            tools=tools,
            model=model,
            thinking_level=thinking_level,
            api_key="k",
            base_url="https://mock.nim/v1",
        ):
            yield evt

    busy = set()
    harness = AgentHarness(stream_fn=_stream_wrapper)
    monkeypatch.setattr(harness, "_project_root", str(tmp_path))
    monkeypatch.setattr("agent_harness.harness.init_user_booksim", lambda u: "")
    monkeypatch.setattr("agent_harness.harness.checkpoint_commit", lambda *a, **kw: {})
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "SOUL.md").write_text("Test soul", encoding="utf-8")

    task = await harness.start_run(
        message="Write a file",
        session_id="sess-trunc",
        username="trunc_user",
        manager=_Mgr(),
        chat_db=test_db,
        busy_sessions=busy,
    )
    await task

    done_msgs = [m for m in sent if m.get("type") == "done"]
    assert len(done_msgs) == 1
    assert "truncated" in done_msgs[0]["finalText"]
    assert "tool call" in done_msgs[0]["finalText"]
