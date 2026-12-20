"""An e2e gate must not change what the next gate tests (not marked ``e2e``: runs everywhere).

Gates that need only a model key set ``E2E_SKIP_PLATFORM=1``. Seven once did it with
``os.environ.setdefault`` and never undid it, so every plane gate that ran later in
the same session silently skipped its plane step. ``conftest._restore_skip_platform_flag``
now puts the flag back after every test in this folder.

The two tests run in file order: the first leaks the flag the way those gates did, the
second checks that the next test sees the value the session started with.
"""

from __future__ import annotations

import os

_AT_IMPORT = os.environ.get("E2E_SKIP_PLATFORM")
_LEAKED = "leaked-by-an-earlier-test"


def test_a_gate_sets_the_flag_and_does_not_undo_it() -> None:
    os.environ["E2E_SKIP_PLATFORM"] = _LEAKED
    assert os.environ["E2E_SKIP_PLATFORM"] == _LEAKED


def test_the_next_gate_sees_the_flag_as_the_session_had_it() -> None:
    assert os.environ.get("E2E_SKIP_PLATFORM") == _AT_IMPORT
