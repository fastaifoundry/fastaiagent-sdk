"""Auth endpoints: /api/auth/{login,logout,status}."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel

from fastaiagent.ui.auth import (
    clear_session_cookie,
    issue_session_cookie,
    verify_password,
)
from fastaiagent.ui.deps import get_context
from fastaiagent.ui.throttle import client_throttle_ip, get_default_throttler

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str
    password: str


class StatusResponse(BaseModel):
    authenticated: bool
    username: str | None
    no_auth: bool
    project_id: str = ""


def _client_key(request: Request, username: str) -> str:
    """Build a throttle key from the client IP and submitted username.

    The IP comes from :func:`client_throttle_ip`, which uses the real peer
    address unless a trusted proxy is declared (N12) — so ``X-Forwarded-For``
    can't be spoofed to dodge the lockout.
    """
    return f"{client_throttle_ip(request)}|{username}"


@router.post("/login")
def login(body: LoginRequest, request: Request, response: Response) -> dict[str, str]:
    ctx = get_context(request)
    if ctx.no_auth:
        return {"status": "ok", "username": "anonymous"}

    throttler = get_default_throttler()
    key = _client_key(request, body.username)
    remaining = throttler.check(key)
    if remaining > 0:
        retry = max(int(remaining) + 1, 1)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"Too many failed login attempts. Try again in {retry}s.",
            headers={"Retry-After": str(retry)},
        )

    auth = ctx.auth()
    if auth is None or auth.username != body.username or not verify_password(body.password, auth):
        cooldown = throttler.record_failure(key)
        if cooldown > 0:
            retry = max(int(cooldown) + 1, 1)
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                f"Too many failed login attempts. Locked for {retry}s.",
                headers={"Retry-After": str(retry)},
            )
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid username or password")
    throttler.record_success(key)
    issue_session_cookie(response, auth, request)
    return {"status": "ok", "username": auth.username}


@router.post("/logout")
def logout(response: Response) -> dict[str, str]:
    clear_session_cookie(response)
    return {"status": "ok"}


@router.get("/status", response_model=StatusResponse)
def status_endpoint(request: Request) -> StatusResponse:
    ctx = get_context(request)
    pid = ctx.project_id
    # What the header shows: the scoped project, else the ``--project-name``
    # label. The label is returned only to a signed-in caller.
    shown = pid or ctx.project_name
    if ctx.no_auth:
        return StatusResponse(
            authenticated=True, username="anonymous", no_auth=True, project_id=shown
        )
    auth = ctx.auth()
    if auth is None:
        return StatusResponse(
            authenticated=False, username=None, no_auth=False, project_id=pid
        )
    from fastaiagent.ui.auth import read_session_cookie

    payload = read_session_cookie(request, auth)
    if payload:
        return StatusResponse(
            authenticated=True,
            username=payload.get("username", auth.username),
            no_auth=False,
            project_id=shown,
        )
    return StatusResponse(
        authenticated=False, username=None, no_auth=False, project_id=pid
    )
