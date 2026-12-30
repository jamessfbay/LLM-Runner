import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import Mock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import source_pool as runner


def request(index=0, count=1):
    return {"question": f"Find\nsource {index}", "docs": [
        {"path": f"src/{index}_{n}.go", "package": "main", "symbols": ["Run"],
         "calls": ["Run", "fmt.Println"], "imports": ["fmt"], "terms": ["Run", "executes"]}
        for n in range(count)]}


def ranking(row):
    return {arm: [d["path"] for d in row["docs"]][:5] for arm in runner.ARMS}


class FakeProcess:
    """Resident NDJSON transport, without launching the development binary."""
    def __init__(self, stall=False):
        self.stdin = self
        self.stdout = self
        self.closed = False
        self.returncode = None
        self.reply = b""
        self.rows = []
        self.stall = stall
        self.killed = threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.wait()
        self.closed = True

    def write(self, line):
        row = json.loads(line)
        self.rows.append(row)
        self.reply = json.dumps(ranking(row)).encode() + b"\n"

    def flush(self):
        pass

    def readline(self, size):
        if self.stall:
            self.killed.wait(2)
            return b""
        return self.reply[:size]

    def close(self):
        self.closed = True

    def read(self, size):
        return b""

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9
        self.killed.set()

    def wait(self):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


class SourcePoolTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"NODE_ENV": "test", "NOX_DEPLOY_LEARNING": "0"}))

    def test_order_reuse_and_cleanup(self):
        rows = [request(i, i % 9) for i in range(16)]
        children = [FakeProcess() for _ in range(4)]
        with patch.object(runner, "check_binary"), patch.object(runner.subprocess, "Popen", side_effect=children) as spawn:
            self.assertEqual(runner.run_batch({"workers": 4, "requests": rows}),
                             {"results": [ranking(row) for row in rows]})
        self.assertEqual(spawn.call_count, 4)
        self.assertEqual(sum(len(c.rows) for c in children), 16)
        self.assertTrue(any(len(c.rows) > 1 for c in children))
        self.assertTrue(all(c.closed and c.returncode == 0 for c in children))
        for call in spawn.call_args_list:
            self.assertEqual(call.args, ([runner.KG_BINARY],))
            self.assertEqual(call.kwargs["env"], {"LANG": "C"})

    def test_invalid_inputs_never_spawn(self):
        bad = [None, {}, {"workers": True, "requests": []}, {"workers": 5, "requests": []},
               {"workers": 0, "requests": []}, {"workers": 1, "requests": [request()] * 17}]
        for field, value in (("path", "../a.go"), ("path", "a.rs"), ("package", ""),
                             ("symbols", ["symbol:Run"]), ("calls", ["a.b.c"]),
                             ("terms", [1]), ("imports", "fmt"), ("label", "x")):
            row = request()
            row["docs"][0][field] = value
            bad.append({"workers": 1, "requests": [row]})
        row = request()
        row["docs"] *= 2
        bad.append({"workers": 1, "requests": [row]})
        bad.append({"workers": 1, "requests": [{**request(), "question": " "}]})
        with patch.object(runner.subprocess, "Popen") as spawn:
            for packet in bad:
                with self.subTest(packet=packet), self.assertRaises(ValueError):
                    runner.run_batch(packet)
            spawn.assert_not_called()

    def test_empty_and_production(self):
        with patch.object(runner, "check_binary") as check:
            self.assertEqual(runner.run_batch({"workers": 1, "requests": []}), {"results": []})
            check.assert_not_called()
        for env in ({"NODE_ENV": " Production "}, {"NOX_DEPLOY_LEARNING": "1"}):
            with patch.dict(os.environ, env), self.assertRaises(ValueError):
                runner.run_batch({"workers": 1, "requests": []})

    def test_result_validation(self):
        row = request(count=7)
        good = ranking(row)
        for arm in runner.ARMS:
            for paths in ([], ["outside.go"] * 5, good[arm][:-1], [1] * 5, good[arm] + ["x.go"],
                          [good[arm][0]] * 5, "abcde"):
                with self.subTest(arm=arm, paths=paths), self.assertRaises(ValueError):
                    runner.validate_result(json.dumps({**good, arm: paths}).encode() + b"\n", row)

    def test_protocol_errors(self):
        row = request()
        good = json.dumps(ranking(row)).encode() + b"\n"
        for reply in (b"", b"bad\n", b"{}\n", good[:-1], good * 2,
                      b'{"semantic":[],' + good[1:], b"\xff\n", good):
            child = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(reply))
            child.wait.return_value = 1 if reply == good else 0
            jobs = runner.SimpleQueue()
            jobs.put((0, row))
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                runner.serve(child, jobs, [None])
        with patch.object(runner, "MAX_REPLY_BYTES", 5), self.assertRaises(ValueError):
            runner.validate_result(good, row)

    def test_timeout_cleanup(self):
        children = [FakeProcess(stall=True) for _ in range(2)]
        with (patch.object(runner, "check_binary"),
              patch.object(runner.subprocess, "Popen", side_effect=children),
              patch.object(runner, "TIMEOUT_SECONDS", 0.02), self.assertRaises(TimeoutError)):
            runner.run_batch({"workers": 2, "requests": [request(), request(1)]})
        self.assertTrue(all(c.closed and c.returncode == -9 for c in children))

    def test_partial_startup_cleanup(self):
        child = FakeProcess()
        with (patch.object(runner, "check_binary"),
              patch.object(runner.subprocess, "Popen", side_effect=[child, OSError("startup")]),
              self.assertRaises(OSError)):
            runner.run_batch({"workers": 2, "requests": [request(), request(1)]})
        self.assertTrue(child.closed and child.returncode == -9)

    def test_cli(self):
        for payload, args, success in (("{\"workers\":1,\"requests\":[]}", [], True),
                                       ('{"workers":1,"workers":2,"requests":[]}', [], False),
                                       ("null", [], False), ("{}", ["other"], False)):
            result = subprocess.run([sys.executable, "-I", "-B", runner.__file__, *args],
                                    input=payload, text=True, capture_output=True, timeout=5)
            self.assertEqual(result.returncode == 0, success, result.stderr)
            if success:
                self.assertEqual(json.loads(result.stdout), {"results": []})
            else:
                self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
