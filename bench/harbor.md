# Harbor and LLM-Runner on a local echo task

Measured December 29, 2026 on an Apple M1 Pro (10 cores, 16 GiB)
running macOS 27.2.1. The host used CPython 3.13.2 with Harbor 0.32.0,
a Rust 1.91.1 release build, Docker Desktop engine 24.0.5 and Compose
2.20.2. The cached arm64 image was `debian:bookworm-slim`, local image ID
`sha256:28fe65558df3e10c89e7d685cb86544cdc138f242d12100c5b0981f92aae0853`.

## End-to-end job time

The primary comparison gives Harbor a fast-exiting container. Each entry
is the median of three fresh CLI jobs. Ratios divide the two medians.
Throughput divides the trial count by the median job duration.

| Trials | Concurrency | Harbor (s) | Runner (s) | Harbor / Runner | Harbor trials/s | Runner trials/s |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 3.795 | 0.463 | 8.19× | 0.264 | 2.159 |
| 4 | 1 | 12.489 | 1.808 | 6.91× | 0.320 | 2.213 |
| 4 | 4 | 5.413 | 1.157 | 4.68× | 0.739 | 3.456 |

The timed interval starts just before spawning each CLI and ends after
exit and output capture. Each trial sends the same prompt to the same
loopback Rust mock, writes the returned JSON and checks it with the same
shell script. Both use one container per trial, one CPU, 256 MiB and no
container network. The harness checks the backend call count and every
score. The engine order alternates between rounds. No model, tokens,
image downloads, cached replies or installation costs enter this comparison.

Harbor uses its built-in Docker environment and shared verifier. The custom
external agent makes the HTTP call and uploads the output to the running
container. Runner uses its HTTP backend and default files/full receipts.
It validates the schema and starts a read-only grading container with the
output and test mounted. These are different implementations of a read-only
workflow. Runner does not provide Harbor's general agent workspace here.
The measured ratios include CLI startup, sandbox orchestration, artifact
handling and shutdown. They cannot isolate language speed. Three rounds
give a small local sample and do not establish tail latency.

## Where the time goes

For one trial, Harbor spent a median 1.256 s preparing the environment,
0.106 s executing the external agent and 0.662 s in the verifier. Runner
recorded 0.026 s in execution and receipt storage and 0.337 s in grading.
These phase boundaries differ. CLI initialization and other bookkeeping
are included only in the wall-clock figures above.

With Harbor's default keepalive command, a separate three-round check
took 14.507 s for Harbor and 0.497 s for Runner per job. Harbor recorded
10.294 s between verifier completion and trial completion. Setting
`init: true` and running `sleep infinity` directly in the task Compose file
reduced that interval to 0.254 s. This is why the table uses the adjusted
configuration. The Harbor package itself was unchanged.

## Runner-only schema checks

The native comparison replaces the container and shell with a JSON Schema
constant check on the returned object. These rows are separate from the
Docker comparison. For 100 attempts at concurrency 4, fresh evaluation took
1.708 s (58.55 trials/s). Runner's own execution timer reported 63.78 ms P50
and 102.77 ms P95, using the median of three per-job percentiles. Each
fresh run made 100 backend calls. Full replay took 22.47 ms per 100 attempts,
and offline regrading took 20.24 ms. Both made zero new backend calls.

## Reproduce

Use a local Docker daemon with the cached image, a Python 3.13 virtual
environment and three new directories. The first two commands after
installation run the paired Docker trials and the default keepalive check.
The final command runs only the Rust CLI with schema checks.

```sh
cargo build --release --locked --bin llm-runner --example mock_gateway
work=$(mktemp -d)
python3.13 -m venv "$work/env"
"$work/env/bin/python" -m pip install harbor==0.32.0
"$work/env/bin/python" bench/harbor_compare.py --root "$work/paired"
"$work/env/bin/python" bench/harbor_compare.py --root "$work/keepalive" --default-keepalive
"$work/env/bin/python" bench/harbor_compare.py --root "$work/native" --native
```

Each directory contains a `data.jsonl` plus generated task files and job
outputs. The [recorded rows](harbor-results.jsonl) combine these three
runs in command order. The [driver](harbor_compare.py) uses the
[external agent](echo_agent.py) only with Harbor.
