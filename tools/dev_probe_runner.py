"""Development-only FinQA evidence bridge. No policy, grading or persistent state."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys


KG_BINARY = (Path(__file__).resolve().parents[2]
             / "LLM-KG/target/release/examples/dev_evidence_batch")
MAX_WORKERS = 4
TIMEOUT_SECONDS = 90


def check_binary(path):
    if Path(os.path.abspath(path)) != KG_BINARY or KG_BINARY.resolve(strict=True) != KG_BINARY:
        raise ValueError("expected the sibling LLM-KG dev_evidence_batch without symlinks")
    if not KG_BINARY.is_file() or not os.access(KG_BINARY, os.X_OK):
        raise ValueError("expected an executable file")
    # Only native Linux and macOS builds, never a script in the example's place.
    with KG_BINARY.open("rb") as binary:
        if binary.read(4) not in (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe",
                                   b"\xca\xfe\xba\xbf"):
            raise ValueError("expected a native ELF or Mach-O binary")


def invoke(payload):
    return subprocess.run(
        [KG_BINARY], input=payload, stdout=subprocess.PIPE, check=True,
        timeout=TIMEOUT_SECONDS,
        env={"PATH": os.defpath, "LANG": "C", "RAYON_NUM_THREADS": "1"},
    ).stdout


def strings(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def valid_request(row):
    return (isinstance(row, dict) and row.keys() == {"question", "pre_text", "post_text", "table"}
            and isinstance(row["question"], str) and strings(row["pre_text"])
            and strings(row["post_text"]) and isinstance(row["table"], list)
            and all(strings(cells) for cells in row["table"]))


def run_batch(requests, worker):
    if not isinstance(requests, list) or not all(map(valid_request, requests)):
        raise ValueError("expected an array of FinQA evidence requests")
    size = len(requests)
    workers = min(MAX_WORKERS, size)
    if not workers:
        return {"observations": [], "workers": 0}

    def shard(index):
        part = requests[index * size // workers:(index + 1) * size // workers]
        payload = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in part)
        lines = worker(payload.encode()).splitlines()
        if len(lines) != len(part):
            raise ValueError("KG shard observation count mismatch")
        rows = [json.loads(line.decode("utf-8")) for line in lines]
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError("expected KG observation objects")
        return rows

    with ThreadPoolExecutor(max_workers=workers) as pool:
        observations = [row for part in pool.map(shard, range(workers)) for row in part]
    return {"observations": observations, "workers": workers}


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: python3 -I tools/dev_probe_runner.py KG_BINARY_PATH")
    try:
        if os.getenv("NODE_ENV") == "production" or os.getenv("NOX_DEPLOY_LEARNING") == "1":
            raise ValueError("development only")
        check_binary(sys.argv[1])
        result = run_batch(json.load(sys.stdin), invoke)
        print(json.dumps(result, separators=(",", ":"), allow_nan=False))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"dev_probe_runner: {error}")


if __name__ == "__main__":
    main()
