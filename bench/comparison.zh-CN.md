# Alma, Orca and LLM-Runner compared

2026-12-29 · LLM-Runner [ed42bd6](https://github.com/jamessfbay/LLM-Runner/commit/ed42bd6238cab577d9ea345c9eef9eeaf00e5627)

LLM-Runner supports a person or AI submitting goals repeatedly, selecting among candidates and revising them automatically after review. Consider Alma Legion for teams editing separate directories and integrating code. Consider Orca for centralized control of sessions, tool permissions and credentials across machines.

These measurements cover the release above. The later [Commander mode](../COMMANDER.md) adds task dependencies, container build checks, history-based selection and capacity-aware dispatch to a fixed worker pool. The figures exclude these optional stages.

## Features

Alma refers to alma.now and Orca to Orca Agent Engine. The comparison uses their public documentation. Features may vary by version, deployment and model backend. The LLM-Runner description follows its code and integration tests.

| Need | Alma | Orca | LLM-Runner |
| --- | --- | --- | --- |
| Headless operation | The [Linux server](https://alma.now/docs/guide/server) supports terminals, scheduled jobs and MCP | The [self-hosted service](https://github.com/orca-ae/orca-agent-engine) provides an API, SDK and CLI | Local Rust service with CLI, HTTP and MCP over stdio. Listens on loopback only |
| One team lead | [Legion](https://alma.now/docs/features/legion) supports handoffs, parallel partitions, races and stepwise checks | The [session runner](https://github.com/orca-ae/orca-agent-engine/blob/main/docs/managed-agents/services/session-runner.md) supports coordinator delegation, concurrency caps and subtask events | Optional planning, 1–32 complete parallel candidates per round, model or gateway per member |
| Acceptance and iteration | Reviewers can return work and run acceptance commands. Initial plan requires confirmation | Session events, tool confirmations and caller policies | Schema and rule ranking with reviewer veto. Failures and feedback carry forward. Optional separate token for final approval |
| Execution and isolation | Legion members can agree on separate worktrees | [Sandboxes and remote environments](https://github.com/orca-ae/orca-agent-engine/blob/main/docs/managed-agents/architecture.md) with gateway-managed credentials | Read-only by default under the contract. Optional temporary unprivileged Docker workspace without external networking. Only structured results persist. No automatic merge |
| State and memory | [Semantic retrieval](https://alma.now/docs/features/) and [scheduled jobs](https://alma.now/docs/features/scheduled-tasks) | Session event streams, persistent files and memory resources | SQLite queue, round checkpoints, resumable SSE and an explicit reference to one successful task |
| Budget and approval | Team budgets, time limits and pauses on overspend | [Policies and billing](https://github.com/orca-ae/orca-agent-engine/blob/main/docs/managed-agents/guardrails.md) for sessions, subagents or users depending on backend | Per-task rounds, calls, flat-rate estimates and token reservations. The gateway enforces hard token limits. Final approval does not intercept tool calls |
| Multiple machines | Server deployment available. Headless Legion coverage unverified | Environment workers connect to the registry and run sessions | One scheduler with static remote HTTPS backends. No dynamic worker registration, leases or failover yet |

[Operations guide](../TEAM.md) · [Iteration workflow](../src/team/workflow.rs) · [Recovery, approval and isolation tests](../tests/team.py)

## Performance

### External reference

Both used local mock calls on the same Apple M1 Pro. Orca figures come from the existing default configuration record. LLM-Runner was retested before release. Both clients observed SSE completion events, with different session lifecycles, storage and event transport.

| Path | P50 | P95 | Completions/s |
| --- | ---: | ---: | ---: |
| Alma | Unmeasured | Unmeasured | Unmeasured |
| [Orca 980c2c6](README.md#measurement-boundaries), warm session, 100 rounds | 504.25 ms | 521.51 ms | 1.89 |
| [LLM-Runner](team-recheck.jsonl), 100 new single-candidate tasks | 31.31 ms | 40.02 ms | 31.10 |

Orca's [default PostgreSQL event polling interval of 500 ms](https://github.com/orca-ae/orca-agent-engine/blob/980c2c68cbf7a2b72b796c4c71f737b36853cb94/packages/transcript-store/src/postgres-store.ts#L27) directly affects when the client sees results. These figures cannot establish language efficiency, differences after tuning or real inference speed. This machine has no comparable Alma benchmark.

### LLM-Runner retest

Each row covers 100 separate tasks in release mode with WAL/full and 8 shared slots. Timing starts at submission and includes queuing, receipts, scoring, event transport and SSE completion. Parentheses show the [median of three earlier 100-task runs](team-speed.md) for comparison.

| Workload | P50 (ms) | P95 (ms) | Tasks/s |
| --- | ---: | ---: | ---: |
| Single candidate | 31.31 (33.01) | 40.02 (39.92) | 31.10 (30.05) |
| Four candidates | 41.37 (43.67) | 50.80 (56.15) | 23.59 (22.30) |
| Four candidates, 8 concurrent tasks | 159.28 (166.59) | 208.25 (223.00) | 48.93 (47.96) |
| One plan, two rounds with two candidates and a review each, 7 calls | 104.15 (106.26) | 131.41 (121.28) | 9.37 (9.31) |

Going from one to 8 concurrent four-candidate tasks increased throughput by a factor of 2.07 and P95 by a factor of 4.10. Limit concurrency for interactive tasks. For batches, increase it within the tail latency budget.

### Controlled comparison of serial and parallel execution

Only `--max-in-flight` varied. Each run used one outstanding task, four candidates, the same mock gateway, WAL/full and identical scoring. The two configurations alternated order over 3 rounds of 100 tasks each. Results are column medians. Every task completed all four calls.

| Backend slots | P50 | P95 | Tasks/s |
| --- | ---: | ---: | ---: |
| 1, serial | 70.00 ms | 83.01 ms | 13.96 |
| 4, parallel | 42.64 ms | 51.60 ms | 23.16 |

Parallel execution reduced P50 by 39.1% and P95 by 37.8% while increasing throughput by 65.9%. Favor parallel candidates when gateway quotas permit. Measure rate limits, cost, output quality and first-pass success separately with real models. See [all six runs](team-slots.jsonl).

### Separate evaluation benchmarks

The [version comparison](eval-speed.md) ran 64 fresh evaluations at concurrency 8. CLI time fell from 881.23 ms to 237.64 ms. Persistent HTTP took 221.60 ms. The 8 Docker script tests showed no speedup, taking 2.670 s on the old CLI and 2.716 s with the new container pool.

An [earlier Harbor 0.32.0 comparison](harbor.md) used identical echo tasks and scripts. Four concurrent Docker scoring jobs took 5.413 s on Harbor and 1.157 s on the then-current Runner. These whole-batch CLI timings are separate from per-task SSE latency.

## Reproduce the Runner measurements

Run from the repository root with loopback networking. No model key is required.

```sh
cargo build --release --locked --bins --example mock_gateway
python3 bench/team_speed.py --samples 100 --repeat 1
python3 bench/team_speed.py --compare-slots --samples 100 --repeat 3
```

The [retest data](team-recheck.jsonl) predates the comparison flag and uses the default 8 slots. The updated script also reports `slots`. See the [test code](team_speed.py) and [full three-round report](team-speed.md).

## 7. Optimization priorities

Reuse CTOLoopRust's queue, worktrees and delivery workflow. P0 aligns host and PERFITRSI versions, freezes real tasks and independent acceptance criteria, and tracks regressions and cost per successful repair. P1 adds revocable experience references and budget-aware worker dispatch. P2 targets scheduling and SSE latency under identical durability settings.

[Responsibilities, acceptance criteria and reproduction across eight projects](../ECOSYSTEM.zh-CN.md)

[Three full-sync runs](engineering.md) yielded median P50s of 31.622 ms for one candidate and 42.680 ms for four. At concurrency eight, four candidates achieved 50.11 tasks/s with a median P95 of 210.942 ms. The local mock used no remote pool, so the variation cannot be attributed to new scheduling logic.
