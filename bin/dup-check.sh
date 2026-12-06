#!/usr/bin/env bash
# Fail when a change adds duplicated code (Python, shell, prompt templates and partials).
#
# Usage: bin/dup-check.sh [REPO_ROOT]
#   REPO_ROOT  git repository to check (default: the repository this script lives in)
#
# Only committed changes count: HEAD is scanned in a temporary detached worktree, and a clone
# is new when the merge-base of the base ref and HEAD does not have it. The base ref is
# origin/$GITHUB_BASE_REF when that ref exists, otherwise origin/main. The script does not fetch.
set -uo pipefail

JSCPD="jscpd@5.4.3"
MIN_LINES=5
MIN_TOKENS=50
FORMATS="python,bash,markdown"
IGNORE="tests/fixtures/**"
SCAN_DIRS=(baton bin tests)

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "${1:-$script_dir/..}" && pwd)"

cd "$root" || exit 2

base="origin/main"
if [ -n "${GITHUB_BASE_REF:-}" ] && git rev-parse --verify --quiet "refs/remotes/origin/$GITHUB_BASE_REF" >/dev/null; then
  base="origin/$GITHUB_BASE_REF"
fi
if ! git rev-parse --verify --quiet "refs/remotes/$base" >/dev/null; then
  echo "dup-check: base ref '$base' not found; fetch it (CI: checkout with fetch-depth: 0)." >&2
  exit 2
fi
merge_base="$(git merge-base "$base" HEAD)" || {
  echo "dup-check: '$base' has no merge-base with HEAD; fetch full history (CI: fetch-depth: 0)." >&2
  exit 2
}
if [ "$merge_base" = "$(git rev-parse HEAD)" ]; then
  echo "dup-check: HEAD is the merge-base with '$base'; no new clones to check."
  exit 0
fi

scan="$(mktemp -d)"
trap 'git -C "$root" worktree remove --force "$scan/tree" >/dev/null 2>&1; rm -rf "$scan"' EXIT
git worktree add --detach "$scan/tree" HEAD >/dev/null || exit 2
cd "$scan/tree" || exit 2

paths=()
for d in "${SCAN_DIRS[@]}"; do
  [ -d "$d" ] && paths+=("$d")
done

npx --yes "$JSCPD" "${paths[@]}" \
  --format "$FORMATS" \
  --ignore "$IGNORE" \
  --min-lines "$MIN_LINES" \
  --min-tokens "$MIN_TOKENS" \
  --baseline-from-ref "$merge_base" \
  --fail-on-new-clones \
  --reporters console \
  --no-colors \
  --no-tips | tee "$scan/report.txt"
status=${PIPESTATUS[0]}
if [ "$status" -ne 0 ]; then
  echo "Duplicated code: reuse the existing implementation or move shared prompt text into bin/partials/ (AGENTS.md)." >&2
  # The last lines name each new clone, so a tail of this output shows them (#639).
  awk '/^Clone found .*\[NEW\]/ { if (!n++) print "New clones:"; keep = 1; next } keep && /^[ \t]/ { print; next } { keep = 0 }' "$scan/report.txt"
fi
exit "$status"
