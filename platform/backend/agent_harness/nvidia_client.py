"""Thin async streaming client for NVIDIA NIM OpenAI-compatible endpoints."""

import asyncio
from dataclasses import dataclass
import json
import logging
import os
import random
from typing import Any, AsyncIterator

import httpx

logger = logging.getLogger("NvidiaClient")

DEFAULT_NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_NEMOTRON_MODEL = os.environ.get(
    "DEFAULT_AGENT_MODEL", "nvidia/nemotron-3.5-super-vl-120b-a12b"
)

ALLOWED_NEMOTRON_MODELS = [
    {"id": "nvidia/nemotron-3.5-super-vl-120b-a12b", "name": "Nemotron 3.5 Super VL 120B"},
    {"id": "nvidia/nemotron-3.5-lightning-30b-a3b", "name": "Nemotron 3.5 Lightning 30B"},
    {"id": "nvidia/nemotron-3-ultra-550b-a55b", "name": "Nemotron 3 Ultra 550B"},
]
ALLOWED_NEMOTRON_MODEL_IDS = {m["id"] for m in ALLOWED_NEMOTRON_MODELS}

THINKING_LEVELS = [
    {"id": "off", "label": "Off"},
    {"id": "low", "label": "Low"},
    {"id": "medium", "label": "Medium"},
    {"id": "high", "label": "High"},
]

_REASONING_BUDGETS: dict[str, int] = {
    "low": 1024,
    "medium": 4096,
    "high": 12288,
}
DEFAULT_MAX_TOKENS = 8192
_HEADROOM_TOKENS = 4096

_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
MAX_STREAM_RETRIES = 3
_BASE_RETRY_DELAY_SEC = 0.5
DEFAULT_TOTAL_TIMEOUT_SEC = 300.0

_CONTEXT_LENGTH_MARKERS = (
    "context_length_exceeded",
    "context length",
    "context_length",
    "context window",
    "maximum context",
    "too many tokens",
    "prompt is too long",
    "input is too long",
    "tokens exceed",
    "exceeds the maximum number of tokens",
    "reduce the length of the messages",
    "reduce your prompt",
    "max_tokens is too large",
    "too large for this model",
)

_GENERIC_EXTRA_FIELD_MARKERS = (
    "extra inputs are not permitted",
    "extra_forbidden",
    "extra fields not permitted",
    "unexpected keyword",
    "additional properties are not allowed",
    "unrecognized request argument",
    "unknown field",
    "unknown parameter",
    "unsupported parameter",
)

_HTTP_LIMITS = httpx.Limits(
    max_connections=50,
    max_keepalive_connections=20,
    keepalive_expiry=30.0,
)
_HTTP_TIMEOUT = httpx.Timeout(180.0, connect=15.0)

_http_client: httpx.AsyncClient | None = None
_http_client_loop: asyncio.AbstractEventLoop | None = None
_http_client_factory: Any = None


class ProviderError(RuntimeError):
    """Classified error raised by the NVIDIA NIM client."""

    def __init__(
        self,
        message: str,
        kind: str = "server",
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.status_code = status_code
        self.retryable = retryable


@dataclass
class _ModelCapabilities:
    supports_stream_options: bool = True
    supports_thinking_kwargs: bool = True
    supports_reasoning_budget: bool = True


_MODEL_CAPABILITIES: dict[tuple[str, str], _ModelCapabilities] = {}


def _get_model_capabilities(base_url: str, model: str) -> _ModelCapabilities:
    """Return cached optional-parameter capability flags for `(base_url, model)`."""
    key = (base_url, model)
    caps = _MODEL_CAPABILITIES.get(key)
    if caps is None:
        caps = _ModelCapabilities()
        _MODEL_CAPABILITIES[key] = caps
    return caps


def get_http_client() -> httpx.AsyncClient:
    """Return the shared pooled `httpx.AsyncClient`, creating it lazily if needed."""
    global _http_client, _http_client_loop, _http_client_factory

    try:
        running_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    factory = httpx.AsyncClient
    # Recreate if the event loop changed/closed (e.g., across pytest async tests)
    # or if tests monkeypatched httpx.AsyncClient.
    stale_loop = _http_client_loop is not None and (
        _http_client_loop.is_closed()
        or (running_loop is not None and _http_client_loop is not running_loop)
    )
    if (
        _http_client is None
        or getattr(_http_client, "is_closed", False)
        or _http_client_factory is not factory
        or stale_loop
    ):
        _http_client = factory(timeout=_HTTP_TIMEOUT, limits=_HTTP_LIMITS)
        _http_client_loop = running_loop
        _http_client_factory = factory
    return _http_client


async def close_http_client() -> None:
    """Close and clear the shared `httpx.AsyncClient` if initialized."""
    global _http_client, _http_client_loop, _http_client_factory
    client = _http_client
    _http_client = None
    _http_client_loop = None
    _http_client_factory = None
    if client is not None and not getattr(client, "is_closed", False):
        aclose = getattr(client, "aclose", None)
        if callable(aclose):
            await aclose()


def resolve_model_id(saved_model: str | None) -> str:
    """Return a valid model ID, falling back to DEFAULT_NEMOTRON_MODEL."""
    return saved_model if saved_model in ALLOWED_NEMOTRON_MODEL_IDS else DEFAULT_NEMOTRON_MODEL


def format_assistant_tool_message(
    text: str,
    tool_calls: list[dict],
    thinking: str = "",
) -> dict[str, Any]:
    """Format an assistant tool-call message for NVIDIA NIM / DeepSeek chat templates."""
    msg: dict[str, Any] = {
        "role": "assistant",
        "content": text or "",
        "tool_calls": tool_calls,
    }
    if thinking:
        msg["reasoning_content"] = thinking
    return msg


async def fetch_nemotron_models(
    api_key: str | None = None,
    base_url: str | None = None,
) -> list[dict]:
    """Return the allowed Nemotron models, intersecting with NVIDIA NIM `/models` when available."""
    key = (api_key if api_key is not None else os.environ.get("NVIDIA_API_KEY", "")).strip()
    url = (base_url or os.environ.get("NVIDIA_BASE_URL") or DEFAULT_NVIDIA_BASE_URL).rstrip("/")

    discovered: list[dict] = []
    if key:
        try:
            client = get_http_client()
            resp = await client.get(
                f"{url}/models",
                headers={"Authorization": f"Bearer {key}"},
                timeout=10.0,
            )
            resp.raise_for_status()
            available_ids = {
                str(item.get("id", "")).strip()
                for item in resp.json().get("data", [])
            }
            discovered = [
                m for m in ALLOWED_NEMOTRON_MODELS if m["id"] in available_ids
            ]
        except Exception as exc:
            logger.warning(f"Failed to query NVIDIA models endpoint, using allowed list: {exc}")

    if not discovered:
        discovered = list(ALLOWED_NEMOTRON_MODELS)

    return [{"id": "header-nvidia", "name": "NVIDIA", "isHeader": True}, *discovered]


def _build_payload(
    messages: list[dict],
    tools: list[dict],
    model: str,
    thinking_level: str,
    include_optional_kwargs: bool = True,
    *,
    include_stream_options: bool | None = None,
    include_thinking_kwargs: bool | None = None,
    include_reasoning_budget: bool | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
) -> dict:
    """Build the OpenAI-compatible NVIDIA NIM chat completions payload."""
    level = (thinking_level or "medium").strip().lower()
    budget = _REASONING_BUDGETS.get(level, 0)
    resolved_max_tokens = (
        max_tokens if max_tokens is not None else max(DEFAULT_MAX_TOKENS, budget + _HEADROOM_TOKENS)
    )
    resolved_temperature = (
        temperature if temperature is not None else (0.6 if level != "off" else 0.2)
    )

    use_stream_options = (
        include_optional_kwargs if include_stream_options is None else include_stream_options
    )
    use_thinking_kwargs = (
        include_optional_kwargs if include_thinking_kwargs is None else include_thinking_kwargs
    )
    use_reasoning_budget = (
        include_optional_kwargs if include_reasoning_budget is None else include_reasoning_budget
    )

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": True,
        "max_tokens": resolved_max_tokens,
        "temperature": resolved_temperature,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if use_stream_options:
        payload["stream_options"] = {"include_usage": True}
    if use_thinking_kwargs and level in {"off", "low", "medium", "high"}:
        payload["chat_template_kwargs"] = {"enable_thinking": level != "off"}
    if use_reasoning_budget and budget > 0:
        payload["reasoning_budget"] = budget
    return payload


def _classify_http_error(status_code: int, body: str) -> ProviderError:
    """Classify an HTTP error response into a `ProviderError`."""
    snippet = body[:400]
    body_lower = body.lower()
    if status_code in (401, 403):
        return ProviderError(
            f"{status_code} NVIDIA API auth error: {snippet}",
            kind="auth",
            status_code=status_code,
            retryable=False,
        )
    if status_code == 429:
        return ProviderError(
            f"429 NVIDIA API rate limit exceeded: {snippet}",
            kind="rate_limit",
            status_code=429,
            retryable=True,
        )
    if status_code == 408:
        return ProviderError(
            f"408 NVIDIA API request timeout: {snippet}",
            kind="transport",
            status_code=408,
            retryable=True,
        )
    if status_code >= 500:
        return ProviderError(
            f"{status_code} NVIDIA API server error: {snippet}",
            kind="server",
            status_code=status_code,
            retryable=status_code in _RETRYABLE_STATUS_CODES,
        )
    if any(marker in body_lower for marker in _CONTEXT_LENGTH_MARKERS):
        return ProviderError(
            f"{status_code} NVIDIA API context length exceeded: {snippet}",
            kind="context_length",
            status_code=status_code,
            retryable=False,
        )
    return ProviderError(
        f"{status_code} NVIDIA API bad request: {snippet}",
        kind="bad_request",
        status_code=status_code,
        retryable=False,
    )


def _disable_rejected_capabilities(
    caps: _ModelCapabilities,
    payload: dict[str, Any],
    body: str,
) -> bool:
    """Disable only the optional payload fields rejected by a 400 response."""
    body_lower = body.lower()
    if any(marker in body_lower for marker in _CONTEXT_LENGTH_MARKERS):
        return False

    disabled = False
    if caps.supports_reasoning_budget and "reasoning_budget" in payload and "reasoning_budget" in body_lower:
        caps.supports_reasoning_budget = False
        disabled = True
    if caps.supports_thinking_kwargs and "chat_template_kwargs" in payload and (
        "chat_template_kwargs" in body_lower or "enable_thinking" in body_lower
    ):
        caps.supports_thinking_kwargs = False
        disabled = True
    if caps.supports_stream_options and "stream_options" in payload and "stream_options" in body_lower:
        caps.supports_stream_options = False
        disabled = True

    # Generic "extra fields not permitted" / "unexpected keyword" response without field names:
    # degrade one optional layer at a time.
    generic_extra_error = any(
        marker in body_lower for marker in _GENERIC_EXTRA_FIELD_MARKERS
    ) or (
        "extra" in body_lower
        and any(
            hint in body_lower
            for hint in ("not permitted", "forbidden", "unexpected", "unknown", "unrecognized")
        )
    )
    if not disabled and generic_extra_error:
        if caps.supports_reasoning_budget and "reasoning_budget" in payload:
            caps.supports_reasoning_budget = False
            disabled = True
        elif caps.supports_thinking_kwargs and "chat_template_kwargs" in payload:
            caps.supports_thinking_kwargs = False
            disabled = True
        elif caps.supports_stream_options and "stream_options" in payload:
            caps.supports_stream_options = False
            disabled = True

    return disabled


def _compute_retry_delay(attempt: int, retry_after: str | None = None) -> float:
    """Compute bounded exponential backoff delay with small jitter."""
    base_delay = _BASE_RETRY_DELAY_SEC * (2 ** attempt)
    if retry_after:
        try:
            delay = max(0.0, float(retry_after))
        except ValueError:
            delay = base_delay
    else:
        delay = base_delay
    return min(8.0, delay + random.uniform(0.0, 0.25))


def _as_int(val: Any, default: int = 0) -> int:
    try:
        return int(val) if val is not None else default
    except (TypeError, ValueError):
        return default


def _normalize_usage(raw_usage: dict[str, Any]) -> dict[str, Any]:
    """Normalize token usage counters while preserving raw provider fields."""
    prompt_details = raw_usage.get("prompt_tokens_details")
    completion_details = raw_usage.get("completion_tokens_details")

    cached_raw = None
    if isinstance(prompt_details, dict) and prompt_details.get("cached_tokens") is not None:
        cached_raw = prompt_details.get("cached_tokens")
    elif raw_usage.get("prompt_cache_hit_tokens") is not None:
        cached_raw = raw_usage.get("prompt_cache_hit_tokens")
    elif raw_usage.get("cached_tokens") is not None:
        cached_raw = raw_usage.get("cached_tokens")

    reasoning_raw = None
    if (
        isinstance(completion_details, dict)
        and completion_details.get("reasoning_tokens") is not None
    ):
        reasoning_raw = completion_details.get("reasoning_tokens")
    elif raw_usage.get("reasoning_tokens") is not None:
        reasoning_raw = raw_usage.get("reasoning_tokens")

    input_tokens = _as_int(
        raw_usage.get("prompt_tokens")
        if raw_usage.get("prompt_tokens") is not None
        else raw_usage.get("input_tokens")
    )
    output_tokens = _as_int(
        raw_usage.get("completion_tokens")
        if raw_usage.get("completion_tokens") is not None
        else raw_usage.get("output_tokens")
    )

    return {
        **raw_usage,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": _as_int(cached_raw, 0),
        "cache_metrics_reported": cached_raw is not None,
        "reasoning_tokens": _as_int(reasoning_raw, 0),
    }


def _append_tool_call_delta(
    tool_calls_by_idx: dict[int, dict[str, Any]],
    last_tc_idx: int | None,
    tc: dict[str, Any],
) -> int:
    """Merge a streamed tool-call delta into `tool_calls_by_idx`, returning the target index."""
    raw_idx = tc.get("index")
    tc_id = str(tc.get("id") or "")
    fn = tc.get("function") or {}
    idx: int | None = None

    if raw_idx is not None:
        try:
            idx = int(raw_idx)
        except (TypeError, ValueError):
            idx = None

    if idx is None:
        if tc_id:
            for existing_idx, existing in tool_calls_by_idx.items():
                if existing.get("id") == tc_id:
                    idx = existing_idx
                    break
        if idx is None:
            if last_tc_idx is None:
                idx = 0
            else:
                prev_entry = tool_calls_by_idx[last_tc_idx]
                prev_id = prev_entry.get("id") or ""
                if (tc_id and prev_id and tc_id != prev_id) or (
                    tc_id
                    and not prev_id
                    and fn.get("name")
                    and prev_entry["function"]["name"]
                ):
                    idx = max(tool_calls_by_idx) + 1
                else:
                    idx = last_tc_idx

    entry = tool_calls_by_idx.setdefault(
        idx,
        {
            "id": "",
            "type": "function",
            "function": {"name": "", "arguments": ""},
        },
    )
    if tc_id:
        entry["id"] = tc_id
    if fn.get("name"):
        entry["function"]["name"] += fn["name"]
    if fn.get("arguments"):
        entry["function"]["arguments"] += fn["arguments"]
    return idx


def _assemble_tool_calls(tool_calls_by_idx: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter empty phantom tool-call slots and ensure non-empty IDs."""
    calls: list[dict[str, Any]] = []
    for idx in sorted(tool_calls_by_idx):
        entry = tool_calls_by_idx[idx]
        fn = entry.get("function") or {}
        if not (fn.get("name") or "").strip() and not (fn.get("arguments") or "").strip():
            continue
        if not entry.get("id"):
            entry["id"] = f"call_{idx}"
        calls.append(entry)
    return calls


def _tool_calls_are_valid(calls: list[dict[str, Any]], tools: list[dict] | None = None) -> bool:
    """Verify tool calls have non-empty names and valid JSON object arguments."""
    required_by_name: dict[str, list[str]] = {}
    for tool_def in tools or []:
        if not isinstance(tool_def, dict):
            continue
        fn_def = tool_def.get("function") or {}
        tname = fn_def.get("name")
        params = fn_def.get("parameters") or {}
        if tname and isinstance(params, dict):
            req = params.get("required") or []
            if isinstance(req, list):
                required_by_name[tname] = req

    for call in calls:
        fn = call.get("function") or {}
        name = (fn.get("name") or "").strip()
        if not name:
            return False
        raw_args = fn.get("arguments")
        if raw_args is None or str(raw_args).strip() == "":
            if required_by_name.get(name):
                return False
            continue
        try:
            parsed = json.loads(raw_args)
        except (TypeError, ValueError):
            return False
        if not isinstance(parsed, dict):
            return False
    return True


def _parse_sse_chunk(data_str: str) -> dict[str, Any] | None:
    """Parse an SSE data JSON payload, raising `ProviderError` on in-stream provider errors."""
    try:
        chunk = json.loads(data_str)
    except json.JSONDecodeError as exc:
        logger.warning("Skipping malformed SSE JSON chunk (%s): %r", exc, data_str[:200])
        return None

    if not isinstance(chunk, dict):
        logger.warning("Skipping non-object SSE JSON chunk: %r", data_str[:200])
        return None

    err_obj = chunk.get("error")
    if err_obj:
        if isinstance(err_obj, dict):
            err_msg = str(err_obj.get("message") or err_obj.get("detail") or err_obj)
            raw_code = err_obj.get("code") or err_obj.get("status")
            try:
                err_code = int(raw_code) if raw_code is not None else None
            except (TypeError, ValueError):
                err_code = None
        else:
            err_msg = str(err_obj)
            err_code = None
        raise ProviderError(
            f"NVIDIA stream error: {err_msg[:400]}",
            kind="stream_error",
            status_code=err_code,
            retryable=False,
        )
    return chunk


async def stream_chat_completion(
    messages: list[dict],
    tools: list[dict],
    model: str,
    thinking_level: str = "medium",
    api_key: str | None = None,
    base_url: str | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
    total_timeout_sec: float | None = DEFAULT_TOTAL_TIMEOUT_SEC,
) -> AsyncIterator[dict]:
    """Stream normalized thinking, text, and tool-call events from NVIDIA NIM."""
    key = (api_key if api_key is not None else os.environ.get("NVIDIA_API_KEY", "")).strip()
    if not key:
        raise ProviderError(
            "401 unauthorized: NVIDIA_API_KEY is not set. Add it to your .env file.",
            kind="auth",
            status_code=401,
            retryable=False,
        )

    url = (base_url or os.environ.get("NVIDIA_BASE_URL") or DEFAULT_NVIDIA_BASE_URL).rstrip("/")
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }

    client = get_http_client()
    caps = _get_model_capabilities(url, model)
    attempt = 0

    try:
        async with asyncio.timeout(total_timeout_sec):
            while True:
                payload = _build_payload(
                    messages,
                    tools,
                    model,
                    thinking_level,
                    include_stream_options=caps.supports_stream_options,
                    include_thinking_kwargs=caps.supports_thinking_kwargs,
                    include_reasoning_budget=caps.supports_reasoning_budget,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                emitted_any = False
                try:
                    async with client.stream(
                        "POST", f"{url}/chat/completions", headers=headers, json=payload
                    ) as resp:
                        if resp.status_code == 400:
                            body = (await resp.aread()).decode("utf-8", errors="replace")
                            if _disable_rejected_capabilities(caps, payload, body):
                                logger.info(
                                    "Model %s at %s rejected optional kwargs; retrying with %s",
                                    model,
                                    url,
                                    caps,
                                )
                                continue
                            raise _classify_http_error(400, body)

                        if (
                            resp.status_code in _RETRYABLE_STATUS_CODES
                            and attempt < MAX_STREAM_RETRIES
                        ):
                            await resp.aread()
                            retry_after = (
                                resp.headers.get("retry-after")
                                if hasattr(resp, "headers")
                                else None
                            )
                            delay = _compute_retry_delay(attempt, retry_after)
                            attempt += 1
                            logger.warning(
                                "Transient NVIDIA API %s (attempt %s/%s); retrying in %.2fs",
                                resp.status_code,
                                attempt,
                                MAX_STREAM_RETRIES,
                                delay,
                            )
                            await asyncio.sleep(delay)
                            continue

                        if resp.status_code >= 400:
                            body = (await resp.aread()).decode("utf-8", errors="replace")
                            raise _classify_http_error(resp.status_code, body)

                        tool_calls_by_idx: dict[int, dict[str, Any]] = {}
                        last_tc_idx: int | None = None
                        finish_reason: str | None = None
                        saw_done = False
                        usage: dict[str, Any] | None = None

                        async for raw_line in resp.aiter_lines():
                            line = raw_line.strip()
                            if not line or not line.startswith("data:"):
                                continue
                            data_str = line[5:].strip()
                            if data_str == "[DONE]":
                                saw_done = True
                                break

                            chunk = _parse_sse_chunk(data_str)
                            if chunk is None:
                                continue

                            raw_usage = chunk.get("usage")
                            if isinstance(raw_usage, dict) and raw_usage:
                                usage = raw_usage

                            choices = chunk.get("choices") or []
                            if not choices:
                                continue
                            choice = choices[0]
                            if choice.get("finish_reason"):
                                finish_reason = choice["finish_reason"]

                            delta = choice.get("delta") or {}
                            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                            if reasoning:
                                emitted_any = True
                                yield {"type": "thinking_delta", "delta": reasoning}

                            text = delta.get("content")
                            if text:
                                emitted_any = True
                                yield {"type": "text_delta", "delta": text}

                            for tc in delta.get("tool_calls") or []:
                                last_tc_idx = _append_tool_call_delta(
                                    tool_calls_by_idx, last_tc_idx, tc
                                )

                        if not saw_done and finish_reason is None:
                            if not emitted_any and attempt < MAX_STREAM_RETRIES:
                                delay = _compute_retry_delay(attempt)
                                attempt += 1
                                logger.warning(
                                    "NVIDIA stream dropped before completion (attempt %s/%s); "
                                    "retrying in %.2fs",
                                    attempt,
                                    MAX_STREAM_RETRIES,
                                    delay,
                                )
                                await asyncio.sleep(delay)
                                continue
                            finish_reason = "incomplete"

                        calls = _assemble_tool_calls(tool_calls_by_idx)
                        truncated_tool_calls = False
                        if calls:
                            if (
                                finish_reason in ("length", "incomplete", None)
                                and not _tool_calls_are_valid(calls, tools)
                            ):
                                if finish_reason is None:
                                    finish_reason = "incomplete"
                                logger.warning(
                                    "Dropping truncated tool call(s) on %s finish (model=%s)",
                                    finish_reason,
                                    model,
                                )
                                truncated_tool_calls = True
                            else:
                                emitted_any = True
                                yield {"type": "tool_calls", "calls": calls}

                        finish_evt: dict[str, Any] = {
                            "type": "finish",
                            "finish_reason": finish_reason,
                        }
                        if truncated_tool_calls:
                            finish_evt["truncated_tool_calls"] = True
                        if usage:
                            finish_evt["usage"] = _normalize_usage(usage)
                        yield finish_evt
                        return
                except (httpx.TimeoutException, httpx.TransportError) as net_exc:
                    if emitted_any or attempt >= MAX_STREAM_RETRIES:
                        raise ProviderError(
                            f"NVIDIA API transport error: {net_exc}",
                            kind="transport",
                            status_code=None,
                            retryable=True,
                        ) from net_exc
                    delay = _compute_retry_delay(attempt)
                    attempt += 1
                    logger.warning(
                        "Transient NVIDIA transport error (attempt %s/%s): %s",
                        attempt,
                        MAX_STREAM_RETRIES,
                        net_exc,
                    )
                    await asyncio.sleep(delay)
    except TimeoutError as exc:
        raise ProviderError(
            f"NVIDIA API stream exceeded total timeout ({total_timeout_sec}s)",
            kind="transport",
            status_code=None,
            retryable=True,
        ) from exc

