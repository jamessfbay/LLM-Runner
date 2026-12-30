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
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))
from runner import config_for, service as remote_service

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
        if goal == "lost":
            self.send_error(503)
            return
        if args["role"] == "command":
            node = lambda name, who, deps: dict(id=name, member=who, instructions=name, depends_on=deps)
            tasks = [node("merge", "b", ["left", "right"]), node("left", "a", []), node("right", "a", [])]
            if goal == "cycle" and args["round"] == 1:
                tasks[1]["depends_on"] = ["merge"]
            if goal.startswith("history"):
                tasks = [node("merge", "$auto", [])]
            output = dict(tasks=tasks, final_task="merge")
            if goal == "history-recall":
                output["memory_id"] = "win"
            if goal == "history-denied":
                output["memory_id"] = "loss"
        elif args["role"] == "task":
            ctx = args["context"]
            if ctx["final"]:
                if goal == "restart":
                    self.server.started.set()
                    self.server.release.wait(6)
                output = {"title": "bad" if goal == "history-loss" else "ok"}
            elif goal == "bad-artifact":
                output = {"artifact": " "}
            else:
                if goal == "join":
                    self.server.barrier.wait(timeout=3)
                output = {"artifact": ctx["task"] + " result"}
        elif agent == "plan":
            output = {"a": "first", "b": "second"}
        elif agent == "audit":
            if goal == "pause-review":
                self.server.started.set()
                self.server.release.wait(6)
            output = dict(accept=goal != "veto", feedback="fix title")
        else:
            if goal == "pause":
                self.server.started.set()
                self.server.release.wait(6)
            passed = agent in ("b", "small", "large") and (args["round"] == 2 or goal != "iterate")
            if goal == "needs-hint":
                passed = "scope" in args.get("advisory_context", "")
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
        self.guidance = self.root / "guidance"
        self.guidance.touch(mode=0o600)
        self.guidance.write_text(secrets.token_hex(32))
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
        if self.profile.get("guidance_after_round"):
            cmd.extend(["--team-guidance-file", self.guidance])
            if self.profile.get("allow_guidance_trials"):
                cmd[cmd.index("--team-queue") + 1] = "4"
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

    def test_guidance_restart_and_blinded_replay(self):
        self.profile.update(guidance_after_round=1, allow_guidance_trials=True, require_approval=True)
        headers = {"x-team-guidance": self.guidance.read_text()}
        with self.service():
            self.api(data=dict(id="assist", goal="needs-hint"), expected=202)
            self.assertIn("awaiting_guidance", self.api("/assist/events"))
            pin = self.api("/assist/episode")["checkpoint"]
            self.assertEqual(len(pin), 64)
            self.api("/assist/approve", {}, 409, **{"x-team-approval":self.approval.read_text()})
        with self.service():
            request = dict(checkpoint=pin, actor="script", kind="direction", seconds=0,
                           hint="Check this scope", heuristic="Review scope boundaries")
            path = "/assist/guidance"
            self.api(path, request, 403, **{"x-team-guidance":self.approval.read_text()})
            self.api(path, dict(request, checkpoint="0"*64), 409, **headers)
            self.api(path, dict(request, kind="authorization"), 400, **headers)
            self.assertFalse(self.api(path, request, 202, **headers)["duplicate"])
            self.assertTrue(self.api(path, request, 202, **headers)["duplicate"])
            self.api(path, dict(request, hint="changed"), 409, **headers)
            for arm in self.api("/assist/episode")["arms"].values():
                self.api("/"+arm["job"]+"/events")
            episode = self.api("/assist/episode")
            self.assertEqual(episode["checkpoint"], pin)
            self.assertEqual(episode["before"]["calls"], 4)
            self.assertEqual(episode["status"], "awaiting_approval")
            self.assertNotIn(request["hint"], json.dumps(episode)+self.api("/assist/events"))
            arms = episode["arms"]
            self.assertEqual({k:v["checks_passed"] for k,v in arms.items()},
                             dict(primary=True, retry=False, reflection=False, heuristic=True))
            self.assertEqual({v["calls"] for v in arms.values()}, {7})
            self.assertEqual(len(self.gateway.calls), 4 + 3*4)
            self.assertFalse(any("advisory_context" in args for agent,args,_ in self.gateway.calls if agent=="audit"))
            self.api("/"+arms["heuristic"]["job"]+"/approve", {}, 409,
                     **{"x-team-approval":self.approval.read_text()})
            self.cli("approve", "assist", "--approval-file", self.approval)
            self.api(data=dict(id="leak", goal="memory", memory_from="assist"),expected=422)

    def test_guidance_no_budget_reset_or_cancel_bypass(self):
        self.profile.update(guidance_after_round=1, max_calls=4)
        headers = {"x-team-guidance":self.guidance.read_text()}
        with self.service():
            for name in ("cancel", "budget"):
                path = "/" + name
                self.api(data=dict(id=name, goal="iterate"),expected=202)
                self.assertIn("awaiting_guidance", self.api(path+"/events"))
                req = dict(checkpoint=self.api(path+"/episode")["checkpoint"],
                           actor="human", kind="location", seconds=30, hint="Look in the parser")
                self.api(path+"/guidance", dict(req, heuristic="test"),400,**headers)
                if name == "cancel":
                    self.api(path+"/cancel", {})
                    self.api(path+"/guidance", req,409,**headers)
                else:
                    self.api(path+"/guidance", req,202,**headers)
                    self.assertIn("budget_exhausted",self.api(path+"/events"))
                    self.assertIsNone(self.api(path+"/episode")["arms"]["primary"]["checks_passed"])
            self.assertEqual(len(self.gateway.calls), 8)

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

    def test_dag_fan_in_same_member_and_replanning(self):
        self.profile.update(commander=dict(max_tasks=4), max_tokens=100)
        self.gateway.barrier = threading.Barrier(2)
        with self.service():
            for goal in ("join", "cycle"):
                self.api(data=dict(id=goal, goal=goal), expected=202)
                events = self.api(f"/{goal}/events")
                self.assertIn('"stage":"completed"', events)
                self.assertIn("succeeded", events)
                calls = [args for _, args, _ in self.gateway.calls if args["goal"] == goal]
                self.assertEqual(len(calls), 5 if goal == "join" else 6)
                if goal == "cycle":
                    self.assertEqual(calls[1]["context"]["feedback"]["feedback"], "cyclic dependency")
                self.assertEqual(calls[-2]["context"]["inputs"], {"left": "left result", "right": "right result"})
                self.assertTrue(all(c["context"]["inputs"] == {} for c in calls[-4:-2]))

    def test_graph_blocks_invalid_artifact_and_preflights_whole_budget(self):
        self.profile.update(commander=dict(max_tasks=4), max_tokens=100, max_calls=5)
        with self.service():
            self.api(data=dict(id="bad", goal="bad-artifact"), expected=202)
            events = self.api("/bad/events")
            self.assertIn("invalid or oversized artifact", events)
            self.assertIn("budget_exhausted", events)
            self.assertEqual([args["role"] for _, args, _ in self.gateway.calls],
                             ["command", "task", "task", "command"])

    def test_graph_recovers_checkpoint_without_reissuing_uncertain_final(self):
        self.profile.update(commander=dict(max_tasks=4))
        with self.service() as child:
            self.api(data=dict(id="r", goal="restart"), expected=202)
            self.assertTrue(self.gateway.started.wait(5))
            progress = self.api("/r")["progress"]
            self.assertEqual((progress["round"], progress["calls"]), (1, 3))
            self.assertEqual(progress["artifacts"], {"left": "left result", "right": "right result"})
            child.kill()
            child.wait(3)
        with self.service():
            self.assertIn("blocked", self.api("/r/events"))
            p = self.api("/r")["progress"]
            self.assertEqual((p["round"], p["calls"], len(self.gateway.calls)), (1, 4, 4))

    def test_history_routing_and_memory_allowlist(self):
        self.profile.update(commander=dict(max_tasks=3, history_window=5), max_rounds=1)
        with self.service():
            for job, goal, status in [("loss", "history-loss", "exhausted"), ("win", "history-win", "succeeded")]:
                self.api(data=dict(id=job, goal=goal), expected=202)
                self.assertIn(status, self.api(f"/{job}/events"))
        with self.service():
            self.api(data=dict(id="reuse", goal="history-recall"), expected=202)
            self.assertIn("succeeded", self.api("/reuse/events"))
            actions = [(agent, args["context"]) for agent, args, _ in self.gateway.calls if args["role"] == "task"]
            self.assertEqual([a for a, _ in actions], ["a", "b", "b"])
            self.assertEqual(actions[-1][1]["recalled"], {"title": "ok"})
            self.api(data=dict(id="denied", goal="history-denied"), expected=202)
            self.assertIn("memory outside approved history", self.api("/denied/events"))
            self.assertEqual(self.gateway.calls[-1][1]["role"], "command")

    def test_runner_pool_prefers_capacity_and_never_retries_uncertain_result(self):
        @contextmanager
        def remote(name, capacity):
            root = self.root / name
            root.mkdir()
            cfg, key = config_for(root, f"http://127.0.0.1:{self.gateway.server_port}/mock")
            cfg.write_text(json.dumps(dict(json.loads(cfg.read_text()), agent=name, model="model-b")))
            with remote_service(BIN, cfg, key, capacity, store="wal") as port:
                yield dict(origin=f"http://127.0.0.1:{port}", bearer_file=str(key), agent=name, revision="1")

        with remote("small", 1) as small:
            with remote("large", 3) as large:
                self.profile.update(planner=None, reviewer=None, workers=[
                    dict(member("b"), backend=dict(type="runner_pool", workers=[small, large]))])
                with self.service():
                    self.api(data=dict(id="one", goal="remote"), expected=202)
                    self.assertIn("succeeded", self.api("/one/events"))
                    self.api(data=dict(id="two", goal="lost"), expected=202)
                    self.assertIn("blocked", self.api("/two/events"))
                    self.assertEqual([a for a, _, _ in self.gateway.calls], ["large", "large"])
            with self.service():
                self.api(data=dict(id="three", goal="fallback"), expected=202)
                self.assertIn("succeeded", self.api("/three/events"))
                self.assertEqual(self.gateway.calls[-1][0], "small")

    def test_unresponsive_probe_does_not_hold_healthy_worker(self):
        class Slow(BaseHTTPRequestHandler):
            def do_GET(self):
                started.set()
                stop.wait(3)

        started, stop = threading.Event(), threading.Event()
        with ThreadingHTTPServer(("127.0.0.1", 0), Slow) as peer:
            threading.Thread(target=peer.serve_forever, daemon=True).start()
            root = self.root / "live"
            root.mkdir()
            cfg, key = config_for(root, f"http://127.0.0.1:{self.gateway.server_port}/mock")
            cfg.write_text(json.dumps(dict(json.loads(cfg.read_text()), agent="b", model="model-b")))
            try:
                with remote_service(BIN, cfg, key, 1, store="wal") as port:
                    workers = [dict(origin=f"http://127.0.0.1:{p}", bearer_file=str(key),
                                    agent="b", revision="1") for p in (peer.server_port, port)]
                    self.profile.update(planner=None, reviewer=None, workers=[
                        dict(member("b"), backend=dict(type="runner_pool", workers=workers))])
                    with self.service():
                        self.api(data=dict(id="probe", goal="remote"), expected=202)
                        self.assertTrue(started.wait(3))
                        begin = time.monotonic()
                        self.assertIn("succeeded", self.api("/probe/events"))
                        self.assertLess(time.monotonic()-begin, .65)
                        self.assertEqual(len(self.gateway.calls), 1)
            finally:
                stop.set()
                peer.shutdown()

    def test_verified_checkpoint_prevents_regrading_an_interrupted_review(self):
        self.profile.update(code_check=dict(image="debian:bookworm-slim", command="cat",
                                            source_pointer="/title", expected_stdout="ok", timeout_seconds=10))
        with self.service() as child:
            self.api(data=dict(id="r", goal="pause-review"), expected=202)
            self.assertTrue(self.gateway.started.wait(8))
            p = self.api("/r")["progress"]
            self.assertEqual(p["best"]["check"]["status"], "passed")
            self.assertIn("pending_review", p)
            child.kill()
            child.wait(3)
        with self.service():
            events = self.api("/r/events")
            self.assertEqual(events.count('"stage":"verified"'), 1)
            self.assertIn("blocked", events)
            self.assertEqual(len(self.gateway.calls), 4)

    def test_exit_zero_with_wrong_output_cannot_win(self):
        self.profile.update(max_rounds=1, code_check=dict(image="debian:bookworm-slim", command="cat",
                            source_pointer="/title", expected_stdout="expected", timeout_seconds=10))
        with self.service():
            self.api(data=dict(id="wrong", goal="test"), expected=202)
            events = self.api("/wrong/events")
            self.assertIn("code:wrong_output", events)
            self.assertIn("exhausted", events)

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
