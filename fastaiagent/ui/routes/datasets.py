"""Eval Dataset Editor endpoints (Sprint 3).

JSONL files in ``<db_dir>/datasets/`` are the source of truth — same
files :py:meth:`Dataset.from_jsonl` already loads. This router exposes
CRUD over those files plus image upload + import/export so the local UI
can drive curation without a script-edit-rerun loop.

Whole-file rewrites on every mutation. Datasets are typically
≤ 1000 cases; atomic ``write+os.replace`` keeps the file consistent
even if the process dies mid-edit.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from fastaiagent.ui.deps import get_context, require_session

router = APIRouter(prefix="/api/datasets", tags=["datasets"])


# ---------------------------------------------------------------------------
# Path resolution + validation
# ---------------------------------------------------------------------------

# Same regex as the Playground's ``save-as-eval`` so the two surfaces stay
# consistent. Bars path-traversal (``../`` can't match), bars whitespace,
# bars dots — keeping the filename to a known-safe shape.
_DATASET_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]+$")


def _datasets_dir(db_path: str) -> Path:
    """Resolve the project's ``datasets/`` directory.

    Mirrors :func:`fastaiagent.ui.routes.playground._datasets_dir` so
    Playground "Save as eval case" writes and the editor read/write the
    same files. Falls back to ``./.fastaiagent/datasets`` when the
    configured DB doesn't sit under a ``.fastaiagent`` directory (test
    fixtures with ad-hoc paths).
    """
    db = Path(db_path)
    if db.parent.name == ".fastaiagent":
        return db.parent / "datasets"
    return Path.cwd() / ".fastaiagent" / "datasets"


def _validate_name(name: str) -> str:
    if not _DATASET_NAME_RE.match(name):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "dataset name must match [A-Za-z0-9_-]+ (no slashes, dots, spaces)",
        )
    return name


def _dataset_path(db_path: str, name: str) -> Path:
    return _datasets_dir(db_path) / f"{_validate_name(name)}.jsonl"


def _images_dir(db_path: str, name: str) -> Path:
    """Per-dataset image directory: ``<datasets>/images/<name>/``.

    Per-dataset rather than shared so deleting a dataset can also clean
    up its images without orphaning anyone else's. The JSONL stores
    image paths as ``images/<name>/<file>`` (relative to the JSONL's
    parent), which is what :func:`Dataset._resolve_multimodal_part`
    walks.
    """
    return _datasets_dir(db_path) / "images" / _validate_name(name)


def _safe_image_name(filename: str) -> str:
    """Strip an uploaded filename to a safe basename.

    NFKD-normalise, drop non-ASCII, restrict to ``[A-Za-z0-9._-]``, and
    fall back to a uuid if the result is empty. This blocks both path
    traversal (``..``) and weird unicode names.
    """
    base = Path(filename or "").name
    if not base:
        base = uuid.uuid4().hex
    base = unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode()
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    base = base.strip("._") or uuid.uuid4().hex
    return base


# ---------------------------------------------------------------------------
# JSONL read / write
# ---------------------------------------------------------------------------


class CaseRow(BaseModel):
    """One eval case as the UI sees it.

    ``index`` is the row's position in the JSONL — it changes on
    insert/delete. ``input`` can be a plain string or a list of typed
    parts (``[{"type": "image", "path": "..."}]``) for multimodal
    cases.
    """

    index: int
    input: Any
    expected_output: Any | None = None
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    extra: dict[str, Any] = Field(default_factory=dict)
    """Every other field of the row, kept as it is (1.89.0):
    ``expected_trajectory``, ``expected_tool_calls``, ``expected_steps``,
    ``context``, a replay's ``source_trace_id``, curation fields. The file is
    rewritten on every add, edit or delete, and these were dropped from every
    row each time."""


class DatasetSummary(BaseModel):
    name: str
    case_count: int
    modified_at: str
    created_at: str
    has_multimodal: bool = False


class DatasetDetail(BaseModel):
    name: str
    cases: list[CaseRow]


class CreateDatasetBody(BaseModel):
    name: str


class CaseBody(BaseModel):
    """Body for ``POST /cases`` and ``PUT /cases/{index}``.

    ``expected`` is accepted as an alias for ``expected_output`` to keep
    files written by hand (the spec format) compatible with files
    written by the Playground (which uses ``expected_output``).
    """

    input: Any
    expected_output: Any | None = None
    expected: Any | None = None
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    extra: dict[str, Any] | None = None
    """The row's other fields. ``None`` (the default) keeps the existing row's
    on an edit; a dict replaces them."""


def _normalise_case(raw: dict[str, Any], index: int) -> CaseRow:
    """Map a JSONL line dict onto the public ``CaseRow`` shape.

    Accepts both ``expected`` and ``expected_output`` keys for
    backwards compatibility with hand-edited files (per spec) and
    Playground-written files (existing convention).
    """
    expected = raw.get("expected_output", raw.get("expected"))
    tags = raw.get("tags") or []
    if not isinstance(tags, list):
        tags = []
    metadata = raw.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = {}
    return CaseRow(
        index=index,
        input=raw.get("input"),
        expected_output=expected,
        tags=[str(t) for t in tags],
        metadata=metadata,
        extra={k: v for k, v in raw.items() if k not in _MODELLED_KEYS},
    )


#: Row keys the editor models; everything else is carried in ``extra``.
_MODELLED_KEYS = frozenset({"input", "expected_output", "expected", "tags", "metadata"})
_EXTRA_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")


def _clean_extra(extra: dict[str, Any]) -> dict[str, Any]:
    bad = [k for k in extra if k in _MODELLED_KEYS or not _EXTRA_KEY.match(str(k))]
    if bad:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"extra cannot set {', '.join(sorted(map(str, bad)))}: use the case's own fields",
        )
    return extra


def _looks_multimodal(value: Any) -> bool:
    if isinstance(value, list):
        return any(
            isinstance(p, dict) and p.get("type") in {"image", "pdf"}
            for p in value
        )
    return False


def _read_dataset(path: Path) -> list[CaseRow]:
    """Parse a JSONL file into ``CaseRow``s. Empty/missing → ``[]``."""
    if not path.exists():
        return []
    rows: list[CaseRow] = []
    with path.open("r", encoding="utf-8") as f:
        for i, line in enumerate(f):
            line = line.strip()
            if not line:
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError as exc:
                raise HTTPException(
                    status.HTTP_500_INTERNAL_SERVER_ERROR,
                    f"dataset {path.name} has malformed JSONL on line {i + 1}: {exc.msg}",
                ) from exc
            if not isinstance(raw, dict) or "input" not in raw:
                raise HTTPException(
                    status.HTTP_500_INTERNAL_SERVER_ERROR,
                    f"dataset {path.name} line {i + 1}: each line must be a JSON "
                    "object with an 'input' field",
                )
            rows.append(_normalise_case(raw, len(rows)))
    return rows


def _serialise_case(case: CaseRow) -> dict[str, Any]:
    """Convert a ``CaseRow`` back to the on-disk shape.

    Always emits ``expected_output`` (matches Playground's existing
    write format), drops empty tags/metadata to keep files tidy.
    """
    record: dict[str, Any] = {**case.extra, "input": case.input}
    if case.expected_output is not None:
        record["expected_output"] = case.expected_output
    if case.tags:
        record["tags"] = case.tags
    if case.metadata:
        record["metadata"] = case.metadata
    return record


def _atomic_write(path: Path, cases: list[CaseRow]) -> None:
    """Rewrite the JSONL file atomically — tmp file + ``os.replace``.

    Keeps the file consistent even if the process dies between lines.
    Sufficient for our typical dataset size (≤ 1000 cases).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            for case in cases:
                f.write(json.dumps(_serialise_case(case), ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _ensure_exists(path: Path) -> None:
    if not path.exists():
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"dataset '{path.stem}' not found"
        )


def _summary_for(path: Path) -> DatasetSummary:
    rows = _read_dataset(path)
    stat = path.stat()
    has_mm = any(_looks_multimodal(r.input) for r in rows)
    return DatasetSummary(
        name=path.stem,
        case_count=len(rows),
        modified_at=datetime.fromtimestamp(
            stat.st_mtime, tz=timezone.utc
        ).isoformat(),
        # SQLite-style portability: birth time isn't reliable across
        # filesystems, so fall back to mtime if ctime equals 0.
        created_at=datetime.fromtimestamp(
            stat.st_ctime or stat.st_mtime, tz=timezone.utc
        ).isoformat(),
        has_multimodal=has_mm,
    )


# ---------------------------------------------------------------------------
# Routes — list / create / delete / detail
# ---------------------------------------------------------------------------


@router.get("", response_model=list[DatasetSummary])
def list_datasets(
    request: Request, _user: str = Depends(require_session)
) -> list[DatasetSummary]:
    """List every ``*.jsonl`` in the project's datasets directory."""
    ctx = get_context(request)
    base = _datasets_dir(ctx.db_path)
    if not base.exists():
        return []
    out: list[DatasetSummary] = []
    for entry in sorted(base.iterdir()):
        if entry.is_file() and entry.suffix == ".jsonl":
            out.append(_summary_for(entry))
    return out


@router.post("", response_model=DatasetSummary, status_code=status.HTTP_201_CREATED)
def create_dataset(
    request: Request,
    body: CreateDatasetBody,
    _user: str = Depends(require_session),
) -> DatasetSummary:
    ctx = get_context(request)
    path = _dataset_path(ctx.db_path, body.name)
    if path.exists():
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"dataset '{body.name}' already exists"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    return _summary_for(path)


@router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT)
def delete_dataset(
    request: Request,
    name: str,
    _user: str = Depends(require_session),
) -> Response:
    ctx = get_context(request)
    path = _dataset_path(ctx.db_path, name)
    _ensure_exists(path)
    path.unlink()
    # Sweep the per-dataset image folder too if it exists.
    img = _images_dir(ctx.db_path, name)
    if img.exists():
        shutil.rmtree(img, ignore_errors=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{name}", response_model=DatasetDetail)
def get_dataset(
    request: Request,
    name: str,
    _user: str = Depends(require_session),
) -> DatasetDetail:
    ctx = get_context(request)
    path = _dataset_path(ctx.db_path, name)
    _ensure_exists(path)
    return DatasetDetail(name=name, cases=_read_dataset(path))


# ---------------------------------------------------------------------------
# Routes — case CRUD
# ---------------------------------------------------------------------------


def _case_from_body(
    body: CaseBody, index: int, *, keep_extra: dict[str, Any] | None = None
) -> CaseRow:
    expected = body.expected_output if body.expected_output is not None else body.expected
    extra = _clean_extra(body.extra) if body.extra is not None else dict(keep_extra or {})
    return CaseRow(
        index=index,
        input=body.input,
        expected_output=expected,
        tags=body.tags,
        metadata=body.metadata,
        extra=extra,
    )


@router.post("/{name}/cases", response_model=CaseRow, status_code=status.HTTP_201_CREATED)
def add_case(
    request: Request,
    name: str,
    body: CaseBody,
    _user: str = Depends(require_session),
) -> CaseRow:
    ctx = get_context(request)
    path = _dataset_path(ctx.db_path, name)
    _ensure_exists(path)
    cases = _read_dataset(path)
    new_case = _case_from_body(body, len(cases))
    cases.append(new_case)
    _atomic_write(path, cases)
    return new_case


class FromTracesBody(BaseModel):
    """Body for ``POST /cases/from-traces`` (1.108.0)."""

    trace_ids: list[str] = Field(min_length=1, max_length=200)
    expected: Literal["output", "review"] = "output"
    """``output``: the agent's answer becomes ``expected_output``. ``review``:
    expected is left empty and the row is marked ``needs_review``, with the
    answer kept beside it as ``actual_output``."""
    create: bool = False
    """Create the dataset when it does not exist yet."""


class SkippedTrace(BaseModel):
    trace_id: str
    reason: str


class FromTracesResult(BaseModel):
    dataset: str
    added: int
    needs_review: int
    """How many of the added rows still need an expected answer."""
    skipped: list[SkippedTrace]
    total_cases: int


@router.post("/{name}/cases/from-traces", response_model=FromTracesResult)
def add_cases_from_traces(
    request: Request,
    name: str,
    body: FromTracesBody,
    _user: str = Depends(require_session),
) -> FromTracesResult:
    """Append one case per agent run in the given traces (1.108.0).

    The rows are the ones ``fastaiagent eval curate`` writes: this calls
    :func:`fastaiagent.eval.curate.curate_from_traces` with the trace ids, so
    the CLI and the UI cannot drift. Each row keeps its ``source_trace_id``.
    A trace is skipped, with the reason, when it is not in this project, has
    no agent run to take a case from, or is already in the dataset.
    """
    from fastaiagent.eval.curate import curate_from_traces
    from fastaiagent.ui.deps import project_filter

    ctx = get_context(request)
    path = _dataset_path(ctx.db_path, name)
    if not path.exists():
        if not body.create:
            _ensure_exists(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    cases = _read_dataset(path)

    wanted = list(dict.fromkeys(t.strip() for t in body.trace_ids if t.strip()))
    pid_clause, pid_params = project_filter(ctx)
    db = ctx.db()
    try:
        marks = ",".join("?" * len(wanted))
        visible = {
            r["trace_id"]
            for r in db.fetchall(
                f"SELECT DISTINCT trace_id FROM spans WHERE trace_id IN ({marks}) {pid_clause}",
                (*wanted, *pid_params),
            )
        }
    finally:
        db.close()

    skipped = [
        SkippedTrace(trace_id=t, reason="trace not found") for t in wanted if t not in visible
    ]
    items = curate_from_traces(
        trace_ids=[t for t in wanted if t in visible],
        mark_output_as_expected=body.expected == "output",
        db_path=ctx.db_path,
    )
    have = {
        (c.extra.get("source_trace_id"), c.extra.get("span_id"))
        for c in cases
        if c.extra.get("source_trace_id")
    }
    curated_traces: set[str] = set()
    already: set[str] = set()
    added = 0
    needs_review = 0
    for item in items:
        curated_traces.add(item["trace_id"])
        key = (item["source_trace_id"], item.get("span_id"))
        if key in have:
            already.add(item["trace_id"])
            continue
        have.add(key)
        cases.append(_normalise_case(item, len(cases)))
        added += 1
        needs_review += 1 if item.get("needs_review") else 0
    no_case = (
        "no agent run with an answer to use as the expected output"
        if body.expected == "output"
        else "no agent run in this trace"
    )
    skipped += [SkippedTrace(trace_id=t, reason="already in this dataset") for t in sorted(already)]
    skipped += [
        SkippedTrace(trace_id=t, reason=no_case)
        for t in wanted
        if t in visible and t not in curated_traces
    ]
    if added:
        _atomic_write(path, cases)
    return FromTracesResult(
        dataset=name,
        added=added,
        needs_review=needs_review,
        skipped=skipped,
        total_cases=len(cases),
    )


@router.put("/{name}/cases/{index}", response_model=CaseRow)
def update_case(
    request: Request,
    name: str,
    index: int,
    body: CaseBody,
    _user: str = Depends(require_session),
) -> CaseRow:
    ctx = get_context(request)
    path = _dataset_path(ctx.db_path, name)
    _ensure_exists(path)
    cases = _read_dataset(path)
    if index < 0 or index >= len(cases):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"case index {index} out of range (have {len(cases)} cases)",
        )
    updated = _case_from_body(body, index, keep_extra=cases[index].extra)
    cases[index] = updated
    _atomic_write(path, cases)
    return updated


@router.delete("/{name}/cases/{index}", status_code=status.HTTP_204_NO_CONTENT)
def delete_case(
    request: Request,
    name: str,
    index: int,
    _user: str = Depends(require_session),
) -> Response:
    ctx = get_context(request)
    path = _dataset_path(ctx.db_path, name)
    _ensure_exists(path)
    cases = _read_dataset(path)
    if index < 0 or index >= len(cases):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"case index {index} out of range (have {len(cases)} cases)",
        )
    del cases[index]
    # Reflow indices so subsequent updates target the right rows.
    for i, c in enumerate(cases):
        c.index = i
    _atomic_write(path, cases)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Routes — import / export / images
# ---------------------------------------------------------------------------


# Explicit per-upload caps (security_review_1.md M6). Without these, an
# attacker (or accident) can post a multi-GB file and the worker tries
# to ``await file.read()`` it all into memory before realising the size.
# JSONL is small text → 5 MiB is plenty (≈25K rows of 200B each).
# Images are bigger but still bounded.
_MAX_JSONL_BYTES: int = 5 * 1024 * 1024
_MAX_IMAGE_UPLOAD_BYTES: int = 20 * 1024 * 1024


async def _read_capped(file: UploadFile, max_bytes: int) -> bytes:
    """Read ``file`` into memory in 1 MiB chunks, refusing past ``max_bytes``.

    Raises HTTPException 413 if the cap is exceeded — does NOT load the
    rest of the body. Cheap defence against multi-GB uploads.
    """
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                f"Upload exceeds {max_bytes} bytes.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


class ImportResult(BaseModel):
    name: str
    imported: int
    total: int


@router.post("/{name}/import", response_model=ImportResult)
async def import_jsonl(
    request: Request,
    name: str,
    file: UploadFile = File(...),
    mode: str = Form("append"),
    _user: str = Depends(require_session),
) -> ImportResult:
    """Upload a JSONL file. ``mode`` is ``append`` (default) or ``replace``.

    Validates each line has an ``input`` field; rejects with a 400 +
    line number on the first bad line so the user knows where to look.
    Body is capped at 5 MiB (HTTP 413) — see ``_MAX_JSONL_BYTES``.
    """
    if mode not in {"append", "replace"}:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "mode must be 'append' or 'replace'"
        )
    ctx = get_context(request)
    path = _dataset_path(ctx.db_path, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (await _read_capped(file, _MAX_JSONL_BYTES)).decode("utf-8", errors="replace")
    new_cases: list[CaseRow] = []
    for i, line in enumerate(raw.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"line {i + 1}: invalid JSON — {exc.msg}",
            ) from exc
        if not isinstance(obj, dict) or "input" not in obj:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"line {i + 1}: each line must be a JSON object with 'input'",
            )
        new_cases.append(_normalise_case(obj, len(new_cases)))

    if mode == "append" and path.exists():
        existing = _read_dataset(path)
        merged = existing + new_cases
        for i, c in enumerate(merged):
            c.index = i
    else:
        merged = new_cases
    _atomic_write(path, merged)
    return ImportResult(name=name, imported=len(new_cases), total=len(merged))


@router.get("/{name}/export")
def export_jsonl(
    request: Request,
    name: str,
    _user: str = Depends(require_session),
) -> Response:
    ctx = get_context(request)
    path = _dataset_path(ctx.db_path, name)
    _ensure_exists(path)
    body = path.read_text(encoding="utf-8")
    return Response(
        content=body,
        media_type="application/x-ndjson",
        headers={
            "Content-Disposition": f'attachment; filename="{name}.jsonl"'
        },
    )


class ImageUploadResult(BaseModel):
    path: str  # relative path stored in the JSONL
    filename: str
    size_bytes: int


@router.post(
    "/{name}/images",
    response_model=ImageUploadResult,
    status_code=status.HTTP_201_CREATED,
)
async def upload_image(
    request: Request,
    name: str,
    file: UploadFile = File(...),
    _user: str = Depends(require_session),
) -> ImageUploadResult:
    """Save an uploaded image under ``images/<name>/`` and return the
    relative path the JSONL should reference.

    The relative path matches what :func:`Dataset._resolve_multimodal_part`
    walks at load time, so cases referencing it work end-to-end.
    """
    ctx = get_context(request)
    _validate_name(name)  # rejects path-traversal in the dataset name
    out_dir = _images_dir(ctx.db_path, name)
    out_dir.mkdir(parents=True, exist_ok=True)
    safe = _safe_image_name(file.filename or "")
    target = out_dir / safe
    # Avoid clobbering an existing file with the same name — append a
    # short uuid suffix.
    if target.exists():
        stem, _, ext = safe.rpartition(".")
        if not stem:
            stem, ext = safe, ""
        safe = f"{stem}-{uuid.uuid4().hex[:8]}" + (f".{ext}" if ext else "")
        target = out_dir / safe
    contents = await _read_capped(file, _MAX_IMAGE_UPLOAD_BYTES)
    target.write_bytes(contents)
    return ImageUploadResult(
        path=f"images/{name}/{safe}",
        filename=safe,
        size_bytes=len(contents),
    )


@router.get("/{name}/images/{filename}")
def get_image(
    request: Request,
    name: str,
    filename: str,
    _user: str = Depends(require_session),
) -> FileResponse:
    """Serve a previously-uploaded image. Filename is constrained to a
    safe basename to bar path traversal."""
    ctx = get_context(request)
    safe = _safe_image_name(filename)
    if safe != filename:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid filename")
    target = _images_dir(ctx.db_path, name) / safe
    if not target.exists() or not target.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "image not found")
    return FileResponse(target)


# ---------------------------------------------------------------------------
# Run-eval — kicks off the existing eval framework
# ---------------------------------------------------------------------------


class RunEvalBody(BaseModel):
    agent_name: str | None = None
    mode: Literal["agent", "echo"] | None = None
    """``echo`` runs the dataset against an identity function: a *dataset
    check*, not a model evaluation. Since 1.89.0 it happens only when asked
    for (D18); with no agent and no mode the request is refused."""
    scorers: list[str | dict[str, Any]] = Field(
        default_factory=lambda: list[str | dict[str, Any]](["exact_match"])
    )
    """Names, or specs (see :mod:`fastaiagent.eval.scorer_specs`)."""
    run_name: str | None = None
    repeats: int = Field(default=1, ge=1, le=10)
    """How many times each row runs, as ``evaluate(repeats=)`` (1.114.0). Capped:
    the request waits for the whole run."""


class RunEvalResult(BaseModel):
    run_id: str
    pass_rate: float | None
    """Passed / scored cases; ``None`` when no case was scored (1.89.0)."""
    pass_count: int
    fail_count: int
    errored_count: int = 0
    """Cases that could not be judged: the agent raised, a scorer could not
    run, or no scorer applied. Neither a pass nor a fail."""
    total_cases: int = 0
    # "echo" for a dataset check: the run scores the dataset against an
    # identity function, so a case only passes when expected_output equals
    # input. A 0% pass rate is the normal result for real data and must not be
    # read as a failing eval — hence surfacing the mode instead of leaving the
    # caller to infer it. "agent" means a registered runner produced the
    # outputs and the pass rate is meaningful.
    mode: str = "agent"
    note: str | None = None
    kind: str = "ui"
    cases: dict[str, Any] = Field(default_factory=dict)
    """``{passed, failed, errored, pass_rate}`` (1.89.0)."""
    checks: dict[str, Any] = Field(default_factory=dict)
    """``{passed, failed, errored, skipped, pass_rate}``: scorer verdicts."""
    repeats: int = 1
    rows: dict[str, int] | None = None
    """``{passed_every_run, judged, total}`` dataset rows, when ``repeats`` > 1."""


def _runner_kind(runner: Any) -> str:
    cls = type(runner).__name__.lower()
    for kind in ("chain", "supervisor", "swarm"):
        if kind in cls:
            return kind
    return "agent"


def _dataset_features(rows: list[Any]) -> dict[str, Any]:
    """What the rows carry, so the dialog can warn before a run (1.89.0)."""

    def has(row: Any, *keys: str) -> bool:
        return isinstance(row, dict) and any(row.get(k) not in (None, "", []) for k in keys)

    def media(value: Any) -> bool:
        if isinstance(value, dict):
            return value.get("type") in ("image", "pdf") or any(media(v) for v in value.values())
        if isinstance(value, list):
            return any(media(v) for v in value)
        return False

    return {
        "rows": len(rows),
        "with_expected_output": sum(has(r, "expected_output", "expected") for r in rows),
        "with_expected_trajectory": sum(has(r, "expected_trajectory") for r in rows),
        "with_expected_tool_calls": sum(has(r, "expected_tool_calls") for r in rows),
        "with_expected_steps": sum(has(r, "expected_steps") for r in rows),
        "with_context": sum(has(r, "context", "contexts") for r in rows),
        "multimodal": sum(media(r.get("input")) for r in rows if isinstance(r, dict)),
    }


def _read_rows(path: Path) -> list[Any]:
    rows: list[Any] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


@router.get("/{name}/run-eval/options")
def run_eval_options(
    request: Request,
    name: str,
    _user: str = Depends(require_session),
) -> dict[str, Any]:
    """What a Run eval dialog can offer for this dataset (1.89.0).

    ``agents`` are the registered runners (a Chain is listed, unsupported:
    it has no ``run``); ``scorers`` the catalog, each with whether it can run
    here and why not; ``judge_models`` the models with a key on this server;
    ``dataset_features`` what the rows carry.
    """
    from fastaiagent.eval.scorer_specs import CATALOG
    from fastaiagent.ui.model_catalog import build_catalog

    ctx = get_context(request)
    path = _dataset_path(ctx.db_path, name)
    _ensure_exists(path)
    features = _dataset_features(_read_rows(path))

    agents = []
    for agent_name, runner in sorted(ctx.runners.items()):
        kind = _runner_kind(runner)
        supported = callable(getattr(runner, "run", None)) and kind != "chain"
        agents.append(
            {
                "name": agent_name,
                "kind": kind,
                "supported": supported,
                "reason": None if supported else "a Chain has no run(); evaluate its agents",
            }
        )

    judge_models = [
        {"provider": row["provider"], "model": m}
        for row in build_catalog(ctx.db_path)
        if row.get("has_key")
        for m in row.get("models", [])
    ]
    feature_key = {
        "expected_output": "with_expected_output",
        "expected_trajectory": "with_expected_trajectory",
        "expected_tool_calls": "with_expected_tool_calls",
        "expected_steps": "with_expected_steps",
        "context": "with_context",
    }
    scorers = []
    for entry in CATALOG.values():
        reasons: list[str] = []
        if entry.judge and not judge_models:
            reasons.append("no judge model has an API key on this server")
        if entry.needs_agent and not any(a["supported"] for a in agents):
            reasons.append("needs a registered agent: it measures the agent's run")
        for need in entry.needs:
            if features.get(feature_key[need], 0) == 0:
                reasons.append(f"no row has {need}")
        rows_missing = {
            need: features["rows"] - features.get(feature_key[need], 0) for need in entry.needs
        }
        scorers.append(
            {
                **entry.to_dict(),
                "available": not reasons,
                "unavailable_reason": "; ".join(reasons) or None,
                "rows_missing": rows_missing,
            }
        )
    return {
        "agents": agents,
        "scorers": scorers,
        "judge_models": judge_models,
        "dataset_features": features,
        "echo_available": True,
    }


@router.post("/{name}/run-eval", response_model=RunEvalResult)
def run_eval(
    request: Request,
    name: str,
    body: RunEvalBody,
    _user: str = Depends(require_session),
) -> RunEvalResult:
    """Run the eval framework against this dataset and return the run_id.

    Pick a registered agent (``agent_name``), or ``mode="echo"`` for a dataset
    check: the inputs are echoed back, so ``exact_match`` passes only where
    ``expected_output`` equals ``input``. Scorers are names or specs. Every
    invalid request is a 422 with a readable reason (1.89.0); an agent that is
    not registered stays a 404.
    """
    return run_eval_on_dataset(request, name, body, _user)


def run_eval_on_dataset(
    request: Request,
    name: str,
    body: RunEvalBody,
    _user: str,
    *,
    rerun_of: str | None = None,
) -> RunEvalResult:
    """What ``POST /run-eval`` does; also called to run a UI run again.

    The run keeps the request that produced it in its metadata
    (``run_request``: dataset, agent, mode and the scorer specs as validated,
    which carry no key), so ``POST /api/evals/{run_id}/rerun`` can repeat it
    (1.108.0). ``rerun_of`` names the run being repeated.
    """
    from fastaiagent._internal.errors import EvalError
    from fastaiagent.eval import evaluate
    from fastaiagent.eval.dataset import Dataset
    from fastaiagent.eval.scorer import Scorer
    from fastaiagent.eval.scorer_specs import CATALOG, build_scorer, judge_provider, parse_spec
    from fastaiagent.ui.model_catalog import has_api_key, load_overrides

    ctx = get_context(request)
    path = _dataset_path(ctx.db_path, name)
    _ensure_exists(path)

    echo_mode = body.mode == "echo"
    runner = None
    if echo_mode:
        if body.agent_name:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "mode 'echo' runs no agent; leave agent_name empty or choose mode 'agent'",
            )
    else:
        if not body.agent_name:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Pick an agent to evaluate, or mode 'echo' for a dataset check (the inputs "
                "echoed back, which tests the dataset, not a model). Register agents with "
                "`fastaiagent ui --agent app.py:my_agent`.",
            )
        runner = ctx.runners.get(body.agent_name)
        if runner is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"agent '{body.agent_name}' is not registered with this server "
                "(pass it via build_app(runners=[...]))",
            )
        if not callable(getattr(runner, "run", None)) or _runner_kind(runner) == "chain":
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"'{body.agent_name}' is a {_runner_kind(runner)} with no run(); "
                "evaluate one of its agents instead",
            )

    # Build every scorer before any agent call: a bad spec or a judge with no
    # key is the request's fault, and nothing should run (or be billed) first.
    overrides = load_overrides(ctx.db_path)
    uses_judge = False
    saved_specs: list[str | dict[str, Any]] = []
    try:
        scorers: list[Scorer | str] = []
        for raw in body.scorers:
            spec = parse_spec(raw)
            scorer = build_scorer(raw)  # validates; never calls a model
            # A name stays a name; a spec is stored as validated, with ``type``.
            saved_specs.append(raw if isinstance(raw, str) else spec.model_dump(exclude_none=True))
            entry = CATALOG.get(getattr(spec, "name", "") or "")
            if echo_mode and entry is not None and entry.needs_agent:
                raise EvalError(
                    f"Scorer '{entry.name}' needs an agent: it measures the agent's run, "
                    "and a dataset check runs none"
                )
            if echo_mode and getattr(spec, "include_tool_calls", False):
                raise EvalError(
                    "A dataset check runs no agent, so there are no tool calls to show the "
                    "judge; turn that option off or pick an agent"
                )
            provider = judge_provider(spec)
            if provider is not None:
                uses_judge = True
                if not has_api_key(provider, overrides):
                    raise EvalError(
                        f"No API key on this server for the judge's provider '{provider}'. "
                        "Set its key and restart the UI, or pick another judge model."
                    )
            scorers.append(scorer)
    except EvalError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e)) from e
    if uses_judge:
        from fastaiagent.ui.routes.playground import _enforce_llm_rate_limit

        _enforce_llm_rate_limit(request, _user)

    try:
        dataset = Dataset.from_jsonl(path)
    except Exception as e:
        # An image or PDF a row points at that cannot be loaded (a missing
        # file, an unreachable URL) is the dataset's problem: say which, not 500.
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"The dataset could not be loaded: {type(e).__name__}: {e}"[:500],
        ) from e

    def echo(x: Any) -> Any:
        return x

    agent_fn = runner.run if runner is not None else echo
    kind = "ui-echo" if echo_mode else "ui"
    run_name = body.run_name or (f"dataset-check-{name}" if echo_mode else f"editor-{name}")
    agent_name = body.agent_name or "editor-echo"
    # Run with persist=False so we can persist into the AppContext's DB
    # (test fixtures override db_path; the eval framework's default-
    # persist path uses the global config and would land in the wrong
    # file under TestClient).
    try:
        results = evaluate(
            agent_fn=agent_fn,
            dataset=list(dataset),
            scorers=scorers,
            run_name=run_name,
            dataset_name=f"{name}.jsonl",
            agent_name=agent_name,
            persist=False,
            run_kind=kind,
            repeats=body.repeats,
        )
    except EvalError as e:
        # Two scorers with one name: the request is wrong, not the server.
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e)) from e
    run_request: dict[str, Any] = {
        "dataset": name,
        "agent_name": body.agent_name,
        "mode": "echo" if echo_mode else "agent",
        "scorers": saved_specs,
        "run_name": body.run_name,
        **({"repeats": body.repeats} if body.repeats > 1 else {}),
    }
    run_id = results.persist_local(
        db_path=ctx.db_path,
        run_name=run_name,
        dataset_name=f"{name}.jsonl",
        agent_name=agent_name,
        metadata={"run_request": run_request, **({"rerun_of": rerun_of} if rerun_of else {})},
    )
    # Case outcomes, by the same rule the run page uses (1.89.0, E5). An errored
    # case has no per-scorer verdicts, and ``all([])`` is True, so every case
    # whose agent raised was counted as a pass.
    from fastaiagent.eval.compare import case_outcome

    outcomes = [case_outcome({"error": c.error, "per_scorer": c.per_scorer}) for c in results.cases]
    pass_count = outcomes.count("passed")
    fail_count = outcomes.count("failed")
    errored_count = outcomes.count("errored")
    scored = pass_count + fail_count
    pass_rate = pass_count / scored if scored else None
    checks = results.check_counts
    rated = checks["passed"] + checks["failed"]
    rates = results.case_pass_rates()
    return RunEvalResult(
        run_id=run_id,
        repeats=body.repeats,
        rows=(
            {
                "passed_every_run": sum(r == 1.0 for r in rates),
                "judged": sum(r is not None for r in rates),
                "total": len(rates),
            }
            if body.repeats > 1
            else None
        ),
        pass_rate=pass_rate,
        pass_count=pass_count,
        fail_count=fail_count,
        errored_count=errored_count,
        total_cases=len(outcomes),
        mode="echo" if echo_mode else "agent",
        kind=kind,
        cases={
            "passed": pass_count,
            "failed": fail_count,
            "errored": errored_count,
            "pass_rate": pass_rate,
        },
        checks={**checks, "pass_rate": checks["passed"] / rated if rated else None},
        note=(
            "A dataset check: each input was echoed back unchanged. It tests "
            "that the dataset loads and scores, not model quality — cases pass "
            "only where expected_output equals input. Dataset checks are left "
            "out of the trend and the Home headline."
            if echo_mode
            else None
        ),
    )


__all__ = ["router"]
