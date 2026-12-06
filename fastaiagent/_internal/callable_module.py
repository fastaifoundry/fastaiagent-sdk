"""A module that, called, runs the function it is named after (1.111.0).

``fastaiagent.chain.node``, ``.interrupt`` and ``.idempotent`` are modules that
share their name with the function they define. ``from fastaiagent.chain import
node`` therefore gave the *module*: ``@node(...)`` raised ``TypeError: 'module'
object is not callable``, and ``interrupt(...)`` failed only when a run reached
the gate. The public import is ``from fastaiagent import node`` (the 2026-12
skills audit found assistants guessing the other one).

Re-exporting the functions from ``fastaiagent.chain`` would shadow the modules,
and then ``import fastaiagent.chain.node as m`` and ``mock.patch`` paths through
them would get the function. Instead the module stays a module and calling it
calls its function.
"""

from __future__ import annotations

import sys
import types
from typing import Any


def make_module_callable(module_name: str, func_name: str) -> None:
    """Make ``sys.modules[module_name](...)`` call its ``func_name``."""

    class _CallableModule(types.ModuleType):
        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            # Looked up on every call, so patching the function still applies.
            return getattr(self, func_name)(*args, **kwargs)

    sys.modules[module_name].__class__ = _CallableModule
