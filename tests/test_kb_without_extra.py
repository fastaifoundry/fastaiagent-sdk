"""``LocalKB`` without the ``[kb]`` extra says which extra it needs (1.111.0).

FAISS comes only with ``fastaiagent[kb]``. The default ``LocalKB`` (hybrid search)
failed on its first ``add()`` with a bare ``No module named 'faiss'``. Each test runs
in its own process with FAISS blocked the way a core-only install lacks it
(``sys.modules[...] = None`` makes the import fail), whatever this venv has.
"""

from __future__ import annotations

import subprocess
import sys

PRELUDE = (
    "import sys\n"
    "sys.modules['faiss'] = None\n"
    "from fastaiagent.kb import LocalKB\n"
    "from fastaiagent.kb.embedding import SimpleEmbedder\n"
)


def _run(body: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", PRELUDE + body], capture_output=True, text=True, timeout=120
    )


def test_the_default_kb_names_the_extra() -> None:
    proc = _run(
        "kb = LocalKB(name='t', persist=False, embedder=SimpleEmbedder())\n"
        "try:\n"
        "    kb.add('Refunds take 5 days.')\n"
        "except ModuleNotFoundError as err:\n"
        "    print('RAISED', err.name, '|', err)\n"
    )
    assert "RAISED faiss" in proc.stdout, proc.stdout + proc.stderr
    assert "pip install 'fastaiagent[kb]'" in proc.stdout
    assert "search_type='keyword'" in proc.stdout


def test_keyword_search_needs_no_extra() -> None:
    proc = _run(
        "kb = LocalKB(name='k', persist=False, search_type='keyword')\n"
        "kb.add('ERR-4012 payment failed')\n"
        "kb.add('Shipping takes 3 days')\n"
        "print('HIT', kb.search('ERR-4012', top_k=1)[0].chunk.content)\n"
    )
    assert "HIT ERR-4012 payment failed" in proc.stdout, proc.stdout + proc.stderr
