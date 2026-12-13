#!/usr/bin/env python3
"""Check a Python file's use of fastaiagent against the installed SDK.

    python check_imports.py path/to/file.py [more files or folders ...]

Errors (exit 1):
  * an import, or an ``fa.X`` attribute, that does not exist or was removed;
  * a keyword argument an SDK class, function or method does not take
    (``AgentConfig(max_steps=6)``, ``Agent(model="gpt-5.4-mini")``);
  * an attribute or method an SDK class does not have, also through ``import ... as``
    and on a variable built from the class (``agent = Agent(...)``; ``agent.run_sync()``);
  * a keyword value the SDK removed (``arun(..., wait_for_approval=True)``);
  * a module called like a function;
  * a plain function in ``tools=[...]`` (it needs ``@tool`` or ``FunctionTool``);
  * ``LLMClient(provider="anthropic" | "bedrock" | "ollama")`` with no ``model=``.
Warnings (``warn:``; they change the exit code only with ``--strict``):
  * ``connect()`` with no target, or the dead platform address;
  * an import from a private module that also has a public import;
  * a tool with no ``replay_class``;
  * something in the file that looks like a key (shown masked, never in full);
  * ``LLMClient(provider="azure" | "custom")`` with no ``model=`` (it sends ``gpt-4o-mini``).

It runs no code from the files it checks. It sees what is written, not what happens
at run time: a name bound in another module or an object returned by a call is not
followed. Passing it means the names and keywords exist, not that the code is right;
run the offline test and one real run as well.

Exit code: 0 clean, 1 at least one error, 2 the SDK is not importable or a path is
unreadable. Needs only the standard library plus the installed ``fastaiagent``.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import difflib
import importlib
import inspect
import re
import sys
import textwrap
import types
from pathlib import Path
from typing import Any

ROOT = "fastaiagent"

# Names/modules that older answers still use. Matched on the dotted name an import
# or attribute chain resolves to (or fails to resolve to).
REMOVED: dict[str, str] = {
    "fastaiagent.integrations.langchain": (
        "removed in 1.96.0. Use enable_otel_capture() with LangChain's own OpenTelemetry"
        " instrumentation."
    ),
    "fastaiagent.integrations.crewai": (
        "removed in 1.96.0. Use enable_otel_capture() with CrewAI's own OpenTelemetry"
        " instrumentation."
    ),
    "fastaiagent.integrations.pydanticai": (
        "removed in 1.96.0. Use enable_otel_capture() with Pydantic AI's own OpenTelemetry"
        " instrumentation."
    ),
    "fastaiagent.integrations.agent_name": "removed in 1.96.0 with the framework adapters.",
    "fastaiagent.discover_tools": "removed. Use MCPTool.from_server(...) (needs the [mcp] extra).",
    "fastaiagent.tool.discover_tools": (
        "removed. Use MCPTool.from_server(...) (needs the [mcp] extra)."
    ),
    "fastaiagent.tool.mcp.discover_tools": (
        "removed. Use MCPTool.from_server(...) (needs the [mcp] extra)."
    ),
}

# Keyword values the SDK still accepts as a parameter but refuses at run time.
REMOVED_VALUES: dict[tuple[str, object], str] = {
    ("wait_for_approval", True): (
        "wait_for_approval=True was removed in 1.76.0 and raises ValueError. A policy pause"
        " returns status='paused'; your app resumes it with aresume(run_id,"
        " resume_value=Resume(approved=...))."
    ),
}

# Guesses common enough to name the real keyword for, ahead of a spelling match.
KEYWORD_GUESSES: dict[str, str] = {
    "max_steps": "max_iterations",
    "max_turns": "max_iterations",
    "max_iters": "max_iterations",
    "max_cost": "max_cost_usd",
    "cost_limit": "max_cost_usd",
    "timeout": "timeout_seconds",
    "max_tokens_total": "max_total_tokens",
    "token_budget": "max_total_tokens",
    "instructions": "system_prompt",
    "agents": "workers",
}

# Built-in providers with no model of their own. The first group raises at
# LLMClient(...) since 1.111.0; the second falls back to the OpenAI id gpt-4o-mini,
# which an Azure deployment or an OpenAI-compatible gateway may or may not serve.
MODEL_REQUIRED = ("anthropic", "bedrock", "ollama")
OPENAI_DEFAULT_MODEL = ("azure", "custom")

DEAD_ADDRESS = "app.fastaiagent.net"
# Besides these, a folder walk skips every hidden folder (.venv, .git, and the installed copies
# of this skill in .agents/ and .claude/) and any folder holding a pyvenv.cfg.
SKIP_DIRS = {"venv", "env", "node_modules", "__pycache__", "site-packages"}


class Report:
    def __init__(self) -> None:
        self.problems = 0
        self.warnings = 0
        self._lines: set[tuple[str, int, str]] = set()

    def problem(self, path: Path, line: int, msg: str) -> None:
        if (str(path), line, f"error: {msg}") not in self._lines:
            self.problems += 1
            self._lines.add((str(path), line, f"error: {msg}"))

    def warn(self, path: Path, line: int, msg: str) -> None:
        if (str(path), line, f"warn: {msg}") not in self._lines:
            self.warnings += 1
            self._lines.add((str(path), line, f"warn: {msg}"))

    def flush(self) -> None:
        for path, line, text in sorted(self._lines):
            print(f"{path}:{line}: {text}")


# ----------------------------------------------------------------- the installed SDK
def _import(dotted: str) -> types.ModuleType | None:
    try:
        return importlib.import_module(dotted)
    except ImportError:
        return None


def _member(owner: types.ModuleType, name: str) -> tuple[bool, object | None]:
    """``owner.name`` the way Python finds it: an attribute first, else a submodule.

    Order matters here: ``fastaiagent.tool`` is both a submodule and (re-exported on the
    package) the ``@tool`` decorator, and ``fa.tool`` / ``from fastaiagent import tool`` give
    the decorator. Imports of a *module path* (``from fastaiagent.tool import X``) go through
    ``_import`` instead, which gives the submodule.
    """
    if hasattr(owner, name):
        return True, getattr(owner, name)
    sub = _import(f"{owner.__name__}.{name}")
    return (sub is not None), sub


def _is_sdk(obj: object) -> bool:
    if isinstance(obj, types.ModuleType):
        return obj.__name__ == ROOT or obj.__name__.startswith(ROOT + ".")
    mod = getattr(obj, "__module__", None) or ""
    return mod == ROOT or mod.startswith(ROOT + ".")


def _hint(dotted: str) -> str:
    for prefix, text in REMOVED.items():
        if dotted == prefix or dotted.startswith(prefix + "."):
            return f" ({text})"
    return ""


_INSTANCE_ATTRS: dict[type, frozenset[str] | None] = {}


def _instance_attrs(cls: type) -> frozenset[str] | None:
    """Every attribute an instance of an SDK class can have: class attributes, model and
    dataclass fields, and each ``self.x = ...`` in the source of the class and its SDK
    bases. ``None`` when that cannot be known (a ``__getattr__``, unreadable source)."""
    if cls not in _INSTANCE_ATTRS:
        _INSTANCE_ATTRS[cls] = _collect_instance_attrs(cls)
    return _INSTANCE_ATTRS[cls]


def _collect_instance_attrs(cls: type) -> frozenset[str] | None:
    names: set[str] = set(dir(cls))
    for klass in cls.__mro__:
        if klass is object:
            continue
        if "__getattr__" in vars(klass):
            return None
        names.update(getattr(klass, "model_fields", {}) or {})
        names.update(getattr(klass, "__private_attributes__", {}) or {})
        if dataclasses.is_dataclass(klass):
            names.update(f.name for f in dataclasses.fields(klass))
        slots = vars(klass).get("__slots__", ())
        names.update([slots] if isinstance(slots, str) else slots)
        if not _is_sdk(klass):
            continue
        try:
            tree = ast.parse(textwrap.dedent(inspect.getsource(klass)))
        except (OSError, TypeError, SyntaxError):
            return None
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.ctx, ast.Store)
                and isinstance(node.value, ast.Name)
                and node.value.id == "self"
            ):
                names.add(node.attr)
            elif (
                isinstance(node, ast.Call)
                and len(node.args) >= 2
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id == "self"
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):  # setattr(self, "x", ...) / object.__setattr__(self, "x", ...)
                names.add(node.args[1].value)
    return frozenset(names)


def _class_has(cls: type, name: str) -> bool:
    if hasattr(cls, name) or name in (getattr(cls, "model_fields", {}) or {}):
        return True
    return dataclasses.is_dataclass(cls) and name in {f.name for f in dataclasses.fields(cls)}


def _suggest(name: str, choices: object) -> str:
    pool = [c for c in choices if isinstance(c, str) and not c.startswith("_")]  # type: ignore[attr-defined]
    if name in KEYWORD_GUESSES and KEYWORD_GUESSES[name] in pool:
        return f" (did you mean {KEYWORD_GUESSES[name]}?)"
    close = difflib.get_close_matches(name, pool, n=1, cutoff=0.75)
    return f" (did you mean {close[0]}?)" if close else ""


# ----------------------------------------------------------------- the file
class _File:
    """What one file binds to the SDK, and the checks that need it."""

    def __init__(self, path: Path, tree: ast.Module, rep: Report) -> None:
        self.path, self.tree, self.rep = path, tree, rep
        self.names: dict[str, object] = {}  # local name -> SDK module/class/function
        self.instances: dict[str, type] = {}  # local name -> the SDK class it was built from
        self.stored: dict[str, set[str]] = {}  # instance name -> attributes the file sets
        self.root = _import(ROOT)

    # -- bindings
    def bind_imports(self) -> None:
        rep, path = self.rep, self.path
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for item in node.names:
                    if item.name != ROOT and not item.name.startswith(ROOT + "."):
                        continue
                    module = _import(item.name)
                    if module is None:
                        rep.problem(
                            path, node.lineno, f"cannot import {item.name}{_hint(item.name)}"
                        )
                    elif item.asname:
                        self.names[item.asname] = module
                    elif self.root is not None:  # `import fastaiagent.a.b` binds the top package
                        self.names[ROOT] = self.root
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level or (mod != ROOT and not mod.startswith(ROOT + ".")):
                    continue
                owner = _import(mod)
                if owner is None:
                    rep.problem(path, node.lineno, f"cannot import {mod}{_hint(mod)}")
                    continue
                for item in node.names:
                    if item.name == "*":
                        continue
                    ok, imported = _member(owner, item.name)
                    if not ok:
                        dotted = f"{mod}.{item.name}"
                        rep.problem(
                            path,
                            node.lineno,
                            f"cannot import {item.name} from {mod}{_hint(dotted)}"
                            + _suggest(item.name, dir(owner)),
                        )
                        continue
                    self.names[item.asname or item.name] = imported
                    if not isinstance(imported, types.ModuleType):
                        self._warn_private(mod, item.name, imported, node.lineno)

    def bind_instances(self) -> None:
        """``x = SDKClass(...)`` where that is the only thing ``x`` is ever bound to."""
        built: dict[str, set[type]] = {}
        other: set[str] = set()
        for node in ast.walk(self.tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                cls = None
                if isinstance(node.value, ast.Call):
                    obj, _, _ = self.resolve(node.value.func, instances=False)
                    if inspect.isclass(obj) and _is_sdk(obj):
                        cls = obj
                for t in targets:
                    if isinstance(t, ast.Name) and cls is not None:
                        built.setdefault(t.id, set()).add(cls)
                    else:
                        other.update(n.id for n in ast.walk(t) if isinstance(n, ast.Name))
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                other.update(n.id for n in ast.walk(node.target) if isinstance(n, ast.Name))
            elif isinstance(node, ast.withitem) and node.optional_vars is not None:
                other.update(n.id for n in ast.walk(node.optional_vars) if isinstance(n, ast.Name))
            elif isinstance(node, (ast.AugAssign, ast.NamedExpr)):
                other.update(n.id for n in ast.walk(node.target) if isinstance(n, ast.Name))
            elif isinstance(node, ast.arg):
                other.add(node.arg)
            elif isinstance(node, ast.ExceptHandler) and node.name:
                other.add(node.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                other.add(node.name)
            elif (
                isinstance(node, ast.Attribute)
                and isinstance(node.ctx, ast.Store)
                and isinstance(node.value, ast.Name)
            ):
                self.stored.setdefault(node.value.id, set()).add(node.attr)
        # A name an import binds and the file binds again is not followed at all.
        for name in other | set(built):
            self.names.pop(name, None)
        self.instances = {
            n: next(iter(c)) for n, c in built.items() if len(c) == 1 and n not in other
        }

    # -- resolution
    def resolve(
        self, expr: ast.expr, instances: bool = True
    ) -> tuple[object | None, str | None, bool]:
        """``(object, label, is_instance)`` for a name/attribute chain rooted at an SDK
        name; reports the first link that does not exist. ``(None, None, False)`` when
        the chain is not rooted at the SDK or leaves what can be known."""
        chain: list[str] = []
        cur = expr
        while isinstance(cur, ast.Attribute):
            chain.append(cur.attr)
            cur = cur.value
        chain.reverse()
        obj: object | None
        if isinstance(cur, ast.Name) and cur.id in self.names:
            obj, label, inst = self.names[cur.id], cur.id, False
        elif instances and isinstance(cur, ast.Name) and cur.id in self.instances:
            obj, label, inst = self.instances[cur.id], cur.id, True
        elif instances and isinstance(cur, ast.Call):  # SDKClass(...).method
            built, blabel, binst = self.resolve(cur.func)
            if not (inspect.isclass(built) and _is_sdk(built)) or binst:
                return None, None, False
            obj, label, inst = built, f"{blabel}(...)", True
        else:
            return None, None, False
        for part in chain:
            line = getattr(expr, "lineno", 1)
            if isinstance(obj, types.ModuleType) and not inst:
                ok, nxt = _member(obj, part)
                if not ok:
                    walked = f"{obj.__name__}.{part}"
                    self.rep.problem(
                        self.path,
                        line,
                        f"{walked} does not exist{_hint(walked)}" + _suggest(part, dir(obj)),
                    )
                    return None, None, False
                obj, label = nxt, f"{label}.{part}"
            elif inspect.isclass(obj) and _is_sdk(obj):
                cls = obj
                if inst:
                    known = _instance_attrs(cls)
                    allowed = self.stored.get(label, set())
                    if known is not None and part not in known and part not in allowed:
                        self.rep.problem(
                            self.path,
                            line,
                            f"{cls.__name__} objects have no attribute {part!r}"
                            + _suggest(part, known),
                        )
                        return None, None, False
                elif not _class_has(cls, part):
                    self.rep.problem(
                        self.path,
                        line,
                        f"{cls.__name__} has no attribute {part!r}" + _suggest(part, dir(cls)),
                    )
                    return None, None, False
                member = inspect.getattr_static(cls, part, None)
                if isinstance(member, (staticmethod, classmethod)) or inspect.isfunction(member):
                    obj, label, inst = getattr(cls, part), f"{label}.{part}", False
                else:  # a field, a property, an instance attribute: its type is not known here
                    return None, None, False
            else:
                return None, None, False
        return obj, label, inst

    # -- checks
    def check_attributes(self) -> None:
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                self.resolve(node)

    def check_calls(self) -> None:
        tools_ok = self._tool_names()
        for node in ast.walk(self.tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for deco in node.decorator_list:
                    if not isinstance(deco, ast.Call):
                        obj, label, _ = self.resolve(deco)
                        self._warn_replay(obj, label, [], deco.lineno)
            if not isinstance(node, ast.Call):
                continue
            obj, label, inst = self.resolve(node.func)
            if obj is None or inst or label is None:
                continue
            line = node.lineno
            if isinstance(obj, types.ModuleType) and not callable(obj):
                fn = getattr(obj, label.rsplit(".", 1)[-1], None)
                public = getattr(self.root, label.rsplit(".", 1)[-1], None)
                better = (
                    f"; use `from {ROOT} import {fn.__name__}`"
                    if fn is not None and fn is public
                    else ""
                )
                self.rep.problem(
                    self.path, line, f"{label}(...) calls the module {obj.__name__}{better}"
                )
                continue
            if not (_is_sdk(obj) and callable(obj)):
                continue
            try:
                sig = inspect.signature(obj)
            except (TypeError, ValueError):
                continue
            params = sig.parameters
            has_var_kw = any(p.kind is p.VAR_KEYWORD for p in params.values())
            keywords = [k for k in node.keywords if k.arg is not None]
            if not has_var_kw:
                named = {n for n, p in params.items() if p.kind is not p.POSITIONAL_ONLY}
                for k in keywords:
                    if k.arg not in named:
                        self.rep.problem(
                            self.path,
                            line,
                            f"{label}() has no keyword {k.arg!r}"
                            + (self._placement_hint(params, k.arg) or _suggest(k.arg, named)),
                        )
            for k in keywords:
                try:
                    value = ast.literal_eval(k.value)
                except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
                    continue
                if (
                    k.arg in params
                    and isinstance(value, (bool, int, str))
                    and (k.arg, value) in REMOVED_VALUES
                ):
                    self.rep.problem(self.path, line, REMOVED_VALUES[(k.arg, value)])
            self._warn_replay(obj, label, node.keywords, line)
            self._check_tools_list(node, tools_ok)
            self._warn_llm_model(obj, node)

    def check_text(self, source: str) -> None:
        for lineno, text in enumerate(source.splitlines(), 1):
            if DEAD_ADDRESS in text:
                self.rep.warn(
                    self.path,
                    lineno,
                    f"{DEAD_ADDRESS} is not a live address. Never invent a platform address;"
                    " take it from FASTAIAGENT_TARGET or the user.",
                )
            for kind, masked in _secrets(text)[:1]:  # one per line: patterns overlap
                self.rep.warn(
                    self.path,
                    lineno,
                    f"this looks like a key ({kind}: {masked}). Never put a key in code; read"
                    " it from the environment (for example OPENAI_API_KEY).",
                )

    def check_connect(self) -> None:
        """``connect()`` has no default target since 1.100.0."""
        connect = getattr(self.root, "connect", None)
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Call):
                continue
            obj, _, _ = self.resolve(node.func)
            if connect is None or obj is not connect:
                continue
            has_target = any(k.arg in ("target", None) for k in node.keywords)
            if not has_target and len(node.args) < 2:
                self.rep.warn(
                    self.path,
                    node.lineno,
                    "connect() needs target=... (or FASTAIAGENT_TARGET in the environment);"
                    " there is no default since 1.100.0.",
                )

    # -- helpers
    def _warn_private(self, mod: str, name: str, imported: object, line: int) -> None:
        """A name imported from a private module (``fastaiagent._internal...``) that the
        package also exports: say to use the public import, which survives refactors."""
        if not any(part.startswith("_") for part in mod.split(".")):
            return
        if self.root is not None and getattr(self.root, name, None) is imported:
            self.rep.warn(
                self.path, line, f"import {name} from {ROOT} ({ROOT}.{name}), not from {mod}."
            )

    def _placement_hint(self, params: Any, kw: str) -> str:
        """``Agent(max_iterations=6)`` / ``Agent(model=...)``: say where the setting goes."""
        config_cls = getattr(self.root, "AgentConfig", None)
        llm_cls = getattr(self.root, "LLMClient", None)
        if "config" in params and config_cls is not None and kw in config_cls.model_fields:
            return f" (a run setting: put it in config=AgentConfig({kw}=...))"
        if "llm" in params and llm_cls is not None and kw in inspect.signature(llm_cls).parameters:
            return f" (a model setting: put it in llm=LLMClient({kw}=...))"
        return ""

    def _warn_replay(
        self, obj: object, label: str | None, keywords: list[ast.keyword], line: int
    ) -> None:
        """Rule 6: a tool says what replaying it does. Applies to anything whose
        signature has ``replay_class`` (``@tool``, ``FunctionTool``, ``RESTTool`` ...), and to
        a classmethod that hands ``**kwargs`` to such a class (``MCPTool.from_server``)."""
        if obj is None or not (_is_sdk(obj) and callable(obj)) or isinstance(obj, types.ModuleType):
            return
        try:
            params = inspect.signature(obj).parameters
        except (TypeError, ValueError):
            return
        takes = "replay_class" in params
        owner = getattr(obj, "__self__", None)
        if not takes and inspect.isclass(owner) and _is_sdk(owner):
            forwards = any(p.kind is p.VAR_KEYWORD for p in params.values())
            try:
                takes = forwards and "replay_class" in inspect.signature(owner).parameters
            except (TypeError, ValueError):
                takes = False
        if takes and not any(k.arg in ("replay_class", None) for k in keywords):
            self.rep.warn(
                self.path,
                line,
                f"{label} without replay_class=: say whether it is 'read_only', 'idempotent' or"
                " 'side_effecting' (unset means side_effecting).",
            )

    def _tool_names(self) -> set[str]:
        """Plain module-level functions: defined once, with no decorator, never rebound."""
        defs: dict[str, list[ast.AST]] = {}
        for n in self.tree.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defs.setdefault(n.name, []).append(n)
        rebound = {
            t.id
            for n in ast.walk(self.tree)
            if isinstance(n, ast.Assign)
            for t in n.targets
            if isinstance(t, ast.Name)
        }
        return {
            name
            for name, nodes in defs.items()
            if len(nodes) == 1
            and not getattr(nodes[0], "decorator_list", None)
            and name not in rebound
        }

    def _check_tools_list(self, call: ast.Call, plain: set[str]) -> None:
        for k in call.keywords:
            if k.arg != "tools" or not isinstance(k.value, (ast.List, ast.Tuple)):
                continue
            for item in k.value.elts:
                if isinstance(item, ast.Name) and item.id in plain:
                    self.rep.problem(
                        self.path,
                        item.lineno,
                        f"{item.id} is a plain function in tools=[...]: decorate it with @tool"
                        " (from fastaiagent import tool) or wrap it in FunctionTool.",
                    )

    def _warn_llm_model(self, obj: object, call: ast.Call) -> None:
        if obj is not getattr(self.root, "LLMClient", None):
            return
        kws = {k.arg: k.value for k in call.keywords}
        provider = kws.get("provider", call.args[0] if call.args else None)
        has_model = "model" in kws or None in kws or len(call.args) >= 2
        if not isinstance(provider, ast.Constant) or not isinstance(provider.value, str):
            return
        if has_model:
            return
        if provider.value in MODEL_REQUIRED:
            self.rep.problem(
                self.path,
                call.lineno,
                f"LLMClient(provider={provider.value!r}) needs model= (there is no default"
                f" {provider.value} model; it raises ValueError).",
            )
        elif provider.value in OPENAI_DEFAULT_MODEL:
            self.rep.warn(
                self.path,
                call.lineno,
                f"LLMClient(provider={provider.value!r}) with no model= sends 'gpt-4o-mini';"
                " pass the model (or Azure deployment) name it serves.",
            )


def _secrets(text: str) -> list[tuple[str, str]]:
    """``(kind, masked value)`` for each key-like string on a line. Uses the SDK's own
    detector, which masks what it finds."""
    try:
        from fastaiagent._internal.safety_detectors import detect_secrets
    except ImportError:  # pragma: no cover - an SDK without it
        found = re.findall(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_\-]{20,}", text)
        return [("api_key", f"{v[:4]}… ({len(v)} chars)") for v in found]
    return [(m.kind, m.masked) for m in detect_secrets(text)]


def _check_file(path: Path, rep: Report) -> None:
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        print(f"{path}: cannot read: {err}", file=sys.stderr)
        raise SystemExit(2) from err
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as err:
        rep.problem(path, err.lineno or 1, f"syntax error: {err.msg}")
        return
    f = _File(path, tree, rep)
    f.check_text(source)
    f.bind_imports()
    f.bind_instances()
    f.check_attributes()
    f.check_calls()
    f.check_connect()


def _skip(directory: Path) -> bool:
    return (
        directory.name.startswith(".")
        or directory.name in SKIP_DIRS
        or (directory / "pyvenv.cfg").exists()
    )


def _collect(paths: list[str]) -> list[Path]:
    files: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            for x in sorted(p.rglob("*.py")):
                rel = x.relative_to(p)
                parents = [p.joinpath(*rel.parts[:i]) for i in range(1, len(rel.parts))]
                if not any(_skip(d) for d in parents):
                    files.append(x)
        elif p.is_file():
            files.append(p)
        else:
            print(f"{raw}: no such file or folder", file=sys.stderr)
            raise SystemExit(2)
    return files


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("paths", nargs="+", help="Python files or folders to check")
    ap.add_argument("--strict", action="store_true", help="exit 1 on warnings too")
    args = ap.parse_args(argv)

    try:
        importlib.import_module(ROOT)
    except Exception as err:  # not only ImportError: say what actually failed
        print(
            f"fastaiagent could not be imported by {sys.executable}:"
            f" {type(err).__name__}: {err}\n"
            "If it is not installed, install it (pip install fastaiagent) in the environment"
            " you run this with. If it is installed, the error above is the reason; run"
            f' `{sys.executable} -c "import fastaiagent"` to see the full traceback.',
            file=sys.stderr,
        )
        return 2

    rep = Report()
    files = _collect(args.paths)
    for f in files:
        _check_file(f, rep)
    rep.flush()
    print(f"checked {len(files)} file(s): {rep.problems} error(s), {rep.warnings} warning(s)")
    if rep.problems or (args.strict and rep.warnings):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
