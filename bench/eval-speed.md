# Evaluation performance

Measured locally on 2026-12-29 on an Apple M1 Pro using release builds,
SQLite WAL with full synchronization, and the same loopback echo gateway.
The baseline binary was built from `c9d5483`. Both builds ran with the
same task files and backend. Each row is the median wall time of five jobs,
including CLI startup and shutdown or the full HTTP request. These timings
measure local evaluation overhead. They exclude real model inference.

| Work per job | Concurrent trials | Baseline CLI | Updated CLI | Resident HTTP |
| --- | ---: | ---: | ---: | ---: |
| 1 fresh evaluation | 1 | 67.19 ms | 65.90 ms | 35.95 ms |
| 64 fresh evaluations | 8 | 881.23 ms | 237.64 ms | 221.60 ms |
| 16 evaluations with ATIF | 4 | 429.88 ms | 297.01 ms | — |
| Regrade those 16 with ATIF | 4 | 134.81 ms | 20.53 ms | — |
| 8 Docker script evaluations | 1 | 2,669.66 ms | 2,715.51 ms | — |

The CLI batch of 64 completed 3.71 times as fast. The WAL writer groups
queued operations before committing. The single-task CLI changed little.
The HTTP rows exclude starting the daemon, and use the same mock dataset
and the same full sync mode. The CLI baseline ran first, followed by the
updated CLI and the resident service. These ratios reflect aggregate changes.

All fresh runs checked one backend call per trial. Each regrade checked
zero calls. The new version reused all 16 byte-identical transcripts on every
regrade. It still ran all the checks and wrote the job report.

## Container pooling

The Docker row compares old single-use containers against the updated
opt-in pool with one retained container. It was 1.7% slower in this run.
Starting a fresh process for every grade preserves the isolation of the
temporary files. The default remains single-use.

A separate five-round test alternated the order of both settings on the
same updated binary. For eight sequential grades, the median was 2.847 s
with the pool off and 2.614 s with the pool on (8.2% lower).
This small sample depends on Docker startup and host load. The native
field rules took 144.30 ms for eight evaluations. They check the same
mock text but skip arbitrary shell execution. Prefer rules when they cover
the acceptance criteria.

## Reproduction

Run from the updated checkout. Supply the path to a release binary built
from the baseline commit. The Docker checks require a local daemon and
a cached `debian:bookworm-slim` image. Omit `--docker` and the last command
to run just the non-container tests.

```sh
cargo build --release --locked --bin llm-runner --example mock_gateway
python3 bench/eval_speed.py --binary "$BASELINE_BIN" --baseline --docker --rounds 5
python3 bench/eval_speed.py --docker --rounds 5
python3 bench/eval_speed.py --isolate-pool --rounds 5
```

The [recorded samples](eval-speed.jsonl) label the three invocations
`before`, `after` and `pool`, respectively. Raw times are in seconds.
See the [quality workflow](quality/README.md) for deployment options.
