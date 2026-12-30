# Reproducible engineering trials

The [stack lock](engineering.lock.json) pins eight Git commits. The Runner entry
is the code commit, not the later documentation and lock commit that refers to
it. The compatible PERFITRSI runtime is 0.13.0. Do not replace an existing
0.15.0 database or bypass CTOLoopRust's version check.

## Isolated checkout and test

Use full, trusted sibling clones with the names in the lock. Fetch missing
commits before starting. The script uses local Git clones and never changes
the source branches. Choose a new directory; do not use production state.
Use Node 24, Python 3.11+, Rust 1.91.1 and 1.98.0 via rustup, OpenSSL with
Ed25519, Docker and a local postgres:16-alpine image. Run from LLM-Runner:

```sh
work=$(mktemp -d)
stack="$work/stack"
python3 bench/engineering_stack.py "$stack" --checkout
npm ci --prefix "$stack/NOX" --ignore-scripts --no-audit --no-fund
python3 -m venv "$stack/LLM-CLAW/.venv"
"$stack/LLM-CLAW/.venv/bin/python" -m pip install pydantic==2.13.4 -e "$stack/LLM-CLAW"
python3 bench/engineering_stack.py "$stack" --build --record "$work/inventory.json"
python3 bench/engineering_stack.py "$stack" --test "$work/inventory.json"
```

The script rejects incorrect HEADs and dirty tracked or non-ignored files.
The inventory contains the lock, the Node lockfile and executable hashes.
The CLAW hash covers its launcher, not every Python dependency. This is a
local integrity check, not a production attestation or a bit-reproducible
build. Store inventories outside writable agent directories. For recovery,
restore the exact executable set with its recorded inventory or rebuild into a
new stack, independently review a new inventory and rerun both suites. Do not
overwrite an existing inventory. Restore trusted databases and execution
receipts together before resuming; reconcile unknown dispatches first.

## Evidence flow

1. CTOLoopRust owns issue selection, worktrees, implementation and PR delivery.
   Its read-only Runner integration records the binding, persisted receipt and
   structured output hashes, request ID and usage. Runner only proposes.
2. Before a trial, a trusted operator freezes the complete case set including
   task, model, checkout, validator and budget. Each case needs both arms.
   Preserve the raw bytes and SHA-256 outside evaluator and agent workspaces.
3. Use `llm-runner --config CONFIG evidence < request.json` to revalidate a
   private receipt. Use `--store wal` before evidence for SQLite. Require
   verify_schema in the deployment. Never send the raw request to shared storage.
4. `runner-pairs --manifest cohort.json --expect-sha256 DIGEST --nox-bin NOX_BIN
   --nox-config CONFIG < batch.json` checks coverage before NOX prepare. The
   output is unsigned. See [the contract test](../tests/engineering.py).
5. NOX stage checks the frozen cohort again, the signed panel and a separately
   signed CI sidecar against the active experiment. Provision the two public keys
   and read-only cohort directory as described in the pinned NOX checkout's
   integrations/engineering/OPERATIONS.md. Do not grant direct host staging,
   reviewer credentials or signing keys to an agent. Production key custody,
   timestamping, independent CI reruns and billing reconciliation are external.
6. PERFITRSI and CTOLoopRust retain approval, canary, promotion and rollback.
   Only confirmed promotion can publish experience. Reauthorize through NOX
   recall before reuse; never treat a prior read as a perpetual grant.

## Results and limits

Run `python3 bench/kee_repair.py` against a sibling LLM-KEE clone with both
revisions and cached Rust dependencies. The test uses separate build trees and
the same frozen validator for both. One historical bug was reproduced: a failed
MAPE execution appeared successful on the knowledge path. The old revision
passed 4/5 transport tests, the patch passed 5/5. One gain, zero regressions.
The test file was pinned from the candidate commit, not independently authored
by a production CI service. The report is explicitly ineligible for release.
No autonomous repair rate, human intervention rate or actual cost can be
inferred. The cross-repo system test separately uses **160 synthetic pairs**
(40 each for replay and shadow, in two scenarios). It exercises rejection,
recovery, promotion, revocation and rollback, not commercial model quality.

Full-sync local mock gateway, 100 jobs per configuration per trial:
`python3 bench/team_speed.py --sync full --repeat 3 --samples 100`.

| Metric | Prior run | Trial 1 | Trial 2 | Trial 3 | Median |
| --- | ---: | ---: | ---: | ---: | ---: |
| One candidate P50 ms | 29.481 | 31.622 | 31.026 | 33.116 | 31.622 |
| Four candidates P50 ms | 41.822 | 39.931 | 43.506 | 42.680 | 42.680 |
| Eight parallel jobs, four candidates, jobs/s | 48.93 | 46.95 | 50.11 | 52.48 | 50.11 |
| Same concurrency P95 ms | 228.773 | 231.271 | 210.942 | 184.049 | 210.942 |

The prior data is a [single trial](commander-recheck.jsonl). This benchmark
does not traverse the remote pool. The 10 ms full-sync target remains open.
Remote workers are still operator-listed. Once a compatible worker responds,
the dispatcher gives other probes 20 ms to report capacity, then cancels only
outstanding probes. It never redispatches an uncertain execution. This is not
dynamic infrastructure provisioning or a distributed takeover protocol.
