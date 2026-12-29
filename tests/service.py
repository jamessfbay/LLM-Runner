"""Integration tests against the release binary. Run from LLM-Runner with Python 3."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from http.client import HTTPConnection
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))
from runner import Mock, ThreadingHTTPServer, config_for, python_mock, request, service

BIN = Path("target/release/llm-runner")


def post(port, key, body, route="/v1/run"):
    conn = HTTPConnection("127.0.0.1", port, timeout=8)
    try:
        conn.request("POST", route, json.dumps(body), {"Authorization": "Bearer " + key})
        res = conn.getresponse()
        return res.status, res.getheader("x-runner-replay"), res.read()
    finally:
        conn.close()


class Service(unittest.TestCase):
    def test_resident_evaluation_and_offline_grading(self):
        with TemporaryDirectory() as root, python_mock() as (gateway, stats):
            config, key = config_for(Path(root).resolve(), f"http://127.0.0.1:{gateway}/mock")
            config.write_text(json.dumps(dict(json.loads(config.read_text()), operations=["propose"])))
            dataset = Path(__file__).resolve().parents[1] / "bench/quality/rules"
            token = key.read_text()
            job = dict(job="service", attempts=8)
            with service(BIN, config, key, 4, store="wal") as port:
                self.assertEqual(post(port, token, job, "/v1/eval")[0], 404)
            with service(BIN, config, key, 4, store="wal", extra=["--eval-dataset", dataset, "--eval-atif"]) as port:
                def evaluate(body, action="/v1/eval"):
                    return post(port, token, body, action)
                self.assertEqual(post(port, "bad", job, "/v1/eval")[0], 401)
                self.assertEqual(evaluate(job, "/v1/regrade")[0], 404)
                for patch in (dict(attempts=0), dict(job="../other"), dict(atif=True),
                              dict(min_score=1.1), dict(dataset="/tmp"), dict(verifier_image="bad")):
                    self.assertEqual(evaluate(dict(job, **patch))[0], 400)
                self.assertEqual(stats()["calls"], 0)
                for action, hits in [("/v1/eval", 0), ("/v1/eval", 8), ("/v1/regrade", 0)]:
                    status, _, raw = evaluate(job, action)
                    self.assertEqual(status, 200, raw)
                    data = json.loads(raw)
                    self.assertTrue(data["passed"])
                    self.assertEqual(data["replayed"], hits)
                    self.assertEqual(data["atif_reused"], 8 if hits or action == "/v1/regrade" else 0)
                    self.assertEqual(data["valid"], 8)
                    self.assertEqual(data["regrade"], action == "/v1/regrade")
                self.assertEqual(evaluate(dict(job, attempts=9))[0], 409)
                self.assertEqual(stats()["calls"], 8)

    def test_eval_queue_and_run_share_capacity(self):
        entered, release = threading.Event(), threading.Event()

        class BlockingMock(Mock):
            def do_POST(self):
                entered.set()
                release.wait(7)
                super().do_POST()

        with TemporaryDirectory() as root, ThreadingHTTPServer(("127.0.0.1", 0), BlockingMock) as gateway:
            gateway.calls, gateway.ports, gateway.lock = [], set(), threading.Lock()
            threading.Thread(target=gateway.serve_forever, daemon=True).start()
            try:
                config, key = config_for(Path(root).resolve(), f"http://127.0.0.1:{gateway.server_port}/mock")
                config.write_text(json.dumps(dict(json.loads(config.read_text()), operations=["propose", "echo"])))
                dataset = Path(__file__).resolve().parents[1] / "bench/quality/mock"
                extra = ["--eval-dataset", dataset, "--eval-queue", "1"]
                token = key.read_text()
                with service(BIN, config, key, 1, extra=extra) as port, ThreadPoolExecutor(3) as pool:
                    first = pool.submit(post, port, token, dict(job="first"), "/v1/eval")
                    try:
                        self.assertTrue(entered.wait(4))
                        self.assertEqual(post(port, token, request(1, "busy"))[0], 429)
                        later = [pool.submit(post, port, token, dict(job=name), "/v1/eval")
                                 for name in ("second", "third")]
                        done, pending = wait(later, timeout=3, return_when=FIRST_COMPLETED)
                        self.assertEqual(len(done), 1)
                        self.assertEqual(done.pop().result()[0], 429)
                    finally:
                        release.set()
                    self.assertEqual(first.result()[0], 200)
                    self.assertEqual(pending.pop().result()[0], 200)
                    self.assertEqual(len(gateway.calls), 2)
            finally:
                gateway.shutdown()

    def test_bound_receipts_and_restarts(self):
        for store in ("files", "wal"):
            with self.subTest(store=store), TemporaryDirectory() as root, python_mock() as (gateway, stats):
                config, key = config_for(Path(root).resolve(), f"http://127.0.0.1:{gateway}/mock")
                token = key.read_text()
                body = request(1, "restart")
                with service(BIN, config, key, 4, store=store) as port:
                    self.assertEqual(post(port, "wrong", body)[0], 401)
                    self.assertEqual(post(port, token, dict(body, scope=["other"]))[0], 400)
                    self.assertEqual(post(port, token, dict(body, prompt="x" * 2097152))[0], 413)
                    status, replay, original = post(port, token, body)
                    self.assertEqual((status, replay), (200, "false"))
                    self.assertEqual(post(port, token, dict(body, prompt="changed"))[0], 409)
                with service(BIN, config, key, 4, store=store) as port:
                    self.assertEqual(post(port, token, body), (200, "true", original))
                other = "wal" if store == "files" else "files"
                wrong = subprocess.run([BIN, "--config", config, "--store", other],
                                       input=json.dumps(body).encode(), capture_output=True)
                self.assertNotEqual(wrong.returncode, 0)
                self.assertEqual(stats()["calls"], 1)

    def test_parallel_eval_shares_service_receipts(self):
        with TemporaryDirectory() as root, python_mock() as (gateway, stats):
            config, key = config_for(Path(root).resolve(), f"http://127.0.0.1:{gateway}/mock")
            config.write_text(json.dumps(dict(json.loads(config.read_text()), operations=["propose"],
                                              verify_schema=True)))
            dataset = Path(__file__).resolve().parents[1] / "bench" / "quality" / "mock"
            command = [BIN, "--config", config, "--store", "wal", "--max-in-flight", "4"]
            args = ["--dataset", dataset, "--job", "batch", "--attempts", "16", "--atif"]
            for action in ("eval", "eval", "regrade"):
                report = json.loads(subprocess.check_output([*command, action, *args], timeout=20))
                self.assertEqual((report["valid"], report["mean_reward"]), (16, 1))
                self.assertEqual(stats()["calls"], 16)
            with service(BIN, config, key, 4, store="wal") as port:
                task = dataset / "echo"
                body = dict(request(1, "eval:batch:echo"), prompt=(task / "instruction.md").read_text(),
                            output_schema=json.loads((task / "schema.json").read_text()),
                            operation="propose", timeout_seconds=60, expected_model="mock-1")
                self.assertEqual(post(port, key.read_text(), body)[:2], (200, "true"))
            self.assertEqual(stats()["calls"], 16)

    def test_schema_gate_rejects_invalid_outputs_on_replay(self):
        with TemporaryDirectory() as root, python_mock() as (gateway, stats):
            config, key = config_for(Path(root).resolve(), f"http://127.0.0.1:{gateway}/mock")
            token = key.read_text()
            body = request(1, "schema")
            body["output_schema"]["required"] = ["missing"]
            with service(BIN, config, key, 4) as port:
                self.assertEqual(post(port, token, body)[0], 200)
            config.write_text(json.dumps(dict(json.loads(config.read_text()), verify_schema=True)))
            with service(BIN, config, key, 4) as port:
                self.assertEqual(post(port, token, body)[0], 422)
                fresh = dict(body, request_id="schema:2")
                self.assertEqual(post(port, token, fresh)[0], 422)
                self.assertEqual(post(port, token, fresh)[0], 422)
                bad = dict(body, request_id="schema:3", output_schema={"type": "object", "required": 1})
                self.assertEqual(post(port, token, bad)[0], 400)
                self.assertEqual(post(port, token, request(4, "schema"))[0], 200)
            self.assertEqual(stats()["calls"], 3)

    def test_two_replicas_and_lost_reply(self):
        class LostReply(Mock):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                calls.append(1)
                accepted.set()
                release.wait(5)
                self.send_error(502)

        for store in ("files", "wal"):
            accepted, release, calls = threading.Event(), threading.Event(), []
            with self.subTest(store=store), TemporaryDirectory() as root, ThreadingHTTPServer(
                    ("127.0.0.1", 0), LostReply) as gateway:
                threading.Thread(target=gateway.serve_forever, daemon=True).start()
                config, key = config_for(Path(root).resolve(), f"http://127.0.0.1:{gateway.server_port}/")
                body, token = request(1, "race"), key.read_text()
                try:
                    with service(BIN, config, key, 1, store=store) as a, service(
                            BIN, config, key, 1, store=store) as b, ThreadPoolExecutor(1) as pool:
                        running = pool.submit(post, a, token, body)
                        try:
                            self.assertTrue(accepted.wait(3))
                            self.assertEqual(post(a, token, request(2, "race"))[0], 429)
                            self.assertEqual(post(b, token, body)[0], 409)
                        finally:
                            release.set()
                        self.assertEqual(running.result()[0], 502)
                    with service(BIN, config, key, 1, store=store) as port:
                        self.assertEqual(post(port, token, body)[0], 409)
                    self.assertEqual(len(calls), 1)
                finally:
                    gateway.shutdown()

    def test_unsafe_listener_and_secret(self):
        with TemporaryDirectory() as root:
            config, key = config_for(Path(root).resolve(), "http://127.0.0.1:1/")
            for addr, mode in [("0.0.0.0:0", 0o600), ("127.0.0.1:0", 0o644)]:
                key.chmod(mode)
                result = subprocess.run([BIN, "--config", config, "--listen", addr, "--auth-file", key],
                                        capture_output=True, timeout=3)
                self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
