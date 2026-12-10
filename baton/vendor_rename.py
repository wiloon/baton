"""Runner start and a renamed vendor (#794, ADR 0040).

When `agents.VENDOR_ALIASES` renames a vendor whose old id is no longer registered, saved work that
still names the old id is refused at start (the owner finishes it on the old version), and the
runner-wide files the next probe or run rebuilds are dropped. Nothing is migrated."""
import json
from pathlib import Path
import re
import stat

from . import agents, notify, quota
from .config import repo_dirs

CONTINUATION_KEYS = ('vendor', 'author', 'reviewer', 'reviser', 'fixer')


def pairs():
    """(old, new) for each alias whose target is registered and whose old id is not."""
    return [(old, new) for old, new in agents.VENDOR_ALIASES.items()
            if new in agents.ADAPTERS and old not in agents.ADAPTERS]


def _json(path):
    """The record's JSON, or None for anything that is not a readable regular JSON file."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _rows_name(rows, old):
    return isinstance(rows, list) and any(isinstance(row, list) and row and row[0] == old for row in rows)


def _handoff_names(record, old):
    continuation = record.get('continuation') if isinstance(record, dict) else None
    return isinstance(continuation, dict) and any(continuation.get(key) == old for key in CONTINUATION_KEYS)


def _opening_names(record, old):
    return isinstance(record, dict) and (record.get('vendor') == old or _rows_name(record.get('attempts'), old))


def _attempts_names(record, old):
    return _rows_name(record, old)


# (glob, test on the parsed record)
RECORDS = (
    ('handoff-retry-*.json', _handoff_names),
    ('handoff-waiting-*.json', _handoff_names),
    ('pr-opening-*.json', _opening_names),
    ('dev-attempts-*.json', _attempts_names),
)


def _entries(state, old):
    found = [path for kind in ('base', 'task', 'design')
             for path in state.glob(f'{old}-fix-{kind}-*') if re.fullmatch(r'\d+', path.name.rsplit('-', 1)[1])]
    for pattern, names in RECORDS:
        found += [path for path in state.glob(pattern) if names(_json(path), old)]
    return found


def refused(config):
    """One message per renamed vendor that saved work still names; read-only."""
    messages = []
    for old, _new in pairs():
        found = sorted(path for repo in config.repos
                       for path in _entries(repo_dirs(config.paths, repo).state, old))
        if found:
            messages.append(f'Saved work names renamed vendor {old} ({len(found)} entries such as {found[0]}); '
                            'finish or remove it on the old version first')
    return messages


def drop(config):
    """Remove the old id's runner-wide files, logging once per pair when any was removed."""
    state = Path(config.paths.state)
    for old, new in pairs():
        guarded = [state / f'quota-{old}.json', state / f'credential-{old}.json',
                   state / 'quota-probes' / f'{old}.json', state / f'{old}-cooldown-until',
                   state / 'vendor-leases' / old, state / 'quota-probes' / f'{old}.lock']
        lock = state / 'quota-locks' / old
        if not any(path.exists() or path.is_symlink() for path in (*guarded, lock)):
            continue   # quota.locked would create the lock file
        removed = []
        with quota.locked(state, old):
            for path in (*guarded, lock):
                if path.exists() or path.is_symlink():
                    path.unlink()
                    removed.append(path.relative_to(state).as_posix())
        if removed:
            Path(config.paths.logs).mkdir(parents=True, exist_ok=True)
            notify.log(f'vendor renamed {old} -> {new}: removed {", ".join(removed)}', config)
