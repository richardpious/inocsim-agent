import asyncio
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
import json
import logging
import os
from agent_harness.harness import SessionBusyError
from .auth_routes import get_current_user, get_current_username

logger = logging.getLogger("WebSocketRoutes")

router = APIRouter()

@router.websocket("/ws/{client_id}")
async def websocket_endpoint(websocket: WebSocket, client_id: str, token: str = None):
    manager = websocket.app.state.manager
    chat_db = websocket.app.state.chat_db
    agent_harness = websocket.app.state.agent_harness
    
    user_id = get_current_user(token) if token else None
    username = get_current_username(token) if token else None
    if not user_id or not username:
        await websocket.accept()
        await websocket.send_text(json.dumps({"type": "error", "message": "Unauthorized"}))
        await websocket.close(code=1008)
        return

    if not await asyncio.to_thread(chat_db.session_belongs_to_user, client_id, user_id):
        await websocket.accept()
        await websocket.send_text(json.dumps({"type": "error", "message": "Forbidden: not your session"}))
        await websocket.close(code=1008)
        return

    # Compound key for connection manager: "{username}:{session_id}"
    # This ensures two users with the same session name get separate routing
    compound_key = f"{username}:{client_id}"
    
    await manager.connect(compound_key, websocket)
    is_running = agent_harness.is_running(compound_key) or compound_key in websocket.app.state.busy_sessions
    await websocket.send_text(json.dumps({"type": "run_state", "running": bool(is_running)}))

    # Session creation is now handled explicitly by POST /sessions
    # so we don't accidentally create ghost sessions or swallow integrity errors here.

    # Ensure user log directory exists (bind-mounted into Docker containers)
    try:
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
        user_log_dir = os.path.join(project_root, "logs", username)
        await asyncio.to_thread(os.makedirs, user_log_dir, exist_ok=True)
        logger.info(f"Ensured log directory exists for {username}")
    except Exception as e:
        logger.error(f"Failed to setup log directory: {e}")
    
    try:
        while True:
            message_text = await websocket.receive_text()

            logger.debug(f"[WebSocket Received] {message_text}")

            # Check if it's a JSON command
            is_silent = False
            message = message_text
            ui_context = None
            try:
                data = json.loads(message_text)
                if isinstance(data, dict):
                    msg_type = data.get("type")
                    if msg_type == "ping":
                        await websocket.send_text(json.dumps({"type": "pong"}))
                        continue
                    if msg_type == "abort":
                        await agent_harness.abort(username, client_id, manager)
                        continue
                    if msg_type == "internal-command":
                        is_silent = True
                        message = data.get("text", "")
                        if isinstance(data.get("ui_context"), dict):
                            ui_context = data.get("ui_context")
                    elif msg_type == "chat":
                        message = data.get("text", "")
                        if isinstance(data.get("ui_context"), dict):
                            ui_context = data.get("ui_context")
            except json.JSONDecodeError:
                pass

            try:
                busy_sessions = websocket.app.state.busy_sessions
                await agent_harness.start_run(
                    message=message,
                    session_id=client_id,
                    username=username,
                    manager=manager,
                    chat_db=chat_db,
                    busy_sessions=busy_sessions,
                    persist_user_message=not is_silent,
                    ui_context=ui_context,
                )

                if not is_silent:
                    # Notify other tabs (using compound_key for correct routing)
                    for ws in manager.active_connections.get(compound_key, []):
                        if ws != websocket:
                            try:
                                await ws.send_text(json.dumps({
                                    "type": "user-message",
                                    "message": message
                                }))
                            except Exception:
                                pass
            except SessionBusyError as busy_err:
                logger.warning(f"Blocked duplicate run for busy session: {compound_key}")
                await manager.send_personal_message(
                    {"type": "error", "message": str(busy_err)},
                    compound_key,
                )
            except Exception as e:
                logger.error(f"Failed to start agent run: {e}")
                websocket.app.state.busy_sessions.discard(compound_key)
                error_msg = str(e)
                await asyncio.to_thread(chat_db.add_message, client_id, "agent", f"[Error] {error_msg}")
                await manager.send_personal_message({"type": "error", "message": error_msg}, compound_key)
    except WebSocketDisconnect:
        logger.info(f"Client disconnected: {compound_key}")
        manager.disconnect(compound_key, websocket)
        # Keep any active in-process agent run alive so reconnection receives subsequent events.
    except Exception as e:
        logger.warning(f"Client connection lost unexpectedly: {compound_key}: {e}")
        manager.disconnect(compound_key, websocket)
