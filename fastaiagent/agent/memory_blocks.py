"""Memory blocks — composable long-term memory primitives.

A ``MemoryBlock`` observes every message passing through an agent
(``on_message``) and renders fragments back into the next prompt
(``render``). Compose any number of blocks with
:class:`fastaiagent.agent.memory.ComposableMemory` to augment an agent's
sliding-window history with persistent facts, summaries, and semantic
recall over past conversations.

Block types that ship:

- :class:`StaticBlock`          — a fixed system-level fact, injected every turn
- :class:`FewShotBlock`         — few-shot input/output exemplars (optimize's KB lever)
- :class:`SummaryBlock`         — rolling LLM-generated summary of older turns
- :class:`VectorBlock`          — semantic recall over past messages via a VectorStore
- :class:`FactExtractionBlock`  — structured-output LLM extracts facts from each turn

Write your own by subclassing :class:`MemoryBlock` and implementing
``on_message`` and ``render``.

Future work: async parallel methods (``aon_message`` / ``arender``) are
not shipped in 0.4.0 — see the note in
:mod:`fastaiagent.kb.protocols` for the broader async roadmap.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
import warnings
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Union

from fastaiagent._internal.serialization import whole_text

# A scope_id is either a fixed string or a resolver called per-run with the
# active RunContext (e.g. ``lambda ctx: ctx.state.user_id``) — the latter lets
# one agent serve many users safely (unresolved → "" → no personal facts).
ScopeId = Union[str, Callable[[Any], str]]

from fastaiagent.llm.message import Message, MessageRole, SystemMessage

if TYPE_CHECKING:
    from fastaiagent.kb.chunking import Chunk
    from fastaiagent.kb.embedding import Embedder
    from fastaiagent.kb.protocols import VectorStore
    from fastaiagent.llm.client import LLMClient

_log = logging.getLogger(__name__)


class MemoryIsolationError(RuntimeError):
    """Raised by :meth:`MemoryBlock.isolated_copy` for blocks that can't be
    isolated per candidate — currently :class:`VectorBlock`, which upserts to an
    external ``VectorStore`` during a run, so sharing the handle would bleed one
    candidate's turns into another's retrieval. Callers (e.g.
    ``fastaiagent.optimize``) catch this to refuse, or opt in to sharing.
    """


__all__ = [
    "BlockRenderReport",
    "BlockWriteReport",
    "FactExtractionBlock",
    "FewShotBlock",
    "MemoryBlock",
    "MemoryIsolationError",
    "PersistentFactBlock",
    "PlaneFactBlock",
    "SharedMemoryContext",
    "StaticBlock",
    "SummaryBlock",
    "VectorBlock",
]

# Bounded length for recalled-content snippets captured in trace spans. Mirrors
# the KB span's "reference, not full content" discipline — memory has no backing
# store to rehydrate from, so we keep a short, payload-gated, maskable preview.
_SNIPPET_MAX_CHARS = 200


def _snippet(text: str) -> str:
    """Return a length-capped single-line preview of ``text`` for tracing."""
    flat = " ".join((text or "").split())
    return flat[:_SNIPPET_MAX_CHARS]


def _strip_role_tag(text: str) -> str:
    """Drop a leading ``[role] `` tag VectorBlock stamps on stored messages."""
    return re.sub(r"^\[[^\]]*\]\s*", "", text or "")


def _norm_for_dedupe(text: str) -> str:
    """Lowercase + collapse whitespace so upstream-dedupe matching is stable."""
    return " ".join((text or "").lower().split())


# Facts ``FactExtractionBlock`` keeps from one message (its prompt asks for this
# many at most).
_MAX_FACTS_PER_MESSAGE = 10


def _unique_facts(facts: list[str]) -> tuple[list[str], int]:
    """Drop repeated facts, keeping the first copy of each; return the rest and
    how many were dropped. Case and whitespace don't make a fact different."""
    seen: set[str] = set()
    kept: list[str] = []
    for fact in facts:
        key = _norm_for_dedupe(fact)
        if key not in seen:
            seen.add(key)
            kept.append(fact)
    return kept, len(facts) - len(kept)


# ids of resolvers that have already logged a failure — one warning each, not
# one per turn.
_warned_resolvers: set[int] = set()


def _resolve_dynamic_id(resolver: Callable[[Any], Any]) -> str:
    """Call a per-run id resolver with the active :class:`RunContext`.

    Returns ``""`` — *unresolved* — when there is no active context, when the
    resolver returns ``None`` or ``""``, or when it raises. A ``None`` return is
    unresolved rather than the literal id ``"None"``, which every such caller
    would otherwise share. A raising resolver (e.g. ``ctx.state.user_id`` on a
    dict state) logs one warning per resolver, so the misconfiguration is
    visible without flooding the log.
    """
    from fastaiagent.agent.context import get_active_run_context

    ctx = get_active_run_context()
    if ctx is None:
        return ""
    try:
        value = resolver(ctx)
    except Exception:
        if id(resolver) not in _warned_resolvers:
            _warned_resolvers.add(id(resolver))
            _log.warning(
                "user_id resolver raised; treating this run as unresolved (no "
                "personal memory). Check that it matches your RunContext state — "
                "a dict state needs ctx.state['user_id'], not ctx.state.user_id.",
                exc_info=True,
            )
        return ""
    return "" if value is None else str(value)


def _resolve_scope_id(scope_id: ScopeId) -> str:
    """Resolve a static or callable ``scope_id`` to a string for this run.

    A callable is resolved per run (see :func:`_resolve_dynamic_id`); ``""``
    means unresolved, which the store treats as the safe default (no personal
    facts), so nothing leaks outside a run.
    """
    if callable(scope_id):
        return _resolve_dynamic_id(scope_id)
    return scope_id or ""


@dataclass
class BlockRenderReport:
    """What a block contributed to a single ``render()`` — captured for tracing.

    Blocks populate this during ``render()`` and expose it via
    :meth:`MemoryBlock.last_render_report`. The tracing layer reads it without
    reflecting on a block's private state. All content fields are bounded
    snippets, gated + masked downstream.
    """

    block_name: str
    block_type: str
    rendered_count: int = 0
    # VectorBlock-only: per-item final scores, rank order (highest first).
    scores: list[float] | None = None
    # Bounded, length-capped previews of the recalled/injected items.
    snippets: list[str] | None = None
    # Number of items dropped because an upstream block already surfaced them
    # (VectorBlock with ``dedupe_against_upstream=True``). ``None`` = not applicable.
    deduped_count: int | None = None


@dataclass
class BlockWriteReport:
    """What a block did on a single ``on_message()`` — captured for tracing."""

    block_name: str
    block_type: str
    action: str = "noop"  # "stored" | "summarized" | "extracted_facts" | "embedded" | "noop"
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class SharedMemoryContext:
    """One-directional pipe passed to :meth:`MemoryBlock.render_with_context`.

    ``ComposableMemory`` renders blocks in declaration order and, before each
    block, hands it what the *earlier* blocks already produced this turn — so a
    later block can avoid repeating content or condition on it. Only block
    output flows through here; the raw primary window is appended afterwards and
    is not shared.
    """

    query: str
    # (block_name, rendered messages) in render order, populated as we go.
    rendered: list[tuple[str, list[Message]]] = field(default_factory=list)

    def upstream_messages(self) -> list[Message]:
        """All messages produced by earlier blocks this turn, in order."""
        out: list[Message] = []
        for _name, msgs in self.rendered:
            out.extend(msgs)
        return out

    def upstream_text(self) -> str:
        """Concatenated text content of all earlier blocks' output."""
        return "\n".join(m.content or "" for m in self.upstream_messages())

    def by_block(self, name: str) -> list[Message]:
        """Messages produced by a specific earlier block (by ``name``)."""
        out: list[Message] = []
        for n, msgs in self.rendered:
            if n == name:
                out.extend(msgs)
        return out


class MemoryBlock(ABC):
    """Base class for pluggable memory blocks.

    Subclass and implement :meth:`on_message` and :meth:`render`. Persistence
    (``save`` / ``load``) is optional — default is a no-op so stateless blocks
    like :class:`StaticBlock` require no boilerplate.

    Blocks must be tolerant of partial state: a ``render`` call before any
    ``on_message`` call must not raise, just return an empty list.
    """

    name: str = ""

    @abstractmethod
    def on_message(self, message: Message) -> None:
        """Called for every message added to memory (user, assistant, tool)."""

    @abstractmethod
    def render(self, query: str) -> list[Message]:
        """Return message fragments to prepend to the next LLM prompt.

        ``query`` is the current user input, useful for query-conditioned
        blocks (e.g. :class:`VectorBlock`).
        """

    def render_with_context(
        self, query: str, shared: SharedMemoryContext
    ) -> list[Message]:
        """Render, optionally reading what earlier blocks produced this turn.

        ``ComposableMemory`` calls this (not :meth:`render`) and passes a
        :class:`SharedMemoryContext` holding the output of blocks that ran
        earlier in the same read pass. The default **ignores** ``shared`` and
        delegates to :meth:`render`, so existing and third-party blocks need no
        changes. Override to condition on / dedupe against upstream output.
        """
        return self.render(query)

    def isolated_copy(self) -> MemoryBlock:
        """Return a copy safe to use in a single isolated evaluation.

        Used by ``fastaiagent.optimize`` to give every candidate its own memory
        so one candidate's turns never bleed into another's. The contract is
        **share the external handle, reset in-process state**: a block holding an
        ``llm`` / store handle passes it through (deepcopy would duplicate live
        handles) but starts with empty per-conversation state.

        This concrete default **warns and shares ``self``** so existing and
        third-party subclasses keep working without edits — but stateful blocks
        should override it (the shipped blocks do). A block that writes to an
        *external* store during a run should raise :class:`MemoryIsolationError`
        instead (see :class:`VectorBlock`).
        """
        warnings.warn(
            f"{type(self).__name__} has no isolated_copy() override; it is shared "
            "across candidate evaluations, which may bleed state. Override "
            "isolated_copy() to share external handles but reset in-process state.",
            stacklevel=2,
        )
        return self

    def save(self, path: Path) -> None:
        """Persist block state. Default: no-op."""

    def load(self, path: Path) -> None:
        """Load block state. Default: no-op."""

    def last_render_report(self) -> BlockRenderReport | None:
        """Describe what the most recent :meth:`render` contributed, for tracing.

        Optional. The default returns ``None`` so custom/third-party blocks need
        no changes and the tracing layer never reflects on private state. Shipped
        blocks override this to surface counts, scores, and bounded snippets.
        """
        return None

    def last_write_report(self) -> BlockWriteReport | None:
        """Describe what the most recent :meth:`on_message` did, for tracing.

        Optional — defaults to ``None`` (see :meth:`last_render_report`).
        """
        return None


# ---------------------------------------------------------------------------
# StaticBlock
# ---------------------------------------------------------------------------


class StaticBlock(MemoryBlock):
    """A fixed system-level fact injected on every turn.

    Example::

        StaticBlock("The user's name is Upendra. They prefer terse answers.")
    """

    def __init__(self, text: str, name: str = "static"):
        self.text = text
        self.name = name

    def on_message(self, message: Message) -> None:
        return

    def render(self, query: str) -> list[Message]:
        if not self.text:
            return []
        return [SystemMessage(self.text)]

    def isolated_copy(self) -> MemoryBlock:
        # Stateless — a fresh instance with the same text is fully isolated.
        return StaticBlock(self.text, self.name)

    def last_render_report(self) -> BlockRenderReport | None:
        if not self.text:
            return BlockRenderReport(self.name, type(self).__name__, rendered_count=0)
        return BlockRenderReport(
            self.name, type(self).__name__, rendered_count=1, snippets=[_snippet(self.text)]
        )

    def last_write_report(self) -> BlockWriteReport | None:
        return BlockWriteReport(self.name, type(self).__name__, action="noop")


# ---------------------------------------------------------------------------
# FewShotBlock
# ---------------------------------------------------------------------------


class FewShotBlock(MemoryBlock):
    """Inject few-shot input/output exemplars as a single SystemMessage.

    Mirrors :class:`StaticBlock` (read-only, stateless) but renders a list of
    ``{"input", "output"}`` demos as worked examples ahead of the conversation —
    a shape :class:`PersistentFactBlock` (bullet-list of facts) can't express.
    Produced by ``fastaiagent.optimize``'s few-shot lever (``bootstrap_demos``).

    Example::

        FewShotBlock([{"input": "Capital of France?", "output": "Paris"}])
    """

    def __init__(
        self,
        demos: list[dict[str, Any]],
        name: str = "fewshot",
        header: str = "Here are examples of good responses:",
    ):
        self.demos = list(demos)
        self.name = name
        self.header = header

    def on_message(self, message: Message) -> None:
        return

    def render(self, query: str) -> list[Message]:
        if not self.demos:
            return []
        body = "\n\n".join(
            f"Input: {d.get('input', '')}\nResponse: {d.get('output', '')}" for d in self.demos
        )
        return [SystemMessage(f"{self.header}\n\n{body}")]

    def isolated_copy(self) -> MemoryBlock:
        # Read-only demos — a fresh instance is fully isolated.
        return FewShotBlock(self.demos, name=self.name, header=self.header)

    def last_render_report(self) -> BlockRenderReport | None:
        if not self.demos:
            return BlockRenderReport(self.name, type(self).__name__, rendered_count=0)
        return BlockRenderReport(
            self.name,
            type(self).__name__,
            rendered_count=len(self.demos),
            snippets=[
                _snippet(f"{d.get('input', '')} -> {d.get('output', '')}") for d in self.demos
            ],
        )

    def last_write_report(self) -> BlockWriteReport | None:
        return BlockWriteReport(self.name, type(self).__name__, action="noop")


# ---------------------------------------------------------------------------
# SummaryBlock
# ---------------------------------------------------------------------------


class SummaryBlock(MemoryBlock):
    """Maintain a rolling summary of older turns using an LLM to compress.

    Every ``summarize_every`` messages, takes everything older than
    ``keep_last`` messages and asks the LLM for a concise one-paragraph
    summary. The running summary is injected as a single SystemMessage on
    every :meth:`render`.

    Args:
        llm: The :class:`fastaiagent.llm.client.LLMClient` to use for summarization.
        keep_last: Number of recent messages *not* to summarize.
        summarize_every: Refresh the summary every N messages seen.
        max_chars: Summary length limit: the LLM is asked to stay under it, and a
            longer summary is cut there.
    """

    name = "summary"

    def __init__(
        self,
        llm: LLMClient,
        keep_last: int = 10,
        summarize_every: int = 5,
        max_chars: int = 800,
    ):
        if keep_last < 1:
            raise ValueError("keep_last must be >= 1")
        if summarize_every < 1:
            raise ValueError("summarize_every must be >= 1")
        self.llm = llm
        self.keep_last = keep_last
        self.summarize_every = summarize_every
        self.max_chars = max_chars
        self._messages_seen: int = 0
        self._summary: str = ""
        self._archive: list[Message] = []
        self._last_write: BlockWriteReport | None = None

    def isolated_copy(self) -> MemoryBlock:
        # Share the llm handle; reset in-process summary state per candidate.
        return SummaryBlock(
            llm=self.llm,
            keep_last=self.keep_last,
            summarize_every=self.summarize_every,
            max_chars=self.max_chars,
        )

    def on_message(self, message: Message) -> None:
        self._archive.append(message)
        self._messages_seen += 1
        self._last_write = BlockWriteReport(self.name, type(self).__name__, action="stored")
        # Refresh summary when we cross a threshold AND there is something
        # older than keep_last to summarize.
        if self._messages_seen < self.summarize_every:
            return
        if self._messages_seen % self.summarize_every != 0:
            return
        if len(self._archive) <= self.keep_last:
            return
        self._refresh_summary()
        self._last_write = BlockWriteReport(
            self.name,
            type(self).__name__,
            action="summarized",
            detail={"summary_triggered": True, "summary_chars": len(self._summary)},
        )

    def last_write_report(self) -> BlockWriteReport | None:
        return self._last_write

    def last_render_report(self) -> BlockRenderReport | None:
        if not self._summary:
            return BlockRenderReport(self.name, type(self).__name__, rendered_count=0)
        return BlockRenderReport(
            self.name,
            type(self).__name__,
            rendered_count=1,
            snippets=[_snippet(self._summary)],
        )

    def _refresh_summary(self) -> None:
        to_summarize = self._archive[: -self.keep_last]
        transcript = "\n".join(
            f"{m.role.value}: {m.content or ''}" for m in to_summarize if m.content
        )
        if not transcript.strip():
            return

        prev = f"\n\nPrevious summary:\n{self._summary}" if self._summary else ""
        prompt = (
            "You are maintaining a running conversation summary. Write a single "
            f"concise paragraph (<= {self.max_chars} chars) that captures the key "
            "facts, decisions, user preferences, and unresolved items from the "
            f"transcript below.{prev}\n\nTranscript:\n{transcript}\n\nSummary:"
        )
        try:
            from fastaiagent.llm.message import UserMessage

            response = self.llm.complete([UserMessage(prompt)])
            if response.content:
                self._summary = response.content.strip()[: self.max_chars]
        except Exception as err:
            _log.warning("SummaryBlock failed to refresh: %s", err)

    def render(self, query: str) -> list[Message]:
        if not self._summary:
            return []
        return [SystemMessage(f"Conversation summary so far: {self._summary}")]

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "summary": self._summary,
            "messages_seen": self._messages_seen,
        }
        path.write_text(json.dumps(payload))

    def load(self, path: Path) -> None:
        if not path.exists():
            return
        payload = json.loads(path.read_text())
        self._summary = payload.get("summary", "")
        self._messages_seen = payload.get("messages_seen", 0)


# ---------------------------------------------------------------------------
# VectorBlock
# ---------------------------------------------------------------------------

# A VectorBlock searches ``top_k * _OVERFETCH_FACTOR`` hits before filtering by
# namespace, and a store that can't report its size is never searched past
# ``top_k * _MAX_FETCH_FACTOR``.
_OVERFETCH_FACTOR = 4
_MAX_FETCH_FACTOR = 256


def _half_life_decay(age_seconds: float, half_life_seconds: float) -> float:
    """1.0 now, 0.5 after one half-life, 0.25 after two."""
    return float(0.5 ** (age_seconds / half_life_seconds))


def _store_count(store: Any) -> int | None:
    """The store's chunk count, or ``None`` if it can't say."""
    fn = getattr(store, "count", None)
    if not callable(fn):
        return None
    try:
        return int(fn())
    except Exception:
        return None


class VectorBlock(MemoryBlock):
    """Semantic recall over past messages via a :class:`VectorStore`.

    Every incoming message with text content is embedded and stored. On
    :meth:`render`, the query is embedded and the top-``top_k`` past
    messages are returned as SystemMessage fragments.

    By default retrieval is ranked by cosine similarity alone. Long-running
    agents often want recent or important messages to outrank stale
    high-similarity messages — set ``recency_weight`` and/or
    ``importance_weight`` to enable the weighted-sum scorer:

        final_score = (1 - recency_weight - importance_weight) * cos_sim
                    + recency_weight    * 0.5 ** (age_seconds / half_life)
                    + importance_weight * importance

    The ``importance`` field is read from each chunk's metadata
    (``metadata['importance']``); messages without it default to ``1.0``.
    The two weights default to ``0.0`` so existing callers see no change.

    Args:
        store: Any object implementing the
            :class:`fastaiagent.kb.protocols.VectorStore` protocol.
        embedder: Any :class:`fastaiagent.kb.embedding.Embedder`. If ``None``,
            the default auto-selected embedder is used.
        top_k: Number of past messages to recall per turn.
        namespace: Metadata tag stamped on each chunk. Blocks sharing one
            store recall only their own namespace's chunks; untagged chunks
            are visible to the ``"default"`` namespace only.
        min_content_chars: Messages shorter than this are not indexed
            (skip trivial "ok" / "yes" messages).
        recency_weight: Boost for recent chunks, in ``[0.0, 1.0]``. Default
            ``0.0`` (similarity-only — historical behaviour).
        importance_weight: Boost for high-importance chunks, in ``[0.0, 1.0]``.
            Default ``0.0``.
        recency_half_life_seconds: Time after which a chunk's recency
            contribution halves. Default ``3600`` (one hour). Lower values
            decay faster.
        dedupe_against_upstream: When ``True`` and this block runs inside a
            :class:`ComposableMemory` after other blocks, drop any recalled
            message whose content is already present in an earlier block's
            output this turn (via :class:`SharedMemoryContext`). Saves prompt
            tokens by not re-recalling what a ``StaticBlock`` / fact block
            already injected. Default ``False`` (no change).
    """

    name = "vector"

    def __init__(
        self,
        store: VectorStore,
        embedder: Embedder | None = None,
        top_k: int = 5,
        namespace: str = "default",
        min_content_chars: int = 10,
        recency_weight: float = 0.0,
        importance_weight: float = 0.0,
        recency_half_life_seconds: float = 3600.0,
        dedupe_against_upstream: bool = False,
    ):
        from fastaiagent.kb.embedding import get_default_embedder

        if recency_weight < 0.0 or importance_weight < 0.0:
            raise ValueError("recency_weight and importance_weight must be >= 0")
        if recency_weight + importance_weight > 1.0:
            raise ValueError(
                "recency_weight + importance_weight must not exceed 1.0; "
                f"got {recency_weight + importance_weight:.3f}"
            )
        if recency_half_life_seconds <= 0.0:
            raise ValueError("recency_half_life_seconds must be > 0")

        self.store = store
        self.embedder: Embedder = embedder or get_default_embedder()
        self.top_k = top_k
        self.namespace = namespace
        self.min_content_chars = min_content_chars
        self.recency_weight = recency_weight
        self.importance_weight = importance_weight
        self.recency_half_life_seconds = recency_half_life_seconds
        self.dedupe_against_upstream = dedupe_against_upstream
        self._last_render: BlockRenderReport | None = None
        self._last_write: BlockWriteReport | None = None

    def isolated_copy(self) -> MemoryBlock:
        # VectorBlock upserts to its external store in on_message, so neither
        # sharing the handle (candidates bleed) nor deep-copying the store
        # (cost / un-clonable remote stores) is safe. Refuse — the optimize
        # layer turns this into a clear error or an explicit opt-in.
        raise MemoryIsolationError(
            "VectorBlock writes to an external VectorStore during a run, so it "
            "can't be isolated per candidate. Remove it to optimize, or pass "
            "allow_writable_memory=True to share the store (accepting that "
            "candidate runs write to it)."
        )

    def _make_chunk(self, message: Message) -> Chunk | None:
        from fastaiagent.kb.chunking import Chunk

        content = whole_text(message.content or "").strip()
        if len(content) < self.min_content_chars:
            return None
        text = f"[{message.role.value}] {content}"
        # Stamp ``created_at`` (and optional ``importance`` if the message
        # carries one) so the recency/importance scorer has signal to work
        # with on retrieval. Existing chunks without these keys keep
        # working — ``_score_hits`` falls back to neutral defaults.
        metadata: dict[str, Any] = {
            "namespace": self.namespace,
            "role": message.role.value,
            "created_at": time.time(),
        }
        msg_importance = getattr(message, "importance", None)
        if isinstance(msg_importance, (int, float)):
            metadata["importance"] = float(msg_importance)
        return Chunk(
            id=str(uuid.uuid4()),
            content=text,
            metadata=metadata,
            index=0,
            start_char=0,
            end_char=len(text),
        )

    def on_message(self, message: Message) -> None:
        chunk = self._make_chunk(message)
        if chunk is None:
            self._last_write = BlockWriteReport(self.name, type(self).__name__, action="noop")
            return
        try:
            embedding = self.embedder.embed([chunk.content])[0]
            self.store.add([chunk], [embedding])
            self._last_write = BlockWriteReport(
                self.name, type(self).__name__, action="embedded"
            )
        except Exception as err:
            _log.warning("VectorBlock failed to index message: %s", err)
            self._last_write = BlockWriteReport(self.name, type(self).__name__, action="noop")

    def _score_hits(self, hits: list[tuple[Chunk, float]]) -> list[tuple[Chunk, float]]:
        """Apply optional recency + importance weights on top of similarity.

        Returns ``(chunk, final_score)`` sorted by ``final_score`` descending.
        With both weights at zero this preserves the input order — keeping
        identical behaviour for callers who don't opt in.
        """
        if self.recency_weight == 0.0 and self.importance_weight == 0.0:
            return hits

        sim_w = max(0.0, 1.0 - self.recency_weight - self.importance_weight)
        now = time.time()
        scored: list[tuple[Chunk, float]] = []
        for chunk, similarity in hits:
            created_at = chunk.metadata.get("created_at")
            if isinstance(created_at, (int, float)):
                age = max(0.0, now - float(created_at))
                recency = _half_life_decay(age, self.recency_half_life_seconds)
            else:
                recency = 0.0  # unknown age — no boost
            importance_raw = chunk.metadata.get("importance", 1.0)
            try:
                importance = float(importance_raw)
            except (TypeError, ValueError):
                importance = 1.0
            final = (
                sim_w * float(similarity)
                + self.recency_weight * recency
                + self.importance_weight * importance
            )
            scored.append((chunk, final))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored

    def _in_namespace(self, chunk: Chunk) -> bool:
        ns = chunk.metadata.get("namespace")
        if ns is None:
            # Untagged chunks (a store shared with a KB, or pre-namespace data)
            # are read by the default namespace only — never by a scoped one.
            return self.namespace == "default"
        return bool(ns == self.namespace)

    def _search_own(self, embedding: list[float]) -> list[tuple[Chunk, float]]:
        """Search the store, keeping only this block's namespace.

        Other namespaces sharing the store must not be able to fill every slot,
        so the search over-fetches, and widens (up to the store's size) while a
        full page still leaves fewer than ``top_k`` of our own chunks.
        """
        total = _store_count(self.store)
        ceiling = total if total is not None else self.top_k * _MAX_FETCH_FACTOR
        fetch = min(self.top_k * _OVERFETCH_FACTOR, max(ceiling, self.top_k))
        while True:
            hits = list(self.store.search(embedding, fetch))
            own = [(c, s) for c, s in hits if self._in_namespace(c)]
            if len(own) >= self.top_k or len(hits) < fetch or fetch >= ceiling:
                return own
            fetch = min(fetch * 2, ceiling)

    def _retrieve(self, query: str) -> list[tuple[Chunk, float]]:
        """Embed the query, search this namespace, score, and cap at ``top_k``.

        Returns ``(chunk, final_score)`` pairs in rank order. Degrades to ``[]``
        on any embed/search error (the agent runs without recall).
        """
        if not query or not query.strip():
            return []
        try:
            embedding = self.embedder.embed([whole_text(query)])[0]
        except Exception as err:
            _log.warning("VectorBlock failed to embed query: %s", err)
            return []
        try:
            own = self._search_own(embedding)
        except Exception as err:
            _log.warning("VectorBlock search failed: %s", err)
            return []
        # Score after the namespace filter, so recency / importance weights
        # rank this namespace's own candidates, then cap at top_k.
        return self._score_hits(own)[: self.top_k]

    def _build(
        self, relevant: list[tuple[Chunk, float]], deduped_count: int | None = None
    ) -> list[Message]:
        """Turn scored chunks into a SystemMessage + record the render report."""
        self._last_render = BlockRenderReport(
            self.name,
            type(self).__name__,
            rendered_count=len(relevant),
            scores=[round(float(s), 6) for _, s in relevant] or None,
            snippets=[_snippet(c.content) for c, _ in relevant] or None,
            deduped_count=deduped_count,
        )
        if not relevant:
            return []
        body = "\n".join(f"- {c.content}" for c, _ in relevant)
        return [SystemMessage(f"Relevant prior exchanges:\n{body}")]

    def render(self, query: str) -> list[Message]:
        return self._build(self._retrieve(query))

    def render_with_context(
        self, query: str, shared: SharedMemoryContext
    ) -> list[Message]:
        relevant = self._retrieve(query)
        if not self.dedupe_against_upstream or not relevant:
            return self._build(relevant)
        upstream = _norm_for_dedupe(shared.upstream_text())
        kept: list[tuple[Chunk, float]] = []
        dropped = 0
        for chunk, score in relevant:
            needle = _norm_for_dedupe(_strip_role_tag(chunk.content))
            if needle and needle in upstream:
                dropped += 1
                continue
            kept.append((chunk, score))
        return self._build(kept, deduped_count=dropped)

    def last_render_report(self) -> BlockRenderReport | None:
        return self._last_render

    def last_write_report(self) -> BlockWriteReport | None:
        return self._last_write


# ---------------------------------------------------------------------------
# FactExtractionBlock
# ---------------------------------------------------------------------------


class FactExtractionBlock(MemoryBlock):
    """Use a structured-output LLM call to extract facts from each turn and
    persist them as a deduplicated list. Rendered as a bullet list.

    Only the ``roles`` you choose are inspected (user and assistant by default);
    tool messages are always skipped. Facts are short, self-contained
    statements about the user or world state.

    Args:
        llm: LLM client for fact extraction. Use a cheap fast model
            (e.g. ``gpt-4o-mini``, ``claude-haiku-4-5``).
        max_facts: Cap the running fact list; oldest facts drop when exceeded.
        extract_every: Run extraction every N inspected messages (1 = every one).
        roles: Which messages to extract from — ``"user"`` and/or
            ``"assistant"``. ``("user",)`` keeps the model's own claims from
            being recorded as facts about the user, and halves the LLM calls.
        inject: Render the extracted facts into the prompt. Set ``False`` when
            a :class:`PersistentFactBlock` already reads the same store, so each
            fact appears once.
        persist: When ``True``, newly extracted facts are also written to the
            durable ``learned_memory`` table during the run — so they survive
            across runs and can be read back by :class:`PersistentFactBlock`.
            Each persisted fact is stamped with the current trace id as
            ``source_trace_id`` (lineage). Default ``False`` (in-conversation
            only — today's behaviour, unchanged).
        scope: scope for persisted facts (``user`` / ``project`` / ``agent``).
        scope_id: identifier within the scope. **Required when ``persist=True``**
            — an empty scope_id write is ambiguous.
        project_id: project partition for persisted facts (default ``""``).
        confidence: confidence stamped on auto-persisted facts. Default ``0.6``
            (below curated ``1.0``) so machine-extracted facts sort below and
            are visibly distinguishable from human-approved ones.
        store: dependency injection for tests; defaults to a
            :class:`fastaiagent.learn.MemoryStore` against the configured local.db.
        max_persisted: With ``persist=True``, keep at most this many learned
            facts per subject in the store, deleting the oldest. Only learned
            facts (``source="learned"``, set with tracing on or off) count and
            are deleted; facts written directly are never touched. ``None`` = no
            cap.
    """

    name = "facts"

    def __init__(
        self,
        llm: LLMClient,
        max_facts: int = 200,
        extract_every: int = 1,
        persist: bool = False,
        scope: str = "agent",
        scope_id: ScopeId = "",
        project_id: str = "",
        confidence: float = 0.6,
        store: object | None = None,
        roles: tuple[str, ...] = ("user", "assistant"),
        inject: bool = True,
        max_persisted: int | None = None,
    ):
        if max_facts < 1:
            raise ValueError("max_facts must be >= 1")
        if extract_every < 1:
            raise ValueError("extract_every must be >= 1")
        if not roles or not set(roles) <= {"user", "assistant"}:
            raise ValueError(f"roles must be 'user' and/or 'assistant', got {roles!r}")
        if max_persisted is not None and max_persisted < 1:
            raise ValueError("max_persisted must be >= 1 (or None for no cap)")
        if persist:
            if scope not in ("user", "project", "agent"):
                raise ValueError(f"scope must be one of user|project|agent, got {scope!r}")
            # A fixed empty scope_id is a footgun; a callable resolver is allowed
            # (resolved per-run; an empty resolution just skips the write safely).
            if not callable(scope_id) and not scope_id:
                raise ValueError("scope_id is required when persist=True")
            if not 0.0 <= confidence <= 1.0:
                raise ValueError("confidence must be in 0.0..1.0")
        self.llm = llm
        self.max_facts = max_facts
        self.extract_every = extract_every
        self.persist = persist
        self.scope = scope
        self.scope_id = scope_id
        self.project_id = project_id
        self.confidence = confidence
        self.roles = tuple(roles)
        self._roles = {MessageRole(r) for r in roles}
        self.inject = inject
        self.max_persisted = max_persisted
        self._store = store  # may be None — lazy init in _persist_facts
        self._messages_seen = 0
        self._facts: list[str] = []
        self._last_write: BlockWriteReport | None = None

    def isolated_copy(self) -> MemoryBlock:
        # With persist on, this writes an external store during a run — like
        # VectorBlock, that can't be isolated per candidate without bleeding
        # writes across candidates. Refuse (optimize turns this into a clear
        # error or an explicit opt-in).
        if self.persist:
            raise MemoryIsolationError(
                "FactExtractionBlock(persist=True) writes to the learned_memory "
                "store during a run, so it can't be isolated per candidate. Set "
                "persist=False to optimize, or pass allow_writable_memory=True."
            )
        # Share the llm handle; reset extracted-facts state per candidate.
        return FactExtractionBlock(
            llm=self.llm,
            max_facts=self.max_facts,
            extract_every=self.extract_every,
            roles=self.roles,
            inject=self.inject,
        )

    def on_message(self, message: Message) -> None:
        self._last_write = BlockWriteReport(self.name, type(self).__name__, action="noop")
        if message.role not in self._roles:
            return
        content = (message.content or "").strip()
        if not content:
            return
        self._messages_seen += 1
        if self._messages_seen % self.extract_every != 0:
            return
        new_facts = self._extract(content)
        added_facts: list[str] = []
        for fact in new_facts:
            if fact and fact not in self._facts:
                self._facts.append(fact)
                added_facts.append(fact)
        # Enforce cap — drop the oldest facts first.
        if len(self._facts) > self.max_facts:
            self._facts = self._facts[-self.max_facts :]
        detail: dict[str, Any] = {
            "facts_extracted": len(added_facts),
            "total_facts": len(self._facts),
        }
        if self.persist and added_facts:
            detail["persisted"] = self._persist_facts(added_facts)
            pruned = self._prune()
            if pruned:
                detail["pruned"] = pruned
        self._last_write = BlockWriteReport(
            self.name,
            type(self).__name__,
            action="extracted_facts",
            detail=detail,
        )

    def _resolve_store(self) -> Any:
        if self._store is None:
            from fastaiagent.learn.store import MemoryStore

            self._store = MemoryStore()
        return self._store

    @staticmethod
    def _current_trace_id() -> str | None:
        """Hex trace id of the active span, so persisted facts link to the run."""
        try:
            from opentelemetry import trace as _otel_trace

            ctx = _otel_trace.get_current_span().get_span_context()
            if ctx and ctx.trace_id:
                return format(ctx.trace_id, "032x")
        except Exception:
            return None
        return None

    def _persist_facts(self, facts: list[str]) -> int:
        """Write newly-extracted facts to ``learned_memory``. Returns count added.

        Idempotent (the store's UNIQUE constraint dedupes). Never raises — a
        persist failure logs and the run continues, matching block isolation.
        """
        from fastaiagent.learn import Fact

        # Resolve a dynamic scope_id (e.g. per-user) for this run. An empty
        # resolution (no active context / no user) skips the write safely rather
        # than persisting under an ambiguous empty subject.
        resolved_scope_id = _resolve_scope_id(self.scope_id)
        if not resolved_scope_id:
            return 0

        trace_id = self._current_trace_id()
        written = 0
        try:
            store = self._resolve_store()
            for fact in facts:
                store.add(
                    Fact(
                        scope=self.scope,  # type: ignore[arg-type]
                        scope_id=resolved_scope_id,
                        fact=fact,
                        source_trace_id=trace_id,
                        confidence=self.confidence,
                        project_id=self.project_id,
                        source="learned",
                    )
                )
                written += 1
        except Exception as err:
            _log.warning("FactExtractionBlock persist failed: %s", err)
        return written

    def _prune(self) -> int:
        """Delete the oldest learned facts beyond ``max_persisted``. Returns how
        many were deleted. Never raises, like the write it follows.

        Learned facts are marked ``source="learned"`` (older ones carry the
        ``source_trace_id`` of the run that produced them); facts written
        directly (``Memory.persist``) have neither and are never counted or
        deleted.
        """
        if self.max_persisted is None:
            return 0
        scope_id = _resolve_scope_id(self.scope_id)
        if not scope_id:
            return 0
        try:
            store = self._resolve_store()
            facts = store.list_active(
                scope=self.scope, scope_id=scope_id, project_id=self.project_id
            )  # newest first
            learned = [f for f in facts if f.source == "learned" or f.source_trace_id]
            excess = learned[self.max_persisted :]
            for f in excess:
                store.delete(
                    scope=self.scope, scope_id=scope_id, project_id=self.project_id, fact=f.fact
                )
        except Exception as err:
            _log.warning("FactExtractionBlock prune failed: %s", err)
            return 0
        return len(excess)

    def last_write_report(self) -> BlockWriteReport | None:
        return self._last_write

    def last_render_report(self) -> BlockRenderReport | None:
        if not self._facts or not self.inject:
            return BlockRenderReport(self.name, type(self).__name__, rendered_count=0)
        return BlockRenderReport(
            self.name,
            type(self).__name__,
            rendered_count=len(self._facts),
            snippets=[_snippet(f) for f in self._facts],
        )

    def _extract(self, content: str) -> list[str]:
        from fastaiagent.llm.message import UserMessage

        prompt = (
            "Extract standalone facts about the user or world state from the "
            "message below. Return a JSON array of short strings (at most 10 "
            "items, each under 120 characters). Return [] if no durable facts "
            "are present. Do not include opinions, questions, or tool chatter.\n\n"
            f"Message: {content}\n\nJSON:"
        )
        try:
            response = self.llm.complete([UserMessage(prompt)])
        except Exception as err:
            _log.warning("FactExtractionBlock LLM call failed: %s", err)
            return []
        text = (response.content or "").strip()
        if not text:
            return []
        # Tolerate code fences the LLM may wrap the JSON in.
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:]
            text = text.strip()
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return []
        if not isinstance(data, list):
            return []
        facts = [str(item).strip() for item in data if item and isinstance(item, str)]
        # The prompt asks for at most 10; a model that returns more doesn't get
        # to store more.
        return facts[:_MAX_FACTS_PER_MESSAGE]

    def render(self, query: str) -> list[Message]:
        if not self._facts or not self.inject:
            return []
        bullets = "\n".join(f"- {f}" for f in self._facts)
        return [SystemMessage(f"Known facts:\n{bullets}")]

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self._facts))

    def load(self, path: Path) -> None:
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text())
            if isinstance(data, list):
                self._facts = [str(x) for x in data]
        except json.JSONDecodeError:
            _log.warning("FactExtractionBlock.load: invalid JSON at %s", path)


# ---------------------------------------------------------------------------
# PersistentFactBlock
# ---------------------------------------------------------------------------


class PersistentFactBlock(MemoryBlock):
    """Inject durable facts loaded from the ``learned_memory`` table.

    Read-only at runtime — facts are produced offline by ``fastaiagent
    learn`` (the Trace Learning Loop) and re-injected here. ``on_message``
    is a no-op; ``render`` returns a single ``SystemMessage`` containing
    the active (non-superseded) facts for the configured scope.

    Pairs with :class:`FactExtractionBlock`, which extracts facts online
    during a single conversation. ``PersistentFactBlock`` carries facts
    *across* runs — the dreaming / continual-learning side of memory.

    Args:
        scope: ``"user"``, ``"project"``, or ``"agent"``.
        scope_id: identifier within the scope (agent name, user id, …), or
            a ``(RunContext) -> str`` resolver. ``"*"`` reads every scope_id
            within ``scope``. ``""`` reads nothing at user/project scope and
            everything at agent scope — with a warning, since it is usually a
            missing id.
        project_id: project to scope DB queries to. Defaults to "" which
            matches the unproject-scoped rows the SDK writes by default.
        max_facts: cap on facts injected per turn. Newest facts win.
        store: dependency injection for tests; defaults to a fresh
            :class:`fastaiagent.learn.MemoryStore` against the configured
            local.db.
        refresh_every: re-query the store every N renders. ``1`` (default)
            re-queries every turn; higher values cache for performance.
        recency_weight: in ``[0.0, 1.0]``. With ``recency_weight > 0`` the
            facts list is reordered so newer rows (by ``learned_memory.
            created_at``) outrank older ones. Default ``0.0`` preserves the
            existing newest-first behaviour from ``list_active``.
        importance_weight: in ``[0.0, 1.0]``. With ``importance_weight > 0``
            facts with higher ``confidence`` (the existing column on
            ``learned_memory``) outrank lower-confidence ones. Default
            ``0.0``.
        recency_half_life_seconds: time after which a fact's recency
            contribution halves. Default ``86400`` (one day) — facts decay
            slower than chat messages because they're meant to be durable.

    Example::

        from fastaiagent import Agent, AgentMemory, ComposableMemory
        from fastaiagent.agent.memory_blocks import PersistentFactBlock

        memory = ComposableMemory(
            primary=AgentMemory(),
            blocks=[PersistentFactBlock(scope="agent", scope_id="my-agent")],
        )
        agent = Agent(name="my-agent", system_prompt="...", llm=llm, memory=memory)
    """

    name = "persistent_facts"

    def __init__(
        self,
        scope: str = "agent",
        scope_id: ScopeId = "",
        project_id: str = "",
        max_facts: int = 50,
        store: object | None = None,
        refresh_every: int = 1,
        recency_weight: float = 0.0,
        importance_weight: float = 0.0,
        recency_half_life_seconds: float = 86400.0,
    ):
        if scope not in ("user", "project", "agent"):
            raise ValueError(f"scope must be one of user|project|agent, got {scope!r}")
        if max_facts < 1:
            raise ValueError("max_facts must be >= 1")
        if refresh_every < 1:
            raise ValueError("refresh_every must be >= 1")
        if recency_weight < 0.0 or importance_weight < 0.0:
            raise ValueError("recency_weight and importance_weight must be >= 0")
        if recency_weight + importance_weight > 1.0:
            raise ValueError(
                "recency_weight + importance_weight must not exceed 1.0; "
                f"got {recency_weight + importance_weight:.3f}"
            )
        if recency_half_life_seconds <= 0.0:
            raise ValueError("recency_half_life_seconds must be > 0")
        if scope == "agent" and not callable(scope_id) and scope_id == "":
            warnings.warn(
                "PersistentFactBlock(scope='agent', scope_id='') reads every agent's "
                "facts. Pass the agent's id, or scope_id='*' to read them all on purpose.",
                UserWarning,
                stacklevel=2,
            )
        self.scope = scope
        self.scope_id = scope_id
        self.project_id = project_id
        self.max_facts = max_facts
        self.refresh_every = refresh_every
        self.recency_weight = recency_weight
        self.importance_weight = importance_weight
        self.recency_half_life_seconds = recency_half_life_seconds
        self._store = store  # may be None — lazy init in render()
        self._cached: list[str] | None = None
        self._cached_scope_id: str | None = None  # invalidate cache on dynamic id change
        self._renders_since_refresh = 0

    def isolated_copy(self) -> MemoryBlock:
        # Read-only at run time (render() only calls list_active). Share the
        # store handle; reset the per-instance cache.
        return PersistentFactBlock(
            scope=self.scope,
            scope_id=self.scope_id,
            project_id=self.project_id,
            max_facts=self.max_facts,
            store=self._store,
            refresh_every=self.refresh_every,
            recency_weight=self.recency_weight,
            importance_weight=self.importance_weight,
            recency_half_life_seconds=self.recency_half_life_seconds,
        )

    def on_message(self, message: Message) -> None:
        # Read-only block. The offline ``fastaiagent learn`` CLI is what
        # writes new facts.
        return

    def _resolve_store(self):
        if self._store is None:
            # Lazy import — avoids a hard dep on the learn module if a user
            # imports memory_blocks but never instantiates this block.
            from fastaiagent.learn.store import MemoryStore

            self._store = MemoryStore()
        return self._store

    def _refresh(self, resolved_scope_id: str) -> list[str]:
        store = self._resolve_store()
        facts = store.list_active(
            scope=self.scope,  # type: ignore[arg-type]
            scope_id=resolved_scope_id,
            project_id=self.project_id,
            limit=self.max_facts,
        )
        # ``list_active`` returns newest first. With both scoring weights at
        # zero we preserve that order so existing callers see no change.
        if self.recency_weight == 0.0 and self.importance_weight == 0.0:
            return [f.fact for f in facts]

        # Otherwise rank by a weighted blend of recency (decayed against
        # ``created_at``) and importance (sourced from ``confidence``).
        # ``list_active``'s newest-first order is the implicit "similarity"
        # signal here — we treat it as 1.0 for all rows and let the two
        # explicit weights add the polish.
        sim_w = max(0.0, 1.0 - self.recency_weight - self.importance_weight)
        now = time.time()
        scored: list[tuple[float, str]] = []
        for f in facts:
            created = float(f.created_at) if f.created_at is not None else now
            age = max(0.0, now - created)
            recency = _half_life_decay(age, self.recency_half_life_seconds)
            importance = float(f.confidence) if f.confidence is not None else 1.0
            score = (
                sim_w * 1.0 + self.recency_weight * recency + self.importance_weight * importance
            )
            scored.append((score, f.fact))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [fact for _, fact in scored]

    def render(self, query: str) -> list[Message]:
        resolved = _resolve_scope_id(self.scope_id)
        if callable(self.scope_id) and not resolved:
            # An unresolved dynamic id reads nothing. Querying with "" would
            # read every subject at agent scope, which is permissive by design.
            self._cached = None
            self._cached_scope_id = None
            return []
        # Dynamic scope_id (e.g. per-user): if the resolved subject changed since
        # last render, drop the cache so we never serve one user's facts to
        # another.
        if resolved != self._cached_scope_id:
            self._cached = None
            self._cached_scope_id = resolved
        if self._cached is None or self._renders_since_refresh >= self.refresh_every:
            try:
                self._cached = self._refresh(resolved)
            except Exception as err:
                _log.warning("PersistentFactBlock refresh failed: %s", err)
                self._cached = self._cached or []
            # Count this render as the first since the refresh, so the
            # next refresh fires on render N+refresh_every (not N+refresh_every+1).
            self._renders_since_refresh = 1
        else:
            self._renders_since_refresh += 1

        if not self._cached:
            return []
        bullets = "\n".join(f"- {fact}" for fact in self._cached)
        # A user id (often an email) would go to the model provider on every
        # turn, whatever the trace-payload setting; agent and project ids are
        # not personal.
        show_id = resolved and self.scope != "user"
        scope_label = f"{self.scope}:{resolved}" if show_id else self.scope
        return [SystemMessage(f"Learned facts ({scope_label}):\n{bullets}")]

    def last_render_report(self) -> BlockRenderReport | None:
        cached = self._cached or []
        return BlockRenderReport(
            self.name,
            type(self).__name__,
            rendered_count=len(cached),
            snippets=[_snippet(f) for f in cached] or None,
        )

    def last_write_report(self) -> BlockWriteReport | None:
        return BlockWriteReport(self.name, type(self).__name__, action="noop")


@dataclass
class _PlaneOutage:
    """Whether one plane (target + agent id) is down, shared by every block
    reading it — so an outage costs one wait and one warning, not one per user."""

    down: bool = False
    retry_at: float = 0.0
    # HTTP errors already reported for this plane + agent: one warning each,
    # however many users' blocks hit them.
    logged_statuses: set[int] = field(default_factory=set)


# A plane that is down behind a proxy answers these rather than refusing the
# connection (Caddy / nginx: 502 while the backend restarts) — an outage, not an
# answer. 429 asks the caller to slow down.
_PLANE_UNAVAILABLE = frozenset({429, 502, 503, 504})
# The longest pause a Retry-After header may ask for.
_MAX_RETRY_AFTER_SECONDS = 600.0


class _PlaneUnavailableError(Exception):
    """The plane answered, but only to say it can't serve the read right now."""

    def __init__(self, status: int, retry_after: float | None) -> None:
        super().__init__(f"HTTP {status}")
        self.retry_after = retry_after


def _retry_after_seconds(value: str | None) -> float | None:
    """A ``Retry-After`` header — delta-seconds or an HTTP date — in seconds,
    capped at 10 minutes; ``None`` when absent or unreadable."""
    if not value:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        from datetime import datetime, timezone
        from email.utils import parsedate_to_datetime

        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - datetime.now(timezone.utc)).total_seconds()
    return min(max(seconds, 0.0), _MAX_RETRY_AFTER_SECONDS)


_plane_outages: dict[tuple[str, str], _PlaneOutage] = {}
_plane_outages_lock = threading.Lock()


# ---------------------------------------------------------------------------
# PlaneFactBlock (connected Enterprise plane — WS3 central governed memory)
# ---------------------------------------------------------------------------


class PlaneFactBlock(MemoryBlock):
    """Inject curated, human-approved facts read from a connected Enterprise plane.

    The plane's central learning loop extracts durable facts from already-ingested
    traces; a human curates/approves them; this block reads the approved facts back
    at the start of each turn via ``GET /public/v1/memory/facts`` and renders them
    as a system message. This is the read side of central governed memory (WS3).

    The sibling :class:`PersistentFactBlock` reads facts from the **local**
    ``learned_memory`` table; ``PlaneFactBlock`` reads the **governed/curated**
    facts the plane serves. Compose both to merge local + central knowledge.

    **Read-only and degradable.** ``on_message`` is a no-op. When the SDK is not
    connected, the plane is unreachable, the domain is not entitled (403), or any
    error occurs, ``render`` returns ``[]`` and the agent runs normally — central
    facts are an enhancement, never a dependency. The plane never runs agent code:
    it serves facts; recall + injection happen locally (CLAUDE §1). The read is a
    bounded start-of-run network GET (like :class:`VectorBlock`'s search), cached
    per ``refresh_every``; it never pushes anything (D5: central-extraction-only —
    there is no SDK fact-push path).

    Args:
        agent_id: the agent's id on the plane whose curated facts to read
            (required by the plane endpoint).
        category: optional category filter.
        max_facts: cap on facts injected per turn (1..200).
        query_conditioned: when True (default) pass the current user input as the
            plane's ``query`` for semantic recall; the plane falls back to a flat
            approved-facts list if its embedder is unavailable.
        score_threshold: minimum similarity for query-conditioned recall (0..1).
        refresh_every: re-read the plane every N renders. ``1`` (default) re-reads
            each turn; raise it to cache (the read is a bounded network GET, so
            higher values cut per-turn latency).
        timeout: per-request timeout (seconds) for the bounded read.

    Example::

        import fastaiagent as fa
        from fastaiagent import Agent, AgentMemory, ComposableMemory
        from fastaiagent.agent.memory_blocks import PlaneFactBlock

        fa.connect(api_key="fa-...", target="https://your-plane.example.com")
        memory = ComposableMemory(
            primary=AgentMemory(),
            blocks=[PlaneFactBlock(agent_id="my-agent-id")],
        )
        agent = Agent(name="support", system_prompt="...", llm=llm, memory=memory)
    """

    name = "plane_facts"
    # Seconds to leave an unreachable plane alone before trying it again.
    retry_after_seconds = 30.0

    def __init__(
        self,
        agent_id: str,
        *,
        category: str | None = None,
        max_facts: int = 50,
        query_conditioned: bool = True,
        score_threshold: float = 0.0,
        refresh_every: int = 1,
        timeout: float = 10.0,
    ):
        if not agent_id:
            raise ValueError("agent_id is required")
        if not 1 <= max_facts <= 200:
            raise ValueError("max_facts must be in 1..200")
        if refresh_every < 1:
            raise ValueError("refresh_every must be >= 1")
        if not 0.0 <= score_threshold <= 1.0:
            raise ValueError("score_threshold must be in 0.0..1.0")
        self.agent_id = agent_id
        self.category = category
        self.max_facts = max_facts
        self.query_conditioned = query_conditioned
        self.score_threshold = score_threshold
        self.refresh_every = refresh_every
        self.timeout = timeout
        self._cached: list[str] | None = None
        self._cached_query: str | None = None
        self._deduped = 0
        self._renders_since_refresh = 0

    def isolated_copy(self) -> MemoryBlock:
        # Read-only at run time (render() only GETs from the plane). Share
        # config; reset the per-instance cache.
        return PlaneFactBlock(
            self.agent_id,
            category=self.category,
            max_facts=self.max_facts,
            query_conditioned=self.query_conditioned,
            score_threshold=self.score_threshold,
            refresh_every=self.refresh_every,
            timeout=self.timeout,
        )

    def on_message(self, message: Message) -> None:
        # Read-only block — facts are produced + curated centrally on the plane.
        return

    def _sent_query(self, query: str) -> str:
        """The question to send the plane: none unless the block is query
        conditioned *and* payloads may leave the machine — the user's raw words
        are payload, so ``FASTAIAGENT_TRACE_PAYLOADS=0`` keeps them home (the
        plane then returns its flat, importance-ordered list)."""
        from fastaiagent.trace.span import export_payloads_enabled

        if self.query_conditioned and query and export_payloads_enabled():
            return query
        return ""

    def _fetch_from_plane(self, query: str) -> list[str]:
        """GET the agent's approved facts from the plane; return their contents.

        ``query`` is what :meth:`_sent_query` allows to leave. A no-op (``[]``)
        when not connected; degradable on any non-2xx or error.
        """
        from fastaiagent.client import _connection

        if not _connection.is_connected:
            return []

        import httpx

        params: dict[str, Any] = {
            "agent_id": self.agent_id,
            "limit": self.max_facts,
            "score_threshold": self.score_threshold,
        }
        if self.category:
            params["category"] = self.category
        if query:
            params["query"] = query

        url = f"{_connection.target}/public/v1/memory/facts"
        with httpx.Client(timeout=self.timeout, verify=True) as client:
            resp = client.get(url, params=params, headers=_connection.headers)
        if resp.status_code in _PLANE_UNAVAILABLE:
            # Down behind a proxy, or asked to slow down: an outage — render()
            # pauses reads and keeps the facts it has.
            raise _PlaneUnavailableError(
                resp.status_code, _retry_after_seconds(resp.headers.get("Retry-After"))
            )
        if resp.status_code != 200:
            # 403 (domain not entitled) / 404 (unknown agent) / other errors →
            # no facts: the plane answered, and not with facts for this agent.
            # The agent still runs; central memory is an enhancement. Say so
            # once per status for this plane + agent — not once per user.
            outage = self._outage()
            with _plane_outages_lock:
                first = resp.status_code not in outage.logged_statuses
                outage.logged_statuses.add(resp.status_code)
            if first:
                _log.warning(
                    "PlaneFactBlock read for agent %r got HTTP %d; running without "
                    "plane facts (403: the domain lacks the connected-state-plane "
                    "feature or the key lacks access; 404: unknown agent)",
                    self.agent_id,
                    resp.status_code,
                )
            return []
        data = resp.json()
        return [
            f["content"] for f in data.get("facts", []) if isinstance(f, dict) and f.get("content")
        ]

    def render(self, query: str) -> list[Message]:
        sent = self._sent_query(query)
        stale = self._renders_since_refresh >= self.refresh_every
        # Facts fetched for one question are not the answer for another: a new
        # question refetches even between ``refresh_every`` refreshes.
        wanted = self._cached is None or stale or sent != self._cached_query
        outage = self._outage()
        if wanted and self._may_fetch(outage):
            try:
                self._cached, self._deduped = _unique_facts(self._fetch_from_plane(sent))
                with _plane_outages_lock:
                    recovered, outage.down = outage.down, False
                if recovered:
                    _log.info("PlaneFactBlock: the plane is reachable again")
            except Exception as err:
                # Never let a plane read break the run — degrade to last-known /
                # empty, and leave the plane alone for a while, for every block
                # reading it: each would otherwise wait out the timeout and warn.
                # A plane that says how long (Retry-After) is taken at its word.
                pause = getattr(err, "retry_after", None)
                if pause is None:
                    pause = self.retry_after_seconds
                with _plane_outages_lock:
                    newly_down, outage.down = not outage.down, True
                    outage.retry_at = time.monotonic() + pause
                if newly_down:
                    _log.warning(
                        "PlaneFactBlock refresh failed: %s; serving the last facts fetched "
                        "and retrying in %.0fs",
                        err,
                        pause,
                    )
                self._cached = self._cached or []
            self._cached_query = sent
            self._renders_since_refresh = 1
        elif wanted:
            self._cached = self._cached or []  # backing off: the last facts fetched
        else:
            self._renders_since_refresh += 1

        if not self._cached:
            return []
        bullets = "\n".join(f"- {fact}" for fact in self._cached)
        return [SystemMessage(f"Curated facts (agent:{self.agent_id}):\n{bullets}")]

    def _outage(self) -> _PlaneOutage:
        from fastaiagent.client import _connection

        key = (_connection.target or "", self.agent_id)
        with _plane_outages_lock:
            return _plane_outages.setdefault(key, _PlaneOutage())

    def _may_fetch(self, outage: _PlaneOutage) -> bool:
        """Up: always. Down: only once the pause is over, and then for exactly
        one caller — the rest keep serving their last facts without waiting."""
        with _plane_outages_lock:
            if not outage.down:
                return True
            now = time.monotonic()
            if now < outage.retry_at:
                return False
            outage.retry_at = now + self.retry_after_seconds  # claim the retry
            return True

    def last_render_report(self) -> BlockRenderReport | None:
        cached = self._cached or []
        return BlockRenderReport(
            self.name,
            type(self).__name__,
            rendered_count=len(cached),
            snippets=[_snippet(f) for f in cached] or None,
            deduped_count=self._deduped,
        )

    def last_write_report(self) -> BlockWriteReport | None:
        return BlockWriteReport(self.name, type(self).__name__, action="noop")
