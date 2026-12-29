"""Run the sample profile through a deterministic two-round local exercise."""
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from runner import config_for, native_mock, service

with TemporaryDirectory() as tmp, native_mock("target/release/examples/mock_gateway") as (port, stats):
    config, key = config_for(Path(tmp).resolve(), f"http://127.0.0.1:{port}/team")
    config.write_text(json.dumps(dict(json.loads(config.read_text()), operations=["propose"])))
    with service("target/release/llm-runner", config, key, 4, store="wal",
                 extra=["--team-config", "team.example.json"]) as addr:
        ctl = ["target/release/teamctl", "--addr", f"127.0.0.1:{addr}", "--auth-file", key]
        raw = subprocess.check_output(ctl + ["submit", "demo", "Reduce write latency safely.", "--wait"])
        result = json.loads(raw)
        assert result["status"] == "succeeded" and result["progress"]["round"] == 2
        assert result["progress"]["best"]["member"] == "operator"
        assert stats()["calls"] == 7
        print(json.dumps(result, indent=2))
