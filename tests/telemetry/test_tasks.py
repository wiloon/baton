"""Task identity, replay, factual CI classification and filtered event coverage."""
import copy
import json
import re
import sys
from pathlib import Path
import tempfile
import time
import unittest
import uuid
from unittest.mock import patch
from alloy_bin import RequiresAlloy
from test_runner import t, OWNER
from baton.config import ROUTE_KEYS, ROUTE_ROLES, load


class TaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.store = t.Tasks(self.state)

    def test_episode_survives_ticks_binds_pr_and_resumes_after_handoff(self):
        first = self.store.ensure(123, repo='test/repo')
        self.assertEqual(first['pipeline_id'], self.store.ensure(123, repo='test/repo')['pipeline_id'])
        same = self.store.ensure(123, 456, repo='test/repo')
        self.assertEqual(first['pipeline_id'], self.store.ensure(0, 456, repo='test/repo')['pipeline_id'])
        self.store.event(same['pipeline_id'], 'handoff', 'manual', reason='manual_checks')
        self.store.event(same['pipeline_id'], 'review', 'late', verdict='pass')
        ended = t.read(self.store.path(same['pipeline_id']))
        self.assertEqual(ended['task_status'], 'planned_handoff')
        second = self.store.ensure(123, 456, repo='test/repo')
        self.assertNotEqual(first['pipeline_id'], second['pipeline_id'])
        other_repo = self.store.ensure(123, repo='acme/other')
        self.assertNotEqual(second['pipeline_id'], other_repo['pipeline_id'])

    def test_an_owner_path_gate_is_a_planned_handoff(self):
        task = self.store.ensure(321, repo='test/repo')
        self.store.event(task['pipeline_id'], 'handoff', 'paths', reason='owner_review_paths')
        self.assertEqual(t.read(self.store.path(task['pipeline_id']))['task_status'], 'planned_handoff')

    def test_fix_handoff_reasons_are_stored_and_exported(self):
        for reason in ('fix_no_commit', 'fix_unanswered'):
            with self.subTest(reason=reason):
                args = ['telemetry.py', '--state', str(self.state), 'task', 'handoff',
                        '--repo', 'test/repo', '--issue', '123', '--pr', '456',
                        '--key', reason, '--reason', reason]
                with patch.object(sys, 'argv', args), patch('builtins.print') as printed:
                    t.main()
                pipeline = printed.call_args.args[0]
                self.assertEqual(t.read(self.store.path(pipeline))['reason'], reason)
                record = next(row for p in (self.store.root / 'events').glob('*.json')
                              if (row := t.read(p))['task']['pipeline_id'] == pipeline
                              and row['event_kind'] == 'handoff')
                for payload in self.store.payloads(record):
                    self.assertEqual(attributes(payload)['reason'], reason)

    def test_an_episode_without_an_issue_records_none_and_gains_one_later(self):
        task = self.store.ensure(0, 746, repo='test/repo')
        self.assertNotIn('issue', task)
        self.store.event(task['pipeline_id'], 'handoff', 'failed', reason='fix_run_failed')
        record = next(t.read(p) for p in (self.store.root / 'events').glob('*.json') if t.read(p)['event_kind'] == 'handoff')
        for payload in self.store.payloads(record):
            keys = {a['key'] for a in payload['resourceLogs'][0]['scopeLogs'][0]['logRecords'][0]['attributes']}
            self.assertNotIn('issue', keys)
        later = self.store.ensure(0, 747, repo='test/repo')
        self.assertEqual(self.store.ensure(715, 747, repo='test/repo')['issue'], 715)
        self.assertEqual(later['pipeline_id'], self.store.ensure(0, 747, repo='test/repo')['pipeline_id'])

    def test_a_run_without_an_issue_records_none(self):
        ledger = t.Ledger(self.state)
        with patch.object(t, 'identity', return_value=OWNER), patch.object(t.subprocess, 'run', side_effect=OSError):
            run = ledger.begin('codex', 'review', 123, 60, 0, 746, 1, repo='test/repo')
        self.assertNotIn('issue', run)
        record = ledger.end(run['run_id'], 'interrupted')
        keys = {a['key'] for a in t.summary_payload(record)['resourceLogs'][0]['scopeLogs'][0]['logRecords'][0]['attributes']}
        self.assertNotIn('baton.issue', keys)
        self.assertIn('baton.pr', keys)

    def test_a_merge_after_a_handoff_ends_the_episode_merged_and_keeps_the_handoff(self):
        task = self.store.ensure(123, 456, repo='test/repo')
        pipeline = task['pipeline_id']
        self.store.event(pipeline, 'handoff', 'needs-info', reason='fix_needs_info')
        self.store.event(pipeline, 'merged', 'merged', merged_by='owner')
        merged = t.read(self.store.path(pipeline))
        self.assertEqual(merged['task_status'], 'merged')
        self.assertEqual(merged['reason'], 'fix_needs_info')
        kinds = sorted(t.read(p)['event_kind'] for p in (self.store.root / 'events').glob('*.json'))
        self.assertEqual(kinds, ['handoff', 'merged', 'started'])
        self.assertEqual(self.store.latest(456, repo='test/repo'), pipeline)
        self.assertIsNone(self.store.latest(457, repo='test/repo'))
        with self.assertRaises(ValueError):
            self.store.event(pipeline, 'merged', 'merged', merged_by='someone')

    def test_deduplication_and_outbox_recovers_state_write_failure(self):
        task = self.store.ensure(123, repo='test/repo')
        pipeline = task['pipeline_id']
        original = t.save
        def fail_task(path, value):
            if Path(path) == self.store.path(pipeline):
                raise OSError('simulated power loss')
            original(path, value)
        with patch.object(t, 'save', side_effect=fail_task):
            with self.assertRaises(OSError):
                self.store.event(pipeline, 'handoff', 'review-limit', reason='review_limit')
        self.store.event(pipeline, 'handoff', 'review-limit', reason='review_limit')
        self.assertEqual(t.read(self.store.path(pipeline))['task_status'], 'abnormal_handoff')
        self.assertEqual(len(list((self.store.root / 'events').glob('*.json'))), 2)

    def end_run(self, vendor, row):
        ledger = t.Ledger(self.state)
        with patch.object(t, 'identity', return_value=OWNER), patch.object(t.subprocess, 'run', side_effect=OSError):
            run = ledger.begin(vendor, 'review', 123, 60, 123, 456, 1, repo='test/repo')
        log = self.state / 'run.jsonl'
        log.write_text(json.dumps(row))
        return ledger.end(run['run_id'], 'success', log)

    def test_the_cost_a_claude_run_reports_stays_in_the_local_record_only(self):
        record = self.end_run('claude', {'type': 'result', 'total_cost_usd': 1.5993142,
                                         'usage': {'input_tokens': 20, 'output_tokens': 21147}})
        self.assertEqual(record['cost_usd'], 1.5993142)
        self.assertEqual(record['cost_state'], 'reported')
        row = t.summary_payload(record)['resourceLogs'][0]['scopeLogs'][0]['logRecords'][0]['attributes']
        fields = {a['key']: next(iter(a['value'].values())) for a in row}
        self.assertEqual(fields['cost_state'], 'unavailable')
        self.assertNotIn('cost_usd', fields)

    def test_a_vendor_that_reports_no_cost_has_none(self):
        record = self.end_run('grok', {'type': 'result', 'usage': {'inputTokens': 1, 'outputTokens': 2}})
        self.assertNotIn('cost_usd', record)
        self.assertEqual(record['cost_state'], 'unavailable')

    def test_runs_of_one_task_share_a_trace_with_their_own_spans(self):
        ledger = t.Ledger(self.state)
        with patch.object(t, 'identity', return_value=OWNER), patch.object(t.subprocess, 'run', side_effect=OSError):
            review = ledger.begin('codex', 'review', 123, 60, 123, 456, 1, repo='test/repo')
            fix = ledger.begin('claude', 'fix', 123, 60, 123, 456, repo='test/repo')
            other = ledger.begin('codex', 'review', 123, 60, 124, 0, repo='test/repo')
            probe = ledger.begin('codex', 'probe', 123, 60, repo='test/repo')
        self.assertEqual(review['pipeline_id'], fix['pipeline_id'])
        self.assertEqual(review['trace_id'], uuid.UUID(review['pipeline_id']).hex)
        self.assertEqual(review['trace_id'], fix['trace_id'])
        self.assertNotEqual(review['span_id'], fix['span_id'])
        self.assertNotEqual(other['trace_id'], review['trace_id'])
        self.assertNotIn('pipeline_id', probe)
        self.assertRegex(probe['trace_id'], r'^[a-f0-9]{32}$')
        # The stored record is what replays and TRACEPARENT read back.
        self.assertEqual(t.read(ledger.path(fix['run_id']))['trace_id'], review['trace_id'])

    def test_run_links_and_snapshot_missing_usage_is_not_zero(self):
        ledger = t.Ledger(self.state)
        with patch.object(t, 'identity', return_value=OWNER), patch.object(t.subprocess, 'run', side_effect=OSError):
            run = ledger.begin('codex', 'review', 123, 60, 123, 456, 1, repo='test/repo')
        log = self.state / 'run.jsonl'
        log.write_text(json.dumps({'type':'turn.completed','usage':{'input_tokens':100,'cached_input_tokens':80,'output_tokens':7}}))
        ledger.end(run['run_id'], 'success', log)
        self.assertEqual(t.summary_payload(t.read(ledger.path(run['run_id'])))['resourceLogs'][0]['scopeLogs'][0]['logRecords'][0]['attributes'][0]['key'], 'event_id')
        records = [t.read(p) for p in (self.store.root / 'events').glob('*.json')]
        record = next(r for r in records if r['event_kind'] == 'run_completed')
        event, summary = self.store.payloads(record)
        def fields(p):
            return {a['key']: next(iter(a['value'].values())) for a in p['resourceLogs'][0]['scopeLogs'][0]['logRecords'][0]['attributes']}
        row = fields(summary)
        self.assertEqual(row['pipeline_id'], run['pipeline_id'])
        self.assertEqual(row['input_tokens'], '20')
        self.assertEqual(row['incomplete_runs'], '0')
        self.assertNotIn('cache_write_tokens', row)
        with patch.object(t, 'identity', return_value=OWNER), patch.object(t.subprocess, 'run', side_effect=OSError):
            run2 = ledger.begin('codex', 'fix', 123, 60, 123, 456, repo='test/repo')
        ledger.end(run2['run_id'], 'interrupted')
        self.store.event(run['pipeline_id'], 'handoff', 'failed', reason='fix_run_failed')
        record = next(t.read(p) for p in (self.store.root / 'events').glob('*.json') if t.read(p)['event_kind']=='handoff')
        row = fields(self.store.payloads(record)[1])
        self.assertEqual(row['incomplete_runs'], '1')
        self.assertNotIn('input_tokens', row)
        self.assertNotIn('owner', json.dumps(event))

    def test_reconcile_retries_run_callback_after_terminal_commit(self):
        ledger = t.Ledger(self.state)
        with patch.object(t, 'identity', return_value=OWNER), patch.object(t.subprocess, 'run', side_effect=OSError):
            run = ledger.begin('codex', 'review', 123, 60, 123, 456, repo='test/repo')
        with patch.object(t.Tasks, 'event', side_effect=OSError):
            with self.assertRaises(OSError):
                ledger.end(run['run_id'], 'interrupted')
        ledger.reconcile()
        events = [t.read(p) for p in (self.store.root / 'events').glob('*.json')]
        self.assertEqual(sum(e['event_kind'] == 'run_completed' for e in events), 1)
        ledger.reconcile()
        self.assertEqual(len(list((self.store.root / 'events').glob('*.json'))), 2)

    def test_reconcile_reads_a_run_recorded_under_an_old_vendor_name(self):
        # Ledgers written before the cursor -> grok rename (wiloon/baton#799) keep agent "cursor";
        # a record that fails validation would fail every collection.
        ledger = t.Ledger(self.state)
        with patch.object(t, 'identity', return_value=OWNER), patch.object(t.subprocess, 'run', side_effect=OSError):
            run = ledger.begin('codex', 'dev', 123, 60, 123, 456, repo='test/repo')
        ledger.end(run['run_id'], 'success')
        path = ledger.path(run['run_id'])
        t.save(path, dict(t.read(path), agent='cursor'))
        self.store.event(run['pipeline_id'], 'review', 'r1', agent='grok', verdict='pass', round=1)
        [review] = [p for p in (self.store.root / 'events').glob('*.json') if t.read(p)['event_kind'] == 'review']
        saved = t.read(review)
        saved['attrs']['agent'] = 'cursor'
        t.save(review, saved)
        self.store.event(run['pipeline_id'], 'handoff', 'failed', reason='dev_run_failed')
        [record] = ledger.reconcile()
        self.assertEqual(record['agent'], 'grok')
        rows = []
        t.contribution_metrics(self.state, lambda name, value, labels='': rows.append((name, labels)), time.time())
        self.assertFalse([r for r in rows if 'cursor' in r[1]])
        self.assertIn(('contrib_reviews', t.label(reviewer='grok', verdict='pass')), rows)

    def test_ci_no_checks_timeout_cancel_pending_and_errors(self):
        for buckets, rc, expected in [([],0,'no_checks'), ([],2,'infra_error'),
            (['pass'],0,'pass'), (['pass'],1,'unknown'), (['fail'],1,'failure'),
            (['pending'],8,'pending'), (['cancel'],1,'cancelled'),
            (['skipping'],0,'no_checks'), (['pass'],124,'timeout'),
            (['new'],0,'unknown'), (None,1,'infra_error')]:
            checks = None if buckets is None else [{'bucket': b} for b in buckets]
            self.assertEqual(t.ci_result(checks,rc),expected)

    def test_metadata_validation_and_fingerprints(self):
        task = self.store.ensure(123, repo='test/repo')
        for attrs in ({'reason':'PRIVATE'}, {'command':'PRIVATE'}, {'round':True}, {'head_sha':'PRIVATE'}):
            with self.assertRaises(ValueError):
                self.store.event(task['pipeline_id'], 'review', 'one', **attrs)
        directory = self.state / 'bin'
        directory.mkdir()
        (directory/'run.sh').write_text('version one')
        (directory.parent/'config.toml').write_text('PRIVATE')
        before = t.fingerprints(directory)
        (directory.parent/'config.toml').write_text('PRIVATE TWO')
        after = t.fingerprints(directory)
        self.assertEqual(before['workflow_version'],after['workflow_version'])
        self.assertNotEqual(before['config_version'],after['config_version'])
        self.assertNotIn('PRIVATE',json.dumps(after))

    def test_a_changed_prompt_partial_changes_the_workflow_version(self):
        directory = self.state / 'bin'
        (directory/'partials').mkdir(parents=True)
        (directory/'run.sh').write_text('version one')
        (directory/'partials'/'checks-rules.md').write_text('rules one')
        before = t.fingerprints(directory)
        (directory/'partials'/'checks-rules.md').write_text('rules two')
        self.assertNotEqual(before['workflow_version'], t.fingerprints(directory)['workflow_version'])

    def test_verify_and_ci_fix_events_are_bounded(self):
        task = self.store.ensure(123, 456, repo='test/repo')
        pipeline = task['pipeline_id']
        self.store.event(pipeline, 'verify', 'pr:456:head:failure', ci_result='failure', duration_ms=12500)
        self.store.event(pipeline, 'ci_fix', 'pr:456:head', agent='codex', head_sha='a'*40)
        self.store.event(pipeline, 'handoff', 'verify-failed', reason='fix_verify_failed')
        records = [t.read(p) for p in (self.store.root/'events').glob('*.json')]
        verify = next(r for r in records if r['event_kind'] == 'verify')
        event, _ = self.store.payloads(verify)
        attrs = {a['key']: next(iter(a['value'].values())) for a in event['resourceLogs'][0]['scopeLogs'][0]['logRecords'][0]['attributes']}
        self.assertEqual(attrs['duration_ms'], '12500')
        self.assertEqual(attrs['ci_result'], 'failure')
        self.assertEqual(t.read(self.store.path(pipeline))['reason'], 'fix_verify_failed')
        with self.assertRaises(ValueError):
            self.store.event(pipeline, 'verify', 'bad-duration', duration_ms=-1)


    def test_a_conflict_fix_event_keeps_its_own_verdicts(self):
        pipeline = self.store.ensure(123, 456, repo='test/repo')['pipeline_id']
        outcomes = ('clean', 'resolved', 'failed', 'owner_path', 'push_failed')
        for outcome in outcomes:
            self.store.event(pipeline, 'conflict_fix', f'pr:456:{outcome}', agent='codex', head_sha='a'*40,
                             verdict=outcome)
        records = [t.read(p) for p in (self.store.root/'events').glob('*.json')]
        stored = sorted(r['attrs']['verdict'] for r in records if r['event_kind'] == 'conflict_fix')
        self.assertEqual(stored, sorted(outcomes))
        for kind, verdict in [('review', outcome) for outcome in outcomes] + [('conflict_fix', 'pass')]:
            with self.assertRaises(ValueError, msg=f'{kind} {verdict}'):
                self.store.event(pipeline, kind, f'bad:{verdict}', verdict=verdict)

    def test_the_collector_keeps_conflict_fix_events_and_their_verdicts(self):
        from baton.config import EFFORTS
        alloy = (Path(__file__).resolve().parents[2] / 'telemetry/runner.alloy').read_text()
        for attribute, values in (('requested_effort', [e for e in EFFORTS if e]), ('event_kind', t.EVENTS), ('verdict', ('pass', 'changes', 'accept', 'reject',
                'clean', 'resolved', 'failed', 'owner_path', 'push_failed'))):
            allowed = re.findall(rf'IsMatch\(attributes\["{attribute}"\], "\^\(([^)]*)\)\$"\)', alloy)
            self.assertEqual(len(allowed), 2, attribute)
            for pattern in allowed:
                self.assertEqual(set(pattern.split('|')), set(values), attribute)
        self.assertIn('conflict_fix', t.EVENTS)


class TaskAlloyTests(RequiresAlloy, unittest.TestCase):
    def test_probe_models_and_attempt_timing_survive_real_collector(self):
        from test_alloy import AlloyHarness
        record = dict(run_id='aaaaaaaa-0000-4000-8000-000000000001', trace_id='0'*32, span_id='0'*16,
                      agent='grok', role='probe', stage='probe', status='success', usage_state='complete',
                      started=1., ended=2., issue=0, pr=0, round=0,
                      requested_model='auto', actual_model='unknown', tier='heavy')
        payload = t.summary_payload(record)
        row = payload['resourceLogs'][0]['scopeLogs'][0]['logRecords'][0]
        row['attributes'] += [{'key': 'active_ms', 'value': {'intValue': '1234'}},
                              {'key': 'timing_state', 'value': {'stringValue': 'partial'}}]
        with AlloyHarness('runner') as harness:
            harness.send('logs', payload)
            deadline = time.monotonic() + 8
            while not harness.received and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue(harness.received)
            output = json.dumps(harness.received)
            for expected in ('requested_model', 'actual_model', 'auto', 'unknown', 'probe', 'active_ms', '1234', 'partial',
                             'tier', 'heavy'):
                self.assertIn(expected, output)

    def test_verify_event_survives_allowlist(self):
        from test_alloy import AlloyHarness
        with tempfile.TemporaryDirectory() as directory:
            store = t.Tasks(directory)
            task = store.ensure(123, 456, repo='test/repo')
            store.event(task['pipeline_id'], 'verify', 'pr:456:failure', ci_result='failure', duration_ms=12500)
            record = next(t.read(p) for p in (store.root/'events').glob('*.json') if t.read(p)['event_kind'] == 'verify')
            with AlloyHarness('runner') as harness:
                harness.send('logs', store.payloads(record)[0])
                deadline = time.monotonic() + 8
                while not harness.received and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertTrue(harness.received)
                output = json.dumps(harness.received)
                self.assertIn('verify', output)
                self.assertIn('12500', output)

    def test_events_and_snapshots_survive_allowlist_without_prose(self):
        from test_alloy import AlloyHarness, av, MARKER
        with tempfile.TemporaryDirectory() as directory:
            store = t.Tasks(directory)
            task = store.ensure(123, 456, repo='test/repo')
            store.event(task['pipeline_id'],'review','round:1:'+'a'*40, verdict='changes',agent='codex',round=1,head_sha='a'*40)
            event = next(t.read(p) for p in (store.root/'events').glob('*.json') if t.read(p)['event_kind']=='review')
            payloads=store.payloads(event)
            for payload in payloads:
                row=payload['resourceLogs'][0]['scopeLogs'][0]['logRecords'][0]
                row['attributes'] += [av('command',MARKER),av('reason',MARKER),av('config_version',MARKER)]
            with AlloyHarness('runner') as harness:
                for payload in payloads:
                    harness.send('logs',payload)
                deadline=time.monotonic()+8
                while len(harness.received)<2 and time.monotonic()<deadline:
                    time.sleep(.05)
                output=json.dumps(harness.received)
                self.assertEqual(len(harness.received),2)
                self.assertNotIn(MARKER,output)
                self.assertIn('baton.task_event',output)
                self.assertIn('baton.task_summary',output)
                self.assertIn(task['pipeline_id'],output)
                self.assertIn('changes',output)
                self.assertIn('a'*40,output)
                self.assertNotIn(MARKER,''.join(harness.diagnostics))


ROOT = Path(__file__).resolve().parents[2]
PROVENANCE = ('tier_source', 'tier_advised', 'tier_floored', 'tier', 'route')


def attributes(payload, signal='logs'):
    """The string attributes of the one row of a logs or traces payload."""
    if signal == 'logs':
        row = payload['resourceLogs'][0]['scopeLogs'][0]['logRecords'][0]
    else:
        row = payload['resourceSpans'][0]['scopeSpans'][0]['spans'][0]
    return {a['key']: a['value'].get('stringValue') for a in row['attributes']}


def run_record(run_id, **fields):
    """A finished dev/implement run record; FIELDS override the defaults."""
    return dict(run_id=run_id, trace_id='0' * 32, span_id='0' * 16, agent='codex', role='dev', stage='implement',
                status='success', usage_state='complete', started=1., ended=2., issue=0, pr=0, round=0, **fields)


def export_rows(harness, records):
    """Send RECORDS through both Alloy pipelines; return {path: {run_id: attributes}} as exported."""
    for record in records:
        harness.send('logs', t.summary_payload(record))
        harness.send('traces', t.run_span_payload(record))
    harness.wait(lambda: len(harness.received) >= 2 * len(records))
    rows = {'/v1/logs': {}, '/v1/traces': {}}
    for path, payload in harness.received:
        row = attributes(payload, 'logs' if path == '/v1/logs' else 'traces')
        rows[path][row['baton.run_id']] = row
    return rows


def begin_record(role, *flags):
    """The ledger record of `telemetry.py begin` of ROLE run with FLAGS, ended as a success."""
    with tempfile.TemporaryDirectory() as state, patch.object(t, 'identity', return_value=OWNER), \
            patch.object(t.subprocess, 'run', side_effect=OSError), patch.object(t.subprocess, 'Popen'), \
            patch.object(t, 'CONFIG_PATH', None):
        args = ['telemetry.py', '--runner-config', str(ROOT / 'config.example.toml'), '--state', state,
                'begin', 'codex', role, '123', '60', '7', '8', '1', '--repo', 'test/repo', *flags]
        with patch.object(sys, 'argv', args), patch('builtins.print') as printed:
            t.main()
        return t.Ledger(state).end(printed.call_args.args[0], 'success')


class SummaryContractTest(unittest.TestCase):
    def test_route_roles_are_accepted_by_the_cli_and_collector(self):
        root = Path(__file__).resolve().parents[2]
        for name, count, roles in (('runner', 2, ROUTE_ROLES), ('codex', 4, ('screenshot_review',))):
            alloy = (root / 'telemetry' / f'{name}.alloy').read_text()
            filters = re.findall(r'IsMatch\(attributes\["baton.role"\], "([^"]+)"\)', alloy)
            self.assertEqual(len(filters), count)
            for pattern in filters:
                for role in roles:
                    self.assertRegex(role, pattern)
            stages = re.findall(r'IsMatch\(attributes\["baton.stage"\], "([^"]+)"\)', alloy)
            self.assertEqual(len(stages), count)
            for pattern in stages:
                self.assertRegex('review', pattern)

        terra = load(root / 'config.example.toml').models.route('screenshot_review', 'codex').model
        models = re.findall(r'IsMatch\(attributes\["model"\], "([^"]+)"\)', alloy)
        self.assertEqual(len(models), 5)
        for pattern in models:
            self.assertRegex(terra, pattern)

        for role in ROUTE_ROLES:
            exported = attributes(t.summary_payload(begin_record(role)))
            self.assertEqual(exported['baton.role'], role)
            if role == 'screenshot_review':
                self.assertEqual(exported['baton.stage'], 'review')

    def test_every_summary_attribute_is_one_the_collector_keeps(self):
        alloy = (Path(__file__).resolve().parents[2] / 'telemetry/runner.alloy').read_text()
        kept = set(json.loads(re.search(r'keep_keys\(attributes, (\["event_id"[^\]]*\])\)', alloy).group(1)))
        record = {'run_id': 'r1', 'trace_id': '0' * 32, 'span_id': '0' * 16, 'agent': 'codex', 'role': 'review', 'status': 'success',
                  'usage_state': 'reported', 'started': 1.0, 'ended': 2.0, 'issue': 7, 'pr': 8, 'round': 2,
                  'input_tokens': 3, 'tier': 'light'}
        row = t.summary_payload(record)['resourceLogs'][0]['scopeLogs'][0]['logRecords'][0]['attributes']
        keys = {a['key'] for a in row}
        self.assertTrue({'baton.issue', 'baton.pr', 'baton.round', 'tier'} <= keys, keys)
        self.assertEqual(keys - kept, set())


class TierProvenanceTests(unittest.TestCase):
    def test_begin_stores_each_known_value(self):
        record = begin_record('dev','--tier-source', 'profile', '--tier-advised', 'light', '--tier-floored', 'standard',
                            '--tier', 'standard', '--route', 'dev_light')
        self.assertEqual({k: record[k] for k in PROVENANCE},
                         {'tier_source': 'profile', 'tier_advised': 'light', 'tier_floored': 'standard',
                          'tier': 'standard', 'route': 'dev_light'})
        self.assertEqual({k: attributes(t.summary_payload(record))[k] for k in PROVENANCE},
                         {k: record[k] for k in PROVENANCE})

    def test_begin_leaves_out_empty_and_unknown_values(self):
        record = begin_record('dev', '--tier-source', 'override', '--tier-advised', '', '--tier-floored', 'huge',
                              '--tier', 'light', '--route', 'scan_light')
        self.assertEqual({k for k in PROVENANCE if k in record}, {'tier_source', 'tier'})
        record = begin_record('dev','--tier-source', 'forced', '--route', 'screenshot_review_followup')
        self.assertEqual({k for k in PROVENANCE if k in record}, set())

    def test_an_older_row_exports_without_the_new_attributes(self):
        record = {'run_id': 'r1', 'trace_id': '0' * 32, 'span_id': '0' * 16, 'agent': 'codex', 'role': 'review',
                  'status': 'success', 'usage_state': 'reported', 'started': 1.0, 'ended': 2.0, 'tier': 'light'}
        exported = attributes(t.summary_payload(record))
        self.assertEqual(exported['tier'], 'light')
        self.assertEqual({k for k in PROVENANCE if k in exported}, {'tier'})
        self.assertEqual(attributes(t.run_span_payload(record), 'traces'), exported)

    def test_the_collector_checks_each_value_in_both_pipelines(self):
        alloy = (ROOT / 'telemetry/runner.alloy').read_text()
        for key in PROVENANCE:
            self.assertEqual(len(re.findall(rf'set\(cache\["safe"\]\["{key}"\], attributes\["{key}"\]\)', alloy)), 2, key)
        keeps = re.findall(r'keep_keys\(attributes, (\["event_id"[^\]]*\])\)', alloy)
        self.assertEqual(len(keeps), 2)
        for keep in keeps:
            self.assertTrue(set(PROVENANCE) <= set(json.loads(keep)))
        checks = {key: re.findall(rf'delete_key\(attributes, "{key}"\).*?IsMatch\(attributes\["{key}"\], "([^"]+)"\)', alloy)
                  for key in PROVENANCE}
        self.assertEqual({key: len(patterns) for key, patterns in checks.items()}, dict.fromkeys(PROVENANCE, 2))
        for pattern in checks['tier_source']:
            self.assertEqual({v for v in ('profile', 'override', 'none', 'forced', '') if re.fullmatch(pattern, v)},
                             {'profile', 'override', 'none'})
        for key in ('tier', 'tier_advised', 'tier_floored'):
            for pattern in checks[key]:
                self.assertEqual({v for v in (*t.TIERS, 'huge', '') if re.fullmatch(pattern, v)}, set(t.TIERS))
        candidates = {*(f'{r}{s}' for r in ROUTE_ROLES for s in ('', '_followup')),
                      *(f'{r}_{x}' for r in ROUTE_ROLES for x in t.TIERS)}
        for pattern in checks['route']:
            self.assertEqual({v for v in candidates if re.fullmatch(pattern, v)}, ROUTE_KEYS)


    def test_the_collector_keeps_only_known_agents_in_both_pipelines(self):
        alloy = (ROOT / 'telemetry/runner.alloy').read_text()
        patterns = re.findall(r'delete_key\(attributes, "agent"\).*?IsMatch\(attributes\["agent"\], "([^"]+)"\)', alloy)
        self.assertEqual(len(patterns), 2)
        known = {'claude', 'grok', 'grok', 'codex', 'agy'}
        for pattern in patterns:
            self.assertEqual({v for v in (*known, 'gemini', '') if re.fullmatch(pattern, v)}, known)


class TierProvenanceAlloyTests(RequiresAlloy, unittest.TestCase):
    def test_both_pipelines_export_valid_values_and_drop_invalid_ones(self):
        from test_alloy import AlloyHarness
        good = run_record('aaaaaaaa-0000-4000-8000-000000000002', tier_source='profile', tier_advised='light',
                          tier_floored='standard', tier='standard', route='dev_light')
        bad = run_record('aaaaaaaa-0000-4000-8000-000000000003', tier_source='forced', tier_advised='huge',
                         tier_floored='x', tier='y', route='scan_light')
        bad_routes = [dict(good, run_id=f'aaaaaaaa-0000-4000-8000-00000000001{i}', route=route)
                      for i, route in enumerate(('scan_light', 'screenshot_review_followup'))]
        with AlloyHarness('runner') as harness:
            sent = export_rows(harness, (good, bad, *bad_routes))
            for by_id in sent.values():
                self.assertEqual({k: by_id[good['run_id']][k] for k in PROVENANCE}, {k: good[k] for k in PROVENANCE})
                self.assertEqual({k for k in PROVENANCE if k in by_id[bad['run_id']]}, set())
                for record in bad_routes:   # only the route is invalid: the other values still pass
                    kept = {k for k in PROVENANCE if k in by_id[record['run_id']]}
                    self.assertEqual(kept, set(PROVENANCE) - {'route'}, record['route'])
