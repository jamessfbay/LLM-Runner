"""Paired CLI measurements. Use a venv with harbor==0.32.0 and a cached Debian image."""
import argparse
from datetime import datetime
from importlib.metadata import version
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from runner import native_mock

BENCH = Path(__file__).resolve().parent
BIN = BENCH.parent / "target/release"
IMAGE = "debian:bookworm-slim"
PROMPT = "Review this plan."
SCHEMA = (BENCH / "quality/mock/echo/schema.json").read_text()


def setup(root, port, default_keepalive):
    for side in ["runner", "harbor"]:
        task = root / side / "echo"
        (task / "tests").mkdir(parents=True)
        (task / "instruction.md").write_text(PROMPT)
        (task / "tests/test.sh").write_text(
            "#!/bin/sh\nset -eu\n"
            """if grep -Fxq '{"text":"mock: Review this plan."}' /app/output.json; then
  echo 1 > /logs/verifier/reward.txt
else
  echo 0 > /logs/verifier/reward.txt
fi
""")
    r = root / "runner/echo"
    (r / "schema.json").write_text(SCHEMA)
    shutil.copyfile(BENCH / "quality/mock/echo/task.toml", r / "task.toml")
    h = root / "harbor/echo"
    (h / "environment").mkdir()
    (h / "environment/docker-compose.yaml").write_text("""services:
  main:
    network_mode: none
    working_dir: /app
    pull_policy: never
""" + ("" if default_keepalive else """    init: true
    command: ["sleep", "infinity"]
"""))
    (h / "task.toml").write_text(f"""schema_version = "1.4"
[agent]
timeout_sec = 60
[environment]
docker_image = "{IMAGE}"
workdir = "/app"
cpus = 1
memory_mb = 256
[verifier]
environment_mode = "shared"
timeout_sec = 30
""")
    config = dict(scope=["local"], agent="mock", model="mock-1", revision="1",
                  operations=["propose"], timeout_seconds=60, state=str(root / "state"),
                  backend=dict(type="http", endpoint=f"http://127.0.0.1:{port}/mock"))
    (root / "config.json").write_text(json.dumps(config))


def native_runs(root, env, stats, rounds):
    """Time Runner's own schema path. No Docker, so keep these out of the ratios."""
    checks = {"echo": {"const": {"text": "mock: " + PROMPT}}}
    tests = root / "runner/echo/tests"
    (tests / "test.sh").unlink()
    (tests / "checks.json").write_text(json.dumps(checks))
    for n, concurrency in [(1, 1), (4, 1), (4, 4), (100, 4)]:
        for i in range(rounds):
            name = f"native-{n}-{concurrency}-{i}"
            for mode in ["eval", "replay", "regrade"]:
                args = [str(BIN / "llm-runner"), "--config", str(root / "config.json"),
                        "--max-in-flight", str(concurrency), "regrade" if mode == "regrade" else "eval",
                        "--dataset", str(root / "runner"), "--job", name, "--attempts", str(n)]
                before = stats()["calls"]
                start = time.perf_counter()
                raw = subprocess.check_output(args, env=env, cwd=root, timeout=60)
                elapsed = time.perf_counter() - start
                calls = stats()["calls"] - before
                data = json.loads(raw)
                if (data["valid"] != n or data["mean_reward"] != 1
                        or calls != (n if mode == "eval" else 0)
                        or data["replayed"] != (n if mode == "replay" else 0)):
                    raise RuntimeError("invalid native trial")
                yield dict(engine="runner-schema", mode=mode, job=name, n=n,
                           concurrency=concurrency, calls=calls, seconds=elapsed, trials_per_s=n/elapsed,
                           execution_p50_ms=data["fresh_p50_ms"], execution_p95_ms=data["fresh_p95_ms"])


def command(root, engine, name, n, concurrency):
    if engine == "harbor":
        return [str(Path(sys.executable).parent / "harbor"), "run", "-p", str(root / "harbor/echo"),
                "-a", "echo_agent:Echo", "--env", "docker", "--n-samples", str(n),
                "--n-concurrent", str(concurrency), "--job-name", name,
                "--jobs-dir", str(root / "jobs"), "--quiet"]
    return [str(BIN / "llm-runner"), "--config", str(root / "config.json"),
            "--max-in-flight", str(concurrency), "eval", "--dataset", str(root / "runner"),
            "--job", name, "--attempts", str(n), "--verifier-image", IMAGE]


def measure(root, env, stats, engine, name, n, concurrency):
    args = command(root, engine, name, n, concurrency)
    before = stats()["calls"]
    start = time.perf_counter()
    result = subprocess.run(args, env=env, cwd=root, capture_output=True, text=True, timeout=240)
    elapsed = time.perf_counter() - start
    calls = stats()["calls"] - before
    if result.returncode or calls != n:
        raise RuntimeError((result.returncode, calls, result.stdout[-1500:], result.stderr[-1300:]))
    if engine == "harbor":
        trials = [json.loads(p.read_text()) for p in (root / "jobs" / name).glob("*/result.json")]
        if len(trials) != n or any(t["exception_info"] or
                t["verifier_result"]["rewards"]["reward"] != 1 for t in trials):
            raise RuntimeError("invalid Harbor trials")
        at = datetime.fromisoformat
        phases = [dict(
            setup_ms=(at(t["environment_setup"]["finished_at"])-at(t["environment_setup"]["started_at"])).total_seconds()*1000,
            agent_ms=(at(t["agent_execution"]["finished_at"])-at(t["agent_execution"]["started_at"])).total_seconds()*1000,
            verifier_ms=(at(t["verifier"]["finished_at"])-at(t["verifier"]["started_at"])).total_seconds()*1000,
            after_verifier_ms=(at(t["finished_at"])-at(t["verifier"]["finished_at"])).total_seconds()*1000,
        ) for t in trials]
    else:
        data = json.loads(result.stdout)
        if data["valid"] != n or data["mean_reward"] != 1 or data["replayed"]:
            raise RuntimeError("invalid Runner trials")
        phases = [dict(execution_ms=t["execution_ms"], verifier_ms=t["verification_ms"])
                  for t in data["trials"]]
    return dict(engine=engine, job=name, n=n, concurrency=concurrency, calls=calls,
                seconds=elapsed, trials_per_s=n/elapsed, phases=phases)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=3)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--smoke", action="store_true")
    mode.add_argument("--default-keepalive", action="store_true")
    mode.add_argument("--native", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve()
    root.mkdir(mode=0o700)
    if not args.native and version("harbor") != "0.32.0":
        parser.error("expected harbor==0.32.0")
    if args.rounds < 1:
        parser.error("rounds must be positive")
    with native_mock(BIN / "examples/mock_gateway") as (port, stats):
        setup(root, port, args.default_keepalive)
        env = dict(os.environ, HARBOR_TELEMETRY="0", LITELLM_LOCAL_MODEL_COST_MAP="True",
                   PYTHONPATH=str(BENCH), BENCH_PORT=str(port), BENCH_SCHEMA=SCHEMA)
        with (root / "data.jsonl").open("w") as out:
            if args.native:
                for row in native_runs(root, env, stats, args.rounds):
                    print(json.dumps(row), file=out, flush=True)
                return
            cases = [(1, 1)] if args.smoke or args.default_keepalive else [(1, 1), (4, 1), (4, 4)]
            for n, c in cases:
                for i in range(1 if args.smoke else args.rounds):
                    engines = ["harbor", "runner"]
                    if i % 2:
                        engines.reverse()
                    for engine in engines:
                        row = measure(root, env, stats, engine, f"{engine}-{n}-{c}-{i}", n, c)
                        row["default_keepalive"] = args.default_keepalive
                        print(json.dumps(row), file=out, flush=True)
                        print(row["job"], round(row["seconds"], 3), flush=True)


if __name__ == "__main__":
    main()
