"""Public retrospective command with a real temporary ledger and tool-free fake CLI."""
from dataclasses import replace
import fcntl
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import time
import uuid

import pytest

from baton import capacity, config, retrospectives as retro
from baton import retrospective_analyst
from baton.credentials import CredentialError
from baton.retrospective_evidence import Ledger, digest, markdown, subject
from conftest import after_midnight, in_flight, runner_log

ROOT = Path(__file__).resolve().parents[1]


def put(state, kind, name, value):
    path = state / 'telemetry' / kind / (name + '.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))
    return path


def seed(state, status='merged', repo='acme/app', issue=1):
    pipe = str(uuid.uuid4())
    started = time.time() - 1000
    task = dict(repo=repo, pipeline_id=pipe, pr=2, task_status=status,
                reason='none', started=started, ended=started+200, updated=started+210, sequence=3,
                workflow_version='a'*64, config_version='b'*64, **({} if issue is None else dict(issue=issue)))
    put(state, 'tasks', pipe, task)
    run_id = str(uuid.uuid4())
    run = dict(run_id=run_id, repo=repo, pipeline_id=pipe, role='dev', stage='implement', agent='claude',
               status='success', started=started, ended=started+100, requested_model='requested-model',
               actual_model='actual-model', input_tokens=10, cache_read_tokens=100, cache_write_tokens=20,
               output_tokens=5, reasoning_tokens=3, usage_state='complete', workflow_version='c'*64,
               prompt='PRIVATE_RAW_PROMPT', tool_output='PRIVATE_TOOL_OUTPUT')
    put(state, 'runs', run_id, run)
    put(state, 'attempts', pipe, dict(pipeline_id=pipe, started=started, ended=started+210, result=0))
    return pipe


FAKE_CLAUDE = '''#!PYTHON
import json, os, pathlib, sys, time
root = pathlib.Path(__file__).parent
vendor = 'grok' if pathlib.Path(__file__).name == 'grok' else pathlib.Path(__file__).name
if '--version' in sys.argv:
    print('2.1.100 (Claude Code)')
    sys.exit(0)
prompt = sys.stdin.read()
files = {}
for path in pathlib.Path.cwd().rglob('*'):
    rel = str(path.relative_to(os.getcwd()))
    files[rel] = ['link', os.readlink(path)] if path.is_symlink() else ['dir'] if path.is_dir() else ['file', path.read_text()]
with (root/'calls').open('a') as f:
    f.write(json.dumps(dict(vendor=vendor, args=sys.argv[1:], prompt=prompt, cwd=os.getcwd(), env=dict(os.environ), files=files))+'\\n')
plan = json.loads((root/'plan.json').read_text()) if (root/'plan.json').exists() else {}
if plan.get('stderr'):
    print(plan['stderr'],file=sys.stderr)
if plan.get('sleep'):
    time.sleep(plan['sleep'])
if plan.get('flood'):
    print('x'*plan['flood'])
    sys.exit(0)
if plan.get('late'):
    path = pathlib.Path(plan['late'])
    row = json.loads(path.read_text())
    row['output_tokens'] = row.get('output_tokens',0)+1
    path.write_text(json.dumps(row))
reply = plan.get('reply', json.dumps(dict(summary='No actionable finding.', hypotheses=[])))
if plan.get('quota_event'):
    print(json.dumps(plan['quota_event']))
if plan.get('tool'):
    print(json.dumps(dict(type='tool_call',tool='read_file')))
if vendor == 'codex':
    print(json.dumps(dict(type='turn_context', payload={'model':plan.get('actual','gpt-6.1-sol')})))
    print(json.dumps(dict(type='item.completed', item={'type':'agent_message','text':reply})))
    print(json.dumps(dict(type='turn.completed', usage={'input_tokens':24,'cached_input_tokens':20,'output_tokens':3})))
else:
    usage = dict(input_tokens=4, cache_read_input_tokens=20, cache_creation_input_tokens=0, output_tokens=3)
    if vendor == 'grok':
        print(json.dumps(dict(type='system', subtype='init', model=plan.get('actual','grok-4.7'))))
    print(json.dumps(dict(type='result', subtype='success', result=reply, usage=usage,
        modelUsage={plan.get('actual','claude-opus-test'): {}} if vendor=='claude' else {},
        total_cost_usd=0.01,
        **({'model': plan.get('actual','stub-1')} if vendor=='stub-agent' else {}))))
sys.exit(plan.get('rc',0))
'''


@pytest.fixture
def host(tmp_path, monkeypatch):
    state = tmp_path / 'state'
    state.mkdir()
    cli = tmp_path / 'bin'
    cli.mkdir()
    for executable in ('claude', 'codex', 'grok', 'stub-agent'):
        (cli/executable).write_text(FAKE_CLAUDE.replace('PYTHON', sys.executable))
        (cli/executable).chmod(0o755)
    (cli/'timeout').write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
    (cli/'timeout').chmod(0o755)
    monkeypatch.setenv('PATH', str(cli)+os.pathsep+os.environ['PATH'])
    monkeypatch.setenv('GH_TOKEN', 'PRIVATE_SECRET')
    monkeypatch.setenv('BATON_TELEMETRY_ITEM', 'PRIVATE_ITEM')
    monkeypatch.setenv('OTEL_RESOURCE_ATTRIBUTES', 'PRIVATE_OTEL')
    c = config.load(ROOT/'config.example.toml')
    vendors = tuple(v for v in c.vendors if v.id == 'claude')
    caps = tuple((v.id, v.cap) for v in vendors)
    c = replace(c, vendors=vendors, paths=replace(c.paths, state=state, logs=tmp_path/'logs'),
                environment=replace(c.environment, path_prefix=()),
                retrospectives=replace(c.retrospectives, enabled=True),
                quota=replace(c.quota, vendor_pool=('claude',), vendor_extra=(), caps=caps))
    now = time.time()
    (state/'credential-claude.json').write_text(json.dumps(dict(result='authenticated', observed_at=now)))
    (state/'quota-claude.json').write_text(json.dumps(dict(observed_at=now, windows={
        'five_hour':dict(used=0.1, observed_at=now, resets_at=now+10000),
        'seven_day':dict(used=0.1, observed_at=now, resets_at=now+10000)})))
    class Host:
        config, root, output, bin = c, state/'retrospectives', state/'retrospectives/reports', cli
        logs = tmp_path/'logs'
        def run(self, **kwargs):
            return retro.run(self.config, state, self.root, self.output, **kwargs)
        def calls(self):
            return [json.loads(s) for s in (cli/'calls').read_text().splitlines()] if (cli/'calls').exists() else []
        def plan(self, **kwargs):
            (cli/'plan.json').write_text(json.dumps(kwargs))
        def report(self, pipe):
            paths = list(self.output.glob(f'*/{pipe}/current.json'))
            pointer = json.loads(paths[0].read_text())
            return json.loads((paths[0].parent/pointer['generation']/'report.json').read_text())
    host = Host()
    host.state = state
    return host


def test_public_command_evidence_only_and_deduplication(host, capsys):
    pipe = seed(host.state)
    args = ['--config', str(ROOT/'config.example.toml'), '--state', str(host.state), 'catch-up']
    assert retro.main(args) == 0
    first = json.loads(capsys.readouterr().out.splitlines()[0])
    assert first['state'] == 'not_configured'
    report = host.report(pipe)
    assert report['evidence']['usage']['input_tokens']['value'] == 10
    assert report['evidence']['usage']['cache_read_tokens']['value'] == 100
    assert report['evidence']['vendor_totals']['claude']['fresh'] == 30
    assert report['evidence']['usage']['output_tokens']['value'] == 5
    assert report['evidence']['versions']['workflow_version'] == ['a'*64, 'c'*64]
    assert report['evidence']['timing']['timing_state'] == 'complete'
    assert retro.main(args) == 0
    # Steady-state catch-up prints one summary line, not a line per episode.
    assert json.loads(capsys.readouterr().out) == dict(state='summary', counts={'unchanged': 1})
    assert len(list(host.output.glob('**/report.json'))) == 1
    assert not host.calls()


@pytest.mark.parametrize('issue', [None, 0])
def test_an_episode_without_an_issue_is_grouped_by_its_pr(host, issue):
    pipe = seed(host.state, issue=issue)
    host.run()
    report = host.report(pipe)
    assert subject(report['evidence']['task']) == ('pr', 2)
    text = markdown(report)
    assert 'Issue: unknown; PR: #2' in text and '#0' not in text
    assert subject(dict(issue=715, pr=2)) == ('issue', 715)


def test_analyst_runs_once_separate_usage_and_no_raw_content(host):
    pipe = seed(host.state)
    source = {p:p.read_bytes() for p in (host.state/'telemetry').rglob('*.json')}
    assert host.run()[0]['state'] == 'success'
    report = host.report(pipe)
    assert report['analysis_attempts'][0]['usage']['input_tokens'] == 4
    assert report['analysis_attempts'][0]['actual_model'] == 'claude-opus-test'
    assert report['evidence']['usage']['input_tokens']['value'] == 10
    assert report['assessment']['hypotheses'] == []
    call = host.calls()[0]
    assert all(s not in call['prompt'] for s in ('PRIVATE_RAW_PROMPT', 'PRIVATE_TOOL_OUTPUT', 'PRIVATE_SECRET'))
    assert call['env']['GH_TOKEN'] == 'invalid'
    assert 'BATON_TELEMETRY_ITEM' not in call['env'] and 'OTEL_RESOURCE_ATTRIBUTES' not in call['env']
    assert call['env']['BATON_INVOCATION_KIND'] == 'retrospective'
    assert '--tools' in call['args'] and call['args'][call['args'].index('--tools')+1] == ''
    assert '--strict-mcp-config' in call['args'] and '--disable-slash-commands' in call['args']
    assert str(host.root) in call['cwd']
    assert host.run()[0]['state'] == 'unchanged'
    assert len(host.calls()) == 1 and len(list(host.output.glob('**/report.json'))) == 2 # evidence + analysis
    assert all(p.read_bytes() == raw for p,raw in source.items())


@pytest.mark.parametrize('status', ['planned_handoff', 'abnormal_handoff'])
def test_handoffs_are_eligible(host, status):
    pipe = seed(host.state, status)
    assert host.run()[0]['state'] == 'success'
    assert host.report(pipe)['evidence']['task']['task_status'] == status


def test_active_running_unknown_and_settling_are_deferred(host):
    pipe = seed(host.state, 'active')
    assert host.run()[0]['reason'] == 'active_episode'
    path = host.state/'telemetry/tasks'/f'{pipe}.json'
    task = json.loads(path.read_text());task['task_status']='merged';path.write_text(json.dumps(task))
    runpath = next((host.state/'telemetry/runs').glob('*.json'))
    run = json.loads(runpath.read_text()); run['status']='running';runpath.write_text(json.dumps(run))
    assert host.run()[0]['reason'] == 'attached_invocation_running'
    run['status']='success';runpath.write_text(json.dumps(run))
    attempt = host.state/'telemetry/attempts'/f'{pipe}.json'
    attempt.unlink()
    assert host.run()[0]['reason'] == 'attempt_completion_unknown'
    put(host.state, 'attempts', pipe, dict(pipeline_id=pipe, started=task['started'], ended=time.time(), result=0))
    assert host.run()[0]['reason'] == 'evidence_settling'
    assert not host.calls()


def test_outbox_replays_terminal_state_without_source_mutation(host):
    pipe = seed(host.state, 'active')
    path = host.state/'telemetry/tasks'/f'{pipe}.json'
    task = json.loads(path.read_text())
    terminal = dict(task, task_status='merged', sequence=task['sequence']+1)
    put(host.state, 'events', 'terminal', dict(event_id='terminal', event_kind='merged', timestamp=task['ended'], task=terminal, attrs={}))
    assert host.run()[0]['state'] == 'success'
    assert json.loads(path.read_text())['task_status'] == 'active'


def test_repositories_episodes_and_workload_concurrency(host):
    a=seed(host.state)
    b=seed(host.state, repo='acme/other')
    c=seed(host.state) # same issue, another episode
    seed(host.state, 'active', issue=99)
    with (host.state/'lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with in_flight(host.state, 'codex'):
            result=host.run(pipeline=a)
    assert result[0]['state']=='success'
    assert host.run(repo='acme/other')[0]['pipeline_id']==b
    assert host.run(pipeline=c)[0]['state']=='success'
    assert len(host.calls())==3


def test_late_evidence_revises_and_retains_reports(host):
    pipe=seed(host.state)
    host.run()
    before=host.report(pipe)['source_digest']
    runpath=next((host.state/'telemetry/runs').glob('*.json'))
    row=json.loads(runpath.read_text());row['output_tokens']=9;runpath.write_text(json.dumps(row))
    host.run()
    after=host.report(pipe)
    assert after['source_digest']!=before
    assert after['evidence']['usage']['output_tokens']['value']==9
    assert len(list(host.output.glob('**/report.json')))==4
    assert len(host.calls())==2


def test_evidence_changed_during_analysis_is_not_committed_as_current(host):
    pipe=seed(host.state)
    runpath=next((host.state/'telemetry/runs').glob('*.json'))
    host.plan(late=str(runpath))
    assert host.run()[0]['reason']=='evidence_changed'
    assert host.report(pipe)['analysis_state']=='deferred'
    host.plan()
    assert host.run()[0]['state']=='success'
    assert len(host.calls())==2


@pytest.mark.parametrize('plan,limits,expected', [({'reply':'not json'},{},'malformed'),
    ({'reply':json.dumps({'summary':'x','hypotheses':[{'evidence_refs':['invented']} ]})},{},'malformed'),
    ({'sleep':2},{'timeout_seconds':1},'timeout'), ({'flood':200000},{},'output_limit'),
    ({'rc':1},{},'vendor_failure')])
def test_analyst_failure_preserves_evidence_and_usage(host, plan, limits, expected):
    pipe=seed(host.state)
    host.config=replace(host.config, retrospectives=replace(host.config.retrospectives, **limits))
    host.plan(**plan)
    result=host.run()[0]
    assert result['state']=='failed' and result['reason']==expected
    report=host.report(pipe)
    assert report['evidence']['usage']['input_tokens']['value']==10
    if expected in ('malformed','vendor_failure'):
        assert report['analysis_attempts'][0]['usage']['input_tokens']==4
    else:
        assert report['analysis_attempts'][0]['usage']['usage_state']=='unavailable'


def test_retry_limits_daily_budget_and_explicit_reset(host):
    pipe=seed(host.state)
    host.plan(reply='invalid')
    host.run();host.run()
    assert host.run()[0]['reason']=='revision_attempts_exhausted'
    assert len(host.calls())==2
    host.plan()
    assert host.run(pipeline=pipe,retry=True)[0]['state']=='success'
    other=seed(host.state)
    assert host.run(pipeline=other)[0]['reason']=='daily_budget'
    assert len(host.calls())==3


def test_capacity_pause_credentials_quota_and_activation_budget(host):
    pipe=seed(host.state)
    host.root.mkdir()
    pause=host.root/'paused';pause.touch()
    assert host.run()[0]['reason']=='retrospectives_paused'
    assert host.report(pipe)['evidence']['task']['pipeline_id']==pipe
    pause.unlink()
    with in_flight(host.state,'claude'):
        assert host.run()[0]['reason']=='vendor_capacity'
    (host.state/'credential-claude.json').unlink()
    assert host.run()[0]['reason']=='credential_unavailable'
    assert not host.calls()


def test_worker_concurrency_and_crash_ambiguity(host):
    pipe=seed(host.state)
    with retro.worker_lock(host.root):
        assert host.run()[0]['state']=='busy'
    host.plan(reply='invalid')
    host.run()
    path=next((host.root/'attempts').glob('*.json'))
    row=json.loads(path.read_text());row['state']='started';path.write_text(json.dumps(row))
    assert host.run()[0]['reason']=='ambiguous_attempt_pending'
    row=json.loads(path.read_text());row['deadline']=time.time()-10;path.write_text(json.dumps(row))
    host.plan()
    assert host.run()[0]['state']=='success'
    assert host.report(pipe)['analysis_attempts'][0]['state']=='ambiguous'
    assert len(host.calls())==2


def test_partial_usage_and_postmerge_remain_explicit(host):
    pipe=seed(host.state)
    put(host.state,'runs','missing',dict(run_id='missing',pipeline_id=pipe,repo='acme/app',role='review',stage='review',
        agent='codex',status='interrupted',started=time.time()-1000,ended=time.time()-900,usage_state='unavailable'))
    host.run()
    report=host.report(pipe)
    assert report['evidence']['usage']['input_tokens']['state']=='partial'
    assert report['evidence']['usage']['input_tokens']['reported_runs']==1
    assert report['evidence']['usage']['cost_usd']['value'] is None
    assert report['evidence']['runs'][0]['actual_model'] in ('actual-model','unknown')
    put(host.state,'postmerge',pipe,dict(checked_at=time.time()-400,reverts=1,issues=0,final=False))
    host.run()
    assert host.report(pipe)['evidence']['postmerge']['reverts']==1


def test_configuration_validation_and_help(tmp_path):
    baseline=(ROOT/'config.example.toml').read_text()
    for bad in ('timeout_seconds = 601','input_chars = 20001','daily_calls = 0','model = "bad value"'):
        key=bad.split(' = ')[0]
        import re
        source=tmp_path/'config.toml'
        source.write_text(re.sub(r'^'+key+r' = .*$',bad,baseline,flags=re.M))
        with pytest.raises(config.ConfigError):
            config.load(source)
    result=subprocess.run([sys.executable,'-m','baton.retrospectives','--help'],capture_output=True,text=True)
    assert result.returncode==0 and 'catch-up' in result.stdout


def test_public_command_analyst_success_and_bounded_hypothesis(host, capsys):
    pipe = seed(host.state)
    source = host.state.parent/'config.toml'
    text = (ROOT/'config.example.toml').read_text().replace('enabled = false','enabled = true')
    text = text.replace('path_prefix = ["~/.local/share/mise/shims", "~/.local/bin"]','path_prefix = '+json.dumps([str(host.bin)]))
    source.write_text(text)
    host.plan(reply=json.dumps(dict(summary='Investigate repeated work.', hypotheses=[dict(
        evidence_refs=['usage','quality'], confidence='low', proposed_change='Try a smaller context.',
        expected_benefit='Reduce uncached input.', validation_plan='Compare fixed tasks and reject if quality falls.') ])))
    args=['--config',str(source),'--state',str(host.state),'--repo','acme/app','episode',pipe]
    assert retro.main(args)==0
    assert json.loads(capsys.readouterr().out)['state']=='success'
    assert host.report(pipe)['assessment']['hypotheses'][0]['evidence_refs']==['usage','quality']
    assert len(host.calls()[0]['prompt']) <= 20000
    assert retro.main(args)==0
    assert json.loads(capsys.readouterr().out)['state']=='unchanged'


def test_activation_limit_and_quota_defer_without_spending(host):
    seed(host.state);seed(host.state)
    results=host.run()
    assert sorted(r['state'] for r in results)==['deferred','success']
    assert next(r for r in results if r['state']=='deferred')['reason']=='activation_budget'
    assert len(host.calls())==1
    (host.state/'claude-cooldown-until').write_text(str(int(time.time()+1000)))
    assert any(r.get('reason')=='vendor_cooldown' for r in host.run())
    (host.state/'claude-cooldown-until').unlink()
    path=host.state/'quota-claude.json'
    row=json.loads(path.read_text());row['windows']['five_hour']['used']=1;path.write_text(json.dumps(row))
    assert any(r.get('reason')=='quota_exhausted' for r in host.run())
    row['windows']['five_hour']['observed_at']=0;path.write_text(json.dumps(row))
    assert any(r.get('reason')=='quota_stale' for r in host.run())
    assert len(host.calls())==1


def test_report_publication_crash_reuses_saved_assessment(host, monkeypatch):
    pipe=seed(host.state)
    original=retro.atomic
    def fail_completed_marker(path,value):
        if path.name=='current.json' and value.get('analysis_state')=='success':
            raise OSError('simulated marker write failure')
        return original(path,value)
    with monkeypatch.context() as m:
        m.setattr(retro,'atomic',fail_completed_marker)
        with pytest.raises(OSError):
            host.run()
    assert host.report(pipe)['analysis_state']=='deferred'
    assert len(host.calls())==1
    assert host.run()[0]['state']=='success'
    assert len(host.calls())==1
    # Missing artifacts are rebuilt from the journal without another model call.
    for p in host.output.glob('**/report.md'):
        p.unlink()
    assert host.run()[0]['state']=='success'
    assert len(host.calls())==1


def test_corrupt_source_is_observable_and_never_silently_establishes_idle(host, capsys):
    seed(host.state)
    (host.state/'telemetry/runs/broken.json').write_text('broken')
    assert retro.main(['--config',str(ROOT/'config.example.toml'),'--state',str(host.state),'catch-up'])==2
    assert 'broken' not in capsys.readouterr().err
    assert not host.calls()


def test_old_attempts_cannot_prove_completion_and_output_is_bounded(host):
    pipe=seed(host.state)
    host.config=replace(host.config,retrospectives=replace(host.config.retrospectives,input_chars=100))
    assert host.run()[0]['reason']=='input_limit'
    assert host.report(pipe)['evidence']['task']['pipeline_id']==pipe
    assert not host.calls()


def test_optional_configuration_remains_backward_compatible(tmp_path):
    path=tmp_path/'config.toml'
    path.write_text((ROOT/'config.example.toml').read_text().split('[retrospectives]')[0])
    assert config.load(path).retrospectives.model==''


def test_two_public_workers_serialize_and_do_not_duplicate_calls(host):
    seed(host.state)
    source=host.state.parent/'config.toml'
    text=(ROOT/'config.example.toml').read_text().replace('enabled = false','enabled = true')
    text=text.replace('path_prefix = ["~/.local/share/mise/shims", "~/.local/bin"]',
                      'path_prefix = '+json.dumps([str(host.bin)]))
    source.write_text(text)
    host.plan(sleep=1)
    command=[sys.executable,'-m','baton.retrospectives','--config',str(source),'--state',str(host.state),'catch-up']
    first=subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        deadline=time.monotonic()+10
        while not host.calls() and time.monotonic()<deadline:
            time.sleep(0.01)
        assert host.calls()
        second=subprocess.run(command,capture_output=True,text=True,timeout=10)
        assert second.returncode==0
        assert json.loads(second.stdout)['state']=='busy'
        assert not capacity.busy(host.state,'claude')   # an analysis holds no vendor lock
        out,err=first.communicate(timeout=10)
        assert first.returncode==0,err
        assert json.loads(out)['state']=='success'
    finally:
        if first.poll() is None:
            first.kill();first.wait()
    assert len(host.calls())==1


def test_systemd_templates_and_source_path_protection(host, capsys):
    service=(ROOT/'systemd/baton-retrospectives.service').read_text()
    timer=(ROOT/'systemd/baton-retrospectives.timer').read_text()
    assert 'python -m baton.retrospectives catch-up' in service
    assert 'KillMode=control-group' in service and 'UMask=0077' in service
    assert 'Unit=baton-retrospectives.service' in timer and 'OnUnitInactiveSec=1min' in timer
    assert retro.main(['--config',str(ROOT/'config.example.toml'),'--state',str(host.state),
                       '--work-state',str(host.state/'telemetry'),'catch-up'])==2
    capsys.readouterr()
    assert not (host.state/'telemetry/worker.lock').exists()


def test_real_producer_events_and_attempts_are_consumed_read_only(host, monkeypatch):
    import runpy
    producer=runpy.run_path(str(ROOT/'bin/telemetry.py'))
    producer['Tasks'].ensure.__globals__['CONFIG_PATH']=ROOT/'config.example.toml'
    store=producer['Tasks'](host.state)
    past=time.time()-1000
    with monkeypatch.context() as m:
        m.setattr(time,'time',lambda:past)
        task=store.ensure(12,13,repo='acme/app')
        pipe=task['pipeline_id']
        store.event(pipe,'ci','checks',ci_result='failure',duration_ms=1000)
        store.event(pipe,'handoff','checks-failed',reason='ci_before_merge_not_green')
        store.attempt(pipe,str(uuid.uuid4()),int(past*1000),1)
    before={p:p.read_bytes() for p in (host.state/'telemetry').rglob('*.json')}
    assert host.run()[0]['state']=='success'
    report=host.report(pipe)
    assert report['evidence']['task']['task_status']=='abnormal_handoff'
    assert report['evidence']['quality_signals']['ci_results']=={'failure':1}
    assert all(p.read_bytes()==raw for p,raw in before.items())
    assert 'failure' in host.calls()[0]['prompt']


def test_unchanged_capacity_deferral_does_not_grow_report_history(host):
    pipe=seed(host.state)
    with in_flight(host.state,'claude'):
        assert host.run()[0]['reason']=='vendor_capacity'
        before=list(host.output.glob('**/report.json'))
        assert host.run()[0]['state']=='unchanged'
        assert list(host.output.glob('**/report.json'))==before
    assert host.run()[0]['state']=='success'
    assert len(host.calls())==1


def test_a_dispatch_blocks_the_analyst_but_an_analysis_does_not_block_a_dispatch(host, monkeypatch, tmp_path):
    from baton import dispatch, retrospective_analyst, session
    seed(host.state)
    work_tree = tmp_path/'wt'
    subprocess.run(['git', 'init', '-q', str(work_tree)], check=True)
    # A read-only run needs a commit to take its baseline from (baton.readonly).
    subprocess.run(['git', '-C', str(work_tree), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                    'commit', '-q', '--allow-empty', '-m', 'init'], check=True)
    started, during_dispatch, during_analysis = [], [], []

    def workload(request, cooldown_hours, *between):
        started.append(request.vendor)
        raise RuntimeError('stop here')   # dispatch reports an adapter failure

    def mid_run(request, cooldown_hours, *between):
        during_dispatch.append((host.run()[0]['reason'], len(host.calls())))   # the retrospectives entry point
        workload(request, cooldown_hours)

    monkeypatch.setattr(dispatch.agents, 'run', mid_run)
    monkeypatch.setattr(dispatch.agents, 'preflight', lambda *_: '')
    # notify.log calls naked session.resolve(); the autouse fixture builds that from LOGS.
    logs = tmp_path / 'logs'
    logs.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv('LOGS', str(logs))
    c = replace(host.config, paths=replace(host.config.paths, logs=logs))
    env = session.create(c, repo=c.repos[0])
    env.dirs.logs.mkdir(parents=True, exist_ok=True)

    def run_claude():
        return dispatch.dispatch('claude', 'review', 'p', 't', str(work_tree), env=env)

    run_claude()
    assert started == ['claude'] and during_dispatch == [('vendor_capacity', 0)]

    real = retrospective_analyst.bounded_process

    def analysis(*args, **kwargs):
        monkeypatch.setattr(dispatch.agents, 'run', workload)
        during_analysis.append((run_claude()['defer'], len(started)))
        return real(*args, **kwargs)

    monkeypatch.setattr(retrospective_analyst, 'bounded_process', analysis)
    assert host.run()[0]['state'] == 'success'
    assert during_analysis == [('', 2)]


def enable_vendors(host,vendors=('claude', 'codex', 'grok')):
    baseline = config.load(ROOT / 'config.example.toml')
    kept = tuple(v for v in baseline.vendors if v.id in vendors)
    pool = tuple(v.id for v in kept if v.quota == 'pool')
    extra = tuple(v.id for v in kept if v.quota == 'extra')
    caps = tuple((v.id, 0.95) for v in kept)   # equal caps: equal readings tie, preference decides
    host.config = replace(host.config, vendors=kept,
                          quota=replace(baseline.quota, vendor_pool=pool, vendor_extra=extra, caps=caps))
    now=time.time()
    for vendor in vendors:
        (host.state/f'credential-{vendor}.json').write_text(json.dumps(dict(result='authenticated',observed_at=now)))
        names=('seven_day',) if vendor=='grok' else ('five_hour','seven_day')
        (host.state/f'quota-{vendor}.json').write_text(json.dumps(dict(observed_at=now,windows={
            name:dict(used=0.1,observed_at=now,resets_at=now+10000) for name in names})))


def test_claude_quota_exhaustion_selects_sol_and_preserves_shared_accounting(host):
    pipe=seed(host.state)
    enable_vendors(host)
    path=host.state/'quota-claude.json';row=json.loads(path.read_text())
    row['windows']['seven_day']['used']=0.95;path.write_text(json.dumps(row))
    assert host.run()[0]['state']=='success'
    report=host.report(pipe)
    attempt=report['analysis_attempts'][0]
    assert attempt['vendor']=='codex' and attempt['requested_model']=='gpt-6.2-sol'
    assert attempt['effort']=='high' and attempt['usage']['input_tokens']==4
    assert report['selection']['blocked']['claude']=='quota_exhausted'
    args=host.calls()[0]['args']
    assert '--ignore-user-config' in args and '--ephemeral' in args
    assert 'shell_tool' in args and 'web_search="disabled"' in args
    assert report['evidence']['usage']['input_tokens']['value']==10


def test_unavailable_pool_selects_explicit_grok_not_auto(host):
    pipe=seed(host.state)
    enable_vendors(host)
    with in_flight(host.state,'claude'),in_flight(host.state,'codex'):
        assert host.run()[0]['state']=='success'
    attempt=host.report(pipe)['analysis_attempts'][0]
    assert attempt['vendor']=='grok' and attempt['requested_model']=='grok-4.7'
    assert attempt['actual_model']=='grok-4.7'
    call=host.calls()[0]
    assert call['args'][call['args'].index('-m')+1]=='grok-4.7'
    assert call['args'][call['args'].index('--effort')+1]=='high'
    assert '--force' not in call['args'] and 'CURSOR_CONFIG_DIR' not in call['env']


def test_failed_provider_switches_on_next_activation_without_resetting_budget(host):
    pipe=seed(host.state);enable_vendors(host,('claude','codex'))
    host.plan(reply='invalid')
    assert host.run()[0]['state']=='failed'
    assert host.calls()[0]['vendor']=='claude'
    assert host.run()[0]['state']=='failed'
    assert host.calls()[1]['vendor']=='codex'
    assert host.run()[0]['reason']=='revision_attempts_exhausted'
    assert len(host.calls())==2


def test_legacy_sonnet_opt_in_never_requests_sonnet(host):
    pipe=seed(host.state)
    source=host.state.parent/'legacy-config.toml'
    text=(ROOT/'config.example.toml').read_text().replace('enabled = false\n','').replace('\nmodel = ""','\nmodel = "sonnet"')
    source.write_text(text)
    loaded=config.load(source)
    host.config=replace(host.config,retrospectives=loaded.retrospectives)
    assert host.run()[0]['state']=='success'
    assert host.report(pipe)['analysis_attempts'][0]['requested_model']=='opus'
    args=host.calls()[0]['args']
    assert args[args.index('--model')+1]=='opus'


def test_provider_reported_sonnet_is_rejected_even_for_opus_request(host):
    pipe=seed(host.state);host.plan(actual='claude-sonnet-5-5')
    assert host.run()[0]['reason']=='unexpected_model'
    report=host.report(pipe)
    assert report['assessment'] is None
    assert report['analysis_attempts'][0]['usage']['input_tokens']==4


@pytest.mark.parametrize('key,value', [('model_claude','sonnet'),('model_claude','claude-sonnet-5-5'),
    ('model_codex','gpt-6.1-terra'),('model_codex','gpt-6.2-astra'),('model_grok','auto'),
    ('model_grok','grok-grok-4.6-high')])
def test_only_approved_strong_model_families_are_configurable(tmp_path,key,value):
    source=tmp_path/'config.toml'
    text=(ROOT/'config.example.toml').read_text()
    import re
    index = text.index('[retrospectives]')
    head = text[:index].replace('[models.aliases]', '[models.aliases]\ninvalid_family = ' + json.dumps(value))
    section = re.sub(r'^'+key+r' = .*$', key+' = "invalid_family"', text[index:], flags=re.M)
    source.write_text(head + section)
    with pytest.raises(config.ConfigError, match='requires the approved'):
        config.load(source)


@pytest.mark.parametrize('model', ['gpt-6-sol', 'gpt-6.1-sol', 'gpt-6.2-sol'])
def test_codex_sol_generations_are_approved(model):
    from baton.analyst_models import approved_model
    assert approved_model('codex', model, requested=True)


def test_review_and_retrospective_share_quota_pace_and_preference_policy(host):
    from baton import session,vendors,analyst_pool
    enable_vendors(host)
    path=host.state/'quota-claude.json';row=json.loads(path.read_text())
    row['windows']['seven_day']['used']=0.6;path.write_text(json.dumps(row))
    token=session.bind(session.create(host.config))
    try:
        chosen,rc=vendors.pick(str(host.state),['claude','codex'],'review',
            ['claude','codex','grok'],by='contrib',now=int(time.time()))
        assert rc==0
        with analyst_pool.reserve(host.config,host.state,time.time()) as (analyst,selection):
            assert analyst.vendor==chosen['vendor']=='codex'
    finally:session._active.reset(token)


def test_all_vendors_unavailable_preserve_evidence_without_calls(host):
    pipe=seed(host.state);enable_vendors(host)
    with in_flight(host.state,'claude'),in_flight(host.state,'codex'),in_flight(host.state,'grok'):
        assert host.run()[0]['reason']=='vendor_capacity'
    report=host.report(pipe)
    assert set(report['selection']['blocked'])=={'claude','codex','grok'}
    assert report['evidence']['usage']['input_tokens']['value']==10
    assert not host.calls()


def test_extra_analysts_are_reserved_by_quota_pace(host):
    from baton import analyst_pool
    enable_vendors(host, ('codex', 'grok'))
    # Both outside the pool: candidate order puts the near-exhausted one first.
    host.config = replace(host.config, preferences=(),
                          vendors=tuple(replace(v, quota='extra', cap=0.999) for v in host.config.vendors),
                          quota=replace(host.config.quota, vendor_pool=(), vendor_extra=('codex', 'grok'),
                                        caps=(('codex', 0.999), ('grok', 0.999))))
    for vendor, used in (('codex', 0.993), ('grok', 0.276)):
        path = host.state/f'quota-{vendor}.json'
        row = json.loads(path.read_text())
        row['windows']['seven_day']['used'] = used
        path.write_text(json.dumps(row))
    with analyst_pool.reserve(host.config, host.state, time.time()) as (analyst, selection):
        assert analyst.vendor == 'grok'


def test_explicit_retrospective_preference_matches_review_extra_policy(host):
    pipe=seed(host.state);enable_vendors(host)
    host.config=replace(host.config,preferences=(*host.config.preferences,('retrospective',('grok','codex','claude'))))
    assert host.run()[0]['state']=='success'
    assert host.report(pipe)['analysis_attempts'][0]['vendor']=='grok'
    assert host.calls()[0]['args'][host.calls()[0]['args'].index('-m')+1]=='grok-4.7'


def test_daily_budget_is_shared_across_successful_vendors(host):
    first=seed(host.state);second=seed(host.state);third=seed(host.state);fourth=seed(host.state)
    enable_vendors(host)
    assert host.run(pipeline=first)[0]['state']=='success'
    with in_flight(host.state,'claude'):
        assert host.run(pipeline=second)[0]['state']=='success'
    with in_flight(host.state,'claude'),in_flight(host.state,'codex'):
        assert host.run(pipeline=third)[0]['state']=='success'
    assert host.run(pipeline=fourth)[0]['reason']=='daily_budget'
    assert [c['vendor'] for c in host.calls()]==['claude','codex','grok']


def test_tool_call_invalidates_assessment_but_keeps_usage(host):
    pipe=seed(host.state);enable_vendors(host,('codex',))
    host.plan(tool=True)
    assert host.run()[0]['reason']=='unexpected_tool_use'
    attempt=host.report(pipe)['analysis_attempts'][0]
    assert attempt['usage']['input_tokens']==4
    assert host.report(pipe)['assessment'] is None


def test_explicit_auth_failure_updates_shared_gate_and_next_call_uses_other_vendor(host):
    pipe=seed(host.state);enable_vendors(host,('claude','codex'))
    host.plan(stderr='authentication failed',rc=1)
    assert host.run()[0]['reason']=='auth'
    credential=json.loads((host.state/'credential-claude.json').read_text())
    assert credential['result']=='auth_expired'
    assert (host.state/'claude-cooldown-until').exists()
    host.plan()
    assert host.run()[0]['state']=='success'
    assert [c['vendor'] for c in host.calls()]==['claude','codex']
    assert host.report(pipe)['selection']['blocked']['claude']=='vendor_cooldown'


def test_invalid_quota_observation_defers_analysis_but_keeps_facts(host):
    pipe=seed(host.state)
    (host.state/'quota-claude.json').write_text('[1,2,3]')
    assert host.run()[0]['reason']=='quota_stale'
    assert host.report(pipe)['evidence']['task']['pipeline_id']==pipe
    assert not host.calls()


def test_explicit_disable_overrides_legacy_model_opt_in(host):
    pipe=seed(host.state)
    host.config=replace(host.config,retrospectives=replace(host.config.retrospectives,enabled=False,model='sonnet'))
    assert host.run()[0]['state']=='not_configured'
    assert host.report(pipe)['assessment'] is None
    assert not host.calls()


@pytest.mark.parametrize('vendor', ['claude', 'codex'])
def test_retrospective_updates_shared_quota_from_provider_observations(host, vendor):
    from baton import quota
    pipe = seed(host.state)
    enable_vendors(host, (vendor,))
    now = time.time()
    windows = {n: dict(utilization=.23, resetsAt=now+10000) for n in ('five_hour','seven_day')}
    event = (dict(type='rate_limit_event', rate_limit_info=dict(unifiedWindows=windows)) if vendor=='claude' else
             dict(rate_limits=dict(primary=dict(used_percent=23,window_minutes=300,resets_at=now+10000),
                                   secondary=dict(used_percent=23,window_minutes=10080,resets_at=now+10000))))
    host.plan(quota_event=event)
    assert host.run()[0]['state'] == 'success'
    stored = quota.load(host.state, vendor)
    assert stored['windows']['five_hour']['used'] == .23
    assert stored['windows']['seven_day']['used'] == .23
    assert stored['observed_at'] >= now
    assert quota.credential_current(host.state, vendor, time.time())
    assert 'quota_windows' not in host.report(pipe)['analysis_attempts'][0]


def test_retrospective_without_quota_does_not_rejuvenate_old_data(host):
    from baton import quota
    seed(host.state)
    before = quota.load(host.state, 'claude')
    assert host.run()[0]['state'] == 'success'
    assert quota.load(host.state, 'claude') == before


def test_postmerge_recheck_alone_does_not_reanalyze(host):
    pipe=seed(host.state)
    put(host.state,'postmerge',pipe,dict(checked_at=time.time()-4000,reverts=0,issues=0,final=False))
    assert host.run()[0]['state']=='success'
    put(host.state,'postmerge',pipe,dict(checked_at=time.time()-400,reverts=0,issues=0,final=False))
    assert host.run()[0]['state']=='unchanged'
    assert len(host.calls())==1
    # A post-merge finding is new evidence and is assessed again.
    put(host.state,'postmerge',pipe,dict(checked_at=time.time()-400,reverts=1,issues=0,final=True))
    assert host.run()[0]['state']=='success'
    assert len(host.calls())==2


def test_success_under_checked_at_revision_is_carried_forward(host, monkeypatch):
    pipe=seed(host.state)
    put(host.state,'postmerge',pipe,dict(checked_at=time.time()-4000,reverts=0,issues=0,final=False))
    # Reports published before the fix hashed checked_at into the revision.
    with monkeypatch.context() as legacy:
        legacy.setattr(retro,'source_digest',digest)
        assert host.run()[0]['state']=='success'
    put(host.state,'postmerge',pipe,dict(checked_at=time.time()-400,reverts=0,issues=0,final=False))
    result=host.run()[0]
    assert result['state']=='success' and 'report' in result
    report=host.report(pipe)
    assert report['assessment']['hypotheses']==[] and report['analysis_attempts'][0]['state']=='success'
    assert host.run()[0]['state']=='unchanged'
    assert len(host.calls())==1


def test_success_behind_a_later_deferred_revision_is_carried_forward(host, monkeypatch):
    pipe=seed(host.state)
    put(host.state,'postmerge',pipe,dict(checked_at=time.time()-6000,reverts=0,issues=0,final=False))
    with monkeypatch.context() as legacy:
        legacy.setattr(retro,'source_digest',digest)
        assert host.run()[0]['state']=='success'
        # Before the fix, the next checked_at refresh made a new revision that only deferred,
        # and its report replaced the successful one as current. That code never carried forward.
        legacy.setattr(retro,'carried',lambda *args: None)
        put(host.state,'postmerge',pipe,dict(checked_at=time.time()-5000,reverts=0,issues=0,final=False))
        (host.root/'paused').touch()
        assert host.run()[0]['reason']=='retrospectives_paused'
        (host.root/'paused').unlink()
    put(host.state,'postmerge',pipe,dict(checked_at=time.time()-400,reverts=0,issues=0,final=False))
    result=host.run()[0]
    assert result['state']=='success' and 'report' in result
    assert host.report(pipe)['assessment']['hypotheses']==[]
    assert len(host.calls())==1


def test_checked_at_refresh_does_not_republish_a_deferred_report(host):
    pipe=seed(host.state)
    put(host.state,'postmerge',pipe,dict(checked_at=time.time()-4000,reverts=0,issues=0,final=False))
    host.root.mkdir(parents=True, exist_ok=True)
    (host.root/'paused').touch()
    assert 'report' in host.run()[0]
    generations=lambda: list(host.output.glob(f'*/{pipe}/revisions/*/*/report.json'))
    assert len(generations())==1
    put(host.state,'postmerge',pipe,dict(checked_at=time.time()-400,reverts=0,issues=0,final=False))
    assert host.run()[0]['state']=='unchanged'
    assert len(generations())==1


def test_old_failure_is_not_carried_forward(host, monkeypatch):
    pipe=seed(host.state)
    put(host.state,'postmerge',pipe,dict(checked_at=time.time()-4000,reverts=0,issues=0,final=False))
    host.plan(reply='invalid')
    with monkeypatch.context() as legacy:
        legacy.setattr(retro,'source_digest',digest)
        assert host.run()[0]['state']=='failed'
    assert host.run()[0]['state']=='failed'
    assert len(host.calls())==2
    assert host.report(pipe)['assessment'] is None


def test_fenced_reply_is_accepted(host):
    pipe=seed(host.state)
    host.plan(reply='```json\n'+json.dumps(dict(summary='Fenced.', hypotheses=[]))+'\n```\n')
    assert host.run()[0]['state']=='success'
    assert host.report(pipe)['assessment']['summary']=='Fenced.'


@pytest.mark.parametrize('reply,failure', [('Here is my analysis: {', 'invalid_json'),
    (json.dumps(dict(summary='x', hypotheses=[dict(evidence_refs=['invented'], confidence='low', proposed_change='a',
        expected_benefit='b', validation_plan='c')])), 'hypothesis references'),
    (json.dumps(dict(summary='x')), 'assessment schema')])
def test_malformed_attempt_records_failure_and_excerpt(host, reply, failure):
    pipe=seed(host.state)
    host.plan(reply=reply)
    assert host.run()[0]['reason']=='malformed'
    attempt=host.report(pipe)['analysis_attempts'][0]
    assert attempt['failure']==failure and attempt['reply_excerpt']==reply[:1000]


def test_episode_without_any_attempt_record_is_reported_as_missing(host):
    pipe=seed(host.state)
    (host.state/'telemetry/attempts'/f'{pipe}.json').unlink()
    assert host.run()[0]['reason']=='attempt_completion_unknown'
    path=host.state/'telemetry/tasks'/f'{pipe}.json'
    task=json.loads(path.read_text())
    task.update(started=task['started']-2*86400, ended=task['ended']-2*86400, updated=task['updated']-2*86400)
    path.write_text(json.dumps(task))
    assert host.run()[0]['reason']=='attempt_records_missing'
    assert not host.calls()


def test_catch_up_prints_changes_and_a_summary(host, capsys):
    seed(host.state)
    seed(host.state, 'active')
    args=['--config',str(ROOT/'config.example.toml'),'--state',str(host.state),'catch-up']
    assert retro.main(args)==0
    lines=[json.loads(l) for l in capsys.readouterr().out.splitlines()]
    assert [l['state'] for l in lines]==['not_configured','summary']
    assert lines[1]['counts']=={'deferred:active_episode':1}


def test_analyst_requests_the_resolved_alias_identifier(host):
    seed(host.state)
    source = host.state.parent / 'analyst-config.toml'
    text = (ROOT / 'config.example.toml').read_text()
    source.write_text(text.replace('enabled = false', 'enabled = true').replace(
        'claude_strong = "opus"', 'claude_strong = "claude-opus-5-5"'))
    host.config = replace(host.config, retrospectives=config.load(source).retrospectives)
    assert host.run()[0]['state'] == 'success'
    args = host.calls()[0]['args']
    assert args[args.index('--model') + 1] == 'claude-opus-5-5'

@pytest.mark.parametrize("event", ["tool_use", "tool_result"])
def test_nested_claude_tool_events_invalidate_analysis(event):
    from baton import retrospective_analyst

    raw = json.dumps({"type": "assistant", "message": {"content": [{"type": event}]}}).encode()
    assert retrospective_analyst.parse_response("claude", raw)[-1] is True


# --- The stub analyst runs the public path through adapter capabilities only ---

def stub_config(tmp_path, *, aliases=True, retro=''):
    from test_adapter_capabilities import with_stub
    text = with_stub((ROOT / 'config.example.toml').read_text())
    text = text.replace('adapter = "stub"\nroles = ["dev", "fixer", "reviewer", "spec_reviewer"]',
                        'adapter = "stub"\nroles = ["dev", "fixer", "reviewer", "spec_reviewer", "retrospective"]')
    if not aliases:
        # Routes, fallbacks and the probe model move to another alias; only the analyst alias is gone.
        text = text.replace('stub_fast', 'stub_other')
    text = text.replace('enabled = false\n# Deprecated', f'enabled = true\n{retro}# Deprecated', 1)
    path = tmp_path / 'stub-config.toml'
    path.write_text(text)
    return path


def test_stub_analyst_runs_through_adapter_capabilities(host, tmp_path):
    pipe = seed(host.state)
    loaded = config.load(stub_config(tmp_path))
    stub = tuple(v for v in loaded.vendors if v.id == 'stub')
    host.config = replace(host.config, vendors=stub, retrospectives=loaded.retrospectives,
                          analyst_models=loaded.analyst_models,
                          quota=replace(loaded.quota, vendor_pool=(), vendor_extra=('stub',), caps=(('stub', stub[0].cap),)))
    now = time.time()
    (host.state/'credential-stub.json').write_text(json.dumps(dict(result='authenticated', observed_at=now)))
    (host.state/'quota-stub.json').write_text(json.dumps(dict(observed_at=now, windows={
        'seven_day': dict(used=0.1, observed_at=now, resets_at=now+10000)})))
    assert host.run()[0]['state'] == 'success'
    calls = host.calls()
    assert [c['vendor'] for c in calls] == ['stub-agent']
    attempt = host.report(pipe)['analysis_attempts'][0]
    assert attempt['state'] == 'success' and attempt['vendor'] == 'stub'
    assert attempt['requested_model'] == 'stub-1' and attempt['actual_model'] == 'stub-1'
    assert attempt['budget_enforcement'] == 'deadline_and_call_caps'
    assert attempt['cli_version'] == '2.1.100'


def test_an_unknown_analyst_alias_is_a_config_error(tmp_path):
    with pytest.raises(config.ConfigError, match=r'retrospectives\.model_stub: expected a known model alias'):
        config.load(stub_config(tmp_path, aliases=False))


def test_a_model_key_for_an_adapter_without_the_field_is_a_config_error(tmp_path):
    with pytest.raises(config.ConfigError, match='unknown fields: model_stub'):
        config.load(stub_config(tmp_path, retro='model_stub = "stub_fast"\n'))


# --- Characterization of each built-in analyst sandbox (pinned before the adapter move) ---

CLAUDE_ARGV = ['--safe-mode', '-p', '--model', 'opus', '--effort', 'high', '--output-format', 'json',
               '--tools', '', '--disallowedTools', '*', '--strict-mcp-config', '--mcp-config',
               '{"mcpServers":{}}', '--disable-slash-commands', '--setting-sources', '',
               '--settings', '{"disableAllHooks":true}', '--permission-mode', 'dontAsk',
               '--no-session-persistence', '--max-turns', '1', '--max-budget-usd', '1.0']
CODEX_ARGV = ['exec', '--ignore-user-config', '--ignore-rules', '--ephemeral', '--skip-git-repo-check',
              '-s', 'read-only', '-m', 'gpt-6.2-sol', '-c', 'approval_policy="never"',
              '-c', 'web_search="disabled"', '-c', 'features.code_mode.enabled=false',
              '-c', 'project_doc_max_bytes=0', '-c', 'skills.bundled.enabled=false',
              '-c', 'mcp_servers={}', '-c', 'skills.include_instructions=false',
              '-c', 'model_reasoning_effort="high"', '--json']
CODEX_FEATURE_ARGV = [
    '-c', 'skills.include_instructions=false', '-c', 'features.plugins=false', '-c', 'features.apps=false',
    '-c', 'features.image_generation=false', '-c', 'features.browser_use=false',
    '-c', 'features.browser_use_external=false', '-c', 'features.computer_use=false',
    '-c', 'features.in_app_browser=false',
    '--disable', 'shell_tool', '--disable', 'unified_exec', '--disable', 'view_image',
    '--disable', 'multi_agent', '--disable', 'hooks', '--disable', 'memories',
    '--disable', 'skill_mcp_dependency_install', '--disable', 'skill_search',
    '--disable', 'tool_suggest', '--disable', 'goals', '--disable', 'sleep_tool', '-']
GROK_ARGV = ['--prompt-file', 'input.json', '--output-format', 'streaming-messages-json', '--no-auto-update',
             '--no-memory', '-m', 'grok-4.7', '--effort', 'high', '--disallowed-tools',
             'run_terminal_cmd,read_file,grep,list_dir,search_replace,write,web_search,web_fetch,task,Agent',
             '--deny', 'MCPTool', '--disable-web-search', '--no-subagents']


def analyst_environment(monkeypatch, tmp_path):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex-home'))
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(tmp_path / 'claude-dir'))
    monkeypatch.setenv('CLAUDE_CODE_SECRET', 'x')
    monkeypatch.setenv('ENABLE_CLAUDE_OTHER', 'x')
    monkeypatch.setenv('CLAUDE_CODE_ENABLE_TELEMETRY', '1')
    monkeypatch.setenv('ENABLE_CLAUDEAI_MCP_SERVERS', 'true')
    monkeypatch.setenv('CURSOR_API_KEY', 'PRIVATE_GROK')


def check_environment(env, tmp_path):
    assert env['CODEX_HOME'] == str(tmp_path / 'codex-home')
    assert env['CLAUDE_CONFIG_DIR'] == str(tmp_path / 'claude-dir')
    assert env['CLAUDE_CODE_ENABLE_TELEMETRY'] == '0' and env['ENABLE_CLAUDEAI_MCP_SERVERS'] == 'false'
    assert env['FORCE_PROMPT_CACHING_5M'] == '1' and env['BATON_INVOCATION_KIND'] == 'retrospective'
    assert env['GH_TOKEN'] == 'invalid' and env['GITHUB_TOKEN'] == 'invalid'
    assert env['GIT_SSH_COMMAND'] == '/bin/false'
    assert not {'CLAUDE_CODE_SECRET', 'ENABLE_CLAUDE_OTHER', 'OTEL_RESOURCE_ATTRIBUTES',
                'BATON_TELEMETRY_ITEM', 'CURSOR_API_KEY'} & set(env)


def test_claude_analyst_sandbox_is_pinned(host, monkeypatch, tmp_path):
    pipe = seed(host.state)
    analyst_environment(monkeypatch, tmp_path)
    assert host.run()[0]['state'] == 'success'
    call = host.calls()[0]
    assert call['vendor'] == 'claude' and call['args'] == CLAUDE_ARGV
    check_environment(call['env'], tmp_path)
    assert not any(name.startswith(('cursor-config', '.cursor')) for name in call['files'])
    attempt = host.report(pipe)['analysis_attempts'][0]
    assert attempt['budget_enforcement'] == 'cli_usd' and attempt['cli_version'] == '2.1.100'
    assert attempt['actual_model'] == 'claude-opus-test' and attempt['state'] == 'success'


def test_codex_analyst_sandbox_is_pinned(host, monkeypatch, tmp_path):
    pipe = seed(host.state)
    enable_vendors(host, ('codex',))
    analyst_environment(monkeypatch, tmp_path)
    assert host.run()[0]['state'] == 'success'
    call = host.calls()[0]
    args = call['args']
    assert call['vendor'] == 'codex' and args == CODEX_ARGV + CODEX_FEATURE_ARGV
    check_environment(call['env'], tmp_path)
    attempt = host.report(pipe)['analysis_attempts'][0]
    assert attempt['budget_enforcement'] == 'deadline_and_call_caps' and attempt['cli_version'] == '2.1.100'
    assert attempt['actual_model'] == 'gpt-6.1-sol'


def test_grok_analyst_sandbox_is_pinned(host, monkeypatch, tmp_path):
    pipe = seed(host.state)
    enable_vendors(host, ('grok',))
    analyst_environment(monkeypatch, tmp_path)
    monkeypatch.setattr('baton.grok_cli.refresh_quota',
                        lambda *a, **k: pytest.fail('an analyst call must not call the quota API'))
    assert host.run()[0]['state'] == 'success'
    call = host.calls()[0]
    assert call['vendor'] == 'grok' and call['args'] == GROK_ARGV
    assert 'input.json' in call['files'] and 'CURSOR_CONFIG_DIR' not in call['env']
    assert not [name for name in call['files'] if 'cursor' in name]
    check_environment(call['env'], tmp_path)
    attempt = host.report(pipe)['analysis_attempts'][0]
    assert attempt['budget_enforcement'] == 'deadline_and_call_caps' and attempt['cli_version'] == '2.1.100'
    assert attempt['effort'] == 'high' and attempt['actual_model'] == 'grok-4.7'


def test_grok_analyst_effort_follows_the_retrospectives_setting(host, monkeypatch, tmp_path):
    seed(host.state)
    enable_vendors(host, ('grok',))
    host.config = replace(host.config, retrospectives=replace(host.config.retrospectives, effort='xhigh'))
    analyst_environment(monkeypatch, tmp_path)
    assert host.run()[0]['state'] == 'success'
    args = host.calls()[0]['args']
    assert args[args.index('--effort') + 1] == 'xhigh'


def kept_logs(host):
    return sorted(host.logs.glob('*-retrospective-claude.log'))


def test_a_failed_run_keeps_its_raw_output_and_names_it(host):
    pipe = seed(host.state)
    host.plan(stderr='authentication failed', rc=1)
    assert host.run()[0]['reason'] == 'auth'
    [kept] = kept_logs(host)
    assert re.fullmatch(r'\d{4}-\d\d-\d\d-\d{6}-retrospective-claude\.log', kept.name)
    assert 'authentication failed' in kept.read_text()
    assert host.report(pipe)['analysis_attempts'][0]['raw_log'] == str(kept)
    assert f'retrospective claude: auth, raw output kept in {kept}' in runner_log(host.logs)


def test_a_failed_run_after_midnight_is_logged_where_the_helper_finds_it(host, monkeypatch):
    after_midnight(monkeypatch)
    seed(host.state)
    host.plan(stderr='authentication failed', rc=1)
    assert host.run()[0]['reason'] == 'auth'
    [kept] = kept_logs(host)
    assert f'retrospective claude: auth, raw output kept in {kept}' in runner_log(host.logs)


def test_a_timed_out_run_keeps_its_output_too(host):
    host.config = replace(host.config, retrospectives=replace(host.config.retrospectives, timeout_seconds=1))
    seed(host.state)
    host.plan(sleep=2, stderr='still working')
    assert host.run()[0]['reason'] == 'timeout'
    [kept] = kept_logs(host)
    assert 'still working' in kept.read_text()


def test_a_successful_run_and_a_credential_error_keep_nothing(host, monkeypatch):
    seed(host.state)
    host.plan(stderr='noise')
    assert host.run()[0]['state'] == 'success'
    assert kept_logs(host) == []
    seed(host.state, issue=2)
    monkeypatch.setattr(retrospective_analyst, 'environment',
                        lambda *a, **k: (_ for _ in ()).throw(CredentialError('no login')))
    assert host.run()[-1]['reason'] == 'credential_error'
    assert kept_logs(host) == []
