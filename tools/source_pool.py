"""Development-only resident source_rank pool; no configurable executable."""
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextlib import ExitStack
import json
import os
from pathlib import Path, PurePosixPath
from queue import Empty, SimpleQueue
import subprocess
import sys


KG_BINARY = Path(__file__).resolve().parents[2] / "LLM-KG/target/release/examples/source_rank"
ARMS = ("semantic", "graph")
TIMEOUT_SECONDS = 90
MAX_REPLY_BYTES = 1024 * 1024
MAX_INPUT_BYTES = 16 * 1024 * 1024
DOC_FIELDS = {"path", "package", "symbols", "calls", "imports", "terms"}


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON field")
    return result


def check_binary():
    if KG_BINARY.resolve(strict=True) != KG_BINARY:
        raise ValueError("source_rank path must not contain symlinks")
    if not KG_BINARY.is_file() or not os.access(KG_BINARY, os.X_OK):
        raise ValueError("expected executable source_rank")
    with KG_BINARY.open("rb") as binary:
        if binary.read(4) not in (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
            raise ValueError("expected native ELF or Mach-O source_rank")


def identifier(value):
    return isinstance(value, str) and value.isidentifier()


def validate_request(row):
    if (not isinstance(row, dict) or row.keys() != {"question", "docs"}
            or not isinstance(row["question"], str) or not row["question"].strip()
            or "\0" in row["question"] or not isinstance(row["docs"], list)):
        raise ValueError("expected a nonempty question and document list")
    seen = set()
    for doc in row["docs"]:
        if not isinstance(doc, dict) or doc.keys() != DOC_FIELDS:
            raise ValueError("unexpected document fields")
        path = doc["path"]
        if (not isinstance(path, str) or not path.endswith(".go")
                or "\0" in path or "\\" in path or PurePosixPath(path).is_absolute()
                or any(part in ("", ".", "..") for part in path.split("/"))
                or path in seen):
            raise ValueError("expected unique relative .go paths")
        seen.add(path)
        if not identifier(doc["package"]):
            raise ValueError("expected package identifier")
        for field in ("symbols", "calls", "imports", "terms"):
            values = doc[field]
            if (not isinstance(values, list)
                    or any(not isinstance(v, str) or not v.strip() or "\0" in v for v in values)):
                raise ValueError(f"expected {field} strings")
        if any(not identifier(v) for v in doc["symbols"]):
            raise ValueError("expected plain symbol identifiers")
        if any(len(v.split(".")) > 2 or not all(identifier(p) for p in v.split("."))
               for v in doc["calls"]):
            raise ValueError("expected function or package.function calls")


def validate_result(line, row):
    if len(line) > MAX_REPLY_BYTES or not line.endswith(b"\n"):
        raise ValueError("missing, oversized or incomplete source_rank reply")
    result = json.loads(line.decode("utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(result, dict) or result.keys() != set(ARMS):
        raise ValueError("unexpected source_rank arms")
    allowed = {doc["path"] for doc in row["docs"]}
    count = min(5, len(allowed))
    for arm in ARMS:
        paths = result[arm]
        if (not isinstance(paths, list) or len(paths) != count
                or any(not isinstance(p, str) or p not in allowed for p in paths)
                or len(set(paths)) != count):
            raise ValueError(f"invalid {arm} ranking")
    return {arm: result[arm] for arm in ARMS}


def serve(child, jobs, results):
    # One outstanding request per process: the protocol has no request IDs.
    while True:
        try:
            index, row = jobs.get_nowait()
        except Empty:
            break
        line = json.dumps(row, ensure_ascii=True, separators=(",", ":"))
        child.stdin.write((line + "\n").encode("utf-8"))
        child.stdin.flush()
        results[index] = validate_result(child.stdout.readline(MAX_REPLY_BYTES + 1), row)
    child.stdin.close()
    if child.stdout.read(1):
        raise ValueError("extra source_rank output")
    if child.wait() != 0:
        raise ValueError("source_rank exited unsuccessfully")


def run_batch(packet):
    if os.getenv("NODE_ENV", "").strip().lower() == "production" or os.getenv("NOX_DEPLOY_LEARNING") == "1":
        raise ValueError("development only")
    if (not isinstance(packet, dict) or packet.keys() != {"workers", "requests"}
            or type(packet["workers"]) is not int or not 1 <= packet["workers"] <= 4
            or not isinstance(packet["requests"], list) or len(packet["requests"]) > 16):
        raise ValueError("expected 1 to 4 workers and at most 16 requests")
    rows = packet["requests"]
    jobs = SimpleQueue()
    for index, row in enumerate(rows):
        validate_request(row)
        jobs.put((index, row))
    if not rows:
        return {"results": []}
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
                raise TimeoutError("source_rank batch timed out")
        finally:
            # Kill before joining threads, unblocking pending pipe reads/writes.
            for child in children:
                if child.poll() is None:
                    child.kill()
    return {"results": results}


def main():
    if len(sys.argv) != 1:
        sys.exit("usage: python3 -I tools/source_pool.py")
    try:
        data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(data) > MAX_INPUT_BYTES:
            raise ValueError("batch input too large")
        packet = json.loads(data.decode("utf-8"), object_pairs_hook=unique_fields)
        print(json.dumps(run_batch(packet), separators=(",", ":")))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"source_pool: {error}")


if __name__ == "__main__":
    main()
