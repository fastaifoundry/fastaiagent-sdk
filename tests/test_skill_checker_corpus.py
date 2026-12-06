"""The skill's checker catches the wrong guesses coding assistants make (1.111.0).

``scripts/check_imports.py`` is what the skill tells an assistant to run before it
says its code is done (rule 10). The 2026-12 skills audit fed it 20 typical wrong
guesses and it caught 8: it resolved imports and module attributes and stopped at
the first class, so a wrong keyword (``AgentConfig(max_steps=6)``), an invented
method (``agent.run_sync``) or a key in the file all passed as "0 error(s)".

Each case below is a file an assistant could write; the checker runs on it the
way the skill says to (a subprocess, the project's interpreter, ``-I``). The second
half are the cases a checker this eager must *not* flag.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "fastaiagent"
    / "skills"
    / "fastaiagent-sdk"
    / "scripts"
    / "check_imports.py"
)
FAKE_KEY = "sk-proj-" + "abcdefghijklmnopqrstuv"  # built here so this file holds no key

# (id, code, "error" | "warn", text the report must contain)
CAUGHT = [
    (
        "removed-adapter",
        "from fastaiagent.integrations.langchain import enable\n",
        "error",
        "removed in 1.96.0",
    ),
    (
        "removed-discover",
        "from fastaiagent.tool import discover_tools\n",
        "error",
        "MCPTool.from_server",
    ),
    (
        "invented-name",
        "from fastaiagent.guardrail import PIIGuardrail\n",
        "error",
        "cannot import PIIGuardrail",
    ),
    (
        "fa-attr-invented",
        "import fastaiagent as fa\nfa.run_agent('x')\n",
        "error",
        "fastaiagent.run_agent does not exist",
    ),
    (
        "connect-no-target",
        "import os\nimport fastaiagent as fa\nfa.connect(api_key=os.environ['K'])\n",
        "warn",
        "connect() needs target",
    ),
    ("dead-host", "TARGET = 'https://app.fastaiagent.net'\n", "warn", "not a live address"),
    (
        "private-import-exported",
        "from fastaiagent._internal.errors import ToolExecutionError\n",
        "warn",
        "import ToolExecutionError from fastaiagent",
    ),
    (
        "agent-model-kwarg",
        "from fastaiagent import Agent\nAgent(name='a', model='gpt-5-mini')\n",
        "error",
        "put it in llm=LLMClient(model=...)",
    ),
    (
        "agent-limit-kwarg",
        "from fastaiagent import Agent\nAgent(name='a', max_iterations=6)\n",
        "error",
        "put it in config=AgentConfig(max_iterations=...)",
    ),
    (
        "config-guessed-kwarg",
        "from fastaiagent import AgentConfig\nAgentConfig(max_steps=6)\n",
        "error",
        "did you mean max_iterations?",
    ),
    (
        "config-through-module-alias",
        "import fastaiagent as fa\nfa.AgentConfig(max_cost=0.05)\n",
        "error",
        "did you mean max_cost_usd?",
    ),
    (
        "llm-client-typo",
        "from fastaiagent import LLMClient\nLLMClient(provider='openai', modle='gpt-5-mini')\n",
        "error",
        "did you mean model?",
    ),
    (
        "class-attr-invented",
        "from fastaiagent import Agent\nAgent.from_config({})\n",
        "error",
        "Agent has no attribute 'from_config'",
    ),
    (
        "method-invented-on-instance",
        "from fastaiagent import Agent\na = Agent(name='a')\na.run_sync('x')\n",
        "error",
        "Agent objects have no attribute 'run_sync'",
    ),
    (
        "method-invented-on-a-call",
        "from fastaiagent import Agent\nAgent(name='a').execute('x')\n",
        "error",
        "no attribute 'execute'",
    ),
    (
        "method-kwarg-on-instance",
        "from fastaiagent import Chain\nc = Chain('c')\nc.connect('a', 'b', max_loops=3)\n",
        "error",
        "has no keyword 'max_loops'",
    ),
    (
        "supervisor-kwarg",
        "from fastaiagent import Supervisor\nSupervisor(name='s', agents=[])\n",
        "error",
        "did you mean workers?",
    ),
    (
        "aliased-class",
        "from fastaiagent import Agent as A\nA.nonexistent()\n",
        "error",
        "Agent has no attribute 'nonexistent'",
    ),
    (
        "removed-value",
        "import asyncio\nfrom fastaiagent import Agent\na = Agent(name='a')\n"
        "asyncio.run(a.arun('x', wait_for_approval=True))\n",
        "error",
        "removed in 1.76.0",
    ),
    (
        "plain-fn-in-tools",
        "from fastaiagent import Agent\ndef f(x: str) -> str:\n    return x\n"
        "Agent(name='a', tools=[f])\n",
        "error",
        "f is a plain function in tools",
    ),
    (
        "tool-no-replay-class",
        "from fastaiagent import tool\n@tool\ndef f(x: str) -> str:\n    '''f'''\n    return x\n",
        "warn",
        "without replay_class",
    ),
    (
        "function-tool-no-replay-class",
        "from fastaiagent import FunctionTool\nFunctionTool(name='f', fn=print)\n",
        "warn",
        "without replay_class",
    ),
    (
        # replay_class travels in **tool_kwargs; a Copilot run in the audit left it unset.
        "mcp-tools-no-replay-class",
        "from fastaiagent import MCPTool\ntools = MCPTool.from_server(server_url='http://h/mcp')\n",
        "warn",
        "MCPTool.from_server without replay_class",
    ),
    (
        "key-in-code",
        f"from fastaiagent import LLMClient\nLLMClient(model='gpt-5-mini', api_key='{FAKE_KEY}')\n",
        "warn",
        "looks like a key",
    ),
    (
        "provider-without-model",
        "from fastaiagent import LLMClient\nLLMClient(provider='anthropic')\n",
        "error",
        "needs model=",
    ),
    (
        "gateway-without-model",
        "from fastaiagent import LLMClient\nLLMClient(provider='custom', base_url='http://gw/v1')\n",
        "warn",
        "sends 'gpt-4o-mini'",
    ),
]

CLEAN = [
    (
        "good-agent",
        "from fastaiagent import Agent, AgentConfig, LLMClient, tool\n"
        "@tool(replay_class='read_only')\ndef f(x: str) -> str:\n    '''f'''\n    return x\n"
        "agent = Agent(name='a', llm=LLMClient(provider='openai', model='gpt-5-mini'),"
        " tools=[f], config=AgentConfig(max_iterations=6, max_cost_usd=0.05))\n"
        "result = agent.run('x')\nprint(result.output, agent.name, agent.config.max_iterations)\n",
    ),
    (
        "chain-names-from-the-chain-package",
        "from fastaiagent.chain import Chain, NodeType, node, interrupt, idempotent\n"
        "@node(output_key='o')\ndef n(x: str) -> str:\n    return x\n",
    ),
    (
        "mcp-tools-with-replay-class",
        "from fastaiagent import MCPTool\n"
        "tools = MCPTool.from_server(server_url='http://h/mcp', replay_class='read_only')\n",
    ),
    (
        "attribute-the-file-sets",
        "from fastaiagent import Agent\na = Agent(name='a')\na.team = 'x'\nprint(a.team)\n",
    ),
    (
        "name-rebound-to-something-else",
        "from fastaiagent import Agent\na = Agent(name='a')\na = object()\na.anything()\n",
    ),
    (
        "parameter-shadows-an-import",
        "from fastaiagent import tool\ndef show(tool):\n    return tool.whatever\n",
    ),
    (
        "instance-attribute-set-in-init",
        "from fastaiagent import LLMClient\n"
        "c = LLMClient(model='gpt-5-mini')\nprint(c.region, c.model)\n",
    ),
    (
        "decorated-tool-in-tools",
        "from fastaiagent import Agent, tool\n@tool(replay_class='read_only')\n"
        "def f(x: str) -> str:\n    '''f'''\n    return x\nAgent(name='a', tools=[f])\n",
    ),
    ("key-from-the-environment", "import os\nkey = os.environ['OPENAI_API_KEY']\n"),
]


def _check(tmp_path: Path, name: str, code: str, *extra: str) -> subprocess.CompletedProcess:
    src = tmp_path / f"{name.replace('-', '_')}.py"
    src.write_text(code, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *extra, src.name],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize("cid,code,kind,text", CAUGHT, ids=[c[0] for c in CAUGHT])
def test_the_checker_catches_a_wrong_guess(
    tmp_path: Path, cid: str, code: str, kind: str, text: str
) -> None:
    proc = _check(tmp_path, cid, code)
    out = proc.stdout
    assert f": {kind}: " in out and text in out, out + proc.stderr
    assert proc.returncode == (1 if kind == "error" else 0), out
    if kind == "warn":
        assert _check(tmp_path, cid, code, "--strict").returncode == 1


@pytest.mark.parametrize("cid,code", CLEAN, ids=[c[0] for c in CLEAN])
def test_the_checker_passes_correct_code(tmp_path: Path, cid: str, code: str) -> None:
    proc = _check(tmp_path, cid, code)
    assert proc.returncode == 0 and "0 error(s), 0 warning(s)" in proc.stdout, (
        proc.stdout + proc.stderr
    )


def test_a_key_is_never_printed_in_full(tmp_path: Path) -> None:
    proc = _check(tmp_path, "key", f"KEY = '{FAKE_KEY}'\n")
    assert "looks like a key" in proc.stdout
    assert FAKE_KEY not in proc.stdout + proc.stderr


def test_a_folder_check_skips_virtual_environments(tmp_path: Path) -> None:
    """``check_imports.py .`` from a project root must not crawl an environment's
    site-packages, whatever the folder is called."""
    bad = "from fastaiagent import NotARealName\n"
    (tmp_path / "app.py").write_text("from fastaiagent import Agent\n", encoding="utf-8")
    for env in ("venv", "env", ".venv", "my-env"):
        pkg = tmp_path / env / "lib" / "site-packages" / "x"
        pkg.mkdir(parents=True)
        (pkg / "bad.py").write_text(bad, encoding="utf-8")
    (tmp_path / "my-env" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "."],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "checked 1 file(s)" in proc.stdout


def test_a_folder_check_skips_the_installed_skill_copies(tmp_path: Path) -> None:
    """``fastaiagent skills install`` puts this checker in ``.agents/skills`` and
    ``.claude/skills``. A check of ``.`` read those copies and warned about its own
    dead-address constant, once per copy (found re-checking the Copilot audit runs)."""
    (tmp_path / "app.py").write_text("from fastaiagent import Agent\n", encoding="utf-8")
    for tool in (".agents", ".claude", ".github"):
        copy = tmp_path / tool / "skills" / "fastaiagent-sdk" / "scripts"
        copy.mkdir(parents=True)
        (copy / "check_imports.py").write_text(SCRIPT.read_text(encoding="utf-8"), "utf-8")
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "."],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "checked 1 file(s): 0 error(s), 0 warning(s)" in proc.stdout, proc.stdout
    # A file named on the command line is still checked, hidden folder or not.
    hidden = tmp_path / ".agents" / "mine.py"
    hidden.write_text("from fastaiagent import NotARealName\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), str(hidden)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 1 and "NotARealName" in proc.stdout, proc.stdout
