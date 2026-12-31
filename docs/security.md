# Security Posture

This page consolidates the SDK's security-relevant features so you can
review them in one place before shipping a FastAIAgent-powered system
to production.

## Local data storage

The SDK writes all trace, checkpoint, eval-run, and project data to a
local SQLite database at `./.fastaiagent/local.db`, relative to the
working directory, by default (`FASTAIAGENT_LOCAL_DB` overrides the path;
see [Environment variables](configuration/environment-variables.md)).
Nothing leaves your machine unless you explicitly:

* Call `fastaiagent.connect(...)` to push artifacts to the platform.
* Register a custom OTel `SpanExporter` via
  `fastaiagent.trace.add_exporter(...)`.

The local database is kept readable and writable **only by the owning OS
user**: the SDK tightens the database's directory to `0700` and `local.db` to
`0600` on every open, removing any group/other access (it never touches
owner bits, and never loosens perms that are already stricter). This also
repairs databases created by older versions that left them world-readable.
If you deliberately share the directory with a group, opt out with
`FASTAIAGENT_DB_KEEP_PERMS=1`. Back it up like any other state directory.

### Deleted text is erased from the file

*Since 1.115.0.* SQLite marks a deleted row's space as free and leaves its text
in the file, where anyone who opens `local.db` in a text editor can find it. The
SDK now overwrites it:

| What you do | What is erased |
|---|---|
| Delete a trace in the Local UI | Its text and images, and its words in the search index |
| `fastaiagent traces purge` or `traces scrub-secrets` | The same, and everything deleted earlier, by any version: the file is rebuilt |
| `fastaiagent traces prune`, or change or delete a note | The text. Single words of a pruned trace can stay in the search index until the next purge |

If you deleted traces or scrubbed a key with an older version, run
`fastaiagent traces purge --older-than-days N` or `traces scrub-secrets` once
after upgrading. It cleans the file even when it finds nothing to delete.

This covers the database file only. Backups and copies you already made keep the
text, and so does a control plane that received the trace. A kept original image
is a separate file, deleted the ordinary way.

## Local UI authentication

The bundled Local UI (`fastaiagent ui`) ships with three modes:

* **Password auth (the default):** the first `fastaiagent ui` start
  prompts you to create a username and password (stored in `auth.json`;
  `fastaiagent ui reset-password` deletes it so the next start prompts
  again). Uses bcrypt + itsdangerous-signed cookies. CSRF middleware
  enforces a double-submit token on every state-changing request.
* **No-auth (opt-in, throwaway use):** `fastaiagent ui --no-auth` skips the
  login. The UI still binds to `127.0.0.1` and is unreachable from other
  hosts unless you pass `--insecure-bind`.
* **Custom OAuth / SSO:** Wrap the FastAPI app with your own auth
  middleware; see [Local UI / Deployment](deployment/index.md).

The CSRF middleware is exhaustively tested in
`tests/test_ui_server.py` via `_CSRFAwareTestClient`.

**DNS-rebinding & cross-origin protection.** The server validates the `Host`
header against a loopback allowlist, so a page that rebinds its own domain to
`127.0.0.1` (arriving with `Host: evil.example`) is rejected with 400. It also
rejects state-changing requests carrying a cross-origin `Origin` header, which
protects the `--no-auth` API from CORS-simple writes a malicious page might
trigger. Set `FASTAIAGENT_UI_ALLOWED_HOSTS` (comma-separated) to permit a proxy
hostname. Non-browser clients (curl, scripts) send no `Origin` and are
unaffected.

**Brute-force / rate-limit keys.** The login lockout and the playground
LLM rate limiter are keyed on the client IP. By default this is the real
peer address, so a client can't rotate an `X-Forwarded-For` header to dodge
the limit. If you front the UI with a reverse proxy, set
`FASTAIAGENT_UI_TRUST_PROXY=1` so the first `X-Forwarded-For` hop is used
instead — do this **only** when a trusted proxy is actually in front, or
clients could spoof it again.

## Trace payload controls

Trace spans can carry full prompt messages, tool inputs/outputs, and
model responses. Two independent levers gate what gets stored:

### `FASTAIAGENT_TRACE_PAYLOADS=0` — keep payloads local, never export them

FastAIAgent is **local-first**: your local store (`local.db`) and the
tools that read it — the Local UI and Agent Replay — are always full
fidelity, because Replay reconstructs a run from the captured prompts and
outputs. So payload capture is controlled at the **export boundary**, not
at capture.

When `FASTAIAGENT_TRACE_PAYLOADS=0` is set, payload-bearing attributes
(`gen_ai.request.messages`, `gen_ai.response.content`,
`gen_ai.response.tool_calls`, `gen_ai.request.tools`, the model's reasoning
text `gen_ai.response.reasoning` (1.91.0), agent/chain
inputs and outputs, system prompts, tool args/results, retrieved
documents, and recalled memory) are **stripped before spans leave the
machine** — both when pushed to the control plane and when sent to any
exporter registered via `fastaiagent.trace.add_exporter(...)`. Structural
metadata (provider, model, token counts, finish reasons, tool schemas,
latencies) always flows. This is the setting to use for a connected /
enterprise deployment where sensitive content must not egress but you
still want full local debugging.

**Span events are gated too, since 1.62.0.** A span carries two content
channels — its attributes and its *events* — and until 1.62.0 only the
first was filtered. That gap did not need anyone to write an event by
hand: OpenTelemetry records an exception on the enclosing span
automatically, and a blocked guardrail raises inside the agent's own span
carrying its `result.message`. For an `llm_judge` rule that message is the
judge's entire raw reply; for `groundedness` it quotes the unsupported
claims out of the model's answer. Both are model output over your content,
and both used to leave with `FASTAIAGENT_TRACE_PAYLOADS=0` set.

`exception.message` and `exception.stacktrace` (`SENSITIVE_EVENT_ATTR_KEYS`)
are now dropped on egress alongside the attribute keys, on both the
control-plane and third-party exporter paths. `exception.type` is kept
deliberately — a class name is structural, so you can still see *that* a
`GuardrailBlockedError` occurred and where, without the text. As with
attributes, `local.db` keeps full fidelity, so the Local UI and Replay are
unaffected.

**And the span status, since 1.62.0.** A span's `Status` carries a free-text
*description*, and for a guardrail span that description **is** the rule's
failure message. Because the egress filter rebuilt only the attributes, that
text still reached any exporter registered with
`fastaiagent.trace.add_exporter(...)` — a Datadog or Jaeger backend, say — with
the gate on. The description is now withheld there too; the status **code**
always survives, so an errored span still reads as errored. The control plane
receives the status as a bare code.

Since 1.115.0 the description of a failed step that recorded no exception is saved
as the attribute `otel.status_description`, and so it also goes to a connected
plane. It is treated like the text of an exception: `FASTAIAGENT_TRACE_PAYLOADS=0`
holds it back, a `RedactionPolicy` masks it, and keys are masked before it is saved.

So a span has **three** content channels, and all three are gated:

| Channel | Registry | Filter |
|---|---|---|
| `attributes` | `SENSITIVE_ATTR_KEYS` + `SENSITIVE_ATTR_PREFIXES` | `apply_export_policy` |
| `events` | `SENSITIVE_EVENT_ATTR_KEYS` | `apply_event_export_policy` |
| `status.description` | — | `otel._filtered_status` |

With a `RedactionPolicy` installed and payload export left on, all three are
**masked** rather than dropped — you keep the diagnostic, without the values.

**Integration-captured spans, since 1.67.0.** A span produced by a third-party
instrumentor (LangChain, CrewAI, PydanticAI, any OpenTelemetry/OpenInference/
OpenLLMetry source) carries its prompt and completion on *its own* attribute
keys. `trace.normalize` copies that text onto the canonical keys the UI reads —
`gen_ai.prompt`, `gen_ai.completion`, `gen_ai.response.text` and their
`fastaiagent.`-namespaced forms — and leaves the originals (`input.value`,
`output.value`, and the indexed `gen_ai.prompt.N.content` /
`llm.input_messages.N.message.content` families) in place. None of those were in
the registry, so for every integration-captured agent both the copy and the
original egressed with `FASTAIAGENT_TRACE_PAYLOADS` turned off. They are all
gated now — the indexed families by prefix, since there is no bounded set of
names to enumerate. Local capture is unchanged, so the Local UI's trace search
still matches on them.

**Current OpenTelemetry GenAI keys, since 1.96.0.** The newer GenAI conventions
put a whole conversation on single keys — `gen_ai.input.messages`,
`gen_ai.output.messages`, `gen_ai.system_instructions`,
`gen_ai.tool.call.arguments`, `gen_ai.tool.call.result` — and Pydantic AI's own
instrumentation adds `pydantic_ai.all_messages` and `final_result`; the
OpenInference CrewAI instrumentor adds `crew_tasks` (the request text) and
`crew_agents` (role, goal, backstory). None of these were registered, so a run
captured with `enable_otel_capture()` sent them with `FASTAIAGENT_TRACE_PAYLOADS`
off. They are gated now. Tool schemas (`gen_ai.tool.definitions`,
`tool.parameters`) are structure and still leave.

To capture *nothing at all* (not even locally), disable tracing entirely
with `FASTAIAGENT_TRACE_ENABLED=0` — see the next section.

### `FASTAIAGENT_TRACE_ENABLED` — the master switch

Off means **no capture at all**, not "capture and discard". The switch is
applied where the tracer provider is built, so the SDK hands out OpenTelemetry's
no-op tracer: spans are non-recording, attributes are never serialized, nothing
is written to `local.db`, no attachment bytes are stored, foreign-span capture
does not attach itself to anyone else's provider, and no exporter is registered
because there is nothing to export.

The cost is the Local UI and Replay along with it — there is no trace to read.
If you want local debugging but no egress, that is
`FASTAIAGENT_TRACE_PAYLOADS=0`, not this.

With tracing off, `result.trace_id` degrades to the all-zero trace id rather
than raising; code that stores or logs it keeps working.

!!! warning "This started working in 1.67.0"
    `trace_enabled` was parsed and documented from the beginning but read by
    nothing, so anyone who set it has been capturing traces regardless. Setting
    it now does what it always said it did.

### Attachment bytes

Multimodal inputs (`Image`, `PDF`, and since 1.115.0 `File`) are persisted to
the `trace_attachments` table in `local.db`, separately from span attributes:

| What | When | Where it can go |
|---|---|---|
| 256-px JPEG thumbnail, and the original's sha256 | always | `local.db` only |
| original bytes (the kept copy) | only when `fastaiagent.config.trace_full_images` is on | `<local.db dir>/attachments/<sha256>` (a `full_data` BLOB in `local.db` before 1.115.0); a portable export bundle you ask for |

Since 1.115.0 the kept copy is a file beside `local.db`, written once per
fingerprint (owner-only permissions, in an owner-only folder), instead of a
BLOB per row. `fastaiagent traces prune` (`TraceStore.prune_acked`) deletes the
attachment rows of traces that have no spans left and every kept copy no row
refers to, leaving anything written in the last hour to a run that may still be
in progress; until 1.115.0 pruning left attachments behind. `fastaiagent traces
purge --attachments` deletes the purged traces' rows and, at once, their kept
copies that no remaining trace uses. Since 1.115.0 it also deletes attachments
whose trace is already gone, except those written in the last hour, and deleting
a trace in the Local UI deletes its attachments. Before, the UI left them, and
they still opened.

The root span also records the input's layout, `agent.input.parts` (its text
parts verbatim, and the paths and URLs its media came from), so a replay can
rebuild it. That attribute is in `SENSITIVE_ATTR_KEYS`: kept locally, stripped
from exports with payloads off.

Neither channel rides the span export path, so **no attachment bytes reach the
control plane or any `add_exporter` target**, with the payload gate on or off.

Two local surfaces do hand the originals back, deliberately and
**ungated by `FASTAIAGENT_TRACE_PAYLOADS`**:

* `GET /api/traces/{id}/spans/{id}/attachments/{id}?full=1` — the Local UI's
  full-resolution modal, behind the UI's own session auth, on loopback.
* `fastaiagent export-trace --include-attachments` / `trace_export.py` —
  base64-embeds `full_data` into the portable bundle. (`fastaiagent traces
  export` prints the spans only, without attachment bytes.)

Both are **user-initiated local actions on a machine that already holds the
bytes**, which is why they are not gated: the payload switch governs what the
SDK sends on its own initiative, not what an authenticated local operator asks
for. The distinction matters more now that `trace_full_images` is easy to turn
on (`FASTAIAGENT_TRACE_FULL_IMAGES=1`), so treat an exported bundle as carrying
the same sensitivity as the originals, and hand it around accordingly. If your
threat model needs the export gated too, leave `trace_full_images` off — with no
`full_data` stored there is nothing for the bundle to embed.

### `export_checkpoints=False` — keep durability state off the plane

When connected, checkpoint **state** (`state_snapshot`, `node_input`,
`node_output`, `interrupt_context`) is replicated to the plane by default —
this applies to **both** the SQLite and external-Postgres checkpointers.
`connect(export_checkpoints=False)` (or `FASTAIAGENT_EXPORT_CHECKPOINTS=0`,
`=false`, `=no`, `=off`)
suppresses that replication. It is independent of `export_traces`.

Since 1.91.0 `state_snapshot` can also carry **`middleware_state`** — whatever
your middleware keeps in `ctx.state` (a budget count, a list of loaded tools, or
anything a custom middleware stores). It replicates with the rest of the
snapshot, under this same switch, so keep customer data out of `ctx.state` or
turn replication off.

Also since 1.91.0, an assistant message in the checkpointed history can carry
**`provider_content`**: the turn exactly as the provider returned it, written
only when one of the [provider's own tools](tools/provider-tools.md) ran in it.
It holds search results (titles, URLs, encrypted page content), code and its
output. It replicates under this same switch.

This gates **replication only**. Your local durability (SQLite/Postgres) is
untouched, so **same-machine crash/interrupt resume still works** with it off.
What the plane replica additionally provides — and what you lose by disabling
it — is **cross-machine / distributed-runner resume** (a runner resuming an
execution that began on another host reads the plane), **disaster recovery** if
the local store is lost, and **console visibility** of execution state. Keep it
on if you rely on any of those.

### `RedactionPolicy` — mask matched substrings

For cases where you *want* to keep payloads (debugging, replay) but
need to mask secrets that leaked through, install a regex-based
redaction policy. The Local UI exposes a **"Mask secrets"** toggle on
the trace, guardrail event and memory pages that sends `?redact=true` to their APIs.

A `capture`- or `both`-mode policy reaches **guardrail event metadata** too, since
1.62.0. That matters most for a `mask` or `override` rule: the Local UI's
before/after diff stores the payload *prior* to redaction — the PII or secret the
rule exists to remove — and it was the one local write a policy could not reach,
while span attributes had been redacted on capture all along. Note the payload
gate (`FASTAIAGENT_TRACE_PAYLOADS`) deliberately does **not** apply here: it is an
export boundary, and local capture stays full fidelity so Replay keeps working.
When a policy with `mode in {"read", "both"}` is installed, the
toggle masks values in the rendered span output:

| Toggle OFF | Toggle ON |
|---|---|
| ![Trace output with raw secret values visible](ui/screenshots/0_2-redaction-toggle-off.png) | ![Trace output with values masked to [REDACTED]](ui/screenshots/0_2-redaction-toggle-on.png) |

Install a policy in code:

```python
from fastaiagent.trace import RedactionPolicy, set_redaction_policy

set_redaction_policy(RedactionPolicy(
    patterns=(
        r"sk-[A-Za-z0-9]{32,}",          # OpenAI / Anthropic API keys
        r"\b\d{4}-\d{4}-\d{4}-\d{4}\b",  # 16-digit card numbers
        r"Bearer\s+[A-Za-z0-9\-_\.]+",    # JWTs / bearer tokens
    ),
    replacement="[REDACTED]",
    mode="capture",  # see below
))
```

**Three modes, all opt-in:**

| Mode | Effect |
|---|---|
| `"capture"` *(common)* | Mask before writing to SQLite. Downstream OTel exporters added via `add_exporter(...)` also receive the redacted version. Existing traces on disk are not modified. |
| `"read"` | Leave storage raw; mask on the way out when the UI is called with `?redact=true`. Useful for screen-shares without rewriting history. |
| `"both"` | Apply both. Storage is masked AND read-time `?redact=true` is honored. |
| `"off"` | No-op. Useful to temporarily disable an installed policy without unsetting it. |

**Defaults to OFF.** No policy is installed at SDK import time — you
must call `set_redaction_policy(...)` to enable redaction. Existing
user traces remain unaffected on upgrade — capture-mode redaction only
applies to spans written *after* the policy is installed.

Patterns are compiled once on `RedactionPolicy(...)` construction. The
sensitive-attribute key set (`SENSITIVE_ATTR_KEYS`) covers GenAI
request/response payloads, agent inputs/outputs, tool args/results,
and chain state by default; pass a custom `apply_to_keys=` set to
narrow or extend coverage. To extend it, add to the default set:
`apply_to_keys=SENSITIVE_ATTR_KEYS | {"my.note"}` (the set is in
`fastaiagent.trace.redaction`).

**What the default covers, since 1.115.0.** Also the numbered message fields a
third-party tracing library writes (`llm.input_messages.0.message.content`,
`gen_ai.prompt.0.content`), a list under a covered field, and the text of an
error. Before, the numbered fields were masked nowhere: with
`enable_otel_capture()`, a card number in a prompt was readable in `local.db`,
in an exporter you added and on the plane. Error text was masked on the way out
but not in `local.db`, and **Mask secrets** left it readable. The toggle also had
no effect on the guardrail event page, or on the *Scores* card of the trace page.
What was already stored or sent stays as it is. A set narrower than the default
covers only the keys in it (name `exception.message`, `exception.stacktrace` and
`otel.status_description` to include error text in `local.db`; on the way out it is
always masked).

!!! warning "A policy covers traces and guardrail events, not run state"
    Checkpoints and approval events are sent to a connected plane as they were
    recorded: a checkpoint has to resume the run it belongs to, and an approver
    has to read what they approve. Keep checkpoints on your machine with
    [`export_checkpoints=False`](#export_checkpointsfalse-keep-durability-state-off-the-plane),
    and keep secrets out of an `interrupt()` reason and context.

### `RedactPII` middleware (orthogonal)

The `fastaiagent.RedactPII` middleware masks PII in agent messages
*before they're sent to the LLM* and *after the LLM responds*. That's a
different layer than trace redaction — use it to prevent secrets from
being sent over the wire to a model. Trace redaction protects what's
stored after the fact.

Since 1.63.0 it uses the **same detector** as the `pii` guardrail type and
the `no_pii()` builtin, so cards are Luhn-validated. It previously carried
a private regex copy that redacted any 13–19 digit run — see
[Middleware](agents/middleware.md#redactpiipatterns-placeholderredacted-entities)
for what that changes.

## SSRF posture

The SDK uses `httpx` for all outbound HTTP. Fetches whose target can be
influenced by an LLM or by deserialized data — multimodal URL ingestion
(`Image.from_url` / `PDF.from_url`), `RESTTool`, and `MCPTool` — are routed
through a single SSRF-hardened helper that:

* allows only `http(s)` schemes;
* blocks private / loopback / link-local / reserved / multicast addresses
  (including cloud-metadata `169.254.169.254`), and since 1.92.0 any other
  address that is not globally routable — notably carrier-grade NAT
  `100.64.0.0/10`, where Tailscale puts tailnet devices — resolving hostnames
  first;
* **connects to the address it checked** (since 1.92.0), so a DNS server that
  answers "public" to the check and "internal" to the connection (DNS
  rebinding) cannot redirect the request. The request keeps its `Host` header,
  TLS still verifies the certificate for the hostname, and when a name has
  several checked addresses the next is tried if one cannot be reached;
* re-validates the target on **every redirect hop**;
* drops credential/session headers (`Authorization`, `Cookie`, API-key
  headers) when a redirect crosses to a different origin, so a cooperating
  first hop can't bounce a bearer token to another host; and
* caps the response body size **while reading it** (since 1.92.0): a declared
  `Content-Length` over the cap is refused before the body is read, and a body
  without one stops at the cap. Before, the whole body was read and then
  measured.

!!! warning "Before 1.92.0: DNS rebinding"
    The guard resolved a hostname and checked the answer, then httpx resolved it
    again to connect. A hostile DNS server could pass the check and send the
    request to an internal address. This affected `RESTTool`, `MCPTool` and
    `Image`/`PDF.from_url`. Upgrade if agents fetch URLs a model or a payload
    can influence.

`MCPTool` is the one exception to the loopback block: local MCP servers
(`http://localhost:3000`) are a common, legitimate pattern, so loopback is
permitted for MCP by default while every other private range stays blocked.
For other intranet hosts, opt in with `FASTAIAGENT_ALLOW_PRIVATE_NETWORKS=1`.

Since 1.92.0 `MCPTool` makes its requests through the official `mcp` client, so
the check sits in an httpx transport instead of the helper: the same address
rules run on every request, each redirect hop included, each connection goes to
the checked address, and httpx drops the `Authorization` header on a
cross-origin redirect (from `mcp` 1.30 the library follows only same-origin
redirects and refuses the rest itself). There is no body-size cap
there (MCP replies stream). A local `command=` server is never in a payload:
`to_dict()` carries only `server_url` and `tool_name`, so a tool rebuilt from a
runner payload, a trace or the plane cannot start a process.

## Governance (tool-approval egress)

When connected with a cached **approval policy**, a governed tool call sends the
tool name **and its arguments** (`tool_input`) to the plane's `/policy/decide`
so a value-based decision can be made (e.g. "approve refunds over $100" needs
the amount). This is intentional and only happens for tools whose name matches a
policy — unmanaged tools never egress their inputs, and the gate is fail-closed.
If a tool's arguments are too sensitive to leave the machine, do not place that
tool under a plane approval policy. Governance enrollment also reports the
machine hostname and a stable per-install id.

## Deserialization trust boundary (Replay & runners)

`Agent.from_dict` / `LLMClient.from_dict` reconstruct a live agent from a plain
dict. That dict can originate outside your code — a trace **replayed** from
`local.db`, or a job payload a **runner** receives from the control plane — so
the SDK hardens the reconstruction:

* A serialized `api_key` is **never** trusted. `to_dict` never emits it, so its
  presence signals a hand-crafted/tampered payload; it is ignored (credentials
  are resolved locally from the environment) and a warning is logged.
* `base_url` must be `http(s)`. Local endpoints (Ollama, a corporate proxy) are
  allowed; the tool-egress SSRF guards still apply to `RESTTool`/`MCPTool`.
* **Replay executes the trace's stored configuration** (its `base_url`, tools,
  system prompt). Only replay traces you trust — a `local.db` an attacker can
  write is a config-execution vector, the same as any local data store.

The **runner** additionally requires an `https://` `--connect` URL for any
non-loopback plane (it runs plane-dispatched work with your credentials). Dev
loopback http is allowed; `FASTAIAGENT_RUNNER_ALLOW_INSECURE=1` overrides for a
trusted-network http plane.

## Outbound TLS to model providers

All calls the SDK makes to model providers verify TLS by default. You can
point at a corporate gateway's CA bundle with `verify="/path/to/ca.pem"`
(per `LLMClient`) or `FASTAIAGENT_LLM_VERIFY=/path/to/ca.pem` (process-wide,
no code) — always prefer this over disabling verification. Setting
`FASTAIAGENT_LLM_VERIFY` to any false value (`0`/`false`/`no`/`off`) disables
verification for clients that didn't specify `verify=` explicitly and logs a
warning each time; an **explicit** `verify=True` is never downgraded by the
environment. Anything that is neither a true nor a false value is treated as a
CA-bundle path, with `~` and `$VARS` expanded. Platform / control-plane
calls always verify and cannot be disabled.

`RESTTool`, `MCPTool` and URL media ingestion refuse private and
internal destinations (see [SSRF posture](#ssrf-posture)). A tool you
write yourself with its own HTTP client gets none of that: if it fetches
URLs the model chooses, run it under an egress proxy.

## Credentials in traces and pushed definitions

*Changed in 1.89.0.* A credential never leaves the process through anything
the SDK serializes or records.

**Shareable rule configs take no credentials.** A model-backed guardrail's
`config["llm"]` (`llm_judge`, `content_safety`, `groundedness`, `topic`, and
`banned_topics(..., llm={...})`) and a Chain decision node's `decision["llm"]`
are serialized into the root span's `agent.guardrails`, into the agent
definition pushed to the plane, and back out to every agent the plane
distributes the rule to. They accept only shareable `LLMClient` fields
(`provider`, `model`, `base_url`, sampling parameters and similar). Anything
else, such as `api_key` or `default_headers`, **raises `ValueError` when the
rule is built**, and the error names the field but never echoes its value.

The process that runs the rule supplies its own key:

- **From the environment.** The rule's client resolves the provider's env var
  (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, …), like every `LLMClient`.
- **From a live client,** where the API accepts one:
  `banned_topics([...], llm=LLMClient(api_key=...))` keeps the rule local, and
  it is never serialized.

A rule rebuilt from a stored trace or from the plane (Replay, `from_policy`,
`Guardrail.from_dict`, `Chain.from_dict`) may have been written by an older SDK
with a key inside. It still loads: the field is dropped with a warning, and the
rule uses this process's env key. Serialization applies the same allowlist
again, so a key added to `config` after construction is still not carried out.

**Provider error text is scrubbed where it is built.** A provider may echo a
rejected key in its error body; OpenAI does (`"Incorrect API key provided:
sk-…"`). `LLMProviderError` messages have the client's key, the provider keys
in the environment, half-masked echoes (`sk-proj-****abcd`) and key-shaped
strings replaced by `[REDACTED]`. The provider's explanation stays readable, and
is also available as `provider_message`, `provider_code` and `request_id`. As a
fallback for exceptions the SDK did not build, exception text is scrubbed again
when a span is stored and when it is exported (plane, `add_exporter` sinks,
status descriptions), and the Playground's failure log line carries a scrubbed
traceback.

**Gemini** receives its key in the `x-goog-api-key` header rather than a
`?key=` query parameter, so the key no longer appears in request URLs, httpx's
request log line or connection errors.

**Tracebacks do not show the key** (*1.111.0*). A failed provider call raises from
a frame that holds its request headers, and whatever prints a frame's variables
prints them: pytest's default traceback shows the raising frame's arguments, and
more of its variables when the function takes `**kwargs`; error trackers that
record local variables do the same. Before 1.111.0 a Gemini 402 printed the key
that way. The request headers of the LLM providers, MCP tools and the runner now
show `[REDACTED]` for `Authorization`, `x-api-key`, `x-goog-api-key` and `api-key`
when printed, and are sent unchanged. A key you pass as `LLMClient(api_key=...)`
is still an argument of that call, and a traceback through it shows it like any
other argument; the environment variable keeps it out of your frames.

**Rows written before 1.89.0** may still hold a key, locally and on the plane.
Find local ones with `fastaiagent traces scrub-secrets --dry-run` and clean them
with `fastaiagent traces scrub-secrets`. A span that was already sent to the
plane cannot be recalled, so **rotate any key that was passed in a guardrail's
`llm` dict, or rejected by OpenAI, on an older version.** The command counts the
spans the plane confirmed and, separately, those that
[may have been sent](cli/index.md#traces-scrub-secrets).

## Secret handling guidance

* **API keys** for LLM providers belong in environment variables
  (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, etc.) not in source. The
  `LLMClient` resolves them on construction. Never put a key in a guardrail
  or decision `llm` dict; since 1.89.0 that is refused (see above). Tests that hit real
  providers must be wrapped in `zsh -lc 'python …'` so the keys from
  `~/.zshrc` reach the subprocess.
* **Trace payloads** can echo secrets the agent saw. Install a
  redaction policy for any production-facing setup. Run
  `tests/test_trace_redaction.py` against your patterns before
  enabling them — a misfiring regex blanks legitimate data.
* **PyPI publish tokens** map from `PYPI_TOKEN` to `TWINE_PASSWORD`
  in the release workflow; the source token never appears in CI
  logs.
* **Platform connections** authenticate via API keys exchanged for
  short-lived session cookies; `fa.connect()` stores nothing on disk
  beyond the session.

## Reporting a vulnerability

Email `security@fastaiagent.dev` with a minimal reproduction. We
coordinate fixes through GitHub Security Advisories.
