"""JSON adapters for the public quafu-algorithms API."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import fields, is_dataclass
from importlib import import_module
from math import isfinite
from numbers import Integral, Real

from ._i18n import t
from ._qasm import is_qiskit_circuit, qiskit_to_qasm
from .client import _algorithm_client
from .errors import BadRequest, QuafuError


_MISSING = object()
_DEPENDENCY = 'quafu-algorithms>=0.3.0,<0.4'


def _option(kind, default=_MISSING, **constraints):
    schema = dict(constraints, type=kind)
    if default is not _MISSING:
        schema['default'] = default
    return schema


def _schema(*required, **properties):
    return {'type': 'object', 'properties': properties, 'required': list(required),
            'additionalProperties': False}


_NUMBER = _option('number')
_INTEGER = _option('integer')
_TEXT = _option('string')
_NUMBERS = _option('array', items=_NUMBER)
_INTEGERS = _option('array', items=_INTEGER)
_MATRIX = _option('array', items=_NUMBERS)
_ARRAY_OR_NULL = _option(['array', 'null'], None)
_INT_OR_NULL = _option(['integer', 'null'], None)
_BACKEND = _option('string', 'simulator')
_TIMEOUT = _option(['number', 'null'], None, minimum=0)
_COUNTS = _option('object', additionalProperties=_option('integer', minimum=0))
_CIRCUIT = {'anyOf': [_TEXT, _option('object')]}
_MODEL = _schema('theta', theta=_NUMBERS, threshold=_option('number', 0.5))
_QCBM_MODEL = _schema('angles', angles=_NUMBERS)

# Store the signatures so discovery works in a base SDK installation. The optional runner owns shot defaults.
_ALGORITHMS = {
    'vqe': ('vqe', 'algorithmmsg.vqe', _schema(
        'hamiltonian', 'ansatz', hamiltonian=_option('object', additionalProperties=_NUMBER), ansatz=_CIRCUIT,
        initial=_ARRAY_OR_NULL, optimizer=_option('string', 'cobyla'), backend=_BACKEND,
        shots=_INTEGER, max_rounds=_option('integer', 200), timeout=_TIMEOUT)),
    'qaoa': ('qaoa', 'algorithmmsg.qaoa', _schema(
        'problem', problem=_schema(
            'num_variables', num_variables=_INTEGER, quadratic=_MATRIX, linear={'anyOf': [_NUMBERS, _MATRIX]},
            offset=_option('number', 0), type=_option('string', 'qubo', enum=['qubo'])),
        layers=_option('integer', 1), initial=_ARRAY_OR_NULL, optimizer=_option('string', 'cobyla'),
        backend=_BACKEND, shots=_INTEGER, max_rounds=_option('integer', 200),
        wait=_option('boolean', True), cvar_fraction=_option('number', 1), cardinality=_INT_OR_NULL,
        feasible_initial=_ARRAY_OR_NULL, warm_start=_ARRAY_OR_NULL, cost_scale=_option(['number', 'null'], None),
        seed=_INT_OR_NULL, timeout=_TIMEOUT)),
    'grover_adaptive': ('grover_adaptive_search', 'algorithmmsg.grover', _schema(
        'scores', scores=_NUMBERS, max_failures=_option('integer', 5), rng=_INT_OR_NULL, seed=_INT_OR_NULL,
        backend=_BACKEND, shots=_INTEGER, threshold=_option(['number', 'null'], None),
        iterations=_INT_OR_NULL, max_rounds=_INT_OR_NULL, timeout=_TIMEOUT)),
    'quantum_kernel': ('fidelity_kernel', 'algorithmmsg.kernel', _schema(
        'X_a', 'X_b', X_a=_MATRIX, X_b=_MATRIX, bandwidth=_option('number', 1),
        backend=_BACKEND, shots=_option(['integer', 'null']), rng=_INT_OR_NULL, seed=_INT_OR_NULL, timeout=_TIMEOUT)),
    'vqc': ('vqc', 'algorithmmsg.vqc', _schema(
        'data', 'mode', data=_option('array'), mode=_option('string', enum=['train', 'predict']),
        model={'anyOf': [_MODEL, _option('null')]}, backend=_BACKEND, initial=_ARRAY_OR_NULL,
        threshold=_option('number', 0.5), steps=_option('integer', 20), rate=_option('number', 0.8),
        shots=_option(['integer', 'null']), seed=_INT_OR_NULL, timeout=_TIMEOUT)),
    'qcbm': ('qcbm', 'algorithmmsg.qcbm', _schema(
        'data', 'mode', data={'anyOf': [_NUMBERS, _QCBM_MODEL]}, mode=_option('string', enum=['train', 'sample']),
        backend=_BACKEND, max_rounds=_option('integer', 200), shots=_INTEGER,
        seed=_INT_OR_NULL, timeout=_TIMEOUT)),
    'amplitude_estimation': ('amplitude_estimation', 'algorithmmsg.amplitude', _schema(
        'state_preparation', 'objective_qubit', state_preparation=_CIRCUIT,
        grover_operator={'anyOf': [_CIRCUIT, _option('null')]}, objective_qubit=_INTEGER,
        powers={'anyOf': [_INTEGERS, _option('null')]}, backend=_BACKEND, shots=_INTEGER,
        seed=_INT_OR_NULL, timeout=_TIMEOUT, grid_size=_option('integer', 200001),
        confidence_level=_option(['number', 'null'], None))),
    'qrng': ('qrng', 'algorithmmsg.qrng', _schema(
        n_qubits=_option('integer', 8), shots=_INTEGER, backend=_BACKEND,
        seed=_INT_OR_NULL, timeout=_TIMEOUT, counts={'anyOf': [_COUNTS, _option('null')]})),
    'fair_draw': ('fair_draw', 'algorithmmsg.draw', _schema(
        'candidates', 'k', 'counts', 'draw_id', 'commitment', 'public_seed',
        candidates=_option('array', items=_TEXT), k=_INTEGER, counts=_COUNTS, draw_id=_TEXT,
        commitment=_TEXT, public_seed={'anyOf': [_TEXT, _option('array', items=_option('integer', minimum=0,
                                                                                       maximum=255))]})),
    'deutsch': ('deutsch', 'algorithmmsg.deutsch', _schema(
        'f0', f0={'anyOf': [_INTEGER, _CIRCUIT]}, f1=_INT_OR_NULL, backend=_BACKEND,
        shots=_INTEGER, seed=_INT_OR_NULL, timeout=_TIMEOUT)),
}


def _entry(name):
    if not isinstance(name, str) or name not in _ALGORITHMS:
        raise BadRequest(t('algorithmmsg.unknown', name), code='unknown_algorithm')
    return _ALGORITHMS[name]


def _summary(name):
    function, message, _ = _entry(name)
    return {'name': name, 'summary': t(message), 'callable': 'quafu_algorithms.' + function,
            'optional_deps': ['quafu-algorithms']}


def list_algorithms():
    """Return the supported algorithm names without loading optional packages."""
    return {'algorithms': [_summary(name) for name in _ALGORITHMS]}


def describe(name):
    """Describe the JSON arguments for an algorithm."""
    return dict(_summary(name), input_schema=deepcopy(_entry(name)[2]))


def _public_seed(value):
    if isinstance(value, str):
        try:
            return bytes.fromhex(value)
        except ValueError:
            pass
    if isinstance(value, list) and all(type(byte) is int and 0 <= byte <= 255 for byte in value):
        return bytes(value)
    raise ValueError(t('algorithmmsg.seed'))


def _input_arguments(package, name, params):
    arguments = dict(params)
    if name in ('vqe', 'amplitude_estimation', 'deutsch'):
        circuit_fields = {'vqe': ('ansatz',), 'amplitude_estimation': ('state_preparation', 'grover_operator'),
                          'deutsch': ('f0',)}
        for field in circuit_fields[name]:
            if isinstance(arguments.get(field), (str, dict)):
                from ._circuit_spec import circuit_from_spec
                arguments[field] = circuit_from_spec(arguments[field])
    if name == 'qaoa' and isinstance(arguments.get('problem'), dict):
        problem = dict(arguments['problem'])
        problem_type = problem.pop('type', 'qubo')
        if problem_type != 'qubo':
            raise ValueError(t('ising.type_invalid', repr('qubo'), problem_type))
        arguments['problem'] = package.QUBOProblem(**problem)
    if name == 'vqc' and isinstance(arguments.get('model'), dict):
        arguments['model'] = package.VQCModel(**arguments['model'])
    if name == 'qcbm' and arguments.get('mode') == 'sample' and isinstance(arguments.get('data'), dict):
        arguments['data'] = package.QCBMModel(**arguments['data'])
    if name == 'fair_draw' and 'public_seed' in arguments:
        arguments['public_seed'] = _public_seed(arguments['public_seed'])
    if name in ('grover_adaptive', 'quantum_kernel') and ('rng' in arguments or 'seed' in arguments):
        rng, seed = arguments.pop('rng', None), arguments.pop('seed', None)
        supplied = [value for value in (rng, seed) if value is not None]
        if len(supplied) > 1 or (supplied and type(supplied[0]) is not int):
            raise ValueError(t('algorithmmsg.rng'))
        if supplied:
            from numpy.random import default_rng
            arguments['rng'] = default_rng(supplied[0])
    return arguments


def _json_value(value):
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, Integral):
        return int(value)
    if isinstance(value, Real):
        numeric = float(value)
        if isfinite(numeric):
            return numeric
        raise ValueError(type(value).__name__)
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, bytes):
        return value.hex()
    if is_qiskit_circuit(value):
        from qiskit.exceptions import QiskitError
        try:
            return qiskit_to_qasm(value)
        except QiskitError as error:
            raise ValueError(str(error)) from error
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _json_value(getattr(value, field.name)) for field in fields(value)
                if not field.name.startswith('_')}
    if type(value).__module__.split('.')[0] == 'numpy':
        return _json_value(value.tolist())
    raise TypeError(type(value).__name__)


class AlgorithmExecutionError(QuafuError):
    """An optional algorithm submitted a job and could not produce its result."""

    def __init__(self, name, error):
        self.job_id = error.job_id
        self.category = 'execution'
        self.retryable = False
        super().__init__(t('algorithmmsg.failed', name, error), code='algorithm_execution_failed',
                         body={'job_id': self.job_id, 'record': _json_value(error.record)})


def run(name, params, *, client=None):
    """Execute an algorithm with JSON arguments and return its serialized result fields."""
    function, _, _ = _entry(name)
    if not isinstance(params, dict):
        raise BadRequest(t('algorithmmsg.params'), code='invalid_arguments')
    try:
        package = import_module('quafu_algorithms')
        execute = getattr(package, function)
    except (ImportError, AttributeError) as error:
        raise QuafuError(t('algorithmmsg.need_package', 'pip install "%s"' % _DEPENDENCY),
                         code='optional_dependency_missing') from error
    execution_error = getattr(package, 'AlgorithmExecutionError', ())
    token = _algorithm_client.set(client) if client is not None else None
    try:
        result = execute(**_input_arguments(package, name, params))
    except execution_error as error:
        raise AlgorithmExecutionError(name, error) from error
    except (TypeError, ValueError, OverflowError) as error:
        raise BadRequest(t('algorithmmsg.invalid', name, error), code='invalid_arguments') from error
    finally:
        if token is not None:
            _algorithm_client.reset(token)
    try:
        value = _json_value(result)
        if not isinstance(value, dict):
            raise TypeError(type(result).__name__)
        return value
    except (TypeError, ValueError, OverflowError) as error:
        raise QuafuError(t('algorithmmsg.result', name, error), code='invalid_algorithm_result') from error
