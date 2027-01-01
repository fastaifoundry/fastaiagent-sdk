# Streaming

Streaming delivers LLM tokens to your application as they are generated, rather than waiting for the full response. This enables real-time chat interfaces, lower perceived latency, and progressive output rendering.

## Quick Start

```python
import asyncio
from fastaiagent import Agent, LLMClient
from fastaiagent.llm.stream import TextDelta

agent = Agent(
    name="assistant",
    system_prompt="You are a helpful assistant.",
    llm=LLMClient(provider="openai", model="gpt-4.1"),
)

async def main():
    async for event in agent.astream("Explain quantum computing in 3 sentences."):
        if isinstance(event, TextDelta):
            print(event.text, end="", flush=True)
    print()

asyncio.run(main())
```

## StreamEvent Types

Every streaming method yields `StreamEvent` objects. There are ten event types:

| Event | Fields | When Emitted |
|-------|--------|-------------|
| `TextDelta` | `text: str` | Each token/chunk of text from the LLM |
| `ReasoningDelta` | `text: str`, `block: ReasoningBlock \| None` | A chunk of the model's reasoning — never part of the answer. `block` is set on the event that closes a provider reasoning block (Claude thinking), which the agent loop sends back. Since 1.91.0, see [Reasoning and prompt caching](../llm/reasoning-and-caching.md) |
| `PartialOutput` | `data: Any` | A structured run's reply so far, parsed as incomplete JSON: `agent.astream()` with an `output_type` emits it whenever the value changes (1.91.0, see [Structured Output](../structured-output/index.md#streaming-the-answer-as-it-forms-partialoutput)) |
| `ToolCallStart` | `call_id: str`, `tool_name: str` | LLM initiates a tool call |
| `ToolCallEnd` | `call_id: str`, `tool_name: str`, `arguments: dict`, `signature: str \| None` | Tool call arguments fully parsed. `signature` is Gemini's opaque thought signature for the call, sent back with it (1.91.0) |
| `Usage` | `prompt_tokens: int`, `completion_tokens: int`, `reasoning_tokens: int`, `cached_tokens: int`, `cache_write_tokens: int`, `cache_write_1h_tokens: int` | Token counts of one model reply, sent once at its end; none if the server reports none. A run with several model calls yields one for each, so add them up for a total. `prompt_tokens` includes the cached part; the last four are 0 when the provider reported none (1.91.0) |
| `HandoffEvent` | `from_agent: str`, `to_agent: str`, `reason: str = ""` | Control passes from one agent to another. Emitted by [`Swarm.astream()`](../agents/swarm.md#streaming) only, tagged in ahead of the target agent's first `TextDelta` |
| `ProviderTurn` | `calls: list[ProviderToolCall]`, `content: ProviderContent \| None`, `tool_requests: dict`, `containers: list` | `LLMClient.astream()` only, once, before `Usage`: what the provider's own tools (`web_search()` …) did in the turn, and the turn verbatim for sending back. `Agent.astream()` consumes it and does not pass it on (1.91.0, see [Provider-run tools](../tools/provider-tools.md)) |
| `Paused` | `reason: str`, `context: dict`, `execution_id: str`, `node_id: str`, `agent_path: str \| None` | The run paused — a [managed approval policy](../guardrails/managed-governance.md) or an `interrupt()` in a tool. Always the **last** event; resume with `agent.aresume(execution_id, resume_value=Resume(...))`. Since 1.77.0 |
| `StreamDone` | `finish_reason: str = ""`, `unfinished_calls: list[ToolCallStart]` | End-of-stream marker. `Agent.astream()` yields exactly one, after output guardrails and memory; a paused run ends with `Paused` instead. `finish_reason` is the provider's own value on an `LLMClient.astream()` (1.89.0), and `"cancelled"` when `agent.cancel()` ended the run (1.91.0). `unfinished_calls`, on an `LLMClient.astream()`, are the tool calls that started and got no `ToolCallEnd`, because their arguments did not arrive whole (1.115.0) |

```python
from fastaiagent.llm.stream import (
    StreamEvent, TextDelta, ReasoningDelta, PartialOutput, ToolCallStart, ToolCallEnd, Usage,
    ProviderTurn, HandoffEvent, Paused, StreamDone,
)
```

A stream that pauses ends with one `Paused` event — the same pause `arun()` returns
as `status="paused"`, with the same `context` (for a policy pause: `tool`,
`tool_input`, `pending_id`). There is no output yet, so output guardrails and the
memory write do not run for it.

A single-agent `astream()` never yields a `HandoffEvent` — there is nothing to
hand off to — so a loop that ignores it is still correct for
`LLMClient.astream()` and `Agent.astream()`. Handle it when you stream a `Swarm`,
or an agent switch renders as a gap in the text.

These types align with the FastAIAgent Platform's streaming protocol for seamless compatibility.

## Streaming Layers

Streaming is available at three layers, from low-level to high-level:

### LLMClient.astream()

Stream directly from the LLM provider. No tool execution — just raw tokens.

```python
from fastaiagent import LLMClient
from fastaiagent.llm.message import UserMessage
from fastaiagent.llm.stream import TextDelta, Usage

llm = LLMClient(provider="openai", model="gpt-4.1")

async for event in llm.astream([UserMessage("Hello!")]):
    if isinstance(event, TextDelta):
        print(event.text, end="", flush=True)
    elif isinstance(event, Usage):
        print(f"\nTokens: {event.prompt_tokens} in, {event.completion_tokens} out")
```

**Supported streaming providers:**

| Provider | Streaming | Protocol |
|----------|:-:|---------|
| OpenAI | Yes | SSE (`data: {json}` lines); with `api="responses"`, the Responses API's typed events (1.91.0) |
| Anthropic | Yes | SSE (Anthropic event format) |
| Gemini | Yes | SSE (`streamGenerateContent?alt=sse`) |
| OpenAI-compatible presets (Groq, OpenRouter, DeepSeek, Mistral …) | Yes | SSE (OpenAI-compatible) |
| Ollama | Yes | Newline-delimited JSON |
| Azure | Yes | SSE (OpenAI-compatible) |
| Custom | Yes | SSE (OpenAI-compatible) |
| Bedrock | No | Use `acomplete()` instead |

### stream_tool_loop()

Streaming with tool execution. The loop streams LLM tokens, detects tool calls, executes tools, and continues until the LLM produces a final text response.

```python
from fastaiagent.agent.executor import stream_tool_loop
from fastaiagent.llm.message import SystemMessage, UserMessage
from fastaiagent.llm.stream import TextDelta, ToolCallStart, ToolCallEnd

messages = [SystemMessage("You are helpful."), UserMessage("What's the weather?")]

async for event in stream_tool_loop(llm=llm, messages=messages, tools=[weather_tool]):
    if isinstance(event, TextDelta):
        print(event.text, end="", flush=True)
    elif isinstance(event, ToolCallStart):
        print(f"\n[Calling {event.tool_name}...]")
    elif isinstance(event, ToolCallEnd):
        print(f"[{event.tool_name} done]")
```

### Agent.astream()

Full agent streaming with guardrails, memory, and tool execution.

```python
from fastaiagent import Agent
from fastaiagent.guardrail import no_pii
from fastaiagent.llm.stream import TextDelta, ToolCallStart

agent = Agent(
    name="assistant",
    system_prompt="You are helpful.",
    llm=llm,
    tools=[search_tool],
    guardrails=[no_pii()],
)

async for event in agent.astream("Find me a restaurant"):
    if isinstance(event, TextDelta):
        print(event.text, end="", flush=True)
    elif isinstance(event, ToolCallStart):
        print(f"\n  -> Using {event.tool_name}...")
```

**Execution order:**
1. Input guardrails run **before** streaming begins
2. Stream events are yielded during the tool-calling loop
3. Output guardrails run **after** streaming completes
4. Memory is updated at the end

## Handling Tool Calls

When an agent uses tools, the stream emits events in this order for each tool-calling iteration:

```
ReasoningDelta    (optional — the model's reasoning, when it shows any; 1.91.0)
TextDelta         (optional — LLM may emit text before tool calls)
ToolCallStart     (call_id, tool_name)
ToolCallEnd       (call_id, tool_name, arguments)
Usage             (token counts for this iteration)
--- tool executes, result appended to messages ---
TextDelta ...     (next iteration's tokens)
PartialOutput     (optional — an agent with output_type: the structured reply so far; 1.91.0)
```

Using Python 3.10+ pattern matching:

```python
async for event in agent.astream("Search for Python tutorials"):
    match event:
        case TextDelta(text=text):
            print(text, end="", flush=True)
        case ToolCallStart(tool_name=name):
            print(f"\n[Tool: {name}]", end="")
        case ToolCallEnd(tool_name=name):
            print(f" [done]")
        case Usage(prompt_tokens=p, completion_tokens=c):
            print(f"\n({p}+{c} tokens)", end="")
        case _:
            pass
```

## Sync vs Async

Every streaming method has both sync and async versions:

```python
# Async — yields events in real time
async for event in agent.astream("Hello"):
    ...

# Sync — collects all events into a single result
result = agent.stream("Hello")   # returns AgentResult
print(result.output)
print(result.trace_id, result.tokens_used, result.execution_id)
```

`result.output` is the run's answer — the last turn's reply after middleware, the
same string `run()` returns. Before 1.91.0 it was every streamed delta joined, so
text the model said before a tool call ("Let me check.") became part of the
answer and `stream()` disagreed with `run()`.

!!! note "A streamed run is a traced run (1.67.0)"
    `astream()` opens an `agent.<name>` root span, exactly as `arun()` does, so
    the `llm.*` and `tool.*` spans of a streamed run nest under one root and the
    `AgentResult` from `stream()` carries `trace_id`, `tokens_used`, `cost` and
    `execution_id`. Before 1.67.0 `astream()` accepted a `trace` parameter and
    ignored it: streamed spans were emitted as orphan roots and all four fields
    came back empty. Pass `trace=False` to stream inside a workflow that already
    owns the root span. `Swarm.stream()` and `Supervisor.stream()` open their own
    `swarm.*` / `supervisor.*` roots the same way. `metadata={...}` puts your own
    labels on the run, as in `run()` (saved since 1.115.0, see
    [Tagging a run with metadata](../tracing/index.md#tagging-a-run-with-metadata)).

!!! warning "A streamed `Swarm` / `Supervisor` now reports tokens and cost too (1.68.0)"
    `Swarm.stream()` and `Supervisor.stream()` assemble their `AgentResult` by
    hand, and until 1.68.0 that hand-assembly never mentioned `tokens_used`,
    `cost` or `cost_known` — all three came back at their defaults, so a streamed
    multi-agent run looked **free** while the identical `run()` / `arun()` call
    reported real numbers. Both now sum `Usage` events for tokens and read the
    run-scoped accumulator for cost.

    If you have been treating a streamed swarm or supervisor result as having no
    spend data, that assumption no longer holds — and if you were reading `0.0`
    as "free", it will now read as whatever the run actually cost.

```python
# Async — yields events from LLM
async for event in llm.astream(messages):
    ...

# Sync — collects into LLMResponse
response = llm.stream(messages)  # returns LLMResponse
print(response.content)
```

The sync `stream()` safely handles being called from within an async context (e.g., Jupyter notebooks, async frameworks).

## Building a Chat UI

Streaming is ideal for chat interfaces. Here is a pattern for a streaming chat loop:

```python
import asyncio
from fastaiagent import Agent, LLMClient
from fastaiagent.agent import AgentMemory
from fastaiagent.llm.stream import TextDelta

agent = Agent(
    name="chatbot",
    system_prompt="You are a friendly assistant.",
    llm=LLMClient(provider="openai", model="gpt-4.1"),
    memory=AgentMemory(),
)

async def chat():
    while True:
        user_input = input("\nYou: ")
        if user_input.lower() in ("quit", "exit"):
            break
        print("Assistant: ", end="", flush=True)
        async for event in agent.astream(user_input):
            if isinstance(event, TextDelta):
                print(event.text, end="", flush=True)
        print()

asyncio.run(chat())
```

## Stopping a Stream Early

Leave the loop whenever you like. The run ends there and the next run starts clean, with its own
time limit, trace and `@idempotent` results:

```python
async for event in agent.astream("Write a long story"):
    if user_pressed_stop():
        break
```

After `break`, Python closes the stream a moment later. To close it before your next line runs,
use `aclosing`:

```python
from contextlib import aclosing

async with aclosing(agent.astream("Write a long story")) as events:
    async for event in events:
        if user_pressed_stop():
            break
```

The stopped run keeps its own trace and is not marked as failed. Its last model call shows no
tokens, because providers report them at the end of the reply.

The code inside your loop is yours, not part of the run. A span you open there is its own trace. To
keep your spans and the agent's together, open one around the whole stream:

```python
from fastaiagent.trace import trace_context

with trace_context("chat-request"):
    async for event in agent.astream("Hello"):
        with trace_context("send-to-browser"):
            await send(event)
```

!!! note "Before 1.115.0 a stopped stream affected the next run"
    After `break`, the next run in the same task counted as part of the stopped one: its
    `timeout_seconds` was ignored, an `@idempotent` tool could return the stopped run's result
    without running, and both runs shared one trace. The stopped run was marked as failed. This
    applied to `Agent`, `Swarm` and `Supervisor`. Spans opened inside the loop also joined the
    agent's trace; use the pattern above if you relied on that.

## Error Handling

Streaming errors are raised as exceptions, same as non-streaming:

```python
from fastaiagent import (
    LLMProviderError,        # LLM API error (auth, rate limit, etc.)
    MaxIterationsError,      # Tool loop exceeded max_iterations
    GuardrailBlockedError,   # Guardrail rejected input/output
    LLMError,                # Streaming not supported for provider
)

try:
    async for event in agent.astream("Do something"):
        if isinstance(event, TextDelta):
            print(event.text, end="")
except GuardrailBlockedError as e:
    print(f"\nBlocked by guardrail: {e}")
except MaxIterationsError:
    print("\nAgent hit iteration limit")
except LLMProviderError as e:
    print(f"\nLLM error: {e}")
```

> **Note:** Input guardrails raise `GuardrailBlockedError` before any streaming begins. Output guardrails raise after streaming completes. In both cases, your `except` block handles it normally.

A provider can also fail after the reply has started, when it is overloaded for example. The loop
then raises `LLMProviderError` although you already received some text, so mark that text as
unfinished or remove it. Nothing is saved to memory, and a tool call that was cut off does not run.
(*Since 1.115.0*; before, the run ended normally with half an answer.) The same error is raised when
the server sends no stream at all, only an error or something else that is no answer.

`max_retries` and `fallbacks` start another try only while nothing of the reply has arrived. After
that the error is raised, so you never receive the same text twice.

A reply that `max_tokens` cuts off in the middle of a tool call also raises, as in `run()`: an
`LLMError` that says to [raise the limit](../agents/index.md#agent-configuration)
(*since 1.115.0*). You receive its `ToolCallStart` and no `ToolCallEnd`.

A failed stream is traced as a failure: its `llm.*` span ends with status ERROR
and an `exception` event, the same as a failed `complete()` (*since 1.89.0*;
before, it ended UNSET). Breaking out of the loop early, or cancelling the task,
is not a failure and leaves no ERROR.

## Platform Compatibility

The SDK's `StreamEvent` types (`TextDelta`, `ToolCallStart`, `ToolCallEnd`, `Usage`, `StreamDone`) align with the FastAIAgent Platform's streaming protocol. The same event types work in both local SDK streaming and platform streaming, making it straightforward to build clients that work with both.

## Middleware, Durability, and HITL Parity (1.5.0+)

As of 1.5.0, `Agent.astream()` is at full feature parity with `Agent.run()` / `arun()`:

- **Middleware hooks fire during streaming.** Every hook — `before_model`, `after_model` and `wrap_tool`, and since 1.91.0 `before_run`, `wrap_model`, `after_run` and `on_error` — is invoked at the same logical point it is during a non-streaming run, and `on_stream_event` (streaming only, 1.91.0) can rewrite or drop events. `wrap_model` still lets the model's deltas through as they arrive. A configured `ToolBudget`, `TrimLongMessages`, or custom `AgentMiddleware` works identically for both modes. See [Middleware](../agents/middleware.md).
- **Checkpoints are written during streaming.** When the agent has a `Checkpointer` configured, turn-boundary and pre-tool checkpoints are persisted as the loop runs — so a process crash mid-stream can resume from the last checkpoint with `agent.aresume(...)`.
- **`InterruptSignal` works inside streamed tool calls.** Calling `interrupt(...)` from within a tool that runs during `astream()` pauses and checkpoints the run identically to `arun()`, and the execution resumes via the standard `aresume` flow. Since 1.77.0 the stream says so with a final `Paused` event; before, a private exception escaped the generator at that point (a managed approval policy's pause did the same).

Before 1.5.0, all three were silently bypassed during streaming — middleware was ignored, no checkpoints were written, and `interrupt()` raised an unhandled exception. If you upgrade and your existing streaming code starts seeing middleware applied for the first time, that is the intended behavior.

---

## Next Steps

- [Agents](../agents/index.md) — Agent construction, tools, guardrails, and configuration
- [Tools](../tools/index.md) — Deep dive into FunctionTool, RESTTool, and MCPTool
- [Tracing](../tracing/index.md) — Trace streaming executions with OTel spans
- [Guardrails](../guardrails/index.md) — Input/output validation during streaming
- [Replay](../replay/index.md) — Debug streaming executions with fork-and-rerun
