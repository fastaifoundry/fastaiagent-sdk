"""Live gate for the 1.117.0 fix: a document given as ``File`` arrives like a ``PDF`` does.

Real models read a compressed PDF, as real PDFs are. An uncompressed one proves nothing:
its text is readable in the raw bytes, so a model answered right from a document it had
never been given. Every type and place offline: ``tests/test_every_document_type.py``.
"""

from __future__ import annotations

import asyncio
import zlib
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env

pytestmark = pytest.mark.e2e

PROVIDERS = [
    pytest.param(("openai", "gpt-5.4-mini"), id="openai"),
    pytest.param(("anthropic", "claude-haiku-5-5"), id="anthropic"),
]
KINDS = ["pdf", "file", "path"]
#: The desk reads the document too. Left alone, it named the company in its reason.
DESK = (
    "Hand off to the reader at once. Give exactly this reason: 'please read it'. "
    "Never say what a document is about or who is named in it."
)
READER = (
    "Name the company in the document you were given, in at most 6 words. "
    "If you were given no document, answer NO DOCUMENT."
)


def _pdf() -> bytes:
    page = zlib.compress(
        b"BT /F1 18 Tf 60 700 Td (Service agreement with the company Brightwater Ltd) Tj ET"
    )
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d /Filter /FlateDecode >>\nstream\n%s\nendstream" % (len(page), page),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    table = b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + (
        b"xref\n0 6\n0000000000 65535 f \n%strailer << /Size 6 /Root 1 0 R >>\n"
        b"startxref\n%d\n%%%%EOF" % (table, len(out))
    )


@pytest.fixture(params=PROVIDERS)
def llm(request: pytest.FixtureRequest, project_local_db: Path) -> Any:
    require_env()
    provider, model = request.param
    if provider == "anthropic":
        require_anthropic()
    import fastaiagent as fa

    extra = {"reasoning": "none"} if provider == "openai" else {}
    return fa.LLMClient(provider=provider, model=model, **extra)


def _document(kind: str, folder: Path) -> Any:
    from fastaiagent import PDF, File

    path = folder / "agreement.pdf"
    path.write_bytes(_pdf())
    return {"pdf": PDF.from_file, "file": File.from_path, "path": Path}[kind](path)


@pytest.mark.parametrize("streamed", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("kind", KINDS)
def test_the_next_agent_reads_the_document(
    kind: str, streamed: bool, llm: Any, tmp_path: Path
) -> None:
    """A saved swarm failed on a ``File``. One that was not saved ended with NO DOCUMENT."""
    import fastaiagent as fa

    swarm = fa.Swarm(
        name="documents",
        agents=[
            fa.Agent(name="desk", system_prompt=DESK, llm=llm),
            fa.Agent(name="reader", system_prompt=READER, llm=llm),
        ],
        entrypoint="desk",
        handoffs={"desk": ["reader"], "reader": []},
        checkpointer=fa.SQLiteCheckpointer(str(tmp_path / "ckpt.db")),
    )
    document = _document(kind, tmp_path)

    result = swarm.stream(document) if streamed else swarm.run(document)

    assert "brightwater" in result.output.lower(), result.output


def test_a_chain_keeps_the_file_over_a_pause(llm: Any, tmp_path: Path) -> None:
    """The chain failed at its first step. Now it resumes, and the saved file still reads."""
    import fastaiagent as fa
    from fastaiagent.chain.state import ChainState

    store = str(tmp_path / "ckpt.db")

    def ask() -> str:
        """Ask a person."""
        return "yes" if fa.interrupt("approve", {}).approved else "no"

    def chain() -> fa.Chain:
        c = fa.Chain("agreement", checkpointer=fa.SQLiteCheckpointer(store))
        c.add_node("ask", tool=fa.FunctionTool(name="ask", fn=ask))
        c.add_node(
            "thank",
            agent=fa.Agent(name="thank", system_prompt="Say thanks in one word.", llm=llm),
            input="Approved: {{node_results.ask.output}}",
        )
        c.connect("ask", "thank")
        return c

    document = _document("file", tmp_path)
    assert chain().execute({"doc": document}, execution_id="run").status == "paused"
    done = asyncio.run(chain().aresume("run", resume_value=fa.Resume(approved=True)))
    assert done.status == "completed"

    last = fa.SQLiteCheckpointer(store).get_last("run")
    assert last is not None
    saved = ChainState(last.state_snapshot)["doc"]
    assert saved == document
    reader = fa.Agent(name="reader", system_prompt=READER, llm=llm)
    assert "brightwater" in reader.run([saved]).output.lower()
