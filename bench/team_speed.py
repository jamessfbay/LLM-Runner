"""Measure durable submission through terminal SSE delivery with distinct bindings."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time

from runner import config_for, native_mock, service


def trial(args, parallel, width, repetition, slots=8):
    with TemporaryDirectory() as tmp, native_mock(args.mock) as (mock, stats):
        root = Path(tmp)
        loop = width == 2
        route = "team" if loop else "mock"
        calls = 7 if loop else width
        config, key = config_for(root, f"http://127.0.0.1:{mock}/{route}")
        profile = root / "team.json"
        profile.write_text(json.dumps({
            "operation": "echo", "max_rounds": 1, "max_calls": width,
            "workers": [{"name": f"agent-{i}", "instructions": "Echo."} for i in range(width)],
            "output_schema": {"type": "object", "required": ["text"]},
            "rules": {"echo": {"op": "prefix", "pointer": "/text", "value": "mock: "}}
        }))
        if loop:
            profile = Path("team.example.json")
            config.write_text(json.dumps(dict(json.loads(config.read_text()), operations=["propose"])))
        headers = {"Authorization": "Bearer " + key.read_text(), "Content-Type": "application/json"}
        with service(args.binary, config, key, slots, args.sync, "wal",
                     ["--team-config", profile, "--team-concurrency", str(parallel)]) as port:
            local = threading.local()

            def job(i):
                if not hasattr(local, "client"):
                    local.client = HTTPConnection("127.0.0.1", port, timeout=15)
                client = local.client
                payload = json.dumps({"id": str(i), "goal": f"runner benchmark {i}"})
                start = time.perf_counter()
                client.request("POST", "/v1/teams", payload, headers)
                result = client.getresponse()
                assert result.status == 202 and not json.loads(result.read())["duplicate"]
                client.request("GET", f"/v1/teams/{i}/events", headers=headers)
                events = client.getresponse()
                body = events.read()
                elapsed = (time.perf_counter() - start) * 1000
                assert events.status == 200 and b"event: succeeded" in body, body
                if loop:
                    assert b'"round":2' in body and b'"best":"operator"' in body
                return elapsed

            with ThreadPoolExecutor(parallel) as threads:
                list(threads.map(job, range(-parallel, 0)))
                start = time.perf_counter()
                times = sorted(threads.map(job, range(args.samples)))
                duration = time.perf_counter() - start
            assert stats()["calls"] == (args.samples + parallel) * calls
            return {"sync": args.sync, "parallel": parallel, "workers": width, "slots": slots,
                    "calls_per_job": calls, "samples": args.samples, "trial": repetition,
                    "p50_ms": round(times[math.ceil(len(times) * .50) - 1], 3),
                    "p95_ms": round(times[math.ceil(len(times) * .95) - 1], 3),
                    "jobs_s": round(args.samples / duration, 2),
                    "calls_s": round(args.samples * calls / duration, 2)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", default="target/release/llm-runner")
    parser.add_argument("--mock", default="target/release/examples/mock_gateway")
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--sync", choices=["fsync", "full"], default="full")
    parser.add_argument("--compare-slots", action="store_true",
                        help="Alternate one and four backend slots for the same four-candidate job")
    args = parser.parse_args()
    if min(args.repeat, args.samples) < 1:
        parser.error("repeat and samples must be positive")
    for i in range(args.repeat):
        if args.compare_slots:
            for slots in ((1, 4) if i % 2 == 0 else (4, 1)):
                print(json.dumps(trial(args, 1, 4, i + 1, slots)), flush=True)
        else:
            for parallel, width in [(1, 1), (1, 4), (8, 4), (1, 2)]:
                print(json.dumps(trial(args, parallel, width, i + 1)), flush=True)
