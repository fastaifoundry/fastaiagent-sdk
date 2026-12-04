"""
Production-shape HITL deployment — FastAPI wrapping the support agent.

The CLI in ``agent.py`` resumes via Python's ``input()`` — fine for a demo,
useless for a web app. This server demonstrates the same `interrupt()` /
`aresume()` flow over HTTP, which is what you'd actually deploy.

Who the caller is comes from authentication, never from the request body.
Every route below takes ``Authorization: Bearer <token>`` and maps the token to
a user (``current_user``). Replace that function with your real auth (verify a
JWT, look up a session) — the rest of the file stays the same. The user then
reaches the agent through ``RunContext``: it selects the caller's own
conversation memory (``agent.py``'s ``Memory(user_id=...)``) and the account
the tools look up. One shared Agent instance serves every user safely that way.

Endpoints:

  POST /chat                      (Authorization: Bearer <token>)
    Body: {"query": "..."}
    Response (completed):
      {"status": "completed", "output": "...", "execution_id": "...", "trace_id": "..."}
    Response (paused for approval):
      {"status": "paused", "execution_id": "...", "pending": {reason, context, ...}}
    422 when a guardrail blocks the run: {"error": "guardrail_blocked", "guardrail": "..."}

  POST /resume/{execution_id}     (Authorization: Bearer <token>)
    Body: {"approved": true}
    Response:
      Same shape as /chat — either "completed" with output, or "paused" again
      if the resumed run hits another interrupt(). The approver is the
      authenticated user.

  GET /health
    {"status": "ok", "agent": "customer-support"}

Run:
    pip install -r requirements.txt fastapi uvicorn
    # token=email pairs; unset, two demo tokens are used and a warning is logged
    export SUPPORT_API_TOKENS="alice-token=alice@acme.com,bob-token=bob@startup.io"
    python server.py                        # serves http://127.0.0.1:8080

Try it:
    curl -X POST http://127.0.0.1:8080/chat \\
         -H "Authorization: Bearer alice-token" \\
         -H "Content-Type: application/json" \\
         -d '{"query": "Please file an URGENT billing dispute ticket"}'
    # returns status=paused with execution_id

    curl -X POST http://127.0.0.1:8080/resume/<execution_id> \\
         -H "Authorization: Bearer alice-token" \\
         -H "Content-Type: application/json" \\
         -d '{"approved": true}'
    # returns status=completed with the agent's response

The Agent's ``SQLiteCheckpointer`` makes this durable: the resume can come
from a different process, hours later — the suspended state lives in
``.fastaiagent/local.db`` and ``aresume()`` claims it atomically.
"""

from __future__ import annotations

import hmac
import logging
import os
from contextlib import asynccontextmanager
from typing import Any

from dotenv import load_dotenv

load_dotenv()

from agent import agent  # the same Agent instance the CLI uses
from context import create_deps
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import fastaiagent as fa

log = logging.getLogger("support-server")

_DEMO_TOKENS = "alice-token=alice@acme.com,bob-token=bob@startup.io"


def _load_tokens() -> dict[str, str]:
    raw = os.getenv("SUPPORT_API_TOKENS")
    if not raw:
        log.warning("SUPPORT_API_TOKENS is not set: using the two demo tokens. Never deploy this.")
        raw = _DEMO_TOKENS
    pairs = (item.split("=", 1) for item in raw.split(",") if "=" in item)
    return {token.strip(): email.strip() for token, email in pairs}


_TOKENS = _load_tokens()


async def current_user(authorization: str | None = Header(default=None)) -> str:
    """The caller's identity, from their bearer token. Replace with your auth."""
    token = (authorization or "").removeprefix("Bearer ").strip()
    for known, email in _TOKENS.items():
        if token and hmac.compare_digest(token, known):
            return email
    raise HTTPException(
        status_code=401,
        detail="Missing or invalid bearer token.",
        headers={"WWW-Authenticate": "Bearer"},
    )


class ChatRequest(BaseModel):
    query: str


class ResumeRequest(BaseModel):
    approved: bool


def _serialize_result(result: fa.AgentResult) -> dict[str, Any]:
    """Shape the AgentResult for JSON. Always returns the execution_id so
    the client can call /resume on the next leg if status==paused."""
    base = {
        "status": result.status,
        "execution_id": result.execution_id,
        "trace_id": result.trace_id,
        "tokens_used": result.tokens_used,
        "latency_ms": result.latency_ms,
    }
    if result.status == "paused":
        base["pending"] = result.pending_interrupt or {}
        base["output"] = ""
    else:
        base["output"] = result.output
    return base


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Hook for opening real DB pools / verifying upstream dependencies.
    # Today the agent's SQLiteCheckpointer.setup() is invoked lazily.
    yield


app = FastAPI(
    title="Customer Support Agent — HITL HTTP shell",
    description=__doc__,
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(fa.GuardrailBlockedError)
async def blocked(_request: Any, exc: fa.GuardrailBlockedError) -> JSONResponse:
    # A block is an answer about the request, not a server fault. Name the
    # guardrail; never echo the content that was blocked.
    return JSONResponse(
        status_code=422,
        content={"error": "guardrail_blocked", "guardrail": exc.guardrail_name},
    )


@app.exception_handler(Exception)
async def unexpected(_request: Any, exc: Exception) -> JSONResponse:
    # The exception text can quote internals (a provider's reply, a path, a
    # query), so the client gets a generic 500. Starlette re-raises the
    # exception after this response, and the server (uvicorn) logs it.
    return JSONResponse(status_code=500, content={"detail": "Internal server error."})


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "agent": agent.name}


@app.post("/chat")
async def chat(req: ChatRequest, user: str = Depends(current_user)) -> dict[str, Any]:
    """Single-turn entry point. May return status=paused if a tool called
    interrupt(); the client then POSTs to /resume/<execution_id> with the
    approval decision."""
    deps = await create_deps(user_email=user)
    result = await agent.arun(req.query, context=fa.RunContext(state=deps))
    return _serialize_result(result)


@app.post("/resume/{execution_id}")
async def resume(
    execution_id: str, req: ResumeRequest, user: str = Depends(current_user)
) -> dict[str, Any]:
    """Resume a paused agent run with the human's decision.

    An execution_id is an unguessable UUID, but in your deployment also check
    that ``user`` may approve this run (its owner, or a reviewer role)."""
    deps = await create_deps(user_email=user)
    try:
        result = await agent.aresume(
            execution_id,
            resume_value=fa.Resume(approved=req.approved, metadata={"approver": user}),
            context=fa.RunContext(state=deps),
        )
    except fa.AlreadyResumed:
        # Atomic-claim contract: a duplicate resume (e.g. two clicks of
        # "Approve" from the UI) is a 409 conflict, not a 500.
        raise HTTPException(
            status_code=409,
            detail=f"Execution {execution_id!r} was already resumed.",
        )
    return _serialize_result(result)


def main() -> None:
    import uvicorn

    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8080"))
    uvicorn.run("server:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
