# Installation

## Requirements

- Python 3.10 or higher
- pip (or your preferred package manager)

## Install

```bash
pip install fastaiagent
```

The core install is deliberately small and **permissively licensed throughout** —
no copyleft anywhere in the resolved tree. A `clean-core` CI job installs the
package with no extras on every pull request and fails the build if an AGPL or
GPL package appears, or if the library-usage surface (`run_guardrail`,
`plane_guardrails_for_agent`, guardrail evaluation) stops working without extras.
Dropping the SDK into an existing LangGraph, CrewAI or Pydantic AI project should
not drag a licence review along with it.

## Optional Integrations

FastAIAgent uses optional dependencies to keep the core package lightweight.

| Extra | What It Adds | Install Command |
|-------|-------------|-----------------|
| `openai` | OpenAI SDK auto-tracing | `pip install "fastaiagent[openai]"` |
| `anthropic` | Anthropic SDK auto-tracing | `pip install "fastaiagent[anthropic]"` |
| `pdf` | Local PDF decoding — text, page count, page rendering (pypdfium2) | `pip install "fastaiagent[pdf]"` |
| `kb` | Local knowledge base (FastEmbed + faiss + `pdf`) | `pip install "fastaiagent[kb]"` |
| `qdrant` | Qdrant vector store for the knowledge base | `pip install "fastaiagent[qdrant]"` |
| `chroma` | Chroma vector store for the knowledge base | `pip install "fastaiagent[chroma]"` |
| `mcp` | MCP tools (`MCPTool`) and `Agent.as_mcp_server` | `pip install "fastaiagent[mcp]"` |
| `otel-export` | OpenTelemetry OTLP exporter | `pip install "fastaiagent[otel-export]"` |
| `postgres` | Postgres durability backend (psycopg3) | `pip install "fastaiagent[postgres]"` |
| `redis` | Redis-backed memory (`Memory(location="redis://...")`) | `pip install "fastaiagent[redis]"` |
| `safety` | Presidio NER backend for PII detection (download a spaCy model after installing) | `pip install "fastaiagent[safety]"` |
| `ui` | The [Local UI](../ui/index.md) server (`fastaiagent ui`) | `pip install "fastaiagent[ui]"` |
| `all` | Every extra in this table | `pip install "fastaiagent[all]"` |

!!! note "The Local UI needs the `ui` extra"

    The UI's pages ship in every install, but the server that shows them
    (FastAPI, uvicorn) comes with the `ui` extra. With a plain
    `pip install fastaiagent`, `fastaiagent ui` stops with exit code `2` and
    prints the command to run: `pip install 'fastaiagent[ui]'`.

A LangGraph, CrewAI or Pydantic AI agent needs no extra: install the framework
and its OpenInference instrumentor next to `fastaiagent`. The `[langchain]`,
`[crewai]` and `[pydanticai]` extras were removed in 1.96.0. See
[Use fastaiagent with your existing framework](../integrations/frameworks.md).

!!! note "Local PDF decoding is optional — three ways to avoid it"

    `PDF.extract_text()`, `PDF.page_count()`, `PDF.to_page_images()`,
    `LocalKB.add("file.pdf")` and Local UI PDF thumbnails decode locally, which
    the core install does not ship an engine for. You have three options:

    1. **Do nothing.** `pdf_mode="auto"` (the default) selects `native` for
       Claude 3.5/3.7/4.x, GPT-4o/4.1/5/o-series, Azure, Bedrock Claude and
       Gemini — the raw PDF goes to the provider and nothing is parsed locally.
    2. **Bring your own parser** —
       `PDF.from_file(p, text=my_parser.extract(p))`. No engine involved.
    3. **Install the extra** — `pip install "fastaiagent[pdf]"`.

    See [PDFs](../multimodal/pdfs.md).

## Development Setup

```bash
git clone https://github.com/fastaifoundry/fastaiagent-sdk.git
cd fastaiagent-sdk
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev,all]"
```

## Verify Installation

```python
import fastaiagent
print(fastaiagent.__version__)  # the installed version, e.g. 1.109.0
```

## Environment Variables

| Variable | Purpose | Required |
|----------|---------|----------|
| `OPENAI_API_KEY` | OpenAI API calls | If using OpenAI provider |
| `ANTHROPIC_API_KEY` | Anthropic API calls | If using Anthropic provider |
| `FASTAIAGENT_API_KEY` | Platform API key. Read by the CLI only; Python `connect()` never reads it, so pass `api_key=os.environ["FASTAIAGENT_API_KEY"]` | Optional |
| `FASTAIAGENT_PROJECT` | Platform project name. Read by the CLI only; Python `connect()` takes `project=` | Optional |

## Next Steps

- [Build Your First Agent](first-agent.md)
- [Use fastaiagent with a coding assistant](coding-assistants.md) — `fastaiagent skills install` teaches Claude Code, Copilot, Cursor and Antigravity this SDK's real API
- [Explore the Documentation](../index.md)
