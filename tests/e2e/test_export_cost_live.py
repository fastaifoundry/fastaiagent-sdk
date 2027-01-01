"""Live gate for the 1.115.0 fix: what a trace cost, when a model has no known price.

Real runs on both models, one without a price, and the two together. The run's own result, the
Local UI, its Export button and ``export-trace`` must say the same. Every shape of trace:
``tests/test_export_cost.py``.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.conftest import require_anthropic, require_env

pytestmark = pytest.mark.e2e

MINI = ("openai", "gpt-5.4-mini")
HAIKU = ("anthropic", "claude-haiku-5-5")
#: Every chat model of OpenAI and Claude has a price since 1.115.0, so the ``db`` fixture takes this
#: one's out of the table: a model newer than the SDK.
NO_PRICE = ("openai", "gpt-6.1-terra")


@pytest.fixture
def db(project_local_db: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    require_env()
    import fastaiagent as fa
    from fastaiagent._internal import pricing

    monkeypatch.delitem(pricing._PRICING, NO_PRICE[1])
    fa.disconnect()
    yield project_local_db
    fa.disconnect()


def _agent(model: tuple[str, str], name: str = "sdk-cost") -> Any:
    if model[0] == "anthropic":
        require_anthropic()
    import fastaiagent as fa

    return fa.Agent(
        name=name,
        system_prompt="Answer in one word.",
        llm=fa.LLMClient(provider=model[0], model=model[1]),
    )


def _costs(db: Path, folder: Path) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    """The one trace in the file: its row in the list, its page, and its export."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from typer.testing import CliRunner

    from fastaiagent.cli.main import app
    from fastaiagent.ui.server import build_app

    with TestClient(build_app(db_path=str(db), no_auth=True)) as ui:
        (row,) = ui.get("/api/traces").json()["rows"]
        page = ui.get(f"/api/traces/{row['trace_id']}").json()
        button = ui.get(f"/api/traces/{row['trace_id']}/export").json()
    out = folder / "trace.json"
    done = CliRunner().invoke(
        app, ["export-trace", "--trace-id", row["trace_id"], "--output", str(out)]
    )
    assert done.exit_code == 0, done.output
    command = json.loads(out.read_text())
    assert command["trace"] == button["trace"]
    assert command["spans"] == button["spans"]
    return row, page, command


@pytest.mark.parametrize("model", [MINI, HAIKU], ids=["openai", "anthropic"])
def test_a_priced_run_exports_its_exact_cost(
    model: tuple[str, str], db: Path, tmp_path: Path
) -> None:
    run = _agent(model).run("Say hello")
    assert run.cost_known and run.cost > 0
    row, page, export = _costs(db, tmp_path)
    assert export["trace"]["cost_known"] is row["cost_known"] is page["cost_known"] is True
    assert export["trace"]["total_cost"] == pytest.approx(run.cost, abs=5.1e-09)
    assert row["total_cost_usd"] == page["total_cost_usd"] == pytest.approx(run.cost)


def test_a_model_with_no_price_is_not_free(db: Path, tmp_path: Path) -> None:
    run = _agent(NO_PRICE).run("Say hello")
    assert (run.cost, run.cost_known) == (0.0, False)
    row, page, export = _costs(db, tmp_path)
    assert (export["trace"]["total_cost"], export["trace"]["cost_known"]) == (0.0, False)
    for shown in (row, page):
        assert (shown["total_cost_usd"], shown["cost_known"]) == (None, False)


def test_a_partial_cost_is_marked(db: Path, tmp_path: Path) -> None:
    from fastaiagent.chain import Chain

    chain = Chain("sdk-cost-both")
    chain.add_node("priced", agent=_agent(HAIKU, "sdk-cost-priced"))
    chain.add_node("no-price", agent=_agent(NO_PRICE, "sdk-cost-no-price"))
    chain.connect("priced", "no-price")
    chain.execute({"input": "Say hello"})

    row, page, export = _costs(db, tmp_path)
    calls = {s["model"]: s["cost"] for s in export["spans"] if s["tokens"]}
    assert calls[HAIKU[1]] > 0
    assert calls[NO_PRICE[1]] is None
    assert export["trace"]["total_cost"] == calls[HAIKU[1]]
    assert export["trace"]["cost_known"] is row["cost_known"] is page["cost_known"] is False


def test_a_reply_without_token_counts_is_not_free(db: Path, tmp_path: Path) -> None:
    """Some OpenAI-compatible servers never send the counts. Here a relay to the real model drops
    them from its answer."""
    import httpx

    import fastaiagent as fa

    class _Relay(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_POST(self) -> None:  # noqa: N802
            answer = httpx.post(
                f"https://api.openai.com{self.path}",
                content=self.rfile.read(int(self.headers["Content-Length"])),
                headers={
                    "Authorization": self.headers["Authorization"],
                    "Content-Type": "application/json",
                },
                timeout=60,
            )
            said = answer.json()
            said.pop("usage", None)
            body = json.dumps(said).encode()
            self.send_response(answer.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    relay = ThreadingHTTPServer(("127.0.0.1", 0), _Relay)
    threading.Thread(target=relay.serve_forever, daemon=True).start()
    try:
        run = fa.Agent(
            name="sdk-cost",
            system_prompt="Answer in one word.",
            llm=fa.LLMClient(
                provider="openai",
                model=MINI[1],
                base_url=f"http://127.0.0.1:{relay.server_port}/v1",
                api_key=os.environ["OPENAI_API_KEY"],
            ),
        ).run("Say hello")
    finally:
        relay.shutdown()
        relay.server_close()
    assert run.output
    assert (run.cost, run.cost_known) == (0.0, False)
    row, page, export = _costs(db, tmp_path)
    assert (export["trace"]["total_cost"], export["trace"]["cost_known"]) == (0.0, False)
    assert row["cost_known"] is page["cost_known"] is False


def test_a_search_with_no_model_call_misses_nothing(db: Path, tmp_path: Path) -> None:
    from fastaiagent.kb import LocalKB

    kb = LocalKB(name="sdk-cost-faq", path=str(tmp_path / "kb"), search_type="keyword")
    kb.add("Returns are accepted within thirty days.")
    assert kb.search("returns")
    row, page, export = _costs(db, tmp_path)
    assert (export["trace"]["total_cost"], export["trace"]["cost_known"]) == (0.0, True)
    assert row["cost_known"] is page["cost_known"] is True
