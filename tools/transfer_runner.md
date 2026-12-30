# Development transfer runner

For FinQA and SWE retrieval, run `python3 -I tools/transfer_runner.py` from
LLM-Runner (Python 3.11+). Nonempty batches require the native executable at
`../LLM-KG/target/release/examples/transfer_rank`. No arguments or overrides.
The runner rejects `NODE_ENV=production` and `NOX_DEPLOY_LEARNING=1`.

Send one JSON object on stdin:

```json
{"requests":[{"question":"Which file?","passages":[{"id":"01","text":"context"},{"id":"1","text":"file path"}],"prefix":["01"],"limit":2}]}
```

Passage IDs are unique, opaque, nonempty strings per request. Each ranking
must start with the exact prefix and contain only distinct IDs from that
request. The nonnegative integer limit includes the prefix. No labels, scores,
commands or extra fields are accepted.

Stdout is one JSON object with `results` in request order, `request_hash` and
`workers`. Each result has exactly `lexical`, `structure`, `hybrid`, `coverage`
in that order, each an array of IDs. The baseline prefix is input only.
`request_hash` is lowercase SHA-256 of the requests array serialized with
`json.dumps(requests, sort_keys=True, separators=(",", ":"), ensure_ascii=True)`.

The runner sends contiguous NDJSON batches to up to four concurrent local
processes (90 seconds each), expecting one result line per request. An empty
batch uses zero workers. Errors exit nonzero with no partial stdout.

Tests: `python3 -I -B -m unittest discover -s tests -p 'test_transfer_runner.py'`.
