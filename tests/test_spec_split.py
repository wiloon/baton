"""What survives of the `SPEC: split` plan (ADR 0020, #481) until part 2 retires it: the plan checks,
the saved plan's state reads and a parent that waits for its sub-issues."""
import json
import subprocess
from pathlib import Path

import pytest

from baton import handoff, spec, split
from test_spec import _spec_clock, ACCEPT, CHANGES, N, loop, reviser  # noqa: F401  (the loop fixture)

BODY = "Goal\n\n## Acceptance\n\n- [ ] one\n- [ ] two\n- [ ] three\n\n## E2E gate\nnone\n"


def piece(id, acceptance, touches, depends_on=()):
    return {"id": id, "title": f"Piece {id}", "scope": f"Do {id}", "acceptance": list(acceptance),
            "touches": list(touches), "depends_on": list(depends_on)}


PIECES = [piece("a", ["- [ ] one"], ["x.py"]), piece("b", ["- [ ] two", "- [ ] three"], ["y.py"], ["a"])]


def test_parallel_safe_needs_no_dependency_and_disjoint_touches():
    pieces = [piece("a", ["x"], ["p.py"]), piece("b", ["y"], ["p.py"]), piece("c", ["z"], ["q.py"])]
    assert [p["parallel_safe"] for p in split.with_marks(pieces)] == [False, False, True]


def test_a_valid_plan_with_an_empty_depends_on_passes_the_check():
    pieces, problems = split.check("```baton-split\n" + json.dumps(PIECES) + "\n```", BODY)
    assert problems == [] and pieces[0]["depends_on"] == []


QUOTE_ONE = "- [ ] post a comment carrying the `<!-- baton-closing-summary -->` marker"
QUOTE_BODY = BODY.replace("- [ ] one", QUOTE_ONE)
QUOTE_PIECES = [piece("a", [QUOTE_ONE], ["x.py"]), PIECES[1]]


ESCAPED = ("<!-- baton-", "<!-- baton\\u002d")   # a JSON escape the reply's defanging cannot see

@pytest.mark.parametrize("parent_raw", [True, False])
def test_split_check_compares_acceptance_lines_through_defanging(parent_raw):
    defanged = QUOTE_ONE.replace("<!-- baton-", "<!-- baton​-")
    body = QUOTE_BODY if parent_raw else QUOTE_BODY.replace(QUOTE_ONE, defanged)
    text = split.render_block([piece("a", [defanged if parent_raw else QUOTE_ONE], ["x.py"]), PIECES[1]])
    pieces, problems = split.check(text, body)
    assert problems == [] and len(pieces) == 2


def test_split_check_refuses_ids_that_collide_once_defanged():
    raw, defanged = "<!-- baton-x -->", "<!-- baton​-x -->"
    pieces = [{**PIECES[0], "id": raw}, {**PIECES[1], "id": defanged, "depends_on": []}]
    text = split.render_block(pieces)
    assert split.check(text)[1] == ["Piece ids must be unique."]
    assert split.check(text.replace(*ESCAPED))[1] == ["Piece ids must be unique."]


def test_an_ordinary_changes_comment_on_the_last_attempt_claims_before_revision(loop, monkeypatch):
    clock = _spec_clock(monkeypatch)
    call = spec.pr_helpers.call
    sends = []

    def post(*args, input=None, limit=None):
        if args[:2] == ("issue", "comment") and args[-1].startswith("<!-- baton-spec-review round=1"):
            sends.append(1)
            if len(sends) <= handoff.MAX_ATTEMPTS:
                raise InterruptedError
            call(*args, input=input, limit=limit)
            return subprocess.CompletedProcess(args, 1, "", "HTTP 503 unavailable")
        return call(*args, input=input, limit=limit)

    def revise(vendor, output, cwd):
        assert "agent-wip" in loop.gh.labels
        assert spec.git(cwd, "rev-parse", "--abbrev-ref", "HEAD") == f"docs/spec-issue-{N}"
        return reviser()(vendor, output, cwd)

    loop.script = [CHANGES, revise, ACCEPT]
    monkeypatch.setattr(spec.pr_helpers, "call", post)
    with pytest.raises(InterruptedError):
        loop.run()
    for delay in handoff.DELAYS[:-1]:
        clock["now"] += delay
        with pytest.raises(InterruptedError):
            loop.run()
    loop.gh.labels.discard("agent-wip")
    clock["now"] += handoff.DELAYS[-1]
    assert loop.run() is True
    assert len(sends) == handoff.MAX_ATTEMPTS + 1
    assert len(loop.gh.posted("<!-- baton-spec-review round=1")) == 1


def test_a_parent_with_a_saved_plan_does_not_run_the_spec_loop_again(loop):
    split.save(Path(loop.env["STATE"]), N, split.make_plan(N, PIECES, ("claude", ""), ("codex", "")))
    assert loop.run() is False
    assert loop.runs == []


def test_the_state_reads_a_live_proposal_from_the_comments():
    owner = [f"<!-- baton-spec-review round=1 by=claude -->\n{split.PROPOSAL}\n{split.render_block(PIECES)}"]
    live = split.stage(owner)
    assert live["live"] and live["proposer"] == "claude" and live["next_review"] and live["round"] == 1
    refused = split.stage(owner + ["<!-- baton-spec-review round=2 by=codex -->\n<!-- baton-split-review refused -->\nno"])
    assert not refused["live"] and refused["next_review"]

