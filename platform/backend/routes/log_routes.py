from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel

from .session_routes import verify_token

router = APIRouter()

class LogMessage(BaseModel):
    sessionId: str
    sender: str
    text: str

@router.post("/log-message")
async def log_message(request: Request, log: LogMessage, user_id: int = Depends(verify_token)):
    chat_db = request.app.state.chat_db
    
    # Extract plain session_id if compound key "username:session_id" is passed
    db_session_id = log.sessionId.split(":", 1)[1] if ":" in log.sessionId else log.sessionId
    if not chat_db.session_belongs_to_user(db_session_id, user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your session")
    
    chat_db.add_message(db_session_id, log.sender, log.text)
    return {"status": "success"}
