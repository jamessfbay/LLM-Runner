"""Isolated cross-repo smoke test. No model, GitHub or third-party API calls."""
import json
import os
import sqlite3
from pathlib import Path
import subprocess
import tempfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / "LLM-Runner/target/debug/llm-runner"
CTO = ROOT / "CTOLoopRust/target/debug/ctoloop"


class Platform(BaseHTTPRequestHandler):
    calls = []
    messages = []

    def do_POST(self):
        msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.headers["Idempotency-Key"] == msg["binding"]
        assert msg["mode"] == "read_only"
        task = msg["request"]["operation"]
        self.calls.append(task)
        self.messages.append(msg)
        if task == "review":
            result = {"verdict": "comment", "summary": "local-review", "findings": []}
        else:
            result = {"proposals": [dict(id="wait", rationale="No change", expected_effect="Wait",
                                         preconditions=[], stop_conditions=[], actions=[], evidence_refs=["doc:1"])]}
        body = json.dumps({"protocol": "llm-runner/v1", "binding": msg["binding"],
                           "status": "returned", "reply": {"output": result, "usage_tokens": 15}})
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body.encode())


def exercise(tmp, url):
    def profile(name, scope, task):
        config = tmp / (name + ".json")
        config.write_text(json.dumps(dict(scope=scope, agent=name, revision="1", model="test",
                                          operations=[task], timeout_seconds=10, verify_schema=True, state=str(tmp / name),
                                          backend=dict(type="http", endpoint=url))))
        return str(config)

    plan = profile("planning", ["nox", "local", "default"], "propose")
    script = """
    const { runnerPlanner } = require('./src/lib/runtimeV2/runnerAdapter.ts');
    const { exampleGoal } = require('./src/modules/decisionRuntime/adapters.ts');
    const assert = require('node:assert/strict');
    const goal = exampleGoal('project');
    const context = {facts:{}, evidence_refs:['doc:1'], unknowns:[]};
    const turn = {signal:new AbortController().signal, idempotency_key:'test'};
    const run = () => runnerPlanner().invoke({goal,context},turn);
    (async () => {
      assert.equal((await run())[0].id,'wait');
      assert.equal((await run())[0].id,'wait');
      goal.objective = 'changed';
      await assert.rejects(run);
      goal.tenant.workspace_id = 'other';
      await assert.rejects(run);
    })().catch(err => {console.error(err); process.exitCode = 1});
    """
    subprocess.run(["node", "--conditions=react-server", "--import", "tsx", "-e", script], cwd=ROOT / "NOX", check=True,
                   env=dict(os.environ, NOX_RUNNER_BIN=str(BIN), NOX_RUNNER_CONFIG=plan,
                            NOX_RUNNER_STATE=str(tmp / "planning"), NOX_RUNNER_NETWORK="1"))
    assert Platform.calls == ["propose"]
    review = profile("reviewer", ["ctoloop", "example/repair"], "review")
    gh = tmp / "fixture-gh"
    gh.write_text("#!/bin/sh\necho '{}'\n")
    gh.chmod(0o700)
    (tmp / "repo").mkdir()
    config = tmp / "host.toml"
    config.write_text(f"""
[github]
gh_executable = "{gh}"
[codex]
model = "test"
executable = "/not/an/installed/codex"
[codex.read_only_runner]
binary = "{BIN}"
config = "{review}"
repository = "example/repair"
[[repositories]]
repository = "example/repair"
path = "repo"
worktree_root = "work"
[[repositories.validation]]
name = "test"
argv = ["true"]
""")
    out = subprocess.check_output([CTO, "--config", config, "review-pr", "--pr", "1", "--json"], cwd=tmp)
    assert json.loads(out)["summary"] == "local-review"
    assert Platform.calls == ["propose", "review"]
    with sqlite3.connect(tmp / "state/runs.sqlite3") as db:
        record = json.loads(db.execute(
            "SELECT payload FROM execution_results WHERE backend='llm-runner' AND task_name='review'"
        ).fetchone()[0])
    for config_path, msg in zip([plan, review], Platform.messages):
        evidence = json.loads(subprocess.check_output(
            [BIN, "--config", config_path, "evidence"], input=json.dumps(msg["request"]).encode()))
        assert evidence["binding"] == msg["binding"] and evidence["usage_tokens"] == 15
        assert evidence["schema_checked"] and evidence["schema"] == "llm-runner.execution/v1"
        if config_path == review:
            for name in ("receipt_sha256", "output_sha256", "binding", "usage_tokens"):
                assert record["runner_" + name] == evidence[name], name
    assert Platform.calls == ["propose", "review"]
    print("PASS redacted NOX and CTOLoop execution evidence without redispatch")
    for profile, dataset in [(plan, "planning"), (review, "review")]:
        cases = ROOT / "LLM-Runner" / "bench" / "quality" / dataset
        for action in ("eval", "regrade"):
            result = json.loads(subprocess.check_output([
                BIN, "--config", profile, action, "--dataset", cases, "--job", "host-smoke"]))
            assert result["passed"] and result["mean_reward"] == 1
    assert Platform.calls == ["propose", "review", "propose", "review"]
    print("PASS native quality jobs and offline regrades for both deployment profiles")
    print("PASS NOX suggestion, duplicate receipt, conflict, scope denial, CTOLoop read-only review")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), Platform) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            exercise(Path(tmp).resolve(), f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
