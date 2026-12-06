"""Every Python snippet in the packaged skills runs, not only parses.

``test_skills_package`` parses each snippet and checks its names with the skill's own
checker. That does not catch a snippet whose names all exist but which raises when run:
a keyword the SDK refuses, a value it rejects, an extra it imports without saying so.
An assistant copies these snippets as they are, so each one is run here as its own
script, in an empty folder, with no model key and no platform in the environment.

Two kinds are not run:

* a snippet with a ``# needs:`` line, which says what it needs (a key, a platform, an
  extra) and is run by hand when it changes;
* the few in ``NOT_STANDALONE`` below, which are one file of a project rather than a
  script. Each entry must still match exactly one snippet, so a stale one fails.

In the ``.[dev]`` CI job (no ``kb`` or ``ui`` extra) a plain snippet that quietly needs
one of those fails here, which is the point: give it a ``# needs:`` line.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_ROOT = REPO_ROOT / "fastaiagent" / "skills"
_FENCE_RE = re.compile(r"^```(\w*)[^\n]*\n(.*?)^```", re.S | re.M)

# (file under fastaiagent/skills, text unique to the snippet) -> why it is not run alone.
NOT_STANDALONE: dict[tuple[str, str], str] = {
    (
        "fastaiagent-sdk/SKILL.md",
        "from my_app.agents import build_agent",
    ): "an entry point that imports the user's own package",
    (
        "fastaiagent-sdk/references/evals.md",
        '@pytest_dataset("cases.jsonl")',
    ): "a pytest file that reads a dataset file next to it",
    (
        "fastaiagent-sdk/references/tools.md",
        "mcp.run()  # stdio",
    ): "an MCP stdio server: it waits on stdin until its client closes it",
}


def _snippets() -> list[tuple[str, int, str]]:
    out = []
    for md in sorted(SKILLS_ROOT.rglob("*.md")):
        text = md.read_text(encoding="utf-8")
        for m in _FENCE_RE.finditer(text):
            if m.group(1) not in ("python", "py"):
                continue
            line = text.count("\n", 0, m.start(2)) + 1
            out.append((md.relative_to(SKILLS_ROOT).as_posix(), line, m.group(2)))
    return out


def _exemption(rel: str, body: str) -> str | None:
    for (path, marker), why in NOT_STANDALONE.items():
        if path == rel and marker in body:
            return why
    return None


def _offline_env() -> dict[str, str]:
    """The environment minus every model key and every platform setting."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.endswith("_API_KEY") and not k.startswith("FASTAIAGENT_")
    }
    env["PYTHONIOENCODING"] = "utf-8"
    return env


SNIPPETS = _snippets()
RUNNABLE = [s for s in SNIPPETS if "# needs:" not in s[2] and _exemption(s[0], s[2]) is None]


def test_there_are_runnable_snippets() -> None:
    # A regex or layout change that finds nothing would pass every case below.
    assert len(RUNNABLE) >= 30, len(RUNNABLE)


def test_each_exemption_matches_exactly_one_snippet() -> None:
    for (path, marker), why in NOT_STANDALONE.items():
        hits = [s for s in SNIPPETS if s[0] == path and marker in s[2]]
        assert len(hits) == 1, f"{path}: {marker!r} ({why}) matches {len(hits)} snippets"
        assert "# needs:" not in hits[0][2], f"{path}: {marker!r} has a needs line; drop the entry"


@pytest.mark.parametrize(
    "rel,line,body", RUNNABLE, ids=[f"{rel}:{line}" for rel, line, _ in RUNNABLE]
)
def test_snippet_runs_as_a_script(rel: str, line: int, body: str, tmp_path: Path) -> None:
    script = tmp_path / "snippet.py"
    script.write_text(body, encoding="utf-8")
    proc = subprocess.run(
        # -I: the snippet's folder, not the repo, is what a bare import would see.
        [sys.executable, "-I", str(script)],
        cwd=tmp_path,
        env=_offline_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    assert proc.returncode == 0, (
        f"{rel}:{line} exited {proc.returncode}\n--- stdout\n{proc.stdout[-2000:]}"
        f"\n--- stderr\n{proc.stderr[-4000:]}"
    )
