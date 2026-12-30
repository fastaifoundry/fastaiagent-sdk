"""Persistence helpers for ``trace_attachments`` — multimodal span artifacts.

The trace store keeps span ``attributes`` as JSON blobs, which is fine for
short text but pathological for image/PDF bytes. This module persists media
into a sibling SQLite table:

* always: ``thumbnail`` (256 px JPEG, ~30 KB) for inline UI rendering, and the
  original's ``sha256`` in the metadata (1.115.0), the fingerprint a replay
  checks rebuilt bytes against
* optionally: a **kept copy** of the original bytes when
  ``fastaiagent.config.trace_full_images`` is true (settable in code as
  ``fa.config.trace_full_images = True`` or via ``FASTAIAGENT_TRACE_FULL_IMAGES=1``)
  and the user wants Replay to rerun with the exact original payload

Since 1.115.0 the kept copy is a file, ``<local.db dir>/attachments/<sha256>``,
written once however many runs send the same bytes, instead of a ``full_data``
BLOB in ``local.db`` (a 17 MB image sent ten times grew the database by 190 MB).
Rows written before keep their BLOB and are read as before. Pruning or purging
traces deletes the rows they leave behind and the copies no row refers to.

Everything here is **local**: it never rides the span export path. See
``docs/security.md`` ("Attachment bytes") for the posture.

Each saved attachment gets a UUID; spans reference the IDs via
``fastaiagent.input.attachment_ids`` / ``fastaiagent.output.attachment_ids``
attributes so the UI can fetch them on demand.
"""

from __future__ import annotations

import io
import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastaiagent._internal.config import get_config
from fastaiagent._internal.storage import SQLiteHelper

logger = logging.getLogger(__name__)

_THUMBNAIL_MAX_PX: int = 256
_THUMBNAIL_QUALITY: int = 75
_THUMBNAIL_MEDIA_TYPE: str = "image/jpeg"


@dataclass
class AttachmentRecord:
    """A row from the ``trace_attachments`` table."""

    attachment_id: str
    trace_id: str
    span_id: str
    media_type: str
    size_bytes: int
    thumbnail: bytes | None
    full_data: bytes | None
    metadata: dict[str, Any]
    created_at: str
    content_path: str | None = None
    """The kept copy of the original, when there is one (1.115.0)."""

    def has_original(self) -> bool:
        return self.full_data is not None or self.content_path is not None

    def original_bytes(self) -> bytes | None:
        """The original bytes: the row's BLOB (before 1.115.0) or the kept copy."""
        if self.full_data is not None:
            return self.full_data
        if self.content_path is not None:
            try:
                return Path(self.content_path).read_bytes()
            except OSError:
                return None
        return None


def attachments_dir(db: SQLiteHelper) -> Path | None:
    """Where kept copies of a database's attachments live (``None`` in memory)."""
    if str(db.db_path) == ":memory:":
        return None
    return Path(db.db_path).parent / "attachments"


def _keep_copy(db: SQLiteHelper, data: bytes, sha256: str) -> bool:
    """Write ``data`` once under its fingerprint. ``False`` when it cannot."""
    folder = attachments_dir(db)
    if folder is None:
        return False
    target = folder / sha256
    if target.is_file():
        # Refresh its time so a cleanup in another process, which leaves young
        # files alone, cannot delete it before this run's row refers to it.
        try:
            os.utime(target)
            return True
        except OSError:
            pass  # gone meanwhile: write it again below
    try:
        folder.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(folder, 0o700)
        except OSError:  # pragma: no cover - a filesystem without modes
            pass
        tmp = folder / f".{sha256}.{uuid.uuid4().hex}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, target)
        return True
    except OSError:
        logger.warning("Could not keep a copy of an attachment in %s", folder, exc_info=True)
        return False


def _content_path(db: SQLiteHelper, metadata: dict[str, Any]) -> str | None:
    sha = metadata.get("sha256")
    folder = attachments_dir(db)
    if not metadata.get("kept_copy") or not sha or folder is None:
        return None
    path = folder / str(sha)
    return str(path) if path.is_file() else None


def _fingerprints(db: SQLiteHelper, where: str = "", params: tuple[Any, ...] = ()) -> set[str]:
    """The ``sha256`` of every attachment row matching ``where``."""
    found: set[str] = set()
    for r in db.fetchall(f"SELECT metadata_json FROM trace_attachments{where}", params):
        try:
            sha = json.loads(r["metadata_json"] or "{}").get("sha256")
        except ValueError:
            continue
        if sha:
            found.add(str(sha))
    return found


def _delete_kept_files(
    db: SQLiteHelper, candidates: set[str] | None, *, older_than: float | None
) -> int:
    """Delete kept copies no row refers to, among ``candidates`` (every file when
    ``None``), skipping files touched after ``older_than`` (a ``time.time()``)."""
    folder = attachments_dir(db)
    if folder is None or not folder.is_dir():
        return 0
    referenced = _fingerprints(db)
    n_files = 0
    for path in folder.iterdir():
        name = path.name
        if name.startswith(".") or name in referenced:
            continue
        if candidates is not None and name not in candidates:
            continue
        try:
            if not path.is_file():
                continue
            if older_than is not None and path.stat().st_mtime > older_than:
                continue
            path.unlink()
            n_files += 1
        except OSError:
            logger.debug("Could not delete kept copy %s", path, exc_info=True)
    return n_files


def delete_attachments(db: SQLiteHelper, where: str = "", params: tuple[Any, ...] = ()) -> int:
    """Delete the attachment rows matching ``where`` (a SQL ``WHERE`` clause
    with a leading space, or ``""`` for all), then their kept copies that no
    remaining row refers to. Returns the number of rows deleted.

    Used by ``fastaiagent traces purge --attachments`` and by deleting a trace in
    the Local UI: the person asked for these attachments to go, so their copies
    go now, not after a grace period.
    """
    fingerprints = _fingerprints(db, where, params)
    row = db.fetchone(f"SELECT COUNT(*) AS n FROM trace_attachments{where}", params)
    n_rows = int(row["n"]) if row else 0
    if n_rows:
        db.execute(f"DELETE FROM trace_attachments{where}", params)
    if fingerprints:
        _delete_kept_files(db, fingerprints, older_than=None)
    return n_rows


def delete_attachments_of(db: SQLiteHelper, trace_ids: list[str]) -> int:
    """:func:`delete_attachments` for these traces. Returns the number of rows deleted."""
    n_rows = 0
    for i in range(0, len(trace_ids), 500):
        chunk = trace_ids[i : i + 500]
        marks = ",".join("?" * len(chunk))
        n_rows += delete_attachments(db, f" WHERE trace_id IN ({marks})", tuple(chunk))
    return n_rows


def _orphaned(grace_seconds: int) -> tuple[str, tuple[str]]:
    cutoff = (datetime.now(tz=timezone.utc) - timedelta(seconds=grace_seconds)).isoformat()
    return (
        " WHERE created_at < ? AND trace_id NOT IN (SELECT DISTINCT trace_id FROM spans)",
        (cutoff,),
    )


def count_orphaned_attachments(db: SQLiteHelper, *, grace_seconds: int = 3600) -> int:
    """How many rows :func:`delete_orphaned_attachments` would delete."""
    where, params = _orphaned(grace_seconds)
    row = db.fetchone(f"SELECT COUNT(*) AS n FROM trace_attachments{where}", params)
    return int(row["n"]) if row else 0


def delete_orphaned_attachments(db: SQLiteHelper, *, grace_seconds: int = 3600) -> tuple[int, int]:
    """Delete attachment rows whose trace has no spans left, then every kept copy
    no row refers to. Returns ``(rows, files)`` deleted.

    Called by ``TraceStore.prune_acked`` and ``fastaiagent traces purge
    --attachments``. Before 1.115.0 pruning deleted spans
    only, and the attachment rows (thumbnails, and originals with
    ``trace_full_images``) stayed in ``local.db`` for good.

    A run saves its input's attachments when it starts, before any of its spans
    is written, so a row younger than ``grace_seconds`` is left alone: it may
    belong to a run in progress in another process. So is a kept copy written
    or reused within ``grace_seconds``: its row may not be written yet.
    """
    import time

    n_rows = count_orphaned_attachments(db, grace_seconds=grace_seconds)
    if n_rows:
        where, params = _orphaned(grace_seconds)
        db.execute(f"DELETE FROM trace_attachments{where}", params)
    n_files = _delete_kept_files(db, None, older_than=time.time() - grace_seconds)
    return n_rows, n_files


def _build_thumbnail(data: bytes, media_type: str) -> tuple[bytes | None, dict[str, Any]]:
    """Return (thumbnail JPEG bytes, metadata dict) for an image payload.

    Returns ``(None, {})`` for unsupported media types — the table accepts
    NULL thumbnails so PDFs without page renders still get a row.
    """
    from PIL import Image as PILImage

    if not media_type.startswith("image/"):
        return None, {}
    try:
        with PILImage.open(io.BytesIO(data)) as pil:
            pil.load()
            width, height = pil.size
            thumb = pil.copy()
            thumb.thumbnail((_THUMBNAIL_MAX_PX, _THUMBNAIL_MAX_PX), PILImage.Resampling.LANCZOS)
            if thumb.mode != "RGB":
                thumb = thumb.convert("RGB")
            buf = io.BytesIO()
            thumb.save(buf, format="JPEG", quality=_THUMBNAIL_QUALITY)
        return buf.getvalue(), {"width": width, "height": height}
    except Exception:
        logger.debug("Failed to build image thumbnail", exc_info=True)
        return None, {}


def _build_pdf_thumbnail(data: bytes) -> tuple[bytes | None, dict[str, Any]]:
    """Render the first page of a PDF as a JPEG thumbnail.

    Best-effort. Returns ``(None, {})`` when no local PDF engine is installed
    (``fastaiagent[pdf]``) — the attachment row is still written, the UI just
    shows a generic file badge instead of a page preview.
    """
    try:
        from fastaiagent.multimodal import _pdf_backend

        if not _pdf_backend.available():
            return None, {}
        page_count = _pdf_backend.page_count(data)
        if page_count == 0:
            return None, {}
        png = _pdf_backend.render_pages(data, dpi=72, limit=1)[0]
        return _build_thumbnail(png, "image/png")[0], {"page_count": page_count}
    except Exception:
        logger.debug("Failed to build PDF thumbnail", exc_info=True)
        return None, {}


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def save_attachment(
    *,
    db: SQLiteHelper,
    trace_id: str,
    span_id: str,
    data: bytes,
    media_type: str,
    extra_metadata: dict[str, Any] | None = None,
) -> AttachmentRecord:
    """Persist a single attachment and return the saved record.

    For ``image/*`` payloads, builds a JPEG thumbnail. For
    ``application/pdf``, renders page 1 as the thumbnail. Everything else
    is stored without a thumbnail (UI shows a generic file badge).

    The original is kept only when ``config.trace_full_images`` is truthy, as a
    file beside the database (see the module docstring); by default only the
    thumbnail and the fingerprint are stored.
    """
    from fastaiagent.trace._input_parts import sha256_of

    cfg = get_config()
    if media_type == "application/pdf":
        thumb, pdf_meta = _build_pdf_thumbnail(data)
        meta: dict[str, Any] = dict(pdf_meta)
    else:
        thumb, img_meta = _build_thumbnail(data, media_type)
        meta = dict(img_meta)
    if extra_metadata:
        meta.update(extra_metadata)
    sha = str(meta.get("sha256") or sha256_of(data))
    meta["sha256"] = sha

    full_data: bytes | None = None
    content_path: str | None = None
    if cfg.trace_full_images:
        if _keep_copy(db, data, sha):
            meta["kept_copy"] = True
            content_path = _content_path(db, meta)
        else:  # an in-memory database, or an unwritable folder: the old BLOB
            full_data = data

    record = AttachmentRecord(
        attachment_id=str(uuid.uuid4()),
        trace_id=trace_id,
        span_id=span_id,
        media_type=media_type,
        size_bytes=len(data),
        thumbnail=thumb,
        full_data=full_data,
        metadata=meta,
        created_at=_now_iso(),
        content_path=content_path,
    )
    from fastaiagent._internal.project import safe_get_project_id

    db.execute(
        """INSERT OR REPLACE INTO trace_attachments
        (attachment_id, trace_id, span_id, media_type, size_bytes,
         thumbnail, full_data, metadata_json, created_at, project_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            record.attachment_id,
            record.trace_id,
            record.span_id,
            record.media_type,
            record.size_bytes,
            record.thumbnail,
            record.full_data,
            json.dumps(meta),
            record.created_at,
            safe_get_project_id(),
        ),
    )
    return record


def save_parts_for_span(
    *,
    db: SQLiteHelper,
    trace_id: str,
    span_id: str,
    parts: list[Any],
    role: str = "input",
    sha256: dict[int, str] | None = None,
) -> list[AttachmentRecord]:
    """Walk a list of ``ContentPart`` and persist each ``Image``/``PDF``/``File``.

    Returns the list of records (in the same order as the parts that were
    media). ``role`` is stored in the metadata so the UI can label each
    attachment as input vs output. A ``File`` is saved since 1.115.0 (one that
    only references a provider ``file_id`` has no bytes and is not); until then
    a CSV or a document passed to an agent left nothing in the trace.

    ``sha256`` (optional) maps a part's index to its fingerprint when the caller
    has already computed it, so large inputs are hashed once.

    A no-op when the trace master switch is off: ``FASTAIAGENT_TRACE_ENABLED=0``
    means "capture nothing at all", and attachment bytes are the largest thing
    the SDK writes locally — they must not survive the switch that suppresses
    the span they hang off.
    """
    from fastaiagent.trace.otel import tracing_enabled

    if not tracing_enabled():
        return []

    from fastaiagent.multimodal.file import File as MMFile
    from fastaiagent.multimodal.image import Image as MMImage
    from fastaiagent.multimodal.pdf import PDF as MMPDF

    saved: list[AttachmentRecord] = []
    for index, part in enumerate(parts):
        if isinstance(part, MMImage):
            data, media_type = part.data, part.media_type
            extra: dict[str, Any] = {}
        elif isinstance(part, MMPDF):
            data, media_type, extra = part.data, "application/pdf", {}
        elif isinstance(part, MMFile) and part.data:
            data, media_type = part.data, part.mime_type
            extra = {"filename": part.filename} if part.filename else {}
        else:
            continue
        meta: dict[str, Any] = {"role": role, "part_index": index, **extra}
        if sha256 and index in sha256:
            meta["sha256"] = sha256[index]
        saved.append(
            save_attachment(
                db=db,
                trace_id=trace_id,
                span_id=span_id,
                data=data,
                media_type=media_type,
                extra_metadata=meta,
            )
        )
    return saved


def get_attachment(
    *,
    db: SQLiteHelper,
    attachment_id: str,
    project_id: str | None = None,
) -> AttachmentRecord | None:
    """Fetch a single attachment row. Returns ``None`` when absent.

    ``project_id`` (optional) scopes the read so cross-project lookups
    don't leak. Pass the empty string or ``None`` for the legacy
    unscoped behavior used by tests with no project_id stamping.
    """
    if project_id:
        row = db.fetchone(
            """SELECT attachment_id, trace_id, span_id, media_type, size_bytes,
                      thumbnail, full_data, metadata_json, created_at
               FROM trace_attachments
               WHERE attachment_id = ? AND project_id = ?""",
            (attachment_id, project_id),
        )
    else:
        row = db.fetchone(
            """SELECT attachment_id, trace_id, span_id, media_type, size_bytes,
                      thumbnail, full_data, metadata_json, created_at
               FROM trace_attachments WHERE attachment_id = ?""",
            (attachment_id,),
        )
    if not row:
        return None
    return _record(db, row)


def _record(db: SQLiteHelper, row: Any) -> AttachmentRecord:
    metadata = json.loads(row["metadata_json"] or "{}")
    return AttachmentRecord(
        attachment_id=row["attachment_id"],
        trace_id=row["trace_id"],
        span_id=row["span_id"],
        media_type=row["media_type"],
        size_bytes=int(row["size_bytes"]),
        thumbnail=row["thumbnail"],
        full_data=row["full_data"],
        metadata=metadata,
        created_at=row["created_at"],
        content_path=_content_path(db, metadata),
    )


def list_attachments_for_span(
    *,
    db: SQLiteHelper,
    trace_id: str,
    span_id: str,
    project_id: str | None = None,
) -> list[AttachmentRecord]:
    """All attachments for a span, ordered by creation.

    ``project_id`` (optional) scopes the read so cross-project lookups
    don't leak.
    """
    if project_id:
        rows = db.fetchall(
            """SELECT attachment_id, trace_id, span_id, media_type, size_bytes,
                      thumbnail, full_data, metadata_json, created_at
               FROM trace_attachments
               WHERE trace_id = ? AND span_id = ? AND project_id = ?
               ORDER BY created_at""",
            (trace_id, span_id, project_id),
        )
    else:
        rows = db.fetchall(
            """SELECT attachment_id, trace_id, span_id, media_type, size_bytes,
                      thumbnail, full_data, metadata_json, created_at
               FROM trace_attachments
               WHERE trace_id = ? AND span_id = ?
               ORDER BY created_at""",
            (trace_id, span_id),
        )
    return [_record(db, r) for r in rows]
