#!/usr/bin/env bash
# 1.108.0 — the eval loop in the Local UI, asserted on screen.
#
# Seeds a fresh local.db with four real runs of a gpt-5-mini support agent,
# starts `fastaiagent ui start --db … --no-auth --agent agent_app.py:agent` and
# drives Playwright through scripts/capture_eval_loop_ui.py: traces into a
# dataset (from the list and from a trace page), per-case time and cost on the
# run page, Run again into Compare, the dataset-changed warning, and the Agent
# page's Evaluation tab. Writes docs/ui/screenshots/1108-eval-loop-*.png.
# Exit 1 on any failed assertion or console error.
#
# The UI must be built first: (cd ui-frontend && npm run build).
#
# Live — needs OPENAI_API_KEY (it lives in ~/.zshrc), ~20 gpt-5-mini calls:
#     zsh -c 'source ~/.zshrc; unset FASTAIAGENT_API_KEY FASTAIAGENT_TARGET; scripts/capture-eval-loop-screenshots.sh'

set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/_capture189_lib.sh"

if [ -z "${OPENAI_API_KEY:-}" ]; then
  echo "OPENAI_API_KEY not set — run via: zsh -c 'source ~/.zshrc; scripts/capture-eval-loop-screenshots.sh'" >&2
  exit 1
fi

cap_setup 7876

echo "▸ seeding $LOCAL_DB (live gpt-5-mini)"
"$PY" "$REPO_ROOT/scripts/capture_eval_loop_ui.py" seed

cap_start_ui --agent "$TMP_ROOT/agent_app.py:agent"

echo "▸ driving the UI"
"$PY" "$REPO_ROOT/scripts/capture_eval_loop_ui.py" drive "$BASE_URL"
