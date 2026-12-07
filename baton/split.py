"""The `SPEC: split` plan (ADR 0020): a fenced `baton-split` JSON block of 2-5 sub-issue pieces.

Pure functions: parse and check the block, derive the parallel-safe marks, read the split stage
from an issue's comments, and the saved plan file. The spec loop (baton.spec) does the posting."""
import json
import re

from . import statefile
from .common import defang_markers, defang_value

FENCE = re.compile(r"^```baton-split[ \t]*\n(.*?)\n```[ \t]*$", re.S | re.M)
PROPOSAL = "<!-- baton-split proposal -->"
REVIEW_PREFIX = "<!-- baton-split-review "
ACCEPTED = REVIEW_PREFIX + "accepted -->"
MODELS_PREFIX = "<!-- baton-split-models "
STRINGS = ("id", "title", "scope")
LISTS = ("acceptance", "touches", "depends_on")
MIN_PIECES, MAX_PIECES = 2, 5
CHILD_REFUSED = "a runner-created sub-issue may not be split"


def block_of(text):
    """The raw JSON of the last `baton-split` fence in TEXT, or None."""
    found = FENCE.findall(text or "")
    return found[-1] if found else None


def render_block(pieces):
    return "```baton-split\n" + json.dumps(pieces, indent=2, ensure_ascii=False) + "\n```"


def acceptance_lines(body):
    """The parent's `## Acceptance` item lines, stripped, in order."""
    lines, inside = [], False
    for line in (body or "").splitlines():
        if re.match(r"^##\s", line):
            inside = re.match(r"^##\s+Acceptance\s*$", line) is not None
            continue
        if inside and line.strip().startswith(("- ", "* ")):
            lines.append(line.strip())
    return lines


def _cycle(pieces):
    graph = {p["id"]: p["depends_on"] for p in pieces}
    state = {}

    def visit(node):
        if state.get(node) == "done":
            return False
        if state.get(node) == "open":
            return True
        state[node] = "open"
        if any(visit(dep) for dep in graph[node]):
            return True
        state[node] = "done"
        return False

    return any(visit(node) for node in graph)


def check(text, body=None):
    """(pieces, problems): validate the block and, when given BODY, its parent acceptance coverage.
    An accepted comment can be replayed after the parent body changes."""
    raw = block_of(text)
    if raw is None:
        return None, ["The reply has no fenced `baton-split` block."]
    try:
        pieces = json.loads(raw)
    except ValueError as exc:
        return None, [f"The `baton-split` block is not valid JSON: {exc}"]
    if not isinstance(pieces, list) or not MIN_PIECES <= len(pieces) <= MAX_PIECES:
        return None, [f"The `baton-split` block must be a list of {MIN_PIECES} to {MAX_PIECES} pieces."]
    problems = []
    for i, piece in enumerate(pieces, 1):
        if not isinstance(piece, dict):
            problems.append(f"Piece {i} is not an object.")
            continue
        for key in STRINGS:
            if not isinstance(piece.get(key), str) or not piece[key].strip():
                problems.append(f"Piece {i}: `{key}` must be a non-empty string.")
        for key in LISTS:
            value = piece.get(key)
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                problems.append(f"Piece {i}: `{key}` must be a list of strings.")
            elif not value and key != "depends_on":
                problems.append(f"Piece {i}: `{key}` must not be empty.")
    if problems:
        return None, problems
    ids = [p["id"] for p in pieces]
    if len({defang_value(i) for i in ids}) != len(ids):   # the saved plan is defanged: ids must stay distinct
        problems.append("Piece ids must be unique.")
    if body is not None:
        parent = [defang_markers(line) for line in acceptance_lines(body)]
        seen = {}
        for p in pieces:
            for line in p["acceptance"]:
                key = defang_markers(line.strip())
                seen[key] = seen.get(key, 0) + 1
        lost = [line for line in parent if seen.get(line, 0) == 0]
        twice = [line for line in parent if seen.get(line, 0) > 1]
        invented = [line for line in seen if line not in parent]
        for what, lines in (("lost (in no piece)", lost), ("in more than one piece", twice),
                            ("not a line of the parent's `## Acceptance`", invented)):
            if lines:
                problems.append(f"Acceptance lines {what}:\n" + "\n".join(f"   {line}" for line in lines))
    for p in pieces:
        for dep in p["depends_on"]:
            if dep == p["id"]:
                problems.append(f"Piece `{p['id']}` depends on itself.")
            elif dep not in ids:
                problems.append(f"Piece `{p['id']}` depends on `{dep}`, which is not a sibling id.")
    if not problems and _cycle(pieces):
        problems.append("The `depends_on` links form a cycle.")
    return (None, problems) if problems else (pieces, [])


def with_marks(pieces):
    """PIECES with `parallel_safe`: no dependency, and `touches` disjoint from every other piece's."""
    marked = []
    for p in pieces:
        others = {path for q in pieces if q is not p for path in q["touches"]}
        marked.append({**p, "parallel_safe": not p["depends_on"] and not others & set(p["touches"])})
    return marked


def stage(owner_bodies):
    """The split state read from the owner's spec comments (OWNER_BODIES in order): a dict with
    `live` (a proposal awaits a split review), `proposer`, `round` (of the proposal), `text` (the
    latest comment text holding the plan) and `next_review` (the latest review comment leaves a
    split review or an ordinary review as the next step), and `accepted` (the latest accepted
    comment and its proposer and reviewer, if any)."""
    out = {"live": False, "proposer": "", "round": 0, "text": "", "next_review": False, "accepted": None}
    for body in owner_bodies:
        head = re.match(r"<!-- baton-spec-(review|reply) round=(\d+)(?: human)?(?: by=([a-z]+))? -->", body)
        if not head:
            continue
        marker = (body.split("\n") + ["", ""])[1]
        if head[1] == "reply":
            if out["live"] and block_of(body) is not None:
                out["text"] = body
            out["next_review"] = False
        elif marker == PROPOSAL:
            out.update(live=True, proposer=head[3] or "", round=int(head[2]), text=body, next_review=True)
        elif marker == REVIEW_PREFIX + "changes -->":
            out["next_review"] = False
        elif marker == REVIEW_PREFIX + "refused -->":
            out.update(live=False, proposer="", text="", next_review=True)
        elif marker == ACCEPTED:
            out.update(live=False, next_review=False, accepted=(body, out["proposer"], head[3] or ""))
        else:
            out.update(live=False, proposer="", text="", next_review=False)
    return out


def make_plan(issue, pieces, proposed_by, accepted_by):
    return {"parent": issue, "pieces": with_marks(pieces),
            "proposed_by": {"vendor": proposed_by[0], "model": proposed_by[1]},
            "accepted_by": {"vendor": accepted_by[0], "model": accepted_by[1]}, "created": []}


def accepted_plan(issue, accepted):
    """Rebuild a cache from the latest accepted comment selected by stage()."""
    if accepted is None:
        return None
    body, proposer, reviewer = accepted
    pieces, problems = check(body)
    if problems:
        return None
    # Older accepted comments recorded the vendors in the review trail but omitted the models.
    models = ["", ""]
    line = body.split("\n", 3)[2]
    if line.startswith(MODELS_PREFIX) and line.endswith(" -->"):
        try:
            models = json.loads(line[len(MODELS_PREFIX):-4])
        except ValueError:
            return None
        if not isinstance(models, list) or len(models) != 2 or any(not isinstance(m, str) for m in models):
            return None
    return make_plan(issue, pieces, (proposer, models[0]), (reviewer, models[1]))


def plan_path(state, issue):
    return state / f"split-plan-{issue}"


CHILD_MARKER = re.compile(r"<!-- baton-split-child repo=(\S+) parent=(\d+) piece=(\"(?:[^\"\\\n]|\\.)*\") -->")


def child_marker(repo, parent, piece):
    """The body line that ties a runner-created sub-issue to its (repo, parent, piece). The piece id is
    JSON, with `>` escaped so that no id can close the comment."""
    return f"<!-- baton-split-child repo={repo} parent={parent} piece={json.dumps(piece).replace('>', chr(92) + 'u003e')} -->"


def marker_of(body):
    """(repo, parent, piece) of the first `baton-split-child` marker in BODY, or None."""
    found = CHILD_MARKER.search(body or "")
    if not found:
        return None
    try:
        return found[1], int(found[2]), json.loads(found[3])
    except ValueError:
        return None


DAMAGED = "damaged"


def load(state, issue):
    """The saved plan dict of ISSUE, None when there is no file, DAMAGED when it is present but not a
    readable plan. The one reader eligibility and materialization share."""
    path = plan_path(state, issue)
    if not path.exists():
        return None
    try:
        plan = json.loads(path.read_text())
    except (OSError, ValueError):
        return DAMAGED
    if not isinstance(plan, dict) or not isinstance(plan.get("pieces"), list):
        return DAMAGED
    return plan


def plan_status(state, issue):
    """The saved plan of ISSUE: "none" (no file), "complete", "incomplete" or "damaged" (present but
    not a readable plan). A missing file is no evidence of anything (ADR 0021)."""
    plan = load(state, issue)
    if plan is None:
        return "none"
    if plan is DAMAGED:
        return "damaged"
    return "complete" if plan.get("complete") is True else "incomplete"


def waiting(state, issue):
    """True while the parent's split plan is present but not a readable plan with "complete": true, since
    GitHub may not show every planned sub-issue yet (ADR 0021). A missing file is no evidence of anything;
    a complete plan stays on disk for inherit.recorded() but no longer blocks the parent."""
    return plan_status(state, issue) in ("incomplete", "damaged")


def save(state, issue, plan):
    statefile.replace(plan_path(state, issue), json.dumps(plan, ensure_ascii=False, indent=2), mode=0o600)
