"""Exercise dynamic planning and real Rust tests with a scripted, offline gateway."""
import argparse
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time

from runner import config_for, native_mock, service


def demo(ctl, stats, i):
    job_id = f"rust-sum-{i}"
    job = ["submit", job_id,
           "Implement pub fn total(values: &[i32]) -> i32 in Rust. Sum signed values and handle empty input."]
    start = time.perf_counter()
    admission = json.loads(subprocess.check_output(ctl + job))
    assert not admission["duplicate"]
    events = subprocess.check_output(ctl + ["watch", job_id], text=True, timeout=120)
    elapsed = time.perf_counter() - start
    result = json.loads(subprocess.check_output(ctl + ["status", job_id]))
    assert "code:compile_failed" in events and "code:tests_failed" in events
    assert events.count('"stage":"verified"') == 3
    assert result["status"] == "succeeded" and result["progress"]["round"] == 3
    assert result["progress"]["best"]["check"]["status"] == "passed"
    assert result["progress"]["best"]["member"] == "operator"
    assert result["progress"]["calls"] == 11 and stats()["calls"] == 11 * i
    assert json.loads(subprocess.check_output(ctl + job))["duplicate"]
    assert stats()["calls"] == 11 * i
    return events, result, elapsed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeat", type=int, default=1, help="Emit one JSON measurement per job when greater than 1")
    args = parser.parse_args()
    if args.repeat <= 0:
        parser.error("repeat must be positive")
    with TemporaryDirectory() as tmp, native_mock("target/release/examples/mock_gateway") as (port, stats):
        config, key = config_for(Path(tmp).resolve(), f"http://127.0.0.1:{port}/commander")
        config.write_text(json.dumps(dict(json.loads(config.read_text()), operations=["propose"])))
        with service("target/release/llm-runner", config, key, 4, store="wal",
                     extra=["--team-config", "commander.example.json"]) as addr:
            ctl = ["target/release/teamctl", "--addr", f"127.0.0.1:{addr}", "--auth-file", key]
            for i in range(1, args.repeat + 1):
                events, result, elapsed = demo(ctl, stats, i)
                if args.repeat == 1:
                    print(events)
                    print(json.dumps(result, indent=2))
                else:
                    print(json.dumps(dict(trial=i, seconds=round(elapsed, 4), status=result["status"],
                                          calls=result["progress"]["calls"], rounds=result["progress"]["round"],
                                          checks=events.count('"stage":"verified"'))), flush=True)


if __name__ == "__main__":
    main()
