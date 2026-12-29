# Local round-trip benchmark

For Docker evaluation timings see the [Harbor comparison](harbor.md).

Measured on macOS on December 29, 2026, with release builds and a Python
standard-library client. Each trial sent 100 distinct short messages serially.
The client checked every response against `mock: <input>`. Warm-up, receipt
replay and concurrent requests are excluded from the table. No model, tool
or external business service was invoked.

| Execution path | P50 (ms) | P95 (ms) | Turns/s |
| --- | ---: | ---: | ---: |
| Orca self-hosted mock, second warm trial | 504.2489 | 521.5128 | 1.89 |
| Original CLI, files/full, paired with next row | 31.6058 | 37.8322 | 31.54 |
| Runner service, files/full (default) | 27.6310 | 32.8723 | 35.73 |
| Original CLI, files/full, paired with next row | 34.0583 | 43.1450 | 29.02 |
| Runner service, WAL/full | 12.8799 | 17.5618 | 74.59 |
| Runner service, WAL/fsync, median of three trials per column | 0.4613 | 0.6291 | 2096.07 |

For the closest before-and-after comparison, use the same gateway and sync
level. The WAL/full service reduced median latency by a factor of 2.64 versus
its paired original CLI. Relative to the Orca mock path, the P50 ratios are
39.15 for WAL/full and 1093.10 for WAL/fsync. The latter P95 ratio is 828.98.
These ratios do not measure equivalent durability, hosted agent features or
model inference speed.

## Measurement boundaries

- [Orca revision 980c2c6](https://github.com/orca-ae/orca-agent-engine/tree/980c2c68cbf7a2b72b796c4c71f737b36853cb94):
  the official self-hosted setup ran PostgreSQL, RustFS, registry,
  environment-worker and session-runner. The compose project, ports and working
  directory were isolated. Polling was not tuned. The client reused one session
  and SSE connection, timing each user.message until the matching agent.message
  and agent.turn_completed arrived.
  [PostgreSQL tail polling defaults to 500 ms](https://github.com/orca-ae/orca-agent-engine/blob/980c2c68cbf7a2b72b796c4c71f737b36853cb94/packages/transcript-store/src/postgres-store.ts#L27),
  which affects client-visible latency. This is not a measurement of internal CPU
  time. First warm trial: 503.9174 ms P50 and 514.2336 ms P95. In the second trial
  the first message preceded the SSE handshake. Session creation through first
  completion took about 1596 ms and was excluded.
- Runner: the timer starts before the client submits a request and stops after
  it validates the returned receipt. The service calls a separate Rust HTTP
  echo process over a reused connection. It checks request bindings and output,
  and persists receipts. It does not host session history, distributed
  scheduling or an SSE transcript. Each trial checks actual gateway calls and
  fails on duplicate execution, incorrect output or unexpected replay.
  Percentiles use nearest rank. Eight-way concurrency and replay are printed
  separately, not compared to the single Orca session.
- [macOS F_FULLFSYNC](https://developer.apple.com/library/archive/documentation/System/Conceptual/ManPages_iPhoneOS/man2/fcntl.2.html)
  requests a drive-cache flush in addition to fsync. Files/full groups only
  requests in the same state directory that have already completed their own
  fsync. It waits for the drive barrier before proceeding. WAL/full enables
  SQLite fullfsync. The explicit fsync mode omits that extra barrier. Physical
  power loss was not tested. Do not silently change production durability to
  hit a benchmark target.

## Variability

The following three consecutive trials used the Rust mock and WAL/fsync:

| Trial | P50 (ms) | P95 (ms) | Turns/s |
| --- | ---: | ---: | ---: |
| 1 | 0.4741 | 0.6291 | 2096.07 |
| 2 | 0.4613 | 0.6600 | 2062.28 |
| 3 | 0.4534 | 0.6263 | 2107.42 |

An earlier 100-request trial measured 1.0462 ms P50. A separate 2,000-request
trial measured 0.3080 ms P50. With the Python echo server, 100 requests measured
0.5126 ms P50. The 1,000x threshold is sensitive to load, gateway implementation
and measurement window. It is not a performance guarantee.

## Reproduction

From the repository root, run the following. Without `--baseline` the script
benchmarks the current CLI, not the historical binary. Supply
`--baseline /absolute/path/to/old/llm-runner` to compare an archived build.
Omit `--native-mock` to use the Python gateway. Each trial creates a new
temporary state directory.

```sh
cargo build --release --locked --bin llm-runner --example mock_gateway
python3 bench/runner.py --native-mock target/release/examples/mock_gateway
python3 bench/runner.py --store wal --native-mock target/release/examples/mock_gateway
python3 bench/runner.py --store wal --sync fsync --repeat 3 --native-mock target/release/examples/mock_gateway
```

Only run this next command against a dedicated, running Orca self-hosted test
stack. The client reads test credentials from the environment file, connects
only to 127.0.0.1, creates a temporary mock agent and session, and requests
their deletion on exit. The default port is 8080; this run used 28080.

```sh
python3 bench/orca.py --env-file /path/to/orca/services/dev/run/self-hosted.env --port 28080 --samples 100
```
