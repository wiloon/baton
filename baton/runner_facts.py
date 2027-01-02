"""What the runner's verify records say about a PR and its linked issue, for advisors and reviewers.
Reads only LOGS/verify-records.jsonl (`fix.append_verify_record`, `bin/verify.sh`) and git, never GitHub
comment text."""
import json
import re
from pathlib import Path

from .common import git

MAX_ROWS = 8
NO_RUNS = "No verify records for this PR or its issue."
NO_DISPOSITION = "no disposition recorded"
CURRENT, EARLIER, OTHER, UNKNOWN, DIRTY = ("current head", "earlier in this branch", "other head", "unknown",
                                           "uncommitted changes")
SAME_COMMIT = "same commit as PR head"
SAME_TREE = "same tree as PR head"
MERGE_OF_HEAD = "merge of the PR head"
HEAD_RELATIONS = {SAME_COMMIT, SAME_TREE, MERGE_OF_HEAD}


def short(sha):
    return str(sha)[:7]


def clean(value, limit=40):
    """VALUE as one short line: record fields are quoted into a snapshot, so they are bounded and flat."""
    return re.sub(r"\s+", " ", str(value)).strip()[:limit]


def read_records(logs):
    """(runs, dispositions by run id, unreadable count) in file order. A disposition whose run is missing
    stays in the map and is never looked up: that is an expected state, not an unreadable line."""
    runs, dispositions, unreadable = [], {}, 0
    try:
        lines = Path(str(logs), "verify-records.jsonl").read_text(errors="replace").splitlines()
    except OSError:
        return runs, dispositions, unreadable
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            record = None
        kind = record.get("type") if isinstance(record, dict) else None
        if kind == "disposition":
            dispositions[record.get("id")] = record.get("disposition")   # the last line wins
        elif kind == "run" and isinstance(record.get("id"), str):
            runs.append(record)
        else:
            unreadable += 1
    return runs, dispositions, unreadable


def label(run):
    if run.get("by") == "runner":
        return "runner gate-only" if run.get("scope") == "gate-only" else "runner"
    return "agent check"


class Worktree:
    """What git says about the worktree's HEAD and its commits since origin/main, read once."""

    def __init__(self, wt, head=None):
        self.wt = wt
        self.head = (git(wt, "rev-parse", "HEAD") or "") if head is None else head
        self.tree = self.tree_of(self.head)
        self.branch, self.branch_trees = set(), set()
        for row in (git(wt, "log", "--format=%H %T", f"origin/main..{self.head or 'HEAD'}") or "").splitlines():
            commit, _, tree = row.partition(" ")
            self.branch.add(commit)
            self.branch_trees.add(tree)

    def first_parent_of_merge(self, commit):
        """(known, first parent) of COMMIT: known when it is in the local repository, the parent only for a merge."""
        if not re.fullmatch(r"[0-9a-f]{7,64}", commit) or git(self.wt, "cat-file", "-e", f"{commit}^{{commit}}") is None:
            return False, ""
        merge = git(self.wt, "rev-parse", "--verify", "-q", f"{commit}^2") is not None
        return True, (git(self.wt, "rev-parse", f"{commit}^1") or "") if merge else ""

    def tree_of(self, commit):
        return (git(self.wt, "rev-parse", f"{commit}^{{tree}}") or "") if commit else ""

    def relation(self, run):
        if run.get("dirty") == "yes":
            return DIRTY
        tree, commit = str(run.get("tree") or ""), str(run.get("commit") or "")
        if not tree:
            return UNKNOWN
        if tree == self.tree:
            return SAME_COMMIT if commit == self.head else SAME_TREE
        known, parent = self.first_parent_of_merge(commit)
        parent_tree = self.tree_of(parent)
        if parent_tree and parent_tree == self.tree:
            return MERGE_OF_HEAD
        if tree in self.branch_trees or commit in self.branch or parent in self.branch or parent_tree in self.branch_trees:
            return EARLIER
        return OTHER if known else UNKNOWN


def head_clause(remote, local):
    if not remote:
        return "PR head unreadable"
    if remote == local:
        return f"PR head equals local HEAD {short(local)}"
    return f"PR head {short(remote)} differs from local HEAD {short(local)}"


def counts_line(omitted, unreadable):
    parts = ([f"{omitted} runs omitted"] if omitted else []) + (
        [f"{unreadable} unreadable records skipped"] if unreadable else [])
    return ", ".join(parts)


def review_facts(env, wt, pr, issue, head):
    """Latest ordinary runner checks for HEAD, or the latest related run if none checked HEAD."""
    runs, dispositions, _ = read_records(env.dirs.logs)
    related = [run for run in reversed(runs)
               if run.get("by") == "runner" and run.get("scope") == "checks"
               and (str(run.get("pr") or "") == str(pr)
                    or (not run.get("pr") and issue and str(run.get("issue") or "") == str(issue)))]
    heading = "Runner verification:"
    if not related:
        return f"{heading} no runner verification recorded for PR head `{head}`."
    revision = Worktree(wt, head)
    for run in related:
        relation = revision.relation(run)
        if relation in HEAD_RELATIONS:
            break
    else:
        run = related[0]
        relation = None

    command = run.get("command")
    if command == "verify_hook":
        command = "host verify hook"
    elif isinstance(command, str) and command:
        # Keep the recorded command on one line while retaining escaped characters.
        escaped = json.dumps(command)[1:-1]
        fence = "`" * (1 + max(map(len, re.findall(r"`+", escaped)), default=0))
        command = f"{fence} {escaped} {fence}" if len(fence) > 1 else f"`{escaped}`"
    else:
        command = "command not recorded"
    rc = f"rc={clean(run.get('rc'), 10)}"
    disposition = dispositions.get(run["id"])
    if not disposition:
        result = f"{rc}, {NO_DISPOSITION}"
    elif disposition == "passed":
        result = f"passed ({rc})"
    else:
        detail = "" if disposition == "failed" else f"{clean(disposition)}, "
        result = f"failed ({detail}{rc})"
    commit = clean(run.get("commit") or "unknown", 64)
    if relation:
        return f"{heading} {command}, {result} on `{commit}` ({relation}). PR head `{head}`."
    return (f"{heading} no runner verification for PR head `{head}`. "
            f"The latest ordinary checks ran on `{commit}` ({command}, {result}).")


def build(env, wt, pr, issue, remote, snapshot_chars):
    """(block, summary) for PR and ISSUE. REMOTE is the PR's headRefOid as read once by the caller, or
    None when unreadable; the block leaves the head line to `Loop facts`, the summary states it."""
    runs, dispositions, unreadable = read_records(env.dirs.logs)
    numbers = lambda value: str(value) if str(value).isdigit() else None
    wanted = {("pr", numbers(pr)), ("issue", numbers(issue))} - {("pr", None), ("issue", None)}
    matching = [run for run in runs if any(str(run.get(key) or "") == value for key, value in wanted)]
    tree = Worktree(wt)
    entries = []   # newest first
    for run in reversed(matching):
        relation = tree.relation(run)
        disposition = clean(dispositions.get(run["id"]) or NO_DISPOSITION)
        entries.append((run, CURRENT if relation in HEAD_RELATIONS else relation, disposition))
    chosen = next((entry for entry in entries if entry[0].get("by") == "runner" and entry[1] == CURRENT), None)
    head = head_clause(remote, tree.head)
    if chosen:
        run, _, disposition = chosen
        summary = (f"Runner facts: latest runner verify on the current head {clean(run.get('tag'))} "
                   f"rc={clean(run.get('rc'), 10)} {disposition} on {short(run.get('commit') or tree.head)}; {head}.")
    else:
        summary = f"Runner facts: no runner verify on the current head; {head}."

    def row(entry):
        run, relation, disposition = entry
        return (f"- {clean(run.get('tag'))} [{label(run)}] rc={clean(run.get('rc'), 10)} {disposition}, "
                f"commit {short(clean(run.get('commit'), 7)) or 'unknown'}, {relation}, "
                f"finished {clean(run.get('finished'), 20) or 'unknown'}")

    heading = "Runner facts (runner record):"
    if not entries:
        lines = [heading, NO_RUNS] + ([counts_line(0, unreadable)] if unreadable else [])
        return "\n".join(lines), summary
    order = ([chosen] if chosen else []) + [entry for entry in entries if entry is not chosen]
    rows = [row(entry) for entry in order[:MAX_ROWS]]
    cap = max(int(snapshot_chars) // 8, 400)
    size = lambda lines: sum(len(line) + 1 for line in lines)
    kept = []
    if len(order) <= MAX_ROWS and not unreadable and size([heading, *rows]) - 1 <= cap:
        kept = rows
    else:
        used = size([heading, counts_line(len(order), unreadable)])   # reserved before the rows are added
        for line in rows:
            if used + len(line) + 1 <= cap:
                kept.append(line)
                used += len(line) + 1
    note = counts_line(len(order) - len(kept), unreadable)
    return "\n".join([heading, *kept, *([note] if note else [])]), summary
