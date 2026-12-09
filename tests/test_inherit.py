"""Authorization inheritance for native sub-issues (#482, ADR 0021 as amended by ADR 0035): the
decision in baton.inherit and its callers, on a fake GitHub client."""
import json

import pytest
from test_eligibility import FakeGH, labelled_by_owner

from baton import eligibility

REPO = "acme/app"


def api(path):
    return f"api repos/{REPO}/{path}"


def leftover(state, name, content=None):
    """A `split-plan-N` / `split-child-N` file a retired runner left in STATE; nothing reads it any more
    (CONTENT is written as JSON, a string as is)."""
    state.mkdir(exist_ok=True)
    (state / name).write_text(content if isinstance(content, str) else json.dumps(content or {}))


def leftover_plan(state, parent=7, **plan):
    leftover(state, f"split-plan-{parent}", {"parent": parent, "pieces": [], "created": {"a": 11}, "complete": True, **plan})


def child_body(parent=7, piece="a", repo=REPO):
    return f'<!-- baton-split-child repo={repo} parent={parent} piece="{piece}" -->\nscope'


def world(state, *, children=None, parent_labels=("ready-for-agent",), parent_by="alice"):
    """Parent 7 labelled by PARENT_BY with CHILDREN {number: spec} attached; each spec has author, body,
    attached_by, labels, blocked, parent."""
    gh = FakeGH()
    gh.answers["issue list"] = [{"number": 7, "author": {"login": "alice"}, "updatedAt": "t",
                                 "labels": [{"name": n} for n in parent_labels],
                                 "blockedBy": {"nodes": [], "totalCount": 0}}]
    gh.answers[api("issues/7/events?per_page=100")] = labelled_by_owner(1, parent_by)
    gh.answers[api("issues/7/sub_issues?per_page=100")] = [[
        {"number": n, "state": "open"} for n in children or {}]]
    views = gh.views = {}
    gh.answers["issue view"] = lambda args: views.get(int(args[2]))
    for n, c in (children or {}).items():
        views[n] = {
            "number": n, "author": {"login": c.get("author", "alice")}, "body": c.get("body", "plain"),
            "labels": [{"name": x} for x in c.get("labels", [])], "updatedAt": "t", "state": "OPEN",
            "blockedBy": {"nodes": [{"number": b, "state": "OPEN"} for b in c.get("blocked", [])],
                          "totalCount": len(c.get("blocked", []))}}
        gh.answers[api(f"issues/{n}/parent")] = {"number": c.get("parent", 7)}
        gh.answers[api(f"issues/{n}/timeline?per_page=100")] = [[
            {"event": "parent_issue_added", "actor": {"login": c.get("attached_by", "alice")}}]]
    return gh


def ready(gh, **kw):
    return [(c.number, c.priority) for c in eligibility.ready_candidates(gh, REPO, owner="alice", **kw)]


def test_an_owner_created_child_of_an_owner_authorized_parent_is_a_candidate(tmp_path):
    gh = world(tmp_path / "s", children={11: {"labels": ["P1"]}})
    assert ready(gh) == [(11, 1)]    # the parent itself has an open sub-issue: absent


@pytest.mark.parametrize("record", [None, "plan", "plan-and-child"])
@pytest.mark.parametrize("body", [child_body(), child_body(parent=8), "<!-- baton-split-child -->", "x <!-- baton-split-child repo="])
def test_a_child_carrying_a_split_child_marker_inherits_nothing_whatever_the_records(tmp_path, record, body):
    state = tmp_path / "s"
    if record:
        leftover_plan(state)
    if record == "plan-and-child":
        leftover(state, "split-child-11", {"repo": REPO, "parent": 7, "piece": "a"})
    gh = world(state, children={11: {"author": "runner", "body": body, "attached_by": "runner"}})
    assert ready(gh) == []
    assert eligibility.child_origin(gh, REPO, 11, "alice") is None


@pytest.mark.parametrize("child", [
    {"author": "stranger"},                       # foreign author
    {"attached_by": "stranger"},                  # owner-written, foreign attachment
])
def test_a_foreign_child_is_not_picked_up(tmp_path, child):
    gh = world(tmp_path / "s", children={11: child})
    assert ready(gh) == []


def test_a_decision_sub_issue_of_an_authorized_parent_is_not_a_candidate(tmp_path):
    gh = world(tmp_path / "s", children={11: {"labels": ["decision"]}, 12: {}})
    assert ready(gh, tmp_path / "s") == [(12, 4)]


@pytest.mark.parametrize("unreadable", ["parent", "timeline", "author", "history"])
def test_an_unreadable_fact_makes_the_child_wait(tmp_path, unreadable):
    gh = world(tmp_path / "s", children={11: {}})
    if unreadable == "parent":
        del gh.answers[api("issues/11/parent")]
    elif unreadable == "timeline":
        del gh.answers[api("issues/11/timeline?per_page=100")]
    elif unreadable == "author":
        gh.views[11]["author"] = None
    elif unreadable == "history":
        del gh.answers[api("issues/7/events?per_page=100")]
    assert ready(gh) == []


def test_a_parent_that_lost_its_owner_label_authorizes_nothing(tmp_path):
    gh = world(tmp_path / "s", children={11: {}}, parent_by="stranger")
    assert ready(gh) == []


def test_a_child_obeys_the_ordinary_filters(tmp_path):
    gh = world(tmp_path / "s", children={11: {"labels": ["agent-wip"]}, 12: {"blocked": [3]},
                                          13: {"labels": ["needs-info"]}, 14: {"labels": ["P0"]}})
    assert ready(gh) == [(14, 0)]


def test_only_filters_the_expanded_set(tmp_path):
    gh = world(tmp_path / "s", children={11: {}, 12: {}})
    assert ready(gh, only={"12"}) == [(12, 4)]
    assert ready(gh, only={"7"}) == []


def test_a_listed_issue_without_sub_issues_stays_a_candidate(tmp_path):
    gh = world(tmp_path / "s")
    assert ready(gh) == [(7, 4)]


def test_an_unreadable_sub_issue_list_admits_neither_the_parent_nor_a_child(tmp_path):
    gh = world(tmp_path / "s", children={11: {}})
    gh.answers[api("issues/7/sub_issues?per_page=100")] = lambda args: None
    assert ready(gh) == []


def test_a_parent_whose_only_open_sub_issue_is_in_another_repository_is_not_dispatched(tmp_path):
    gh = world(tmp_path / "s")
    gh.answers[api("issues/7/sub_issues?per_page=100")] = [[
        {"number": 3, "state": "open", "repository_url": "https://api.github.com/repos/acme/other"}]]
    assert ready(gh) == []


def test_a_parent_in_another_repository_authorizes_nothing(tmp_path):
    gh = world(tmp_path / "s", children={11: {}})
    gh.answers[api("issues/11/parent")] = {"number": 7, "repository_url": "https://api.github.com/repos/acme/other"}
    assert ready(gh) == []
    gh.answers[api("issues/11/parent")] = {"number": 7, "repository_url": "https://api.github.com/repos/Acme/App"}
    assert ready(gh) == [(11, 4)]


def test_a_detached_owner_attachment_no_longer_vouches(tmp_path):
    gh = world(tmp_path / "s", children={11: {}})
    gh.answers[api("issues/11/timeline?per_page=100")] = [[
        {"event": "parent_issue_added", "actor": {"login": "alice"}},
        {"event": "parent_issue_removed", "actor": {"login": "alice"}}]]
    assert ready(gh) == []


def test_child_origin_names_the_origin_and_is_empty_without_a_parent(tmp_path):
    state = tmp_path / "s"
    gh = world(state, children={11: {}})
    assert eligibility.child_origin(gh, REPO, 11, "alice") == "owner"
    del gh.answers[api("issues/11/parent")]
    assert eligibility.child_origin(gh, REPO, 11, "alice") is None


def test_inherited_means_a_parent_and_no_own_owner_label_event(tmp_path):
    gh = world(tmp_path / "s", children={11: {}})
    assert eligibility.inherited(gh, REPO, 11, "alice")
    gh.answers[api("issues/11/events?per_page=100")] = labelled_by_owner(3)
    assert not eligibility.inherited(gh, REPO, 11, "alice")
