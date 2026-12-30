"""Development-only pool for a single offline batch of path_rank requests."""
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextlib import ExitStack
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import subprocess
import sys


KG_BINARY = Path(__file__).resolve().parents[2] / "LLM-KG/target/release/examples/path_rank"
ARMS = ("lexical", "structure", "hybrid")
TIMEOUT_SECONDS = 90
MAX_REPLY_BYTES = 1024 * 1024


def unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON field")
    return obj


def check_binary():
    if KG_BINARY.resolve(strict=True) != KG_BINARY:
        raise ValueError("path_rank path must not contain symlinks")
    if not KG_BINARY.is_file() or not os.access(KG_BINARY, os.X_OK):
        raise ValueError("expected executable path_rank")
    with KG_BINARY.open("rb") as binary:
        if binary.read(4) not in (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
            raise ValueError("expected native ELF or Mach-O path_rank")


def validate_request(row):
    if (not isinstance(row, dict) or row.keys() != {"question", "files", "limit"}
            or not isinstance(row["question"], str) or not row["question"].strip()
            or type(row["limit"]) is not int or row["limit"] != 5
            or not isinstance(row["files"], list)
            or any(not isinstance(p, str) or not p or "\0" in p for p in row["files"])):
        raise ValueError("expected a question, file paths and limit 5")


def validate_result(line, row):
    if not line.endswith(b"\n"):
        raise ValueError("missing, oversized or incomplete path_rank reply")
    result = json.loads(line.decode("utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(result, dict) or result.keys() != set(ARMS):
        raise ValueError("unexpected path_rank arms")
    allowed = set(row["files"])
    count = min(row["limit"], len(allowed))
    for arm in ARMS:
        paths = result[arm]
        if (not isinstance(paths, list) or len(paths) != count
                or any(not isinstance(p, str) or p not in allowed for p in paths)
                or len(set(paths)) != count):
            raise ValueError(f"invalid {arm} ranking")
    return {arm: result[arm] for arm in ARMS}


def serve(child, jobs, results):
    # One outstanding request per pipe: the protocol has no request IDs.
    while True:
        try:
            index, row = jobs.get_nowait()
        except Empty:
            break
        line = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        child.stdin.write((line + "\n").encode("utf-8"))
        child.stdin.flush()
        results[index] = validate_result(child.stdout.readline(MAX_REPLY_BYTES), row)

    child.stdin.close()
    if child.stdout.read(1):
        raise ValueError("extra path_rank output")
    if child.wait() != 0:
        raise ValueError("path_rank exited unsuccessfully")


def run_batch(packet):
    if os.getenv("NODE_ENV", "").strip().lower() == "production" or os.getenv("NOX_DEPLOY_LEARNING") == "1":
        raise ValueError("development only")
    if (not isinstance(packet, dict) or packet.keys() != {"workers", "requests"}
            or type(packet["workers"]) is not int or not 1 <= packet["workers"] <= 4
            or not isinstance(packet["requests"], list) or len(packet["requests"]) > 32):
        raise ValueError("expected 1 to 4 workers and at most 32 requests")
    rows = packet["requests"]
    if not rows:
        return {"results": []}
    jobs = SimpleQueue()
    for index, row in enumerate(rows):
        validate_request(row)
        jobs.put((index, row))

    check_binary()
    results = [None] * len(rows)
    size = min(packet["workers"], len(rows))
    children = []
    with ExitStack() as processes, ThreadPoolExecutor(max_workers=size) as pool:
        try:
            for _ in range(size):
                children.append(processes.enter_context(subprocess.Popen(
                    [KG_BINARY], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, env={"LANG": "C"},
                )))
            tasks = [pool.submit(serve, child, jobs, results) for child in children]
            done, pending = wait(tasks, timeout=TIMEOUT_SECONDS, return_when=FIRST_EXCEPTION)
            for task in done:
                task.result()
            if pending:
                raise TimeoutError("path_rank batch timed out")
        finally:
            # Unblock pipe reads and writes before joining threads and reaping children.
            for child in children:
                if child.poll() is None:
                    child.kill()
    return {"results": results}


def main():
    if len(sys.argv) != 1:
        sys.exit("usage: python3 -I tools/path_pool.py")
    try:
        packet = json.loads(sys.stdin.buffer.read().decode("utf-8"), object_pairs_hook=unique_fields)
        print(json.dumps(run_batch(packet), separators=(",", ":")))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"path_pool: {error}")


if __name__ == "__main__":
    main()
