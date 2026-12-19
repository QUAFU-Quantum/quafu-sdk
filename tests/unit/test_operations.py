import json
import subprocess
import sys
from importlib.resources import files

import pytest

import quafu
from quafu import _ops_schema, cli, operations
from quafu.errors import BadRequest, DeviceUnavailable, SubmitUncertain
from quafu.ising import Samples
from quafu.tables import RESULT_PAGE

from ..helpers import API, BASE, BELL, JID, KEY, ME, SUBPROCESS_TIMEOUT, accepted, job_status, task_detail


MCP_TO_OP = {
    'whoami': 'auth.whoami', 'devices': 'devices.list', 'device': 'devices.get',
    'calibration': 'devices.calibration', 'layout_recommend': 'layout.recommend',
    'layout_compare': 'layout.compare', 'submit': 'gate.submit', 'sweep': 'gate.sweep',
    'open_job': 'gate.open_job', 'job_status': 'job.status', 'job_wait': 'job.wait',
    'job_results': 'job.results', 'job_table': 'job.table', 'job_append': 'job.append',
    'job_close': 'job.close', 'job_cancel': 'job.cancel', 'stats': 'account.stats',
    'ising_solve': 'ising.solve', 'ising_submit': 'ising.submit', 'qubo_solve': 'qubo.solve',
    'energy': 'ising.energy', 'qiskit_backends': 'qiskit.backends', 'qiskit_backend': 'qiskit.backend',
    'qiskit_transpile': 'qiskit.transpile', 'qiskit_bind': 'qiskit.bind', 'qiskit_sweep': 'qiskit.sweep',
    'algorithm_list': 'algorithm.list', 'algorithm_describe': 'algorithm.describe',
    'algorithm_run': 'algorithm.run', 'kb_search': 'kb.search', 'kb_get': 'kb.get',
    'kb_qa': 'kb.qa', 'kb_refresh': 'kb.refresh', 'kb_status': 'kb.status',
    'doctor': 'support.doctor', 'repo_list': 'support.repos', 'issue_draft': 'support.issue_draft',
    'capabilities': 'meta.capabilities',
}


def test_manifest_is_bundled_complete_and_matches_parser():
    manifest = quafu.capabilities()
    assert manifest == json.loads(files(quafu).joinpath('capabilities.json').read_text(encoding='utf-8'))
    assert manifest['schema_version'] == 1 and manifest['sdk_version'] == quafu.__version__
    entries = manifest['capabilities']
    assert len(entries) == 42 == len({x['id'] for x in entries}) == len({tuple(x['cli_path']) for x in entries})
    assert {x['mcp_tool']: x['id'] for x in entries if x['mcp_tool']} == {
        'quafu_' + name: op_id for name, op_id in MCP_TO_OP.items()}
    assert {x['id'] for x in entries if not x['mcp_tool']} == {'auth.login', 'auth.logout', 'config.get', 'config.set'}
    parser = cli.build_parser()
    for item in entries:
        extras = ['language'] if item['id'].startswith('config.') else []
        if item['id'] == 'config.set':
            extras.append('en')
        args = parser.parse_args(item['cli_path'] + extras)
        if hasattr(args, 'op'):
            assert args.op == item
        assert item['sdk_callable'] == 'quafu.operations.dispatch'
        assert item['side_effect'] in {'read', 'submit', 'mutate', 'local'}
        assert item['input_schema']['type'] == item['output_schema']['type'] == 'object'
    entries.clear()
    assert len(quafu.capabilities()['capabilities']) == 42


@pytest.mark.parametrize('op_id,params', [
    ('missing.op', {}), ('gate.sweep', {'target': 'sim'}), ('gate.open_job', {'target': 'sim', 'shots': True}),
    ('job.wait', {'job_id': JID, 'timeout': float('inf')}), ('job.cancel', {'job_id': JID, 'extra': None}),
    ('devices.calibration', {'target': 'X', 'calibration_id': 'cal'}), ('devices.calibration', {}),
    ('layout.compare', {'qasm': BELL, 'targets': ['X', 4]}), ('qiskit.transpile', {'target': 'X', 'qasm': BELL,
                                                                              'optimization_level': 4}),
    ('ising.submit', {'target': 'X', 'problems': []}), ('devices.list', []), ('devices.list', {1: 'gate'}),
])
def test_validation_errors_precede_network(fake, op_id, params):
    with pytest.raises(BadRequest):
        operations.dispatch(op_id, params, _transport=fake)
    e = operations.run_envelope(op_id, params, _transport=fake)
    assert e['ok'] is False and e['schema_version'] == 1 and not fake.calls
    assert set(e['error']) == {'type', 'code', 'message', 'category', 'retryable', 'details'}


def test_public_devices_and_authenticated_stats_use_injected_client(fake, make_client):
    c = make_client()
    fake.route('GET', '/devices', (200, {'simulator': {'name': 'sim'}}))
    fake.route('GET', '/devices/X', (200, {'name': 'X'}))
    fake.route('GET', '/backends/X/metadata', (200, {'coupling_map': [], 'n_qubits': 5, 'limits': {'wall_s': 30}}))
    fake.route('GET', '/devices/X/calibration', (200, {'id': 'cal-device'}))
    fake.route('GET', '/calibrations/cal-archive', (200, {'id': 'cal-archive'}))
    fake.route('GET', '/stats/me?days=30', (200, {'quota': {}}))
    assert operations.dispatch('devices.list', {'paradigm': 'ising'}, client=c) == {'devices': []}
    assert operations.dispatch('devices.list', client=c)['devices'][0]['name'] == 'sim'
    assert operations.dispatch('devices.get', {'target': 'sim'}, client=c)['name'] == 'sim'
    with pytest.raises(quafu.QuafuError):
        operations.dispatch('devices.get', {'target': 'unknown'}, client=c)
    dev = operations.dispatch('devices.get', {'target': 'X', 'topology': True, 'limits': True}, client=c)
    assert dev['topology']['coupling_map'] == [] and dev['limits'] == {'wall_s': 30}
    assert operations.dispatch('devices.calibration', {'target': 'X'}, client=c)['id'] == 'cal-device'
    assert operations.dispatch('devices.calibration', {'calibration_id': 'cal-archive'}, client=c)['id'] == 'cal-archive'
    assert operations.dispatch('account.stats', client=c, base_url='ignored') == {'quota': {}}
    assert all('Authorization' not in call['headers'] for call in fake.calls[:-1])
    assert fake.calls[-1]['url'] == API + '/stats/me?days=30'
    assert 'Authorization' in fake.calls[-1]['headers']


def test_machine_dispatch_does_not_prompt_for_credentials(fake, monkeypatch):
    monkeypatch.setattr(quafu.oauth, 'interactive', lambda: True)
    monkeypatch.setattr(quafu.client, 'web_login', lambda *a, **k: pytest.fail('Unexpected interactive login'))
    assert operations.run_envelope('auth.whoami', _transport=fake)['error']['type'] == 'NotLoggedIn'


def test_gate_and_job_operations_share_sdk_routes(fake, make_client):
    c = make_client()
    fake.route('POST', '/jobs', accepted())
    fake.route('GET', '/jobs/' + JID + '/status', job_status('Running'), job_status('Finished', finished=1))
    fake.route('GET', '/jobs/' + JID + '/tasks/0?include=counts,executed', task_detail())
    fake.route('GET', '/jobs/' + JID + f'/results?offset=0&limit={RESULT_PAGE}&fields=counts',
               (200, {'seq': [0], 'total': 1, 'status': ['Finished'], 'counts': [{'00': 100}]}))
    fake.route('POST', '/jobs/' + JID + '/tasks', (200, {'task_ids': [JID + '-1']}))
    fake.route('POST', '/jobs/' + JID + '/close', (200, {'open': False}))
    fake.route('POST', '/jobs/' + JID + '/cancel', (200, {'cancelled_now': 1}))
    def run(op_id, **params):
        result = operations.dispatch(op_id, params, client=c)
        _ops_schema.validate(result, _ops_schema.operations_by_id()[op_id]['output_schema'], 'data')
        return result

    assert run('gate.submit', target='sim', qasm=BELL)['job_id'] == JID
    assert run('gate.sweep', target='sim', template=BELL, parameters=[['x', 'rad']], points=[[1]])['n_tasks'] == 1
    assert run('gate.open_job', target='sim')['open']
    r = run('job.results', job_id=JID, wait=False)
    assert r['status'] == 'Running' and r['results'][0]['counts'] == {'00': 60, '11': 40}
    assert fake.paths().count('/jobs/' + JID + '/status') == 1
    assert run('job.status', job_id=JID)['counts']['finished'] == 1
    assert run('job.wait', job_id=JID)['status'] == 'Finished'
    assert run('job.table', job_id=JID, wait=False)['table']['counts'] == [{'00': 100}]
    assert run('job.append', job_id=JID, circuits=BELL, iteration=0)['task_ids'] == [JID + '-1']
    assert run('job.append', job_id=JID, points=[[0]], evaluation_index=0)['task_ids'] == [JID + '-1']
    assert run('job.close', job_id=JID)['open'] is False
    assert run('job.cancel', job_id=JID)['cancelled_now'] == 1
    submit = fake.posts('/jobs')
    assert [r['body']['mode'] for r in submit] == ['single', 'sweep', 'iterative']
    assert submit[0]['body']['shots'] == 1024 and submit[0]['body']['circuit_level'] == 'logical'


def test_ising_and_qubo_operations_return_json_results(fake, make_client, monkeypatch):
    c = make_client()
    problem = {'type': 'qubo', 'num_variables': 2, 'quadratic': [[0, 1, 3]], 'linear': {'1': 2}}
    assert operations.dispatch('ising.energy', {'problem': problem, 'values': [1, 1]}) == {'energy': 5.0}
    rows = Samples({'status': 'Finished', 'task_id': JID + '-0', 'job': {'job_id': JID},
                    'result': {'type': 'samples', 'samples': [{'values': [1, 0], 'energy': -2, 'occurrences': 4}]}})
    monkeypatch.setattr(c, 'solve_ising', lambda **kw: rows)
    monkeypatch.setattr(c, 'solve_qubo', lambda **kw: rows)
    monkeypatch.setattr(c, 'submit_problems', lambda problems, **kw: quafu.Job(c, JID, n_tasks=len(problems)))
    params = {'target': 'X', 'quadratic': [[1, 2], [0, 3]]}
    for op_id in ('ising.solve', 'qubo.solve'):
        answer = operations.dispatch(op_id, params, client=c)
        assert answer['best'] == {'values': [1, 0], 'energy': -2, 'occurrences': 4}
        assert answer['ok'] and answer['energies'] == [-2]
    answer = operations.dispatch('ising.submit', {'target': 'X', 'problems': [problem, problem]}, client=c)
    assert answer['n_tasks'] == 2


def test_cli_exact_envelope_and_legacy_whoami(fake, capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, '_transport', fake)
    monkeypatch.setenv('QUAFU_API_KEY', KEY)
    fake.route('GET', '/auth/me', ME)
    fake.route('GET', '/devices', (200, {'simulator': {'name': 'sim'}}))
    fake.route('POST', '/jobs', accepted())
    assert cli.main(['--base-url', BASE, 'devices', '--json', '--paradigm', 'gate']) == 0
    assert json.loads(capsys.readouterr().out) == operations.run_envelope('devices.list', {'paradigm': 'gate'},
                                                                        base_url=BASE, _transport=fake)
    assert cli.main(['whoami', '--json']) == 0
    assert json.loads(capsys.readouterr().out) == operations.dispatch('auth.whoami', _transport=fake)
    path = tmp_path / 'bell.qasm'
    path.write_text(BELL, encoding='utf-8')
    assert cli.main(['submit', 'sim', '--qasm-file', str(path)]) == 0
    assert json.loads(capsys.readouterr().out)['data']['job_id'] == JID
    assert cli.main(['submit', 'sim', '--input-json', '{"target":"X"}']) == 1
    assert json.loads(capsys.readouterr().out)['error']['code'] == 'invalid_params'
    assert cli.main(['submit', '--input-json', '{}']) == 1
    assert json.loads(capsys.readouterr().out) == operations.run_envelope('gate.submit', {})


def test_doctor_draft_and_error_details_are_safe(fake, monkeypatch, tmp_path):
    monkeypatch.setenv('QUAFU_CONFIG_DIR', str(tmp_path))
    offline = operations.dispatch('support.doctor', _transport=fake)
    assert offline['ok'] and offline['config_dir'] == str(tmp_path) and not fake.calls
    fake.route('GET', '/healthz', (200, {'contract_version': '0.3.0'}))
    assert operations.dispatch('support.doctor', {'online': True}, _transport=fake)['checks']['platform'] == {
        'ok': True, 'contract_version': '0.3.0'}
    fake.route('GET', '/healthz', (500, {'detail': 'Offline'}))
    assert not operations.dispatch('support.doctor', {'online': True}, _transport=fake)['ok']
    repos = operations.dispatch('support.repos')['repositories']
    assert any(row['slug'] == 'QUAFU-Quantum/quafu-sdk' for row in repos)
    draft = operations.dispatch('support.issue_draft', {
        'repo': 'quafu-sdk', 'title': 'Issue', 'summary': 'Example',
        'error_text': 'Authorization: Bearer %s. Password: example' % KEY,
        'reproduction': ['Run the command', 'Read the response'], 'job_id': JID,
    })
    assert draft['issues_url'].endswith('/quafu-sdk/issues') and JID in draft['body']
    assert KEY not in draft['body'] and 'Password: example' not in draft['body'] and '2. Read the response' in draft['body']
    e = operations.error_envelope(DeviceUnavailable('Rejected %s.' % KEY, category='runtime.deviceUnavailable',
                                                    vars={'id': 3, 'token': KEY}))
    assert KEY not in json.dumps(e) and e['error']['details']['vars']['id'] == 3
    assert e['error']['retryable']
    assert not operations.error_envelope(SubmitUncertain('Unknown outcome'))['error']['retryable']


def test_qiskit_operations_bind_compile_and_submit(fake, make_client):
    pytest.importorskip('qiskit')
    c = make_client()
    fake.route('GET', '/devices', (200, {'simulator': {'name': 'sim'}}))
    fake.route('GET', '/backends/X/metadata', (200, {'name': 'X', 'physical_qubits': [84, 85], 'n_qubits': 2,
                                                  'basis_gates': ['h', 'cx', 'rz', 'sx', 'x'],
                                                  'coupling_map': [[84, 85], [85, 84]]}))
    fake.route('POST', '/jobs', accepted())
    assert operations.dispatch('qiskit.backends', client=c) == {'backends': ['sim']}
    assert operations.dispatch('qiskit.backend', {'target': 'X'}, client=c)['physical_qubits'] == [84, 85]
    compiled = operations.dispatch('qiskit.transpile', {'target': 'X', 'qasm': BELL, 'initial_layout': [84, 85]},
                                   client=c)
    assert compiled['physical_qubits'] == [84, 85] and 'q[86]' in compiled['qasm']
    spec = {'num_qubits': 1, 'num_clbits': 1, 'gates': [
        {'name': 'rx', 'qubits': [0], 'params': ['theta']}, {'name': 'measure', 'qubits': [0], 'clbits': [0]}]}
    p = {'circuit_spec': spec, 'names': ['angle'], 'points': [[0.5]]}
    bound = operations.dispatch('qiskit.bind', p)
    assert bound['parameters'] == [{'name': 'angle', 'symbol': 'theta', 'unit': 'rad'}]
    assert 'rx(0.5)' in bound['circuits'][0]['qasm']
    assert operations.dispatch('qiskit.sweep', dict(p, target='X'), client=c)['job_id'] == JID
    template = 'OPENQASM 2.0; include "qelib1.inc"; qreg q[1]; rx({{a}}) q[0];'
    assert operations.dispatch('qiskit.bind', {'qasm': template, 'points': [0.5]})['circuits'] == [
        {'qasm': 'OPENQASM 2.0;\ninclude "qelib1.inc";\nqreg q[1];\nrx(0.5) q[0];', 'parameter_values': {'a': 0.5}}]
    bad = {'num_qubits': 1, 'gates': [{'name': 'h', 'qubits': [1]}]}
    assert operations.run_envelope('qiskit.bind', {'circuit_spec': bad, 'points': [0]})['error']['code'] == 'invalid_circuit'


def test_output_schema_and_connection_options(monkeypatch):
    seen = {}

    class Transport:
        def __init__(self, **kwargs):
            seen.update(kwargs)

    monkeypatch.setattr(operations, 'HTTPTransport', Transport)
    ctx = operations._Context(None, BASE, 'proxy.test:80', '/ca.pem', None)
    assert isinstance(ctx.transport, Transport) and ctx.transport is ctx.transport
    assert seen == {'proxy': 'proxy.test:80', 'ca_bundle': '/ca.pem'}
    for op_id, params in [
        ('meta.capabilities', None), ('support.repos', None), ('algorithm.list', None),
        ('algorithm.describe', {'name': 'vqe'}), ('kb.status', None), ('config.get', {'key': 'language'}),
    ]:
        result = operations.dispatch(op_id, params)
        schema = _ops_schema.operations_by_id()[op_id]['output_schema']
        _ops_schema.validate(result, schema, 'data')


def test_operation_discovery_and_local_unrelated_paths_do_not_import_optional_packages():
    code = '''
import sys
class BlockOptional:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'qiskit', 'quafu_algorithms'}:
            raise AssertionError(fullname)
sys.meta_path.insert(0, BlockOptional())
import quafu
from quafu.operations import dispatch
assert quafu.capabilities()['capabilities']
assert dispatch('algorithm.list')['algorithms']
assert dispatch('algorithm.describe', {'name': 'vqe'})['input_schema']
assert dispatch('meta.capabilities')['sdk_version'] == quafu.__version__
'''
    proc = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=SUBPROCESS_TIMEOUT)
    assert proc.returncode == 0, proc.stderr
