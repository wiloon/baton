"""Tell a failure the change caused from one already on main (ADR 0041, #662).

Before a verification repair round, `compare` runs each eligible failing test twice on a clean
detached worktree at the pinned base commit, through the host's gate hook and one validated file
target per test file. The structured results the hook prints (see `verify_report`) are the only
evidence: titles and errors never become command arguments.
"""
from dataclasses import dataclass, field
import hashlib
import re
import shutil
import subprocess
from pathlib import Path

from . import session, verify_report
from .common import child_env, git

RUNS = 2
TIMEOUT = 3600            # seconds for one targeted run
PREEXISTING, PASSED, FLAKY, UNRESOLVED = "preexisting", "passed", "flaky", "unresolved"


@dataclass
class Comparison:
    sha: str
    outcomes: dict = field(default_factory=dict)   # identity -> (outcome, task error)
    complete: bool = False                         # the verify hook proved every ordinary check ran

    def of(self, *kinds):
        return [identity for identity, (kind, _) in self.outcomes.items() if kind in kinds]

    @property
    def to_repair(self):
        """What still needs a repair: base passes and anything unresolved."""
        return self.of(PASSED, UNRESOLVED)


def label(identity):
    suite, project, file, title = identity
    return f"{file} › {title} [{project}]" + (f" ({suite})" if suite else "")


def key(identity):
    """A short stable key of a test identity, so a follow-up's title starts with it."""
    return hashlib.sha1("\0".join(identity).encode()).hexdigest()[:8]


def target_ok(repo, target):
    """Whether TARGET may be a discrete argument of the gate hook (the E2E gate's own patterns)."""
    return bool(target) and not target.startswith("-") and bool(re.fullmatch(repo.gate_target, target))


def unchanged_at_base(wt, sha, file):
    """FILE is tracked at SHA and the task tree has it byte for byte (an added, removed, renamed
    or changed test file is not comparable)."""
    if git(wt, "ls-tree", "-r", "--name-only", sha, "--", file) != file:
        return False
    return git(wt, "diff", "--name-only", sha, "HEAD", "--", file) == ""


def _missing_env_files(wt):
    include = wt / ".worktreeinclude"
    names = [line.strip() for line in include.read_text().splitlines() if line.strip() and not line.startswith("#")] \
        if include.is_file() else []
    return [name for name in names if not (wt / name).is_file()]


def observe(wt, sha, targets, *, repo, run=session.run_process, setup):
    """The results of RUNS sequential targeted runs at SHA, or None when none can be trusted.
    SETUP(base_wt) prepares the clean worktree (env files); it returns False when it can't."""
    base_wt = Path(wt).parent / f"{Path(wt).name}-baseline"
    shutil.rmtree(base_wt, ignore_errors=True)
    git(wt, "worktree", "prune")
    if git(wt, "worktree", "add", "-q", "--detach", str(base_wt), sha) is None:
        return None
    try:
        if not setup(base_wt) or _missing_env_files(base_wt):
            return None
        runs = []
        for _ in range(RUNS):
            try:
                done = run([str(repo.gate_hook), str(base_wt), *targets], text=True, capture_output=True,
                           env=child_env(), stdin=subprocess.DEVNULL, timeout=TIMEOUT)
            except (OSError, subprocess.TimeoutExpired):
                return None
            runs.append(verify_report.parse_results(done.stdout + done.stderr, base_wt))
        return runs
    finally:
        git(wt, "worktree", "remove", "--force", str(base_wt))
        shutil.rmtree(base_wt, ignore_errors=True)
        git(wt, "worktree", "prune")


def classify(task_error, observations):
    """OBSERVATIONS: the exact test's result in each base run (None when it did not report)."""
    seen = [o["status"] if o else None for o in observations]
    if any(status not in ("passed", "failed") for status in seen):
        return UNRESOLVED
    if set(seen) == {"passed"}:
        return PASSED
    if set(seen) == {"failed"}:
        return PREEXISTING if all(o["error"] == task_error for o in observations) else UNRESOLVED
    return FLAKY


def compare(wt, sha, log_text, *, repo, setup, run=session.run_process):
    """The Comparison of the failing tests in LOG_TEXT (the task's verify output) with base SHA,
    or None when the output has no structured failure to compare."""
    task = verify_report.parse_results(log_text, wt)
    failed = [r for r in task.values() if r["status"] == "failed"]
    if not failed:
        return None
    result = Comparison(sha=sha, complete=verify_report.checks_complete(log_text))
    eligible = [r for r in failed if repo.gate_hook is not None and target_ok(repo, r["identity"][2])
                and unchanged_at_base(wt, sha, r["identity"][2])]
    for r in failed:
        result.outcomes[r["identity"]] = (UNRESOLVED, r["error"])
    if not eligible:
        return result
    targets = sorted({r["identity"][2] for r in eligible})
    runs = observe(wt, sha, targets, repo=repo, run=run, setup=setup)
    if runs is None:
        return result
    for r in eligible:
        observed = [run_.get(r["identity"]) for run_ in runs]
        result.outcomes[r["identity"]] = (classify(r["error"], observed), r["error"])
    return result


def evidence(comparison):
    """The prompt and handoff text for what the base runs showed."""
    names = {PREEXISTING: "failed twice on the base with the same error (not caused by this change)",
             PASSED: "passed both base runs (so this change likely caused the failure)",
             FLAKY: "passed once and failed once on the base (flaky there)",
             UNRESOLVED: "not resolved by the base runs"}
    lines = [f"Base comparison at origin/main {comparison.sha}:"]
    lines += [f"- {label(identity)}: {names[kind]}" for identity, (kind, _) in comparison.outcomes.items()]
    return "\n".join(lines)


def follow_ups(comparison, task_url):
    """One `[bug]` PR follow-up entry per confirmed base failure, the title starting with its key."""
    entries = []
    for identity in comparison.of(PREEXISTING):
        error = comparison.outcomes[identity][1]
        title = f"[{key(identity)}] {label(identity)} fails on main"[:110]
        detail = (f"failed twice on main {comparison.sha} with the same error: {error['type']}: {error['message']} "
                  f"at {error['site']}. Task: {task_url}")
        entries.append(f"- [bug] {title} — {detail}")
    return entries
