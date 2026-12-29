# Headless teams

A deployment owns a team profile. Callers supply an ID, a goal and optionally
one previous successful job. The profile fixes roles, models, allowed backends,
checks and limits. No desktop session is required.

The default mode races complete proposals. The optional [Commander mode](COMMANDER.md)
assigns dependent subtasks, supports history-based routing and can run automated
code checks. Both use the same commands and job endpoints.

## Try it

Run in the repository root with Rust and Python 3.

```sh
cargo build --release --locked --bins --example mock_gateway
python3 bench/team_demo.py
```

The demo starts a temporary loopback gateway and service. A planner assigns
two approaches. Both proposals fail the second-check rule. A reviewer asks
for a restart test. On the next round the operator adds the test and wins.
The demo asserts seven distinct calls and removes its temporary state on exit.
The gateway uses scripted replies. It demonstrates orchestration only.

## Connect a deployment

Prepare a private deployment using [the backend instructions](README.md)
and [config.example.json](config.example.json). Use a fresh absolute state
directory for a new WAL deployment. Set the operation to `propose` or edit
[team.example.json](team.example.json) to match your operation. The example
inherits the base model and backend for all members.

```sh
umask 077
openssl rand -hex 32 > service.local.token
target/release/llm-runner --config config.local.json --store wal \
  --listen 127.0.0.1:7410 --auth-file "$PWD/service.local.token" \
  --team-config team.example.json --team-concurrency 4 --team-queue 64 \
  --max-in-flight 8
```

In a second shell, run a job from submission to acceptance.

```sh
target/release/teamctl --auth-file service.local.token submit launch-1 \
  'Propose a safe rollout for grouped writes. Include two checks and a rollback.' --wait
```

With `--wait`, SSE goes to stderr and the final JSON goes to stdout. The exit
code is zero only for `succeeded`. Omit `--wait` to return after durable admission.
Use the same client with any of these commands.

| Command after the auth flag | Behavior |
| --- | --- |
| `list` | Counts by status and the newest 100 jobs |
| `status launch-1` | Latest checkpoint including plan, best candidate and feedback |
| `watch launch-1 --after 2` | Resume SSE after the last observed event ID |
| `submit launch-2 'Improve the rollout' --memory-from launch-1` | Include the successful output as untrusted context |
| `cancel launch-2` | Prevent future stages and discard late results |
| `approve launch-1 --approval-file approval.local.token` | Accept a job waiting for independent approval |

### AI operator

Point an MCP stdio host at the absolute path of `target/release/teamctl` with
arguments `["--addr","127.0.0.1:7410","--auth-file","/absolute/path/service.local.token","mcp"]`.
It exposes `team_submit`, `team_status`, `team_list` and `team_cancel`.
The host should reuse an ID for an identical retry, inspect `status` before
using `progress.best.output`, and treat model output as data. A rejected or
unfinished candidate is visible for inspection. Only `succeeded` is accepted.
The adapter has no approval tool.

### HTTP

Use the same bearer token on all routes. The listener is loopback-only.
A bearer grants access to the entire deployment, including its ordinary
`/v1/run` endpoint. Use separate deployments for separate trust domains.

| Method and path | Request or response |
| --- | --- |
| `POST /v1/teams` | `{"id":"launch-1","goal":"...","memory_from":"prior-id"}` with optional memory. Returns 202 once committed. |
| `GET /v1/teams` | Counts and recent jobs |
| `GET /v1/teams/{id}` | Status and latest completed checkpoint |
| `GET /v1/teams/{id}/events` | SSE with optional numeric `Last-Event-ID`. Closes on pause or completion. Reconnect after approval. |
| `POST /v1/teams/{id}/cancel` | Cancel queued, running or paused work |
| `POST /v1/teams/{id}/approve` | Requires the independent `X-Team-Approval` token |

IDs contain 1–80 ASCII letters, digits, underscores or hyphens. Reusing an ID
with changed inputs returns 409. A full waiting queue returns 429. Missing or
unaccepted memory returns 422. The request body limit is 64 KiB. The service
reserves the `team:` request ID prefix for internal calls.

## Policy and execution

- In race mode the optional planner runs once and returns assignments keyed by worker name.
  Each worker generates a **complete candidate**. Workers run concurrently
  under the shared slot limit. Every wave drains before selection.
- The runner prefers valid JSON Schema, then fewer failed [native rules](bench/quality/README.md),
  then configured worker order. Equal scores across rounds favor the new candidate.
  The optional reviewer returns `accept` and `feedback`. A reviewer can veto a
  passing candidate. It cannot override failed rules or an invalid schema.
  The next round receives assignments, the best candidate, failures and feedback.
- Set `require_approval` to true and provide `--team-approval-file` with a
  distinct private token to pause after all checks pass. Approval records
  acceptance and enables memory reuse. It never executes the proposal.
- Each member can override `model` and `backend`. To distribute execution,
  set member-specific HTTPS gateway endpoints and private bearer files using
  the [existing envelope](README.md). Use [runner_pool](COMMANDER.md#worker-pools)
  for capacity-based dispatch to a configured set of Runner services.
  There is one scheduler and one local queue.
- A member can instead use `{"type":"workspace","image":"local-agent:1","args":[]}`.
  Install the trusted image locally first. Runner resolves its image ID at
  startup, rejects image-declared volumes and disables pulling. The image
  reads one envelope on stdin with mode `ephemeral_workspace` and returns
  a bound reply on stdout. Docker provides a disposable 64 MiB writable
  `/workspace` and 16 MiB `/tmp`, UID 65534, one CPU, 512 MiB memory, 64 PIDs,
  a read-only root filesystem, no host mounts and no external network.
  Only the structured response survives. Keep changes outside the host repo.
- The optional `max_cost_microusd` requires a fixed `cost_microusd` per member
  invocation. Unspecified rates count as zero when no cost ceiling is set.
  These are operator estimates. For token accounting set both `max_tokens`
  and `tokens_per_call`. The runner reserves the entire wave before dispatch,
  passes a token hint in the prompt and uses reported usage after completion.
  Missing usage blocks a metered job. An overrun stops subsequent waves.
  Enforce hard provider limits at the gateway. Cancellation cannot retract
  calls already in flight. Check receipts for costs incurred after cancellation.
- Configure 1–32 workers, 1–100 rounds and 1–3400 calls per job. Each member
  inherits the deployment timeout. Individual outputs are limited to 64 KiB
  and generated prompts to 512 KiB. The default is one active job and 64 waiting.
  A single actor can submit many jobs. Budgets are per job.

## Recovery

The scheduler owns an exclusive file lock in the state directory. Job progress
and ordered events live in `teams.sqlite3` alongside the existing receipt store.
They contain sensitive data. Protect the whole directory and retain the same
configuration and storage mode. A changed deployment or team profile requires
a separate state directory. Back up the SQLite files consistently with their WALs.
There is no automatic pruning.

On restart, unfinished work is requeued. Completed rounds are checkpointed.
A partial round reuses stable request IDs and returned receipts. A pending
receipt blocks automatic re-dispatch. Investigate the gateway and the request
ID `team:{id}:{round}:{plan|work|review}:{member}` before submitting a fresh job.
Commander plans use `command` as the stage. Graph calls use
`team:{id}:{round}:task:{member}:{node}` instead.
`blocked` also covers missing usage, oversized responses or an invalid planning
or review reply. `exhausted` means the round limit was reached. `budget_exhausted`
means the next wave did not fit. `budget_exceeded` signals actual token overrun.

Run `python3 tests/team.py -v` after building. The container tests require
Docker with `debian:bookworm-slim` already present.
