"""Development-only NDJSON bridge to the local LLM-KG transfer ranker."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


KG_BINARY = Path(__file__).resolve().parents[2] / "LLM-KG/target/release/examples/transfer_rank"
ARMS = ("lexical", "structure", "hybrid", "coverage")
MAX_WORKERS = 4
TIMEOUT_SECONDS = 90


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON field")
    return obj


def check_binary():
    if KG_BINARY.resolve(strict=True) != KG_BINARY:
        raise ValueError("transfer_rank path must not contain symlinks")
    if not KG_BINARY.is_file() or not os.access(KG_BINARY, os.X_OK):
        raise ValueError("expected executable transfer_rank")
    with KG_BINARY.open("rb") as binary:
        if binary.read(4) not in (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
            raise ValueError("expected native ELF or Mach-O transfer_rank")


def invoke(payload):
    return subprocess.run(
        [KG_BINARY], input=payload, stdout=subprocess.PIPE, check=True,
        timeout=TIMEOUT_SECONDS,
        env={"PATH": os.defpath, "LANG": "C", "RAYON_NUM_THREADS": "1"},
    ).stdout


def valid_ids(ids, allowed, limit):
    return (isinstance(ids, list) and len(ids) <= limit
            and all(isinstance(item, str) and item in allowed for item in ids)
            and len(set(ids)) == len(ids))


def validate_request(row):
    if (not isinstance(row, dict) or row.keys() != {"question", "passages", "prefix", "limit"}
            or not isinstance(row["question"], str) or not isinstance(row["passages"], list)
            or type(row["limit"]) is not int or row["limit"] < 0):
        raise ValueError("invalid transfer request")
    allowed = set()
    for passage in row["passages"]:
        if (not isinstance(passage, dict) or passage.keys() != {"id", "text"}
                or not isinstance(passage["text"], str) or not isinstance(passage["id"], str)
                or not passage["id"] or passage["id"] in allowed):
            raise ValueError("invalid passage or duplicate passage ID")
        allowed.add(passage["id"])
    if not valid_ids(row["prefix"], allowed, row["limit"]):
        raise ValueError("invalid prefix")
    return allowed


def validate_result(line, row, allowed):
    result = json.loads(line.decode("utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(result, dict) or result.keys() != set(ARMS):
        raise ValueError("unexpected transfer arms")
    prefix = row["prefix"]
    for arm in ARMS:
        ids = result[arm]
        if not valid_ids(ids, allowed, row["limit"]) or ids[:len(prefix)] != prefix:
            raise ValueError(f"invalid {arm} ranking")
    return {arm: result[arm] for arm in ARMS}


def run_batch(packet):
    if os.getenv("NODE_ENV") == "production" or os.getenv("NOX_DEPLOY_LEARNING") == "1":
        raise ValueError("development only")
    if (not isinstance(packet, dict) or packet.keys() != {"requests"}
            or not isinstance(packet["requests"], list)):
        raise ValueError("expected a requests array")
    requests = packet["requests"]
    allowed = [validate_request(row) for row in requests]
    digest = hashlib.sha256(canonical(requests)).hexdigest()
    size = len(requests)
    workers = min(MAX_WORKERS, size)

    def shard(index):
        start, stop = index * size // workers, (index + 1) * size // workers
        payload = b"".join(canonical(requests[i]) + b"\n" for i in range(start, stop))
        lines = invoke(payload).splitlines()
        if len(lines) != stop - start:
            raise ValueError("transfer_rank shard result count mismatch")
        return [validate_result(line, requests[i], allowed[i])
                for i, line in enumerate(lines, start)]

    results = []
    if workers:
        check_binary()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for part in pool.map(shard, range(workers)):
                results.extend(part)
    return {"results": results, "request_hash": digest, "workers": workers}


def main():
    if len(sys.argv) != 1:
        sys.exit("usage: python3 -I tools/transfer_runner.py")
    try:
        packet = json.load(sys.stdin, object_pairs_hook=unique_fields)
        print(json.dumps(run_batch(packet), separators=(",", ":"), allow_nan=False))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"transfer_runner: {error}")


if __name__ == "__main__":
    main()
