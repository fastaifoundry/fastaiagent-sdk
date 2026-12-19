"""Resolve ``module:attr`` / ``path/to/file.py:attr`` specs into live objects.

Shared by ``fastaiagent optimize``, ``fastaiagent eval run``, ``fastaiagent
agent`` and ``fastaiagent mcp`` so every CLI accepts the same target syntax.
Raises plain :class:`ValueError` so it stays CLI-framework-agnostic; Typer
callers wrap it into ``BadParameter``.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any, cast


def import_dotted(module_name: str) -> ModuleType:
    """``importlib.import_module`` that also finds modules in the current directory.

    A console script does not put the working directory on ``sys.path`` (``python
    -m`` and uvicorn do), so ``--runner myapp.flows:build_chain`` run from the
    project directory failed with ``No module named 'myapp'`` (1.95.0). The
    directory is appended, not prepended: an installed package and the standard
    library still win over a same-named file in it.
    """
    cwd = os.getcwd()
    if cwd not in sys.path:
        sys.path.append(cwd)
    return importlib.import_module(module_name)


def resolve_target(spec: str) -> Any:
    """Resolve ``path/to/file.py:attr`` or ``pkg.module:attr`` into a live object."""
    if ":" not in spec:
        raise ValueError(f"Expected 'path/to/file.py:attr' or 'pkg.module:attr', got {spec!r}")
    module_part, attr = spec.rsplit(":", 1)
    path = Path(module_part)
    if path.exists():
        module_name = path.stem
        spec_obj = importlib.util.spec_from_file_location(module_name, str(path))
        if spec_obj is None or spec_obj.loader is None:
            raise ValueError(f"Cannot load module from {path}")
        module = importlib.util.module_from_spec(spec_obj)
        sys.path.insert(0, str(path.parent.resolve()))
        spec_obj.loader.exec_module(module)
    else:
        module = import_dotted(module_part)
    if not hasattr(module, attr):
        raise ValueError(f"Module {module_part!r} has no attribute {attr!r}")
    return getattr(module, attr)


def resolve_agent_fn(obj: Any) -> Callable[..., Any]:
    """Coerce a resolved target into a callable an eval loop can drive.

    Accepts a plain callable, or any object exposing ``.run`` (e.g. an
    ``Agent``); ``Agent.run`` also gives eval access to ``.output`` /
    ``.trace_id`` on its result. A ``Chain`` (1.113.0) gives ``chain.execute``:
    each dataset row's ``input`` is then the chain's initial state, a dict.
    """
    from fastaiagent.chain.chain import Chain

    if isinstance(obj, Chain):
        return cast("Callable[..., Any]", obj.execute)
    run = getattr(obj, "run", None)
    if not callable(obj) and callable(run):
        return cast("Callable[..., Any]", run)
    if callable(obj):
        return cast("Callable[..., Any]", obj)
    raise ValueError(
        f"Target {obj!r} is neither callable nor an object with a callable .run method"
    )
