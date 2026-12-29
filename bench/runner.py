"""Measure real dispatch and durable replay separately. No model or production state."""
import argparse
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import signal
import subprocess
from tempfile import TemporaryDirectory
import threading

from metrics import measure


class Mock(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        binding = data["binding"]
        if data["mode"] != "read_only" or self.headers["Idempotency-Key"] != binding:
            self.send_error(400)
            return
        with self.server.lock:
            self.server.calls.append(binding)
            self.server.ports.add(self.client_address[1])
        text = data["request"]["prompt"]
        body = json.dumps({"protocol": "llm-runner/v1", "binding": binding, "status": "returned",
                           "reply": {"output": {"text": "mock: " + text}}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def service(binary, config, key, capacity, sync="full", store="files", extra=()):
    child = subprocess.Popen([binary, "--config", config, "--listen", "127.0.0.1:0",
                              "--auth-file", key, "--max-in-flight", str(capacity),
                              "--sync", sync, "--store", store, *extra],
                             stderr=subprocess.PIPE, text=True)
    try:
        line = child.stderr.readline()
        if not line.startswith("Listening on 127.0.0.1:"):
            raise RuntimeError(line)
        yield int(line.split(":")[-1])
    finally:
        child.send_signal(signal.SIGINT)
        child.wait(timeout=10)
        child.stderr.close()


def request(i, namespace):
    return {"protocol": "llm-runner/v1", "scope": ["local"], "request_id": f"{namespace}:{i}",
            "operation": "echo", "timeout_seconds": 5, "prompt": f"runner benchmark {i}",
            "output_schema": {"type": "object"}}


def config_for(root, endpoint):
    config = root / "config.json"
    config.write_text(json.dumps({"scope": ["local"], "agent": "mock", "revision": "1",
                                  "model": "mock-1", "operations": ["echo"], "timeout_seconds": 5,
                                  "state": str(root / "state"),
                                  "backend": {"type": "http", "endpoint": endpoint}}))
    key = root / "token"
    key.touch(mode=0o600)
    key.write_text(secrets.token_hex(32))
    return config, key


def verify(data, reply):
    if (reply["status"] != "returned" or reply["request_id"] != data["request_id"]
            or reply["output"]["text"] != "mock: " + data["prompt"]):
        raise RuntimeError("incorrect response")


@contextmanager
def native_mock(binary):
    child = subprocess.Popen([binary], stdout=subprocess.PIPE, text=True)
    try:
        port = int(child.stdout.readline())
        client = HTTPConnection("127.0.0.1", port, timeout=5)

        def stats():
            client.request("GET", "/stats")
            return json.loads(client.getresponse().read())

        yield port, stats
        client.close()
    finally:
        child.terminate()
        child.wait(timeout=5)
        child.stdout.close()


def compare(root, mock_port, stats, args):
    endpoint = f"http://127.0.0.1:{mock_port}/mock"
    config, key = config_for(root, endpoint)
    headers = {"Authorization": "Bearer " + key.read_text(), "Content-Type": "application/json"}
    clients = threading.local()

    def cli(i):
        data = request(i, "cli")
        raw = subprocess.check_output([args.baseline, "--config", config], input=json.dumps(data).encode())
        verify(data, json.loads(raw))

    def resident(i, namespace, replay=False):
        if not hasattr(clients, "conn"):
            clients.conn = HTTPConnection("127.0.0.1", port, timeout=10)
        data = request(i, namespace)
        clients.conn.request("POST", "/v1/run", json.dumps(data), headers)
        res = clients.conn.getresponse()
        body = res.read()
        if res.status != 200 or res.getheader("x-runner-replay") != str(replay).lower():
            raise RuntimeError((res.status, body[:200]))
        verify(data, json.loads(body))

    n = args.samples
    cli(-1)
    measure("cli", cli, args.cli_samples or n)
    before = stats()
    print(json.dumps({"runner_sync": args.sync, "store": args.store}))
    if args.store == "wal":
        (root / "wal").mkdir()
        config, key = config_for(root / "wal", endpoint)
        headers["Authorization"] = "Bearer " + key.read_text()
    with service(args.binary, config, key, args.concurrency, args.sync, args.store) as port:
        if args.store == "files":
            resident(-1, "cli", True)  # legacy receipts must remain usable
        resident(-1, "warm")
        measure("runner_warm", lambda i: resident(i, "warm"), n)
        print(json.dumps({"warm_gateway_connections": stats()["connections"] - before["connections"]}))
        measure("runner_replay", lambda i: resident(i, "warm", True), n)
        measure("runner_parallel", lambda i: resident(i, "parallel"), n, args.concurrency)
        clients.conn.close()

    actual = stats()["calls"]
    if actual != 2 * n + (args.cli_samples or n) + 2:
        raise RuntimeError("incorrect number of backend calls or duplicate dispatch")
    print(json.dumps({"distinct_gateway_calls": actual}))


@contextmanager
def python_mock():
    with ThreadingHTTPServer(("127.0.0.1", 0), Mock) as mock:
        mock.calls, mock.ports, mock.lock = [], set(), threading.Lock()
        threading.Thread(target=mock.serve_forever, daemon=True).start()

        def stats():
            if len(set(mock.calls)) != len(mock.calls):
                raise RuntimeError("duplicate dispatch")
            return {"calls": len(mock.calls), "connections": len(mock.ports)}

        try:
            yield mock.server_port, stats
        finally:
            mock.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, default=Path("target/release/llm-runner"))
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--cli-samples", type=int)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--sync", choices=["full", "fsync"], default="full")
    parser.add_argument("--store", choices=["files", "wal"], default="files")
    parser.add_argument("--native-mock", type=Path)
    args = parser.parse_args()
    args.baseline = args.baseline or args.binary
    for trial in range(args.repeat):
        print(json.dumps({"trial": trial + 1, "backend": "rust" if args.native_mock else "python"}))
        gateway = native_mock(args.native_mock) if args.native_mock else python_mock()
        with TemporaryDirectory() as tmp, gateway as (port, stats):
            compare(Path(tmp).resolve(), port, stats, args)
