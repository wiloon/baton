"""The route tier of a step (#237, ADR 0009): a per-route record under the repository's state dir,
keyed by the episode (the issue, or the PR without one). `intake.reconcile` writes it from the saved
task profile; it holds both the advised and the floored tier of each route. `[models] tier_mode`
decides whether a step reads it (`live`) or runs `standard` (`observe`).

A step reads its tier once (`carry`) and takes it along in Runtime, so vendor selection, eligibility
checks and dispatch see the same value."""
import json

from . import notify
from .config import TIERED_ROUTES, TIERS
from .quota import atomic_json

STANDARD = "standard"
# Code review stays standard until the per-head PR-path floor of ADR 0009 is implemented: an issue
# can omit an owner-review path that the PR changes, and a light review of it is forbidden (#312).
HELD = ("review",)


def episode(issue, pr=""):
    return next((key for key in (str(issue), str(pr)) if key.isdecimal() and int(key) > 0), "")


def path(env, key):
    return env.dirs.state / f"tiers-{key}.json"


def live(env):
    return env.config.models.tier_mode == "live"


def write(env, key, record):
    """Replace the episode's record: {route: {"advised": tier, "tier": floored tier}} over the tiered routes."""
    atomic_json(path(env, key), record)


def load(env, key):
    """The episode's record as saved; raises OSError or ValueError when absent or unreadable."""
    return json.loads(path(env, key).read_text())


def stored(env, key):
    """The episode's record as saved, else None (absent or unreadable)."""
    try:
        return load(env, key)
    except (OSError, ValueError):
        return None


def read(env, key, route):
    """The recorded tier, else `standard`; reading never fails a step."""
    record = path(env, key)
    try:
        tier = load(env, key).get(route, STANDARD)
        if isinstance(tier, dict):
            tier = tier.get("tier")
        if tier not in TIERS:
            raise ValueError(f"unknown tier {tier!r} for {route}")
    except FileNotFoundError:
        return STANDARD
    except (OSError, ValueError, AttributeError) as error:
        notify.log(f"tier record {record.name} unreadable, using standard: {error}")
        return STANDARD
    return tier


def step(env, route, issue, pr=""):
    """The tier this step carries, else the recorded one (`live` only). Untiered and held routes are `standard`."""
    if route not in TIERED_ROUTES or route in HELD:
        return STANDARD
    if route in env.runtime.tiers:
        return env.runtime.tiers[route]
    key = episode(issue, pr)
    return read(env, key, route) if key and live(env) else STANDARD


def carry(env, route, issue, pr=""):
    """`env` holding the step's tier for `route`; unchanged when it holds one or has no episode."""
    if route not in TIERED_ROUTES or route in env.runtime.tiers or not episode(issue, pr):
        return env
    return env.with_runtime(tiers={**env.runtime.tiers, route: step(env, route, issue, pr)})
