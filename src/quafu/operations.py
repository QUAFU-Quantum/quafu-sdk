"""Versioned JSON operations shared by CLI and other integrations."""

import json
import os
from copy import deepcopy

from . import _i18n, _ops_schema
from ._doctor import redact
from ._i18n import t
from .client import Client, login, logout, _noninteractive
from .config import resolve_base_url
from .errors import (AuthError, BadRequest, DeviceUnavailable, NotReady, ProtocolError,
                     QuafuError, QuotaError, ServerUnavailable, SubmitUncertain, Timeout)
from .transport import HTTPTransport


def capabilities():
    """Return a fresh copy of the bundled capability manifest."""
    return deepcopy(_ops_schema.manifest())


class _Context:
    def __init__(self, client, base_url, proxy, ca_bundle, transport):
        self._client = client
        self._base_url = base_url
        self._proxy = proxy
        self._ca_bundle = ca_bundle
        self._transport = transport

    @property
    def base_url(self):
        return self._client.base_url if self._client is not None else resolve_base_url(self._base_url)

    @property
    def transport(self):
        if self._client is not None:
            return self._client._transport
        if self._transport is None:
            self._transport = HTTPTransport(
                proxy=self._proxy or os.environ.get('QUAFU_PROXY'),
                ca_bundle=self._ca_bundle or os.environ.get('QUAFU_CA_BUNDLE'))
        return self._transport

    def client(self):
        if self._client is None:
            self._client = Client(base_url=self.base_url, _transport=self.transport)
        return self._client


def _job_data(job):
    return {'job_id': job.id, 'target': job.target, 'status': job._status,
            'open': job.open, 'n_tasks': job.n_tasks, 'paradigm': job.paradigm}


def _result_data(result):
    from .ising import Samples

    data = dict(vars(result), ok=result.ok)
    if isinstance(result, Samples):
        data.update(samples=None if result.samples is None else [s._asdict() for s in result.samples],
                    best=result.best._asdict() if result.best is not None else None, energies=result.energies)
    return data


def _circuits(value):
    return [value] if isinstance(value, dict) else value


def _handle_auth(action, p, ctx):
    if action == 'whoami':
        return ctx.client().whoami()
    opts = dict(base_url=ctx.base_url, _transport=ctx.transport)
    if action == 'login':
        return login(**opts, **p, _announce=False)
    return logout(**opts)


def _handle_config(action, p, ctx):
    key = p['key']
    if key != 'language':
        raise BadRequest(t('cli.config.unknown_key', key, 'language'))
    if action == 'set':
        code = _i18n.normalize(p['value'])
        if code is None:
            raise BadRequest(t('lang.invalid', p['value']))
        try:
            _i18n.save_language(code)
        except OSError as error:
            raise QuafuError(t('cli.config.save_failed', _i18n.settings_path(), type(error).__name__)) from error
    return {'key': key, 'value': _i18n.get_language(), 'saved': _i18n.saved_language()}


def _handle_devices(action, p, ctx):
    client = ctx.client()
    if action == 'list':
        paradigm = p.get('paradigm')
        return {'devices': [d for d in client.devices() if not paradigm or d.get('paradigm', 'gate') == paradigm]}
    if action == 'calibration':
        cal = client.calibration(p['calibration_id']) if 'calibration_id' in p else client.device_calibration(p['target'])
        return cal.raw
    target = p['target']
    try:
        row = dict(client.device(target).raw)
    except QuafuError as error:
        if error.status != 404:
            raise
        row = next((dict(item) for item in client.devices() if item.get('name') == target), None)
        if row is None:
            raise
    if p['topology']:
        from ._layout import physical_indices, target_metadata

        md = target_metadata(client, target)
        graph_fields = ('n_qubits', 'basis_gates', 'coupling_map', 'coupling_map_directed',
                        'edge_fidelities', 'measured_edges', 'calibration_id', 'metadata', 'topology')
        row['topology'] = {key: md[key] for key in graph_fields if key in md}
        if md.get('paradigm', 'gate') == 'gate':
            row['topology']['physical_qubits'] = physical_indices(md)
        if p['limits']:
            row['limits'] = md.get('limits', row.get('limits'))
    if p['limits'] and 'limits' not in row:
        row['limits'] = client.metadata(target).get('limits')
    return row


def _handle_layout(action, p, ctx):
    from . import _layout

    qasm = p.get('qasm', p.get('input'))
    if action == 'recommend':
        return _layout.recommend(ctx.client(), p['target'], qasm, p['top'])
    return _layout.compare(ctx.client(), p['targets'], qasm, p['top'])


def _handle_gate(action, p, ctx):
    client = ctx.client()
    if action == 'submit':
        p['circuits'] = _circuits(p.pop('qasm', p.get('circuits')))
    return _job_data(getattr(client, action)(**p))


def _handle_job(action, p, ctx):
    job = ctx.client().job(p.pop('job_id'))
    if action == 'status':
        return dict(_job_data(job), **(job._status_info or {}))
    if action == 'wait':
        job.wait(**p)
        return dict(_job_data(job), **(job._status_info or {}))
    if action == 'results':
        results = job.results(**p)
        return dict(_job_data(job), results=[_result_data(row) for row in results])
    if action == 'table':
        table = job.table(**p)
        return {'job_id': job.id, 'table': table.to_dict(), 'ok': table.ok, 'complete': table.complete,
                'parameter_names': table.parameter_names}
    if action == 'append':
        circuits = p.get('circuits')
        if isinstance(circuits, (str, dict)):
            p['circuits'] = [circuits]
        return {'job_id': job.id, 'task_ids': job.append(**p)}
    return dict({'job_id': job.id}, **getattr(job, action)())


def _problem(row):
    from .ising import Problem

    row = dict({'quadratic': ()}, **row)
    if isinstance(row.get('linear'), dict):
        row['linear'] = {int(key): value for key, value in row['linear'].items()}
    return Problem.from_terms(**row)


def _handle_ising(action, p, ctx, paradigm='ising'):
    if action == 'energy':
        return {'energy': _problem(p['problem']).energy(p['values'])}
    if action == 'submit':
        problems = p.pop('problems')
        problems = _problem(problems) if isinstance(problems, dict) else [_problem(row) for row in problems]
        return _job_data(ctx.client().submit_problems(problems, **p))
    if isinstance(p.get('linear'), dict):
        p['linear'] = {int(key): value for key, value in p['linear'].items()}
    solve = ctx.client().solve_ising if paradigm == 'ising' else ctx.client().solve_qubo
    return _result_data(solve(**p))


def _handle_qubo(action, p, ctx):
    return _handle_ising(action, p, ctx, 'qubo')


def _qiskit_bind(p, adapter):
    import re

    from ._circuit_spec import circuit_from_spec
    from ._inputs import normalize_points

    text = p.pop('qasm', None)
    spec = p.pop('circuit_spec', None)
    options = {key: p.pop(key) for key in ('points', 'names', 'unit') if key in p}
    # OpenQASM 2 has no free parameters. Use the SDK sweep template syntax for textual input.
    placeholder = re.compile(r'\{\{\s*([A-Za-z_][A-Za-z_0-9]*)\s*\}\}')
    symbols = sorted(set(placeholder.findall(text or '')))
    if not symbols:
        return adapter.bind(circuit_from_spec(text if text is not None else spec), **options)
    names = options.get('names', symbols)
    if len(names) != len(symbols):
        raise BadRequest(t('qiskit.names_count', len(symbols), ', '.join(symbols)))
    if len(set(names)) != len(names):
        raise BadRequest(t('ops.bind_names'))
    parameters = [dict({'name': name, 'unit': options['unit']}, **({'symbol': symbol} if symbol != name else {}))
                  for symbol, name in zip(symbols, names)]
    circuits = []
    for index, values in enumerate(normalize_points(options['points'])):
        if len(values) != len(symbols):
            raise BadRequest(t('qiskit.point_len', index, len(values), len(symbols), ', '.join(names)))
        values_by_symbol = dict(zip(symbols, values))
        bound = placeholder.sub(lambda match: str(values_by_symbol[match[1]]), text)
        circuits.append({'qasm': adapter.to_qasm(circuit_from_spec(bound)), 'parameter_values': dict(zip(names, values))})
    return parameters, circuits


def _handle_qiskit(action, p, ctx):
    from . import qiskit as adapter
    from qiskit.exceptions import QiskitError

    try:
        if action in ('bind', 'sweep'):
            parameters, circuits = _qiskit_bind(p, adapter)
            if action == 'bind':
                return {'parameters': parameters, 'circuits': circuits}
            return _job_data(ctx.client().submit(circuits, parameters=parameters, **p))
        client = ctx.client()
        if action == 'backends':
            return {'backends': [be.name for be in adapter.QuafuProvider(client).backends()]}
        target = p.pop('target')
        from ._layout import physical_indices, target_metadata

        md = target_metadata(client, target)
        if action == 'transpile':
            return dict(adapter.compile_qasm(metadata=md, **p), target=target)
        built = adapter.build_target(md)
        return {'target': target, 'metadata': md, 'num_qubits': built.num_qubits,
                'physical_qubits': list(physical_indices(md)), 'operation_names': sorted(built.operation_names)}
    except QiskitError as error:
        raise BadRequest(t('ops.bad_circuit', error), code='invalid_circuit') from error


def _handle_algorithm(action, p, ctx):
    from . import _algo

    if action == 'list':
        return _algo.list_algorithms()
    if action == 'describe':
        return _algo.describe(p['name'])
    backend = p['params'].get('backend')
    client = ctx.client() if isinstance(backend, str) and backend not in ('simulator', 'replay') else None
    return _algo.run(**p, client=client)


def _handle_kb(action, p, ctx):
    from . import _kb

    transport = None if action == 'status' else ctx.transport
    return _kb.dispatch(action, p, base_url=ctx.base_url, transport=transport)


def _handle_support(action, p, ctx):
    from . import _doctor

    if action == 'repos':
        return _doctor.repos()
    if action == 'issue_draft':
        return _doctor.issue_draft(**p)
    return _doctor.doctor(ctx.base_url, p['online'], ctx.client)


def _handle_meta(action, p, ctx):
    return capabilities()


_GROUPS = {
    'auth': _handle_auth, 'config': _handle_config, 'devices': _handle_devices, 'layout': _handle_layout,
    'gate': _handle_gate, 'job': _handle_job, 'account': lambda action, p, ctx: ctx.client().stats(**p),
    'ising': _handle_ising, 'qubo': _handle_qubo, 'qiskit': _handle_qiskit, 'algorithm': _handle_algorithm,
    'kb': _handle_kb, 'support': _handle_support, 'meta': _handle_meta,
}


def dispatch(op_id, params=None, *, client=None, base_url=None, proxy=None, ca_bundle=None, _transport=None):
    """Execute one manifest operation and return a JSON object. Raise QuafuError on failure.

    A supplied client takes precedence over connection options. Only explicit login may prompt.
    """
    p = _ops_schema.parameters(op_id, params)
    group, action = op_id.split('.', 1)
    ctx = _Context(client, base_url, proxy, ca_bundle, _transport)
    token = _noninteractive.set(True)
    try:
        data = _GROUPS[group](action, p, ctx)
    except ImportError as error:
        raise QuafuError(str(error), code='missing_dependency') from error
    except (TypeError, ValueError, OverflowError) as error:
        raise BadRequest(t('ops.invalid_input', error), code='invalid_params') from error
    except (KeyError, IndexError, AttributeError) as error:
        raise ProtocolError(t('ops.invalid_result', type(error).__name__), code='invalid_response') from error
    except OSError as error:
        raise QuafuError(t('ops.io', type(error).__name__), code='io_error') from error
    finally:
        _noninteractive.reset(token)
    try:
        if not isinstance(data, dict):
            raise TypeError()
        return json.loads(json.dumps(data, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError, OverflowError, RecursionError) as error:
        raise ProtocolError(t('ops.invalid_result', type(error).__name__), code='invalid_response') from error


def _sanitize(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {redact(str(k)): _sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v) for v in value]
    return value


def error_envelope(error):
    """Convert an SDK error to the public envelope without copying raw response bodies."""
    category = getattr(error, 'category', None)
    if not category:
        category = next((name for kind, name in (
            (AuthError, 'auth'), (BadRequest, 'validation'), (Timeout, 'timeout'), (QuotaError, 'quota'),
            (DeviceUnavailable, 'unavailable'), (ServerUnavailable, 'network'), (ProtocolError, 'protocol'),
        ) if isinstance(error, kind)), 'sdk')
    details = {}
    for field in ('status', 'job_id', 'task_id', 'task_status', 'detail', 'vars', 'error_stage', 'sent',
                  'expires_at', 'retry_after', 'maybe_submitted'):
        value = getattr(error, field, None)
        if value is not None:
            details[field] = _sanitize(value)
    if isinstance(error.body, dict):
        for code, field in (('algorithm_execution_failed', 'record'), ('invalid_physical_qubits', 'physical_qubits')):
            if error.code == code and field in error.body:
                details[field] = _sanitize(error.body[field])
    retryable = getattr(error, 'retryable', None)
    if retryable is None:
        retryable = isinstance(error, (Timeout, ServerUnavailable, DeviceUnavailable, NotReady))
        retryable = retryable and not isinstance(error, SubmitUncertain)
    return {'schema_version': 1, 'ok': False, 'error': {
        'code': redact(str(error.code or type(error).__name__)), 'type': type(error).__name__,
        'message': redact(str(error)), 'category': redact(str(category)), 'retryable': bool(retryable),
        'details': details}}


def run_envelope(op_id, params=None, **kw):
    """Run an operation, representing success or SDK failure in a versioned JSON envelope."""
    try:
        return {'schema_version': 1, 'ok': True, 'data': dispatch(op_id, params, **kw)}
    except QuafuError as error:
        return error_envelope(error)
