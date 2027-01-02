"""The answer gate of a review-loop fix round (#670).

For every code-review Must fix the fixer changes the PR or rejects the point with a reason. The reply's
`## Must fix` lines are `N. adopted — <where> — what you changed` or `N. rejected — why`; <where> is a
repository path (`path` or `path:line`), a Markdown file link, `PR description`, `TASK:` or `checks`.
Pure: no I/O.
"""

import re
from os.path import normpath
from pathlib import PurePath
from urllib.parse import unquote, urlsplit

from . import design_findings

SECTION = re.compile(r"^#{2,3}\s+must fix\s*:?\s*$", re.IGNORECASE)
LINE = re.compile(r"^\s*(?:[-*+]\s+)?(?P<number>\d+)\s*[.):]\s*"
                  r"(?P<emphasis>\*\*?|__?|)(?P<quote>`?)"
                  r"(?P<kind>adopted|rejected)(?P=quote)(?P=emphasis)(?!\w)"
                  r"[\s—–:-]*(?P<rest>.*)$", re.IGNORECASE)
DESCRIPTION = re.compile(r"pr\s+description", re.IGNORECASE)
LINE_SUFFIX = re.compile(r"(?::\d+)+(?:[-–]\d+)?$")
# Match links and quoted text together so their contents cannot be mistaken for location separators.
LOCATION = re.compile(
    r"(?P<end>\s+[—–]\s+)"
    r"|\[[^\]]*\]\(\s*(?P<file_uri><file://[^>]*>|file://(?:[^()<>\s]|\([^()\s]*\))+)\s*\)"
    r"|(?P<token>(?:`[^`]*`|pr\s+description|[^,;\s])+)", re.IGNORECASE)
QUOTED_LOCATION = re.compile(r"(\*\*?|__?|)`([^`]+)`\1((?::\d+)+(?:[-–]\d+)?)?$")
BARE_EMPHASIS = re.compile(r"(\*\*?)(.+)\1$")
DESIGN_SECTION = "## Open design findings"
DESIGN_ITEM = re.compile(r"(D\d+\.\d+)\.")
RULE = ("For every Must fix, either change the PR or reject the point with a reason. Answer it with "
        "`N. adopted — <where> — what you changed` (<where> is a repository path, `PR description`, `TASK:` or "
        "`checks`) or `N. rejected — why`. `adopted` means this round changes the PR at the place named; if the "
        "code is already right, that is `rejected` with the reason. For a Must fix that asks for a result instead "
        "of a code change (a command's output, or a test shown to fail and pass), write the command and its result "
        "into the PR description and answer `N. adopted — PR description — <summary>`; an `[evidence]` item may "
        "instead be one line `N. adopted — <nonempty result>`. Before requesting a PR description edit, apply "
        "`pr_contract.relation` to the PR's current description and head branch; if it returns no issue, do not "
        "request a description edit and answer `N. rejected — <reason>` with the command and observed result in "
        "the reason.")


def answers(reply):
    """{number: [(kind, rest)]} of the `## Must fix` lines of REPLY; a number may repeat."""
    found = {}
    for line in design_findings.section(reply, SECTION) or ():
        match = LINE.match(line)
        if match:
            rest = match["rest"].strip()
            found.setdefault(int(match["number"]), []).append((match["kind"].lower(), rest))
    return found


def _unquote(token):
    quoted = QUOTED_LOCATION.fullmatch(token)
    if quoted:
        return quoted[2] + (quoted[3] or "")
    # Underscores touching a bare path are literal, even at its boundaries.
    emphasis = BARE_EMPHASIS.fullmatch(token)
    return (emphasis[2] if emphasis else token).strip("'\"")


def _location_matches(rest):
    """Matches from LOCATION up to the first location-end separator."""
    for match in LOCATION.finditer(rest):
        if match["end"]:
            break
        yield match


def _claims_description(rest):
    """Whether REST names `PR description` in the location field of a structured reply."""
    items, prev = [], 0
    for match in _location_matches(rest):
        if not items or any(sep in rest[prev:match.start()] for sep in ",;"):
            items.append([match])
        else:
            items[-1].append(match)
        prev = match.end()
    return any(len(item) == 1 and item[0]["token"] and DESCRIPTION.fullmatch(_unquote(item[0]["token"]))
               for item in items)


def places(rest, worktree=None):
    """The locations an `adopted` line names: [("path", p) | ("description",) | ("task",) | ("checks",)]."""
    found = []
    for match in _location_matches(rest):
        if match["file_uri"]:
            if worktree is None:
                continue
            try:
                uri = urlsplit(match["file_uri"].strip("<>"))
                if uri.netloc.lower() in ("", "localhost"):
                    path = PurePath(normpath(unquote(uri.path)))
                    found.append(("path", path.relative_to(worktree).as_posix()))
            except ValueError:
                # Invalid URIs and destinations outside the worktree name no changed path.
                pass
            continue
        token = _unquote(match["token"])
        if DESCRIPTION.fullmatch(token):
            found.append(("description",))
        elif token.lower() in ("task:", "task"):
            found.append(("task",))
        elif token.lower() == "checks":
            found.append(("checks",))
        elif token:
            found.append(("path", LINE_SUFFIX.sub("", token).removeprefix("./")))
    return found


def evaluate(numbers, reply, *, paths, description, task, checks, worktree=None, unchanged=False, classes=None):
    """(unanswered, adopted) of the required NUMBERS for REPLY: unanswered is [(number, why)]; adopted whether
    any line is `adopted`. PATHS are the paths this round changed; DESCRIPTION, TASK and CHECKS whether that
    PR edit happened. WORKTREE is the root used to interpret file links when present. UNCHANGED: the run changed
    nothing at all, so an `adopted` line whose places did not change (other than a claimed `PR description` edit)
    is the "already right" answer the prompt asks `rejected` for: it counts like `rejected` with its text as the
    reason and does not set the adopted flag (nothing is pushed, the next review judges it). CLASSES maps item
    numbers to their Must fix class (`evidence`, `test`, ...); an `evidence` item may answer `adopted — <result>`
    inline unless it claims `PR description`."""
    root = None if worktree is None else PurePath(normpath(worktree))
    kinds = classes or {}
    given, unanswered, adopted = answers(reply), [], False
    for number in numbers:
        lines = given.get(number, [])
        if not lines:
            unanswered.append((number, "no answer line"))
        elif len(lines) > 1:
            unanswered.append((number, "answered more than once"))
        elif lines[0][0] == "rejected":
            if not lines[0][1].strip("*`_ \t—–:-"):
                unanswered.append((number, "rejected with no reason"))
        else:
            rest = lines[0][1]
            if _claims_description(rest):
                adopted = True
                if not description:
                    unanswered.append((number, "adopted, but nothing changed at description"))
                continue
            if unchanged:
                if not rest.strip("*`_ \t—–:-"):
                    unanswered.append((number, "adopted with no reason"))
                continue
            adopted = True
            if kinds.get(number) == "evidence":
                if not rest.strip("*`_ \t—–:-"):
                    unanswered.append((number, "adopted with no reason"))
                continue
            named = places(rest, root)
            if any(place == ("task",) and task or place[0] == "path" and place[1] in paths for place in named):
                continue
            if ("checks",) not in named or not checks:
                what = ", ".join(place[-1] for place in named)
                unanswered.append((number, f"adopted, but nothing changed at {what or 'any named place'}"))
    return unanswered, adopted


def detail(unanswered):
    """The unanswered numbers with their reasons, one line each."""
    return "\n".join(f"Must fix {number}: {why}" for number, why in unanswered)


def retry_notice(unanswered):
    """The paragraph a gate retry's prompt ends with."""
    return ("## Unanswered Must fix\nThe previous attempt left these Must fix items unanswered:\n"
            f"{detail(unanswered)}\n{RULE}")


def without_design(feedback, answered):
    """FEEDBACK without the lines of the open design findings ANSWERED (ids), and without the whole section
    once no id is left; with a note not to answer them again."""
    lines, out, kept = feedback.split("\n"), [], 0
    start = None
    for line in lines:
        if line.startswith("## "):
            if start is not None and not kept:
                del out[start:]
            start, kept = (len(out) if line.startswith(DESIGN_SECTION) else None), 0
        elif start is not None:
            match = DESIGN_ITEM.match(line)
            if match and match[1] in answered:
                continue
            kept += bool(match)
        out.append(line)
    if start is not None and not kept:
        del out[start:]
    note = ("Your earlier attempt already answered these design findings; do not answer them again: "
            + ", ".join(sorted(answered)))
    return "\n".join(out).rstrip("\n") + f"\n\n{note}"
