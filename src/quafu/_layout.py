"""Calibration-aware layout recommendations with no circuit or graph dependencies."""

import heapq
import math
import re
from collections import Counter, deque
from itertools import combinations

from ._i18n import t
from .errors import BadRequest, QuafuError

MAX_TOP = 50
_COMMENT_OR_DEFINITION = re.compile(r'//[^\n]*|\bgate\s+[^{};]+\{[^{}]*\}', re.S)
_REGISTER = re.compile(r'(qreg|creg)\s+([A-Za-z_]\w*)\s*\[\s*(\d+)\s*\]')
_OPERAND = re.compile(r'([A-Za-z_]\w*)\s*(?:\[\s*(\d+)\s*\])?')
_NAME = re.compile(r'[A-Za-z_]\w*')
_INCLUDE = re.compile(r'include\s+"[^"]+"')
_CONDITION = re.compile(r'^if\s*\(\s*[A-Za-z_]\w*\s*==\s*\d+\s*\)\s*')
_COMPONENTS = ('readout_fidelity', 't1', 't2', 'coupler_fidelity', 'census_pass')
_CENSUS = {'confirmed': 'pass', 'marginal': 'edge', 'failed': 'fail'}


def _bad_qasm(statement):
    return BadRequest(t('layoutmsg.bad_qasm', repr(statement[:100])), code='invalid_qasm')


def _operands(statement):
    statement = _CONDITION.sub('', statement, count=1)
    name = _NAME.match(statement)
    if not name:
        raise _bad_qasm(statement)
    tail = statement[name.end():].lstrip()
    if tail.startswith('('):
        depth = 0
        for i, char in enumerate(tail):
            depth += (char == '(') - (char == ')')
            if depth == 0:
                tail = tail[i + 1:].strip()
                break
        else:
            raise _bad_qasm(statement)
    return name[0], tail


def _register_bits(operand, registers, statement):
    match = _OPERAND.fullmatch(operand.strip())
    if not match or match[1] not in registers:
        raise _bad_qasm(statement)
    start, size = registers[match[1]]
    if match[2] is None:
        return range(start, start + size)
    index = int(match[2])
    if index >= size:
        raise _bad_qasm(statement)
    return (start + index,)


def parse(qasm):
    """Count declared and active wires, gate invocations and weighted interactions.

    Register-wide instructions broadcast into individual invocations. Calls with more
    than two wires contribute all operand pairs to the connectivity estimate.
    """
    if not isinstance(qasm, str):
        raise _bad_qasm('')
    text = _COMMENT_OR_DEFINITION.sub(lambda m: ';' if m[0].startswith('gate') else '', qasm)
    statements = [stmt.strip() for stmt in text.split(';') if stmt.strip()]
    if not statements or not re.fullmatch(r'OPENQASM\s+2\.0', statements[0]) or text.rstrip()[-1] != ';':
        raise _bad_qasm(statements[0] if statements else '')
    qregs, cregs, active = {}, {}, set()
    declared = 0
    interactions, gates = Counter(), Counter()
    by_arity = Counter()
    for stmt in statements[1:]:
        if _INCLUDE.fullmatch(stmt) or stmt.startswith('opaque '):
            continue
        reg = _REGISTER.fullmatch(stmt)
        if reg:
            kind, name, count = reg.groups()
            count = int(count)
            if count == 0 or name in qregs or name in cregs:
                raise _bad_qasm(stmt)
            if kind == 'qreg':
                qregs[name] = (declared, count)
                declared += count
            else:
                cregs[name] = (0, count)
            continue
        name, rest = _operands(stmt)
        if name == 'measure':
            source, arrow, destination = rest.partition('->')
            if not arrow:
                raise _bad_qasm(stmt)
            bits = _register_bits(source, qregs, stmt)
            if len(bits) != len(_register_bits(destination, cregs, stmt)):
                raise _bad_qasm(stmt)
            active.update(bits)
            continue
        operands = [_register_bits(arg, qregs, stmt) for arg in rest.split(',')]
        if name == 'barrier':
            continue
        width = max(map(len, operands))
        if any(len(bits) not in (1, width) for bits in operands):
            raise _bad_qasm(stmt)
        if name != 'reset':
            gates[name] += width
            by_arity[len(operands)] += width
        for i in range(width):
            wires = tuple(bits[i] if len(bits) > 1 else bits[0] for bits in operands)
            if len(set(wires)) != len(wires):
                raise _bad_qasm(stmt)
            active.update(wires)
            if name != 'reset':
                interactions.update(tuple(sorted(pair)) for pair in combinations(wires, 2))
    if not qregs:
        raise _bad_qasm('')
    return {
        'logical_qubits': sorted(active), 'n_qubits': len(active), 'n_qubits_declared': declared,
        'one_qubit_gates': by_arity[1], 'two_qubit_gates': by_arity[2],
        'higher_arity_gates': sum(count for arity, count in by_arity.items() if arity > 2),
        'gate_counts': dict(gates),
        'interactions': [{'qubits': [a, b], 'weight': weight} for (a, b), weight in sorted(interactions.items())],
    }


def _index(value):
    return type(value) is int and value >= 0


def coupling_edges(metadata):
    """Return directed pairs as reported by the platform."""
    return {(a, b) for row in (metadata.get('coupling_map') or ())
            if isinstance(row, (list, tuple)) and len(row) == 2
            for a, b in (row,) if _index(a) and _index(b) and a != b}


def all_to_all(metadata):
    """Only the ideal simulator advertises all-to-all coupling."""
    return not metadata.get('coupling_map') and (
        metadata.get('name') == 'sim' or metadata.get('device') == 'sim'
        or (metadata.get('metadata') or {}).get('coupling_map_semantics') == 'all-to-all')


def physical_indices(metadata, calibration=None):
    """Prefer explicit chip indices or a full calibration snapshot.

    Older metadata can list a qubit count and an offset coupling map. Endpoints
    outside that zero-based range identify a sparse address space. In that case
    use only positions the response actually identifies.
    """
    for key in ('physical_qubits', 'qubit_indices', 'qubits'):
        if isinstance(metadata.get(key), (list, tuple)):
            values = [q.get('index') if isinstance(q, dict) else q for q in metadata[key]]
            return sorted({q for q in values if _index(q)})
    if calibration is not None:
        calibrated = {row['index'] for row in calibration.qubits if _index(row.get('index'))}
        if calibrated:
            return sorted(calibrated)
    n = int(metadata.get('n_qubits') or 0)
    known = {q for edge in coupling_edges(metadata) for q in edge}
    if known and max(known) >= n:
        return sorted(known)
    return list(range(n))


def _calibration(client, metadata, target):
    chip = metadata.get('device') or target
    try:
        return client.device_calibration(chip)
    except QuafuError as exc:
        if exc.status != 404:
            raise
        return None


def target_metadata(client, target, *, metadata=None):
    """Load hardware addresses that the coupling map alone cannot identify."""
    md = client.metadata(target) if metadata is None else metadata
    if md.get('calibration_id') and not any(key in md for key in ('physical_qubits', 'qubit_indices', 'qubits')):
        cal = _calibration(client, md, target)
        if cal is not None:
            return dict(md, physical_qubits=physical_indices(md, cal))
    return md


def _metric(row, key):
    value = row.get(key)
    if isinstance(value, dict):
        value = value.get('value')
    if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
        return value
    return None


def _coherence(value):
    return value / (50 + value) if value is not None else 0.0


def _qubit_quality(public, measured):
    readout = []
    for key in ('readout_fidelity_0', 'readout_fidelity_1'):
        measured_value = _metric(measured, key)
        value = measured_value if measured_value is not None else _metric(public, key)
        if value is not None:
            readout.append(value)
    return (sum(readout) / len(readout) if readout else 0.0,
            _coherence(_metric(public, 't1_us')), _coherence(_metric(public, 't2_us')))


def _by_qubit(rows):
    return {q['index']: q for q in rows if _index(q.get('index'))}


def _by_coupler(rows):
    return {tuple(sorted(c['qubits'])): c for c in rows if len(c.get('qubits') or ()) == 2}


def _device_graph(md, cal):
    physical = physical_indices(md, cal)
    published = _by_qubit(cal.qubits if cal else [])
    measured = (cal.measured or {}) if cal else {}
    readout = _by_qubit(measured.get('qubits') or [])
    qualities = {q: _qubit_quality(published.get(q, {}), readout.get(q, {})) for q in physical}
    if all_to_all(md):
        return qualities, None
    published_edges = _by_coupler(cal.couplers if cal else [])
    measured_edges = _by_coupler(measured.get('couplers') or [])
    meta_fidelity = md.get('edge_fidelities') or {}
    meta_measured = md.get('measured_edges') or {}
    edges = {}
    for a, b in {tuple(sorted(edge)) for edge in coupling_edges(md)}:
        if a not in qualities or b not in qualities:
            continue
        key = '%d-%d' % (a, b)
        state = (meta_measured.get(key) or {}).get('state')
        census = measured_edges.get((a, b), {}).get('census')
        if census in ('fail', 'edge') or _CENSUS.get(state) in ('fail', 'edge'):
            continue
        fidelity = _metric(published_edges.get((a, b), {}), 'cz_fidelity')
        if fidelity is None:
            fidelity = _metric(meta_fidelity, key)
        edges[a, b] = (fidelity or 0.0, float(census == 'pass' or _CENSUS.get(state) == 'pass'))
    return qualities, edges


class _Distances:
    """Cache unweighted shortest path lengths from each candidate physical site."""

    def __init__(self, sites, edges):
        self.adjacent = {q: [] for q in sites} if edges is not None else None
        self.cache = {}
        for a, b in edges or ():
            self.adjacent[a].append(b)
            self.adjacent[b].append(a)

    def between(self, start, end):
        if self.adjacent is None:
            return 1
        if start not in self.cache:
            queue, distances = deque([start]), {start: 0}
            while queue:
                node = queue.popleft()
                for neighbor in self.adjacent[node]:
                    if neighbor not in distances:
                        distances[neighbor] = distances[node] + 1
                        queue.append(neighbor)
            self.cache[start] = distances
        return self.cache[start].get(end)


def _logical_order(circuit):
    neighbors = {q: {} for q in circuit['logical_qubits']}
    for item in circuit['interactions']:
        a, b = item['qubits']
        neighbors[a][b] = neighbors[b][a] = item['weight']
    remaining, order = set(neighbors), []
    while remaining:
        q = min(remaining, key=lambda k: (-sum(weight for v, weight in neighbors[k].items() if v not in remaining),
                                          -sum(neighbors[k].values()), k))
        order.append(q)
        remaining.remove(q)
    return order, neighbors


def _search(circuit, qualities, edges, top):
    order, neighbors = _logical_order(circuit)
    positions = {q: i for i, q in enumerate(order)}
    distances = _Distances(qualities, edges)
    q_scale = max(len(order), 1)
    edge_scale = max(sum(item['weight'] for item in circuit['interactions']), 1)
    beam = [(0, 0.0, (), (0.0,) * len(_COMPONENTS))]
    beam_width = max(64, top * 8)

    def extensions(states, linked):
        for swaps, _, placed, old_score in states:
            used = set(placed)
            for site in qualities.keys() - used:
                more_swaps, fidelity, passes = 0, 0.0, 0.0
                for i, weight in linked:
                    peer = placed[i]
                    distance = distances.between(peer, site)
                    if distance is None:
                        break
                    more_swaps += (distance - 1) * weight
                    if distance == 1 and edges is not None:
                        edge_fidelity, passed = edges[tuple(sorted((peer, site)))]
                        fidelity += edge_fidelity * weight
                        passes += passed * weight
                else:
                    contributions = (*[value / q_scale for value in qualities[site]],
                                     fidelity / edge_scale, passes / edge_scale)
                    score = tuple(a + b for a, b in zip(old_score, contributions))
                    total = score[0] + 0.1 * (score[1] + score[2]) + score[3] + 0.1 * score[4]
                    yield swaps + more_swaps, -round(total, 12), placed + (site,), score

    for q in order:
        linked = [(positions[v], weight) for v, weight in neighbors[q].items() if positions[v] < positions[q]]
        beam = heapq.nsmallest(beam_width, extensions(beam, linked))
        if not beam:
            break
    for swaps, negative_score, placed, score in beam[:top]:
        mapping = {str(q): placed[positions[q]] for q in circuit['logical_qubits']}
        yield {
            'physical_qubits': list(mapping.values()), 'virtual_to_physical': mapping,
            'score': -negative_score, 'score_breakdown': dict(zip(_COMPONENTS, score)),
            'estimated_swaps': swaps,
        }


def _recommend(client, target, circuit, top):
    md = client.metadata(target)
    result = {'target': target, 'eligible': False, 'circuit': circuit, 'calibration_id': md.get('calibration_id'),
              'layouts': [], 'rejection_reasons': []}
    if md.get('paradigm', 'gate') != 'gate':
        result['rejection_reasons'].append(t('layoutmsg.not_gate', target))
        return result
    cal = None if all_to_all(md) else _calibration(client, md, target)
    if cal and cal.id:
        result['calibration_id'] = cal.id
    qualities, edges = _device_graph(md, cal)
    limits = md.get('limits') or {}
    limit = limits.get('max_qubits')
    required = circuit['n_qubits_declared'] if limits.get('qubit_count') == 'declared' else circuit['n_qubits']
    if _index(limit) and required > limit:
        result['rejection_reasons'].append(t('layoutmsg.qubits', target, limit, required))
    elif circuit['n_qubits'] > len(qualities):
        result['rejection_reasons'].append(t('layoutmsg.qubits', target, len(qualities), circuit['n_qubits']))
    elif edges == {} and circuit['n_qubits'] > 1:
        result['rejection_reasons'].append(t('layoutmsg.no_couplers', target))
    else:
        result['layouts'] = [dict(row, calibration_id=result['calibration_id'])
                             for row in _search(circuit, qualities, edges, top)]
        result['eligible'] = bool(result['layouts'])
        if not result['eligible']:
            result['rejection_reasons'].append(t('layoutmsg.no_embedding', target))
    return result


def _validate_top(top):
    if type(top) is not int or not 1 <= top <= MAX_TOP:
        raise BadRequest(t('layoutmsg.top', MAX_TOP))


def recommend(client, target, qasm, top=3):
    _validate_top(top)
    return _recommend(client, target, parse(qasm), top)


def compare(client, targets, qasm, top=3):
    _validate_top(top)
    circuit = parse(qasm)
    results = []
    for target in targets:
        try:
            result = _recommend(client, target, circuit, top)
        except QuafuError as exc:
            result = {'target': target, 'eligible': False, 'circuit': circuit, 'calibration_id': None,
                      'layouts': [], 'rejection_reasons': [str(exc)]}
        results.append(result)
    return {'circuit': circuit, 'targets': results}
