import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Barrier
from types import SimpleNamespace

import pytest

import quafu
from quafu import _algo, client as client_module
from quafu.errors import BadRequest, QuafuError


NAMES = {'vqe', 'qaoa', 'grover_adaptive', 'quantum_kernel', 'vqc', 'qcbm', 'amplitude_estimation',
         'qrng', 'fair_draw', 'deutsch'}
QASM = 'OPENQASM 2.0; include "qelib1.inc"; qreg q[1]; h q[0];'


class PackageExecutionError(Exception):
    def __init__(self):
        super().__init__('Unavailable results')
        self.job_id = 'job-test'
        self.record = {'job_id': self.job_id, 'groups': []}


@pytest.fixture
def package(monkeypatch):
    stub = SimpleNamespace(
        AlgorithmExecutionError=PackageExecutionError,
        QUBOProblem=lambda **kwargs: SimpleNamespace(**kwargs),
        VQCModel=lambda **kwargs: SimpleNamespace(**kwargs),
        QCBMModel=lambda **kwargs: SimpleNamespace(**kwargs),
    )
    monkeypatch.setattr(_algo, 'import_module', lambda name: stub)
    return stub


def test_algorithm_discovery_does_not_load_optional_dependencies(monkeypatch):
    def fail(name):
        pytest.fail('discovery imported %s' % name)

    monkeypatch.setattr(_algo, 'import_module', fail)
    catalog = _algo.list_algorithms()['algorithms']
    assert {item['name'] for item in catalog} == NAMES
    assert len(catalog) == len(NAMES)
    assert all(item['optional_deps'] == ['quafu-algorithms'] for item in catalog)
    assert _algo.describe('quantum_kernel')['callable'] == 'quafu_algorithms.fidelity_kernel'
    spec = _algo.describe('vqe')['input_schema']
    assert set(spec['required']) == {'ansatz', 'hamiltonian'}
    spec['properties']['backend']['default'] = 'changed'
    assert _algo.describe('qrng')['input_schema']['properties']['backend']['default'] == 'simulator'
    with pytest.raises(BadRequest, match='Unknown algorithm'):
        _algo.describe([])


@pytest.mark.parametrize(('name', 'function', 'args', 'field', 'expected'), [
    ('qaoa', 'qaoa', {'problem': {'type': 'qubo', 'num_variables': 2, 'linear': [1, 0]}},
     'problem', SimpleNamespace(num_variables=2, linear=[1, 0])),
    ('vqc', 'vqc', {'mode': 'predict', 'data': [0.4], 'model': {'theta': [0.2]}},
     'model', SimpleNamespace(theta=[0.2])),
    ('qcbm', 'qcbm', {'mode': 'sample', 'data': {'angles': [0.2]}},
     'data', SimpleNamespace(angles=[0.2])),
    ('qrng', 'qrng', {'n_qubits': 1, 'backend': 'replay', 'counts': {'0': 3}}, 'counts', {'0': 3}),
    ('fair_draw', 'fair_draw', {'public_seed': '00ff'}, 'public_seed', bytes([0, 255])),
    ('fair_draw', 'fair_draw', {'public_seed': [0, 255]}, 'public_seed', bytes([0, 255])),
    ('deutsch', 'deutsch', {'f0': 0, 'f1': 1}, 'f0', 0),
])
def test_algorithm_specific_arguments(package, name, function, args, field, expected):
    def execute(**arguments):
        assert arguments[field] == expected
        if name == 'fair_draw':
            return {'public_seed': arguments[field]}
        return {'available': True}

    setattr(package, function, execute)
    out = _algo.run(name, args)
    assert out == ({'public_seed': '00ff'} if name == 'fair_draw' else {'available': True})
    json.dumps(out, allow_nan=False)


@pytest.mark.parametrize(('name', 'function', 'parameters', 'field'), [
    ('vqe', 'vqe', {'ansatz': {'num_qubits': 1, 'gates': [{'name': 'ry', 'qubits': [0], 'params': ['theta']}]},
                   'hamiltonian': {'Z': 1}}, 'ansatz'),
    ('amplitude_estimation', 'amplitude_estimation', {'state_preparation': QASM, 'grover_operator': {'qasm': QASM},
                                                       'objective_qubit': 0}, 'state_preparation'),
    ('deutsch', 'deutsch', {'f0': QASM}, 'f0'),
])
def test_qiskit_input_and_result_conversion(package, name, function, parameters, field):
    from qiskit import QuantumCircuit

    @dataclass
    class Result:
        circuit: QuantumCircuit
        _internal: object = object()

    def execute(**values):
        circuit = values[field]
        assert isinstance(circuit, QuantumCircuit)
        if name == 'vqe':
            assert [arg.name for arg in circuit.parameters] == ['theta']
            circuit = circuit.assign_parameters([0.5])
        if name == 'amplitude_estimation':
            assert values['grover_operator'] == circuit
        return Result(circuit)

    setattr(package, function, execute)
    out = _algo.run(name, parameters)
    assert set(out) == {'circuit'}
    assert out['circuit'].startswith('OPENQASM 2.0;')


@pytest.mark.parametrize(('name', 'function', 'field'), [
    ('grover_adaptive', 'grover_adaptive_search', 'rng'),
    ('quantum_kernel', 'fidelity_kernel', 'seed'),
])
def test_seed_to_generator_and_scientific_result_conversion(package, name, function, field):
    import numpy as np

    def execute(rng):
        assert isinstance(rng, np.random.Generator)
        assert rng.integers(10) == np.random.default_rng(14).integers(10)
        return {'matrix': np.array([[1, 2]]), 'float': np.float32(0.5), 'integer': np.int64(2),
                'tuple': (False, np.bool_(True), None)}

    setattr(package, function, execute)
    assert _algo.run(name, {field: 14}) == {
        'matrix': [[1, 2]], 'float': 0.5, 'integer': 2, 'tuple': [False, True, None],
    }
    with pytest.raises(BadRequest, match='integer seed'):
        _algo.run(name, {'seed': 14, 'rng': 14})


def test_client_scope_is_isolated_and_restored(package, monkeypatch):
    barrier = Barrier(2)

    class Client:
        def __init__(self, marker):
            self.marker = marker

        def __bool__(self):
            return False

        def submit(self, circuits, target, **kwargs):
            return self.marker, target

        def job(self, job_id):
            return self.marker, job_id

    def execute(backend):
        barrier.wait(timeout=5)
        return {'submission': quafu.submit(QASM, target=backend), 'job': quafu.job('job-test')}

    package.qrng = execute
    monkeypatch.setattr(client_module, 'Client', lambda: Client('default'))
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_algo.run, 'qrng', {'backend': marker}, client=Client(marker))
                   for marker in ('first', 'second')]
        for marker, future in zip(('first', 'second'), futures):
            assert future.result(timeout=5) == {'submission': [marker, marker], 'job': [marker, 'job-test']}
    assert client_module._algorithm_client.get() is None
    assert quafu.submit(QASM, target='sim') == ('default', 'sim')
    assert quafu.job('job-test') == ('default', 'job-test')


def test_missing_dependency_and_argument_validation(monkeypatch):
    def missing(name):
        raise ImportError(name)

    monkeypatch.setattr(_algo, 'import_module', missing)
    with pytest.raises(QuafuError, match='quafu-algorithms>=0.3.0,<0.4') as exc:
        _algo.run('qrng', {})
    assert exc.value.code == 'optional_dependency_missing'
    with pytest.raises(BadRequest, match='JSON object'):
        _algo.run('qrng', [])
    with pytest.raises(BadRequest, match='Unknown algorithm'):
        _algo.run('not_an_algorithm', {})


@pytest.mark.parametrize(('name', 'params', 'error'), [
    ('fair_draw', {'public_seed': 'not hex'}, 'public_seed'),
    ('fair_draw', {'public_seed': [False]}, 'public_seed'),
    ('fair_draw', {'public_seed': [256]}, 'public_seed'),
    ('grover_adaptive', {'rng': 'not an integer'}, 'integer seed'),
    ('qaoa', {'problem': {'type': 'ising'}}, 'qubo'),
    ('qrng', {'unexpected': True}, 'unexpected'),
])
def test_invalid_algorithm_arguments(package, name, params, error):
    package.fair_draw = package.grover_adaptive_search = package.qaoa = package.qrng = lambda: {}
    with pytest.raises(BadRequest, match=error):
        _algo.run(name, params)


@pytest.mark.parametrize('unsupported', [float('nan'), object(), 42])
def test_invalid_algorithm_results(package, unsupported):
    package.qrng = lambda **kw: unsupported
    with pytest.raises(QuafuError, match='unsupported result') as exc:
        _algo.run('qrng', {})
    assert exc.value.code == 'invalid_algorithm_result'


def test_algorithm_execution_error_has_job_record_and_restores_context(package):
    def execute():
        raise PackageExecutionError()

    package.qrng = execute
    original = object()
    token = client_module._algorithm_client.set(original)
    try:
        with pytest.raises(_algo.AlgorithmExecutionError) as exc:
            _algo.run('qrng', {}, client=object())
        assert exc.value.job_id == 'job-test'
        assert exc.value.body['record'] == {'job_id': 'job-test', 'groups': []}
        assert client_module._algorithm_client.get() is original
    finally:
        client_module._algorithm_client.reset(token)
