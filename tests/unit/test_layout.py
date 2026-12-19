import json

import pytest

from quafu import _layout
from quafu.errors import BadRequest
from ..helpers import BELL

ONE = 'OPENQASM 2.0; include "qelib1.inc"; qreg q[1]; creg c[1]; h q[0]; measure q -> c;'
TRIANGLE = 'OPENQASM 2.0; qreg q[3]; cx q[0],q[1]; cx q[1],q[2]; cx q[0],q[2];'


def _device(fake, target, indices, edges, *, measured=None, **fields):
    fake.route('GET', '/backends/%s/metadata' % target, (200, {
        'name': target, 'device': target, 'n_qubits': len(indices), 'calibration_id': 'calibration',
        'coupling_map': edges, **fields,
    }))
    fake.route('GET', '/devices/%s/calibration' % target, (200, {
        'id': 'calibration', 'qubits': [
            {'index': i, 't1_us': val, 't2_us': val, 'readout_fidelity_0': .9, 'readout_fidelity_1': .8}
            for i, val in zip(indices, range(10, 10 + len(indices)))
        ],
        'couplers': [{'qubits': edge, 'cz_fidelity': {'value': .95}} for edge in edges],
        'measured': measured,
    }))


def test_parse_counts_broadcast_gates_and_weighted_interactions():
    qasm = '''
    OPENQASM 2.0;
    include "qelib1.inc";
    // another qreg q[100];
    gate custom(a) x,y { rx(a) x; cx x,y; }
    opaque other a,b,c;
    qreg a [2];
    qreg b[3];
    creg c[2];
    h a;
    custom(sin(pi / 2)) a,b[1];
    if(c==2) cx b[1],a[0];
    barrier a,b;
    reset a[1];
    measure a -> c;
    '''
    result = _layout.parse(qasm)
    assert result == {
        'logical_qubits': [0, 1, 3], 'n_qubits': 3, 'n_qubits_declared': 5,
        'one_qubit_gates': 2, 'two_qubit_gates': 3, 'higher_arity_gates': 0,
        'gate_counts': {'h': 2, 'custom': 2, 'cx': 1},
        'interactions': [{'qubits': [0, 3], 'weight': 2}, {'qubits': [1, 3], 'weight': 1}],
    }


def test_high_arity_calls_require_connectivity():
    result = _layout.parse('OPENQASM 2.0; qreg q[3]; ccx q[0], q[1], q[2];')
    assert result['two_qubit_gates'] == 0 and result['higher_arity_gates'] == 1
    assert result['interactions'] == [{'qubits': pair, 'weight': 1} for pair in ([0, 1], [0, 2], [1, 2])]


@pytest.mark.parametrize('qasm', [
    '', 'OPENQASM 3.0; qubit[2] q;', 'OPENQASM 2.0; qreg q[2]', 'OPENQASM 2.0; qreg q[0];',
    'OPENQASM 2.0; qreg q[2]; h q[2];', 'OPENQASM 2.0; qreg q[2]; rx((1) q[0];',
    'OPENQASM 2.0; qreg q[2]; cx q[0],q[0];', 'OPENQASM 2.0; creg c[2];',
    'OPENQASM 2.0; qreg q[2]; qreg p[3]; cx q,p;',
    'OPENQASM 2.0; qreg q[2]; creg c[3]; measure q -> c;',
])
def test_bad_qasm_reports_bad_request(qasm):
    with pytest.raises(BadRequest) as failure:
        _layout.parse(qasm)
    assert failure.value.code == 'invalid_qasm'


def test_nonzero_layout_uses_calibration_overlay_and_excludes_failed_and_marginal_edges(fake, make_client):
    _device(fake, 'Xiang', [84, 85, 86, 87], [[84, 85], [84, 87], [85, 86], [86, 87]], measured={
        'qubits': [{'index': 85, 'readout_fidelity_0': 1.0, 'readout_fidelity_1': .99}],
        'couplers': [{'qubits': [84, 85], 'census': 'fail'}, {'qubits': [87, 84], 'census': 'edge'},
                     {'qubits': [85, 86], 'census': 'pass'}, {'qubits': [86, 87], 'census': None}],
    })
    result = _layout.recommend(make_client(), 'Xiang', BELL, top=4)
    assert result['eligible'] and result['calibration_id'] == 'calibration'
    results = result['layouts']
    assert len(results) == 4
    assert {frozenset(r['physical_qubits']) for r in results} == {frozenset((85, 86)), frozenset((86, 87))}
    first = results[0]
    assert first['calibration_id'] == 'calibration'
    assert first['virtual_to_physical'] == {'0': 85, '1': 86}
    assert first['physical_qubits'] == [85, 86] and first['estimated_swaps'] == 0
    assert first['score_breakdown']['census_pass'] == 1
    assert first['score_breakdown']['readout_fidelity'] > results[-1]['score_breakdown']['readout_fidelity']
    assert first['score_breakdown']['t1'] > 0 and first['score_breakdown']['t2'] > 0
    assert json.loads(json.dumps(result)) == result


def test_empty_coupling_supports_an_isolated_wire_but_rejects_entanglement(fake, make_client):
    _device(fake, 'Dongling', [84, 85], [])
    client = make_client()
    one = _layout.recommend(client, 'Dongling', ONE, top=5)
    assert [item['physical_qubits'] for item in one['layouts']] == [[85], [84]]
    multi = _layout.recommend(client, 'Dongling', BELL)
    assert not multi['eligible'] and not multi['layouts'] and 'coupler' in multi['rejection_reasons'][0]


def test_beam_prioritizes_zero_swaps_over_routing_and_estimates_when_needed(fake, make_client):
    _device(fake, 'triangle', [0, 1, 2], [[0, 1], [1, 2], [2, 0]])
    _device(fake, 'path', [0, 1, 2], [[0, 1], [1, 2]])
    _device(fake, 'disconnected', [0, 1, 2], [[0, 1]])
    result = _layout.compare(make_client(), ['path', 'triangle', 'disconnected', 'missing'], TRIANGLE)
    path, triangle, disconnected, missing = result['targets']
    assert path['layouts'][0]['estimated_swaps'] == 1
    assert triangle['layouts'][0]['estimated_swaps'] == 0
    assert not disconnected['eligible'] and disconnected['rejection_reasons']
    assert not missing['eligible'] and missing['rejection_reasons']
    example = _layout.recommend(make_client(), 'path', BELL, top=5)
    assert [item['estimated_swaps'] for item in example['layouts']] == [0, 0, 0, 0, 1]


def test_ideal_sim_and_limits_and_ising(fake, make_client):
    fake.route('GET', '/backends/sim/metadata', (200, {'name': 'sim', 'coupling_map': None, 'n_qubits': 4}))
    fake.route('GET', '/backends/ising/metadata', (200, {'name': 'ising', 'paradigm': 'ising'}))
    _device(fake, 'limited', [0, 1], [[0, 1]], limits={'max_qubits': 1, 'qubit_count': 'active'})
    client = make_client()
    results = _layout.compare(client, ['sim', 'ising', 'limited'], BELL)['targets']
    sim, ising, limited = results
    assert sim['eligible'] and sim['layouts'][0]['estimated_swaps'] == 0
    assert not ising['eligible'] and not limited['eligible']
    assert '/devices/sim/calibration' not in fake.paths()


def test_layout_without_calibration_uses_metadata_edges_and_applies_metadata_overlay(fake, make_client):
    fake.route('GET', '/backends/offset/metadata', (200, {
        'name': 'offset', 'n_qubits': 2, 'coupling_map': [[84, 85]],
        'measured_edges': {'84-85': {'state': 'marginal'}},
    }))
    result = _layout.recommend(make_client(), 'offset', BELL)
    assert not result['eligible'] and 'coupler' in result['rejection_reasons'][0]
    result = _layout.recommend(make_client(), 'offset', ONE)
    assert [row['physical_qubits'] for row in result['layouts']] == [[84], [85]]


@pytest.mark.parametrize('top', [True, 0, 51])
def test_layout_top_bounds(fake, make_client, top):
    with pytest.raises(BadRequest):
        _layout.recommend(make_client(), 'sim', BELL, top=top)
    assert fake.calls == []
