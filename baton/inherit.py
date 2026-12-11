"""Whether an open native sub-issue inherits an ancestor's authorization (ADR 0021, ADR 0051). Part of
the security boundary: the decision only, read-only, owner-reviewed.

`decide` tests one link, a sub-issue and its direct parent. A descendant inherits only when every link
up to the issue that carries the owner's label passes; the callers walk the links (eligibility.py).
The facts come from GitHub (`gh_json`); a fact that cannot be read never authorizes. Listing sub-issues
lives elsewhere. The runner creates no sub-issues: a `baton-split-child` marker in a body is a veto."""

MAX_DEPTH = 8   # links below the labelled issue that inheritance follows: GitHub nests sub-issues eight deep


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


def legacy_marked(body):
    """Whether BODY carries a `baton-split-child` marker in any form: not owner-created (ADR 0051)."""
    return "<!-- baton-split-child" in (body or "")


def decide(gh_json, repo, parent, child, owner, *, author, body, parent_ready):
    """Whether the link from CHILD up to PARENT is owner-created: "owner", or None (CHILD waits, and so
    does everything below it). AUTHOR is the child's author login and BODY its body (None when unread);
    PARENT_READY says PARENT is authorized, by the owner's label or by its own links."""
    if not parent_ready or body is None or parent_of(gh_json, repo, child) != parent:
        return None
    if legacy_marked(body):   # inherits nothing
        return None
    if not author or author.casefold() != owner.casefold():
        return None
    actor = attached_by(gh_json, repo, child)
    return "owner" if actor and actor.casefold() == owner.casefold() else None
