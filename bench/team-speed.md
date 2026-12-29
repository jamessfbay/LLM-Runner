# Team queue and event delivery

Measured locally on December 29, 2026 on an Apple M1 Pro running macOS.
Each cell is the median of three 100-job release trials. All 2,400 measured
jobs used distinct bindings within their trial. Each new service and local
mock gateway received one extra warmup per client. The client submits a goal
over loopback HTTP, reads the 202 response, opens an SSE stream, and reads to
EOF. A trial fails if the terminal success event is missing or the gateway
call count differs from the expected count. Percentiles use nearest rank.

| Sync | Jobs in flight | Workflow | P50 ms | P95 ms | Jobs/s | Gateway calls/s |
| --- | ---: | --- | ---: | ---: | ---: | ---: |
| full | 1 | One worker | 33.007 | 39.916 | 30.05 | 30.05 |
| full | 1 | Four candidates | 43.669 | 56.153 | 22.30 | 89.21 |
| full | 8 | Four candidates | 166.589 | 223.001 | 47.96 | 191.85 |
| full | 1 | Two rounds, seven calls | 106.256 | 121.278 | 9.31 | 65.16 |
| fsync | 1 | One worker | 1.462 | 5.536 | 543.83 | 543.83 |
| fsync | 1 | Four candidates | 1.600 | 4.536 | 492.72 | 1970.89 |
| fsync | 8 | Four candidates | 5.525 | 12.983 | 1237.60 | 4950.38 |
| fsync | 1 | Two rounds, seven calls | 4.502 | 14.959 | 147.66 | 1033.61 |

For four candidates with full sync, eight concurrent jobs increased throughput
from 22.30 to 47.96 jobs/s while P95 increased from 56.15 to 223.00 ms.
Use a lower job concurrency when interactive latency is more important.
The service limited concurrent backend requests to eight throughout.
Both SQLite stores use WAL and synchronous FULL. The default full mode
requests the additional macOS drive flush. The optional fsync mode omits it.
The scheduler groups already queued writes and signals per-job subscribers
after commit. The SSE reader uses event IDs with no periodic database polling.

The one- and four-worker cases use short synthetic echo outputs with schema
and rule checks. The two-round case uses [the sample profile](../team.example.json)
with one planner, two workers and one reviewer. It rejects both initial
candidates, feeds back the missing check and accepts the operator's correction
in round two. The harness checks for that final candidate. No model inference,
container execution, paid call or human approval occurs in these measurements.

## Comparison boundary

The [previous local Orca result](README.md#measurement-boundaries) was
504.25 ms P50 for a warm single mock turn observed over SSE. The closest
Runner job here took 33.01 ms P50. The historical ratio is about 15.3.
Orca used an existing session, its default transcript polling and a separate
service stack. Runner used a new durable job and an on-demand SSE connection.
These runs differ in semantics, storage and timing. The ratio says nothing
about inference speed, multi-round quality or a tuned Orca deployment.
No matching Alma data is available.

## Reproduce

```sh
cargo build --release --locked --bins --example mock_gateway
python3 bench/team_speed.py
python3 bench/team_speed.py --sync fsync
```

See the [raw trial results](team-speed.jsonl), [harness](team_speed.py)
and [scripted gateway](../examples/mock_gateway.rs).
