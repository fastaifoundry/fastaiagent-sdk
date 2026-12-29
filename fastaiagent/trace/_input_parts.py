"""A multimodal input, recorded so a replay can run it again (1.115.0).

A run's root span used to keep only a text summary of a multimodal input
(``agent.input``: ``"What colour? [image:image/png:780b]"``) and, for images and
PDFs, a thumbnail. A replay sent that summary to the model as plain text, so the
model answered "I can't see any image", and a ``File`` part (a CSV, say) left no
trace at all.

Now the root also records the input's **layout**, ``agent.input.parts``: every
part in order, text verbatim, and for each media part what it was (type, media
type, size, filename) and how to find its bytes again: its sha256, the path or
URL it came from, the provider ``file_id``, the attachment row. The bytes
themselves are not in the trace. At replay a media part's bytes are looked up,
in order:

1. the app's resolver (:func:`set_attachment_resolver`): bytes the app passed in
   usually live somewhere the app can read again (object storage, a database);
2. ``source_path``: the file it was read from (``Image.from_file`` and friends);
3. the SDK's kept copy, when ``trace_full_images`` was on for the run;
4. ``source_url`` over HTTP(S), with the same SSRF guards as ``from_url``.

Each candidate must match the recorded sha256, so a file that changed since the
run is never sent as if it were the original. When none does, the replay
refuses and says which part, what was tried, and how to fix it.

``agent.input.parts`` holds user content (the text parts) and paths, so it is a
payload attribute: listed in ``SENSITIVE_ATTR_KEYS`` and stripped from exports
with payloads off.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any

from fastaiagent._internal.errors import ReplayError

logger = logging.getLogger(__name__)

PARTS_ATTR = "agent.input.parts"

_URL_TIMEOUT_SECONDS = 30.0
_URL_MAX_REDIRECTS = 5
_URL_MAX_BYTES = 100 * 1024 * 1024


@dataclass(frozen=True)
class AttachmentRef:
    """One media part of a recorded input, as an attachment resolver sees it.

    ``type`` is ``image``, ``pdf`` or ``file``. ``sha256`` is the fingerprint the
    bytes you return are checked against. ``source_path`` / ``source_url`` /
    ``filename`` are what the part carried when the agent ran; an app that passes
    bytes it keeps elsewhere can set ``source_url`` to its own reference (an
    ``s3://`` key, a row id) and read it back here.
    """

    trace_id: str
    part_index: int
    type: str
    media_type: str
    sha256: str | None
    size_bytes: int | None
    source_path: str | None = None
    source_url: str | None = None
    filename: str | None = None
    attachment_id: str | None = None


AttachmentResolver = Callable[[AttachmentRef], "bytes | None"]

_resolver: AttachmentResolver | None = None
_resolver_lock = Lock()


def set_attachment_resolver(resolver: AttachmentResolver | None) -> None:
    """Install (or remove, with ``None``) how a replay finds an input's bytes.

    ``resolver(ref)`` gets an :class:`AttachmentRef` and returns the part's bytes,
    or ``None`` to let the replay try the next place (``source_path``, the SDK's
    kept copy, ``source_url``). The bytes must match ``ref.sha256``. Process-wide,
    like :func:`fastaiagent.trace.set_redaction_policy`::

        def from_our_bucket(ref):
            if ref.source_url and ref.source_url.startswith("s3://uploads/"):
                return s3.get_object(ref.source_url)
            return None

        fastaiagent.trace.set_attachment_resolver(from_our_bucket)
    """
    global _resolver
    with _resolver_lock:
        _resolver = resolver


def get_attachment_resolver() -> AttachmentResolver | None:
    with _resolver_lock:
        return _resolver


def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# -- recording -----------------------------------------------------------------


def input_layout(parts: list[Any]) -> list[dict[str, Any]]:
    """The layout of a normalized input: one entry per part, in order."""
    from fastaiagent.multimodal.file import File
    from fastaiagent.multimodal.image import Image
    from fastaiagent.multimodal.pdf import PDF

    out: list[dict[str, Any]] = []
    for part in parts:
        if isinstance(part, str):
            out.append({"type": "text", "text": part})
        elif isinstance(part, Image):
            out.append(
                _drop_none(
                    {
                        "type": "image",
                        "media_type": part.media_type,
                        "detail": part.detail,
                        "size_bytes": len(part.data),
                        "sha256": sha256_of(part.data),
                        "source_path": part.source_path,
                        "source_url": part.source_url,
                    }
                )
            )
        elif isinstance(part, PDF):
            out.append(
                _drop_none(
                    {
                        "type": "pdf",
                        "media_type": part.media_type,
                        "size_bytes": len(part.data),
                        "sha256": sha256_of(part.data),
                        "source_path": part.source_path,
                        "source_url": part.source_url,
                        "text": part.text,
                    }
                )
            )
        elif isinstance(part, File):
            out.append(
                _drop_none(
                    {
                        "type": "file",
                        "media_type": part.mime_type,
                        "filename": part.filename,
                        "size_bytes": len(part.data) if part.data else None,
                        "sha256": sha256_of(part.data) if part.data else None,
                        "source_path": part.source_path,
                        "source_url": part.source_url,
                        "file_id": part.file_id,
                    }
                )
            )
        else:  # pragma: no cover - normalize_input admits nothing else
            out.append({"type": "unknown", "repr": type(part).__name__})
    return out


def _drop_none(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def recorded_layout(attrs: dict[str, Any]) -> list[dict[str, Any]] | None:
    raw = attrs.get(PARTS_ATTR)
    if raw is None:
        return None
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    return parsed if isinstance(parsed, list) else None


def had_media_without_layout(attrs: dict[str, Any]) -> bool:
    """A multimodal run recorded before 1.115.0: media, but no layout."""
    if recorded_layout(attrs) is not None:
        return False
    return bool(
        attrs.get("fastaiagent.input.media_count") or attrs.get("fastaiagent.input.attachment_ids")
    )


# -- rebuilding ----------------------------------------------------------------


def rebuild_input(
    layout: list[dict[str, Any]], *, trace_id: str, attachments_dirs: Sequence[Path] = ()
) -> list[Any]:
    """The input a run was given, rebuilt from its layout. Raises ``ReplayError``.

    ``attachments_dirs``: where to look for the SDK's kept copies, in order (the
    folder beside the trace's own database, then the default one).
    """
    from fastaiagent.multimodal.file import File
    from fastaiagent.multimodal.image import Image
    from fastaiagent.multimodal.pdf import PDF

    parts: list[Any] = []
    for index, entry in enumerate(layout):
        kind = entry.get("type")
        if kind == "text":
            parts.append(str(entry.get("text", "")))
            continue
        if kind == "file" and entry.get("file_id") and not entry.get("sha256"):
            parts.append(
                File.from_file_id(
                    str(entry["file_id"]),
                    mime_type=entry.get("media_type"),
                    filename=entry.get("filename"),
                )
            )
            continue
        ref = AttachmentRef(
            trace_id=trace_id,
            part_index=index,
            type=str(kind),
            media_type=str(entry.get("media_type") or ""),
            sha256=entry.get("sha256"),
            size_bytes=entry.get("size_bytes"),
            source_path=entry.get("source_path"),
            source_url=entry.get("source_url"),
            filename=entry.get("filename"),
            attachment_id=entry.get("attachment_id"),
        )
        data = _find_bytes(ref, attachments_dirs)
        if kind == "image":
            parts.append(
                Image(
                    data=data,
                    media_type=ref.media_type,
                    source_url=ref.source_url,
                    detail=str(entry.get("detail") or "auto"),
                    source_path=ref.source_path,
                )
            )
        elif kind == "pdf":
            parts.append(
                PDF(
                    data=data,
                    source_path=ref.source_path,
                    source_url=ref.source_url,
                    text=entry.get("text"),
                )
            )
        else:
            parts.append(
                File(
                    data=data,
                    mime_type=ref.media_type,
                    filename=ref.filename,
                    source_path=ref.source_path,
                    source_url=ref.source_url,
                )
            )
    return parts


def _find_bytes(ref: AttachmentRef, attachments_dirs: Sequence[Path]) -> bytes:
    tried: list[str] = []

    def check(where: str, data: bytes | None) -> bytes | None:
        if data is None:
            return None
        if ref.sha256 and sha256_of(data) != ref.sha256:
            tried.append(f"{where} (its content differs from the run's)")
            return None
        return data

    resolver = get_attachment_resolver()
    if resolver is not None:
        try:
            found = check("the attachment resolver", resolver(ref))
        except Exception as e:
            raise ReplayError(
                f"Replay of trace {ref.trace_id}: the attachment resolver failed for input "
                f"part {ref.part_index} ({ref.media_type}): {e}"
            ) from e
        if found is not None:
            return found
        if not tried:
            tried.append("the attachment resolver (returned nothing)")
    else:
        tried.append("an attachment resolver (none is set)")

    if ref.source_path:
        path = Path(ref.source_path)
        if path.is_file():
            found = check(f"source_path {ref.source_path}", path.read_bytes())
            if found is not None:
                return found
        else:
            tried.append(f"source_path {ref.source_path} (not found)")

    if ref.sha256:
        kept = next((d / ref.sha256 for d in attachments_dirs if (d / ref.sha256).is_file()), None)
        if kept is not None:
            found = check("the SDK's kept copy", kept.read_bytes())
            if found is not None:
                return found
        else:
            tried.append(
                "the SDK's kept copy (none: trace_full_images was off for the run, or the "
                "copy was purged)"
            )

    if ref.source_url and ref.source_url.lower().startswith(("http://", "https://")):
        from fastaiagent.multimodal._http import safe_http_fetch

        try:
            resp = safe_http_fetch(
                ref.source_url,
                timeout=_URL_TIMEOUT_SECONDS,
                max_redirects=_URL_MAX_REDIRECTS,
                max_bytes=_URL_MAX_BYTES,
            )
            found = check(f"source_url {ref.source_url}", resp.content)
            if found is not None:
                return found
        except Exception as e:
            tried.append(f"source_url {ref.source_url} ({type(e).__name__}: {e})")

    size = f"{ref.size_bytes} bytes" if ref.size_bytes is not None else "size unknown"
    fingerprint = f", sha256 {ref.sha256[:12]}…" if ref.sha256 else ""
    name = f" {ref.filename!r}" if ref.filename else ""
    raise ReplayError(
        f"Replay of trace {ref.trace_id} cannot rebuild input part {ref.part_index}: "
        f"a {ref.type}{name} ({ref.media_type}, {size}{fingerprint}). A trace keeps a "
        f"thumbnail and a fingerprint, not the bytes. Tried: {'; '.join(tried)}. Register "
        "where your app keeps them with fastaiagent.trace.set_attachment_resolver(fn), set "
        "FASTAIAGENT_TRACE_FULL_IMAGES=1 for runs you want the SDK to keep a copy of, or "
        "pass the input yourself with modify_input(...)."
    )
