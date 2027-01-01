# Managing an engineering agent team as a single person or AI

The lead specifies a repository, task, budget and acceptance rules. The system handles queuing, execution, verification and failure analysis. The lead intervenes for missing permissions, conflicting evidence, exhausted budgets and release approvals. Separate checks cover read-only host calls, offline evaluation and synthetic releases. Collecting paired real repairs and running unattended in production remain open.

## Responsibilities across eight projects

| Project | Local capabilities | Integration with Runner |
| --- | --- | --- |
| NOX | Rust engineering integration, shared contracts, scheduled scans, PostgreSQL recovery and independent signature verification | Requests planning advice and coordinates learning and releases. Retains recovery logs and checks signatures |
| CTOLoopRust | Queue, leases, isolated worktrees, verification, PRs, failure discovery and redacted exports | Owns code writes, branches and effective policy. The Runner adapter allows only review and diagnosis |
| LLM-Runner | Read-only model calls, team concurrency, budgets, persistent receipts and offline rescoring | Advises, records verifiable execution details and checks frozen sample coverage. Independent CI determines acceptance |
| LLM-MemShare | Authorization, versioned reads, handoff leases and revocation | Reauthorize before each use of shared experience. Runner history cannot override revocation |
| LLM-CLAW | Engineering evidence extraction and checks of original text, reference locations and digests | Supplies traceable evidence. Labels model summaries separately |
| LLM-KG | Ingestion and retrieval isolated by run | Returns scoped evidence references. Cross-project use requires separate permission |
| LLM-KEE | Generates candidates for review from failures and records promotion and rollback experience | Produces advice and drafts only. Cannot change live policy |
| PERFITRSI | Registration, snapshots, paired experiments, approvals, canaries, promotion and rollback | An independent evaluator submits signed results and the host confirms by reading them back. Runner has no release authority |

Inspect sibling checkouts at `NOX/docs/SYSTEM_BLUEPRINT.md`, `NOX/integrations/engineering/{README.md,OPERATIONS.md,src/evidence.rs}`, `CTOLoopRust/src/{agent.rs,rsi.rs,rsi/driver.rs}` and `CTOLoopRust/PERFITRSI.md`. Some integration code exists only in local worktrees. Verify source and binary provenance before reproduction.

## 7. Optimization priorities

| Priority | First deliverable | Acceptance criteria |
| --- | --- | --- |
| P0.1 | Pin all eight repositories, build compatible RSI separately and add both integrations below to cross-repository CI | Rebuild from a clean checkout and retain commit IDs, build digests and contract versions. Reject mismatches before experiment creation |
| P0.2 | Start with one repository and one type of stalled repair. Connect independent CI and cost records to CTOLoopRust's queue, worktrees and PRs | Both arms cover every frozen case with traceable evidence. Missing costs, acceptance results or entire cases and version mismatches block review |
| P0.3 | Compare two repair strategies in read-only shadow mode with identical model, budget and checkout | Report pass rate, fixes, regressions, cost per accepted task, P95, violations and human takeover rate. Use predeclared review rules |
| P1.1 | Reference shared experience per task. Recheck MemShare authorization, version, evidence and current policy through NOX recall before execution | Deny the next use after revocation, rollback or version change, including resumed tasks and cached history. Handle live policy rollback separately from revocation |
| P1.2 | Let the host select a single call or team per task, control concurrency by quota and dispatch remote workers under leases | Avoid duplicate charges after restart, timeout or lease loss. Pause to reconcile uncertain results. Preserve existing single-call budgets |
| P2 | Time queue, persistence, gateway, verification and SSE separately and address bottlenecks | Compare at least three rounds with identical tasks, call counts, full sync and acceptance rules. Then target single-candidate P50 below 10 ms |

**Delivery.** CTOLoopRust claims work and prepares an isolated worktree. Runner diagnoses or reviews. The host edits, verifies independently and delivers a PR under repository rules. For multi-file patches, check the base, paths, conflicts, tests and rollback on the host first. Runner's DAG represents dependencies within a run. Keep the existing project backlog.

**Learning.** Start with CTOLoopRust's `learning-queue` and `learning-event`. NOX uses MemShare for handoff and CLAW, KG and KEE to generate candidates. PERFITRSI handles experiments and approvals. The current `ctoloop-repair/v1` permits only bounded changes to `max_iterations` or `replan_after_stalls`. Evolving prompts, roles or skills requires a separate policy contract and regression set. Publish shared experience only after confirmed promotion. Rollbacks retain drafts only.

## Two available tools

### 1. Export a redacted receipt for one call

```sh
target/debug/llm-runner --config "$RUNNER_CONFIG" evidence < original-request.json
# For WAL deployments insert --store wal before evidence
```

Supply the original `llm-runner/v1` request. The read-only check verifies scope, request and deployment binding, completion, structured output digest and any enabled schema checks. Missing or incomplete records, changed requests and digest mismatches fail. No model access is needed. Process requests within the host to keep prompts out of shared storage.

The `llm-runner.execution/v1` result includes `receipt_key`, `binding`, `receipt_sha256`, `output_sha256`, `usage_tokens` and `schema_checked`. Join on the host's `runner_binding` and verify scope and request ID separately. CTOLoopRust hashes command response text for `output_sha256`. Runner hashes only structured output, so the fields cannot be compared directly. Leave missing usage null. Digests check consistency. Independent signatures, billing evidence and acceptance are still required.

### 2. Keep hard cases in paired evaluations

The independent evaluator saves the raw manifest bytes and SHA-256 **before** running either strategy. Each `input_sha256` should cover the fixed task, code version, verifier, model and budget. Experiment fields are epoch, snapshot, kind, baseline and candidate. See the [runnable example](tests/engineering.py) for sample and submission formats.

```json
{
  "schema": "llm-runner.repair-cohort/v1",
  "tenant": "example", "project": "repair", "repository": "example/repair",
  "experiment": {"epoch":"trial","snapshot":"s1","kind":"replay","baseline":"old","candidate":"new"},
  "cases": [{"case_id":"issue-1","input_sha256":"<replace with a 64-character lowercase digest>"}]
}
```

The evaluator supplies `batch.json` with the saved `manifest_sha256`, the same `experiment` and `rows`. Each row contains case_id, input_sha256, arm and result. Each case must have exactly one baseline and one candidate row. See the [Rust types](src/bin/runner-pairs.rs) for NOX's nine required result fields. Keep raw logs and prompts out of IDs and results.

```sh
target/debug/runner-pairs --manifest cohort.json --expect-sha256 "$FROZEN_SHA256" \
  --nox-bin ../NOX/integrations/engineering/target/debug/nox-engineering \
  --nox-config "$NOX_CONFIG" < batch.json > unsigned-panel.json 2> audit.log
```

Only the deployer may specify binaries and configuration. The command runs only `prepare` without inheriting environment credentials. On success stdout returns the unchanged unsigned `nox.paired/v1` and stderr records byte digests for the manifest and panel. Check the exit code first. Only replay and shadow are supported. The real host collects observed canary results. Each input is limited to 16 MiB.

Runner provides an optional precheck. The pinned NOX stage independently enforces the saved manifest, independent CI signatures, host receipts, bills and unique provenance. Production requires separate key management, a read-only manifest directory and limits on direct CTOLoop submissions. Never regenerate the expected manifest from results. Keep known failures in the denominator. Uncertain outcomes block review of the entire batch. Divide each arm's actual total cost by its successes and mark the cost unavailable when none succeed.

## Verification and reproduction

Start with the [eight pinned revisions and deployment checks](bench/engineering.md). Avoid mixing divergent worktrees and old binaries. Five replay checks on two real KEE revisions improved from 4/5 to 5/5 without regressions. This verifies one defect fix. It cannot establish five real model repairs. The 160 synthetic pairs test only the workflow.

Follow the NOX engineering integration guide to prepare sibling dependencies and binaries. Use Node 22, Python 3.11+, OpenSSL with Ed25519, Rust 1.89+ and Docker with postgres:16-alpine cached. Host smoke tests also require the CTOLoopRust debug binary.

```sh
cargo build --locked --bins
cargo test --locked
(cd ../NOX/integrations/engineering && cargo build --locked && cargo test --workspace --locked)
python3 tests/hosts.py
python3 tests/engineering.py
```

The local PERFITRSI build defaults to 0.15.0. CTOLoopRust pins 0.13.0. These commands build the pinned version separately inside Runner's target directory, preserving installed binaries and host checks. Verify the runtime contract, database migration and rollback separately before enabling 0.15.0.

```sh
set -eo pipefail
pin=$(mktemp -d "$PWD/target/perfit-013.XXXXXXXX")
git -C ../PERFITRSI archive cf5418f89fa2d00e7e61a6c323d5ffcb954cdf2f | tar -xf - -C "$pin"
(cd "$pin" && cargo build --locked --release --bin rsi)
python3 tests/engineering.py --system --rsi-bin "$pin/target/release/rsi"
```

Local verification covers two paths. A mock gateway tests NOX advice, CTOLoopRust review, duplicate requests and redacted receipts. The eight-repository test reuses NOX synthetic failures, inserts Runner manifest checks in the test process and compares native NOX output item by item. It preserves checks for signatures, approvals, canaries, promotion, revocation, rollback and PostgreSQL recovery. Each of two scenarios includes 40 replay and 40 shadow pairs, totaling 160 synthetic pairs. No commercial model, real GitHub service or production approval was used.

[Mock gateway results](bench/commander-recheck.jsonl) under full sync show P50 of 29.48 ms for one candidate and 41.82 ms for four on a single task. Eight concurrent four-candidate tasks achieved 48.93 tasks/s with P95 of 228.77 ms. These execution benchmarks leave real cross-project repair success, cost reductions and end-to-end speedups unmeasured.
