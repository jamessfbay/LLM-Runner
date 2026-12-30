"""Replay a historical KEE fix. No model, signing credentials or submission path."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time

REPO = Path(__file__).resolve().parents[2] / "LLM-KEE"
REVISIONS = {"baseline": "09ff292f4346f9ffd05698d592f7cce9b432b72d",
             "candidate": "2c612b2a20ed7cc1396087b1da4345ab13dcc2fb"}
VALIDATOR = "cbec6d761496ba9060df19834d3b639900e03f68bbf77b9dbd2cbee387bf8ccf"
CASES = ("rpc_replays_but_cannot_execute_or_rebind",
         "cli_stream_preserves_bindings_and_replays",
         "insufficient_mape_cannot_be_replayed_as_successful_knowledge",
         "replay_observation_must_match_its_assignment",
         "workers_and_bounded_gateway_use_separate_credentials")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def run(root, arm, validator):
    path = root / arm
    path.mkdir()
    with tempfile.TemporaryFile() as archive:
        subprocess.run(["git", "archive", "--format=tar", REVISIONS[arm]],
                       cwd=REPO, stdout=archive, check=True)
        archive.seek(0)
        with tarfile.open(fileobj=archive) as files:
            files.extractall(path, filter="data")
    (path / "tests/transport.rs").write_bytes(validator)
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "CARGO_HOME", "RUSTUP_HOME")
           if k in os.environ}
    # Separate build trees: do not let Cargo reuse a binary from the other arm.
    cmd = ["cargo", "+1.98.0", "test", "--quiet", "--offline", "--locked", "--test", "transport"]
    subprocess.run(cmd + ["--no-run"], cwd=path, env=env, check=True, timeout=600)
    results = {}
    for case in CASES:
        start = time.monotonic()
        test = subprocess.run(cmd + ["--", "--exact", case], cwd=path, env=env,
                              capture_output=True, timeout=60)
        passed = b"1 passed; 0 failed" in test.stdout and test.returncode == 0
        if not passed and not (test.returncode == 101 and b"0 passed; 1 failed" in test.stdout
                               and b"assertion" in test.stdout):
            raise RuntimeError(f"{arm}/{case}: inconclusive test, inspect build or environment")
        results[case] = dict(passed=passed, elapsed_ms=round(1000 * (time.monotonic()-start)),
                             exit_code=test.returncode, log_sha256=sha(test.stdout + test.stderr))
    return results


if __name__ == "__main__":
    validator = subprocess.check_output(
        ["git", "show", REVISIONS["candidate"] + ":tests/transport.rs"], cwd=REPO)
    if sha(validator) != VALIDATOR:
        raise SystemExit("unexpected validator digest")
    with tempfile.TemporaryDirectory() as tmp:
        rows = {arm: run(Path(tmp), arm, validator) for arm in REVISIONS}
    before, after = [{k for k, x in rows[arm].items() if x["passed"]} for arm in REVISIONS]
    print(json.dumps(dict(kind="historical-code-replay", revisions=REVISIONS,
                          validator_sha256=VALIDATOR, rows=rows,
                          gained=sorted(after-before), regressed=sorted(before-after),
                          usd_per_success=None, first_pass_rate=None, human_takeover_rate=None,
                          release_eligible=False), indent=2))
    if len(after) != len(CASES) or after-before != {CASES[2]}:
        raise SystemExit("unexpected repair result")
