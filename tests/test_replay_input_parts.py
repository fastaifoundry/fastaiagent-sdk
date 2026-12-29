"""A multimodal input is recorded so a replay can rebuild it (1.115.0, audit D4).

Until 1.115.0 a run kept only a text summary of a multimodal input, and a replay
sent the model that summary: "[image:image/png:780b]". Now the root records the
input's layout (``agent.input.parts``), and a replay rebuilds each media part
from the app's resolver, its ``source_path``, or the SDK's kept copy, checked
against the recorded sha256, or refuses.

The live proof (real models looking at the rebuilt image and CSV) is in
``tests/e2e/test_replay_audit_live.py``. These pin the recording and the lookup
order on the SDK's own offline model.
"""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from PIL import Image as PILImage

import fastaiagent as fa
from fastaiagent import PDF, Agent, File, Image
from fastaiagent._internal.errors import ReplayError
from fastaiagent.testing import TestModel
from fastaiagent.trace import TraceStore, otel, set_attachment_resolver
from fastaiagent.trace._input_parts import rebuild_input, sha256_of
from fastaiagent.trace.attachments import (
    attachments_dir,
    delete_orphaned_attachments,
    save_attachment,
)
from fastaiagent.trace.replay import Replay
from fastaiagent.trace.storage import SpanData, TraceData

FIXTURES = Path(__file__).parent / "fixtures" / "multimodal"


def _png(colour: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", (32, 32), colour).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def world(isolated_local_db: Path) -> Iterator[Path]:
    otel.reset()
    set_attachment_resolver(None)
    try:
        yield isolated_local_db
    finally:
        set_attachment_resolver(None)
        fa.config.trace_full_images = False
        otel.reset()


def _root(trace_id: str) -> dict[str, Any]:
    return TraceStore.default().get_trace(trace_id).spans[0].attributes


def _run(parts: Any) -> str:
    result = Agent(name="looker", llm=TestModel(response="blue")).run(parts)
    otel.get_tracer_provider().force_flush()
    assert result.trace_id
    return result.trace_id


def _rebuilt(trace_id: str) -> list[Any]:
    """What a rerun would pass ``agent.arun`` (the rebuild step, without a model:
    the offline model this file runs on cannot be rebuilt from a trace)."""
    forked = Replay.load(trace_id).fork_at(0)
    rebuilt = forked._extract_original_input(forked._find_root_span())
    assert isinstance(rebuilt, list)
    return rebuilt


def test_the_layout_records_every_part_in_order(world: Path, tmp_path: Path) -> None:
    png = tmp_path / "square.png"
    png.write_bytes(_png((0, 0, 255)))
    pdf = PDF.from_file(FIXTURES / "contract.pdf", text="BYO text")
    csv = File.from_bytes(b"city,temp\nOslo,9\n", mime_type="text/csv", filename="t.csv")
    trace_id = _run(["What is this?", Image.from_file(png), pdf, csv])

    root = _root(trace_id)
    layout = json.loads(root["agent.input.parts"])
    assert [e["type"] for e in layout] == ["text", "image", "pdf", "file"]
    assert layout[0]["text"] == "What is this?"
    assert layout[1]["source_path"] == str(png)
    assert layout[1]["sha256"] == sha256_of(png.read_bytes())
    assert layout[2]["text"] == "BYO text"
    assert layout[3]["filename"] == "t.csv" and layout[3]["media_type"] == "text/csv"
    # A File is saved as an attachment too since 1.115.0.
    assert root["fastaiagent.input.media_count"] == 3
    assert all(layout[i].get("attachment_id") for i in (1, 2, 3))


def test_a_plain_string_input_records_no_layout(world: Path) -> None:
    assert "agent.input.parts" not in _root(_run("just text"))


def test_a_rerun_rebuilds_the_image_from_its_path(world: Path, tmp_path: Path) -> None:
    png = tmp_path / "square.png"
    png.write_bytes(_png((0, 0, 255)))
    trace_id = _run(["What colour?", Image.from_file(png)])
    text, image = _rebuilt(trace_id)
    assert text == "What colour?"
    assert isinstance(image, Image) and image.data == png.read_bytes()
    assert image.source_path == str(png)


def test_bytes_with_no_path_and_no_kept_copy_are_refused(world: Path) -> None:
    trace_id = _run(["What colour?", Image.from_bytes(_png((0, 0, 255)), "image/png")])
    with pytest.raises(ReplayError, match=r"cannot rebuild input part 1: a image") as err:
        _rebuilt(trace_id)
    message = str(err.value)
    assert "set_attachment_resolver" in message
    assert "FASTAIAGENT_TRACE_FULL_IMAGES=1" in message
    assert "modify_input" in message


def test_the_resolver_supplies_bytes_and_is_fingerprint_checked(world: Path) -> None:
    blue, red = _png((0, 0, 255)), _png((255, 0, 0))
    trace_id = _run(["What colour?", Image.from_bytes(blue, "image/png")])
    seen: list[Any] = []

    set_attachment_resolver(lambda ref: seen.append(ref) or red)
    with pytest.raises(ReplayError, match=r"the attachment resolver \(its content differs"):
        _rebuilt(trace_id)

    set_attachment_resolver(lambda ref: blue)
    assert _rebuilt(trace_id)[1].data == blue
    assert seen[0].type == "image" and seen[0].part_index == 1 and seen[0].trace_id == trace_id


def test_the_kept_copy_is_used_and_stored_once(world: Path) -> None:
    fa.config.trace_full_images = True
    blue = _png((0, 0, 255))
    first = _run(["What colour?", Image.from_bytes(blue, "image/png")])
    _run(["Again?", Image.from_bytes(blue, "image/png")])
    folder = attachments_dir(TraceStore.default()._db)
    assert folder is not None
    assert [p.name for p in folder.iterdir()] == [sha256_of(blue)], "one copy per fingerprint"
    fa.config.trace_full_images = False
    assert _rebuilt(first)[1].data == blue


def test_a_changed_source_file_is_not_sent_as_the_original(world: Path, tmp_path: Path) -> None:
    png = tmp_path / "square.png"
    png.write_bytes(_png((0, 0, 255)))
    trace_id = _run(["What colour?", Image.from_file(png)])
    png.write_bytes(_png((255, 0, 0)))
    with pytest.raises(ReplayError, match=r"source_path .* \(its content differs"):
        _rebuilt(trace_id)


def test_pdf_text_and_a_file_part_are_rebuilt(world: Path) -> None:
    pdf = PDF.from_file(FIXTURES / "contract.pdf", text="BYO text")
    csv = File.from_bytes(b"city,temp\nOslo,9\n", mime_type="text/csv", filename="t.csv")
    fa.config.trace_full_images = True
    trace_id = _run(["Read these.", pdf, csv])
    fa.config.trace_full_images = False
    _, rebuilt_pdf, rebuilt_csv = _rebuilt(trace_id)
    assert isinstance(rebuilt_pdf, PDF) and rebuilt_pdf.data == pdf.data
    assert rebuilt_pdf.text == "BYO text"
    assert isinstance(rebuilt_csv, File) and rebuilt_csv.data == csv.data
    assert (rebuilt_csv.mime_type, rebuilt_csv.filename) == ("text/csv", "t.csv")


def test_a_provider_file_id_is_rebuilt_as_a_reference() -> None:
    layout = [
        {"type": "file", "file_id": "file-abc", "media_type": "text/csv", "filename": "t.csv"}
    ]
    (part,) = rebuild_input(layout, trace_id="t")
    assert isinstance(part, File) and part.file_id == "file-abc" and part.data == b""


def test_a_multimodal_trace_from_before_1_115_is_refused() -> None:
    root = SpanData(
        span_id="r",
        trace_id="t-old",
        name="agent.looker",
        attributes={
            "agent.input": "What colour? [image:image/png:91b]",
            "agent.llm.config": json.dumps({"provider": "openai", "model": "gpt-5.4-mini"}),
            "fastaiagent.input.media_count": 1,
            "fastaiagent.input.attachment_ids": json.dumps(["a1"]),
        },
    )
    replay = Replay(TraceData(trace_id="t-old", spans=[root]))
    with pytest.raises(ReplayError, match=r"recorded before 1\.115\.0.*modify_input"):
        replay.fork_at(0).rerun()


def test_orphaned_attachments_and_unreferenced_copies_are_deleted(world: Path) -> None:
    fa.config.trace_full_images = True
    db = TraceStore.default()._db
    kept = _run(["Keep me", Image.from_bytes(_png((0, 0, 255)), "image/png")])
    save_attachment(
        db=db, trace_id="no-spans", span_id="s", data=_png((255, 0, 0)), media_type="image/png"
    )
    folder = attachments_dir(db)
    assert folder is not None and len(list(folder.iterdir())) == 2

    assert delete_orphaned_attachments(db) == (0, 0), "a young row may be a run in progress"
    rows, files = delete_orphaned_attachments(db, grace_seconds=0)
    assert (rows, files) == (1, 1)
    remaining = db.fetchall("SELECT trace_id FROM trace_attachments")
    assert {r["trace_id"] for r in remaining} == {kept}
    assert len(list(folder.iterdir())) == 1


def test_purge_attachments_deletes_the_purged_copies_now_and_keeps_shared_ones(
    world: Path,
) -> None:
    """``traces purge --attachments`` was asked to delete them: a kept copy only
    the purged traces used goes at once, with no grace period, and a copy
    another trace still uses stays."""
    from typer.testing import CliRunner

    from fastaiagent.cli.main import app

    fa.config.trace_full_images = True
    db = TraceStore.default()._db
    shared, only_old = _png((0, 0, 255)), _png((255, 0, 0))
    old = _run(
        ["Old", Image.from_bytes(shared, "image/png"), Image.from_bytes(only_old, "image/png")]
    )
    new = _run(["New", Image.from_bytes(shared, "image/png")])
    db.execute(
        "UPDATE spans SET start_time = '2020-01-01T00:00:00+00:00' WHERE trace_id = ?", (old,)
    )
    folder = attachments_dir(db)
    assert folder is not None
    assert {p.name for p in folder.iterdir()} == {sha256_of(shared), sha256_of(only_old)}

    res = CliRunner().invoke(
        app, ["traces", "purge", "--older-than-days", "30", "--attachments", "-y"]
    )

    assert res.exit_code == 0, res.output
    remaining = db.fetchall("SELECT DISTINCT trace_id FROM trace_attachments")
    assert {r["trace_id"] for r in remaining} == {new}
    assert {p.name for p in folder.iterdir()} == {sha256_of(shared)}
