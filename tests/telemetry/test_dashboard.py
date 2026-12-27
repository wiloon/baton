"""Check how Grafana wires vendor discovery and display labels."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import pytest


DASHBOARD = Path(__file__).resolve().parents[2] / 'telemetry/grafana/dashboard.json'


def test_dashboard_names_no_cursor():
    assert 'cursor' not in DASHBOARD.read_text().lower()


def test_dashboard_discovers_vendors_by_host():
    dashboard = json.loads(DASHBOARD.read_text())
    agent = next(variable for variable in dashboard['templating']['list'] if variable['name'] == 'agent')
    assert agent['type'] == 'query'
    assert agent['query']['query'] == 'label_values(baton_vendor_info{hostname="$host"}, agent)'
    assert agent['includeAll'] and agent['allValue'] == '.*'

    panels = {panel['title']: panel for panel in dashboard['panels']}
    timeline = panels['Agent activity']
    executions = panels['Current executions']
    for panel in (timeline, executions):
        expression = panel['targets'][0]['expr']
        assert 'baton_vendor_info{hostname="$host"}' in expression
        assert 'group_left(display_name)' in expression
        assert '${agent' not in expression

    assert timeline['targets'][0]['legendFormat'] == '{{display_name}}'
    join, organize = executions['transformations']
    assert join['options']['byField'] == 'agent'
    assert organize['options']['renameByName']['display_name'] == 'Agent'


def _top_level_panels():
    return {p['title']: p for p in json.loads(DASHBOARD.read_text())['panels']}


def test_dashboard_busy_fraction_and_quota_follow_at_a_glance():
    panels = _top_level_panels()
    assert panels['Activity & quota']['gridPos']['y'] == 4
    previous = panels['Activity & quota']['gridPos']
    for title in ('Agent busy fraction', 'Quota balances by provider'):
        grid = panels[title]['gridPos']
        assert grid['y'] == previous['y'] + previous['h'], title
        previous = grid
    rate_y = previous['y'] + previous['h']
    assert rate_y == 20
    grid = panels['Token rate by vendor and type']['gridPos']
    assert (grid['x'], grid['y'], grid['w'], grid['h']) == (0, rate_y, 24, 8)
    assert panels.keys().isdisjoint({'Token rate by vendor', 'Token rate by type'})
    agent_activity = panels['Agent activity']['gridPos']
    assert agent_activity['y'] == rate_y + 8
    assert agent_activity['y'] + agent_activity['h'] == 36
    assert 'timeline above' not in panels['Agent busy fraction']['description']
    assert 'busy fraction below' not in panels['Agent activity']['description']


def test_dashboard_top_level_panels_do_not_overlap():
    rectangles = [(p['title'], p['gridPos']) for p in _top_level_panels().values()]
    for index, (title, a) in enumerate(rectangles):
        for other, b in rectangles[index + 1:]:
            apart = (
                a['x'] + a['w'] <= b['x'] or b['x'] + b['w'] <= a['x']
                or a['y'] + a['h'] <= b['y'] or b['y'] + b['h'] <= a['y']
            )
            assert apart, f'{title} overlaps {other}'


def _token_rate_panel(title, legend):
    panel = _top_level_panels()[title]
    assert panel['type'] == 'timeseries'
    assert panel['interval'] == '1m'
    assert panel['fieldConfig']['defaults']['custom']['lineInterpolation'] == 'stepAfter'
    (target,) = panel['targets']
    assert target['legendFormat'] == legend
    assert '* 60' in target['expr']
    return panel, target['expr']


_RATE = '[$__rate_interval]'


def _native_piece(by, selector, typ):
    return (f'sum by ({by}) (rate(grok_code_token_usage_total{{{selector},type="{typ}"}}{_RATE}))')


def _native_consumption(by, selector):
    """(input - cache_read) + output, and empty when both input and output are absent."""
    incoming, outgoing, cached = (_native_piece(by, selector, typ) for typ in ('input', 'output', 'cache_read'))
    anchor = f'({incoming} or on({by}) {outgoing})'
    return (f'(({incoming} or on({by}) {outgoing} * 0) + ({outgoing} or on({by}) {incoming} * 0)'
            f' - ({cached} or on({by}) {anchor} * 0))')


def test_dashboard_token_rate_follows_agent_filter_with_cache_reads_on_right_axis():
    panel, expression = _token_rate_panel('Token rate by vendor and type', '{{agent}} {{type}}')
    assert expression.count('sum by (agent, type)') == 2
    assert expression.count('${agent:regex}') == 2
    assert 'agent!="grok"' in expression and 'grok_code_token_usage_total' in expression
    assert '${role' not in expression
    (override,) = panel['fieldConfig']['overrides']
    assert override['matcher'] == {'id': 'byRegexp', 'options': '/ cache_read$/'}
    assert {'id': 'custom.axisPlacement', 'value': 'right'} in override['properties']


def test_dashboard_reflows_native_and_investigation_panels():
    panels = _top_level_panels()
    assert panels.keys().isdisjoint({
        'Input and cache token rate', 'Output and reasoning token rate', 'Claude token rate by type',
    })
    expected = [
        ('Codex native telemetry · historical trends', 0, 107, 24, 1),
        ('Native metric semantics', 0, 108, 24, 3),
        ('Tool calls per second', 0, 111, 12, 7),
        ('Mean tool duration', 12, 111, 12, 7),
        ('Claude native telemetry · historical trends', 0, 118, 24, 1),
        ('Claude cost rate (API list price)', 0, 119, 24, 7),
        ('Grok native telemetry', 0, 126, 24, 1),
        ('Grok token rate by model', 0, 127, 24, 7),
        ('Grok token rate by type', 0, 134, 24, 7),
        ('Task outcomes and investigation', 0, 141, 24, 1),
        ('Task history · select a task to inspect events', 0, 142, 24, 10),
        ('Task events · reviews, CI and handoffs', 0, 152, 24, 10),
        ('Detailed logs in Loki Explore', 0, 162, 24, 3),
        ('Recent run traces', 0, 165, 24, 8),
        ('Coverage and interpretation', 0, 173, 24, 5),
        ('Vendor contribution · last 30 days (collect only)', 0, 178, 24, 1),
        ('How contribution is counted', 0, 179, 24, 4),
        ('Implementation by author vendor and model', 0, 183, 24, 8),
        ('Handoffs by author and reason', 0, 191, 24, 7),
        ('Reviews by reviewer vendor', 0, 198, 24, 6),
        ('Runs by vendor, role and model', 0, 204, 24, 9),
        ('GitHub rate limit remaining', 0, 213, 24, 8),
    ]
    for title, *position in expected:
        grid = panels[title]['gridPos']
        assert [grid[key] for key in ('x', 'y', 'w', 'h')] == position, title
    semantics = panels['Native metric semantics']['options']['content']
    for phrase in ('tool counters', 'duration histogram', 'API list prices', 'subscription',
                   'missing', 'idle', 'ignore the Role filter'):
        assert phrase in semantics
    assert 'token' not in semantics
    assert 'not yet connected' not in semantics


@pytest.mark.parametrize(('label', 'window', 'range_query'), [
    ('last hour', '1h', True), ('24h', '24h', False), ('7d', '7d', False),
])
def test_dashboard_token_stat_counts_live_usage(label, window, range_query):
    panel = _top_level_panels()[f'Tokens · {label}']
    (target,) = panel['targets']
    assert panel['type'] == 'stat'
    assert panel['datasource'] == target['datasource'] == {'type': 'prometheus', 'uid': '${prometheus}'}
    assert target['range'] is range_query
    assert target['instant'] is not range_query
    assert 'queryType' not in target
    selector = 'hostname="$host",agent=~"${agent:regex}"'
    assert target['expr'] == (
        f'(sum(increase(baton_tokens_total{{{selector},type!="cache_read"}}[{window}])'
        f' unless increase(baton_tokens_total{{{selector},agent="codex",type="reasoning"}}[{window}])))'
        ' or on() vector(0/0)'
    )
    defaults = panel['fieldConfig']['defaults']
    assert defaults['noValue'] == 'N/A'
    assert {
        'type': 'special',
        'options': {'match': 'nan', 'result': {'text': 'N/A'}},
    } in defaults['mappings']
    assert panel['options']['reduceOptions']['calcs'] == ['last']
    assert panel['options']['graphMode'] == ('area' if range_query else 'none')
    for phrase in ('Ledger totals for every vendor', 'Host and Agent', 'all roles', 'live usage',
                   'reconciliation', 'baseline reset', 'partially covered', 'backfilled',
                   'insufficient samples', 'N/A', 'zero'):
        assert phrase in panel['description']
    assert 'grok_code_token_usage' not in target['expr']
    if range_query:
        assert 'rolling one-hour total' in panel['description']


def test_dashboard_overview_explains_live_token_coverage():
    description = json.loads(DASHBOARD.read_text())['description']
    for phrase in ('Host and Agent', 'all roles', 'live usage', 'reconciliation',
                   'partially covered', 'baseline reset', 'backfilled', 'insufficient samples', 'N/A',
                   'ledger for every vendor'):
        assert phrase in description


def _grok_model_expr():
    selector = 'host_name="$host",agent="grok",agent=~"${agent:regex}"'
    return _native_consumption('model', selector) + ' * 60'


def _grok_type_expr():
    return ('sum by (type) (rate(grok_code_token_usage_total{host_name="$host",agent="grok",'
            'agent=~"${agent:regex}"}[$__rate_interval])) * 60')


def test_dashboard_grok_native_rates_follow_host_and_agent():
    panels = _top_level_panels()
    model, kind = panels['Grok token rate by model'], panels['Grok token rate by type']
    assert model['targets'][0]['expr'] == _grok_model_expr()
    assert kind['targets'][0]['expr'] == _grok_type_expr()
    assert model['targets'][0]['legendFormat'] == '{{model}}'
    assert kind['targets'][0]['legendFormat'] == '{{type}}'
    for panel in (model, kind):
        assert panel['fieldConfig']['defaults']['noValue'] == 'N/A'
        assert 'or vector(0)' not in panel['targets'][0]['expr']
        assert 'host_name="$host"' in panel['targets'][0]['expr']
        assert 'agent=~"${agent:regex}"' in panel['targets'][0]['expr']
    assert 'must not be summed' in kind['description']
    assert 'cache reads' in model['description']
    override = next(item for item in kind['fieldConfig']['overrides']
                    if item['matcher'] == {'id': 'byName', 'options': 'cache_read'})
    assert {'id': 'custom.axisPlacement', 'value': 'right'} in override['properties']
    historical = ('Implementation by author vendor and model', 'Runs by vendor, role and model',
                  'Reviews by reviewer vendor', 'Handoffs by author and reason')
    for title in historical:
        assert 'grok_code' not in json.dumps(panels[title])


def _dashboard_expr(title):
    return _top_level_panels()[title]['targets'][0]['expr']


def _promql(expr, agent='.*'):
    """Grafana fills these when the dashboard runs. The rate window is five minutes here."""
    return expr.replace('$__rate_interval', '5m').replace('${agent:regex}', agent).replace('$host', 'testhost')


def _series(name, labels, values):
    body = ','.join(f'{key}="{value}"' for key, value in labels.items())
    return f"      - series: '{name}{{{body}}}'\n        values: '{values}'"


def _expect(expr, samples, eval_time='5m'):
    lines = ['      - expr: |', *[f'          {expr}']]
    lines.append(f'        eval_time: {eval_time}')
    if not samples:
        lines.append('        exp_samples: []')
        return '\n'.join(lines)
    lines.append('        exp_samples:')
    for labels, value in samples:
        lines.append(f"          - labels: '{labels}'")
        lines.append(f'            value: {value}')
    return '\n'.join(lines)


def _rule(series, checks):
    return '  - interval: 1m\n    input_series:\n' + '\n'.join(series) + '\n    promql_expr_test:\n' + '\n'.join(checks)


def _native(labels, token_type, values):
    return _series('grok_code_token_usage_total', {**labels, 'type': token_type}, values)


def _ledger(agent, token_type, values):
    return _series(
        'baton_tokens_total', {'hostname': 'testhost', 'agent': agent, 'type': token_type}, values,
    )


def test_dashboard_expressions_evaluate_representative_series():
    """Prometheus evaluates the dashboard text. The Python helpers are not the oracle."""
    promtool = shutil.which('promtool')
    if not promtool:
        if os.environ.get('CI'):
            pytest.fail('promtool is required to evaluate the dashboard expressions in CI')
        pytest.skip('promtool is required to evaluate the dashboard expressions')
    expression = _dashboard_expr('Token rate by vendor and type')
    rate = _promql(expression)
    grok_model = _promql(_dashboard_expr('Grok token rate by model'))
    native = {'host_name': 'testhost', 'agent': 'grok', 'model': 'grok-4.7'}
    # One token per second, so rate()*60 is 60 tokens per minute.
    step = '0+60x10'
    rules = [
        _rule([
            _native(native, 'input', step),
            _native(native, 'output', step),
            _native(native, 'cache_read', step),
            _native(native, 'reasoning', step),
            _native(native, 'cache_creation', step),
            _ledger('grok', 'input', '0+600x10'),
            _ledger('codex', 'input', step),
            _ledger('codex', 'output', step),
            _ledger('codex', 'cache_read', step),
        ], [
            _expect(rate, [
                ('{agent="codex",type="cache_read"}', 60),
                ('{agent="codex",type="input"}', 60),
                ('{agent="codex",type="output"}', 60),
                ('{agent="grok",type="cache_creation"}', 60),
                ('{agent="grok",type="cache_read"}', 60),
                ('{agent="grok",type="input"}', 60),
                ('{agent="grok",type="output"}', 60),
                ('{agent="grok",type="reasoning"}', 60),
            ]),
            _expect(grok_model, [('{model="grok-4.7"}', 60)]),
            _expect(_promql(expression, agent='codex'), [
                ('{agent="codex",type="cache_read"}', 60),
                ('{agent="codex",type="input"}', 60),
                ('{agent="codex",type="output"}', 60),
            ]),
        ]),
        _rule([
            _native(native, 'cache_read', step),
            _ledger('codex', 'input', step),
        ], [
            _expect(rate, [
                ('{agent="codex",type="input"}', 60),
                ('{agent="grok",type="cache_read"}', 60),
            ]),
            _expect(grok_model, []),
        ]),
        _rule([
            _native(native, 'input', '0+60x2'),
            _ledger('codex', 'input', '0+60x40'),
        ], [
            _expect(rate, [('{agent="codex",type="input"}', 60)], eval_time='30m'),
        ]),
    ]
    document = 'evaluation_interval: 1m\ntests:\n' + '\n'.join(rules) + '\n'
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'dashboard.yml'
        path.write_text(document)
        result = subprocess.run([promtool, 'test', 'rules', str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
