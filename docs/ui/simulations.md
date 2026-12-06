# Simulations

The Simulations surface shows multi-turn [agent simulation](../simulation/index.md)
runs created by `simulate()` — a list of runs with pass-rate, and a per-run
detail view with each scenario's transcript and per-criterion verdicts.

Find it in the sidebar under `// EVALUATION → Simulations`. Runs appear here
automatically whenever you call `simulate()` (persistence is on by default).

![Simulations list](screenshots/simulations-list.png)

## List page (`/simulations`)

Every `simulate()` run, newest first, with:

- the run name (or id) and the agent under test,
- the scenario count,
- a **pass-rate bar** (green ≥ 90%, amber ≥ 70%, red otherwise),
- how many scenarios **errored** (*1.89.0*): did not finish, or could not be
  judged,
- when it started.

Click a row to open the detail.

## Detail page (`/simulations/{run_id}`)

A header strip with Passed, Failed (judged), **Errored**, the pass rate (of all
scenarios: an errored one counts as not passed) and start time, then one
**card per scenario**. Each card shows PASS / FAIL, or a neutral **ERRORED**
badge with the reason (the agent paused, no conversation happened, or the
judge could not run on some criteria); filter the cards by outcome, errored
included. A criterion the judge could not answer reads "could not run" rather
than a pass or a fail. A saved `harden()` report shows as a card. Expand a
scenario to see:

- **per-criterion chips** — green when the desired state holds (success
  criterion met, or failure criterion absent), red otherwise; hover for the
  judge's reason;
- the **transcript** as chat bubbles (user on the left, assistant on the right),
  with a **"view trace"** link on each assistant turn that deep-links to the
  full trace at `/traces/{trace_id}`. A turn a guardrail blocked is labelled
  **blocked by &lt;guardrail&gt;** (1.110.0). An assistant turn that called tools
  lists them above its reply, `name(arguments) → result` (or `→ error: …`), as
  the judge read them (1.111.0).

![Simulation detail with transcript and per-criterion chips](screenshots/simulation-detail.png)

Because each agent turn nests under the simulation's trace, you can jump from a
failing scenario straight into the trace — and from there into Agent Replay — to
debug exactly what the agent did.
