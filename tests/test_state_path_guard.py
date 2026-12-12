"""#870 (part of #807): `baton/vendor_state.py` is the only module that builds a runner-wide per-vendor state path.

The scan reads the working-tree `.py` files (not the git index) and reports every string literal that carries a
state-name prefix, f-string pieces and concatenation parts included. Docstrings and comments do not count."""
import ast
import re
from pathlib import Path

import pytest

import baton

PACKAGE = Path(baton.__file__).parent
STATE_NAME = re.compile(r"quota-|credential-|cooldown-until|vendor-leases")
OWNER = "vendor_state.py"

# (file, enclosing function or assigned name, text the literal must contain): each tied to its existing use.
ALLOWED = [
    ("migrate.py", "GLOBAL_STATE", "vendor-leases"),
    ("migrate.py", "GLOBAL_STATE", "cooldown-until"),
    ("migrate.py", "SHARED_LOG", "quota-probe-"),
    ("log_retention.py", "PROBE_TAG", "quota-probe-"),
    ("settle.py", "_probe", "-quota-probe-"),
    ("settle.py", "main", "--cooldown-until"),
    ("statefile.py", "locked", "quota-locks"),
    ("tick.py", "housekeeping", "cooldown-until"),
]


def literals(tree):
    """(line, enclosing function or assigned name, text) of every string literal that is not a docstring."""
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docstrings.add(id(first.value))
    found = []

    def walk(node, context):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            context = node.name
        elif isinstance(node, ast.Assign) and not context and isinstance(node.targets[0], ast.Name):
            context = node.targets[0].id
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            found.append((node.lineno, context, node.value))
        for child in ast.iter_child_nodes(node):
            walk(child, context)
    walk(tree, "")
    return found


def hits(name, source):
    return [f"{name}:{line} ({context}) {text!r}" for line, context, text in literals(ast.parse(source))
            if STATE_NAME.search(text) and name != OWNER
            and not any((name, context) == (file, where) and needle in text for file, where, needle in ALLOWED)]


def offenders(package):
    return [hit for path in sorted(package.rglob("*.py"))
            for hit in hits(path.relative_to(package).as_posix(), path.read_text())]


def test_only_vendor_state_builds_a_runner_wide_state_path():
    assert offenders(PACKAGE) == []


@pytest.mark.parametrize("source", [
    'from pathlib import Path\n\n\ndef f(state):\n    return Path(state, "quota-claude.json")\n',
    'from pathlib import Path\n\n\ndef f(state, vendor):\n    return Path(state, "credential-%s.json" % vendor)\n',
    'def f(state, vendor):\n    return state / ("quota-" + vendor)\n',
    'def f(state, vendor):\n    return state / f"{vendor}-cooldown-until"\n',
])
def test_the_scan_reports_a_hand_built_state_path(source):
    assert len(hits("other.py", source)) == 1


def test_the_scan_ignores_docstrings_and_the_owner_module():
    source = '"""quota-x.json"""\n\n\ndef f(state):\n    """credential-x"""\n    return state\n'
    assert hits("other.py", source) == []
    assert hits(OWNER, "def f(state):\n    return state / 'quota-x.json'\n") == []


def test_an_exception_matches_the_construct_not_the_whole_file():
    assert hits("settle.py", 'def other(state):\n    return state / "quota-x.json"\n') != []
    assert hits("settle.py", 'def main(a):\n    a.add_argument("--cooldown-until")\n') == []
