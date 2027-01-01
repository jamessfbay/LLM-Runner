# LLM-Runner

A Rust execution engine for individual agent requests, quality evaluation and
headless teams. All three share persistent receipts and a bounded set of
backend slots. A single request uses a deployment-owned read-only backend.
Teams can also use disposable, isolated Docker workspaces.

[Alma, Orca and LLM-Runner feature and performance comparison](bench/comparison.zh-CN.md) · [Team benchmarks](bench/team-speed.md)

[Engineering releases](bench/engineering.md) · [Integration and optimization across eight projects](ECOSYSTEM.zh-CN.md)

[Minimal intervention learning](bench/intervention.md): opt-in failed-round
checkpoints, operator hints, blinded retry controls and offline re-verification.

Export redacted execution evidence without redispatch using `llm-runner evidence`.
Check frozen replay and shadow cohorts with `runner-pairs`. The pinned NOX
integration also requires separate evaluator and CI signatures before staging.
Neither a Runner result nor an unsigned comparison can authorize deployment.

## Run an agent team

One operator or AI can submit a goal, follow events, inspect costs and failed
checks, and cancel the job. The team plans, races candidates, grades them and
iterates on review feedback until acceptance or a configured limit.

Run a two-round example locally with a synthetic gateway and no model key.

```sh
cargo build --release --locked --bins --example mock_gateway
python3 bench/team_demo.py
```

See the [operator guide](TEAM.md) for CLI, MCP, HTTP, approval and recovery,
the [team profile](team.example.json) for a starting point, and the
[team benchmark](bench/team-speed.md) for submission-to-SSE measurements.

### Plan dependent tasks and repair code

Enable the [Commander workflow](COMMANDER.md) to plan dependent tasks, run
independent nodes in parallel and send compiler or test diagnostics back to
the team. The [example profile](commander.example.json) checks Rust code
in a disposable container. With the release binaries above and a local
`rust:1.89-bookworm` Docker image, run `python3 bench/commander_demo.py`.
The model replies are scripted. The compiler and tests run for real.

## Native quality evaluation

Use `eval` to run a dataset through the same Rust execution path as stdin
and HTTP. Use `regrade` to score existing receipts without model calls.
The [quality workflow](bench/quality/README.md) includes runnable examples,
planning and review fixtures, Docker grading and optional ATIF v2 export.

Enable the [resident evaluation service](bench/quality/README.md#resident-evaluation-service)
with `--eval-dataset` to evaluate or regrade jobs over authenticated HTTP.
It reuses compiled rules, shares a concurrency limit with ordinary requests,
and supports an optional pool of stopped Docker containers.
See [local evaluation benchmarks](bench/eval-speed.md) for measured changes.

## Benchmark: LLM-Runner vs. Orca Agent Engine

Local macOS benchmark, 100 distinct short echo requests per trial, one at a time.
No LLM inference, tools or replay hits. Lower latency is better.

| Execution path | P50 | P95 | Turns/s | Orca P50 / path P50 |
| --- | ---: | ---: | ---: | ---: |
| Orca self-hosted mock, warm session | 504.25 ms | 521.51 ms | 1.89 | 1.0x |
| Original LLM-Runner CLI, files/full | 31.61 ms | 37.83 ms | 31.54 | 16.0x |
| LLM-Runner service, files/full (default) | 27.63 ms | 32.87 ms | 35.73 | 18.2x |
| LLM-Runner service, WAL/full | 12.88 ms | 17.56 ms | 74.59 | 39.2x |
| LLM-Runner service, WAL/fsync (opt-in) | 0.461 ms | 0.629 ms | 2,096.07 | 1,093x |

**What the comparison measures:** time for a client to observe a completed mock
turn. Orca runs a managed session through a worker and an SSE event stream. Its
[PostgreSQL transcript tail polls every 500 ms by default](https://github.com/orca-ae/orca-agent-engine/blob/980c2c68cbf7a2b72b796c4c71f737b36853cb94/packages/transcript-store/src/postgres-store.ts#L27).
LLM-Runner returns a receipt directly after a local HTTP gateway responds and
the result is committed. The optional team queue has its own [separate benchmark](bench/team-speed.md).

**The 1,093x ratio is not a general agent or inference speedup.** It is the
median P50 ratio for this mock workload with an opt-in setting that trades away
the extra macOS drive-cache flush. P95 did not reach 1,000x. With full sync,
the WAL service took 12.88 ms versus 34.06 ms for the original CLI in the
paired run, a 2.64x improvement. See the [benchmark report](bench/README.md)
for all trials, outliers, source revision and reproduction commands.

## Quick start

Requires Unix, a stable Rust toolchain with Cargo, and a C compiler for bundled
SQLite. The example uses a local mock gateway and needs no API key.

```sh
cargo build --release --locked --bin llm-runner --example mock_gateway
target/release/examples/mock_gateway
```

The gateway prints its loopback port. In another terminal, create a local copy of
[config.example.json](config.example.json) named `config.local.json`. Set
`state` to an absolute path to a new private directory. Replace the entire
`backend` object with the following, using the port printed above:

```json
{"type":"http","endpoint":"http://127.0.0.1:PORT/mock"}
```

Run a task:

```sh
target/release/llm-runner --config config.local.json <<'JSON'
{
  "protocol": "llm-runner/v1",
  "request_id": "run-42:plan:1",
  "scope": ["nox", "local", "default"],
  "operation": "propose",
  "timeout_seconds": 60,
  "prompt": "Review this plan.",
  "output_schema": {"type":"object","properties":{"text":{"type":"string"}}}
}
JSON
```

Look for `status: returned` and `output.text` containing `mock: Review this plan.`.
Repeat the same request to read the stored receipt. Changing the prompt with the
same ID is a conflict. Use a new ID for a genuinely new task.

With the same mock gateway and config, run a quality check and grade it again.

```sh
target/release/llm-runner --config config.local.json --max-in-flight 2 eval --dataset bench/quality/mock --job smoke --attempts 3
target/release/llm-runner --config config.local.json regrade --dataset bench/quality/mock --job smoke --attempts 3
```

## Local HTTP service

Run one instance per trust domain. Provision a separate random service token
(for example, 32 random bytes encoded as hex) in an absolute, private file
with mode 0600. Do not reuse the upstream API key.

```sh
target/release/llm-runner --config /etc/runner/nox.json \
  --listen 127.0.0.1:8710 --auth-file /etc/runner/nox.token --max-in-flight 16
```

Send the same JSON to `POST /v1/run` with `Authorization: Bearer <token>`.
Reuse the HTTP connection for multiple calls. Successful responses have
`Cache-Control: no-store`; `X-Runner-Replay: true` indicates a previous receipt.
The service reads its configuration and inbound token at startup.

| HTTP status | Meaning |
| --- | --- |
| 400 / 401 | Invalid request or scope / missing or incorrect service token |
| 408 / 413 | Upload exceeded 10 seconds / body exceeded 2 MiB |
| 409 | Already running, conflicting ID, or unconfirmed receipt |
| 422 | Returned output failed the optional schema check. The original receipt remains committed. |
| 429 | All execution slots occupied. Back off and retry with the same ID. |
| 500 / 502 | Local execution error / unconfirmed backend result. Inspect the original receipt before retrying. |

The concurrency limit defaults to 16 and cannot exceed 256. A disconnected
client does not free the slot while the backend is still running. Ctrl-C stops
accepting new work and drains requests. Do not expose the service publicly.

## Storage and failure handling

The receipt key is scoped by `scope` and `request_id`. A SHA-256 binding covers
the request and deployment configuration. Runner commits a pending receipt
before dispatch and records the returned result only after checking the reply.
An ambiguous exit leaves a pending receipt. Reconcile it with the backend;
do not silently issue a new ID. A timeout does not cancel remote work.

| Option | Behavior |
| --- | --- |
| `--store files` (default) | Per-request file locks and atomic receipt replacement. Reads existing file receipts. |
| `--store wal` | SQLite WAL, unique request keys and conditional completion. No database lock held during inference. Start with a new empty state directory. |
| `--sync full` (default) | Full synchronization, including an extra drive-cache flush on macOS. |
| `--sync fsync` | OS-level fsync without the additional macOS flush. For reconstructible read-only tasks, not equivalent power-loss protection. |

Use local storage, mode 0700, and the same storage and sync settings across
processes. Do not mix file and WAL receipts in one directory or point legacy
binaries at a WAL store. Use an online SQLite backup or preserve the WAL with
the database. Both WAL modes use SQLite synchronous=FULL. Receipts contain
raw results, not the full input prompt. Treat them as sensitive data. Hosts
with separate state directories need upstream deduplication.

## Backend contract

The deployment fixes the agent, revision, model, operations, scope, backend
and timeout. Requests cannot override the executable, URL, credentials or
working directory. Optional `expected_model` must match. Bump `revision` when
the model, tools or backend change. Runner does not fail over to another agent.

| Backend | Example configuration |
| --- | --- |
| HTTP | `{"type":"http","endpoint":"https://gateway.example.com/v1/run","bearer_file":"/etc/runner/agent.token"}` |
| Standard I/O | `{"type":"stdio","binary":"/opt/bin/company-agent"}` |
| Codex CLI | `{"type":"codex","binary":"/opt/bin/codex","api_key_file":"/etc/runner/codex.key"}` |

HTTP uses a synchronous POST with `Idempotency-Key` set to the binding. Redirects
are disabled and plaintext HTTP is limited to loopback. Standard I/O receives
one JSON request on stdin and must return one JSON reply on stdout and exit
successfully. Both receive `request`, `binding`, `agent`, `revision`, `model`,
`mode: read_only` and the smaller of the requested and configured timeouts
in `timeout_seconds`. Return the original binding:

```json
{
  "protocol": "llm-runner/v1",
  "binding": "<binding from request>",
  "status": "returned",
  "reply": {"output": {"text": "Review required"}, "usage_tokens": 42}
}
```

Codex runs in a fresh temporary directory with a read-only sandbox, structured
output and token accounting. Local executables must work with a minimal PATH.
Use absolute paths and private key files. Read-only mode is a contract, not a
sandbox for arbitrary third-party executables. Use trusted backends that enforce
their own network, tool and filesystem restrictions.

Runner returns `protocol`, `request_id`, `operation`, `binding`, `agent`, `revision`,
`status`, `output`, `output_sha256` and `usage_tokens`. A missing usage count is
unknown, not zero. Runner checks the response envelope and object type. Set `verify_schema` to
`true` in deployment JSON to check the request's full JSON Schema on both
stdin and HTTP, including replays. The example enables this option. Omission
preserves the previous behavior. Invalid schemas fail before dispatch.
A mismatched object stays in the receipt store and is withheld from the caller.
This delivery check can be enabled without invalidating previous bindings.
The host still owns evidence, authorization and acceptance criteria.
A returned result never constitutes approval.

## Host integrations

- **NOX v2:** load `src/lib/runtimeV2/runnerAdapter.ts` through
  `NOX_ADAPTER_MODULES` in the host. Set `NOX_RUNNER_BIN`, `NOX_RUNNER_CONFIG`
  and `NOX_RUNNER_STATE`. Enable `NOX_RUNNER_NETWORK=1` only when appropriate.
  Bind `runner.planner` to the planner capability with a model-call budget and
  scope `["nox", organization_id, workspace_id]`. NOX expects its own proposal schema.
- **CTOLoopRust:** configure `codex.read_only_runner` with scope
  `["ctoloop","owner/repo"]`, a matching model and operations `review` and
  `diagnosis`. Only send approved diffs, logs and context. Delivery stays with the host.
- **Orca:** the benchmark is a separate client, not a native Orca adapter.
  A custom bridge must map the binding to a session and wait for a terminal
  result. Never approve an action on behalf of the host.

Existing CLI integrations do not switch to HTTP automatically.

## Development FinQA probe

From LLM-Runner with Python 3.11+ and the sibling native KG example already built:

```sh
python3 -I tools/dev_probe_runner.py ../LLM-KG/target/release/examples/dev_evidence_batch < requests.json
```

Stdin is one JSON array of objects containing only `question` (string),
`pre_text` and `post_text` (string arrays), and `table` (array of string arrays).
The bridge sends NDJSON to up to four isolated KG processes (90 seconds each).
Stdout is one JSON object with `observations` in input order and `workers` equal
to the number of shards (zero for empty input). Invalid input, failed processes,
malformed replies or per-shard count mismatches fail nonzero with no partial
result. This local development tool does not grade, train or deploy.

## Tests

```sh
cargo test --locked
cargo clippy --locked --all-targets -- -D warnings
cargo fmt --check
cargo build --release --locked
python3 tests/service.py -v
python3 -I tests/test_dev_probe_runner.py -v
```

The Rust and HTTP tests use local fixtures. The optional cross-repository smoke
test requires sibling NOX and CTOLoopRust checkouts, their host adapters, Node
22+, the NOX dependencies and a debug build of CTOLoopRust. Run
`cargo build --locked` and `python3 tests/hosts.py` from LLM-Runner.
