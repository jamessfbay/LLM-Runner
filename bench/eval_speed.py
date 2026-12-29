"""Local eval performance regression probe. Use a release binary and native mock."""
import argparse
from http.client import HTTPConnection
import json
from pathlib import Path
from subprocess import check_output
from tempfile import TemporaryDirectory
from time import perf_counter

from runner import config_for, native_mock, service

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "bench/quality"


def measure(call, stats, expected, label, n, trial):
    before = stats()["calls"]
    t0 = perf_counter()
    report = json.loads(call())
    elapsed = perf_counter() - t0
    count = stats()["calls"] - before
    assert count == expected and report["valid"] == n and report["passed"]
    print(json.dumps(dict(case=label, n=n, trial=trial, seconds=elapsed, calls=count,
                          reused=report.get("atif_reused", 0))), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/llm-runner")
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--docker", action="store_true")
    parser.add_argument("--isolate-pool", action="store_true",
                        help="Alternate single-use and pooled grading on the same binary")
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    with TemporaryDirectory() as directory, native_mock(ROOT / "target/release/examples/mock_gateway") as (port, stats):
        cfg, key = config_for(Path(directory).resolve(), f"http://127.0.0.1:{port}/mock")
        cfg.write_text(json.dumps(dict(json.loads(cfg.read_text()), operations=["propose"])))
        base = [args.binary, "--config", cfg, "--store", "wal"]
        if args.isolate_pool:
            for i in range(args.rounds):
                for size in ([0, 1] if i % 2 == 0 else [1, 0]):
                    cmd = [*base, "--max-in-flight", "1", "--sandbox-pool", str(size),
                           "eval", "--dataset", DATA / "docker", "--job", f"docker-{i}-{size}",
                           "--verifier-image", "debian:bookworm-slim", "--attempts", "8"]
                    measure(lambda: check_output(cmd), stats, 8, f"pool-{size}", 8, i)
                cmd = [*base, "--max-in-flight", "1", "eval", "--dataset", DATA / "rules",
                       "--job", f"rules-{i}", "--attempts", "8"]
                measure(lambda: check_output(cmd), stats, 8, "rules", 8, i)
            return
        for i in range(args.rounds):
            for n, capacity, atif in [(1, 1, False), (64, 8, False), (16, 4, True)]:
                job = f"speed-{n}-{i}"
                params = ["--dataset", DATA / "mock", "--attempts", str(n), "--job", job]
                if atif:
                    params.append("--atif")
                prefix = [*base, "--max-in-flight", str(capacity)]
                measure(lambda: check_output([*prefix, "eval", *params]), stats, n, f"cli-{n}", n, i)
                if atif:
                    measure(lambda: check_output([*prefix, "regrade", *params]), stats, 0, "atif-regrade", n, i)
            if args.docker:
                cmd = [*base, "--max-in-flight", "1"]
                if not args.baseline:
                    cmd += ["--sandbox-pool", "1"]
                cmd += ["eval", "--dataset", DATA / "docker", "--job", f"docker-{i}",
                        "--verifier-image", "debian:bookworm-slim", "--attempts", "8"]
                measure(lambda: check_output(cmd), stats, 8, "docker", 8, i)
        if not args.baseline:
            with service(args.binary, cfg, key, 8, store="wal", extra=["--eval-dataset", DATA / "mock"]) as api:
                conn = HTTPConnection("127.0.0.1", api, timeout=30)
                for i in range(args.rounds):
                    for n in (1, 64):
                        def send():
                            conn.request("POST", "/v1/eval", json.dumps(dict(job=f"api-{i}-{n}", attempts=n)),
                                         {"Authorization": "Bearer " + key.read_text()})
                            resp = conn.getresponse()
                            assert resp.status == 200
                            return resp.read()
                        measure(send, stats, n, f"service-{n}", n, i)
                conn.close()


if __name__ == "__main__":
    main()
