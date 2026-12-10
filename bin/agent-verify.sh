#!/usr/bin/env bash
# The agent's call to the repository's checks (#638): agent-verify.sh, no arguments. It runs
# bin/verify.sh with the values of the verify request the runner wrote before this run
# (BATON_AGENT_VERIFY_REQUEST, a JSON file in the run's log directory), with no E2E gate. A refusal
# is exit 2 and one line, never a check failure. The variables the request names (the agent's
# credentials and telemetry keys) are unset first, so the checks never see them.
set -u
refuse() { echo "agent-verify: refused: $1" >&2; exit 2; }
(( $# == 0 )) || refuse "it takes no arguments"
request=${BATON_AGENT_VERIFY_REQUEST:-}
[[ -n "$request" && -r "$request" ]] || refuse "no verify request for this run"
field() { jq -j --arg k "$1" '.[$k] // "" | if type == "string" then . else empty end' "$request" 2>/dev/null; }
wt=$(field worktree) repo=$(field repo) base=$(field base)
logs=$(field logs) prefix=$(field verify_tag)
[[ -n "$wt" && -n "$base" && -n "$logs" && "$prefix" =~ ^[a-zA-Z0-9_-]+$ ]] || refuse "the verify request is unreadable"
[[ "$wt" == "${BATON_AGENT_WORKTREE:-}" && "$repo" == "${BATON_AGENT_REPO:-}" ]] \
  || refuse "the verify request belongs to another run"
here=$(git rev-parse --show-toplevel 2>/dev/null) && [[ -n "$here" ]] || refuse "not inside the run's worktree"
[[ "$(cd "$here" && pwd -P)" == "$(cd "$wt" 2>/dev/null && pwd -P)" ]] || refuse "not inside the run's worktree"
probe=$(mktemp "$logs/.agent-verify.XXXXXX" 2>/dev/null) || refuse "the log directory $logs is not writable"
rm -f "$probe"
issue=$(field issue) pr=$(field pr)
runner_logs=$(field runner_logs) label=$(field runner_log_label) ci=$(field ci_command) hook=$(field verify_hook)
while IFS= read -r name; do
  [[ "$name" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && unset "$name"
done < <(jq -r '.unset // [] | .[] | strings' "$request")
# Every agent call makes its own run id and runs the ordinary checks: an inherited id or skip flag would not.
unset VERIFY_RUN_ID VERIFY_SKIP_CHECKS
export VERIFY_BY=agent VERIFY_ISSUE="$issue" VERIFY_PR="$pr"
export LOGS="$logs" RUNNER_LOGS="$runner_logs" RUNNER_LOG_LABEL="$label" CI_COMMAND="$ci" VERIFY_HOOK="$hook" \
  VERIFY_TAG="$prefix-$$" E2E_GATE= GATE_HOOK=
exec "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/verify.sh" "$wt" "$base"
