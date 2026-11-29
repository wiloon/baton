"""The conflict fix (ADR 0008, #364): a DIRTY implementation PR gets its base branch merged in, never
rebased, with a fixer resolving what git can't. The merge commit is pushed on condition of the
validated head and goes back to review; everything else hands the PR to the owner."""
from dataclasses import dataclass
from fnmatch import fnmatchcase
import json
from pathlib import Path

from . import fix, notify, pick, pr as pr_helpers, session, vendors
from .common import Deferred, Exhausted, MAINTENANCE_PREFIX, git, push, restore

SIDE_CHARS = 12000   # per side of the conflict in the fixer's prompt


@dataclass(frozen=True)
class ReviewAgain:
    """A pushed merge commit that must be reviewed before it can merge."""
    pre_head: str
    merge_head: str
    fixer: str   # "" when git merged on its own


def listed(wt, *args):
    """The NUL-separated names `git ARGS` prints; None when git fails."""
    out = git(wt, *args)
    return None if out is None else sorted({name.strip("\n") for name in out.split("\0") if name.strip("\n")})


def parents(wt, commit):
    return (git(wt, "rev-list", "--parents", "-n1", commit) or "").split()[1:]


def shown(wt, *args):
    """What `git ARGS` prints, for a prompt: bytes that aren't UTF-8 are replaced; "" when it fails."""
    done = session.run_process(["git", "-C", str(wt), *args], capture_output=True, text=True, errors="replace")
    return done.stdout.rstrip("\n") if done.returncode == 0 else ""


def side(wt, start, end, files):
    """What one side did to the conflicting FILES: its commits and their diff."""
    log = shown(wt, "log", "--format=- %h %s%n%b", f"{start}..{end}", "--", *files)
    diff = shown(wt, "diff", start, end, "--", *files)
    text = f"Commits:\n{log.strip()}\n\nDiff:\n{diff}"
    if len(text) <= SIDE_CHARS:
        return text
    return text[:SIDE_CHARS] + f"\n[cut; read the rest with `git diff {start} {end}`]"


def run(merger, wt):
    """One conflict fix for MERGER's DIRTY PR in worktree WT. ReviewAgain when a merge commit was
    pushed; None once the PR is handed off. A maintenance or handoff-retry Deferred passes through,
    with the worktree restored and no marker."""
    return ConflictFix(merger, wt).run()


class ConflictFix:
    def __init__(self, merger, wt):
        self.merger, self.wt, self.env = merger, str(wt), merger.env
        self.pr, self.url = str(merger.pr), merger.url
        self.head = merger.merge_head   # the validated head: the approved one GitHub just reported
        self.base = self.base_head = self.branch = self.fixer = ""

    # --- the ways out ---
    def fail(self, why):
        notify.log(f"PR #{self.pr}: conflict fix: {why}")
        self.merger.handoff("merge_failed", f"PR #{self.pr} merge failed", f"{self.url} Conflict fix: {why}",
                            **self.merger.observation("merge_failed", failure=f"conflict fix: {why}"))

    def owner(self, what):
        # Reserved for the owner: never an advisor decision point (#131, #125).
        self.merger.handoff("owner_review_paths", f"PR #{self.pr} conflicts with its base",
                            f"Conflict fix not pushed: {what}. Ready for you. {self.url}")

    def record_outcome(self, outcome):
        agent = ("--agent", self.fixer) if self.fixer else ()
        self.merger.hooks.task("conflict_fix", f"pr:{self.pr}:{self.head}:{self.base_head}", *agent,
                               "--head-sha", self.head, "--verdict", outcome)

    def mark(self):
        """Written once the fix has run and before any push: one fix per (PR head, base head)."""
        self.marker.touch()

    @property
    def marker(self):
        return Path(self.merger.state, f"conflict-fix-{self.pr}-{self.head}-{self.base_head}")

    def restore(self):
        if git(self.wt, "symbolic-ref", "--short", "-q", "HEAD") != self.branch:
            git(self.wt, "checkout", "-qf", self.branch)
        restore(self.wt, self.head)

    def abandon(self, why, outcome="failed"):
        """The fix ran and nothing may be pushed."""
        self.mark()
        self.record_outcome(outcome)
        self.restore()
        self.fail(why)

    # --- the run ---
    def run(self):
        merger, wt = self.merger, self.wt
        if not 0 < merger.review_round <= merger.round_limit:
            return self.fail("the passing review round is past the round limit")
        data = pr_helpers.view(self.pr, "baseRefName,headRefName") or {}
        self.base, self.branch = data.get("baseRefName") or "", data.get("headRefName") or ""
        if not (self.base and self.branch):
            return self.fail("the PR's branches could not be read")
        if (not self.head or git(wt, "rev-parse", "HEAD") != self.head
                or git(wt, "symbolic-ref", "--short", "-q", "HEAD") != self.branch):
            return self.fail("the worktree is not on the PR branch at the approved head")
        if git(wt, "rev-parse", "-q", "--verify", "MERGE_HEAD"):
            git(wt, "merge", "--abort")   # left by a run killed mid-fix, before it could mark the pair
        if git(wt, "status", "--porcelain") != "":
            return self.fail("the worktree has uncommitted changes")
        if git(wt, "fetch", "-q", "origin", f"+refs/heads/{self.base}:refs/remotes/origin/{self.base}") is None:
            return self.fail(f"fetching {self.base} failed")
        self.base_head = git(wt, "rev-parse", f"refs/remotes/origin/{self.base}") or ""
        if not self.base_head:
            return self.fail(f"the head of {self.base} could not be read")
        if self.marker.exists():
            return self.fail("this PR head and base head were already conflict-fixed once")
        vendors.seed_contrib(merger.state, self.pr, wt)   # the PR's own lines, before the merge
        merged = git(wt, "merge", "--no-ff", "--no-edit", f"origin/{self.base}")
        if merged is None:
            return self.resolve()
        if parents(wt, "HEAD") != [self.head, self.base_head]:
            self.restore()
            return self.fail("git made no merge commit")
        return self.publish()

    def resolve(self):
        """The fixer's turn: git stopped on conflicts."""
        merger, wt = self.merger, self.wt
        files = listed(wt, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=U")
        if not files:
            self.restore()
            return self.fail("git merge failed without a conflict")
        try:
            prompt_inputs = self.prompt_inputs(files)
        except ValueError as error:
            self.restore()
            return self.fail(str(error))
        runner = fix.Runner(self.env, merger.hooks, self.pr, str(merger.review_round))
        try:
            fixer = pick.choose(runner.env, "fixer", "agent", "contrib", pick.all_vendors(self.env),
                                pr=self.pr, exclude=merger.fix_exclude, issue=merger.issue)
            notify.log(f"PR #{self.pr}: conflict with {self.base} in {', '.join(files)}; fix by {fixer}")
            prompt = runner.render("conflict-fix-prompt.md", VENDOR=fixer, **prompt_inputs)
            out = runner.agent(fixer, "fix", prompt, f"pr-{self.pr}-conflict-fix", wt)
        except (Deferred, Exhausted) as deferred:
            self.restore()
            if isinstance(deferred, Deferred) and (deferred.vendor == "handoff-retry"
                                                   or deferred.reason.startswith(MAINTENANCE_PREFIX)):
                raise
            return self.fail(f"no fixer can run now: {deferred.reason}")
        self.fixer = fixer
        if not out["outcome"].startswith("RESULT: fixed"):
            return self.abandon(f"{fixer} did not resolve it: {out['outcome'] or 'no result'}")
        if not self.finished():
            return self.abandon(f"{fixer} did not leave a committed merge of {self.base} on a clean tree")
        if what := self.owner_paths(files):
            return self.owner_hit(what)
        try:
            rc, failure, rounds = runner.verify(wt, f"origin/{self.base}", fixer, "pr", self.pr)
        except Deferred as deferred:
            if deferred.vendor == "handoff-retry" or deferred.reason.startswith(MAINTENANCE_PREFIX):
                self.restore()
                raise
            return self.abandon(f"verification could not be repaired now: {deferred.reason}")
        if rc != 0:
            runner.verify_failed(self.pr, failure, rounds)
            return self.abandon("local CI verification failed")
        if not self.finished():
            return self.abandon("verification did not leave a committed merge on a clean tree")
        model = (out["model"] or "unknown") if rounds == 0 else "unknown"
        return self.publish(files, model)

    def finished(self):
        """True once HEAD is one merge commit of the old PR head and the base head on a clean tree.
        Commits on top of the merge (the fixer's or a verification repair's) are folded into it, so the
        pushed commit's first parent is the old head and its remerge diff holds the whole resolution."""
        wt = self.wt
        if (git(wt, "symbolic-ref", "--short", "-q", "HEAD") != self.branch
                or git(wt, "rev-parse", "-q", "--verify", "MERGE_HEAD") or git(wt, "status", "--porcelain") != ""):
            return False
        for commit in (self.head, self.base_head):
            if git(wt, "merge-base", "--is-ancestor", commit, "HEAD") is None:
                return False
        if parents(wt, "HEAD") == [self.head, self.base_head]:
            return True
        folded = git(wt, "commit-tree", "HEAD^{tree}", "-p", self.head, "-p", self.base_head,
                     "-m", f"Merge origin/{self.base} into {self.branch}")
        return bool(folded) and git(wt, "reset", "-q", "--hard", folded) is not None

    def owner_paths(self, conflicting):
        """Why the merge at HEAD may not be pushed under owner_review_paths; "" when it may."""
        globs = self.env.repo.owner_review_paths
        if not globs:
            return ""
        changed = listed(self.wt, "show", "--remerge-diff", "--no-renames", "--name-only", "-z", "--format=", "HEAD")
        if changed is None:
            return "the resolution's files could not be read"
        hits = [p for p in sorted({*conflicting, *changed}) if any(fnmatchcase(p, g) for g in globs)]
        return "the conflict touches owner-review paths: " + ", ".join(hits) if hits else ""

    def owner_hit(self, what):
        self.mark()
        self.record_outcome("owner_path")
        self.restore()
        self.owner(what)

    def publish(self, files=(), model=""):
        """Check, record and push the merge commit at HEAD."""
        merger, wt = self.merger, self.wt
        if what := self.owner_paths(files):
            return self.owner_hit(what)
        merge_head = git(wt, "rev-parse", "HEAD")
        if parents(wt, merge_head) != [self.head, self.base_head]:
            return self.abandon("the merge commit's first parent is not the validated head")
        if self.fixer:
            try:
                vendors.record_resolution(merger.state, self.pr, self.fixer, wt, merge_head, model)
            except OSError:
                return self.abandon("recording the resolution's authorship failed")
        self.mark()
        pushed = push(wt, f"{merge_head}:refs/heads/{self.branch}", lease=self.head)
        if not pushed:
            self.record_outcome("push_failed")
            self.restore()
            return self.fail(f"push failed: {pushed.detail}")
        self.record_outcome("resolved" if self.fixer else "clean")
        return ReviewAgain(self.head, merge_head, self.fixer)

    def prompt_inputs(self, files):
        merger = self.merger
        body = pr_helpers.body(self.pr)
        if body is None:
            raise ValueError("the PR description could not be read")
        issue = "(this PR has no issue)"
        if merger.issue:
            done = pr_helpers.gh("issue", "view", str(merger.issue), "-R", merger.repo, "--json", "title,body")
            try:
                data = json.loads(done.stdout) if done.returncode == 0 else None
            except ValueError:
                data = None
            if not isinstance(data, dict):
                raise ValueError("the issue could not be read")
            issue = f"{data.get('title') or ''}\n\n{data.get('body') or ''}"
        fork = git(self.wt, "merge-base", self.head, self.base_head)
        if not fork:
            raise ValueError("the merge base could not be read")
        conflicting = "\n".join(f"- {name}" for name in files)
        # Untrusted text last, so a placeholder inside it is never filled.
        return dict(PR=self.pr, GH_REPO=merger.repo, ISSUE=str(merger.issue or "none"), WORKTREE=self.wt,
                    BASE=f"origin/{self.base}", PRE_HEAD=self.head, BASE_HEAD=self.base_head,
                    CONFLICT_FILES=conflicting,
                    ISSUE_TEXT=issue, PR_DESCRIPTION=body,
                    PR_SIDE=side(self.wt, fork, self.head, files),
                    BASE_SIDE=side(self.wt, fork, self.base_head, files))
