"""The spec loop with a leftover `split-plan-N` file (#679): nothing reads it any more."""
import subprocess
from pathlib import Path

import pytest

from baton import handoff, spec
from test_inherit import leftover
from test_spec import _spec_clock, ACCEPT, CHANGES, N, loop, reviser  # noqa: F401  (the loop fixture)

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


@pytest.mark.parametrize("content", [{"parent": N, "pieces": [], "created": []}, "{not json"])
def test_a_leftover_split_plan_does_not_stop_the_spec_loop(loop, content):
    leftover(Path(loop.env["STATE"]), f"split-plan-{N}", content)
    loop.script = [ACCEPT]
    assert loop.run() is True
    assert loop.runs
