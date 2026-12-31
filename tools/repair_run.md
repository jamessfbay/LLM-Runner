# Development Remotion repair

Run `python3 -I tools/repair_run.py` from LLM-Runner with Python 3.11+,
Node 24 first on PATH and `../NOX/node_modules/typescript/bin/tsc` installed.
No arguments. The runner rejects `NODE_ENV=production` and `NOX_DEPLOY_LEARNING=1`.

Stdin: one UTF-8 JSON object (64 KiB maximum), exactly these fields:

- `source`: verbatim text of `../PERFIT-Bench/data/validate-even-dimensions-with-codec.ts`.
- `source_sha256`: `603db4dcbf410ab3b11affc4c783716ea65865e2d911628aadef556d4705b825`.
- `strategy`: `unchanged`, `scaled_even` or `always_even`. The latter two
  reproduce the proposed and revised edits in `../PERFIT-Bench/repair.mjs`.
  They decrement odd dimensions greater than one after rounding and codec
  checks. Only `always_even` also does so at scale 1.

Stdout: one JSON object with `strategy`, `source_sha256`, `candidate` (TypeScript
text), `candidate_sha256`, `compiled_sha256`, `compiled: true` and `compiler`
(TypeScript version string). Hashes cover raw UTF-8 source or emitted entry
JS bytes. Errors exit nonzero with diagnostics on stderr and no stdout.

The runner uses strict ES2022/CommonJS compilation with local declaration
stubs in a disposable directory, with a 15-second timeout per subprocess.
It never runs the source or emitted JS. Compilation does not test runtime behavior.

Tests: `python3 -I -B -m unittest discover -s tests -p 'test_repair_run.py'`.

## Paired Go repair evidence

Separate from the single-source Remotion compiler, this path rechecks a
precommitted panel using the sibling CTOLoop Go verifier. From LLM-Runner:

```sh
python3 -I -B ../CTOLoopRust-go-release/tools/repair_pair.py --fingerprint
python3 -I -B tools/paired_repair.py "$FROZEN_MANIFEST_SHA256" < panel.json
python3 -B -m unittest discover -s tests -p test_paired_repair.py
```

Before collecting results, freeze the manifest digest outside the panel.
Use SHA-256 of Python `json.dumps(value, sort_keys=True, separators=(",", ":"),
ensure_ascii=True, allow_nan=False).encode("ascii")` for JSON digests.
Do not take the expected digest from the submitting agent.

- Input: `{manifest: {plan, tasks}, pairs}`. Tasks and pairs are arrays of
  1 to 32 unique cases in the same order. Each task has `case`, `package`
  and `controls_sha256` (digest of that case's controls object).
- Plan: `snapshot_sha256`, `scope`, `model`, `verifier_sha256` (fingerprint
  above), `budget`, `baseline_policy_sha256`, `candidate_policy_sha256`.
  Policies must differ. Each pair has `case`, `controls`, `baseline` and
  `candidate`. See CTOLoop's REPAIR_VERIFY.md for arm and test fields,
  and tests/test_paired_repair.py for a complete synthetic panel.
- The CLI bounds stdin and canonical panel size to 8 MiB, each canonical
  verifier request to 2 MiB, and verification to two concurrent processes
  with a 10-second timeout each. Any error rejects the entire panel.
- Output: manifest digest, ordered receipts, wins, losses and ties by test
  pass status. Both authorization flags are always false. No release,
  training or policy change is triggered.

Use a trusted offline collector. This measures recorded outcomes, not
provenance or generalization. It neither starts models nor enforces live
spend; reported usage is checked against the frozen per-arm cap.
