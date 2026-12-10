"""The one lookup of the Alloy executable for the telemetry tests."""
import os
import shutil
import unittest


def alloy_bin() -> str:
    """$ALLOY_BIN, else `alloy`, else `grafana-alloy` (Arch's name) on PATH.

    Without one: skip, or fail when CI is set (a CI run must not skip silently).
    """
    override = os.environ.get('ALLOY_BIN')
    names = ([override] if override else []) + ['alloy', 'grafana-alloy']
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    if os.environ.get('CI'):
        raise AssertionError('Alloy executable required in CI: set ALLOY_BIN or put alloy/grafana-alloy on PATH')
    raise unittest.SkipTest('Alloy executable required')


class RequiresAlloy:
    """Mixin for test classes that run Alloy: skip (or error in CI) at class level."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        alloy_bin()
