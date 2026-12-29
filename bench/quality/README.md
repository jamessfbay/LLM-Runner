# Quality evaluation

This Rust workflow uses the [Harbor task and verifier concepts](https://docs.harborframework.com/core-concepts)
for Runner's single-turn, read-only requests. It implements a local task format.
It requires no Python runtime or Harbor installation. It does not import arbitrary
Harbor environments, build task Dockerfiles, or execute agent-provided code.

## Run a job

Start the [mock gateway](../../README.md#quick-start) and use the local
`propose` deployment from the quick start. Run these commands from the repo root.

```sh
target/release/llm-runner --config config.local.json --max-in-flight 2 \
  eval --dataset bench/quality/mock --job smoke --attempts 3 --atif

target/release/llm-runner --config config.local.json \
  regrade --dataset bench/quality/mock --job smoke --attempts 3
```

The mock echoes the exact prompt including its trailing newline. All three
trials should score 1. Repeat the first command to see three replay hits.
The second command reads receipts only. It works with the gateway stopped.

For real deployments, choose a dataset that matches the allowed operation.
The following commands use the same config paths as the corresponding host.
They make real backend calls on first execution. Use a dedicated evaluation
deployment or account for this traffic in the backend budget.

```sh
target/release/llm-runner --config "$NOX_RUNNER_CONFIG" --max-in-flight 2 \
  eval --dataset bench/quality/planning --job plan-v1 --attempts 3 --min-score 1

target/release/llm-runner --config "$REVIEW_CONFIG" --max-in-flight 2 \
  eval --dataset bench/quality/review --job review-v1 --attempts 3 --min-score 1
```

`REVIEW_CONFIG` is the Runner deployment path in CTOLoopRust's
`codex.read_only_runner.config`. These small fixtures test waiting under a
deployment freeze and reviewing a clean change. They use task-specific output
schemas. Run `python3 tests/hosts.py` for an isolated test of the actual host
adapters plus the sample evaluation jobs. The host integrations keep their
own business checks and do not launch evaluation jobs on live requests.

Use the process exit code to gate a release. A job succeeds when every trial
has a valid score and the mean meets `--min-score` (default 1). A failed gate
still writes a JSON report. Configuration or dataset errors exit before grading.

## Dataset contract

Each visible child directory is a task. Files at the dataset root are ignored.
Task names, job IDs and reward labels use 1–80 ASCII letters, digits, underscores
or hyphens. The whole dataset is checked before dispatch. Each input file and
serialized request is limited to 2 MiB. Use 1–1,000 attempts per task and at
most 10,000 trials per job.

```text
dataset/
  task_name/
    task.toml
    instruction.md
    schema.json
    tests/checks.json
```

- `task.toml` sets only `operation` and `timeout_seconds`. Deployment policy
  controls scope, model, backend and maximum timeout.
- `instruction.md` is the exact prompt. Include the context the agent needs.
- `schema.json` defines the object output schema. Evaluation always validates
  it. Use self-contained schemas. External file and HTTP retrieval are disabled.
- `tests/checks.json` maps labels to JSON Schemas evaluated against the entire
  output. Each match scores 1, each mismatch scores 0. Require expected fields
  in the schema or the checks. See [the mock task](mock/echo/tests/checks.json).
  Grading rules are never included in the backend request.

### Optional script verifier

Replace `tests/checks.json` with `tests/test.sh` and explicitly select a trusted,
locally installed Linux image containing `sh`, `timeout` and `cat`.

```sh
target/release/llm-runner --config config.local.json eval \
  --dataset bench/quality/docker --job docker-smoke --verifier-image debian:bookworm-slim
```

Runner resolves the image ID before dispatch and never pulls images. Use
a local Docker daemon. The container receives only the read-only script and
`/app/output.json` as file mounts. It runs as UID 65534 with networking
disabled, a read-only root filesystem, no capabilities, one CPU, 256 MiB
of RAM and a 64-process limit. The script has 30 seconds and must exit zero.
Write a number in [0,1] to `/logs/verifier/reward.txt` or a nonempty map of
labeled scores in that range to `/logs/verifier/reward.json`. JSON takes
precedence. No script runs on the host. Only the grading step uses this
container. Existing execution backends retain their own isolation policies.

## Recovery and reports

Global flags such as `--store wal`, `--sync` and `--max-in-flight` precede the
subcommand. Match storage and sync modes across clients. Concurrency is per
process. Reserve the request ID prefix `eval:` for jobs. Requests use
`eval:<job>:<task>:<attempt>` with attempts starting at 1.

- Resume with the same job ID, dataset, attempts, deployment and grading rules.
  A lock prevents competing runs of the same job. Completed requests replay.
  Missing requests run once. Unconfirmed requests require reconciliation.
- Use a new job ID for independent measurements or changed inputs.
- Change grading rules and use `regrade` to compare scores on the same outputs.
  Missing or inconsistent receipts are invalid trials. Regrading never claims
  a new request or calls the agent. Keep the original state and deployment.
- A schema mismatch scores zero. Valid dimensions are equally weighted within
  a trial. The job mean weights valid trials equally. Execution or grader errors
  are excluded from the mean and always fail the gate. A lack of valid results
  gives a null mean.

The private `<state>/jobs/<job>/` directory contains an input and grader
manifest plus the latest `result.json`, `replay.json` (all receipts replayed)
and `regrade.json` as applicable. Standard output contains the current report.
The report records individual checks, errors, output hashes, known usage and
fresh execution P50/P95. Replays do not add to fresh latency or token totals.
Unknown usage counts are reported separately. The original object remains in
the regular file or WAL receipt store.

`--atif` also writes one [ATIF v2](https://atif.harborframework.com/) JSONL file
per returned trial. This contains the complete prompt and final object as two
messages. Runner cannot infer internal tool events from a receipt. Keep these
files private. Omitting the flag later leaves prior exports in place.

## Resident evaluation service

For repeated jobs, load the dataset and compile its validators once at startup.
Use the ordinary loopback service token and an operator-selected dataset.
The example assumes a fresh WAL state and the mock `propose` deployment.
If the deployment already uses file receipts, omit `--store wal`.

```sh
target/release/llm-runner --config config.local.json --store wal \
  --listen 127.0.0.1:8710 --auth-file "$RUNNER_TOKEN_FILE" \
  --eval-dataset bench/quality/rules --eval-queue 8 --max-in-flight 8
```

Submit the following body to `POST /v1/eval` with the same Bearer header as
`POST /v1/run`. Send it to `POST /v1/regrade` to read committed outputs
without calling the backend. A new experiment needs a new job ID.

```json
{"job":"rules-smoke","attempts":4,"min_score":1.0}
```

The service accepts only these three fields. The two numeric fields default
to 1. HTTP clients cannot set paths, images, scripts, or ATIF export. Use
`--eval-atif` at startup to store sensitive transcripts for this dataset.
Restart to pick up changes to the tasks or grading rules. Use the same
job ID and attempts with regrade after a grading change.

- Without `--eval-dataset` both evaluation routes are disabled.
- One job runs at a time. Its trials run concurrently on the same Tokio
  blocking pool and semaphore as `/v1/run`. The FIFO accepts 8 waiting jobs
  by default, configurable from 1 to 256. The waiting list is in memory.
- Accepted jobs finish on client disconnect. Ctrl-C drains the queue.
  After a crash, resubmit with the same ID and inputs to recover from receipts.
- HTTP 200 contains the CLI report. Check `passed` even on 200. Invalid jobs
  return 400, absent jobs 404, conflicting jobs 409, oversized bodies 413
  (4 KiB limit), and a full queue 429. Back off and retry with the same ID.

## Native field checks

Use exactly one of `tests/checks.json`, `tests/rules.json`, or `tests/test.sh`.
[The rules example](rules/echo/tests/rules.json) selects fields with JSON
Pointers. Each labeled rule returns 1 or 0. Missing fields score 0, including
when equality expects null. The full output schema runs first.

| op | Additional fields | Comparison |
| --- | --- | --- |
| equals | value | Exact JSON value |
| exists | none | Pointer resolves, including null |
| prefix | value | String starts with the supplied string |
| contains | value | String contains the supplied substring |
| range | min, max | Inclusive numeric bounds using f64 |

## Reusing grading containers

For trusted grading scripts, opt into a pool of stopped containers. Use
`--sandbox-pool 2` and `--verifier-image debian:bookworm-slim` for CLI jobs,
or `--sandbox-pool 2` and `--eval-verifier-image debian:bookworm-slim` with
`--eval-dataset` on the service. The default pool size is zero.

```sh
target/release/llm-runner --config config.local.json --max-in-flight 2 \
  --sandbox-pool 2 eval --dataset bench/quality/docker --job pooled-smoke \
  --attempts 8 --verifier-image debian:bookworm-slim
```

The pool size limits idle containers. Use `--max-in-flight` to limit active
trials. Each grade starts a fresh process, with fresh tmpfs mounts and
read-only inputs. Runner clears input files on return, discards failed
containers and removes pooled containers on normal shutdown. Images with
declared volumes are refused in pool mode. Use a separate deployment per
trust domain. A forced process exit can leave containers and temporary
files behind. Keep the default one-shot behavior for independent lifecycles.

## Persistence and incremental exports

The SQLite WAL writer groups up to 32 already queued operations in a
transaction. There is no timer delaying a single request. A claim must commit
before execution, and completion must commit before the result is returned.
A transaction failure fails the entire group. File receipt behavior and the
default full synchronization policy are unchanged.

Repeated ATIF exports compare the existing file with the new bytes. Identical
files avoid a second write and sync. Missing or modified files are regenerated
atomically. The report includes an `atif_reused` count and a flag on each trial.
Receipt validation and scoring still run on regrade.

## Verification

```sh
cargo test --locked
cargo test --locked -- --ignored
cargo build --release --locked --bin llm-runner --example mock_gateway
python3 tests/service.py -v
```

The ignored container tests require Docker and a cached `debian:bookworm-slim`.
