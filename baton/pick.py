"""Pick the vendor for a role, with the log line (migration slice 4c, #280): `vendors_pick` of
roles.sh, for the callers that moved to Python. The decision is baton.vendors.pick, which only
reads the quota module's readings (ADR 0015); this rests the item (Deferred) when no vendor can run."""

from . import session
import os

from . import notify, tiers, vendors
from .common import Deferred, Exhausted
from .config import ROLES, ROLE_ROUTE, ROUTE_ROLE


@session.scoped
def choose(env, role, current, mode, candidates, *, pr="", exclude="", issue="", other_model="", fixed_by="",
           spec_followup=False, pinned=False, avoid_author="", round_reviewer="",
           ineligible=()):
    """The vendor for ROLE. MODE: pool, contrib, review (contrib among vendors that may
    review PR), or rate (the highest burn rate, pool or extra; CURRENT is kept while it can
    run). Deferred("pool", why) when none can run."""
    env = session.resolve(env)
    state, pool = str(env.config.paths.state), list(env.config.pool())
    by, review = ("contrib", True) if mode == "review" else (mode, False)
    kwargs = dict(by=by, review=review, fixed_by=fixed_by, other_model=other_model, spec_followup=spec_followup,
                  pinned=pinned, avoid_author=avoid_author, round_reviewer=round_reviewer,
                  ineligible=tuple(ineligible))
    kwargs["pr_state"] = str(env.dirs.state)   # the repository's PR records; cooldowns and quota are global
    vendor_role = ROUTE_ROLE.get(role, role)
    kwargs["tier"] = tiers.step(env, ROLE_ROUTE.get(vendor_role, vendor_role),
                                issue or env.runtime.issue, pr or env.runtime.pr)
    allowed = set(env.config.for_role(vendor_role))
    if not allowed and vendor_role not in ROLES:
        allowed = set(env.config.declared())
    candidates = [vendor for vendor in candidates if vendor in allowed]
    if current and (current in ineligible or current in env.config.declared() and current not in allowed):
        current = ""
    # Only read the task's area (one gh call) when the role has a per-area order.
    area = vendors.task_area(env.repo.gh_repo, pr, issue) if vendors.area_keys(role, env) else ""
    result, rc = vendors.pick(state, pool, role, candidates, current, pr, exclude.split(), area=area, **kwargs)
    if rc == 75:
        raise Deferred("pool", result["reason"], lends_slot=result["lends_slot"])
    if result.get("exhausted"):
        raise Exhausted(role, result.get("reason", ""))
    vendor = result["vendor"]
    # A same-vendor fallback code review names how independent it is.
    same = (f" review_mode={result['review_mode']} model={result['review_model']}"
            if result.get("review_model") else "")
    try:
        policy = {"extra_policy": "rate-then-preference"} if mode == "rate" else {}
        notify.log("selection: " + vendors.selection_details(state, pool, candidates, vendor, role, area=area,
                                                             **policy) + same)
    except (OSError, ValueError, KeyError, TypeError):
        notify.log(f"selection: chosen={vendor} role={role} quota_details=unavailable{same}")
    if vendor != current and not result.get("silent"):
        if mode == "pool":
            notify.log(f"pool: {role} -> {vendor} (was {current}; {result['reason']})")
        else:
            prefix, was = ("rate", current or "none") if mode == "rate" else ("contrib", current)
            notify.log(f"{prefix}: {role} -> {vendor}{f' for PR #{pr}' if pr else ''} (was {was}; {result['reason']})")
    return vendor


@session.scoped
def alternates(env, role, candidates, *, ineligible=(), exclude=()):
    """The vendors that could run ROLE by configuration alone, without INELIGIBLE and EXCLUDE (which the
    live pick never runs): the same candidate rules as `choose`, availability ignored. Empty means no
    redo vendor exists (a one-vendor setup, or the others are excluded)."""
    env = session.resolve(env)
    vendor_role = ROUTE_ROLE.get(role, role)
    allowed = set(env.config.for_role(vendor_role))
    if not allowed and vendor_role not in ROLES:
        allowed = set(env.config.declared())
    kept = [vendor for vendor in candidates if vendor in allowed and vendor not in set(exclude)]
    return vendors.static_candidates(role, kept, ineligible)


@session.scoped
def all_vendors(env=None):
    env = session.resolve(env)
    return vendors.all_vendors(list(env.config.pool()), env.config.extra())
