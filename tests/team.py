"""End-to-end tests of the release binaries with a metered local gateway."""
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))
from runner import config_for

BIN = "target/release/llm-runner"
CTL = "target/release/teamctl"


def member(name):
    return dict(name=name, model="model-" + name, instructions=name, cost_microusd=5)


class Gateway(BaseHTTPRequestHandler):
    def do_POST(self):
        env = json.loads(self.rfile.read(int(self.headers["content-length"])))
        args = json.loads(env["request"]["prompt"])
        goal, agent = args["goal"], env["agent"]
        self.server.calls.append((agent, args, env["model"]))
        if agent == "plan":
            output = {"a": "first", "b": "second"}
        elif agent == "audit":
            output = dict(accept=goal != "veto", feedback="fix title")
        else:
            if goal == "pause":
                self.server.started.set()
                self.server.release.wait(6)
            passed = agent == "b" and (args["round"] == 2 or goal != "iterate")
            output = {"title": "ok" if passed else "bad"}
            if goal == "bad-schema":
                output["extra"] = "invalid"
        tokens = {"unknown": None, "over": 11}.get(goal, 3)
        raw = json.dumps(dict(protocol="llm-runner/v1", binding=env["binding"], status="returned",
                              reply=dict(output=output, usage_tokens=tokens))).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except OSError:
            pass

    def log_message(self, *args):
        pass


class Teams(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.gateway = g = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        g.calls, g.started, g.release = [], threading.Event(), threading.Event()
        threading.Thread(target=g.serve_forever, kwargs=dict(poll_interval=.01), daemon=True).start()
        self.addCleanup(g.server_close)
        self.addCleanup(g.shutdown)
        self.config, self.key = config_for(self.root, f"http://127.0.0.1:{g.server_port}/mock")
        self.approval = self.root / "approval"
        self.approval.touch(mode=0o600)
        self.approval.write_text(secrets.token_hex(32))
        self.profile = dict(operation="echo", planner=member("plan"), workers=[member("a"), member("b")],
                            reviewer=member("audit"), max_rounds=2, max_calls=7,
                            max_cost_microusd=35, max_tokens=50, tokens_per_call=10,
                            output_schema={"type": "object", "properties": {"title": {"type": "string"}},
                                           "required": ["title"], "additionalProperties": False},
                            rules={"title": {"op": "equals", "pointer": "/title", "value": "ok"}})

    @contextmanager
    def service(self):
        path = self.root / "profile"
        path.write_text(json.dumps(self.profile))
        cmd = [BIN, "--config", self.config, "--auth-file", self.key, "--listen", "127.0.0.1:0",
               "--team-config", path, "--store", "wal", "--team-queue", "1"]
        if self.profile.get("require_approval"):
            cmd.extend(["--team-approval-file", self.approval])
        with subprocess.Popen(cmd, stderr=subprocess.PIPE, text=True) as child:
            line = child.stderr.readline()
            try:
                self.assertIn("Listening", line, line)
                self.port = int(line.split(":")[-1])
                yield child
            finally:
                self.gateway.release.set()
                child.send_signal(signal.SIGINT)
                child.wait(10)

    def api(self, path="", data=None, expected=200, **headers):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=12)
        try:
            headers.setdefault("Authorization", "Bearer " + self.key.read_text())
            conn.request("GET" if data is None else "POST", "/v1/teams" + path,
                         None if data is None else json.dumps(data), headers)
            res = conn.getresponse()
            raw = res.read().decode()
            self.assertEqual(res.status, expected, raw)
            return raw if path.endswith("events") or not raw else json.loads(raw)
        finally:
            conn.close()

    def cli(self, *args, stdin=""):
        return subprocess.check_output([CTL, "--addr", f"127.0.0.1:{self.port}", "--auth-file", self.key, *args],
                                       text=True, input=stdin, timeout=12)

    def test_iteration_review_memory_approval_and_cli(self):
        self.profile["require_approval"] = True
        with self.service():
            self.api(expected=401, Authorization="Bearer bad")
            self.api(data=dict(id="x", goal="g", backend={}), expected=400)
            self.assertFalse(json.loads(self.cli("submit", "demo", "iterate"))["duplicate"])
            events = self.cli("watch", "demo")
            self.assertIn("event: awaiting_approval", events)
            self.assertIn('"failed":["title"]', events)
            last = [line.split()[-1] for line in events.splitlines() if line.startswith("id:")][-1]
            self.assertEqual(self.api("/demo/events", **{"Last-Event-ID": last}), "")
            status = json.loads(self.cli("status", "demo"))
            p = status["progress"]
            self.assertEqual((p["round"], p["calls"], p["tokens"], p["cost_microusd"]), (2, 7, 21, 35))
            self.assertEqual(p["best"]["member"], "b")
            self.assertEqual(len(self.gateway.calls), 7)
            for agent, args, model in self.gateway.calls:
                self.assertEqual(model, "model-" + agent)
                if agent == "b" and args["round"] == 2:
                    self.assertEqual(args["context"]["feedback"]["feedback"], "fix title")
                    self.assertEqual(args["context"]["previous"]["failed"], ["title"])
                    self.assertEqual(args["context"]["assignments"]["b"], "second")
            self.api("/demo/approve", {}, 403)
            self.api(data=dict(id="next", goal="memory", memory_from="demo"), expected=422)
            self.cli("approve", "demo", "--approval-file", self.approval)
            self.assertIn("succeeded", self.api("/demo/events", **{"Last-Event-ID": last}))
        with self.service():
            self.assertTrue(self.api(data=dict(id="demo", goal="iterate"), expected=202)["duplicate"])
            self.api(data=dict(id="demo", goal="changed"), expected=409)
            self.api(data=dict(id="next", goal="memory", memory_from="demo"), expected=202)
            self.assertIn("awaiting_approval", self.api("/next/events"))
            self.assertEqual(len(self.gateway.calls), 11)
            self.assertEqual(self.gateway.calls[-1][1]["memory"], {"title": "ok"})
            self.assertEqual(len(self.api()["jobs"]), 2)

    def test_mcp_and_gates(self):
        with self.service():
            msgs = [("initialize", {}), ("tools/list", {}),
                    ("tools/call", dict(name="team_submit", arguments=dict(id="m", goal="veto"))),
                    ("tools/call", dict(name="team_approve", arguments=dict(id="m")))]
            stdin = "".join(json.dumps(dict(jsonrpc="2.0", id=i, method=m, params=p)) + "\n"
                            for i, (m, p) in enumerate(msgs))
            results = list(map(json.loads, self.cli("mcp", stdin=stdin).splitlines()))
            self.assertEqual(len(results[1]["result"]["tools"]), 4)
            self.assertFalse(results[2]["result"]["isError"])
            self.assertIn("error", results[3])
            self.assertIn("exhausted", self.api("/m/events"))
            for goal, status in [("bad-schema", "exhausted"), ("unknown", "blocked"), ("over", "budget_exceeded")]:
                self.api(data=dict(id=goal, goal=goal), expected=202)
                self.assertIn(status, self.api(f"/{goal}/events"))

    def test_atomic_cost_reservation(self):
        self.profile.update(max_cost_microusd=10)
        with self.service():
            self.api(data=dict(id="x", goal="test"), expected=202)
            self.assertIn("budget_exhausted", self.api("/x/events"))
            self.assertEqual(len(self.gateway.calls), 1)

    def test_cancel_and_backpressure(self):
        with self.service():
            self.api(data=dict(id="first", goal="pause"), expected=202)
            self.assertTrue(self.gateway.started.wait(4))
            self.api(data=dict(id="second", goal="queued"), expected=202)
            self.api(data=dict(id="third", goal="busy"), expected=429)
            for job in ("first", "second"):
                self.api(f"/{job}/cancel", {})
                self.assertIn("cancelled", self.api(f"/{job}/events"))
            self.gateway.release.set()
        self.assertNotIn("audit", [a for a, _, _ in self.gateway.calls])

    def test_crash_recovery_never_reissues_pending(self):
        self.profile.update(workers=[member("a")])
        with self.service() as child:
            self.api(data=dict(id="first", goal="pause"), expected=202)
            self.assertTrue(self.gateway.started.wait(4))
            self.api(data=dict(id="second", goal="queued"), expected=202)
            child.kill()
            child.wait(3)
        with self.service():
            events = self.api("/first/events")
            self.assertIn('"recovery":true', events)
            self.assertIn("blocked", events)
            self.assertIn("exhausted", self.api("/second/events"))
            self.assertEqual([a for a, args, _ in self.gateway.calls if args["goal"] == "pause"], ["plan", "a"])

    def test_writable_ephemeral_workspace(self):
        script = r'''set -eu
test "$(id -u)" = "65534"
test ! -e /workspace/marker
touch /workspace/marker
if touch /outside 2>/dev/null; then exit 1; fi
binding=$(sed -n 's/.*"binding":"\([0-9a-f]*\)".*/\1/p')
printf '{"protocol":"llm-runner/v1","binding":"%s","status":"returned","reply":{"output":{"title":"ok"},"usage_tokens":1}}' "$binding"'''
        self.profile.update(planner=None, reviewer=None, workers=[
            dict(member("a"), backend=dict(type="workspace", image="debian:bookworm-slim", args=["sh", "-c", script]))])
        with self.service():
            for job in ("x", "y"):
                self.api(data=dict(id=job, goal="test"), expected=202)
                self.assertIn("succeeded", self.api(f"/{job}/events"))
            self.assertFalse(self.gateway.calls)


if __name__ == "__main__":
    unittest.main()
