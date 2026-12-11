"""Routes for querying NVIDIA Nemotron models and managing session model/thinking settings."""

import logging
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status

from agent_harness import DEFAULT_NEMOTRON_MODEL, THINKING_LEVELS, fetch_nemotron_models
from agent_harness.nvidia_client import ALLOWED_NEMOTRON_MODEL_IDS
from .auth_routes import get_optional_username_from_header
from .session_routes import verify_token

logger = logging.getLogger("ModelRoutes")
router = APIRouter()

CACHE_TTL_SECONDS = 300
_VALID_THINKING_LEVELS = {item["id"] for item in THINKING_LEVELS}


def _extract_session_id(body: dict) -> str:
    if body.get("sessionId"):
        return str(body["sessionId"])
    key = str(body.get("key") or "")
    if key.startswith("agent:"):
        parts = key.split(":", 2)
        if len(parts) == 3:
            return parts[2]
    if ":" in key:
        return key.split(":", 1)[1]
    return key


@router.get("/init-session")
async def init_session(
    session_id: str,
    request: Request,
    user_id: int = Depends(verify_token),
    username: Optional[str] = Depends(get_optional_username_from_header),
):
    chat_db = request.app.state.chat_db
    if chat_db and not chat_db.session_belongs_to_user(session_id, user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your session")

    models_response = await get_models(request, username)
    models = models_response.get("models", [])
    selectable = [m["id"] for m in models if not m.get("isHeader")]

    settings = chat_db.get_session_settings(session_id) if chat_db else {}

    default_model = (
        DEFAULT_NEMOTRON_MODEL
        if DEFAULT_NEMOTRON_MODEL in selectable or not selectable
        else selectable[0]
    )
    saved_model = settings.get("model")
    active_model = saved_model if saved_model in ALLOWED_NEMOTRON_MODEL_IDS else default_model
    return {
        "models": models,
        "model": active_model,
        "thinkingLevel": settings.get("thinking_level") or "medium",
        "thinkingLevels": THINKING_LEVELS,
    }


@router.get("/available-models")
async def get_models(
    request: Request,
    username: Optional[str] = Depends(get_optional_username_from_header),
):
    now = time.time()
    cached = getattr(request.app.state, "models_cache", None)
    cached_time = getattr(request.app.state, "models_cache_time", 0)
    if cached and (now - cached_time < CACHE_TTL_SECONDS):
        return {"models": cached}

    models = await fetch_nemotron_models()
    request.app.state.models_cache = models
    request.app.state.models_cache_time = now
    return {"models": models}


@router.post("/set-model")
async def set_model(
    request: Request,
    body: dict,
    user_id: int = Depends(verify_token),
    username: Optional[str] = Depends(get_optional_username_from_header),
):
    session_id = _extract_session_id(body)
    model = str(body.get("model") or "").strip()
    if not session_id or not model:
        return {"ok": False, "error": {"message": "Missing sessionId or model"}}
    if not request.app.state.chat_db.session_belongs_to_user(session_id, user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your session")
    if model not in ALLOWED_NEMOTRON_MODEL_IDS:
        return {"ok": False, "error": {"message": f"Unsupported model: {model}"}}

    request.app.state.chat_db.update_session_settings(session_id, model=model)
    return {"ok": True, "model": model}


@router.post("/set-thinking-level")
async def set_thinking_level(request: Request, user_id: int = Depends(verify_token)):
    data = await request.json()
    session_id = _extract_session_id(data)
    level = str(data.get("thinkingLevel") or "").strip().lower()
    if not session_id or level not in _VALID_THINKING_LEVELS:
        return {"ok": False, "error": {"message": "Invalid session or thinkingLevel"}}
    if not request.app.state.chat_db.session_belongs_to_user(session_id, user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your session")

    request.app.state.chat_db.update_session_settings(session_id, thinking_level=level)
    return {"ok": True, "thinkingLevel": level}
