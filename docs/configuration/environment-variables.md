# Environment variables

Every setting below can be provided as an environment variable. Where a
`connect(...)` keyword or CLI flag also exists, the explicit argument wins over
the environment.

**Booleans** accept `1`, `true`, `yes`, `on` and `0`, `false`, `no`, `off` —
case-insensitive, surrounding whitespace ignored. **An empty value counts as
unset** (a docker-compose `FOO:` or a Kubernetes `value: ""` means "I didn't set
this"), so it resolves to the documented default.

!!! warning "An unrecognised value on a 🔒 row fails closed"
    A typo is never silently favourable. `FASTAIAGENT_TRACE_PAYLOADS=ture`
    resolves to **off** (payloads stay local), and
    `FASTAIAGENT_ALLOW_PRIVATE_NETWORKS=ture` resolves to **not granted**. Every
    unparsed value logs a `WARNING` naming the variable, the value you set, and
    the accepted spellings, so it is visible rather than merely safe.

**Paths** expand `~` and `$VARS`. A relative path is resolved against the
process's working directory, which is why `~/…` is the right form for anything
two processes must share.

!!! tip "Security-relevant variables"
    The 🔒 rows change what leaves your machine or how the SDK is exposed. See
    [Security Posture](../security.md) for the full rationale.

`fastaiagent.config` exposes the same settings in code — see
[SDK configuration](sdk-config.md).

## Connection & platform

| Variable | Default | Purpose |
|---|---|---|
| `FASTAIAGENT_API_KEY` | — | Read by the CLI only: `fastaiagent auth status` and `auth env` prefer it over the saved credentials file. Python `connect()` never reads it; `api_key` is required, so pass it yourself (`fa.connect(api_key=os.environ["FASTAIAGENT_API_KEY"], ...)`). |
| `FASTAIAGENT_TARGET` | — | Your program address, shown in the console when you create an API key (`https://<label>-dev.api.fastaiagent.net`). Used by `connect()` and `fastaiagent connect` when no target is passed; with neither, they raise. No default since 1.100.0. |
| `FASTAIAGENT_PROJECT` | — | Read by the CLI only (`fastaiagent auth status` / `auth env`). Python `connect()` does not read it; pass `project=` to override the trace-export payload. |
| `FASTAIAGENT_CONSOLE_URL` | = target | Console origin for console deep links (split-origin dev). |
| `FASTAIAGENT_GOVERNANCE_FAIL_MODE` | `open` | 🔒 `closed` makes governed tool calls refuse when the policy can't be confirmed; `open` preserves fail-open. **Not a boolean**: only the literal `closed` hardens the gate, so a typo can never silently fail-*close* a production gate. An unrecognised value logs a warning and stays `open`. |

## Egress controls (what leaves the machine)

`connect()` logs the resolved posture of this whole section once, at `INFO`, so
you can see how your values were read.

| Variable | Default | Purpose |
|---|---|---|
| `FASTAIAGENT_TRACE_ENABLED` | `1` | 🔒 Master switch. Off disables tracing entirely — **no local capture** (no rows in `local.db`, no attachment bytes, no foreign-span capture) and therefore no export. |
| `FASTAIAGENT_TRACE_PAYLOADS` | `1` | 🔒 Off keeps prompts/outputs/tool-args **local only** — they stay in `local.db` (UI/Replay still work) but are stripped before spans reach the plane or any `add_exporter` target. Local capture is always full fidelity. |
| `FASTAIAGENT_EXPORT_EVALS` | `1` | 🔒 Off stops Agent-CI verdicts (metadata) from being pushed to the plane. |
| `FASTAIAGENT_EXPORT_EXPERIMENTS` | `0` | 🔒 On exports replay reruns and Playground calls to the plane and to `add_exporter` sinks. Off (the default, since 1.89.0) keeps them local: a rerun is not a run of the agent. `connect(export_experiments=...)` wins over it. |
| `FASTAIAGENT_EXPORT_CHECKPOINTS` | `1` | 🔒 Off stops checkpoint **state** replication to the plane. Local durability (SQLite/Postgres) is untouched — same-machine resume still works; you lose cross-machine/runner resume, plane disaster-recovery, and console state visibility. |
| `FASTAIAGENT_RESTORE_FROM_PLANE` | `1` | 🔒 Off stops a resume from pulling a run's state back from the plane when this machine has none. Keep it on for cross-machine resume and disaster recovery; turn it **off** to honour an erasure request, so a run whose local checkpoints were deliberately deleted is not resurrected. Deployment-wide by design — there is no per-call argument. |

## Storage & paths

| Variable | Default | Purpose |
|---|---|---|
| `FASTAIAGENT_LOCAL_DB` | `.fastaiagent/local.db` | Single SQLite file for traces, checkpoints, evals, prompts, KB. |
| `FASTAIAGENT_TRACE_DB_PATH` | = local db | *(deprecated)* separate trace DB path. |
| `FASTAIAGENT_CHECKPOINT_DB_PATH` | = local db | *(deprecated)* separate checkpoint DB path. |
| `FASTAIAGENT_PROMPT_DIR` | — | *(deprecated)* prompt directory. |
| `FASTAIAGENT_KB_DIR` | `.fastaiagent/kb` | Knowledge-base collections root (read by the UI's KB browser and the agent detail view). |
| `FASTAIAGENT_MODEL_CATALOG` | beside `local.db` | Path to the local UI's model-catalogue override file (JSON). |
| `FASTAIAGENT_DB_KEEP_PERMS` | `0` | 🔒 By default `local.db`/dir are tightened to owner-only (`0600`/`0700`) on open, removing group/other access. Turn on if you deliberately share the DB with a group. |
| `FASTAIAGENT_CACHE_DIR` | `.fastaiagent/cache/` | Sets `config.cache_dir`. **Read by nothing in the SDK today** — the library keeps no disk cache of its own. Kept because it is a public field; see [SDK configuration](sdk-config.md). |

## Local UI

| Variable | Default | Purpose |
|---|---|---|
| `FASTAIAGENT_UI_ENABLED` | `0` | *Deprecated; accepted and ignored since 1.89.0.* It used to switch on the guardrail event log in the agent's process. Guardrail events now follow `FASTAIAGENT_TRACE_ENABLED`, like spans. |
| `FASTAIAGENT_UI_HOST` | `127.0.0.1` | UI bind host, used when `fastaiagent ui` is started without `--host`. Non-loopback needs `--insecure-bind`. |
| `FASTAIAGENT_UI_PORT` | `7842` | UI bind port, used when `fastaiagent ui` is started without `--port`. |
| `FASTAIAGENT_UI_ALLOWED_HOSTS` | loopback only | 🔒 Comma-separated extra `Host` values to accept (anti DNS-rebinding). Add your proxy hostname when fronting the UI. |
| `FASTAIAGENT_UI_PROVIDER_ERRORS` | `detail` | 🔒 `redacted` hides a model provider's error reason in the Playground and shows only that the call failed. Use it when the UI is reachable by people who should not see provider responses. See [Playground](../ui/playground.md). |
| `FASTAIAGENT_UI_TRUST_PROXY` | `0` | 🔒 On makes the login/LLM rate limiters trust the first `X-Forwarded-For` hop. Set **only** behind a real reverse proxy; otherwise clients could spoof it to dodge throttling. |

## Replay

| Variable | Default | Purpose |
|---|---|---|
| `FASTAIAGENT_REPLAY_TOOL_POLICY` | `block` | 🔒 What a replay rerun does with tools you did not supply: `block` (they return an error), `error` (the rerun raises), or `live` (function tools run the implementation registered in the process, the behaviour before 1.89.0). **Not a boolean.** Anything else logs a warning and stays `block`. `with_tool_policy(...)` and `replay fork --tools` win over it; the Local UI's fork dialog sets every tool explicitly, so it ignores it. REST and MCP tools run only when named in `allow` / `--allow-tool`, whatever this says. See [Replay guarantees](../replay/guarantees.md#tools-a-rerun-runs-only-what-you-supply). |

## Multimodal

These set the process-wide defaults for every `LLMClient`; an explicit keyword
argument on a client always wins. See [SDK configuration](sdk-config.md).

| Variable | Default | Purpose |
|---|---|---|
| `FASTAIAGENT_PDF_MODE` | `auto` | `auto` \| `text` \| `vision` \| `native` — how PDFs are sent to the model. |
| `FASTAIAGENT_MAX_PDF_PAGES` | `20` | Page cap for vision-mode rendering. |
| `FASTAIAGENT_MAX_IMAGE_SIZE_MB` | provider's own cap | Per-image ceiling. Unset means each provider's own limit applies (Anthropic 5 MB, OpenAI 20 MB, …); setting it overrides them all. |
| `FASTAIAGENT_TRACE_FULL_IMAGES` | `0` | Keep a copy of each input image, PDF and file alongside the 256-px thumbnail, so Replay can rerun with the exact payload. Since 1.115.0 the copy is a file in `<local.db dir>/attachments/`, one per fingerprint, not a BLOB in `local.db`. Local only — see [Security Posture](../security.md#attachment-bytes). |

## Network, TLS & SSRF

| Variable | Default | Purpose |
|---|---|---|
| `FASTAIAGENT_LLM_VERIFY` | on | 🔒 **Tri-state, not a boolean**: a false value (`0`/`false`/`no`/`off`) disables TLS verification for LLM traffic **that didn't specify `verify=` explicitly** (an explicit `verify=True` is never downgraded); a true value forces it on; anything else is used as a CA-bundle path (`~` expands). Prefer the CA-bundle form over disabling. |
| `FASTAIAGENT_ALLOW_PRIVATE_NETWORKS` | `0` | 🔒 On lets the SSRF-guarded fetchers (multimodal, `RESTTool`, `MCPTool`) reach private/intranet hosts — and, since 1.92.0, any other non-global address such as a Tailscale `100.x` host. Loopback is already allowed for `MCPTool`. |
| `FASTAIAGENT_RUNNER_ALLOW_INSECURE` | `0` | 🔒 On allows `fastaiagent runner --connect` to a **non-loopback** plane over plaintext `http`. By default a remote plane must be `https`. |

## `fastaiagent agent serve`

| Variable | Default | Purpose |
|---|---|---|
| `FASTAIAGENT_SERVE_TOKEN` | unset | 🔒 Bearer token required on `/run`, `/run/stream`, `/resume` and `/cancel`. Set it for any network-exposed deployment (the default bind is `0.0.0.0` for containers). |

## Diagnostics

| Variable | Default | Purpose |
|---|---|---|
| `FASTAIAGENT_LOG_LEVEL` | `WARNING` | Sets `config.log_level`. **The SDK installs no logging handler** — it uses standard `logging` and inherits your application's configuration, so this field is informational. Configure verbosity with `logging.getLogger("fastaiagent").setLevel(...)`. |
| `FASTAIAGENT_DEFAULT_TIMEOUT` | `120` | Sets `config.default_timeout`. **Read by nothing in the SDK today** — every HTTP timeout is passed explicitly at its call site (`connect()` uses 10s, the outboxes 10s, `LLMClient` its own). Kept because it is a public field. |
