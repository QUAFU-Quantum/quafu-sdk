# -*- coding: utf-8 -*-
"""Qiskit 适配（需要 pip install "quafu-sdk[qiskit]"）：把 QUAFU 当 Qiskit 后端用，以及参数化线路的扫参。

    from quafu.qiskit import QuafuProvider
    be = QuafuProvider().get_backend('sim')         # 'sim' / '<真机名>-sim' / '<真机名>-sim-jiuding' / '<真机名>'
    job = be.run(transpile(qc, be), shots=1024)
    job.result().get_counts()

    from quafu.qiskit import sweep
    job = sweep(qc, points, 'sim')                  # 带未绑定 Parameter 的线路：本地逐点代入，作为一个任务组提交
    job.table().column('theta')

只消费 quafu.Client 与任务组句柄，不碰 HTTP 与凭证；登录与平台地址同 quafu 顶层。
线路合不合规由平台判，不合规在提交时抛 PrecheckError；比特数与 shots 超出目标 limits 的，提交前在本地就抛
（与 quafu.submit 同一套检查，上限读平台的 metadata，不在这里写数字）。导出 QASM 时只做一件规整：
末尾连续的 measure 按经典位升序排（真机要求）。
Target 从平台的后端描述装。理想模拟器全连通，芯片上只能使用目标实际公开的连接。"""
try:
    from qiskit import QuantumCircuit, QuantumRegister, qasm2, transpile
    from qiskit.circuit.library.standard_gates import get_standard_gate_name_mapping
    from qiskit.exceptions import QiskitError
    from qiskit.providers import BackendV2, JobStatus, JobV1, Options
    from qiskit.result import Result
    from qiskit.transpiler import Target
except ImportError:
    from .._i18n import t as _t
    raise ImportError(_t('qiskit.need_qiskit')) from None

import re
from importlib.resources import files

from .._i18n import t
from .._inputs import normalize_points
from .._layout import all_to_all, coupling_edges, physical_indices, target_metadata
from .._qasm import qiskit_to_qasm
from ..client import Client, warn_once
from ..errors import BadRequest, JobCancelled, JobFailed, QuafuError

# 任务分发器的任务五态与任务组六态 → Qiskit JobStatus。部分完成算 ERROR（结果里失败的实验 success=False）；
# 认不出的非终态词一律当排队
STATUS_MAP = {'Queued': JobStatus.QUEUED, 'Running': JobStatus.RUNNING, 'Finished': JobStatus.DONE,
              'PartiallyFinished': JobStatus.ERROR, 'Failed': JobStatus.ERROR, 'Cancelled': JobStatus.CANCELLED}
# 理想模拟器 metadata 不列基础门（什么门都收），Target 按这组常用门装
SIM_BASIS = ['id', 'x', 'y', 'z', 'h', 's', 'sdg', 't', 'tdg', 'sx', 'rx', 'ry', 'rz', 'u',
             'cx', 'cz', 'swap', 'ccx', 'measure', 'reset']


def job_status(status):
    return STATUS_MAP.get(status, JobStatus.QUEUED)


def build_target(md):
    """Build a Qiskit target in the platform's physical address space."""
    return _build_target(md, physical_indices(md), compact=False)


def _build_target(md, physical, compact):
    known = get_standard_gate_name_mapping()
    basis = [g for g in (md.get('basis_gates') or SIM_BASIS) if g in known]
    if 'measure' not in basis:
        basis.append('measure')
    address_space = len(physical) if compact else max(physical, default=-1) + 1
    if all_to_all(md):
        return Target.from_configuration(basis_gates=basis, num_qubits=address_space)
    indices = {q: i if compact else q for i, q in enumerate(physical)}
    edges = {(indices[a], indices[b]) for a, b in coupling_edges(md) if a in indices and b in indices}
    if md.get('coupling_map_directed') is False:
        edges |= {(b, a) for a, b in edges}
    if not edges:
        warn_once(('topology', md.get('name')), t('qiskit.no_topology'), md.get('name'))
    target = Target(num_qubits=address_space)
    placements = {1: {(q,): None for q in indices.values()}, 2: dict.fromkeys(sorted(edges))}
    for name in dict.fromkeys(basis):
        gate = known[name]
        locations = placements.get(gate.num_qubits)
        if locations:
            target.add_instruction(gate, locations, name=name)
    return target


def _active_qubits(qc):
    return {qc.find_bit(q).index for inst in qc.data if inst.operation.name != 'barrier'
            for q in inst.qubits}


def validate_physical(qc, metadata):
    """Check the wires touched by operations, excluding barriers, against the device."""
    active = _active_qubits(qc)
    invalid = active.difference(physical_indices(metadata))
    if invalid:
        raise BadRequest(t('qiskit.invalid_physical', ', '.join(map(str, sorted(invalid)))),
                         code='invalid_physical_qubits', body={'physical_qubits': sorted(invalid)})
    return sorted(active)


def to_qasm(qc, *, metadata=None):
    """Export OpenQASM 2, validating active physical qubits when metadata is supplied."""
    if metadata is None:
        return qiskit_to_qasm(qc)
    validate_physical(qc, metadata)
    return _portable_qasm(qiskit_to_qasm(qc))


def _portable_qasm(qasm):
    """Declare legacy qelib gates omitted by the exporter and needed by the text."""
    legacy = {item.name for item in qasm2.LEGACY_CUSTOM_INSTRUCTIONS if item.builtin}
    calls = re.findall(r'(?m)(?:^|[;{])\s*(?:if\s*\([^)]*\)\s*)?([A-Za-z_]\w*)\b', qasm)
    used = legacy.intersection(calls)
    declared = set(re.findall(r'\b(?:gate|opaque)\s+(\w+)', qasm))
    if not used.difference(declared):
        return qasm
    library = files('qiskit').joinpath('qasm').joinpath('libs').joinpath('qelib1.inc').read_text(encoding='utf-8')
    definitions = {}
    for m in re.finditer(r'(?m)^gate\s+(\w+)[^{]*\{([^}]*)\}', library):
        if m[1] in legacy and m[1] not in declared:
            dependencies = set(re.findall(r'(?:^|;)\s*(\w+)', m[2]))
            definitions[m[1]] = (m[0], dependencies)
    required = used.intersection(definitions)
    pending = list(required)
    while pending:
        extra = definitions[pending.pop()][1].intersection(definitions).difference(required)
        pending.extend(extra)
        required.update(extra)
    header = 'include "qelib1.inc";'
    declarations = [statement for name, (statement, _) in definitions.items() if name in required]
    return qasm.replace(header, '\n'.join([header] + declarations), 1)


def compile_qasm(qasm, metadata, initial_layout=None, optimization_level=1, seed=None):
    """Compile OpenQASM 2 and export it with the platform's physical qubit numbers."""
    physical = physical_indices(metadata)
    indices = {q: i for i, q in enumerate(physical)}
    target_name = metadata.get('name') or metadata.get('device') or ''
    try:
        circuit = qasm2.loads(qasm, include_path=(), custom_instructions=qasm2.LEGACY_CUSTOM_INSTRUCTIONS)
        if circuit.num_qubits > len(physical):
            raise BadRequest(t('qiskit.input_width', circuit.num_qubits, len(physical)), code='invalid_circuit_width')
        layout = None
        if initial_layout is not None:
            if (len(initial_layout) != circuit.num_qubits
                    or any(type(q) is not int or q not in indices for q in initial_layout)
                    or len(set(initial_layout)) != len(initial_layout)):
                raise BadRequest(t('qiskit.invalid_layout'), code='invalid_layout')
            layout = [indices[q] for q in initial_layout]
        # Routing on a compact target keeps the pass manager from selecting nonexistent
        # wires in gaps in the chip's address space, including for circuits without two-qubit gates.
        compiled = transpile(circuit, target=_build_target(metadata, physical, compact=True),
                             initial_layout=layout, optimization_level=optimization_level, seed_transpiler=seed)
        initial = (compiled.layout.initial_index_layout(filter_ancillas=True) if compiled.layout is not None
                   else range(circuit.num_qubits))
        address_space = max(physical, default=-1) + 1
        if physical != list(range(len(physical))):
            restored = QuantumCircuit(QuantumRegister(address_space, 'q'))
            restored.add_bits(compiled.clbits)
            for register in compiled.cregs:
                restored.add_register(register)
            for inst in compiled.data:
                wires = [physical[compiled.find_bit(q).index] for q in inst.qubits]
                restored.append(inst.operation, wires, inst.clbits)
            compiled = restored
        return {'qasm': to_qasm(compiled, metadata=metadata), 'physical_qubits': sorted(_active_qubits(compiled)),
                'num_qubits': address_space, 'initial_layout': [physical[i] for i in initial]}
    except QiskitError as exc:
        raise BadRequest(t('qiskit.compile_failed', target_name, exc), code='compile_failed') from None


def bind(qc, points, names=None, unit='rad'):
    """把 qc 的未绑定参数逐点代入，返回 (parameters, circuits)，可直接交给
    quafu.submit(circuits, target, parameters=parameters) 或迭代式任务组的 job.append(circuits=circuits, iteration=k)。

    points 的列序 = qc.parameters 的顺序（Qiskit 按名字排序，ParameterVector 按下标）；可传 numpy 数组，
    只有一个参数时每行可以是单个数。参数名默认用 Qiskit 里的名字原样（theta、theta[0]、θ 都行）；
    names 按同样顺序另起名字，此时原名记进 symbol。unit 是所有参数的单位，门角度按定义是弧度。"""
    params = list(qc.parameters)
    if not params:
        raise ValueError(t('qiskit.no_params'))
    keys = [p.name for p in params] if names is None else [str(n) for n in names]
    if len(keys) != len(params):
        raise ValueError(t('qiskit.names_count', len(params), ', '.join(p.name for p in params)))
    circuits = []
    for i, row in enumerate(normalize_points(points)):
        if len(row) != len(params):
            raise ValueError(t('qiskit.point_len', i, len(row), len(params), ', '.join(keys)))
        circuits.append({'qasm': to_qasm(qc.assign_parameters(dict(zip(params, row)))),
                         'parameter_values': dict(zip(keys, row))})
    parameters = []
    for p, k in zip(params, keys):
        item = {'name': k, 'unit': unit}
        if k != p.name:
            item['symbol'] = p.name
        parameters.append(item)
    return parameters, circuits


def sweep(qc, points, target, shots=1024, compiler='qiskit', name=None, names=None, unit='rad', client=None):
    """Qiskit 参数化线路的扫参：bind() 逐点代入后作为一个任务组提交，返回任务组句柄（quafu.Job）。
    job.table() 按提交顺序给回每个点的参数值与计数，与 quafu.sweep（平台代入模板）同形。
    client 不给时按 quafu 顶层的默认身份与平台地址新建一个。"""
    parameters, circuits = bind(qc, points, names, unit)
    return (client or Client()).submit(circuits, target, shots=shots, compiler=compiler, name=name,
                                       parameters=parameters)


class QuafuProvider(object):
    """client：已有的 quafu.Client；不给就用 client_kwargs（api_key / base_url / ca_bundle / proxy）新建一个。"""

    def __init__(self, client=None, **client_kwargs):
        self.client = client if client is not None else Client(**client_kwargs)

    def backends(self, name=None):
        names = [d['name'] for d in self.client.devices() if d.get('paradigm', 'gate') == 'gate']   # 伊辛机不收线路
        return [QuafuBackend(self, x) for x in names if name is None or x == name]

    def get_backend(self, name):
        """取一个后端并当场拉一次 metadata：名字不认识在这里就报错。"""
        be = QuafuBackend(self, name)
        be.target
        return be

    backend = get_backend


class QuafuBackend(BackendV2):
    def __init__(self, provider, name):
        super().__init__(provider=provider, name=name)
        self.quafu = provider
        self._metadata = None
        self._target = None

    @property
    def backend_metadata(self):
        """平台给的后端描述原样（懒取一次）。"""
        if self._metadata is None:
            self._metadata = self.quafu.client.metadata(self.name)
        return self._metadata

    @property
    def target(self):
        if self._target is None:
            self._target = build_target(target_metadata(self.quafu.client, self.name, metadata=self.backend_metadata))
        return self._target

    @property
    def max_circuits(self):
        return None

    @classmethod
    def _default_options(cls):
        return Options(shots=1024)

    def run(self, run_input, **options):
        """提交线路，返回 QuafuJob。只认 shots，别的参数报错，不静默吞。
        全部线路作为一个任务组一次提交（一条是 single，多条是 collection，全有或全无）。"""
        shots = options.pop('shots', None) or self.options.shots
        if options:
            raise TypeError(t('qiskit.run_options', ', '.join(sorted(options))))
        circuits = list(run_input) if isinstance(run_input, (list, tuple)) else [run_input]
        qasms = [to_qasm(qc) for qc in circuits]
        job = self.quafu.client.submit(qasms[0] if len(qasms) == 1 else qasms, self.name, shots=shots)
        return QuafuJob(self, circuits, shots, job)


class QuafuJob(JobV1):
    """一次 run() 的全部线路：job_id 是任务组号，.job 是 quafu.Job。"""

    def __init__(self, backend, circuits, shots, job):
        super().__init__(backend, job.id)
        self.circuits, self.shots = list(circuits), shots
        self.job = job
        self._result = None

    def submit(self):
        """提交已在 backend.run() 里完成，这里什么都不做。"""

    def status(self):
        return job_status(self.job.status())

    def cancel(self):
        """取消任务组里还能取消的任务；已在取回结果或已结束的照常出结果。"""
        self.job.cancel()

    def result(self, timeout=None):
        """等全部线路结束并装成 Qiskit Result。部分失败时失败的实验 success=False（get_counts 对它报错）；
        一条都没成功时抛 JobFailed / JobCancelled。"""
        if self._result is None:
            outcomes = self._job_outcomes(timeout)
            ok = [o for o in outcomes if not isinstance(o, QuafuError)]
            if not ok:
                raise outcomes[0]
            failed = len(outcomes) - len(ok)
            self._result = Result.from_dict({
                'backend_name': self.backend().name, 'backend_version': self.backend().backend_version or '',
                'qobj_id': '', 'job_id': self.job_id(), 'success': not failed,
                # Qiskit 取失败实验的 counts 时会把这句拼进报错，不能是 None
                'status': t('qiskit.failed_count', failed, len(outcomes)) if failed else 'COMPLETED',
                'results': [_experiment(o, qc, self.shots) for o, qc in zip(outcomes, self.circuits)]})
        return self._result

    def _job_outcomes(self, timeout):
        from ..jobs import failure
        out = []
        results = self.job.results(timeout=timeout)
        for k in range(len(self.circuits)):
            r = results[k] if k < len(results) else None
            if r is None:
                out.append(JobFailed(t('qiskit.no_result', self.job.id, k), job_id=self.job.id))
            elif r.ok:
                out.append((r.counts, r.shots_returned, r.task_id, r.calibration_id))
            else:
                out.append(failure(r, self.job.id))
        return out


def _experiment(outcome, qc, shots):
    """一条线路的结果 → Qiskit 实验结果。平台的键是展平的比特串（最右是 c[0]），转成十六进制键，
    Qiskit 再按 creg_sizes 格式化回带寄存器空格的串。"""
    header = {'name': qc.name, 'memory_slots': qc.num_clbits, 'creg_sizes': [[c.name, c.size] for c in qc.cregs]}
    if isinstance(outcome, QuafuError):
        return {'shots': shots, 'success': False, 'status': str(outcome), 'data': {}, 'header': header}
    counts, returned, task_id, calibration_id = outcome
    header.update(task_id=task_id, calibration_id=calibration_id)
    return {'shots': returned, 'success': True, 'header': header,
            'data': {'counts': {hex(int(b, 2)): n for b, n in counts.items()}}}
