"""The runner-wide per-vendor state paths (#868, part of #807).

One place builds the paths that rename cleanup removes for a vendor. It imports nothing from baton,
so `quota.py` can use it without a cycle through `vendor_policy`."""
from pathlib import Path


def quota_snapshot(state, vendor):
    return Path(state, f'quota-{vendor}.json')


def credential(state, vendor):
    return Path(state, f'credential-{vendor}.json')


def cooldown(state, vendor):
    return Path(state, f'{vendor}-cooldown-until')


def probe_result(state, vendor):
    return Path(state, 'quota-probes', f'{vendor}.json')


def probe_lock(state, vendor):
    return Path(state, 'quota-probes', f'{vendor}.lock')


def lease(state, vendor):
    return Path(state, 'vendor-leases', vendor)


def lock(state, vendor):
    """The quota lock; rename cleanup takes it through `quota.locked` and removes it last."""
    return Path(state, 'quota-locks', vendor)


def files(state, vendor):
    """The files rename cleanup removes for a vendor, in removal order, without the quota lock."""
    return [quota_snapshot(state, vendor), credential(state, vendor), probe_result(state, vendor),
            cooldown(state, vendor), lease(state, vendor), probe_lock(state, vendor)]
