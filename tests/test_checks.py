"""The checks section of a body: one module, two heading names (#94)."""
import pytest

from baton import checks

OLD, NEW = "Manual checks", "Checks to verify"


def body(*sections):
    return "Closes #1\n\n" + "".join(f"## {heading}\n{text}\n\n" for heading, text in sections) + "## Before release\nnone\n"


@pytest.mark.parametrize("heading", [OLD, NEW])
def test_one_section_under_either_name_is_read(heading):
    text = body((heading, "- a\n- b"))
    assert checks.well_formed(text) and checks.items(text) == ["a", "b"] and checks.read(text) == "- a\n- b"


@pytest.mark.parametrize("line", ["## manual checks", "## CHECKS TO VERIFY:", "## Checks to verify  "])
def test_a_heading_is_exact_apart_from_case_colon_and_space(line):
    assert checks.is_heading(line)


@pytest.mark.parametrize("line", ["## Manual checks to try", "## Checks", "### Checks to verify", "## Checks to verify now"])
def test_a_heading_that_merely_starts_with_the_name_is_not_one(line):
    assert not checks.is_heading(line)


@pytest.mark.parametrize("text", [
    body(), body((NEW, "- a"), (NEW, "- b")), body((OLD, "- a"), (NEW, "- b")), body((OLD, "- a"), (OLD, "- b")),
], ids=["missing", "duplicate", "mixed", "two old"])
def test_a_body_that_is_not_well_formed_has_no_items_and_is_not_none(text):
    assert not checks.well_formed(text) and checks.read(text) is None
    assert checks.items(text) == [] and not checks.is_none(text)


def test_every_block_is_recovered_in_body_order():
    text = body((OLD, "- a"), (NEW, "- b\n  more"))
    assert checks.recovery_items(text) == ["a", "b\nmore"]
    assert checks.all_blocks(text) == "- a\n- b\n  more"
    assert checks.recovery_items(body()) == []


@pytest.mark.parametrize("heading", [OLD, NEW])
def test_none_is_none_under_either_name(heading):
    assert checks.is_none(body((heading, "none"))) and checks.is_none(body((heading, "- None.")))
    assert not checks.is_none(body((heading, "none\n- a"))) and not checks.is_none(body((heading, "")))


def test_canonicalizing_rewrites_only_the_heading_line():
    text = body((OLD, "- a  \n\n  keep this"))
    assert checks.canonicalize(text) == text.replace(f"## {OLD}", f"## {NEW}")
    assert checks.canonicalize(body((NEW, "- a"))) == body((NEW, "- a"))


def test_canonicalizing_leaves_a_body_that_is_not_well_formed_as_written():
    text = body((OLD, "- a"), (NEW, "- b"))
    assert checks.canonicalize(text) == text


def test_setting_replaces_every_section_with_one_and_appends_when_missing():
    text = body((OLD, "- a"), ("Notes", "x"), (NEW, "- b"))
    done = checks.set_checks(text, "- c")
    assert done.count("## Checks to verify") == 1 and "Manual checks" not in done
    assert "- c" in done and "- a" not in done and "- b" not in done and "## Notes\nx" in done
    assert checks.set_checks("Closes #1", "- c") == "Closes #1\n\n## Checks to verify\n- c\n"


def test_author_marker_after_checks_section_is_ignored():
    marker = "<!-- baton-author: vendor=claude model=claude-opus-5-5 -->"
    none_body = f"Goal\n\n## Checks to verify\nnone\n\n{marker}\n"
    assert checks.is_none(none_body)
    assert checks.lines(none_body) == []
    list_body = f"Goal\n\n## Checks to verify\n- open page\n{marker}\n"
    assert checks.items(list_body) == ["open page"]
    assert checks.lines(list_body) == ["- open page"]


OWNER_FOOTER = (
    "<sub>Posted by Claude Code (claude-opus-5-6) on behalf of @wiloon, in an owner-approved interactive session.</sub>\n"
    "<!-- owner-session: vendor=anthropic model=claude-opus-5-6 -->"
)
TOOL_FOOTER = (
    "🤖 Generated with [Claude Code](https://claude.com/claude-code)\n\n"
    "Co-Authored-By: Claude <noreply@anthropic.com>"
)
AUTHOR_MARKER = "<!-- baton-author: vendor=claude model=claude-opus-5-6 -->"


@pytest.mark.parametrize("footer", [
    OWNER_FOOTER,
    TOOL_FOOTER,
    f"{OWNER_FOOTER}\n{AUTHOR_MARKER}",
], ids=["owner-session", "tool", "owner-session-and-author"])
def test_trailing_footer_is_excluded_from_reads(footer):
    text = f"Goal\n\n## Checks to verify\n- open page\n  check header\n\n{footer}\n"
    assert checks.read(text) == "- open page\n  check header"
    assert checks.lines(text) == ["- open page", "check header"]
    assert checks.items(text) == ["open page\ncheck header"]


def test_footer_lines_inside_a_check_stay_part_of_that_check():
    text = (
        "Goal\n\n## Checks to verify\n"
        "- verify footer:\n"
        f"  {OWNER_FOOTER.splitlines()[0]}\n"
        f"  {OWNER_FOOTER.splitlines()[1]}\n"
        "- verify attribution:\n"
        "  🤖 Generated with [Claude Code](https://claude.com/claude-code)\n"
        "  Co-Authored-By: Claude <noreply@anthropic.com>\n"
    )
    assert checks.items(text) == [
        f"verify footer:\n{OWNER_FOOTER}",
        "verify attribution:\n🤖 Generated with [Claude Code](https://claude.com/claude-code)\n"
        "Co-Authored-By: Claude <noreply@anthropic.com>",
    ]
    with_trailing = f"{text}\n{OWNER_FOOTER}\n"
    assert checks.items(with_trailing) == checks.items(text)
    assert checks.read(with_trailing) == checks.read(text)


def test_unindented_attribution_continuation_stays_in_check_before_real_footer():
    check_block = (
        "- Verify the commit trailer reads\n"
        "Co-Authored-By: Jane Doe <jane@example.com>"
    )
    without_footer = f"Goal\n\n## Checks to verify\n{check_block}\n"
    assert checks.read(without_footer) == check_block
    assert checks.items(without_footer) == [
        "Verify the commit trailer reads\nCo-Authored-By: Jane Doe <jane@example.com>"
    ]
    assert checks.lines(without_footer) == [
        "- Verify the commit trailer reads",
        "Co-Authored-By: Jane Doe <jane@example.com>",
    ]
    with_footer = f"{without_footer}\n{OWNER_FOOTER}\n"
    assert checks.read(with_footer) == check_block
    assert checks.items(with_footer) == checks.items(without_footer)
    assert checks.lines(with_footer) == checks.lines(without_footer)
    updated = checks.set_checks(with_footer, "- replacement")
    assert checks.items(updated) == ["replacement"]
    assert OWNER_FOOTER in updated and "Jane Doe" not in updated


@pytest.mark.parametrize("footer", [OWNER_FOOTER, TOOL_FOOTER], ids=["owner-session", "tool"])
def test_is_none_handles_trailing_footer_and_footer_only_section(footer):
    none_body = f"Goal\n\n## Checks to verify\nnone\n\n{footer}\n"
    assert checks.is_none(none_body)
    assert checks.lines(none_body) == []
    assert checks.items(none_body) == []
    only_footer = f"Goal\n\n## Checks to verify\n\n{footer}\n"
    assert checks.read(only_footer) == ""
    assert checks.items(only_footer) == []
    assert checks.lines(only_footer) == []
    assert not checks.is_none(only_footer)


@pytest.mark.parametrize("footer", [OWNER_FOOTER, TOOL_FOOTER], ids=["owner-session", "tool"])
def test_set_checks_and_canonicalize_keep_trailing_footer(footer):
    text = f"Goal\n\n## Manual checks\n- old\n\n{footer}\n"
    updated = checks.set_checks(text, "- new")
    assert checks.items(updated) == ["new"]
    assert footer in updated and "- old" not in updated
    canon = checks.canonicalize(text)
    assert canon == text.replace("## Manual checks", "## Checks to verify")
    assert footer in canon
    appended = checks.set_checks(f"Closes #1\n\n{footer}\n", "- new")
    assert checks.items(appended) == ["new"]
    assert appended.rstrip("\n").endswith(footer)
