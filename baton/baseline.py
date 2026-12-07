"""Tell a failure the change caused from one already on main (ADR 0041, #662).

Before a verification repair round, `compare` runs each eligible failing test twice on a clean
detached worktree at the pinned base commit, through the host's gate hook and one validated file
target per test file. The structured results the hook writes to the runner's results file (see
`verify_report`) are the only evidence: titles and errors never become command arguments.
"""
from dataclasses import dataclass, field
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import e2e_gate, session, verify_report
from .common import child_env, git
from .quota import atomic_json

NIGHTLY_MAX_AGE = 24 * 3600   # seconds a nightly record may answer a comparison
ERROR_CAP = 400           # characters of an error shown in a diagnostic; equality always uses the whole error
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


def nightly_path(repo_state):
    """The latest nightly record, in the repository's state directory (RepoDirs.state)."""
    return Path(repo_state) / "nightly-result.json"


def nightly_record(sha, completed_at, rc, results_text, *roots):
    """What a completed nightly hook run leaves for the targeted comparison: the worktree's actual
    HEAD, when and how it ended, and the structured results (every execution, in order) with
    the suite/project coverage and whether the hook proved completion."""
    observed, invalid = verify_report.parse_observations(results_text, *roots)
    coverage = []
    for r in observed:
        pair = list(r["identity"][:2])
        if pair not in coverage:
            coverage.append(pair)
    return {"sha": sha, "completed_at": completed_at, "rc": rc, "complete": verify_report.checks_complete(results_text),
            "invalid": invalid, "coverage": coverage,
            "observations": [{**r, "identity": list(r["identity"])} for r in observed]}


def write_nightly(repo_state, record):
    """Atomically replace the repository's latest nightly record."""
    path = nightly_path(repo_state)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(path, record)


def load_nightly(repo_state):
    """The latest nightly record, or None when missing or unreadable."""
    try:
        record = json.loads(nightly_path(repo_state).read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _observation(o):
    """O when it is a well-formed observation (a failed one carries its error object), else ValueError."""
    if o["status"] == "failed" and not (isinstance(o["error"], dict) and all(isinstance(o["error"].get(k), str)
                                                                             for k in ("type", "message", "site"))):
        raise ValueError("a failed observation without its error")
    return o


def nightly_observations(record, sha, now, identity):
    """Two completed observations of IDENTITY on SHA from a usable nightly RECORD, or None: the
    record must be younger than a day (and not from the future), name exactly SHA, be complete
    with no invalid record, and cover the test's suite and project."""
    try:
        done = record["completed_at"]
        age = now - done if isinstance(done, (int, float)) and not isinstance(done, bool) else -1
        if record["complete"] is not True or record["invalid"] != 0 or record["sha"] != sha:
            return None
        if not (0 <= age < NIGHTLY_MAX_AGE) or list(identity[:2]) not in record["coverage"]:
            return None
        seen = [_observation(o) for o in record["observations"] if tuple(o["identity"]) == tuple(identity)
                and o["status"] in ("passed", "failed")]
    except (KeyError, TypeError, ValueError):
        return None
    return seen[:RUNS] if len(seen) >= RUNS else None


def label(identity):
    suite, project, file, title = identity
    return f"{file} › {title}" + (f" [{project}]" if project else "") + (f" ({suite})" if suite else "")


def key(identity):
    """A short stable key of a test identity, so a follow-up's title starts with it."""
    return hashlib.sha1("\0".join(identity).encode()).hexdigest()[:8]


def target_ok(repo, target):
    """Whether TARGET may be a discrete argument of the gate hook: the E2E gate's own patterns, never an option."""
    return bool(target) and not target.startswith("-") and e2e_gate.valid_target(repo, target)


def _inside(base_wt, file):
    """FILE is a regular file that resolves inside the detached worktree BASE_WT."""
    path = (base_wt / file).resolve()
    return path.is_file() and path.is_relative_to(base_wt.resolve())


def unchanged_at_base(wt, sha, file):
    """FILE is tracked at SHA and the task tree has it byte for byte (an added, removed, renamed
    or changed test file is not comparable)."""
    if git(wt, "ls-tree", "-r", "--name-only", sha, "--", file) != file:
        return False
    return git(wt, "diff", "--name-only", sha, "HEAD", "--", file) == ""


def observe(wt, sha, targets, *, repo, run=session.run_process, setup):
    """The results of RUNS sequential targeted runs at SHA, or None when none can be trusted.
    SETUP(base_wt) prepares the clean worktree (env files); it returns False when it can't."""
    base_wt = Path(wt).parent / f"{Path(wt).name}-baseline"
    shutil.rmtree(base_wt, ignore_errors=True)
    git(wt, "worktree", "prune")
    if git(wt, "worktree", "add", "-q", "--detach", str(base_wt), sha) is None:
        return None
    try:
        if not setup(base_wt):
            return None
        targets = [target for target in targets if _inside(base_wt, target)]
        if not targets:
            return None
        runs = []
        for _ in range(RUNS):
            results = Path(tempfile.mkdtemp(prefix="baton-baseline-")) / "results"
            try:
                try:
                    run([str(repo.gate_hook), str(base_wt), *targets], text=True, capture_output=True,
                        env=child_env(VERIFY_RESULTS=str(results)), stdin=subprocess.DEVNULL, timeout=TIMEOUT)
                except (OSError, subprocess.TimeoutExpired):
                    return None
                runs.append(verify_report.parse_results(
                    results.read_text(errors="replace") if results.is_file() else "", base_wt))
            finally:
                shutil.rmtree(results.parent, ignore_errors=True)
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


def compare(wt, sha, results_text, *, repo, setup, run=session.run_process, seen=None, nightly=lambda identity: None):
    """The Comparison of the failing tests in RESULTS_TEXT (the task's verify results channel) with
    base SHA, or None when it has no structured failure to compare. SEEN keeps the base runs of an
    identity for this SHA, so a later red check of the same task reuses them. NIGHTLY(identity) gives
    two observations from a usable nightly record, else None and the test gets a targeted run."""
    seen = {} if seen is None else seen
    task = verify_report.parse_results(results_text, wt)
    failed = [r for r in task.values() if r["status"] == "failed"]
    if not failed:
        return None
    result = Comparison(sha=sha, complete=verify_report.checks_complete(results_text))
    eligible = [r for r in failed if repo.gate_hook is not None and target_ok(repo, r["identity"][2])
                and unchanged_at_base(wt, sha, r["identity"][2])]
    for r in task.values():
        if r["status"] in ("failed", verify_report.INVALID):
            result.outcomes[r["identity"]] = (UNRESOLVED, r["error"])   # an invalid record stays unresolved
    for r in eligible:
        if r["identity"] not in seen and (known := nightly(r["identity"])):
            seen[r["identity"]] = known
    fresh = [r for r in eligible if r["identity"] not in seen]
    if fresh:
        runs = observe(wt, sha, sorted({r["identity"][2] for r in fresh}), repo=repo, run=run, setup=setup)
        for r in fresh if runs is not None else ():
            seen[r["identity"]] = [run_.get(r["identity"]) for run_ in runs]
    for r in eligible:
        if r["identity"] in seen:
            result.outcomes[r["identity"]] = (classify(r["error"], seen[r["identity"]]), r["error"])
    return result


def evidence(comparison, redact=str):
    """The prompt and handoff text for what the base runs showed."""
    names = {PREEXISTING: "failed twice on the base with the same error (not caused by this change)",
             PASSED: "passed both base runs (so this change likely caused the failure)",
             FLAKY: "passed once and failed once on the base (flaky there)",
             UNRESOLVED: "not resolved by the base runs"}
    lines = [f"Base comparison at origin/main {comparison.sha}:"]
    lines += [f"- {redact(label(identity))}: {names[kind]}" for identity, (kind, _) in comparison.outcomes.items()]
    return "\n".join(lines)


def follow_ups(comparison, task_url, redact=str):
    """One `[bug]` PR follow-up entry per confirmed base failure, the title starting with its key.
    REDACT runs on the text before it is cut."""
    entries = []
    for identity in comparison.of(PREEXISTING):
        error = comparison.outcomes[identity][1]
        title = f"[{key(identity)}] " + redact(label(identity)) + " fails on main"
        detail = redact(f"failed twice on main {comparison.sha} with the same error: {error['type']}: "
                        f"{error['message']} at {error['site']}.")
        entries.append(f"- [bug] {title[:110]} — {detail[:ERROR_CAP + 200]} Task: {task_url}")
    return entries
