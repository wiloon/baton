"""The route tier of a step (#237, ADR 0009): a per-route record under the repository's state dir,
keyed by the episode (the issue, or the PR without one). `intake.reconcile` writes it from the saved
task profile; it holds both the advised and the floored tier of each route. `[models] tier_mode`
decides whether a step requests the floored tier (`live`) or `standard` (`observe`).

A step reads its tier choice once (`carry`) and takes it along in Runtime, so vendor selection, eligibility
checks and dispatch see the same value. The choice also names where the tier came from (#747)."""
from dataclasses import dataclass, replace
import json

from . import notify
from .config import TIERED_ROUTES, TIERS
from .quota import atomic_json

STANDARD = "standard"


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


@dataclass(frozen=True)
class Choice:
    """A step's tier choice (#747): where it came from and what it requests. `advised` and `floored` are
    the profile's values, empty unless `source` is `profile` and the record holds them."""
    source: str = "none"   # profile | override | none
    advised: str = ""
    floored: str = ""
    tier: str = STANDARD


NONE = Choice()


def profile_choice(env, advised, floored, tier=""):
    """A profile-driven choice: it requests the floored tier in `live`, `standard` in `observe`."""
    return Choice("profile", advised, floored, (tier or floored) if live(env) else STANDARD)


def read(env, key, route):
    """The episode's profile choice for ROUTE, else `NONE`; reading never fails a step. A legacy scalar
    record routes by its tier alone: no advised or floored value is invented."""
    record = path(env, key)
    try:
        entry = load(env, key).get(route)
        if entry is None:
            return NONE
        if not isinstance(entry, dict):
            if entry not in TIERS:
                raise ValueError(f"unknown tier {entry!r} for {route}")
            return profile_choice(env, "", "", entry)
        advised, floored = entry.get("advised"), entry.get("tier")
        if advised not in TIERS or floored not in TIERS:
            raise ValueError(f"unknown tier {floored!r} or advised {advised!r} for {route}")
    except FileNotFoundError:
        return NONE
    except (OSError, ValueError, AttributeError) as error:
        notify.log(f"tier record {record.name} unreadable, using standard: {error}")
        return NONE
    return profile_choice(env, advised, floored)


def choice(env, route, issue, pr=""):
    """The step's tier choice: the one it carries, else the recorded one. Untiered routes are `none`.
    A bare tier string in `Runtime.tiers` is a code override; carried profile choices are `Choice`s."""
    if route not in TIERED_ROUTES:
        return NONE
    if route in env.runtime.tiers:
        carried = env.runtime.tiers[route]
        return carried if isinstance(carried, Choice) else Choice("override", tier=carried)
    key = episode(issue, pr)
    return read(env, key, route) if key else NONE


def path_floor(choice, owner_paths):
    """ADR 0009's code-review floor on the PR's own changed paths (#746): a profile's `light` review
    becomes `standard` when OWNER_PATHS() lists an owner-review path or is None (the file list can't
    be read). OWNER_PATHS is called only when the step requests `light` (so never in `observe`); an
    override stays."""
    if choice.source != "profile" or choice.tier != "light" or owner_paths() == []:
        return choice
    return replace(choice, floored=STANDARD if choice.floored else "", tier=STANDARD)


def step(env, route, issue, pr=""):
    """The tier this step requests."""
    return choice(env, route, issue, pr).tier


def carry(env, route, issue, pr=""):
    """`env` holding the step's tier choice for `route`; unchanged when it holds one or has no episode."""
    if route not in TIERED_ROUTES or route in env.runtime.tiers or not episode(issue, pr):
        return env
    return env.with_runtime(tiers={**env.runtime.tiers, route: choice(env, route, issue, pr)})
