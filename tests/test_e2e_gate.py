"""baton.e2e_gate: the one run an issue asks the runner for, checked against the repository's patterns."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import FULL, OWNER_SESSION_FOOTER, TOOL_ATTRIBUTION_FOOTER
from baton import config, e2e_gate

REPO = config.load(FULL).repos[0]


def body(section):
    return f"Goal\n\n## E2E gate\n{section}\n\n## Test seams\nx\n"


@pytest.mark.parametrize("text", ["No section at all", body("none"), body("")])
def test_no_gate(text):
    assert e2e_gate.parse(text, REPO) == ""


@pytest.mark.parametrize("text", ["## E2E gate\nnone\n\n\n", "## E2E gate\n\n  none  \n\n"])
def test_blank_lines_around_the_gate_line_are_accepted(text):
    assert e2e_gate.parse(text, REPO) == ""


@pytest.mark.parametrize("section, args", [
    ("e2e/invite-link.spec.ts --repeat-each=15", "e2e/invite-link.spec.ts --repeat-each=15"),
    ("`e2e/a.spec.ts e2e/sub/b.spec.ts`", "e2e/a.spec.ts e2e/sub/b.spec.ts"),
])
def test_a_gate_is_its_specs_and_repeat(section, args):
    assert e2e_gate.parse(body(section), REPO) == args


@pytest.mark.parametrize("section", [
    "--repeat-each=15",
    "e2e/a.spec.ts --repeat-each=0",
    "e2e/a.spec.ts --repeat-each=51",
    "e2e/a.spec.ts --grep=x",
    "e2e/../../a.spec.ts",
    "e2e/a.spec.ts; rm -rf /",
    "e2e/staging-a.spec.ts",
    "e2e/a.spec.ts\ne2e/b.spec.ts",
    "bin/e2e.sh e2e/a.spec.ts",
    "--repeat-each=2 e2e/a.spec.ts",
])
def test_anything_else_is_refused(section):
    with pytest.raises(ValueError):
        e2e_gate.parse(body(section), REPO)


def other(**fields):
    base = dict(gate_hook=Path("/hooks/gate"), gate_target=r"tests/[a-z_]+\.py", gate_option=r"--count=[1-9]")
    return SimpleNamespace(**{**base, **fields})


def test_the_patterns_are_the_repositorys():
    assert e2e_gate.parse(body("tests/test_cart.py --count=3"), other()) == "tests/test_cart.py --count=3"
    with pytest.raises(ValueError):
        e2e_gate.parse(body("e2e/a.spec.ts"), other())


def test_a_repository_without_options_takes_only_targets():
    assert e2e_gate.parse(body("tests/test_cart.py"), other(gate_option="")) == "tests/test_cart.py"
    with pytest.raises(ValueError):
        e2e_gate.parse(body("tests/test_cart.py --count=3"), other(gate_option=""))


def test_a_repository_without_a_gate_hook_has_no_gate():
    assert e2e_gate.parse(body("tests/test_cart.py"), other(gate_hook=None)) == ""


def test_author_marker_after_e2e_gate_is_ignored():
    marker = "<!-- baton-author: vendor=claude model=claude-opus-5-5 -->"
    assert e2e_gate.parse(f"Goal\n\n## E2E gate\nnone\n\n{marker}\n", REPO) == ""
    assert e2e_gate.parse(f"Goal\n\n## E2E gate\ne2e/a.spec.ts --repeat-each=2\n{marker}\n", REPO) == "e2e/a.spec.ts --repeat-each=2"


AUTHOR_MARKER = "<!-- baton-author: vendor=claude model=claude-opus-5-6 -->"


@pytest.mark.parametrize("section, expected", [
    ("none", ""),
    ("e2e/a.spec.ts", "e2e/a.spec.ts"),
    ("e2e/a.spec.ts --repeat-each=2", "e2e/a.spec.ts --repeat-each=2"),
], ids=["none", "target", "target-with-options"])
@pytest.mark.parametrize("footer", [
    OWNER_SESSION_FOOTER,
    TOOL_ATTRIBUTION_FOOTER,
    f"{OWNER_SESSION_FOOTER}\n{AUTHOR_MARKER}",
], ids=["owner-session", "tool", "owner-session-and-author"])
def test_trailing_footer_is_ignored(section, expected, footer):
    plain = f"Goal\n\n## E2E gate\n{section}\n"
    with_footer = f"{plain}\n{footer}\n"
    assert e2e_gate.parse(plain, REPO) == expected
    assert e2e_gate.parse(with_footer, REPO) == expected


@pytest.mark.parametrize("text", [
    f"Goal\n\n## E2E gate\ne2e/a.spec.ts\nextra prose\n\n{OWNER_SESSION_FOOTER}\n",
    f"Goal\n\n## E2E gate\nnone\nextra prose\n\n{OWNER_SESSION_FOOTER}\n",
    f"Goal\n\n## E2E gate\ne2e/a.spec.ts\n\n{OWNER_SESSION_FOOTER}\n\n## Test seams\nx\n",
    f"Goal\n\n## E2E gate\nnone\n\n{OWNER_SESSION_FOOTER}\n\n## Test seams\nx\n",
], ids=["target-with-extra-prose", "none-with-extra-prose", "target-footer-before-section", "none-footer-before-section"])
def test_extra_prose_or_non_trailing_footer_is_refused(text):
    with pytest.raises(ValueError):
        e2e_gate.parse(text, REPO)
