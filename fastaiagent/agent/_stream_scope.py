"""Keeps a streamed run out of its consumer's context (1.115.0).

An async generator runs in the context of whoever iterates it, and it is
suspended at every ``yield``. A value it sets and holds across a ``yield`` is
therefore in force while the *consumer's* code runs, and it stays in force when
the consumer stops reading: Python closes an abandoned generator later, from
another context, where the value cannot be reset.

``astream()`` held its root span, run identity, ``@idempotent`` store and
``RunContext`` that way. After ``break``, the next run in the same task took
itself for a sub-agent of the stopped one: its time limit was not enforced, its
spans joined the stopped run's trace, it wrote no run-end checkpoint, and an
``@idempotent`` charge was answered from the stopped run's results.

So a streamed run puts these in force only while it works on its next event.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from typing import Any

from fastaiagent.agent.context import _active_run_context
from fastaiagent.chain.idempotent import _cache_execution_id, _current_checkpointer
from fastaiagent.chain.interrupt import _agent_path, _execution_id
from fastaiagent.llm.stream import StreamEvent

#: What a run sets for the code it calls. Each has a default, so ``get`` is safe.
_RUN_VARS: tuple[ContextVar[Any], ...] = (
    _execution_id,
    _agent_path,
    _current_checkpointer,
    _cache_execution_id,
    _active_run_context,
)


class StreamScope:
    """One streamed run's span and context values, in force only inside :meth:`step`.

    What the run sets during one step is there again in its next one, and the
    consumer's own values are back in between. The run may just ``set`` a
    variable: ending the step is what undoes it, so no reset token outlives the
    step that made it.
    """

    def __init__(self, span: Any = None) -> None:
        self._span = span
        self._held: dict[ContextVar[Any], Any] = {}

    @contextmanager
    def step(self) -> Iterator[None]:
        from opentelemetry.trace import use_span

        tokens = [(var, var.set(self._held.get(var, var.get()))) for var in _RUN_VARS]
        try:
            if self._span is None:
                yield
            else:
                # Only makes the span current; ``open_root_span`` ends it.
                with use_span(self._span, record_exception=False, set_status_on_exception=False):
                    yield
        finally:
            for var, token in reversed(tokens):
                self._held[var] = var.get()
                var.reset(token)


async def scoped(
    stream: AsyncGenerator[StreamEvent, None], span: Any
) -> AsyncGenerator[StreamEvent, None]:
    """``stream``'s events, with ``span`` current only while it works on the next one."""
    scope = StreamScope(span)
    try:
        while True:
            try:
                with scope.step():
                    event = await stream.__anext__()
            except StopAsyncIteration:
                return
            yield event
    finally:
        with scope.step():
            await stream.aclose()


def open_root_span(name: str, *, current: bool = True) -> AbstractContextManager[Any]:
    """A run's root span, ended (and marked ERROR on an exception) by ``with``.

    ``current=False`` is for a streamed run: the span is not put in the caller's
    context, and :class:`StreamScope` makes it current for each step.
    """
    from fastaiagent.trace.otel import get_tracer

    tracer = get_tracer()
    span: AbstractContextManager[Any] = (
        tracer.start_as_current_span(name) if current else _held(tracer.start_span(name))
    )
    return span


@contextmanager
def _held(span: Any) -> Iterator[Any]:
    from fastaiagent.trace.span import mark_span_error

    try:
        yield span
    except Exception as exc:  # not GeneratorExit: stopping early is not a failure
        mark_span_error(span, exc)
        raise
    finally:
        span.end()
