#!/usr/bin/env bash
# Fail when a change adds duplicated code (Python, shell, prompt templates and partials).
#
# Usage: bin/dup-check.sh [REPO_ROOT [BASELINE]]
#   REPO_ROOT  tree to scan (default: the repository this script lives in)
#   BASELINE   jscpd baseline file (default: REPO_ROOT/.jscpd-baseline.json)
#
# Refresh the committed baseline only when a clone is moved or removed on purpose:
#   JSCPD_UPDATE_BASELINE=1 bin/dup-check.sh
set -uo pipefail

JSCPD="jscpd@5.4.3"
MIN_LINES=3
MIN_TOKENS=50
FORMATS="python,bash,markdown"
IGNORE="tests/fixtures/**"
SCAN_DIRS=(baton bin tests)

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "${1:-$script_dir/..}" && pwd)"
baseline="${2:-$root/.jscpd-baseline.json}"

cd "$root" || exit 2

paths=()
for d in "${SCAN_DIRS[@]}"; do
  [ -d "$d" ] && paths+=("$d")
done

opts=(
  --format "$FORMATS"
  --ignore "$IGNORE"
  --min-lines "$MIN_LINES"
  --min-tokens "$MIN_TOKENS"
  --baseline "$baseline"
  --reporters console
  --no-colors
  --no-tips
)

if [ -n "${JSCPD_UPDATE_BASELINE:-}" ]; then
  exec npx --yes "$JSCPD" "${paths[@]}" "${opts[@]}" --update-baseline
fi

npx --yes "$JSCPD" "${paths[@]}" "${opts[@]}" --fail-on-new-clones
status=$?
if [ "$status" -ne 0 ]; then
  echo "Duplicated code: reuse the existing implementation or move shared prompt text into bin/partials/ (AGENTS.md)." >&2
fi
exit "$status"
