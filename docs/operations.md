# Shared operations and CLI

`quafu.capabilities()` returns the bundled manifest as a fresh dictionary.
Its `schema_version` is 1 and its `sdk_version` matches the installed package.
Each capability lists its operation ID, CLI path, MCP tool name, authentication
and side effect, optional packages, and JSON input and output schemas. The
`sdk_callable` entry identifies the shared dispatcher. Pass the capability's
`id` as the first argument. Login, logout, and local settings have a
`null` MCP tool name.

```python
import quafu
from quafu.operations import dispatch, run_envelope

manifest = quafu.capabilities()
devices = dispatch("devices.list", {"paradigm": "gate"})
reply = run_envelope("devices.get", {"target": "Dongling", "topology": True})
```

`dispatch` returns a JSON object and raises `QuafuError` on failure.
`run_envelope` wraps the object under `data` with `ok: true` and
`schema_version: 1`. A failure has `ok: false` and an `error` object with
`code`, `type`, `message`, `category`, `retryable`, and `details`.
Pass an existing `Client`, or pass `base_url`, `proxy`, or `ca_bundle` to
configure the connection. Use `quafu login` or an installed API key for
authenticated operations. Shared operations do not start an interactive
login on missing credentials.

## Command-line input

```bash
quafu devices --paradigm gate
quafu layout recommend Dongling --qasm-file circuit.qasm --top 3
quafu submit sim --qasm-file circuit.qasm
quafu job results JOB_ID --no-wait
quafu qiskit bind --input-json @bind.json
quafu kb search "parameter sweep" --section sdk --limit 5
quafu doctor --online
```

New commands print the shared JSON envelope with or without `--json`.
`whoami --json` prints the legacy flat account object. Command help lists
the named options. `--input-json` accepts an entire parameter object as inline
JSON, `@FILE`, or `-` to read standard input. Options expecting arrays or
objects accept JSON. Text options also accept `@FILE` and `-`. QASM and template
options have a `-file` form. Set `--base-url`, `--proxy`, and `--ca-bundle`
before the command name to override the connection configuration.

## Layout, Qiskit, and algorithms

Layouts prioritize mappings with a zero estimated SWAP count. Calibration
scores use public coherence and fidelity metrics and the measured overlay.
Recommendations include the logical circuit summary, physical indices,
estimated SWAPs, score breakdown, and calibration ID. Ineligible targets
include a reason. A bounded search can miss feasible mappings, and the
estimated SWAP count is a weighted distance estimate.

For physical QASM use `quafu qiskit transpile TARGET --qasm-file FILE`
or `quafu.qiskit.compile_qasm(qasm, metadata)`. The result includes the exported
QASM, address-space size, initial layout, and active physical indices.
Pass `metadata=` to `quafu.qiskit.to_qasm()` to validate an existing physical circuit.
With `compiler=none`, submissions use platform physical indices.

Use `quafu qiskit bind` or `quafu qiskit sweep` with QASM containing
`{{parameter}}` placeholders, or with a `circuit_spec` object. Its `num_qubits`,
optional `num_clbits`, and `gates` describe the circuit. Each gate has a
`name`, a `qubits` array, optional `clbits`, and optional `params` containing
numbers or parameter names. Sweep point columns follow parameter-name order.

`quafu algorithm list` and `quafu algorithm describe NAME` work without optional
packages. Install `quafu-algorithms>=0.3.0,<0.4` to execute algorithm runs.
Cloud backends use the selected SDK client and require QUAFU credentials.
`algorithm.describe` publishes the JSON schema for the selected algorithm's
`params` object.

## Knowledge base

`kb search` ranks public QUAFU articles, and `kb qa` returns a matching source
excerpt and its results. `kb get` accepts an ID, slug, or supported article
path. Results report the canonical URL, content status, and any notice for
empty or short articles. The SDK stores its index and fetched articles in
SQLite under `kb-cache` in the SDK config directory. `kb refresh` revalidates
the catalog and `kb status` checks the local cache. Offline results from the
cache carry `stale: true`.
