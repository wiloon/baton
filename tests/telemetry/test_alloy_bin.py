"""alloy_bin(): the one lookup every Alloy test goes through."""
import io
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alloy_bin import RequiresAlloy, alloy_bin


class AlloyBinTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(__import__('shutil').rmtree, self.dir, True)

    def fake(self, name):
        path = self.dir / name
        path.write_text('#!/bin/sh\nexit 0\n')
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return str(path)

    def env(self, **extra):
        env = {'PATH': str(self.dir)}
        env.update(extra)
        return patch.dict(os.environ, env, clear=True)

    def test_grafana_alloy_only(self):
        grafana = self.fake('grafana-alloy')
        with self.env():
            self.assertEqual(alloy_bin(), grafana)

    def test_alloy_wins_over_grafana_alloy(self):
        alloy = self.fake('alloy')
        self.fake('grafana-alloy')
        with self.env():
            self.assertEqual(alloy_bin(), alloy)

    def test_env_override_wins(self):
        self.fake('alloy')
        other = self.fake('custom-alloy')
        with self.env(ALLOY_BIN=other):
            self.assertEqual(alloy_bin(), other)

    def test_missing_binary_skips_without_ci(self):
        for ci in ({}, {'CI': ''}):
            with self.subTest(ci=ci), self.env(**ci):
                with self.assertRaises(unittest.SkipTest):
                    alloy_bin()

    def test_missing_binary_fails_in_ci(self):
        with self.env(CI='true'):
            with self.assertRaisesRegex(AssertionError, 'required in CI'):
                alloy_bin()

    def test_class_level_error_not_skip_in_ci(self):
        class Probe(RequiresAlloy, unittest.TestCase):
            def test_x(self):
                pass

        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Probe)
        with self.env(CI='true'):
            result = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.skipped, [])

    def test_class_level_skip_without_ci(self):
        class Probe(RequiresAlloy, unittest.TestCase):
            def test_x(self):
                pass

        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Probe)
        with self.env():
            result = unittest.TextTestRunner(stream=io.StringIO()).run(suite)
        self.assertEqual(len(result.skipped), 1)
        self.assertEqual(result.errors, [])
