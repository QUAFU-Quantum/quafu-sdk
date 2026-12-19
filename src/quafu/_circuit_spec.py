"""Build optional Qiskit circuits from serializable inputs."""

from ._i18n import t
from .errors import BadRequest


def circuit_from_spec(spec):
    """Accept OpenQASM 2 text or a circuit with indexed gates and named parameters."""
    from .qiskit import qasm2  # The adapter supplies the optional dependency installation hint.
    from qiskit import QuantumCircuit
    from qiskit.circuit import Parameter
    from qiskit.circuit.library.standard_gates import get_standard_gate_name_mapping
    from qiskit.exceptions import QiskitError

    try:
        if isinstance(spec, str):
            spec = {'qasm': spec}
        if not isinstance(spec, dict):
            raise TypeError()
        if 'qasm' in spec:
            return qasm2.loads(spec['qasm'], include_path=(), custom_instructions=qasm2.LEGACY_CUSTOM_INSTRUCTIONS)
        n_qubits, n_clbits = spec['num_qubits'], spec.get('num_clbits', 0)
        if any(type(n) is not int or n < 0 for n in (n_qubits, n_clbits)):
            raise ValueError()
        circuit = QuantumCircuit(n_qubits, n_clbits, name=spec.get('name'))
        gates = get_standard_gate_name_mapping()
        parameters = {}
        for item in spec['gates']:
            name = item['name']
            qubits, clbits = item['qubits'], item.get('clbits', [])
            if any(type(i) is not int or not 0 <= i < circuit.num_qubits for i in qubits):
                raise ValueError()
            if any(type(i) is not int or not 0 <= i < circuit.num_clbits for i in clbits):
                raise ValueError()
            values = []
            for value in item.get('params', []):
                if isinstance(value, str):
                    if value not in parameters:
                        parameters[value] = Parameter(value)
                    value = parameters[value]
                values.append(value)
            if name not in gates:
                raise ValueError()
            operation = gates[name]
            if values or operation.params:
                if len(values) != len(operation.params):
                    raise ValueError()
                operation = type(operation)(*values)
            circuit.append(operation, qubits, clbits)
        return circuit
    except (KeyError, TypeError, ValueError, IndexError, QiskitError) as error:
        raise BadRequest(t('ops.bad_circuit', str(error) or type(error).__name__), code='invalid_circuit') from error
