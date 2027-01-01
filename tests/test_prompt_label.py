"""``PromptRegistry.get(slug, label=...)``: the version deployed in the console (1.115.0).

The rule every test here holds: with a label the SDK returns the deployed text or raises.
It never runs another text: not a local prompt of the same name, not the newest version.

No mocks: requests go to a real localhost server that answers as the plane does, and the
registry is a real one on a temp SQLite file. The real plane is in
``tests/e2e/test_prompt_label_live.py``.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from fastaiagent._internal.errors import (
    PlatformAuthError,
    PlatformConnectionError,
    PlatformError,
    PlatformNotConnectedError,
    PromptError,
    PromptNotFoundError,
)
from fastaiagent.client import _connection
from fastaiagent.prompt import PromptRegistry

SLUG = "support-reply"
LOCAL = "LOCAL text nobody deployed"
SENTENCE = f"Prompt '{SLUG}' has no version deployed to 'production'. It is deployed to: staging."


def _text(version: int) -> str:
    return f"v{version} for {{{{product}}}}"


def _newest(version: int = 9) -> tuple[int, dict[str, Any]]:
    """The plane's reply without a label, and an older plane's reply with one."""
    return 200, {
        "slug": SLUG,
        "name": "Support Reply",
        "kind": "text",
        "content": _text(version),
        "variables": ["product"],
        "version": version,
        "metadata": {},
    }


def _deployed(version: int, label: str = "production") -> tuple[int, dict[str, Any]]:
    status, body = _newest(version)
    return status, {
        **body,
        "environment": label,
        "branch": "main",
        "version_id": f"id-of-{version}",
    }


NOT_DEPLOYED = (
    404,
    {
        "detail": {
            "error": "prompt_not_deployed",
            "label": "production",
            "deployed_labels": ["staging"],
            "detail": SENTENCE,
        }
    },
)


CHAT = (
    200,
    {
        **_deployed(1)[1],
        "kind": "chat",
        "content": None,
        "messages": [{"role": "system", "content": "Be kind."}],
    },
)


@pytest.fixture()
def plane(capture_server: Any) -> Iterator[Any]:
    before = (_connection.api_key, _connection.target, _connection.project_id)
    _connection.api_key = "fa_k_test"
    _connection.target = capture_server.url
    _connection.project_id = "project-a"
    try:
        yield capture_server
    finally:
        _connection.api_key, _connection.target, _connection.project_id = before


@pytest.fixture()
def reg(tmp_path: Path) -> PromptRegistry:
    """A registry that also holds a local prompt of the same name."""
    registry = PromptRegistry(path=str(tmp_path / "prompts.db"))
    registry.register(SLUG, LOCAL)
    return registry


def _asked(plane: Any) -> list[dict[str, list[str]]]:
    return [parse_qs(urlsplit(r["path"]).query) for r in plane.requests]


def _five_minutes_later(reg: PromptRegistry) -> None:
    """The five minutes are over."""
    for kept in reg._deployed.values():
        kept.look_again_at = 0.0


# --------------------------------------------------------------------------- #
# What a label gives
# --------------------------------------------------------------------------- #
def test_a_label_gives_the_deployed_version(plane: Any, reg: PromptRegistry) -> None:
    plane.set_response_sequence([_deployed(3)])

    prompt = reg.get(SLUG, label="production")

    assert _asked(plane) == [{"label": ["production"]}]
    assert (prompt.template, prompt.version, prompt.variables) == (_text(3), 3, ["product"])
    assert prompt.format(product="Acme") == "v3 for Acme"
    assert prompt.trace_attributes() == {
        "fastaiagent.prompt.name": SLUG,
        "fastaiagent.prompt.slug": SLUG,
        "fastaiagent.prompt.version": 3,
        "fastaiagent.prompt.environment": "production",
        "fastaiagent.prompt.version_id": "id-of-3",
    }


def test_without_a_label_nothing_changed(plane: Any, reg: PromptRegistry) -> None:
    plane.set_response_sequence([_newest(9), _newest(2)])

    newest, pinned = reg.get(SLUG), reg.get(SLUG, 2, "platform")

    assert _asked(plane) == [{}, {"version": ["2"]}]
    assert (newest.template, newest.version, pinned.version) == (_text(9), 9, 2)
    assert newest.environment is None and newest.version_id is None
    # A plane that says no still means the local prompt, as before.
    plane.set_response_sequence([NOT_DEPLOYED])
    reg.refresh(SLUG)
    assert reg.get(SLUG).template == LOCAL


@pytest.mark.parametrize("label_first", [True, False])
def test_a_labelled_and_an_unlabelled_call_keep_their_own_text(
    plane: Any, reg: PromptRegistry, label_first: bool
) -> None:
    plane.set_response_sequence(
        [_deployed(3), _newest(9)] if label_first else [_newest(9), _deployed(3)]
    )
    calls: list[dict[str, Any]] = [{"label": "production"}, {}]
    for _ in range(2):  # the second round comes from the cache
        got = {len(c): reg.get(SLUG, **c).version for c in (calls if label_first else calls[::-1])}
        assert got == {1: 3, 0: 9}
    assert len(plane.requests) == 2


def test_two_labels_keep_their_own_text(plane: Any, reg: PromptRegistry) -> None:
    plane.set_response_sequence([_deployed(3), _deployed(4, "staging")])
    for _ in range(2):
        assert reg.get(SLUG, label="production").version == 3
        assert reg.get(SLUG, label="staging").version == 4
    assert len(plane.requests) == 2


def test_a_rollback_arrives_after_five_minutes_or_a_refresh(
    plane: Any, reg: PromptRegistry
) -> None:
    plane.set_response_sequence([_deployed(2), _deployed(1), _deployed(2)])
    assert reg.get(SLUG, label="production").version == 2
    assert reg.get(SLUG, label="production").version == 2  # no request: five minutes
    assert len(plane.requests) == 1
    reg.refresh(SLUG)
    assert reg.get(SLUG, label="production").version == 1
    _five_minutes_later(reg)
    assert reg.get(SLUG, label="production").version == 2


# --------------------------------------------------------------------------- #
# Never another text
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("source", ["auto", "platform"])
def test_nothing_deployed_is_an_error_with_the_planes_own_sentence(
    plane: Any, reg: PromptRegistry, source: str
) -> None:
    plane.set_response_sequence([NOT_DEPLOYED])
    with pytest.raises(PromptNotFoundError) as err:
        reg.get(SLUG, source=source, label="production")
    assert str(err.value) == SENTENCE


def test_a_404_that_is_not_the_planes_names_the_prompt_and_the_label(
    plane: Any, reg: PromptRegistry
) -> None:
    plane.set_response_sequence([(404, "<html>not here</html>", "text/html")])
    with pytest.raises(PromptNotFoundError, match=f"'{SLUG}' \\(label 'production'\\) not found"):
        reg.get(SLUG, label="production")


def test_a_plane_that_ignores_the_label_is_refused(plane: Any, reg: PromptRegistry) -> None:
    plane.set_response_sequence([_newest(9), _newest(9)])
    for _ in range(2):  # and nothing of it was kept
        with pytest.raises(PlatformError, match="v1.13"):
            reg.get(SLUG, label="production")


def test_a_label_needs_a_connection(reg: PromptRegistry) -> None:
    assert not _connection.is_connected
    with pytest.raises(PlatformNotConnectedError):
        reg.get(SLUG, label="production")


def test_a_kept_text_is_not_served_after_disconnect(plane: Any, reg: PromptRegistry) -> None:
    plane.set_response_sequence([_deployed(3)])
    reg.get(SLUG, label="production")
    _connection.api_key = None
    with pytest.raises(PlatformNotConnectedError):
        reg.get(SLUG, label="production")


@pytest.mark.parametrize("wrong", [{"version": 3}, {"version": 0}, {"source": "local"}])
def test_a_label_with_a_version_or_the_local_registry_is_refused(
    plane: Any, reg: PromptRegistry, wrong: dict[str, Any]
) -> None:
    with pytest.raises(ValueError, match="label="):
        reg.get(SLUG, label="production", **wrong)
    assert plane.requests == []


def test_an_empty_label_is_asked_for_not_read_as_no_label(plane: Any, reg: PromptRegistry) -> None:
    """``label=os.environ.get("LABEL", "")`` must not turn into the newest version."""
    plane.set_response_sequence([_newest(9)])
    with pytest.raises(PlatformError):
        reg.get(SLUG, label="")


def test_a_chat_prompt_says_what_it_is(plane: Any, reg: PromptRegistry) -> None:
    plane.set_response_sequence([CHAT])
    with pytest.raises(PromptError, match="chat prompt"):
        reg.get(SLUG, label="production")


def test_another_project_never_gets_this_ones_text(plane: Any, reg: PromptRegistry) -> None:
    plane.set_response_sequence([_deployed(3), (503, {})])
    reg.get(SLUG, label="production")
    _connection.project_id = "project-b"
    with pytest.raises(PlatformConnectionError):
        reg.get(SLUG, label="production")


# --------------------------------------------------------------------------- #
# The plane is down
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("outage", ["503", "429", "connection refused"])
def test_the_last_text_stays_in_use_while_the_plane_is_down(
    plane: Any, reg: PromptRegistry, caplog: pytest.LogCaptureFixture, outage: str
) -> None:
    plane.set_response_sequence([_deployed(3)])
    reg.get(SLUG, label="production")
    _five_minutes_later(reg)
    if outage == "connection refused":
        plane.stop()
    else:
        plane.set_response_sequence([(int(outage), {}), (int(outage), {})])

    with caplog.at_level(logging.WARNING, logger="fastaiagent.prompt.registry"):
        for _ in range(3):  # one try, then a minute without asking again
            assert reg.get(SLUG, label="production").version == 3
        if outage != "connection refused":
            assert len(plane.requests) == 2
        reg.refresh(SLUG)  # asked for now, and still down
        assert reg.get(SLUG, label="production").version == 3
    (warning,) = caplog.messages
    assert SLUG in warning and "version 3" in warning


def test_after_the_outage_the_new_version_arrives(
    plane: Any, reg: PromptRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    plane.set_response_sequence([_deployed(3), (503, {}), _deployed(4), (503, {})])
    with caplog.at_level(logging.WARNING, logger="fastaiagent.prompt.registry"):
        seen = []
        for _ in range(4):
            seen.append(reg.get(SLUG, label="production").version)
            _five_minutes_later(reg)
    assert seen == [3, 3, 4, 4]
    assert len(caplog.messages) == 2  # a second outage is said again


def test_down_from_the_start_is_an_error(plane: Any, reg: PromptRegistry) -> None:
    plane.set_response_sequence([(503, {})])
    with pytest.raises(PlatformConnectionError):
        reg.get(SLUG, label="production")


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (NOT_DEPLOYED, PromptNotFoundError),
        ((401, {}), PlatformAuthError),
        (CHAT, PromptError),
        (_newest(), PlatformError),
    ],
    ids=["no longer deployed", "key refused", "now a chat prompt", "label ignored"],
)
def test_a_no_from_the_plane_ends_the_kept_text(
    plane: Any, reg: PromptRegistry, answer: Any, error: type[Exception]
) -> None:
    plane.set_response_sequence([_deployed(3), answer, (503, {})])
    reg.get(SLUG, label="production")
    _five_minutes_later(reg)
    with pytest.raises(error):
        reg.get(SLUG, label="production")
    with pytest.raises(PlatformConnectionError):  # and an outage does not bring it back
        reg.get(SLUG, label="production")
