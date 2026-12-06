"""Create the native sub-issues of an accepted split plan (#482, ADR 0020 as amended by ADR 0021 and
ADR 0035), and finish that creation after an interruption.

The plan file `split-plan-{parent}` is the journal (ADR 0022 rule 3, as ADR 0024 allows for effects
that can be read back exactly): before a create it records the intent, after it the issue number in
`created`. Every other step (attach, block, comment) is settled by reading GitHub, never by a
title. The plan gets `complete: true` only once everything was read back. Writes happen in the tick
child only; whether a child is authorized is baton.inherit's business."""
import json
import re
import time
from pathlib import Path

from . import checks, pr as pr_helpers, split, statefile
from .common import strip_author_markers

PLAN_MARKER = "<!-- baton-split-plan"
INCOMPLETE = 2   # a listing that failed this many times hands off to the owner


def utc_now():
    """The time to list issues since: a minute early, for clock skew between here and GitHub."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))


class Refused(Exception):
    """The plan cannot be materialized as it stands; the parent goes to the owner."""


def client():
    """The production GitHub client: api(path, method="GET", payload=None, pages=False) -> parsed JSON
    (a list of every page's items when PAGES) or None when the call fails or is incomplete."""
    def api(path, method="GET", payload=None, pages=False):
        args = ["api", path, "-X", method]
        if pages:
            args += ["--paginate", "--slurp"]
        if payload is not None:
            args += ["--input", "-"]
        # A write is never re-sent blindly: the Materializer's journal and read-back settle a lost answer.
        more = {"repeat": lambda _result: False} if method != "GET" else {}
        done = pr_helpers.gh(*args, input=json.dumps(payload) if payload is not None else None, **more)
        if done.returncode != 0:
            return None
        try:
            data = json.loads(done.stdout or "null")
        except ValueError:
            return None
        if not pages:
            return data
        if not isinstance(data, list) or not all(isinstance(page, list) for page in data):
            return None
        return [item for page in data for item in page]
    return api


def hand_off(run_env):
    """The notify callback of the production runner: the parent goes to the owner with the reason."""
    def notify(parent, why):
        from . import handoff
        said = pr_helpers.gh("issue", "comment", str(parent), "-R", run_env.repo.gh_repo, "--body",
                             f"Creating the sub-issues of this split stopped for the owner: {why}")
        labelled = handoff.label_ready(run_env, "issue", parent)
        return said.returncode == 0 and labelled.returncode == 0
    return notify


def _load(state, parent):
    try:
        plan = json.loads(split.plan_path(state, parent).read_text())
    except (OSError, ValueError):
        return None
    return plan if isinstance(plan, dict) and isinstance(plan.get("pieces"), list) else None


def incomplete_plans(state):
    """The parent numbers of the saved plans that are not complete, ascending."""
    found = []
    for path in Path(state).glob("split-plan-*"):
        tail = path.name[len("split-plan-"):]
        if not tail.isdigit():
            continue
        plan = _load(Path(state), int(tail))
        if plan is not None and plan.get("complete") is not True:
            found.append(int(tail))
    return sorted(found)


GATE_HEADING = re.compile(r"##[ \t]+E2E gate[ \t]*")
ANY_HEADING = re.compile(r"#{1,6}[ \t]")


def _gate(body):
    """The parent's one-line `## E2E gate` text, None without the section. Raises Refused when the
    section is repeated or runs over several lines."""
    lines = body.split("\n")
    starts = [i for i, line in enumerate(lines) if GATE_HEADING.fullmatch(line)]
    if not starts:
        return None
    if len(starts) > 1:
        raise Refused("the parent has several `## E2E gate` sections")
    text = []
    for line in lines[starts[0] + 1:]:
        if ANY_HEADING.match(line):
            break
        if line.strip():
            text.append(line.strip())
    if len(text) > 1:
        raise Refused("the parent's `## E2E gate` section has more than one line")
    return text[0] if text else "none"


def verification(body):
    """(gate, checks): the parent's `## E2E gate` line and `## Checks to verify` lines, each None when
    the parent has no such section. Raises Refused when a section is there but cannot be read."""
    body = strip_author_markers(body or "").replace("\r\n", "\n").replace("\r", "\n")
    checks_text = None
    gate = _gate(body)
    if any(checks.is_heading(line) for line in body.split("\n")):
        checks_text = checks.read(body)
        if checks_text is None:
            raise Refused("the parent's `## Checks to verify` section cannot be read")
        checks_text = checks_text.strip() or "none"
    return gate, checks_text


def render_body(repo, parent, piece, gate, checks_text):
    parts = [split.child_marker(repo, parent, piece["id"]), "", piece["scope"].strip(), "",
             "## Acceptance", ""]
    parts += [line if line.lstrip().startswith(("- ", "* ")) else f"- {line}" for line in piece["acceptance"]]
    parts += ["", "## Touches", ""] + [f"- `{path}`" for path in piece["touches"]]
    if gate is not None:
        parts += ["", "## E2E gate", "", gate]
    if checks_text is not None:
        parts += ["", "## Checks to verify", "", checks_text]
    return "\n".join(parts) + "\n"


class Materializer:
    def __init__(self, api, repo, state, parent, *, now, notify=None):
        self.api, self.repo, self.state, self.parent = api, repo, Path(state), int(parent)
        self.now, self.notify = now, notify
        self.plan = _load(self.state, self.parent)
        self.ids = {}

    def save(self):
        split.save(self.state, self.parent, self.plan)

    def path(self, tail):
        return f"repos/{self.repo}/{tail}"

    def journal(self, key, value):
        self.plan.setdefault("journal", {})[key] = value
        self.save()

    def issue_id(self, number):
        if number not in self.ids:
            data = self.api(self.path(f"issues/{number}"))
            found = data.get("id") if isinstance(data, dict) else None
            if type(found) is not int:
                return None
            self.ids[number] = found
        return self.ids[number]

    def handoff(self, why):
        if self.plan.get("handed_off"):
            return
        if self.notify and self.notify(self.parent, why) is False:
            return   # the owner was not reached: the next tick tries again
        self.plan["handed_off"] = True
        self.save()

    def fail(self, piece, why):
        """A read failed for PIECE: wait, and hand off when it failed before too."""
        fails = self.plan.setdefault("unreadable", {})
        fails[piece] = fails.get(piece, 0) + 1
        self.save()
        if fails[piece] >= INCOMPLETE:
            self.handoff(f"Creating the sub-issue for piece `{piece}` is stuck: {why}")
        return False

    def run(self):
        """Do what is left; True when the plan is complete and saved so."""
        plan = self.plan
        if plan is None:
            return False
        if plan.get("complete") is True:
            return True
        pieces = plan["pieces"]
        parent = self.api(self.path(f"issues/{self.parent}"))
        login = self.api("user")
        if not isinstance(parent, dict) or not isinstance(login, dict) or not login.get("login"):
            return False
        held = any(isinstance(x, dict) and x.get("name") == "ready-for-human" for x in parent.get("labels") or [])
        if parent.get("state") == "closed" or held:
            return False   # the owner has the parent: nothing is created until it is open and released
        if plan.get("handed_off"):   # the owner released it: start counting afresh
            plan.pop("handed_off")
            plan.pop("unreadable", None)
            self.save()
        try:
            gate, checks_text = verification(parent.get("body"))
        except Refused as error:
            self.handoff(str(error) + ", so nothing was created")
            return False
        if not isinstance(plan.get("created"), dict):   # saved as [] before any child exists
            plan["created"] = {}
        for piece in pieces:
            if piece["id"] not in plan["created"] and not self.create(piece, parent, login["login"], gate, checks_text):
                return False
        if not self.attach(pieces) or not self.block(pieces) or not self.comment(pieces):
            return False
        if self.missing(pieces):
            return False
        for piece_id, number in plan["created"].items():   # a plan saved before the record was written first
            if not (self.state / f"split-child-{number}").exists():
                self.record_child(piece_id, number)
        plan["complete"] = True
        self.save()
        return True

    # --- create ---
    def adopt(self, piece, since, login):
        """The number of the issue an interrupted create made (a marker match), None when there is
        none, False when it cannot be told."""
        listing = self.api(self.path(f"issues?creator={login}&since={since}&state=all&per_page=100"), pages=True)
        if listing is None:
            self.fail(piece["id"], "the repository listing failed")
            return False
        mark = (self.repo, self.parent, piece["id"])
        found = [i["number"] for i in listing if isinstance(i, dict) and type(i.get("number")) is int
                 and split.marker_of(i.get("body")) == mark and "pull_request" not in i]
        if len(found) > 1:
            self.handoff(f"Piece `{piece['id']}` matches several issues: {', '.join(f'#{n}' for n in found)}")
            return False
        return found[0] if found else None

    def create(self, piece, parent, login, gate, checks_text):
        key = f"create:{piece['id']}"
        journal = self.plan.get("journal", {})
        if key in journal:
            number = self.adopt(piece, journal[key]["since"], login)
            if number is False:
                return False
        else:
            number = None
            self.journal(key, {"since": self.now()})
        if number is None:
            payload = {"title": piece["title"], "body": render_body(self.repo, self.parent, piece, gate, checks_text),
                       "labels": [x["name"] for x in parent.get("labels") or []
                                  if isinstance(x, dict) and re.fullmatch(r"[Pp][0-3]", x.get("name") or "")]}
            milestone = (parent.get("milestone") or {}).get("number")
            if type(milestone) is int:
                payload["milestone"] = milestone
            made = self.api(self.path("issues"), "POST", payload)
            number = made.get("number") if isinstance(made, dict) else None
            if type(number) is not int:
                return False   # the next tick reconciles it by marker
            if type(made.get("id")) is int:
                self.ids[number] = made["id"]
        self.record_child(piece["id"], number)   # before `created`: a stop in between is redone, not skipped
        self.plan["created"][piece["id"]] = number
        self.save()
        return True

    def record_child(self, piece_id, number):
        record = {"repo": self.repo, "parent": self.parent, "piece": piece_id}
        statefile.replace(self.state / f"split-child-{number}", json.dumps(record), mode=0o600)

    # --- attach, block, comment ---
    def sub_issues(self):
        found = self.api(self.path(f"issues/{self.parent}/sub_issues?per_page=100"), pages=True)
        return None if found is None else {i.get("number") for i in found if isinstance(i, dict)}

    def attach(self, pieces):
        attached = self.sub_issues()
        if attached is None:
            return False
        for piece in pieces:
            number = self.plan["created"][piece["id"]]
            if number in attached:
                continue
            ident = self.issue_id(number)
            if ident is None:
                return False
            self.journal(f"attach:{piece['id']}", "intent")
            if self.api(self.path(f"issues/{self.parent}/sub_issues"), "POST", {"sub_issue_id": ident}) is None:
                return False
            self.journal(f"attach:{piece['id']}", "done")
        return True

    def blockers(self, number):
        found = self.api(self.path(f"issues/{number}/dependencies/blocked_by?per_page=100"), pages=True)
        return None if found is None else {i.get("number") for i in found if isinstance(i, dict)}

    def block(self, pieces):
        created = self.plan["created"]
        for piece in pieces:
            if not piece["depends_on"]:
                continue
            number = created[piece["id"]]
            have = self.blockers(number)
            if have is None:
                return False
            for dep in piece["depends_on"]:
                if created[dep] in have:
                    continue
                ident = self.issue_id(created[dep])
                if ident is None:
                    return False
                self.journal(f"block:{piece['id']}:{dep}", "intent")
                if self.api(self.path(f"issues/{number}/dependencies/blocked_by"), "POST", {"issue_id": ident}) is None:
                    return False
                self.journal(f"block:{piece['id']}:{dep}", "done")
        return True

    def plan_comment(self):
        marker = f"{PLAN_MARKER} parent={self.parent} -->"
        lines = [marker, "## Split into sub-issues", ""]
        for piece in self.plan["pieces"]:
            lines.append(f"- #{self.plan['created'][piece['id']]} {piece['title']}")
        return marker, "\n".join(lines) + "\n"

    def has_comment(self, marker):
        found = self.api(self.path(f"issues/{self.parent}/comments?per_page=100"), pages=True)
        if found is None:
            return None
        return any(isinstance(c, dict) and marker in (c.get("body") or "") for c in found)

    def comment(self, pieces):
        marker, body = self.plan_comment()
        present = self.has_comment(marker)
        if present is None:
            return False
        if not present:
            self.journal("comment", "intent")
            if self.api(self.path(f"issues/{self.parent}/comments"), "POST", {"body": body}) is None:
                return False
            self.journal("comment", "done")
        return True

    def missing(self, pieces):
        """What a fresh read of GitHub still lacks: anything, or an unreadable answer, is a reason to wait."""
        attached = self.sub_issues()
        if attached is None or not all(self.plan["created"][p["id"]] in attached for p in pieces):
            return True
        for piece in pieces:
            if piece["depends_on"]:
                have = self.blockers(self.plan["created"][piece["id"]])
                if have is None or not all(self.plan["created"][d] in have for d in piece["depends_on"]):
                    return True
        return self.has_comment(self.plan_comment()[0]) is not True


def materialize(api, repo, state, parent, *, now, notify=None):
    """Carry the saved plan for PARENT as far as GitHub allows; True when it is complete."""
    return Materializer(api, repo, state, parent, now=now, notify=notify).run()


def resume(api, repo, state, *, now, notify=None):
    """materialize() for every incomplete saved plan: a tick pass, whether or not the parent is a candidate."""
    for parent in incomplete_plans(state):
        materialize(api, repo, state, parent, now=now, notify=notify)
