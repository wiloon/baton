"""Offline lifecycle, usage, scheduling and fault tests; no agent calls/secrets."""
import contextlib
import fcntl
import importlib.util
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('runner_telemetry', Path(__file__).resolve().parents[2] / 'bin/telemetry.py')
t = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(t)
OWNER = {'pid': 123, 'start': '999', 'boot': 'boot-a'}


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.ledger = t.Ledger(self.state)

    def begin(self, vendor='codex'):
        with patch.object(t, 'identity', return_value=OWNER):
            return self.ledger.begin(vendor, 'review', 123, 60, 142, 168, 1, repo='test/repo')

    def live_owner(self):
        """This process as a run's owner: its real /proc identity on Linux; where there is no
        /proc (macOS), a fixed identity per pid, so the test runs there too."""
        if Path('/proc/self/stat').exists():
            return contextlib.nullcontext()
        return patch.object(t, 'identity', lambda pid, proc=None: {'pid': int(pid), 'start': '1', 'boot': 'no-proc'})

    def log(self, events):
        path = self.state / 'run.jsonl'
        path.write_text('\n'.join(json.dumps(e) for e in events))
        return path

    def test_begin_records_a_denied_retry(self):
        with patch.object(t, 'identity', return_value=OWNER):
            run = self.ledger.begin('codex', 'review', 123, 60, repo='test/repo', retry='denied')
            plain = self.ledger.begin('codex', 'review', 123, 60, repo='test/repo')
        self.assertEqual(run['retry'], 'denied')
        self.assertNotIn('retry', plain)

    def test_begin_records_only_a_known_requested_effort(self):
        with patch.object(t, 'identity', return_value=OWNER):
            for effort, kept in (('medium', True), ('xhigh', True), ('minimal', False), ('', False)):
                with self.subTest(effort=effort):
                    run = self.ledger.begin('codex', 'review', 123, 60, repo='test/repo', requested_effort=effort)
                    self.assertEqual(run.get('requested_effort'), effort if kept else None)
                    self.assertEqual('requested_effort' in run, kept)
                    for payload in (t.summary_payload(dict(run, status='success', usage_state='complete', ended=run['started'] + 1)),
                                    t.run_span_payload(dict(run, status='success', usage_state='complete', ended=run['started'] + 1))):
                        self.assertEqual('"requested_effort"' in json.dumps(payload), kept)

    def test_pid_reuse_boot_heartbeat_deadline_and_zombie(self):
        run = self.begin()
        self.assertEqual(t.health(run, identify=lambda _: OWNER), 'running')
        for owner in (dict(OWNER, start='1000'), dict(OWNER, boot='boot-b')):
            self.assertEqual(t.health(run, identify=lambda _: owner), 'interrupted')
        self.assertEqual(t.health(run, run['heartbeat'] + 181, lambda _: OWNER), 'interrupted')
        run['heartbeat'] = run['deadline'] + 1
        self.assertEqual(t.health(run, run['deadline'] + 1, lambda _: OWNER), 'interrupted')
        proc = self.state / 'proc'
        (proc / '123').mkdir(parents=True)
        (proc / 'sys/kernel/random').mkdir(parents=True)
        (proc / 'sys/kernel/random/boot_id').write_text('boot-a')
        (proc / '123/stat').write_text('123 (a name (test)) S ' + '0 ' * 18 + '999 0')
        self.assertEqual(t.identity(123, proc), OWNER)
        (proc / '123/stat').write_text('123 (zombie) Z ' + '0 ' * 18 + '999 0')
        with self.assertRaises(ProcessLookupError):
            t.identity(123, proc)

    def test_registered_adapter_run_ends_with_usage_and_model_recorded(self):
        run = self.begin('stub')
        log = self.log([{'type': 'system', 'subtype': 'init', 'model': 'stub-model-1'},
                        {'type': 'result', 'usage': {'input_tokens': 5, 'output_tokens': 3}}])
        ended = self.ledger.end(run['run_id'], 'success', log)
        self.assertEqual(ended['status'], 'success')
        self.assertEqual((ended['input_tokens'], ended['output_tokens']), (5, 3))
        self.assertEqual(ended['usage_state'], 'complete')
        self.assertEqual(ended['model'], 'stub-model-1')

    def test_spec_stage_comes_from_the_adapter(self):
        with patch.object(t, 'identity', return_value=OWNER):
            stages = {v: self.ledger.begin(v, 'spec', 123, 60, repo='test/repo')['stage']
                      for v in ('cursor', 'claude', 'codex', 'stub', 'agy')}
        self.assertEqual(stages, {'cursor': 'spec-review', 'claude': 'spec-reply',
                                  'codex': 'spec-reply', 'stub': 'spec-reply',
                                  'agy': 'spec-reply'})

    def test_reconciliation_is_terminal_and_summary_excludes_private_content(self):
        run = self.begin()
        log = self.log([{'type': 'turn.completed', 'usage': {'input_tokens': 100,
            'cached_input_tokens': 80, 'output_tokens': 7}, 'result': 'PRIVATE_MARKER'}])
        ended = self.ledger.end(run['run_id'], 'success', log)
        self.assertEqual(ended['input_tokens'], 20)
        self.assertEqual(ended['cache_read_tokens'], 80)
        self.assertEqual(ended['usage_state'], 'complete')
        self.assertEqual(self.ledger.end(run['run_id'], 'interrupted'), ended)
        self.assertNotIn('PRIVATE_MARKER', json.dumps(t.summary_payload(ended)))
        self.assertNotIn('owner', json.dumps(t.run_span_payload(ended)))
        run2 = self.begin()
        self.ledger.reconcile()  # nonexistent PID on test machine
        self.assertEqual(t.read(self.ledger.path(run2['run_id']))['status'], 'interrupted')
        self.assertEqual(self.ledger.end(run2['run_id'], 'success', log)['status'], 'interrupted')

    def test_a_cursor_reconnect_makes_its_usage_partial(self):
        result = {'type': 'result', 'usage': {'inputTokens': 10, 'cacheReadTokens': 40, 'cacheWriteTokens': 9, 'outputTokens': 1754}}
        reconnect = {'type': 'connection', 'subtype': 'reconnecting'}
        self.assertEqual(t.usage('cursor', self.log([result]), 'success')['usage_state'], 'complete')
        used = t.usage('cursor', self.log([reconnect, result]), 'success')
        self.assertEqual((used['usage_state'], used['output_tokens']), ('partial', 1754))

    def test_single_result_semantics_partial_and_unavailable_fields(self):
        fixtures = [
            ('claude', {'input_tokens': 11, 'cache_read_input_tokens': 40, 'cache_creation_input_tokens': 9, 'output_tokens': 8}, 11),
            ('cursor', {'inputTokens': 11, 'cacheReadTokens': 40, 'cacheWriteTokens': 9, 'outputTokens': 8}, 11),
            ('codex', {'input_tokens': 51, 'cached_input_tokens': 40, 'cache_write_input_tokens': 9, 'output_tokens': 8, 'reasoning_output_tokens': 3}, 11),
        ]
        for vendor, usage, expected in fixtures:
            event = {'type': 'turn.completed' if vendor == 'codex' else 'result', 'usage': usage}
            path = self.log([event])
            result = t.usage(vendor, path, 'success')
            self.assertEqual(result['input_tokens'], expected)
            self.assertEqual(result['cache_write_tokens'], 9)
            self.assertEqual(t.usage(vendor, path, 'timeout')['usage_state'], 'partial')
            self.assertEqual(t.usage(vendor, self.log([event, event]), 'success')['usage_state'], 'unavailable')
        path = self.log([{'type': 'turn.completed', 'usage': {'input_tokens': 5, 'output_tokens': True}}])
        self.assertEqual(t.usage('codex', path, 'success')['usage_state'], 'unavailable')

    def test_two_overlapping_items_are_both_reported_while_their_repositories_are_locked(self):
        config = self.state / 'config.toml'
        config.write_text((Path(__file__).resolve().parents[2] / 'config.example.toml').read_text())
        output = self.state / 'metrics.prom'
        holders = []
        with self.live_owner():
            for repo, vendor, issue in (('acme/app', 'claude', 1), ('acme/shop', 'codex', 2)):
                lock = self.state / 'repos' / repo / 'lock'
                lock.parent.mkdir(parents=True)
                holders.append(lock.open('a'))
                self.addCleanup(holders[-1].close)
                fcntl.flock(holders[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.ledger.begin(vendor, 'dev', os.getpid(), 600, issue, repo=repo)   # a live owner
            with patch.object(t, 'unit_state', return_value=(1, 1, 0)):
                t.collect(self.ledger, config, output)
        metrics = output.read_text()
        for line in ('baton_running 2', 'baton_lock_held 1', 'baton_execution_healthy 1', 'baton_state_collect_success 1'):
            self.assertIn(line + '\n', metrics)
        records = [json.loads(path.read_text()) for path in (self.state / 'telemetry' / 'runs').glob('*.json')]
        self.assertEqual(sorted((r['repo'], r['issue']) for r in records), [('acme/app', 1), ('acme/shop', 2)])

    def test_maintenance_flag_is_reported_until_it_expires(self):
        config = self.state / 'config.toml'
        config.write_text((Path(__file__).resolve().parents[2] / 'config.example.toml').read_text())
        output = self.state / 'metrics.prom'
        flag = self.state / 'maintenance'

        def collect():
            with patch.object(t, 'unit_state', return_value=(1, 1, 0)):
                t.collect(self.ledger, config, output)
            return output.read_text()

        self.assertIn('baton_maintenance_active 0\n', collect())
        expires = t.time.time() + 3600
        flag.write_text(json.dumps({'expires': expires, 'reason': 'deploy', 'id': 'x'}))
        metrics = collect()
        self.assertIn('baton_maintenance_active 1\n', metrics)
        self.assertIn(f'baton_maintenance_expires_seconds {float(expires)}\n', metrics)
        flag.write_text(json.dumps({'expires': t.time.time() - 1, 'reason': 'deploy', 'id': 'x'}))
        metrics = collect()
        self.assertIn('baton_maintenance_active 0\n', metrics)
        self.assertTrue(flag.exists(), 'telemetry must not remove the flag')
        flag.write_text('not json')
        self.assertIn('baton_maintenance_active 1\n', collect())

    def test_maintenance_start_survives_the_flag_rewrite_and_resets_with_a_new_flag(self):
        config = self.state / 'config.toml'
        config.write_text((Path(__file__).resolve().parents[2] / 'config.example.toml').read_text())
        output = self.state / 'metrics.prom'
        flag = self.state / 'maintenance'

        def since(at, token):
            flag.write_text(json.dumps({'expires': at + 3600, 'reason': 'deploy', 'id': token}))
            with patch.object(t.time, 'time', return_value=at), patch.object(t, 'unit_state', return_value=(1, 1, 0)):
                t.collect(self.ledger, config, output)
            line = next(l for l in output.read_text().splitlines() if l.startswith('baton_maintenance_since_seconds '))
            return float(line.split()[1])

        self.assertEqual(since(1000.0, 'a'), 1000.0)
        self.assertEqual(since(1600.0, 'a'), 1000.0)   # `on --wait` rewrote the expiry, same id
        flag.unlink()
        with patch.object(t, 'unit_state', return_value=(1, 1, 0)):
            t.collect(self.ledger, config, output)
        self.assertIn('baton_maintenance_since_seconds 0\n', output.read_text())
        self.assertEqual(since(5000.0, 'a'), 5000.0)   # a later episode starts its own count

    def test_serve_inactive_since_is_reported_only_while_serve_is_down(self):
        config = self.state / 'config.toml'
        config.write_text((Path(__file__).resolve().parents[2] / 'config.example.toml').read_text())
        output = self.state / 'metrics.prom'
        with patch.object(t, 'inactive_since', return_value=1234.0) as since:
            with patch.object(t, 'unit_state', return_value=(1, 1, 0)):
                t.collect(self.ledger, config, output)
            self.assertIn('baton_serve_inactive_since_seconds 0\n', output.read_text())
            since.assert_not_called()
            with patch.object(t, 'unit_state', return_value=(1, 0, 0)):
                t.collect(self.ledger, config, output)
        metrics = output.read_text()
        self.assertIn('baton_serve_inactive_since_seconds 1234.0\n', metrics)
        self.assertIn('baton_state_collect_success 1\n', metrics)
        with patch.object(t.subprocess, 'run', side_effect=OSError):
            self.assertTrue(math.isnan(t.inactive_since('baton-serve.service')))

    def test_build_info_names_the_checkout_release(self):
        config = self.state / 'config.toml'
        config.write_text((Path(__file__).resolve().parents[2] / 'config.example.toml').read_text())
        output = self.state / 'metrics.prom'
        with patch.object(t, 'release', return_value='v0.1.94'), patch.object(t, 'unit_state', return_value=(1, 1, 0)):
            t.collect(self.ledger, config, output)
        self.assertIn('baton_build_info{version="v0.1.94"} 1\n', output.read_text())
        repo = self.state / 'repo'
        repo.mkdir()
        for cmd in (['init', '-q'], ['-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'x'],
                    ['tag', 'v9.9.9']):
            subprocess.run(['git', '-C', str(repo), *cmd], check=True)
        self.assertEqual(t.release(repo), 'v9.9.9')
        self.assertEqual(t.release(self.state / 'missing'), 'unknown')

    def test_settings_runtime_caps_no_cap_and_invalid_reads(self):
        config = self.state / 'config.toml'
        config.write_text((Path(__file__).resolve().parents[2] / 'config.example.toml').read_text())
        self.assertEqual(t.settings(config), [0, None, None, None])
        config.write_text(config.read_text().replace('paused = false', 'paused = true'))
        self.assertEqual(t.settings(config), [1, None, None, None])
        config.write_text('PAUSED=not-a-number')
        with self.assertRaises(ValueError):
            t.settings(config)

    def test_midnight_refresh_and_unknowns_do_not_look_disabled(self):
        config = self.state / 'config.toml'
        config.write_text((Path(__file__).resolve().parents[2] / 'config.example.toml').read_text())
        today = t.dt.datetime.now().strftime('%Y-%m-%d')
        (self.state / ('codex-runs-' + today)).write_text('4')
        (self.state / 'codex-runs-2000-01-01').write_text('99')
        output = self.state / 'metrics.prom'
        with patch.object(t, 'unit_state', return_value=(0, 0, 0)):
            t.collect(self.ledger, config, output)
        metrics = output.read_text()
        self.assertIn('baton_runs_today{agent="codex"} 4', metrics)
        self.assertIn('baton_timer_enabled 0', metrics)
        self.assertIn('baton_state_collect_success 1', metrics)
        (self.state / ('codex-runs-' + today)).unlink()
        with patch.object(t, 'unit_state', return_value=(0, 0, 0)):
            t.collect(self.ledger, config, output)
        self.assertIn('baton_runs_today{agent="codex"} 0', output.read_text())
        with patch.object(t, 'unit_state', side_effect=OSError):
            t.collect(self.ledger, config, output)
        self.assertIn('baton_timer_enabled NaN', output.read_text())
        self.assertIn('baton_state_collect_success 0', output.read_text())
        self.assertEqual(output.stat().st_mode & 0o777, 0o644)

    def collect(self, units):
        """The metrics of one collection, with systemctl answering from UNITS."""
        config = self.state / 'config.toml'
        config.write_text((Path(__file__).resolve().parents[2] / 'config.example.toml').read_text())
        output = self.state / 'metrics.prom'
        real = t.subprocess.run

        def run(argv, **kwargs):
            if argv[:3] != ['systemctl', '--user', 'show']:
                return real(argv, **kwargs)
            return t.subprocess.CompletedProcess(argv, 0, stdout=units[argv[3]])
        with patch.object(t.subprocess, 'run', run):
            t.collect(self.ledger, config, output)
        return output.read_text().splitlines()

    LOADED = 'LoadState=loaded\nUnitFileState=enabled\nActiveState=active\nActiveEnterTimestampMonotonic=1000000\n'
    ABSENT = 'LoadState=not-found\nUnitFileState=\nActiveState=inactive\nActiveEnterTimestampMonotonic=0\n'

    def test_the_supervisor_unit_and_serve_json_are_exported(self):
        (self.state / 'serve.json').write_text(json.dumps(
            {'pid': 7, 'heartbeat': 1234.5, 'running': ['acme/app', 'acme/shop']}))
        metrics = self.collect({'baton.timer': self.LOADED, 'baton-serve.service': self.LOADED})
        for line in ('baton_serve_heartbeat_seconds 1234.5', 'baton_serve_running_children 2',
                     'baton_serve_enabled 1', 'baton_serve_active 1', 'baton_state_collect_success 1'):
            self.assertIn(line, metrics)
        since = next(float(m.split()[1]) for m in metrics if m.startswith('baton_serve_active_since_seconds '))
        self.assertGreater(since, 0)

    def test_a_host_without_the_supervisor_reports_zero_and_stays_healthy(self):
        metrics = self.collect({'baton.timer': self.LOADED, 'baton-serve.service': self.ABSENT})
        for line in ('baton_serve_heartbeat_seconds NaN', 'baton_serve_running_children NaN',
                     'baton_serve_enabled 0', 'baton_serve_active 0', 'baton_serve_active_since_seconds 0',
                     'baton_state_collect_success 1'):
            self.assertIn(line, metrics)

    def test_an_unreadable_serve_json_or_unit_is_unknown(self):
        units = {'baton.timer': self.LOADED, 'baton-serve.service': 'LoadState=error\n'}
        for text in ('{', '[]', '{"heartbeat": "now", "running": []}', '{"heartbeat": 1, "running": 2}'):
            (self.state / 'serve.json').write_text(text)
            metrics = self.collect(units)
            for line in ('baton_serve_heartbeat_seconds NaN', 'baton_serve_running_children NaN',
                         'baton_serve_enabled NaN', 'baton_serve_active NaN', 'baton_timer_active 1',
                         'baton_state_collect_success 0'):
                self.assertIn(line, metrics)

    def test_delivery_retries_stable_identity_and_ack(self):
        run = self.begin()
        ended = self.ledger.end(run['run_id'], 'interrupted')
        requests = []
        @contextlib.contextmanager
        def sink(request, **_):
            requests.append(json.loads(request.data))
            class Response:
                status = 200
                def read(self): return b'{}'
            yield Response()
        with patch.object(t.urllib.request, 'urlopen', side_effect=OSError):
            with self.assertRaises(OSError):
                self.ledger.flush([ended])
        with patch.object(t.urllib.request, 'urlopen', sink):
            self.ledger.flush([ended])
            self.ledger.flush([ended])
        self.assertEqual(len(requests), 2)  # one summary and one run span
        self.assertEqual(requests[0], t.summary_payload(ended))

@unittest.skipUnless(__import__('shutil').which(__import__('os').environ.get('ALLOY_BIN', 'alloy')), 'Alloy executable required')
class RunnerAlloyTests(unittest.TestCase):
    def test_runner_policy_keeps_summary_and_trace_but_drops_content(self):
        from test_alloy import AlloyHarness, av, MARKER, HOST
        record = dict(run_id='12345678-1234-1234-1234-123456789abc',
            trace_id='1234567890abcdef1234567890abcdef', span_id='1234567890abcdef',
            agent='codex', role='review', status='success', usage_state='complete',
            issue=142, pr=168, round=1, started=1700000000, ended=1700000001,
            input_tokens=12, output_tokens=3, requested_effort='medium')
        logs, traces = t.summary_payload(record), t.run_span_payload(record)
        bad = dict(record, run_id='12345678-1234-1234-1234-123456789abd', requested_effort='minimal')
        bad_logs, bad_traces = t.summary_payload(bad), t.run_span_payload(bad)
        for data, group, scope, rows in ((logs, 'resourceLogs', 'scopeLogs', 'logRecords'),
                                          (traces, 'resourceSpans', 'scopeSpans', 'spans')):
            resource = data[group][0]
            resource['resource']['attributes'].append(av('private', MARKER))
            resource[scope][0]['scope']['name'] = MARKER
            row = resource[scope][0][rows][0]
            row['attributes'] += [av('private', MARKER), av('cost_state', MARKER)]
        traces['resourceSpans'][0]['scopeSpans'][0]['spans'][0].update(
            name=MARKER, status={'message': MARKER},
            events=[{'name': MARKER, 'attributes': [av('private', MARKER)], 'timeUnixNano': '1700000000000000000'}])
        with AlloyHarness('runner') as harness:
            harness.send('logs', logs)
            harness.send('traces', traces)
            harness.send('logs', bad_logs)
            harness.send('traces', bad_traces)
            import time
            deadline = time.monotonic() + 8
            while len(harness.received) < 4 and time.monotonic() < deadline:
                time.sleep(.05)
            output = json.dumps(harness.received)
            self.assertNotIn(MARKER, output)
            self.assertIn(record['run_id'], output)
            self.assertIn('baton.run_summary', output)
            self.assertIn('baton.run', output)
            self.assertNotIn(MARKER, ''.join(harness.diagnostics))
            self.assertEqual(len(harness.received), 4)
            self.assertEqual(output.count('"requested_effort"'), 2)   # the summary and the span of the valid run
            self.assertEqual(output.count(json.dumps(av('requested_effort', 'medium'))), 2)
            self.assertNotIn('minimal', output)
            self.assertIn(json.dumps(av('host.name', HOST)), output)


if __name__ == '__main__':
    unittest.main()
