import asyncio
from typing import Optional
from fastapi import APIRouter, Body, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from models.booksim_git import (
    checkout_branch,
    delete_branch,
    get_git_status,
    notify_git_status,
    rename_branch,
)
from .auth_routes import get_current_user, get_current_username

router = APIRouter(prefix="/git", tags=["git"])
security = HTTPBearer()


def require_username(credentials: HTTPAuthorizationCredentials = Depends(security)) -> str:
    user_id = get_current_user(credentials.credentials)
    username = get_current_username(credentials.credentials)
    if not user_id or not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return username


class CheckoutRequest(BaseModel):
    branch: str
    session_title: Optional[str] = None


class RenameBranchRequest(BaseModel):
    old_name: str
    new_name: str


@router.get("/status")
async def git_status(username: str = Depends(require_username)):
    try:
        return await asyncio.to_thread(get_git_status, username)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/checkout")
async def git_checkout(
    request: Request,
    payload: CheckoutRequest = Body(...),
    username: str = Depends(require_username),
):
    try:
        result = await asyncio.to_thread(
            checkout_branch,
            username,
            payload.branch,
            payload.session_title,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    manager = getattr(request.app.state, "manager", None)
    await notify_git_status(manager, username)
    return result


@router.post("/branch/rename")
async def git_rename_branch(
    request: Request,
    payload: RenameBranchRequest = Body(...),
    username: str = Depends(require_username),
):
    try:
        result = await asyncio.to_thread(rename_branch, username, payload.old_name, payload.new_name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    manager = getattr(request.app.state, "manager", None)
    await notify_git_status(manager, username)
    return result


@router.delete("/branch/{branch_name:path}")
async def git_delete_branch(
    request: Request,
    branch_name: str,
    username: str = Depends(require_username),
):
    try:
        result = await asyncio.to_thread(delete_branch, username, branch_name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    manager = getattr(request.app.state, "manager", None)
    await notify_git_status(manager, username)
    return result

