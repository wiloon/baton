"""baton/fix_gate.py: the pure parts of the #670 answer gate."""
import pytest

from baton import fix_gate


@pytest.mark.parametrize("rest, expected", [
    ("baton/fix.py:12 — recoloured", [("path", "baton/fix.py")]),
    ("`./a.py:3-9`, b.py — x", [("path", "a.py"), ("path", "b.py")]),
    ("PR description — reworded", [("description",)]),
    ("TASK: — relation", [("task",)]),
    ("checks — listed", [("checks",)]),
    ("fixed it", [("path", "fixed"), ("path", "it")]),
])
def test_places_names_the_locations_of_an_adopted_line(rest, expected):
    assert fix_gate.places(rest) == expected


def evaluate(reply, numbers=(1, 2), **given):
    return fix_gate.evaluate(numbers, reply, **{"paths": set(), "description": False, "task": False,
                                                "checks": False, **given})


def test_a_reply_answering_every_number_leaves_none_unanswered():
    reply = "## Must fix\n1. adopted — a.py — x\n2. rejected — ADR 0008\n"
    assert evaluate(reply, paths={"a.py"}) == ([], True)


@pytest.mark.parametrize("path", ["tests/telemetry/test_dashboard.py", "tests/telemetry/test_alloy.py",
                                  "__init__.py", "_layout.tsx", "file_", "__boundary__"])
@pytest.mark.parametrize("location", ["{}", "`{}`", "./{}:12", "**`./{}:12`**", "_`{}`_", "*{}*"])
def test_adopted_paths_preserve_underscores(path, location):
    reply = f"## Must fix\n1. adopted — {location.format(path)} — changed\n"
    assert evaluate(reply, numbers=(1,), paths={path}) == ([], True)


@pytest.mark.parametrize("named, changed", [("test_dashboard.py", "testdashboard.py"),
                                            ("testdashboard.py", "test_dashboard.py"),
                                            ("__file__", "file")])
def test_underscore_only_path_mismatch_is_unanswered(named, changed):
    reply = f"## Must fix\n1. adopted — {named} — changed\n"
    assert evaluate(reply, numbers=(1,), paths={changed}) == (
        [(1, f"adopted, but nothing changed at {named}")], True)


@pytest.mark.parametrize("location, path", [("`a*b.py`", "a*b.py"),
                                            ("__`a, b; c — d.py`__", "a, b; c — d.py"),
                                            ("`'file'`", "'file'")])
def test_quoted_locations_preserve_literal_characters(location, path):
    reply = f"## Must fix\n1. adopted — {location} — changed\n"
    assert evaluate(reply, numbers=(1,), paths={path}) == ([], True)


@pytest.mark.parametrize("wrapper", ["*{}*", "**{}**", "_{}_", "__{}__", "`{}`"])
@pytest.mark.parametrize("reason, unanswered", [("reason", []), ("", [(2, "rejected with no reason")]),
                                                ("**", [(2, "rejected with no reason")]),
                                                ("* —", [(2, "rejected with no reason")]),
                                                ("** —", [(2, "rejected with no reason")]),
                                                ("_ —", [(2, "rejected with no reason")]),
                                                ("**:", [(2, "rejected with no reason")]),
                                                ("** -", [(2, "rejected with no reason")]),
                                                ("** –", [(2, "rejected with no reason")])])
def test_emphasized_keywords_and_locations(wrapper, reason, unanswered):
    reply = (f"## Must fix\n1. {wrapper.format('adopted')} — **`a_b.py`** — changed\n"
             f"2. {wrapper.format('rejected')} — {reason}\n")
    assert evaluate(reply, paths={"a_b.py"}) == (unanswered, True)


@pytest.mark.parametrize("reply, why", [
    ("## Must fix\n2. rejected — r\n", "no answer line"),
    ("## Must fix\n1. rejected — a\n1. rejected — b\n2. rejected — r\n", "answered more than once"),
    ("## Must fix\n1. rejected —\n2. rejected — r\n", "rejected with no reason"),
    ("## Must fix\n1. adopted — a.py — x\n2. rejected — r\n", "adopted, but nothing changed at a.py"),
])
def test_a_number_without_a_usable_answer_is_unanswered_with_the_reason(reply, why):
    assert evaluate(reply)[0] == [(1, why)]


def test_an_adopted_line_counts_when_its_named_place_was_edited():
    reply = "## Must fix\n1. adopted — checks — x\n2. adopted — TASK: — y\n"
    assert evaluate(reply, checks=True, task=True)[0] == []
    assert [n for n, _ in evaluate(reply, checks=True)[0]] == [2]


@pytest.mark.parametrize("text", ["already on head at 6ca8970", "ran stat: inode 1234"])
def test_in_a_run_that_changed_nothing_an_adopted_line_with_text_is_an_already_right_answer(text):
    reply = f"## Must fix\n1. adopted — {text}\n2. rejected — r\n"
    assert evaluate(reply, unchanged=True) == ([], False)


@pytest.mark.parametrize("rest", ["", " — ** —"])
def test_in_a_run_that_changed_nothing_an_adopted_line_without_reason_is_unanswered(rest):
    reply = f"## Must fix\n1. adopted{rest}\n2. rejected — r\n"
    assert evaluate(reply, unchanged=True) == ([(1, "adopted with no reason")], False)


def test_in_a_run_with_changes_an_adopted_line_naming_no_changed_place_stays_unanswered():
    reply = "## Must fix\n1. adopted — already on head at 6ca8970\n2. rejected — r\n"
    why = evaluate(reply, unchanged=False)[0]
    assert [(n, w.split(" at ")[0]) for n, w in why] == [(1, "adopted, but nothing changed")]


@pytest.mark.parametrize("evidence_line", [
    "2. adopted — ran <hook> e2e/sidepanel-word-highlight.spec.ts on the new teardown: 4 passed (28.4s)",
    "2. adopted — ran the PR description check: 4 passed",
    "2. adopted — ran the PR description check — 4 passed",
], ids=["command-result", "mentions-pr-description", "mentions-pr-description-with-dash"])
def test_evidence_item_with_inline_result_counts_in_a_run_with_changes(evidence_line):
    reply = f"## Must fix\n1. adopted — a.py — fixed\n{evidence_line}\n"
    assert evaluate(reply, paths={"a.py"}, classes={1: "behaviour", 2: "evidence"}) == ([], True)


@pytest.mark.parametrize("reply, why", [
    ("## Must fix\n1. adopted — a.py — fixed\n2. adopted\n", "adopted with no reason"),
    ("## Must fix\n1. adopted — a.py — fixed\n2. adopted — ** —\n", "adopted with no reason"),
    ("## Must fix\n1. adopted — a.py — fixed\n", "no answer line"),
    ("## Must fix\n1. adopted — a.py — fixed\n2. adopted — ran a\n2. adopted — ran b\n", "answered more than once"),
], ids=["bare", "punctuation-only", "missing", "duplicate"])
def test_evidence_item_with_bare_missing_or_duplicate_answer_stays_unanswered(reply, why):
    assert evaluate(reply, paths={"a.py"}, classes={1: "behaviour", 2: "evidence"})[0] == [(2, why)]


@pytest.mark.parametrize("unchanged", [False, True], ids=["changed", "unchanged"])
@pytest.mark.parametrize("kind", ["evidence", "test"])
def test_claimed_pr_description_edit_that_did_not_land_stays_unanswered(unchanged, kind):
    reply = "## Must fix\n1. adopted — PR description — ran check and recorded result\n"
    assert evaluate(reply, numbers=(1,), description=False, unchanged=unchanged, classes={1: kind})[0] == [
        (1, "adopted, but nothing changed at description")
    ]


@pytest.mark.parametrize("where, path", [
    ("PR description, a.py", "a.py"),
    ("a.py, PR description", "a.py"),
    ("`a — b.py`, PR description", "a — b.py"),
    ("[a — b.py](file:///wt/a.py), PR description", "a.py"),
], ids=["description-first", "path-first", "quoted-dash-path-first", "file-link-dash-first"])
@pytest.mark.parametrize("kind", ["evidence", "test"])
def test_claimed_pr_description_edit_with_another_changed_location_requires_description_to_land(where, path, kind):
    reply = f"## Must fix\n1. adopted — {where} — recorded the result\n"
    assert evaluate(reply, numbers=(1,), paths={path}, description=False, worktree="/wt", classes={1: kind}) == (
        [(1, "adopted, but nothing changed at description")], True
    )
    assert evaluate(reply, numbers=(1,), paths={path}, description=True, worktree="/wt", classes={1: kind}) == ([], True)


@pytest.mark.parametrize("text", ["ran stat: inode 1234", "ran the PR description check: 4 passed"],
                         ids=["plain", "mentions-pr-description"])
def test_evidence_item_with_inline_result_still_counts_when_unchanged(text):
    reply = f"## Must fix\n1. adopted — {text}\n"
    assert evaluate(reply, numbers=(1,), unchanged=True, classes={1: "evidence"}) == ([], False)


def test_non_evidence_adopted_item_naming_no_changed_place_in_a_run_with_changes_stays_unanswered():
    reply = "## Must fix\n1. adopted — a.py — fixed\n2. adopted — ran pytest: 1 failed, 1 passed\n"
    why = evaluate(reply, paths={"a.py"}, classes={1: "behaviour", 2: "test"})[0]
    assert [(n, w.split(" at ")[0]) for n, w in why] == [(2, "adopted, but nothing changed")]


def test_rule_and_retry_notice_carry_the_result_only_and_evidence_rules():
    notice = fix_gate.retry_notice([(1, "no answer line")])
    for text in (fix_gate.RULE, notice):
        assert "PR description" in text and "[evidence]" in text
        assert "pr_contract.relation" in text and "N. rejected" in text


def test_without_design_drops_answered_ids_and_an_emptied_section():
    feedback = "## Must fix\n1. a\n\n## Open design findings\nD1.1. one\nD1.2. two\n\n## Nits\nnone"
    kept = fix_gate.without_design(feedback, {"D1.1"})
    assert "D1.1." not in kept.split("\n\n", 2)[1] and "D1.2. two" in kept and "## Nits" in kept
    emptied = fix_gate.without_design(feedback, {"D1.1", "D1.2"})
    assert "## Open design findings" not in emptied and "## Nits\nnone" in emptied
    assert "do not answer them again: D1.1, D1.2" in emptied
