from fastapi import APIRouter, Request, Depends, HTTPException, status
from agent_harness.harness import SessionBusyError
from .session_routes import verify_token
from .auth_routes import get_current_username

router = APIRouter()

@router.post("/chat")
async def chat_endpoint(request: Request, user_id: int = Depends(verify_token)):
    data = await request.json()
    session_id = data.get("session_id")
    message = data.get("message")
    ui_context = data.get("ui_context") if isinstance(data.get("ui_context"), dict) else None
    chat_db = request.app.state.chat_db
    agent_harness = request.app.state.agent_harness
    manager = request.app.state.manager
    busy_sessions = request.app.state.busy_sessions
    
    # Verify session ownership
    sessions = chat_db.get_user_sessions(user_id)
    if not any(s["id"] == session_id for s in sessions):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your session")

    # Extract username from the Authorization header for per-user session key
    auth_header = request.headers.get("authorization", "")
    username = None
    if auth_header.startswith("Bearer "):
        username = get_current_username(auth_header.split(" ", 1)[1])
        
    try:
        await agent_harness.start_run(
            message=message,
            session_id=session_id,
            username=username,
            manager=manager,
            chat_db=chat_db,
            busy_sessions=busy_sessions,
            persist_user_message=True,
            ui_context=ui_context,
        )
        return {"message": "Message sent"}
    except SessionBusyError as busy_err:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(busy_err))
    except Exception as e:
        error_msg = str(e)
        chat_db.add_message(session_id, "agent", f"[Error] {error_msg}")
        return {"error": error_msg}

@router.get("/history/{session_id}")
async def get_history(request: Request, session_id: str, user_id: int = Depends(verify_token)):
    chat_db = request.app.state.chat_db
    # Verify session ownership
    sessions = chat_db.get_user_sessions(user_id)
    if not any(s["id"] == session_id for s in sessions):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your session")
        
    return {"history": chat_db.get_history(session_id)}
