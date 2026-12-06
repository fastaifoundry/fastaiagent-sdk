# Serving an agent: `fastaiagent agent serve` and your own FastAPI app

Read this before putting an agent behind an HTTP endpoint: the ready-made server, the status codes
a client sees, and how to keep one user's conversation out of another's.

## The ready-made server

```bash
pip install fastapi "uvicorn[standard]"
FASTAIAGENT_SERVE_TOKEN=... fastaiagent agent serve app/agents.py:agent --port 8000
```

- The target is `path/to/file.py:name` or `package.module:name` and must be an `Agent` or a
  `Chain` (a module-level object, not a factory).
- Routes: `GET /health`, `POST /run` (`{"input": "..."}`), `POST /run/stream` (Server-Sent
  Events: `delta`, `tool_call`, `paused`, `error`, `done`), `POST /resume`
  (`{"execution_id": "...", "approved": true}`).
- It binds `0.0.0.0` by default and the run routes are **unauthenticated** unless
  `--auth-token` / `FASTAIAGENT_SERVE_TOKEN` is set (then `Authorization: Bearer <token>`). Set
  the token for anything reachable from another machine; never put the token in code.
- Status codes (1.110.0; before, each failure was a bare `500`):

| Status | When | Body |
|---|---|---|
| `200` | Finished, paused (`"status": "paused"`) or cancelled | the run result |
| `401` | Token set, and missing or wrong | `{"detail": ...}` |
| `413` | Body over `--max-body-bytes` (10 MB) | `{"detail": ...}` |
| `422` | A guardrail blocked the run | `{"error": "guardrail_blocked", "guardrail", "trace_id"}`, never the blocked text |
| `504` | Past `AgentConfig(timeout_seconds=)` | `{"error": "timeout"}` |
| `500` | `max_cost_usd` set on a model with no price | `{"error": "run_limit_unchecked"}` |
| `500` | Anything else (the exception goes to the server log only) | `{"detail": "Internal server error."}` |

  On `/run/stream` the `200` is already sent, so the same failures end the stream with a
  `{"type": "error", "error": ...}` event instead of `done`. A client must handle it.

## Your own FastAPI app

Build the agent once at startup (a lifespan handler), not per request, and turn the SDK's run
errors into the same answers instead of a bare `500`:

```python
# needs: the fastapi package
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from fastaiagent import AgentTimeoutError, GuardrailBlockedError

app = FastAPI()


@app.exception_handler(GuardrailBlockedError)
async def blocked(_request, exc: GuardrailBlockedError) -> JSONResponse:
    # Name the guardrail, never the blocked content.
    return JSONResponse(
        {"error": "guardrail_blocked", "guardrail": exc.guardrail_name}, status_code=422
    )


@app.exception_handler(AgentTimeoutError)
async def timed_out(_request, exc: AgentTimeoutError) -> JSONResponse:
    return JSONResponse({"error": "timeout"}, status_code=504)
```

Full example (streaming, conversation history, Docker):
<https://docs.fastaiagent.net/deployment/fastapi/>.

## Users and memory behind a server

- **Never `AgentMemory` on a server.** It is one conversation window for every run of the `Agent`
  instance, and a server shares that instance: user B's model call carries user A's messages.
- Use one `Memory(user_id=lambda ctx: ctx.state.user_id, ...)` and pass
  `context=RunContext(state=...)` on every run (`agents.md`, Memory). A run with no user gets no
  personal memory and writes none.
- Take the user from a **verified token**, not from the request body or a header the client
  chooses: whoever can name a user can read that user's memory.
- With `Memory` attached the server keeps the conversation: the client should not also send the
  history back (every turn would be sent twice), or use `Memory(window=0)` and let the client keep it.
- With more than one worker, use Postgres or Redis for `Memory(location=...)`; the default is a
  local SQLite file, and recent turns live in each worker's process.

What a memory compartment does and does not isolate:
<https://docs.fastaiagent.net/agents/memory-boundaries/>.
