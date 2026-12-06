"""Whether an open native sub-issue inherits its parent's authorization (ADR 0021 as amended by
ADR 0035). Part of the security boundary: the decision only, read-only, owner-reviewed.

The facts come from GitHub (`gh_json`) and the runner's own plan record; a fact that cannot be read
never authorizes. Listing sub-issues and creating them live elsewhere."""
import json

from . import split


def _login(user):
    return (user.get("login") or "") if isinstance(user, dict) else ""


def parent_of(gh_json, repo, child):
    """The number of CHILD's live native parent, or None when it has none or cannot be read."""
    data = gh_json("api", f"repos/{repo}/issues/{child}/parent")
    return parent_number(data, repo)


def parent_number(data, repo):
    """The number in a `/parent` answer DATA when the parent lives in REPO, else None."""
    number = data.get("number") if isinstance(data, dict) else None
    url = data.get("repository_url") if isinstance(data, dict) else None
    if type(number) is not int or (url is not None and not (
            isinstance(url, str) and url.casefold().endswith(f"/{repo.casefold()}"))):
        return None
    return number


def attached_by(gh_json, repo, child):
    """The login that last attached CHILD to a parent (timeline `parent_issue_added`), or None."""
    pages = gh_json("api", f"repos/{repo}/issues/{child}/timeline?per_page=100", "--paginate", "--slurp")
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        return None
    latest = None
    for page in pages:
        for event in page:
            if not isinstance(event, dict):
                return None
            if event.get("event") == "parent_issue_added":
                latest = event
            elif event.get("event") == "parent_issue_removed":
                latest = None
    return (_login(latest.get("actor")) or None) if latest else None


def recorded(state, repo, parent, child, marker):
    """Whether the runner's complete plan record for PARENT names CHILD as the piece MARKER says."""
    if state is None or marker is None:
        return False
    try:
        plan = json.loads(split.plan_path(state, parent).read_text())
    except (OSError, ValueError):
        return False
    if not isinstance(plan, dict):
        return False
    created = plan.get("created")
    mark_repo, mark_parent, piece = marker
    try:
        parent, child, mark_parent = int(parent), int(child), int(mark_parent)
        recorded_parent = plan.get("parent")
        recorded_parent = int(recorded_parent) if type(recorded_parent) in (int, str) else None
    except ValueError:
        return False
    return (recorded_parent == parent and plan.get("complete") is True and isinstance(created, dict)
            and mark_repo == repo and mark_parent == parent and type(created.get(piece)) is int
            and created.get(piece) == child)


def decide(gh_json, repo, state, parent, child, owner, *, author, body, parent_ready):
    """How CHILD is authorized to run under PARENT: "runner", "owner", or None (it waits).
    AUTHOR is the child's author login and BODY its body (None when unread); PARENT_READY says the
    parent's latest ready-for-agent event is the owner's."""
    if not parent_ready or body is None or parent_of(gh_json, repo, child) != parent:
        return None
    marker = split.marker_of(body)
    if "<!-- baton-split-child" in body:   # a marker in any form: only a matching record vouches for it
        return "runner" if recorded(state, repo, parent, child, marker) else None
    if not author or author.casefold() != owner.casefold():
        return None
    actor = attached_by(gh_json, repo, child)
    return "owner" if actor and actor.casefold() == owner.casefold() else None
