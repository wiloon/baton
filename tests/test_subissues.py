"""Creating the native sub-issues of an accepted split plan (#482), on a fake GitHub API."""
import json
import re
import subprocess

import pytest

from baton import split, subissues

REPO = "acme/app"
PARENT_BODY = ("scope\n\n## Acceptance\n\n- [ ] one\n- [ ] two\n\n## Checks to verify\n\nopen the page\nand look\n\n"
               "## E2E gate\n\ne2e/a.spec.ts --repeat-each=3\n")
PIECES = [
    {"id": "a", "title": "First", "scope": "do a", "acceptance": ["- [ ] one"], "touches": ["x.py"], "depends_on": []},
    {"id": "b", "title": "First", "scope": "do b", "acceptance": ["- [ ] two"], "touches": ["y.py"], "depends_on": ["a"]},
]


class FakeAPI:
    """Just enough of GitHub's issues, sub-issues, dependencies and comments REST."""

    def __init__(self, body=PARENT_BODY):
        self.issues = {7: {"id": 700, "number": 7, "body": body, "labels": [{"name": "P1"}, {"name": "ready-for-agent"}],
                           "milestone": {"number": 3}, "user": {"login": "bot"}}}
        self.subs, self.blocked, self.comments = [], {}, []
        self.next = 20
        self.drop_create = 0     # lose this many create responses after the issue exists
        self.fail = set()        # path prefixes that fail
        self.writes = []

    def __call__(self, path, method="GET", payload=None, pages=False):
        if any(path.startswith(p) for p in self.fail):
            return None
        if method != "GET":
            self.writes.append((method, path))
        if path == "user":
            return {"login": "bot"}
        path = path.removeprefix(f"repos/{REPO}/")
        if path.startswith("issues?"):
            return [i for i in self.issues.values() if i["user"]["login"] == "bot"]
        if path == "issues" and method == "POST":
            n, self.next = self.next, self.next + 1
            self.issues[n] = {"id": n * 100, "number": n, "user": {"login": "bot"}, **payload}
            if self.drop_create:
                self.drop_create -= 1
                return None
            return self.issues[n]
        found = re.fullmatch(r"issues/(\d+)", path)
        if found:
            return self.issues.get(int(found[1]))
        if path.startswith("issues/7/sub_issues"):
            if method == "POST":
                self.subs.append(next(n for n, i in self.issues.items() if i["id"] == payload["sub_issue_id"]))
                return {}
            return [self.issues[n] for n in self.subs]
        found = re.fullmatch(r"issues/(\d+)/dependencies/blocked_by(\?.*)?", path)
        if found:
            child = int(found[1])
            if method == "POST":
                self.blocked.setdefault(child, []).append(
                    next(n for n, i in self.issues.items() if i["id"] == payload["issue_id"]))
                return {}
            return [self.issues[n] for n in self.blocked.get(child, [])]
        if path.startswith("issues/7/comments"):
            if method == "POST":
                self.comments.append({"body": payload["body"]})
                return {}
            return list(self.comments)
        raise AssertionError(path)


def saved(tmp_path, pieces=PIECES, **extra):
    split.save(tmp_path, 7, {"parent": 7, "pieces": split.with_marks(pieces), "created": [], **extra})


def run(api, tmp_path, handed=None):
    return subissues.materialize(api, REPO, tmp_path, 7, now=lambda: "2026-01-01T00:00:00Z",
                                 notify=lambda parent, why: handed.append(why) if handed is not None else None)


def plan_of(tmp_path):
    return json.loads(split.plan_path(tmp_path, 7).read_text())


def test_an_accepted_split_becomes_linked_sub_issues_and_the_plan_completes(tmp_path):
    api = FakeAPI()
    saved(tmp_path)
    assert run(api, tmp_path)
    a, b = api.issues[20], api.issues[21]
    assert (a["title"], b["title"]) == ("First", "First")
    assert a["labels"] == ["P1"] and a["milestone"] == 3   # priority and milestone copied, not ready-for-agent
    for child, piece in ((a, PIECES[0]), (b, PIECES[1])):
        assert split.marker_of(child["body"]) == (REPO, 7, piece["id"])
        assert piece["scope"] in child["body"] and piece["acceptance"][0] in child["body"]
        assert f"- `{piece['touches'][0]}`" in child["body"]
        assert "## E2E gate\n\ne2e/a.spec.ts --repeat-each=3" in child["body"]
        assert "## Checks to verify\n\nopen the page\nand look" in child["body"]
    assert api.subs == [20, 21] and api.blocked == {21: [20]}
    assert len(api.comments) == 1 and "#20 First" in api.comments[0]["body"] and "#21 First" in api.comments[0]["body"]
    plan = plan_of(tmp_path)
    assert plan["complete"] is True and plan["created"] == {"a": 20, "b": 21}
    assert json.loads((tmp_path / "split-child-20").read_text()) == {"repo": REPO, "parent": 7, "piece": "a"}


def test_running_again_after_completion_or_an_interruption_makes_no_duplicates(tmp_path):
    api = FakeAPI()
    saved(tmp_path)
    api.fail = {f"repos/{REPO}/issues/7/sub_issues"}   # attach fails once everything is created
    assert not run(api, tmp_path)
    assert plan_of(tmp_path).get("complete") is None and len(api.issues) == 3
    api.fail = set()
    assert run(api, tmp_path)
    assert run(api, tmp_path)
    assert len(api.issues) == 3 and api.subs == [20, 21] and len(api.comments) == 1


def test_a_lost_create_response_adopts_the_created_issue_by_its_marker(tmp_path):
    api = FakeAPI()
    api.drop_create = 1
    saved(tmp_path)
    assert not run(api, tmp_path)
    assert len(api.issues) == 2   # the parent and the issue whose response was lost
    assert run(api, tmp_path)
    assert len(api.issues) == 3 and plan_of(tmp_path)["created"] == {"a": 20, "b": 21}


def test_an_unreadable_listing_writes_nothing_then_hands_off_on_a_later_tick(tmp_path):
    api = FakeAPI()
    api.drop_create = 1
    saved(tmp_path)
    run(api, tmp_path)
    api.fail = {f"repos/{REPO}/issues?"}
    handed = []
    api.writes.clear()
    assert not run(api, tmp_path, handed)
    assert api.writes == [] and handed == []
    assert not run(api, tmp_path, handed)
    assert api.writes == [] and len(handed) == 1 and "stuck" in handed[0]
    assert not run(api, tmp_path, handed) and len(handed) == 1   # handed off once, then left alone


def test_two_matching_issues_hand_off_without_a_write(tmp_path):
    api = FakeAPI()
    saved(tmp_path)
    marked = split.child_marker(REPO, 7, "a")
    for n in (20, 21):
        api.issues[n] = {"id": n * 100, "number": n, "user": {"login": "bot"}, "body": marked}
    subissues_plan = plan_of(tmp_path)
    subissues_plan["journal"] = {"create:a": {"since": "2026-01-01T00:00:00Z"}}
    split.save(tmp_path, 7, subissues_plan)
    handed = []
    assert not run(api, tmp_path, handed)
    assert api.writes == [] and len(handed) == 1 and "several" in handed[0]


def test_an_unreadable_parent_section_creates_nothing_and_hands_off(tmp_path):
    api = FakeAPI(PARENT_BODY + "\n## Checks to verify\n\nagain\n")
    saved(tmp_path)
    handed = []
    assert not run(api, tmp_path, handed)
    assert api.writes == [] and len(handed) == 1 and "cannot be read" in handed[0]


def test_resume_finishes_every_incomplete_plan_and_skips_complete_ones(tmp_path):
    api = FakeAPI()
    saved(tmp_path)
    assert subissues.incomplete_plans(tmp_path) == [7]
    subissues.resume(api, REPO, tmp_path, now=lambda: "t")
    assert subissues.incomplete_plans(tmp_path) == []
    api.writes.clear()
    subissues.resume(api, REPO, tmp_path, now=lambda: "t")
    assert api.writes == []


def test_a_plan_with_the_first_child_already_attached_is_completed(tmp_path):
    api = FakeAPI()
    saved(tmp_path)
    api.fail = {f"repos/{REPO}/issues/7/comments"}
    assert not run(api, tmp_path)   # a and b exist and are attached; the comment is missing
    api.fail = set()
    subissues.resume(api, REPO, tmp_path, now=lambda: "t")
    assert len(api.comments) == 1 and plan_of(tmp_path)["complete"] is True


@pytest.mark.parametrize("failing", ["user", f"repos/{REPO}/issues/7"])
def test_an_unreadable_parent_or_login_waits_without_writes(tmp_path, failing):
    api = FakeAPI()
    api.fail = {failing}
    saved(tmp_path)
    assert not run(api, tmp_path)
    assert api.writes == []


@pytest.mark.parametrize("body", [
    PARENT_BODY.replace("\n", "\r\n"),
    PARENT_BODY.replace("## E2E gate\n", "##  E2E gate \n"),
])
def test_the_e2e_gate_survives_crlf_bodies_and_stray_heading_spaces(body):
    assert subissues.verification(body)[0] == "e2e/a.spec.ts --repeat-each=3"


@pytest.mark.parametrize("body", [
    PARENT_BODY + "\n## E2E gate\n\nagain\n",
    PARENT_BODY.replace("--repeat-each=3\n", "--repeat-each=3\nand more\n"),
])
def test_a_repeated_or_multi_line_e2e_gate_is_refused(body):
    with pytest.raises(subissues.Refused):
        subissues.verification(body)


def test_a_string_parent_number_still_adopts_a_lost_create(tmp_path):
    api = FakeAPI()
    api.drop_create = 1
    saved(tmp_path)

    def mat():
        return subissues.materialize(api, REPO, tmp_path, "7", now=lambda: "t")

    assert not mat()
    assert mat() and len(api.issues) == 3


def test_the_child_record_exists_before_the_plan_names_the_child(tmp_path, monkeypatch):
    api = FakeAPI()
    saved(tmp_path)
    real = subissues.Materializer.record_child

    def stop_after_record(self, piece_id, number):
        real(self, piece_id, number)
        raise RuntimeError("stopped")

    monkeypatch.setattr(subissues.Materializer, "record_child", stop_after_record)
    with pytest.raises(RuntimeError):
        run(api, tmp_path)
    assert (tmp_path / "split-child-20").exists() and not plan_of(tmp_path)["created"]


def test_a_failed_handoff_is_not_recorded_and_is_tried_again(tmp_path):
    api = FakeAPI(PARENT_BODY + "\n## Checks to verify\n\nagain\n")
    saved(tmp_path)
    outcomes = iter([False, True])
    calls = []

    def notify(parent, why):
        calls.append(why)
        return next(outcomes)

    for _ in range(2):
        subissues.materialize(api, REPO, tmp_path, 7, now=lambda: "t", notify=notify)
    api.issues[7]["labels"].append({"name": "ready-for-human"})   # what the successful handoff does
    subissues.materialize(api, REPO, tmp_path, 7, now=lambda: "t", notify=notify)
    assert len(calls) == 2 and plan_of(tmp_path)["handed_off"] is True


def test_a_parent_the_owner_holds_waits_and_a_released_one_completes(tmp_path):
    api = FakeAPI()
    saved(tmp_path, handed_off=True, unreadable={"a": 2})
    api.issues[7]["labels"].append({"name": "ready-for-human"})
    assert not run(api, tmp_path) and api.writes == []
    api.issues[7]["labels"].pop()
    assert run(api, tmp_path)
    assert "handed_off" not in plan_of(tmp_path)


def test_a_closed_parent_creates_nothing(tmp_path):
    api = FakeAPI()
    api.issues[7]["state"] = "closed"
    saved(tmp_path)
    assert not run(api, tmp_path) and api.writes == []


def test_the_production_client_does_not_resend_a_create_that_answered_503(monkeypatch):
    sent = []

    def fake_call(*args, input=None, limit=None):
        sent.append(args)
        return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")

    monkeypatch.setattr(subissues.pr_helpers, "call", fake_call)
    monkeypatch.setattr(subissues.pr_helpers.time, "sleep", lambda s: None)
    assert subissues.client()(f"repos/{REPO}/issues", "POST", {"title": "t"}) is None
    assert len(sent) == 1
