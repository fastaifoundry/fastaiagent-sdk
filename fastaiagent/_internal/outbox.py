"""What the trace, approval and eval queues share when they send (1.115.0).

:func:`send_all` is how ``disconnect()`` empties a queue. The rest is for approvals and
evals, and makes a bad item hold back only itself.

Both queues send their oldest rows as one batch and take them off the queue after a 2xx.
A batch that failed because of one row stayed whole at the front, so every later row
waited behind it, across restarts, until the 30-day bound.

Nothing is given up here: an item the plane cannot store stays queued and only stops
being in the way of the others. Traces and checkpoints have their own versions
(``PlatformSpanExporter._send``, ``platform_replica._isolate_refused_batch``), which
split in halves because their batches are large and which set a refused row aside.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, NamedTuple, Protocol

#: Stop after this many items failed on their own and none was accepted.
_MAX_FAILED_ALONE = 20

#: Items a warning has named in this process. They are tried again on every drain.
_named: set[str] = set()


class Answer(NamedTuple):
    """What the plane said to one request."""

    code: int | None  #: ``None`` when it could not be reached.
    body: dict[str, Any] = {}  #: The JSON of a 2xx.

    @property
    def ok(self) -> bool:
        return self.code is not None and 200 <= self.code < 300

    @property
    def may_be_an_item(self) -> bool:
        """Whether one item of the batch can be the reason. A 5xx can: the plane answers
        500 to a value its database will not take. Every other 4xx is about the
        connection (a bad key, no permission, a rate limit) and holds for any item."""
        return self.code is not None and (self.code in (400, 413, 422) or self.code >= 500)


class Exporter(Protocol):
    _DRAIN_LIMIT: int  #: The most items one export sends.
    _MAX_UNSYNCED: int  #: The most items that wait.

    def export(self, spans: Any) -> Any: ...

    def waiting(self) -> set[str]:
        """The ids the next :meth:`export` would send."""


def send_all(exporter: Exporter, tried: set[str] | None = None) -> None:
    """Export until nothing waits, or until all that waits has just been tried: the plane
    is down, or will not take it. ``tried`` is what an export just before this one sent.

    One export sends one batch, and a flush of the span processor starts none unless a
    span was recorded since the last try. So after an outage ``disconnect()`` sent nothing.

    Threads that go on recording cannot keep it here: it ends after as many batches as a
    full queue needs.
    """
    tried = tried or set()
    for _ in range(exporter._MAX_UNSYNCED // exporter._DRAIN_LIMIT + 1):
        waiting = exporter.waiting()
        if waiting <= tried:
            return
        tried = waiting
        exporter.export([])


class Post(Protocol):
    def __call__(self, items: list[dict[str, Any]], attempts: int | None = None) -> Answer: ...


def send_batch(
    post: Post,
    items: list[dict[str, Any]],
    accepted: Callable[[list[dict[str, Any]], dict[str, Any]], None],
) -> list[tuple[dict[str, Any], int]]:
    """Send ``items``, one by one if they fail together. ``accepted`` is called with the
    items of each request the plane took. Returns the items it could not store, with the
    status it answered.

    After a 5xx an empty batch is sent first. It needs the same key, permission and
    database, so when that fails too the plane is down and no item is to blame. The order
    is kept: the plane matches approvals to their pauses by it.
    """
    answer = post(items)
    if answer.ok:
        accepted(items, answer.body)
        return []
    if not answer.may_be_an_item:
        return []
    if (answer.code or 0) >= 500 and not post([], attempts=1).ok:
        return []
    if len(items) == 1:
        return [(items[0], answer.code or 0)]

    failed: list[tuple[dict[str, Any], int]] = []
    any_accepted = False
    for item in items:
        one = post([item], attempts=1)
        if one.ok:
            any_accepted = True
            accepted([item], one.body)
        elif one.may_be_an_item:
            failed.append((item, one.code or 0))
            if not any_accepted and len(failed) >= _MAX_FAILED_ALONE:
                break
        else:
            break  # the connection went away, or the plane is limiting us
    return failed


def not_named_yet(ids: list[str]) -> set[str]:
    """The ``ids`` no warning has named in this process. They count as named from now on."""
    new = set(ids) - _named
    _named.update(new)
    return new


def warn_not_stored(
    logger: logging.Logger, what: str, failed: list[tuple[str, str, int]], days: int
) -> None:
    """Name each item the plane could not store, once per process. ``failed`` holds
    ``(id, label, status)``. The plane's reply is left out: it can quote the content."""
    ids = not_named_yet([item_id for item_id, _, _ in failed])
    new = [f for f in failed if f[0] in ids]
    if not new:
        return
    listed = ", ".join(f"{label} (HTTP {code})" for _, label, code in new[:5])
    more = f" and {len(new) - 5} more" if len(new) > 5 else ""
    logger.warning(
        "The plane could not store %d %s: %s%s. The others are not held back. What failed "
        "stays in local.db and is tried again for up to %d days.",
        len(new),
        what,
        listed,
        more,
        days,
    )
