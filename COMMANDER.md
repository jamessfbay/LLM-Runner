# Commander workflows

Use this mode when one goal needs several contributions before a final answer.
Keep [race mode](TEAM.md) when each worker should independently produce the
whole answer. The two modes share the queue, event log, budgets, approval gate
and cancellation behavior. Code checks and worker pools work in either mode.

## Offline example

Build in the repository root. The example uses Python 3 and Docker with
`rust:1.89-bookworm` already installed. It starts a temporary local gateway
and Runner service with an isolated state directory. No model key is needed.

```sh
cargo build --release --locked --bins --example mock_gateway
python3 bench/commander_demo.py
```

The scripted planner first asks two workers for a design and edge cases.
A third task consumes both artifacts and writes a Rust function. The first
program fails compilation. The planner sends the repair to a different
member. Its next program compiles and fails a signed-input test. The last
implementation passes both real Rust tests. The mock reviewer always votes
to accept, which exercises the independent code gate. The demo checks all
three rounds, 11 distinct backend calls and a duplicate submission.

For a live backend, follow the [deployment guide](TEAM.md#connect-a-deployment)
with a fresh state directory and `--team-config commander.example.json`.
The [sample profile](commander.example.json) specifically tests the function
`pub fn total(values: &[i32]) -> i32`. Replace the goal, schema, rules and
test logic together for another deliverable.

```sh
target/release/teamctl --auth-file service.local.token submit sum-01 \
  'Implement pub fn total(values: &[i32]) -> i32. Sum signed values and handle an empty slice.' --wait
```

## Planning and recovery

Set `commander` to `{"max_tasks": 8}` and supply a `planner`. The planner is
called once per round with the roster, budget information, previous plan,
best candidate and feedback. It returns a graph such as the following.

```json
{
  "tasks": [
    {"id":"design","member":"builder","instructions":"Choose an algorithm.","depends_on":[]},
    {"id":"cases","member":"operator","instructions":"List edge cases.","depends_on":[]},
    {"id":"build","member":"builder","instructions":"Implement the function.","depends_on":["design","cases"]}
  ],
  "final_task":"build"
}
```

The runner enforces 1–32 tasks, at most eight distinct parents per task,
valid IDs, a configured worker for each assignment and one final node.
All paths must lead to the final node. Cycles, missing dependencies and
invalid intermediate artifacts trigger replanning within the round limit.
After the planner call, the runner checks that the whole graph and optional
review fit the remaining budget using the configured token reservations.
Calls and costs are charged by dispatched wave.

Each wave runs under the global backend slot limit. Siblings may share a
worker. The receipt ID ends in `task:{member}:{node}` so those calls remain
distinct. Intermediate outputs must contain only a nonempty string named
`artifact`, with a 16 KiB limit on the encoded object. Each node gets only
its declared dependency artifacts under `context.inputs`. The final node
uses the deployment output schema and rules. There is no shared writable
host checkout or automatic merge.

The event stream records planning and each completed intermediate wave.
The database saves the validated plan and intermediate results. Recovery
resumes the first incomplete wave and reuses existing receipts. If a code
check precedes a reviewer, the exact scored inputs are checkpointed before
calling the reviewer. Incomplete backend receipts block re-dispatch.
A container interrupted before that checkpoint can run again.

## Code checks

Only the deployment profile can set `code_check`. The runner resolves the
local image to its immutable ID at startup and includes it in the deployment
fingerprint. The image must provide `/bin/sh` and declare no volumes.
The operator command runs via `/bin/sh -ec` in a fresh Docker container.
Only candidates that pass schema and native rules reach this step.

- `source_pointer` selects one nonempty source string. It enters through stdin.
  The runner never interpolates it into a shell command.
- The container has no external network or host mounts, a read-only root,
  unprivileged UID 65534, 512 MiB memory, one CPU and a 64 MiB temporary
  executable workspace. Configure `timeout_seconds` from 1 to 120.
- Exit 0 requires an exact byte match to nonempty `expected_stdout`, including
  any trailing newline. Use exits 10 and 11 for compile and test failures.
  Other nonzero exits, unavailable Docker and timeouts block the job.
- Send useful diagnostics to stdout. A failed check retains up to 2,048
  bytes as untrusted feedback in the candidate. The next round receives
  that feedback. Avoid putting secrets into test messages.
- A passing check shows that the sample tests passed. Candidate code runs
  alongside the in-container test harness and may influence it. Use independent
  validation before trusting adversarial submissions or releasing code.

## History and adaptive routing

Set `commander.history_window` to 1–64 to enable history. The default is zero.
At submission the queue freezes a snapshot of recent succeeded and exhausted
jobs in the same deployment. This keeps future completions from changing
the planner prompt during recovery.

The planner sees up to 256 characters of each successful goal. It may pick
one relevant example by returning its ID in `memory_id` or return an empty
string. The worker receives the selected successful output in
`context.recalled`. Explicit `--memory-from` takes precedence. Selection is
model-assisted within this bounded list. There is no embedding index.
Enable this only when sharing prior goals and outputs across the deployment
is appropriate.

With history enabled the planner can assign the final task to `$auto`.
The scheduler resolves it to a configured member before saving the plan.
It filters by remaining cost after fixed assignments and review, then ranks
workers by smoothed acceptance `(accepted + 1) / (attempts + 2)`, lower
configured call cost, lower mean final-node elapsed time and roster order.
Timing includes waiting for an execution slot and excludes code checks
and review. Only completed scored final-node attempts contribute. This is
a routing heuristic over recent jobs, with no model training, automatic
credential changes or profile rewriting.

## Worker pools

A team member may delegate inference to another Runner instance. Use the
following as its `backend` value.

```json
{
  "type":"runner_pool",
  "workers":[
    {"origin":"https://runner-a.example.com","agent":"builder","revision":"1","bearer_file":"/etc/runner/a.token"},
    {"origin":"https://runner-b.example.com","agent":"builder","revision":"1","bearer_file":"/etc/runner/b.token"}
  ]
}
```

Run each worker as a normal authenticated Runner service with its own state
directory and model backend. Runner continues to bind only to loopback.
For a separate machine use a trusted HTTPS proxy or a private loopback
tunnel. Base deployments cannot chain pools. Each pool lists 1–16 origins.
Keep remote tokens private and route to dedicated deployments.

Before each dispatch the scheduler probes authenticated `GET /v1/worker`
in parallel. It checks scope, operation, model, agent, revision and available
slots. It prefers more free slots and spreads ties by the request binding.
The chosen worker receives `POST /v1/run` with ID `worker:{binding}`.
Only an explicit pre-admission rejection from a busy Runner permits another
POST. Ambiguous failures block the job for reconciliation. A failed probe
alone never sends a prompt to that worker. The scheduler owns the job queue.
Worker discovery, cross-scheduler leases and scheduler failover are outside
this mode.

## Local validation and timings

On December 29, 2026, three sequential jobs on an Apple M1 Pro took
3.3241, 1.9854 and 2.4563 seconds from launching the submit client to
receiving the last SSE event. The median was 2.4563 seconds. Each ran
three separate Docker containers, with 11 scripted agent calls and two
failed checks before success. The timer includes the two CLI process
launches, the queue, WAL/full receipts, compiler and tests. It excludes
service startup, the final inspection and the duplicate-submission check.
This small sample measures the example with a cached image. It does not
estimate how often real models will repair code.

The existing race-mode smoke benchmark ran separately with 100 jobs per
case. With four candidates and eight concurrent jobs it completed 48.93
jobs/s, the same as the [previous single run](bench/team-recheck.jsonl).
P95 went from 208.25 to 228.77 ms. Repeat with more trials before drawing
conclusions about this change.

[Commander trials](bench/commander-checks.jsonl) · [Race recheck](bench/commander-recheck.jsonl)

```sh
python3 bench/commander_demo.py --repeat 3
python3 bench/team_speed.py --repeat 1 --samples 100
```
