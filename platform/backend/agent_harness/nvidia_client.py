"""Thin async streaming client for NVIDIA NIM OpenAI-compatible endpoints."""

import asyncio
import json
import logging
import os
import random
from typing import Any, AsyncIterator

import httpx

logger = logging.getLogger("NvidiaClient")

DEFAULT_NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_NEMOTRON_MODEL = os.environ.get(
    "DEFAULT_AGENT_MODEL", "nvidia/nemotron-3-ultra-550b-a55b"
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


_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
MAX_STREAM_RETRIES = 3
_BASE_RETRY_DELAY_SEC = 0.5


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
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    f"{url}/models",
                    headers={"Authorization": f"Bearer {key}"},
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
) -> dict:
    payload: dict = {
        "model": model,
        "messages": messages,
        "stream": True,
        "max_tokens": 8192,
        "temperature": 0.6 if thinking_level != "off" else 0.2,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if include_optional_kwargs:
        payload["stream_options"] = {"include_usage": True}
        if thinking_level in {"off", "low", "medium", "high"}:
            payload["chat_template_kwargs"] = {"enable_thinking": thinking_level != "off"}
    return payload


async def stream_chat_completion(
    messages: list[dict],
    tools: list[dict],
    model: str,
    thinking_level: str = "medium",
    api_key: str | None = None,
    base_url: str | None = None,
) -> AsyncIterator[dict]:
    """Stream normalized thinking, text, and tool-call events from NVIDIA NIM."""
    key = (api_key if api_key is not None else os.environ.get("NVIDIA_API_KEY", "")).strip()
    if not key:
        raise RuntimeError(
            "401 unauthorized: NVIDIA_API_KEY is not set. Add it to your .env file."
        )

    url = (base_url or os.environ.get("NVIDIA_BASE_URL") or DEFAULT_NVIDIA_BASE_URL).rstrip("/")
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=15.0)) as client:
        use_optional_kwargs = True
        attempt = 0
        while True:
            payload = _build_payload(
                messages,
                tools,
                model,
                thinking_level,
                include_optional_kwargs=use_optional_kwargs,
            )
            emitted_any = False
            try:
                async with client.stream(
                    "POST", f"{url}/chat/completions", headers=headers, json=payload
                ) as resp:
                    if resp.status_code == 400 and use_optional_kwargs:
                        body = (await resp.aread()).decode("utf-8", errors="replace")
                        if (
                            "chat_template_kwargs" in body
                            or "stream_options" in body
                            or "extra" in body.lower()
                        ):
                            logger.info(
                                f"Model {model} rejected optional kwargs; retrying without them."
                            )
                            use_optional_kwargs = False
                            continue
                        raise RuntimeError(f"400 Bad Request from NVIDIA API: {body[:400]}")

                    if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < MAX_STREAM_RETRIES:
                        body = (await resp.aread()).decode("utf-8", errors="replace")
                        retry_after = resp.headers.get("retry-after") if hasattr(resp, "headers") else None
                        try:
                            delay = float(retry_after) if retry_after else _BASE_RETRY_DELAY_SEC * (2 ** attempt)
                        except ValueError:
                            delay = _BASE_RETRY_DELAY_SEC * (2 ** attempt)
                        delay = min(8.0, delay + random.uniform(0.0, 0.25))
                        attempt += 1
                        logger.warning(
                            f"Transient NVIDIA API {resp.status_code} (attempt {attempt}/{MAX_STREAM_RETRIES}); "
                            f"retrying in {delay:.2f}s"
                        )
                        await asyncio.sleep(delay)
                        continue

                    if resp.status_code >= 400:
                        body = (await resp.aread()).decode("utf-8", errors="replace")
                        raise RuntimeError(f"{resp.status_code} NVIDIA API error: {body[:400]}")

                    tool_calls_by_idx: dict[int, dict] = {}
                    finish_reason = None
                    saw_done = False
                    usage = None

                    async for raw_line in resp.aiter_lines():
                        line = raw_line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            saw_done = True
                            break

                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue

                        if chunk.get("usage"):
                            usage = chunk["usage"]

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
                            raw_idx = tc.get("index")
                            try:
                                idx = int(raw_idx) if raw_idx is not None else 0
                            except (TypeError, ValueError):
                                idx = 0
                            entry = tool_calls_by_idx.setdefault(
                                idx,
                                {
                                    "id": "",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                },
                            )
                            if tc.get("id"):
                                entry["id"] = tc["id"]
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                entry["function"]["name"] += fn["name"]
                            if fn.get("arguments"):
                                entry["function"]["arguments"] += fn["arguments"]

                    if tool_calls_by_idx:
                        calls = [tool_calls_by_idx[i] for i in sorted(tool_calls_by_idx)]
                        emitted_any = True
                        yield {"type": "tool_calls", "calls": calls}

                    if not saw_done and finish_reason is None:
                        if not emitted_any and attempt < MAX_STREAM_RETRIES:
                            delay = min(8.0, _BASE_RETRY_DELAY_SEC * (2 ** attempt) + random.uniform(0.0, 0.25))
                            attempt += 1
                            await asyncio.sleep(delay)
                            continue
                        finish_reason = "incomplete"

                    finish_evt: dict[str, Any] = {"type": "finish", "finish_reason": finish_reason}
                    if usage:
                        finish_evt["usage"] = usage
                    yield finish_evt
                    return
            except (httpx.TimeoutException, httpx.TransportError) as net_exc:
                if emitted_any or attempt >= MAX_STREAM_RETRIES:
                    raise RuntimeError(f"NVIDIA API transport error: {net_exc}") from net_exc
                delay = min(8.0, _BASE_RETRY_DELAY_SEC * (2 ** attempt) + random.uniform(0.0, 0.25))
                attempt += 1
                logger.warning(
                    f"Transient NVIDIA transport error (attempt {attempt}/{MAX_STREAM_RETRIES}): {net_exc}"
                )
                await asyncio.sleep(delay)

