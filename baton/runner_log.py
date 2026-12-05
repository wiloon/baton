"""Reading the runner log across its formats (#599).

The log is the legacy `runner.log` and, beside it, one `runner-YYYY-MM-DD.log` per local day, which
may have been compressed to `runner-YYYY-MM-DD.log.gz`. Writers of the previous release append to
`runner.log` while a newer one writes the daily files, so a reader merges every source by the
local timestamp each line carries.
"""
import gzip
from pathlib import Path
import re

DAILY = re.compile(r"runner-(\d{4}-\d\d-\d\d)\.log(\.gz)?")
STAMP = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?= )")


def _read(path):
    """The text of one source, or None when it is gone or unreadable (a gzip cut short keeps its readable head)."""
    try:
        if path.name.endswith(".gz"):
            with gzip.open(path, "rb") as file:
                chunks = []
                try:
                    while chunk := file.read(1 << 16):
                        chunks.append(chunk)
                except (OSError, EOFError):
                    pass
                return b"".join(chunks).decode(errors="replace")
        return path.read_text(errors="replace")
    except OSError:
        return None


def sources(logs):
    """The sources in tie-break order: the legacy file, then the days oldest first. A day whose plain
    file and published gzip both exist (compression has not unlinked the plain file yet) is one day:
    (plain path, gzip path or None), where the gzip is the fallback if the plain file disappears."""
    logs = Path(str(logs))
    found = {}
    try:
        entries = list(logs.iterdir())
    except OSError:
        entries = []
    for path in entries:
        if match := DAILY.fullmatch(path.name):
            plain, packed = found.get(match[1], (None, None))
            found[match[1]] = (plain, path) if match[2] else (path, packed)
    return [(logs / "runner.log", None), *(found[day] for day in sorted(found))]


def lines(logs):
    """Every line of the runner log, ordered by its embedded timestamp. Equal timestamps keep the
    order within a file, and legacy file first, then the days by date, across files. A line without
    a timestamp stays with the line before it."""
    merged = []
    for rank, (plain, packed) in enumerate(sources(logs)):
        text = _read(plain) if plain else None
        if text is None and packed:
            text = _read(packed)
        stamp = ""
        for index, line in enumerate((text or "").splitlines()):
            if match := STAMP.match(line):
                stamp = match[0]
            merged.append((stamp, rank, index, line))
    merged.sort(key=lambda item: item[:3])
    return [item[3] for item in merged]
