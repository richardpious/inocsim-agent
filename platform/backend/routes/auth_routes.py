import asyncio
from fastapi import APIRouter, Request, HTTPException, status, Header
from pydantic import BaseModel
import jwt
import os
from datetime import datetime, timedelta
from models.booksim_git import init_user_booksim

router = APIRouter()

SECRET_KEY = os.environ.get("JWT_SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError(
        "JWT_SECRET_KEY environment variable is not set. "
        "Add it to your .env file or export it before starting the server."
    )
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7 # 7 days

class AuthRequest(BaseModel):
    username: str
    password: str

def get_current_user(token: str):
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id: str = payload.get("sub")
        if user_id is None:
            return None
        return int(user_id)
    except jwt.PyJWTError:
        return None

def get_current_username(token: str):
    """Extract username from JWT token."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        return payload.get("username")
    except jwt.PyJWTError:
        return None

def get_optional_username_from_header(authorization: str = Header(None)) -> str | None:
    """FastAPI dependency to extract username from the Authorization header, if present."""
    if not authorization or not authorization.startswith("Bearer "):
        return None
    username = get_current_username(authorization.split(" ", 1)[1])
    if not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return username

def create_access_token(data: dict):
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

@router.post("/register")
async def register(request: Request, data: AuthRequest):
    chat_db = request.app.state.chat_db

    invalid_chars = []
    for char in data.username:
        label = "space" if char == " " else char
        if not (char.isalnum() or char == "_") and label not in invalid_chars:
            invalid_chars.append(label)

    if invalid_chars:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Username cannot contain the following: {', '.join(invalid_chars)}"
        )
    
    # Try to add user
    user_id = await asyncio.to_thread(chat_db.add_user, data.username, data.password)
    
    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username already registered"
        )
    
    # Generate token
    token = create_access_token(data={"sub": str(user_id), "username": data.username})

    # Initialize per-user BookSim Git repository
    await asyncio.to_thread(init_user_booksim, data.username)
    
    # Ensure per-user agent workspace and BookSim Git repository exist
    if hasattr(request.app.state, 'agent_harness'):
        await request.app.state.agent_harness.ensure_user_workspace(data.username)
    
    return {"access_token": token, "token_type": "bearer", "user_id": user_id, "username": data.username}

@router.post("/login")
async def login(request: Request, data: AuthRequest):
    chat_db = request.app.state.chat_db
    
    # Verify user
    user = await asyncio.to_thread(chat_db.verify_user, data.username, data.password)
    
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
        
    # Generate token
    token = create_access_token(data={"sub": str(user["id"]), "username": user["username"]})

    # Ensure per-user BookSim Git repository exists for existing users
    await asyncio.to_thread(init_user_booksim, user["username"])
    
    # Ensure per-user agent workspace and BookSim Git repository exist
    if hasattr(request.app.state, 'agent_harness'):
        await request.app.state.agent_harness.ensure_user_workspace(user["username"])
    
    return {"access_token": token, "token_type": "bearer", "user_id": user["id"], "username": user["username"]}
