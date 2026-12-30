"""Schema and migrations for the unified local SQLite store.

All local persistence (traces, checkpoints, prompts, eval runs, guardrail events,
and UI view-state) lives in a single file at ``config.local_db_path``
(``./.fastaiagent/local.db`` by default).

Schema version is tracked via ``PRAGMA user_version``. ``init_local_db()``
is idempotent — callers can invoke it on every connect; it only runs the
migrations required to bring the file up to ``CURRENT_SCHEMA_VERSION``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from fastaiagent._internal.config import get_config
from fastaiagent._internal.storage import SQLiteHelper

CURRENT_SCHEMA_VERSION = 33

# A migration step is either a SQL string or a callable that takes the
# ``SQLiteHelper`` and runs whatever logic it needs (e.g., gated
# ``ALTER TABLE`` for SQLite versions before 3.35).
_Step = str | Callable[[SQLiteHelper], None]


def _add_column_if_missing(db: SQLiteHelper, table: str, column: str, ddl: str) -> None:
    """``ALTER TABLE table ADD COLUMN column ddl`` if the column does not exist.

    SQLite < 3.35 lacks ``ADD COLUMN IF NOT EXISTS``; check ``PRAGMA
    table_info`` first.
    """
    rows = db.fetchall(f"PRAGMA table_info({table})")
    existing = {r["name"] for r in rows}
    if column in existing:
        return
    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def _v2_add_checkpoint_columns(db: SQLiteHelper) -> None:
    _add_column_if_missing(db, "checkpoints", "checkpoint_id", "TEXT")
    _add_column_if_missing(db, "checkpoints", "parent_checkpoint_id", "TEXT")
    _add_column_if_missing(db, "checkpoints", "interrupt_reason", "TEXT")
    _add_column_if_missing(db, "checkpoints", "interrupt_context", "TEXT DEFAULT '{}'")
    _add_column_if_missing(db, "checkpoints", "agent_path", "TEXT")


# v4 — project scoping. Stamp every UI-visible record with project_id so the
# same DB can host multiple projects.
_PROJECT_TABLES = (
    "spans",
    "checkpoints",
    "pending_interrupts",
    "idempotency_cache",
    "trace_attachments",
    "prompts",
    "prompt_versions",
    "eval_runs",
    "eval_cases",
    "guardrail_events",
    "external_agents",
    "external_agent_attachments",
    "sim_runs",
    "sim_cases",
    "optimize_runs",
    "optimize_iterations",
)


def _v4_add_project_id_columns(db: SQLiteHelper) -> None:
    """Add ``project_id TEXT NOT NULL DEFAULT ''`` to every project-scoped
    table. SQLite < 3.35 doesn't support ``ADD COLUMN IF NOT EXISTS``, so
    we check ``PRAGMA table_info`` per table.
    """
    for table in _PROJECT_TABLES:
        # Some installs may not have every table (e.g. legacy DB without
        # idempotency_cache). Skip rather than crash.
        rows = db.fetchall(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        )
        if not rows:
            continue
        _add_column_if_missing(db, table, "project_id", "TEXT NOT NULL DEFAULT ''")


def _v4_backfill_project_id(db: SQLiteHelper) -> None:
    """Backfill empty ``project_id`` rows with the current project's id.

    Runs once per database; idempotent because it only updates rows where
    ``project_id = ''``.
    """
    from fastaiagent._internal.project import safe_get_project_id

    pid = safe_get_project_id()
    if not pid:
        return
    for table in _PROJECT_TABLES:
        rows = db.fetchall(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        )
        if not rows:
            continue
        db.execute(
            f"UPDATE {table} SET project_id = ? WHERE project_id = ''",
            (pid,),
        )


def _v6_add_span_fts(db: SQLiteHelper) -> None:
    """Sprint 3 — full-text search across span LLM prompts/responses.

    Creates a FTS5 virtual table mirroring two extracted JSON fields per
    span (``gen_ai.prompt`` and ``gen_ai.response.text``), plus three
    triggers that keep the FTS table in sync as spans are
    inserted/updated/deleted. Existing rows are backfilled in a single
    ``INSERT … SELECT`` so the migration is fast even on million-span
    DBs.

    Skipped when:
      * The ``spans`` table doesn't exist (legacy checkpoint-only DBs).
      * The SQLite build was compiled without FTS5 — ``CREATE VIRTUAL
        TABLE … USING fts5`` raises ``OperationalError`` and we treat
        that as "search degrades to LIKE" rather than failing the whole
        migration.

    Postgres parity: the UI's read tables (spans/eval_runs/etc.) are
    SQLite-only in this repo. The Postgres deployment is currently
    checkpointer-only (see ``checkpointers/migrations/postgres_v1.sql``).
    When the read side moves to Postgres, the equivalent index is::

        CREATE INDEX idx_spans_attributes_fts
            ON fastaiagent.spans
            USING gin (to_tsvector('english', attributes::text));

    Add it to the Postgres migration sibling at that point.
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='spans'")
    if not rows:
        return

    try:
        db.execute(
            """CREATE VIRTUAL TABLE IF NOT EXISTS span_fts USING fts5(
                trace_id,
                span_id UNINDEXED,
                name,
                input_text,
                output_text,
                tokenize = 'unicode61'
            )"""
        )
    except Exception:
        # SQLite without FTS5 — leave the LIKE-fallback path in
        # ``list_traces`` doing its job.
        return

    db.execute(
        """CREATE TRIGGER IF NOT EXISTS spans_fts_ai
           AFTER INSERT ON spans BEGIN
               INSERT INTO span_fts(trace_id, span_id, name, input_text, output_text)
               VALUES (
                   new.trace_id,
                   new.span_id,
                   new.name,
                   COALESCE(json_extract(new.attributes, '$."gen_ai.prompt"'),
                            json_extract(new.attributes, '$."fastaiagent.gen_ai.prompt"'),
                            ''),
                   COALESCE(json_extract(new.attributes, '$."gen_ai.response.text"'),
                            json_extract(new.attributes, '$."gen_ai.completion"'),
                            json_extract(new.attributes, '$."fastaiagent.gen_ai.response.text"'),
                            '')
               );
           END"""
    )
    db.execute(
        """CREATE TRIGGER IF NOT EXISTS spans_fts_ad
           AFTER DELETE ON spans BEGIN
               DELETE FROM span_fts WHERE span_id = old.span_id;
           END"""
    )
    db.execute(
        """CREATE TRIGGER IF NOT EXISTS spans_fts_au
           AFTER UPDATE ON spans BEGIN
               DELETE FROM span_fts WHERE span_id = old.span_id;
               INSERT INTO span_fts(trace_id, span_id, name, input_text, output_text)
               VALUES (
                   new.trace_id,
                   new.span_id,
                   new.name,
                   COALESCE(json_extract(new.attributes, '$."gen_ai.prompt"'),
                            json_extract(new.attributes, '$."fastaiagent.gen_ai.prompt"'),
                            ''),
                   COALESCE(json_extract(new.attributes, '$."gen_ai.response.text"'),
                            json_extract(new.attributes, '$."gen_ai.completion"'),
                            json_extract(new.attributes, '$."fastaiagent.gen_ai.response.text"'),
                            '')
               );
           END"""
    )

    # Bulk backfill of any pre-existing rows. Safe to re-run because we
    # first wipe span_fts — the rebuild is cheap and avoids duplicates
    # when an admin re-runs init_local_db on a populated DB after an
    # external schema reset.
    existing = db.fetchone("SELECT COUNT(*) AS n FROM span_fts")
    if existing and (existing.get("n") or 0) == 0:
        db.execute(
            """INSERT INTO span_fts(trace_id, span_id, name, input_text, output_text)
               SELECT
                   trace_id,
                   span_id,
                   name,
                   COALESCE(json_extract(attributes, '$."gen_ai.prompt"'),
                            json_extract(attributes, '$."fastaiagent.gen_ai.prompt"'),
                            ''),
                   COALESCE(json_extract(attributes, '$."gen_ai.response.text"'),
                            json_extract(attributes, '$."gen_ai.completion"'),
                            json_extract(attributes, '$."fastaiagent.gen_ai.response.text"'),
                            '')
               FROM spans"""
        )


# Full-text search content extraction. These are the attribute keys whose
# values hold the text a user actually searches for — "what the agent sent and
# received". Ordered by preference; ``COALESCE`` picks the first present per
# span. Native fastaiagent spans store the agent turn under
# ``agent.input``/``agent.output`` and the raw LLM exchange under
# ``gen_ai.request.messages``; ``gen_ai.prompt``/``gen_ai.response.text`` are the
# canonical keys produced by foreign-OTel normalization; tool spans expose
# ``tool.args``/``tool.result``. Indexing all of them makes the search box match
# inputs and outputs, not just span names (see ``_v10_widen_span_fts``).
_FTS_INPUT_KEYS = (
    "gen_ai.prompt",
    "fastaiagent.gen_ai.prompt",
    "agent.input",
    "gen_ai.request.messages",
    "tool.args",
)
_FTS_OUTPUT_KEYS = (
    "gen_ai.response.text",
    "gen_ai.completion",
    "fastaiagent.gen_ai.response.text",
    "agent.output",
    "gen_ai.response.tool_calls",
    "tool.result",
)


def _coalesce_json(attrs_col: str, keys: tuple[str, ...]) -> str:
    """SQL expression pulling the first present attribute value from ``keys``
    out of the JSON column ``attrs_col``, falling back to ``''``."""
    extracts = ", ".join(f"json_extract({attrs_col}, '$.\"{key}\"')" for key in keys)
    return f"COALESCE({extracts}, '')"


def _v10_widen_span_fts(db: SQLiteHelper) -> None:
    """Broaden full-text search to cover agent/tool inputs & outputs.

    The v6 FTS triggers indexed only ``gen_ai.prompt`` / ``gen_ai.response.text``
    — keys native fastaiagent spans never populate — so ``/api/traces?q=...``
    matched span names only. This rebuilds the three sync triggers *and* the
    existing index content over the wider key set in ``_FTS_INPUT_KEYS`` /
    ``_FTS_OUTPUT_KEYS`` so a search like "refund policy" matches the trace whose
    agent input/output or LLM messages contained the phrase.

    No-op when ``span_fts`` is absent (FTS5 not compiled in, or v6 skipped) — the
    ``list_traces`` LIKE-on-JSON fallback already covers that build.
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='span_fts'")
    if not rows:
        return

    in_new = _coalesce_json("new.attributes", _FTS_INPUT_KEYS)
    out_new = _coalesce_json("new.attributes", _FTS_OUTPUT_KEYS)

    for trig in ("spans_fts_ai", "spans_fts_au", "spans_fts_ad"):
        db.execute(f"DROP TRIGGER IF EXISTS {trig}")

    db.execute(
        f"""CREATE TRIGGER IF NOT EXISTS spans_fts_ai
           AFTER INSERT ON spans BEGIN
               INSERT INTO span_fts(trace_id, span_id, name, input_text, output_text)
               VALUES (new.trace_id, new.span_id, new.name, {in_new}, {out_new});
           END"""
    )
    db.execute(
        """CREATE TRIGGER IF NOT EXISTS spans_fts_ad
           AFTER DELETE ON spans BEGIN
               DELETE FROM span_fts WHERE span_id = old.span_id;
           END"""
    )
    db.execute(
        f"""CREATE TRIGGER IF NOT EXISTS spans_fts_au
           AFTER UPDATE ON spans BEGIN
               DELETE FROM span_fts WHERE span_id = old.span_id;
               INSERT INTO span_fts(trace_id, span_id, name, input_text, output_text)
               VALUES (new.trace_id, new.span_id, new.name, {in_new}, {out_new});
           END"""
    )

    # Rebuild content for all existing rows under the wider key set.
    in_col = _coalesce_json("attributes", _FTS_INPUT_KEYS)
    out_col = _coalesce_json("attributes", _FTS_OUTPUT_KEYS)
    db.execute("DELETE FROM span_fts")
    db.execute(
        f"""INSERT INTO span_fts(trace_id, span_id, name, input_text, output_text)
           SELECT trace_id, span_id, name, {in_col}, {out_col} FROM spans"""
    )


def _v27_scope_span_fts_update_trigger(db: SQLiteHelper) -> None:
    """Reindex a span in ``span_fts`` only when a searched column changes (1.91.0, X19).

    ``spans_fts_au`` fired on **every** update of ``spans`` — including
    ``UPDATE spans SET synced = 1``, which the platform exporter runs for each
    span it delivers or abandons. Each firing deletes from ``span_fts`` by
    ``span_id``, an UNINDEXED FTS5 column, so it scans the whole index: 0.15 s per
    span on a 380k-span ``local.db``. Abandoning a backlog of 179k stale spans
    took about 7.5 hours, and span export and ``fa.disconnect()`` blocked
    throughout. ``synced`` and ``project_id`` are not searched, so an update of
    them has nothing to reindex; the trigger now fires on ``trace_id``, ``name``
    and ``attributes`` only — the columns the index is built from.
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='span_fts'")
    if not rows:
        return
    in_new = _coalesce_json("new.attributes", _FTS_INPUT_KEYS)
    out_new = _coalesce_json("new.attributes", _FTS_OUTPUT_KEYS)
    db.execute("DROP TRIGGER IF EXISTS spans_fts_au")
    db.execute(
        f"""CREATE TRIGGER spans_fts_au
           AFTER UPDATE OF trace_id, name, attributes ON spans BEGIN
               DELETE FROM span_fts WHERE span_id = old.span_id;
               INSERT INTO span_fts(trace_id, span_id, name, input_text, output_text)
               VALUES (new.trace_id, new.span_id, new.name, {in_new}, {out_new});
           END"""
    )


# Every attribute that holds the text a step was given, or that it produced: what
# the trace page shows as Input and Output (``ui-frontend/src/lib/span-io.ts``),
# plus the failing tool's error and a decision's questions and answers. The index
# is built when a span is written, so a name added here needs a new migration that
# calls ``_index_span_text`` again.
_SEARCH_INPUT_KEYS = _FTS_INPUT_KEYS + (
    "gen_ai.request.prompt",
    "chain.input",
    "swarm.input",
    "supervisor.input",
    "tool.input",
    "retrieval.query",
    "memory.query",
    "fastaiagent.playground.input",
    "fastaiagent.decision.input",
    "fastaiagent.decision.questions",
    "input",
)
_SEARCH_OUTPUT_KEYS = _FTS_OUTPUT_KEYS + (
    "gen_ai.response.content",
    "chain.output",
    "swarm.output",
    "supervisor.output",
    "tool.output",
    "tool.error",
    "retrieval.doc_ids",
    "memory.snippets",
    "memory.detail",
    "fastaiagent.playground.output",
    "fastaiagent.decision.answers",
    "output",
)


def _readable(value: str, layers: int = 2) -> str:
    """SQL for ``value``, followed by its text as a person reads it when it is JSON.

    Most payloads are saved as JSON text, where ``é`` is written ``\\u00e9`` and a
    line break ``\\n``, so the index held neither "théière" nor the first word of a
    line. The value itself stays, so what was found before still is. Two layers: a
    tool's JSON reply is itself a string inside the saved messages.
    """
    if not layers:
        return value
    node = f"node{layers}"
    return (
        f"({value} || CASE WHEN instr({value}, '\\') > 0 AND json_valid({value}) THEN ' ' ||"
        f" COALESCE((SELECT group_concat({_readable(f'{node}.atom', layers - 1)}, ' ')"
        f" FROM json_tree({value}) {node} WHERE {node}.type = 'text'), '') ELSE '' END)"
    )


def _search_text(attrs_col: str, keys: tuple[str, ...]) -> str:
    """SQL joining the readable text of every attribute in ``keys`` that is present.
    ``DISTINCT``: a normalized span holds the same text under two names."""
    names = ", ".join(f"'{key}'" for key in keys)
    return (
        f"COALESCE((SELECT group_concat(DISTINCT {_readable('attr.value')})"
        f" FROM json_each(CASE WHEN json_valid({attrs_col}) THEN {attrs_col} ELSE '{{}}' END) attr"
        f" WHERE attr.key IN ({names})), '')"
    )


def _index_span_text(db: SQLiteHelper) -> None:
    """Search every place a step's text is saved, in any language (1.115.0).

    The index took the *first* attribute of a short list, as stored. A direct
    model call's reply, a knowledge base query, the input of a chain with no agent
    and a tool's error were never in it. Nor, in a value saved as JSON, was a word
    after a line break or with a letter outside English. Rebuilds the insert and
    update triggers (the update one still fires on the searched columns only, see
    v27) and the index itself, so traces saved before the upgrade are found too.

    The old index is dropped rather than emptied, which leaves none of its text in
    the file for a later delete to miss. No-op without FTS5, where ``list_traces``
    searches the stored text instead.
    """
    if not db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='span_fts'"):
        return
    columns = "{0}.trace_id, {0}.span_id, {0}.name, {1}, {2}"
    saved, new = (
        columns.format(
            row,
            _search_text(f"{row}.attributes", _SEARCH_INPUT_KEYS),
            _search_text(f"{row}.attributes", _SEARCH_OUTPUT_KEYS),
        )
        for row in ("spans", "new")
    )
    insert = "INSERT INTO span_fts(trace_id, span_id, name, input_text, output_text)"
    db.execute("DROP TRIGGER IF EXISTS spans_fts_ai")
    db.execute("DROP TRIGGER IF EXISTS spans_fts_au")
    db.execute("DROP TABLE span_fts")
    db.execute(
        """CREATE VIRTUAL TABLE span_fts USING fts5(
            trace_id, span_id UNINDEXED, name, input_text, output_text, tokenize = 'unicode61'
        )"""
    )
    db.execute(f"{insert} SELECT {saved} FROM spans")
    db.execute(
        f"""CREATE TRIGGER spans_fts_ai AFTER INSERT ON spans BEGIN
               {insert} VALUES ({new});
           END"""
    )
    db.execute(
        f"""CREATE TRIGGER spans_fts_au
           AFTER UPDATE OF trace_id, name, attributes ON spans BEGIN
               DELETE FROM span_fts WHERE span_id = old.span_id;
               {insert} VALUES ({new});
           END"""
    )


def _v6_add_saved_filters_project(db: SQLiteHelper) -> None:
    """Sprint 3 — make the v1 saved_filters table project-scoped.

    The table existed since v1 but was never used by any code path.
    Sprint 3 wires it up via ``/api/filter-presets``; reusing the
    existing schema avoids a parallel ``filter_presets`` table.
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='saved_filters'")
    if not rows:
        return
    _add_column_if_missing(db, "saved_filters", "project_id", "TEXT NOT NULL DEFAULT ''")
    db.execute("CREATE INDEX IF NOT EXISTS idx_saved_filters_project ON saved_filters(project_id)")


def _v5_add_false_positive_columns(db: SQLiteHelper) -> None:
    """Annotate guardrail events as false positives.

    Two columns:
      * ``false_positive`` — 0/1 flag set by the developer via the UI's
        "Mark as false positive" button.
      * ``false_positive_at`` — ISO timestamp of the most recent toggle.

    The columns are nullable / default 0 so historical events stay valid
    without a backfill. Toggling and untoggling both flow through the
    same PATCH endpoint, which keeps the timestamp current.
    """
    rows = db.fetchall(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='guardrail_events'"
    )
    if not rows:
        return
    _add_column_if_missing(db, "guardrail_events", "false_positive", "INTEGER DEFAULT 0")
    _add_column_if_missing(db, "guardrail_events", "false_positive_at", "TEXT")


def _v4_create_project_indexes(db: SQLiteHelper) -> None:
    """Add per-project hot-path indexes on tables that exist.

    Legacy fixtures (checkpoint-only DBs) don't have a ``spans``
    table; ``IF NOT EXISTS`` on the index doesn't protect against the
    underlying table being missing, so we gate the CREATE INDEX on a
    sqlite_master probe.
    """
    for table, sql in [
        (
            "spans",
            "CREATE INDEX IF NOT EXISTS idx_spans_project ON spans(project_id, start_time DESC)",
        ),
        (
            "checkpoints",
            "CREATE INDEX IF NOT EXISTS idx_checkpoints_project "
            "ON checkpoints(project_id, execution_id)",
        ),
    ]:
        rows = db.fetchall(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        )
        if rows:
            db.execute(sql)


def _v11_add_span_synced(db: SQLiteHelper) -> None:
    """Durable platform-export buffer flag on ``spans``.

    ``PlatformSpanExporter`` marks a span ``synced=1`` only after a confirmed
    2xx push to ``/public/v1/traces/ingest``; until then the row is a buffered
    re-send candidate, drained at the top of each ``export()``.

    Existing rows are backfilled to ``synced=1`` so upgrading does NOT
    retroactively back-push a user's entire local trace history on the first
    ``export()`` after the upgrade — only spans created afterwards become push
    candidates. Manual backfill of historical traces stays available via
    :meth:`fastaiagent.trace.storage.TraceData.publish`.

    Gated on the ``spans`` table existing (legacy checkpoint-only DBs don't have
    it). SQLite has no native boolean; ``INTEGER`` 0/1 matches the existing
    ``false_positive`` convention.
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='spans'")
    if not rows:
        return
    _add_column_if_missing(db, "spans", "synced", "INTEGER NOT NULL DEFAULT 0")
    # Backfill pre-existing rows as already-handled so the upgrade is silent.
    db.execute("UPDATE spans SET synced = 1 WHERE synced = 0")
    db.execute("CREATE INDEX IF NOT EXISTS idx_spans_synced ON spans(synced, start_time)")


def _v12_add_hitl_events(db: SQLiteHelper) -> None:
    """Connected-HITL event outbox (observer reporting to the Enterprise plane).

    A brand-new append-only table for pause/resolution events. The
    ``HitlEventExporter`` marks a row ``synced=1`` only after a confirmed 2xx push
    to ``/public/v1/hitl/events``; until then it is a buffered re-send candidate.

    Unlike the v11 ``spans.synced`` migration there is no backfill concern — the
    table is new, so every row starts ``synced=0`` and there is no history to
    back-push. The ``project_id`` column is created inline (this table never
    participated in the v4 ALTER/backfill). See
    :mod:`fastaiagent.trace.hitl_export`.
    """
    db.execute(
        """CREATE TABLE IF NOT EXISTS hitl_events (
            event_id    TEXT PRIMARY KEY,
            run_id      TEXT NOT NULL,
            event_type  TEXT NOT NULL,
            kind        TEXT,
            agent_id    TEXT,
            chain_id    TEXT,
            node        TEXT,
            reason_code TEXT,
            reason      TEXT,
            status      TEXT,
            resolver    TEXT,
            occurred_at TEXT,
            context     TEXT,
            project_id  TEXT NOT NULL DEFAULT '',
            synced      INTEGER NOT NULL DEFAULT 0,
            created_at  TEXT NOT NULL
        )"""
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_hitl_events_synced ON hitl_events(synced, created_at)"
    )


def _v13_add_checkpoint_synced(db: SQLiteHelper) -> None:
    """Durable platform-export buffer flag on ``checkpoints`` (WS2 durability).

    ``CheckpointExporter`` (the SDK-side outbox) replicates checkpoints to the
    plane's ``sdk_checkpoints`` and marks a row ``synced=1`` only after a confirmed
    2xx push to ``/public/v1/checkpoints/ingest``; until then it is a re-send
    candidate. Unlike traces, the checkpoint outbox has no age or count bound —
    an active/paused run's durability must not be dropped just because it is old.

    ⚠ The original wording here said un-acked rows are *never* abandoned. That was
    written before anyone considered a row the door refuses **every** time, which
    stalled the whole outbox behind it (durability audit D2). Schema v19 adds
    ``sync_error`` and the one deliberate exception; see
    :func:`_v19_add_checkpoint_sync_error`.

    Mirrors the v11 ``spans.synced`` migration: existing rows are backfilled to
    ``synced=1`` so connecting an existing project does NOT retroactively back-push
    the whole checkpoint history — only checkpoints created afterwards become push
    candidates. Gated on the ``checkpoints`` table existing.
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='checkpoints'")
    if not rows:
        return
    _add_column_if_missing(db, "checkpoints", "synced", "INTEGER NOT NULL DEFAULT 0")
    # Backfill pre-existing rows as already-handled so the upgrade is silent.
    db.execute("UPDATE checkpoints SET synced = 1 WHERE synced = 0")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_checkpoints_synced ON checkpoints(synced, created_at)"
    )


def _v19_add_checkpoint_sync_error(db: SQLiteHelper) -> None:
    """Poison-row quarantine for the checkpoint outbox (durability audit D2).

    A checkpoint the plane's ingest door refuses on **payload** grounds — a value
    longer than its column, a snapshot over the size cap — is refused the same way
    every time. ``_drain_checkpointer`` sends the oldest un-acked rows as one batch
    and stopped at the first failure while leaving them buffered, so one such row
    re-sent the same batch forever and stranded every later checkpoint of every run
    on that checkpointer. Quarantine ends that: the offending row is parked and the
    drain advances.

    ⚠ **This is the one place the outbox is deliberately lossy**, and the v13
    docstring above (written before anyone considered a permanently-poisoned row)
    overclaims when it says un-acked rows are *never* abandoned. The trade is the
    same one the plane made in ``p54t1``: one checkpoint missing from the replica
    beats every later one stranded behind it.

    ``sync_error`` is the reason, and it rides alongside ``synced = 1`` rather than
    a third state on ``synced`` itself. That is deliberate three ways: ``synced``
    already means "no longer a re-send candidate", which a quarantined row is; both
    backends' ``fetch_unsynced`` therefore need **no change** (Postgres types the
    column ``BOOLEAN``, so a sentinel value was never portable anyway); and an
    operator can still tell the two apart, because only a quarantined row carries a
    reason. ``synced = 1 AND sync_error IS NOT NULL`` is "we gave up on this one".

    No backfill: a NULL ``sync_error`` on every existing row is already correct.
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='checkpoints'")
    if not rows:
        return
    _add_column_if_missing(db, "checkpoints", "sync_error", "TEXT")


def _v20_add_checkpoint_step_type(db: SQLiteHelper) -> None:
    """What kind of boundary a checkpoint sits on (durability audit D5).

    ``llm_call`` / ``tool_call`` / ``hitl_pause`` / ``node`` / ``handoff`` /
    ``fork_origin``, and — the reason this column exists — ``run_end``.

    Until now nothing marked the END of a run, so a finished run and one that
    died the instant after its last step were byte-identical: both left a
    ``completed`` checkpoint as the newest row. The plane's console could only
    say "last step done", its ``failed`` filter could never match, and
    ``aresume`` on a run that had already finished happily re-executed it.

    The plane's wire schema has carried ``step_type`` since WS2 and caps it at
    40 characters — the SDK simply never sent it. So this column, and nothing on
    the plane, is what was missing.

    No backfill. A NULL on every existing row is honest: we genuinely do not
    know what boundary those checkpoints sat on, and guessing ``node`` would
    invent history. :func:`~fastaiagent.chain.checkpoint.is_run_end` reads NULL
    as "not a run end", which is correct for every pre-v20 row.
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='checkpoints'")
    if not rows:
        return
    _add_column_if_missing(db, "checkpoints", "step_type", "TEXT")


def _v14_add_sdk_instance(db: SQLiteHelper) -> None:
    """Stable per-install SDK instance identity (WS4 governance enrollment).

    A single-row key/value table holding a stable ``instance_id`` — a UUID minted
    once and reused across runs/processes. The connect-time governance enroll push
    (``POST /public/v1/governance/enroll``) sends this id; the plane upserts on
    ``(domain_id, project_id, instance_id)``, so it MUST be stable per install.

    Brand-new table — no backfill (the v11/v13 ``synced`` backfill concern does not
    apply). Deliberately NOT project-scoped: the *instance* is the install, which
    spans projects (the plane composes the full idempotency key from the API key's
    domain/project plus this id). One row enforced by a fixed ``id = 1`` PK so a
    re-run reads the same value rather than appending. See
    :mod:`fastaiagent._internal.instance`.
    """
    db.execute(
        """CREATE TABLE IF NOT EXISTS sdk_instance (
            id          INTEGER PRIMARY KEY CHECK (id = 1),
            instance_id TEXT NOT NULL,
            created_at  TEXT NOT NULL
        )"""
    )


def _v16_add_eval_case_error(db: SQLiteHelper) -> None:
    """Persist infra-failure detail on ``eval_cases`` (Agent CI, 1.48.0).

    ``aevaluate`` has recorded infra-errored cases (provider 500, timeout, …)
    as unscored ``EvalCaseRecord(error=…)`` since 1.31.0, but ``persist_local``
    dropped the error string — so an errored case was indistinguishable from a
    passing one in the DB and the UI rendered it as "passed". The column makes
    the error durable; ``ui/routes/evals.py::_case_outcome`` classifies any
    case with a non-empty ``error`` as ``errored`` instead of pass/fail.
    Gated on the table existing (it always does — created in v1).
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='eval_cases'")
    if not rows:
        return
    _add_column_if_missing(db, "eval_cases", "error", "TEXT")


def _v21_add_sim_case_error(db: SQLiteHelper) -> None:
    """Persist why a simulated scenario could not finish (1.78.0).

    ``simulate()`` stops a scenario whose agent paused on a turn (an approval
    policy or ``interrupt()``) and does not judge it; ``SimulationResult.error``
    says why. Without the column that reason was lost on persistence and the row
    was indistinguishable from an ordinary failed scenario. Local only —
    simulations never leave the process. Gated on the table existing.
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='sim_cases'")
    if not rows:
        return
    _add_column_if_missing(db, "sim_cases", "error", "TEXT")


def _v28_add_trace_export_pause(db: SQLiteHelper) -> None:
    """Where trace export to the plane is paused, and until when (1.94.0, S7).

    The plane answers a full monthly trace limit with ``limit_reached`` and the
    reset time (wire v1.11). One row per plane address + project holds that time,
    so a restarted process stays paused instead of sending again. Local only.
    """
    db.execute(
        """CREATE TABLE IF NOT EXISTS trace_export_pause (
            scope       TEXT PRIMARY KEY,
            resets_at   TEXT NOT NULL,
            paused_at   TEXT NOT NULL
        )"""
    )


def _v29_retire_offline_span_queue(db: SQLiteHelper) -> None:
    """Stop the plane drain from uploading offline history (1.95.0, S1).

    Before 1.95.0 every span was written ``synced=0``, connected or not, so the
    first ``connect()`` uploaded up to 7 days of traces recorded offline. A span
    is now queued only while trace export is on. The rows already queued cannot
    be told apart (offline history, or an outage backlog from a connected run),
    so all of them are marked handled, as ``_v11_add_span_synced`` did on its
    upgrade. They stay in ``local.db``; ``TraceData.publish()`` sends one on
    demand.
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='spans'")
    if rows:
        db.execute("UPDATE spans SET synced = 1 WHERE synced = 0")


def _v30_keep_unconfirmed_spans(db: SQLiteHelper) -> None:
    """Stop ``traces prune`` deleting spans the plane never received (1.97.0).

    ``synced=1`` meant both "the plane confirmed it" and "not queued": a
    local-only or offline span, one the buffer bound abandoned, and every row the
    v11 and v29 backfills marked. Prune deletes ``synced=1``, so in a project
    that never connected it deleted every trace. Unconfirmed spans are now
    ``synced=2`` (kept). The existing rows cannot be told apart, so all of them
    are kept; only spans the plane confirms from now on are pruned.
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='spans'")
    if rows:
        db.execute("UPDATE spans SET synced = 2 WHERE synced = 1")


def _v31_add_eval_case_blocked_by(db: SQLiteHelper) -> None:
    """Record which guardrail blocked an eval case's run (1.110.0).

    A guardrail block was stored as an ``error`` ("infrastructure-failed",
    unscored), so a safety eval could not count a correct block as a pass. The
    case is now scored and ``blocked_by`` names the guardrail. Existing rows stay
    as they were: an old block is still an errored case.
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='eval_cases'")
    if rows:
        _add_column_if_missing(db, "eval_cases", "blocked_by", "TEXT")


def _v32_add_eval_case_rows_and_labels(db: SQLiteHelper) -> None:
    """Which dataset row and repeat an eval case is, and a person's verdict on it (1.114.0).

    ``row_index`` / ``repeat_index`` let a ``repeats=N`` run be read back as rows.
    ``human_passed`` (1 right, 0 wrong, NULL not labelled) and ``human_note`` are
    written from the Local UI and stay local: the platform export selects its
    columns by name. Existing rows keep NULL everywhere.
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='eval_cases'")
    if rows:
        for column, kind in (
            ("row_index", "INTEGER"),
            ("repeat_index", "INTEGER"),
            ("human_passed", "INTEGER"),
            ("human_note", "TEXT"),
            ("human_labeled_at", "TEXT"),
        ):
            _add_column_if_missing(db, "eval_cases", column, kind)


def _v22_add_legacy_imports(db: SQLiteHelper) -> None:
    """Record which legacy stores have been imported into this local.db (1.79.0).

    ``fastaiagent ui`` runs the legacy migrator on every start. It copies with
    ``INSERT OR IGNORE``, so re-runs looked harmless — but a row the user deleted
    or pruned was simply copied back from the legacy file on the next start. One
    row per imported source (keyed by its resolved path) makes each import happen
    once. Local only.
    """
    db.execute(
        """CREATE TABLE IF NOT EXISTS legacy_imports (
            source      TEXT PRIMARY KEY,
            kind        TEXT NOT NULL,
            imported_at TEXT NOT NULL,
            row_count   INTEGER NOT NULL DEFAULT 0
        )"""
    )


def _v23_add_learn_extractions(db: SQLiteHelper) -> None:
    """Record which traces the learning loop has mined, per target (1.81.0).

    ``fastaiagent learn`` re-read every trace in its window on every run —
    re-billing the extraction LLM for traces it had already mined, including
    ones that yielded nothing. One row per ``(trace, scope, scope_id,
    project)`` makes a re-run skip them. Local only.
    """
    db.execute(
        """CREATE TABLE IF NOT EXISTS learn_extractions (
            trace_id     TEXT NOT NULL,
            scope        TEXT NOT NULL,
            scope_id     TEXT NOT NULL DEFAULT '',
            project_id   TEXT NOT NULL DEFAULT '',
            extracted_at REAL NOT NULL,
            fact_count   INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (trace_id, scope, scope_id, project_id)
        )"""
    )


def _v24_learned_memory_source_and_read_indexes(db: SQLiteHelper) -> None:
    """``learned_memory.source`` and the per-turn read indexes (1.82.0).

    ``source`` marks a fact the SDK learned (``"learned"``) apart from one
    written directly (``""``). Learned facts were told apart only by a trace
    id, which they lack when tracing is off — so ``max_learned_facts`` never
    counted them. Existing rows default to ``""``.

    The two partial indexes match the per-turn read — the newest active facts
    for a subject, or for a whole scope — so SQLite stops after ``limit`` rows
    instead of sorting them all. Postgres got the same pair in 1.80.0.
    """
    if not db.fetchone(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'learned_memory'"
    ):
        return  # nothing to extend: a database built without the table
    _add_column_if_missing(db, "learned_memory", "source", "TEXT NOT NULL DEFAULT ''")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_learned_memory_subject_active "
        "ON learned_memory (scope, scope_id, project_id, created_at DESC) "
        "WHERE superseded_by IS NULL"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_learned_memory_scope_active "
        "ON learned_memory (scope, project_id, created_at DESC) "
        "WHERE superseded_by IS NULL"
    )


def _v17_add_eval_run_synced(db: SQLiteHelper) -> None:
    """Durable platform-export buffer flag on ``eval_runs`` (Part D, 1.49.0).

    ``EvalRunExporter`` (the SDK-side outbox) pushes Agent-CI verdicts to the plane's
    ``sdk_eval_runs`` and marks a row ``synced=1`` only after a confirmed 2xx to
    ``/public/v1/eval/runs/ingest``; until then it is a re-send candidate.

    Mirrors v11 (spans) / v13 (checkpoints): existing rows are backfilled to
    ``synced=1`` so connecting an existing project does NOT retroactively push the
    whole local eval history — only runs created afterwards become push candidates.

    Indexed on ``started_at`` rather than ``created_at``: ``eval_runs`` has no
    ``created_at`` column (its timestamps are ``started_at`` / ``finished_at``).
    """
    rows = db.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name='eval_runs'")
    if not rows:
        return
    _add_column_if_missing(db, "eval_runs", "synced", "INTEGER NOT NULL DEFAULT 0")
    # Backfill pre-existing rows as already-handled so the upgrade is silent.
    db.execute("UPDATE eval_runs SET synced = 1 WHERE synced = 0")
    # The drain orders by ``started_at``, but don't assume it exists: partial /
    # hand-rolled eval_runs tables in the wild predate it, and a migration must
    # never fail on a table shape it didn't create.
    columns = {r["name"] for r in db.fetchall("PRAGMA table_info(eval_runs)")}
    if "started_at" in columns:
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_eval_runs_synced ON eval_runs(synced, started_at)"
        )
    else:
        db.execute("CREATE INDEX IF NOT EXISTS idx_eval_runs_synced ON eval_runs(synced)")


def _v18_add_guardrail_action_columns(db: SQLiteHelper) -> None:
    """Carry the wire-v1.9 guardrail fields into the Local UI (1.57.0).

    ``outcome`` alone can no longer describe what happened: a failure may now
    warn, mask, override or re-ask instead of blocking, and two rules with the
    same outcome can have arrived there very differently — a ``mask`` that found
    nothing to redact blocks, and so does an errored ``warn``. ``action`` records
    what the rule was configured to cost and ``action_taken`` what it actually
    did; the pair is what makes an over-blocking rule visible.

    ``severity`` and ``floor`` change no behaviour. They are shown because
    "critical" and "this is the organisation baseline, not your team's rule to
    argue with" are useful context in a local run.

    Gated on the table existing (it always does — created in v1).
    """
    rows = db.fetchall(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='guardrail_events'"
    )
    if not rows:
        return
    _add_column_if_missing(db, "guardrail_events", "action", "TEXT")
    _add_column_if_missing(db, "guardrail_events", "action_taken", "TEXT")
    _add_column_if_missing(db, "guardrail_events", "severity", "TEXT")
    _add_column_if_missing(db, "guardrail_events", "floor", "INTEGER DEFAULT 0")


def _v25_guardrail_event_truth(db: SQLiteHelper) -> None:
    """A guardrail event says what the check did to the run (1.89.0).

    ``outcome`` described the verdict, not the run: a re-ask was ``blocked``, an
    observe-only mask ``filtered`` though nothing was applied, and a rewrite the
    caller then refused left no record of the block. The new columns:

    * ``effect`` — what happened to the run (``none``, ``warned``,
      ``rewritten``, ``reasked``, ``blocked``, ``observed``, ``unchecked``).
      NULL on rows written before 1.89.0, which the UI shows as legacy.
    * ``rule`` — a JSON snapshot of the rule as it ran (no credentials).
    * ``latency_ms`` — the check's own duration.
    * ``judged_ref`` — the text the rule judged, in ``guardrail_payloads``,
      shared by every rule that judged the same text.
    * ``guardrail_span_id`` — the rule's own span, for the trace view.
    * ``batch_id`` / ``attempt`` — one position pass, and the re-ask attempt.
    * ``final_reason`` — why a rewrite or re-ask ended in a block.

    All nullable, so an older SDK's explicit-column INSERT still works on a v25
    database. Nothing here is exported.
    """
    if not db.fetchone(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='guardrail_events'"
    ):
        return
    for column, ddl in (
        ("effect", "TEXT"),
        ("rule", "TEXT"),
        ("latency_ms", "INTEGER"),
        ("judged_ref", "TEXT"),
        ("guardrail_span_id", "TEXT"),
        ("batch_id", "TEXT"),
        ("attempt", "INTEGER"),
        ("final_reason", "TEXT"),
    ):
        _add_column_if_missing(db, "guardrail_events", column, ddl)
    db.execute(
        """CREATE TABLE IF NOT EXISTS guardrail_payloads (
            payload_id TEXT PRIMARY KEY,
            text       TEXT NOT NULL,
            created_at TEXT
        )"""
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_guardrail_events_batch ON guardrail_events(batch_id)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_guardrail_events_span "
        "ON guardrail_events(guardrail_span_id)"
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_guardrail_events_ts ON guardrail_events(timestamp)")


def _v26_eval_case_metrics(db: SQLiteHelper) -> None:
    """Case-level eval numbers, the run's kind, and multimodal media (1.89.0).

    ``eval_runs.pass_*`` counted **verdicts** (one per scorer per case), and
    every reader showed it as if it were cases: a 5-case run with one agent
    error read "83%, 20 passed". The case columns hold case outcomes; the
    ``pass_*`` columns now count applicable verdicts only. Rows written before
    1.89.0 keep their ``pass_*`` values (``summary_version`` NULL marks them) and
    have their case columns backfilled here from ``eval_cases``.

    ``kind`` says what produced a run (evaluate, cli, pytest, optimize, ui,
    ui-echo), backfilled where it can be inferred. ``eval_case_media`` holds a
    thumbnail per image/PDF in a case, which is now stored as a descriptor
    instead of its bytes. ``eval_cases.scoring_trace_id`` links a case to the
    trace of its judge calls.
    """
    tables = {r["name"] for r in db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")}
    if "eval_runs" in tables:
        for column, ddl in (
            ("kind", "TEXT"),
            ("summary_version", "INTEGER"),
            ("case_count", "INTEGER"),
            ("case_pass_count", "INTEGER"),
            ("case_fail_count", "INTEGER"),
            ("case_error_count", "INTEGER"),
            ("case_pass_rate", "REAL"),
            ("check_error_count", "INTEGER"),
            ("check_skip_count", "INTEGER"),
        ):
            _add_column_if_missing(db, "eval_runs", column, ddl)
        columns = {r["name"] for r in db.fetchall("PRAGMA table_info(eval_runs)")}
        if "started_at" in columns:
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_eval_runs_kind_started "
                "ON eval_runs(kind, started_at)"
            )
    if "eval_cases" in tables:
        _add_column_if_missing(db, "eval_cases", "scoring_trace_id", "TEXT")
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_eval_cases_scoring_trace "
            "ON eval_cases(scoring_trace_id)"
        )
    db.execute(
        """CREATE TABLE IF NOT EXISTS eval_case_media (
            case_id    TEXT NOT NULL,
            idx        INTEGER NOT NULL,
            media_type TEXT,
            size_bytes INTEGER,
            sha256     TEXT,
            thumbnail  BLOB,
            meta       TEXT,
            project_id TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (case_id, idx)
        )"""
    )
    if "eval_runs" in tables and "eval_cases" in tables:
        _backfill_eval_case_metrics(db, tables)


def _backfill_eval_case_metrics(db: SQLiteHelper, tables: set[str]) -> None:
    """Fill the case columns (and ``kind`` where inferable) of pre-1.89.0 runs."""
    import json as _json

    from fastaiagent.eval.compare import summarize_cases

    runs = db.fetchall(
        "SELECT run_id, run_name, agent_name FROM eval_runs WHERE case_count IS NULL"
    )
    if not runs:
        return
    optimize_ids: set[str] = set()
    if "optimize_iterations" in tables:
        optimize_ids |= {
            r["eval_run_id"]
            for r in db.fetchall("SELECT eval_run_id FROM optimize_iterations")
            if r.get("eval_run_id")
        }
    if "optimize_runs" in tables:
        cols = {r["name"] for r in db.fetchall("PRAGMA table_info(optimize_runs)")}
        for col in ("baseline_eval_run_id", "best_eval_run_id"):
            if col in cols:
                optimize_ids |= {
                    r[col] for r in db.fetchall(f"SELECT {col} FROM optimize_runs") if r.get(col)
                }
    for run in runs:
        cases = []
        for c in db.fetchall(
            "SELECT error, per_scorer FROM eval_cases WHERE run_id = ?", (run["run_id"],)
        ):
            try:
                per = _json.loads(c.get("per_scorer") or "{}")
            except (ValueError, TypeError):
                per = {}
            cases.append({"error": c.get("error"), "per_scorer": per})
        s = summarize_cases(cases)
        kind = None
        if run.get("agent_name") == "editor-echo":
            kind = "ui-echo"
        elif run["run_id"] in optimize_ids:
            kind = "optimize"
        elif (run.get("run_name") or "").startswith("pytest::"):
            kind = "pytest"
        db.execute(
            """UPDATE eval_runs SET case_count = ?, case_pass_count = ?, case_fail_count = ?,
                   case_error_count = ?, case_pass_rate = ?, kind = COALESCE(kind, ?)
               WHERE run_id = ?""",
            (
                s["case_count"],
                s["case_pass_count"],
                s["case_fail_count"],
                s["case_error_count"],
                s["case_pass_rate"],
                kind,
                run["run_id"],
            ),
        )


_MIGRATIONS: dict[int, list[_Step]] = {
    1: [
        # Trace spans (moved from traces.db).
        """CREATE TABLE IF NOT EXISTS spans (
            span_id        TEXT PRIMARY KEY,
            trace_id       TEXT NOT NULL,
            parent_span_id TEXT,
            name           TEXT,
            start_time     TEXT,
            end_time       TEXT,
            status         TEXT DEFAULT 'OK',
            attributes     TEXT DEFAULT '{}',
            events         TEXT DEFAULT '[]'
        )""",
        "CREATE INDEX IF NOT EXISTS idx_spans_trace_id   ON spans (trace_id)",
        "CREATE INDEX IF NOT EXISTS idx_spans_start_time ON spans (start_time)",
        # Chain checkpoints (moved from checkpoints.db).
        """CREATE TABLE IF NOT EXISTS checkpoints (
            id                 TEXT PRIMARY KEY,
            chain_name         TEXT NOT NULL,
            execution_id       TEXT NOT NULL,
            node_id            TEXT NOT NULL,
            node_index         INTEGER,
            status             TEXT DEFAULT 'completed',
            state_snapshot     TEXT DEFAULT '{}',
            node_input         TEXT DEFAULT '{}',
            node_output        TEXT DEFAULT '{}',
            iteration          INTEGER DEFAULT 0,
            iteration_counters TEXT DEFAULT '{}',
            created_at         TEXT
        )""",
        "CREATE INDEX IF NOT EXISTS idx_cp_exec ON checkpoints (execution_id)",
        # Prompt registry (replaces YAML).
        """CREATE TABLE IF NOT EXISTS prompts (
            slug           TEXT PRIMARY KEY,
            description    TEXT,
            tags           TEXT,
            latest_version TEXT,
            created_at     TEXT,
            updated_at     TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS prompt_versions (
            slug       TEXT NOT NULL,
            version    TEXT NOT NULL,
            template   TEXT,
            variables  TEXT,
            fragments  TEXT,
            metadata   TEXT,
            created_at TEXT,
            created_by TEXT,
            PRIMARY KEY (slug, version),
            FOREIGN KEY (slug) REFERENCES prompts(slug)
        )""",
        """CREATE TABLE IF NOT EXISTS prompt_aliases (
            slug    TEXT NOT NULL,
            alias   TEXT NOT NULL,
            version TEXT NOT NULL,
            PRIMARY KEY (slug, alias),
            FOREIGN KEY (slug) REFERENCES prompts(slug)
        )""",
        """CREATE TABLE IF NOT EXISTS prompt_fragments (
            name       TEXT PRIMARY KEY,
            content    TEXT,
            created_at TEXT,
            updated_at TEXT
        )""",
        # Eval runs + cases.
        """CREATE TABLE IF NOT EXISTS eval_runs (
            run_id        TEXT PRIMARY KEY,
            run_name      TEXT,
            dataset_name  TEXT,
            agent_name    TEXT,
            agent_version TEXT,
            scorers       TEXT,
            started_at    TEXT,
            finished_at   TEXT,
            pass_count    INTEGER,
            fail_count    INTEGER,
            pass_rate     REAL,
            metadata      TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS eval_cases (
            case_id         TEXT PRIMARY KEY,
            run_id          TEXT NOT NULL,
            ordinal         INTEGER,
            input           TEXT,
            expected_output TEXT,
            actual_output   TEXT,
            trace_id        TEXT,
            per_scorer      TEXT,
            FOREIGN KEY (run_id) REFERENCES eval_runs(run_id)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_eval_cases_run_id ON eval_cases(run_id)",
        # Guardrail events.
        """CREATE TABLE IF NOT EXISTS guardrail_events (
            event_id       TEXT PRIMARY KEY,
            trace_id       TEXT,
            span_id        TEXT,
            guardrail_name TEXT,
            guardrail_type TEXT,
            position       TEXT,
            outcome        TEXT,
            score          REAL,
            message        TEXT,
            agent_name     TEXT,
            timestamp      TEXT,
            metadata       TEXT
        )""",
        "CREATE INDEX IF NOT EXISTS idx_guardrail_events_trace_id ON guardrail_events(trace_id)",
        "CREATE INDEX IF NOT EXISTS idx_guardrail_events_agent ON guardrail_events(agent_name)",
        "CREATE INDEX IF NOT EXISTS idx_guardrail_events_rule ON guardrail_events(guardrail_name)",
        # UI view-state.
        """CREATE TABLE IF NOT EXISTS trace_notes (
            trace_id   TEXT PRIMARY KEY,
            note       TEXT,
            updated_at TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS trace_favorites (
            trace_id   TEXT PRIMARY KEY,
            created_at TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS saved_filters (
            id         TEXT PRIMARY KEY,
            name       TEXT,
            filters    TEXT,
            created_at TEXT
        )""",
    ],
    2: [
        # v1.0 durability — extend `checkpoints` and add new tables.
        _v2_add_checkpoint_columns,
        # Backfill checkpoint_id for existing rows so older executions stay
        # resumable through the new SQLiteCheckpointer.
        "UPDATE checkpoints SET checkpoint_id = id WHERE checkpoint_id IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_cp_checkpoint_id ON checkpoints(checkpoint_id)",
        # Partial index for the failure / interrupt list views (Approvals,
        # Failed Executions). Cheap to maintain and dramatically narrows the
        # scan when most rows are 'completed'.
        "CREATE INDEX IF NOT EXISTS idx_cp_status_problem"
        " ON checkpoints(status) WHERE status IN ('failed','interrupted')",
        # Idempotency cache for the @idempotent decorator (Phase 3).
        """CREATE TABLE IF NOT EXISTS idempotency_cache (
            execution_id TEXT NOT NULL,
            function_key TEXT NOT NULL,
            result       TEXT NOT NULL,
            created_at   TEXT NOT NULL,
            PRIMARY KEY (execution_id, function_key)
        )""",
        # Pending interrupts for the /approvals UI and resume coordination.
        """CREATE TABLE IF NOT EXISTS pending_interrupts (
            execution_id TEXT NOT NULL PRIMARY KEY,
            chain_name   TEXT NOT NULL,
            node_id      TEXT NOT NULL,
            reason       TEXT NOT NULL,
            context      TEXT NOT NULL,
            agent_path   TEXT,
            created_at   TEXT NOT NULL
        )""",
    ],
    3: [
        # Multimodal attachments. Span ``attributes`` JSON only stores
        # metadata + thumbnails; full bytes live here so the trace DB
        # doesn't balloon. ``thumbnail`` is always populated; ``full_data``
        # only when ``fastaiagent.config.trace_full_images`` is True.
        """CREATE TABLE IF NOT EXISTS trace_attachments (
            attachment_id  TEXT PRIMARY KEY,
            trace_id       TEXT NOT NULL,
            span_id        TEXT NOT NULL,
            media_type     TEXT NOT NULL,
            size_bytes     INTEGER NOT NULL,
            thumbnail      BLOB,
            full_data      BLOB,
            metadata_json  TEXT DEFAULT '{}',
            created_at     TEXT NOT NULL
        )""",
        """CREATE INDEX IF NOT EXISTS idx_trace_attachments_span
            ON trace_attachments(trace_id, span_id)""",
    ],
    4: [
        # Project scoping. Every UI-visible record gets a project_id stamp
        # so the same Postgres can host multiple projects without
        # cross-contamination. SQLite gets the column too — redundant for
        # one-DB-per-project use but lets data carry its project across
        # SQLite → Postgres migration.
        _v4_add_project_id_columns,
        _v4_backfill_project_id,
        # Per-project hot-path indexes. Gated on the underlying table
        # existing — legacy DBs (e.g. checkpoint-only fixtures) might
        # not have a ``spans`` table at all, and ``IF NOT EXISTS`` on
        # the index doesn't protect against the table being missing.
        _v4_create_project_indexes,
    ],
    5: [
        # Sprint 2 — Guardrail Event Detail. The "Mark as false positive"
        # button records its annotation directly on the existing event
        # row (rather than a side table) so historical data remains
        # editable in place and so the list endpoint can filter on
        # ``false_positive`` without a join.
        _v5_add_false_positive_columns,
    ],
    6: [
        # Sprint 3 — Richer Trace Filtering.
        #
        # 1. ``span_fts`` (FTS5 virtual table) + sync triggers + bulk
        #    backfill so ``/api/traces?q=...`` matches against extracted
        #    LLM prompt/response text instead of LIKE on JSON blobs.
        # 2. Project-scope the v1 ``saved_filters`` table so the new
        #    ``/api/filter-presets`` endpoints can be project-isolated
        #    without a parallel table.
        _v6_add_span_fts,
        _v6_add_saved_filters_project,
    ],
    7: [
        # Sprint 4 — Universal harness external-agent registry.
        #
        # Written by the framework integrations' ``register_agent()``. Unused
        # since 1.96.0 removed them; the tables stay because a migration is
        # history.
        """CREATE TABLE IF NOT EXISTS external_agents (
            name           TEXT PRIMARY KEY,
            framework      TEXT NOT NULL,
            model          TEXT,
            provider       TEXT,
            system_prompt  TEXT,
            topology_json  TEXT DEFAULT '{}',
            metadata_json  TEXT DEFAULT '{}',
            created_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL,
            project_id     TEXT NOT NULL DEFAULT ''
        )""",
        """CREATE TABLE IF NOT EXISTS external_agent_attachments (
            attachment_id  TEXT PRIMARY KEY,
            agent_name     TEXT NOT NULL,
            kind           TEXT NOT NULL,
            ref_name       TEXT NOT NULL,
            position       TEXT,
            version        TEXT,
            metadata_json  TEXT DEFAULT '{}',
            created_at     TEXT NOT NULL,
            project_id     TEXT NOT NULL DEFAULT ''
        )""",
        "CREATE INDEX IF NOT EXISTS idx_ext_agents_framework ON external_agents(framework)",
        "CREATE INDEX IF NOT EXISTS idx_ext_attach_agent ON external_agent_attachments(agent_name)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_ext_attach "
        "ON external_agent_attachments(agent_name, kind, ref_name, position)",
    ],
    8: [
        # Trace Learning Loop — durable per-user/per-project/per-agent facts
        # extracted offline from completed traces by ``fastaiagent learn``.
        # Re-injected into future runs via ``PersistentFactBlock``. The
        # ``superseded_by`` chain encodes conflict-resolution by recency
        # (newest fact wins; older row marks itself superseded), so we keep
        # the audit trail rather than deleting.
        """CREATE TABLE IF NOT EXISTS learned_memory (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            scope           TEXT NOT NULL,
            scope_id        TEXT NOT NULL DEFAULT '',
            fact            TEXT NOT NULL,
            source_trace_id TEXT,
            confidence      REAL DEFAULT 1.0,
            created_at      REAL NOT NULL,
            superseded_by   INTEGER,
            project_id      TEXT NOT NULL DEFAULT '',
            UNIQUE(scope, scope_id, fact, project_id)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_learned_memory_scope "
        "ON learned_memory(scope, scope_id, project_id)",
        "CREATE INDEX IF NOT EXISTS idx_learned_memory_created ON learned_memory(created_at)",
    ],
    9: [
        # Agent simulation runs + per-scenario cases. Mirrors the eval_runs /
        # eval_cases pair: ``simulate()`` writes one ``sim_runs`` row and one
        # ``sim_cases`` row per scenario. The transcript + per-criterion
        # verdicts are stored as JSON on the case row (like eval_cases.per_scorer)
        # so the surface stays two tables and reuses the evals rendering pattern.
        """CREATE TABLE IF NOT EXISTS sim_runs (
            run_id         TEXT PRIMARY KEY,
            run_name       TEXT,
            agent_name     TEXT,
            scenario_count INTEGER,
            pass_count     INTEGER,
            fail_count     INTEGER,
            pass_rate      REAL,
            started_at     TEXT,
            finished_at    TEXT,
            metadata       TEXT,
            project_id     TEXT NOT NULL DEFAULT ''
        )""",
        """CREATE TABLE IF NOT EXISTS sim_cases (
            case_id       TEXT PRIMARY KEY,
            run_id        TEXT NOT NULL,
            ordinal       INTEGER,
            scenario_name TEXT,
            passed        INTEGER,
            criteria      TEXT,          -- JSON: {"success": [...], "failure": [...]}
            per_criterion TEXT,          -- JSON: [{"criterion","kind","passed","reason"}]
            transcript    TEXT,          -- JSON: [{"turn_index","role","content","trace_id"}]
            trace_id      TEXT,          -- root simulation trace
            project_id    TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (run_id) REFERENCES sim_runs(run_id)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_sim_cases_run ON sim_cases(run_id, project_id)",
    ],
    10: [
        # Widen full-text search. The v6 triggers indexed only
        # gen_ai.prompt/response.text — keys native spans don't populate — so the
        # search box matched span names only. Rebuild the FTS triggers + content
        # over agent.input/output, gen_ai.request.messages, and tool.args/result
        # so /api/traces?q=... matches real inputs and outputs.
        _v10_widen_span_fts,
    ],
    11: [
        # Durable platform-export buffer. Add a ``synced`` flag to ``spans`` so
        # PlatformSpanExporter can buffer un-acked spans across an outage and
        # re-drain them on the next successful export. Existing rows are
        # backfilled to synced=1 so the upgrade doesn't back-push history.
        _v11_add_span_synced,
    ],
    12: [
        # Connected-HITL event outbox. New append-only ``hitl_events`` table so
        # HitlEventExporter can buffer pause/resolution events and re-drain them
        # to /public/v1/hitl/events across an outage. New table — no backfill.
        _v12_add_hitl_events,
    ],
    13: [
        # Durable checkpoint-replication buffer (WS2). Add a ``synced`` flag to
        # ``checkpoints`` so CheckpointExporter can buffer un-acked checkpoints and
        # re-drain them to /public/v1/checkpoints/ingest. Non-lossy: never abandoned.
        # Existing rows backfilled to synced=1 so the upgrade doesn't back-push.
        _v13_add_checkpoint_synced,
    ],
    14: [
        # Stable per-install SDK instance id for WS4 governance enrollment. New
        # single-row ``sdk_instance`` table — no backfill. The connect-time enroll
        # push sends this id so the plane upserts coverage idempotently.
        _v14_add_sdk_instance,
    ],
    15: [
        # Optimize-loop persistence (P4). Mirrors the eval_runs / eval_cases and
        # sim_runs / sim_cases pairs: ``OptimizationReport.persist_local()`` writes
        # one ``optimize_runs`` row and one ``optimize_iterations`` row per
        # trajectory point. Iterations carry ``eval_run_id`` — a link into the
        # ``eval_runs`` row each candidate already produced via aevaluate(persist=),
        # so the UI drills down into existing eval data with no duplicate storage.
        """CREATE TABLE IF NOT EXISTS optimize_runs (
            run_id                 TEXT PRIMARY KEY,
            run_name               TEXT,
            agent_name             TEXT,
            baseline_score         REAL,
            best_score             REAL,
            holdout_baseline_score REAL,
            holdout_best_score     REAL,
            reverted               INTEGER,
            stopped_reason         TEXT,
            seed                   INTEGER,
            levers                 TEXT,    -- JSON: ["instructions", ...]
            config                 TEXT,    -- JSON: serialized OptimizeConfig
            best_candidate         TEXT,    -- JSON: winning Candidate (reproducibility)
            baseline_eval_run_id   TEXT,    -- link into eval_runs
            best_eval_run_id       TEXT,    -- link into eval_runs
            iteration_count        INTEGER,
            started_at             TEXT,
            finished_at            TEXT,
            metadata               TEXT,
            project_id             TEXT NOT NULL DEFAULT ''
        )""",
        """CREATE TABLE IF NOT EXISTS optimize_iterations (
            iteration_id  TEXT PRIMARY KEY,
            run_id        TEXT NOT NULL,
            ordinal       INTEGER,
            iteration     INTEGER,
            lever         TEXT,
            candidate_id  TEXT,
            dev_score     REAL,
            accepted      INTEGER,
            skipped       INTEGER,
            rationale     TEXT,
            eval_run_id   TEXT,    -- link into eval_runs (the candidate's eval)
            project_id    TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (run_id) REFERENCES optimize_runs(run_id)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_optimize_iter_run "
        "ON optimize_iterations(run_id, project_id)",
    ],
    16: [
        # Agent CI (1.48.0): make infra-errored eval cases durable so they can't
        # masquerade as passing in the DB/UI. See _v16_add_eval_case_error.
        _v16_add_eval_case_error,
    ],
    17: [
        # Part D (1.49.0): durable platform-export buffer for Agent-CI verdicts.
        # Adds ``synced`` to eval_runs so EvalRunExporter can buffer un-acked runs
        # across an outage. Existing rows backfilled to 1 — no back-push of history.
        _v17_add_eval_run_synced,
    ],
    18: [
        # Guardrail actions (1.57.0): what a failure cost, not just that it
        # failed. See _v18_add_guardrail_action_columns.
        _v18_add_guardrail_action_columns,
    ],
    19: [
        # Durability audit D2: poison-row quarantine for the checkpoint outbox.
        # Adds ``sync_error`` so a row the ingest door refuses on payload grounds
        # can be parked with its reason instead of head-of-line blocking every
        # later checkpoint on that checkpointer. See
        # _v19_add_checkpoint_sync_error.
        _v19_add_checkpoint_sync_error,
    ],
    20: [
        # Durability audit D5: a run-end marker. Adds ``step_type`` so a
        # finished run stops looking identical to one that died right after its
        # last step. See _v20_add_checkpoint_step_type.
        _v20_add_checkpoint_step_type,
    ],
    21: [
        # 1.78.0: a simulated scenario that paused is recorded as errored, not
        # as a judged conversation. See _v21_add_sim_case_error.
        _v21_add_sim_case_error,
    ],
    22: [
        # 1.79.0: each legacy store is imported once, so a pruned row is not
        # copied back on the next `fastaiagent ui` start. See _v22_add_legacy_imports.
        _v22_add_legacy_imports,
    ],
    23: [
        # 1.81.0: the learning loop records each trace it mines, so a re-run
        # skips it. See _v23_add_learn_extractions.
        _v23_add_learn_extractions,
    ],
    24: [
        # 1.82.0: learned facts are marked learned, and the per-turn fact read
        # has matching indexes. See _v24_learned_memory_source_and_read_indexes.
        _v24_learned_memory_source_and_read_indexes,
    ],
    25: [
        # 1.89.0: a guardrail event records what the check did to the run, the
        # text it judged and the rule as it ran. See _v25_guardrail_event_truth.
        _v25_guardrail_event_truth,
    ],
    26: [
        # 1.89.0: case-level eval numbers, run kinds and case media. See
        # _v26_eval_case_metrics.
        _v26_eval_case_metrics,
    ],
    27: [
        # 1.91.0 (X19): reindex a span only when a searched column changes.
        _v27_scope_span_fts_update_trigger,
    ],
    28: [
        # 1.94.0 (S7): trace export paused at the plane's monthly limit.
        _v28_add_trace_export_pause,
    ],
    29: [
        # 1.95.0 (S1): offline spans are no longer queued for the plane.
        _v29_retire_offline_span_queue,
    ],
    30: [
        # 1.97.0: spans the plane never confirmed are kept by ``traces prune``.
        _v30_keep_unconfirmed_spans,
    ],
    31: [
        # 1.110.0: the guardrail that blocked an eval case's run.
        _v31_add_eval_case_blocked_by,
    ],
    32: [
        # 1.114.0: an eval case's row and repeat, and a person's verdict on it.
        _v32_add_eval_case_rows_and_labels,
    ],
    33: [
        # 1.115.0: search every saved input, output and tool error, in any language.
        _index_span_text,
    ],
}


def init_local_db(db_path: str | Path | None = None) -> SQLiteHelper:
    """Open ``local.db`` and run any outstanding migrations.

    Returns a ready-to-use ``SQLiteHelper`` pointed at ``db_path`` (or the
    configured ``local_db_path``). Safe to call multiple times — migrations are
    idempotent and gated on ``PRAGMA user_version``.
    """
    resolved = str(db_path) if db_path is not None else get_config().local_db_path
    db = SQLiteHelper(resolved)
    _run_migrations(db)
    return db


def _run_migrations(db: SQLiteHelper) -> None:
    """Apply outstanding migrations, atomically with respect to other processes.

    The version check and the schema change have to be one step. They were two,
    and every statement autocommitted — so a second process could read
    ``user_version``, decide a migration was outstanding, and then collide with
    the schema this one had already changed. It surfaced as
    ``sqlite3.OperationalError: trigger spans_fts_ai already exists`` and is
    reachable in the ordinary local setup, where the UI server and an agent run
    share one ``local.db``.

    ``exclusive()`` takes SQLite's write lock up front and re-reads the version
    inside it, so the loser of the race sees the winner's finished work and does
    nothing. The ``IF NOT EXISTS`` guards on the triggers are the second layer —
    they make each step survive being applied twice, which keeps a database
    written by an older SDK recoverable.
    """
    # Rebuilding the search index (v33) takes about 15 seconds per GB. A process that
    # finds the file being upgraded waits for that, not the usual 5 seconds.
    outdated = _get_user_version(db) < CURRENT_SCHEMA_VERSION
    if outdated:
        db.execute("PRAGMA busy_timeout=120000")
    with db.exclusive():
        current = _get_user_version(db)
        for version in sorted(_MIGRATIONS):
            if version <= current:
                continue
            for step in _MIGRATIONS[version]:
                if isinstance(step, str):
                    db.execute(step)
                else:
                    step(db)
            _set_user_version(db, version)
    if outdated:
        db.execute("PRAGMA busy_timeout=5000")


def _get_user_version(db: SQLiteHelper) -> int:
    row = db.fetchone("PRAGMA user_version")
    if not row:
        return 0
    return int(next(iter(row.values())))


def _set_user_version(db: SQLiteHelper, version: int) -> None:
    # PRAGMA does not accept parameter binding — inline an int we control.
    db.execute(f"PRAGMA user_version = {int(version)}")
