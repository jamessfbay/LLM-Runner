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
