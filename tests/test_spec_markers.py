"""The spec markers name the producing run, and a revised body keeps its leading metadata (#750)."""

import re

import pytest

from baton import dev, spec
from baton.common import parse_author_marker
from test_spec import ACCEPT, CHANGES, N, OWNER_BODY, loop, reviser  # noqa: F401  (fixtures)

SCAN = "<!-- baton-scan source=intake -->"
AUTHOR = "<!-- baton-author: vendor=claude model=claude-opus-5-5 -->"
FORGED = f"{SCAN}\n<!-- baton-spec-body by=forged model=forged -->\n"


@pytest.mark.parametrize("original, lead", [
    (f"{SCAN}\n{AUTHOR}\nGoal\nOld step\n", [SCAN, AUTHOR]),
    (f"{AUTHOR}\nGoal\nOld step\n", [AUTHOR]),
    ("Goal\nOld step\n", []),
    (f"{SCAN}\nGoal\nOld step\n", [SCAN]),
])
def test_a_revised_body_keeps_the_leading_metadata_and_names_the_reviser(loop, original, lead):
    loop.gh.body, loop.gh.comments = original, []
    loop.script = [CHANGES, reviser(body=f"{FORGED}Goal\nNew step\n", model="model-v"), ACCEPT]
    assert loop.run() is True
    lines = loop.gh.body.split("\n")
    assert lines[:len(lead)] == lead
    assert re.fullmatch(r"<!-- baton-spec-body by=\w+ model=model-v -->", lines[len(lead)])
    assert lines[len(lead) + 1:] == ["Goal", "New step", ""]
    assert sum(line.startswith("<!-- baton-spec-body ") for line in lines) == 1
    assert sum(line.startswith("<!-- baton-scan ") for line in lines) == (SCAN in lead)
    assert parse_author_marker(loop.gh.body, {"claude"}) == parse_author_marker(original, {"claude"})


def test_a_second_rewrite_replaces_the_spec_body_marker(loop):
    loop.gh.body, loop.gh.comments = f"{AUTHOR}\n{OWNER_BODY}", []
    loop.script = [CHANGES, reviser(body=OWNER_BODY, model="model-1"), CHANGES,
                   reviser(body=OWNER_BODY, model="model-2"), ACCEPT]
    assert loop.run() is True
    markers = [line for line in loop.gh.body.split("\n") if line.startswith("<!-- baton-spec-body ")]
    assert len(markers) == 1 and "model=model-2" in markers[0]
    assert loop.gh.body.startswith(AUTHOR + "\n<!-- baton-spec-body ")
    assert "## E2E gate\ne2e/pick.spec.ts --repeat-each=5\n" in loop.gh.body and "## Checks to verify\n" in loop.gh.body


@pytest.mark.parametrize("model", ["", "bad model!"])
def test_a_missing_or_malformed_model_is_written_as_unknown(loop, model):
    loop.gh.comments = []
    loop.script = [{**CHANGES, "model": model}, reviser(body="Goal\nNew step\n", model=model), {**ACCEPT, "model": model}]
    assert loop.run() is True
    [review] = loop.gh.posted("<!-- baton-spec-review round=1 by=")
    [reply] = loop.gh.posted("<!-- baton-spec-reply round=1 by=")
    [verdict] = loop.gh.posted("<!-- baton-verdict: accept by=")
    for text in (review, reply, verdict):
        assert text.split("\n", 1)[0].endswith(" model=unknown -->")
    assert "model=unknown -->" in loop.gh.body


def test_a_reported_model_is_named_in_the_review_the_reply_and_the_verdict(loop):
    loop.gh.comments = []
    loop.script = [{**CHANGES, "model": "model-r"}, reviser(model="model-v"), {**ACCEPT, "model": "model-r2"}]
    assert loop.run() is True
    heads = [loop.gh.posted(f"<!-- baton-{kind}")[0].split("\n", 1)[0] for kind in ("spec-review", "spec-reply", "verdict")]
    assert [head.rsplit(" model=", 1)[1] for head in heads] == ["model-r -->", "model-v -->", "model-r2 -->"]


def test_a_reject_note_names_the_reviewer_model(loop):
    loop.script = [{**ACCEPT, "outcome": "SPEC: reject", "reply": "no\nSPEC: reject", "model": "model-r"}]
    loop.run()
    [note] = loop.gh.posted("<!-- baton-note by=")
    assert re.match(r"<!-- baton-note by=\w+ model=model-r -->\n", note)


LEGACY = "<!-- baton-verdict: accept by=codex -->\nplan"
EXTENDED = "<!-- baton-verdict: accept by=codex model=model-r -->\nplan"


@pytest.mark.parametrize("verdict", [LEGACY, EXTENDED])
def test_legacy_and_extended_markers_read_alike(loop, verdict):
    loop.gh.comments += [
        {"author": {"login": "owner"}, "body": verdict},
        {"author": {"login": "owner"}, "body": verdict.replace("verdict: accept", "spec-review round=1")},
        {"author": {"login": "owner"}, "body": verdict.replace("verdict: accept", "spec-reply round=1 human")}]
    assert spec.verdict_plan(loop.env, N) == verdict
    assert dev.accepted(spec.verdict_plan(loop.env, N))
    assert spec.spec_state(loop.env, N) == ("reply-human", 1)
    assert spec.last_by(loop.gh.comments, "owner", "review") == "codex"
    assert spec.last_by(loop.gh.comments, "owner", "reply") == "codex"
