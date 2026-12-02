"""The base a writer ran on, and the facts the base note (bin/partials/base-note.md) states (#412).

Evidence is {"sha": origin/main or "", "fetch": "fetched" | "failed" | "tick"}, taken right before a writer
is dispatched. It travels with every continuation of that run, and is recorded per PR head branch once
the push lands, so the reviewer is told what the writer had."""

import hashlib
import json
from urllib.parse import quote

from .common import git
from .quota import atomic_json


def current(cwd):
    """The commit origin/main names in CWD, or ""."""
    return git(cwd, "rev-parse", "--verify", "-q", "origin/main^{commit}") or ""


def evidence(cwd, fetch):
    return {"sha": current(cwd), "fetch": fetch}


def writer_facts(base):
    if not base:
        return ""
    sha = base["sha"]
    if not sha:
        return "Base facts: no `origin/main` is available."
    if base["fetch"] == "fetched":
        return f"Base facts: fetched just now, at `{sha}`."
    if base["fetch"] == "failed":
        return (f"Base facts: the runner's fetch just before this run failed; `origin/main` is `{sha}` "
                "from this tick's earlier fetch.")
    return f"Base facts: `origin/main` is `{sha}`, fetched by the runner at the start of this tick."


def review_facts(record, head, now):
    """For a review of HEAD, with RECORD the branch's writer record (or None) and NOW the current origin/main."""
    known = record if record and record.get("head") == head else {}
    base = known.get("base")
    if base:
        text = f"Base facts: the writer's base is `{base}`."
    else:
        text = "Base facts: the writer's base is unknown."
        if known.get("fetch") == "failed":
            text += " The writer had no `origin/main` available."
    if not now:
        return f"{text} No `origin/main` is available now."
    return text if now == base else f"{text} `origin/main` is `{now}` now."


def _path(state, branch):
    # A separator that percent-encoding never emits keeps old and new filenames distinct.
    digest = hashlib.sha256(branch.encode()).hexdigest()
    return state / f"writer-base-sha256:{digest}.json"


def write_record(state, branch, head, base, role):
    """BASE is None for a continuation saved without evidence. A failed write never fails the landed push."""
    record = {"head": head, "base": base["sha"] if base else "", "fetch": base["fetch"] if base else "unknown",
              "role": role}
    try:
        atomic_json(_path(state, branch), record)
    except OSError as error:
        return str(error)
    return ""


def write_landed_record(state, branch, head, base, role, *, remote):
    """Record the landed head's base, unless the push was a no-op (remote already held HEAD)."""
    if remote == head:
        return ""
    return write_record(state, branch, head, base, role)


def read_record(state, branch):
    try:
        try:
            text = _path(state, branch).read_text()
        except FileNotFoundError:
            text = (state / f"writer-base-{quote(branch, safe='')}.json").read_text()
        record = json.loads(text)
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None
