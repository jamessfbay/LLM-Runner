import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import transfer_runner as runner


def request(i):
    return {
        "question": f"Where?\n\u00e9 {i}",
        "passages": [{"id": key, "text": "line\nbreak"} for key in ("01", "1", f"p/{i}")],
        "prefix": ["01"],
        "limit": 2,
    }


def ranking(row):
    return {arm: ["01", row["passages"][-1]["id"]]
            for arm in ("lexical", "structure", "hybrid", "coverage")}


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"SECRET": "not for child"}, clear=True))
        self.gate = self.enterContext(patch.object(runner, "check_binary"))
        self.child = self.enterContext(patch.object(subprocess, "run"))

    def test_ordered_concurrent_ndjson_and_canonical_hash(self):
        rows = [request(i) for i in range(11)] + [request(0)]
        ready = Barrier(4, timeout=5)
        last_started = Event()

        def rank(command, **kwargs):
            self.assertEqual(command, [Path(__file__).resolve().parents[2]
                                       / "LLM-KG/target/release/examples/transfer_rank"])
            self.assertEqual(kwargs["env"], {"PATH": os.defpath, "LANG": "C", "RAYON_NUM_THREADS": "1"})
            self.assertTrue(kwargs["check"])
            self.assertEqual(kwargs["timeout"], 90)
            payload = kwargs["input"]
            self.assertTrue(payload.endswith(b"\n"))
            part = [json.loads(line) for line in payload.splitlines()]
            start = rows.index(part[0])
            self.assertEqual(part, rows[start:start + 3])
            ready.wait()
            if start == 9:
                last_started.set()
            elif start == 0:
                self.assertTrue(last_started.wait(5))
            output = b"".join(json.dumps(ranking(row)).encode() + b"\n" for row in part)
            return subprocess.CompletedProcess(command, 0, stdout=output)

        self.child.side_effect = rank
        encoded = json.dumps(rows, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        result = runner.run_batch({"requests": rows})
        self.assertEqual(result, {"results": list(map(ranking, rows)), "workers": 4,
                                  "request_hash": hashlib.sha256(encoded.encode()).hexdigest()})
        self.assertEqual(self.child.call_count, 4)

    def test_empty_batch(self):
        self.assertEqual(runner.run_batch({"requests": []}), {
            "workers": 0, "results": [], "request_hash": hashlib.sha256(b"[]").hexdigest(),
        })
        self.gate.assert_not_called()

    def test_cli_returns_one_object_with_ordered_arms(self):
        row = request(0)
        expected = ranking(row)
        self.child.return_value.stdout = json.dumps(dict(reversed(expected.items()))).encode() + b"\n"
        with (patch.object(sys, "argv", ["runner"]),
              patch.object(sys, "stdin", io.StringIO(json.dumps({"requests": [row]}))),
              patch.object(sys, "stdout", io.StringIO()) as stdout):
            runner.main()
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["workers"], 1)
        self.assertEqual(result["results"], [expected])
        self.assertEqual(list(result["results"][0]), list(expected))
        self.gate.assert_called_once_with()

    def test_rejects_bad_requests_before_dispatch(self):
        row = request(0)
        passage = row["passages"][0]
        for update in ({"gold": []}, {"question": 1}, {"passages": [{**passage, "label": 1}]},
                       {"passages": [passage, passage]}, {"prefix": ["unknown"]},
                       {"prefix": ["01", "01"]}, {"limit": True}, {"limit": 0}, {"limit": -1}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                runner.run_batch({"requests": [row, {**row, **update}]})
        for packet in ([], {"requests": {}}, {"requests": [row], "command": "other"}):
            with self.assertRaises(ValueError):
                runner.run_batch(packet)
        self.gate.assert_not_called()
        self.child.assert_not_called()

    def test_validates_every_arm_against_its_request(self):
        row = request(0)
        good = ranking(row)
        for arm in good:
            for ids in ([], ["1", "01"], ["01", "01"], ["01", "p/1"], ["01", "1", "p/0"],
                        ["01", 1], "01"):
                self.child.return_value.stdout = json.dumps({**good, arm: ids}).encode()
                with self.subTest(arm=arm, ids=ids), self.assertRaises(ValueError):
                    runner.run_batch({"requests": [row]})
        for result in ({}, {**good, "baseline": []}, {**good, "hits": {}}):
            self.child.return_value.stdout = json.dumps(result).encode()
            with self.assertRaises(ValueError):
                runner.run_batch({"requests": [row]})

    def test_cli_never_prints_partial_results(self):
        packet = json.dumps({"requests": [request(0)] * 2})
        line = json.dumps(ranking(request(0))).encode() + b"\n"
        for failure in (b"", b"bad\n", line * 2, subprocess.TimeoutExpired("kg", 90),
                        subprocess.CalledProcessError(1, "kg")):
            self.child.side_effect = [subprocess.CompletedProcess([], 0, stdout=line),
                                      subprocess.CompletedProcess([], 0, stdout=failure)
                                      if isinstance(failure, bytes) else failure]
            with (self.subTest(failure=failure), patch.object(sys, "argv", ["runner"]),
                  patch.object(sys, "stdin", io.StringIO(packet)),
                  patch.object(sys, "stdout", io.StringIO()) as stdout,
                  self.assertRaises(SystemExit) as error):
                runner.main()
            self.assertTrue(error.exception.code)
            self.assertEqual(stdout.getvalue(), "")

    def test_development_only_and_no_command_overrides(self):
        for env in ({"NODE_ENV": "production"}, {"NOX_DEPLOY_LEARNING": "1"}):
            with patch.dict(os.environ, env), self.assertRaisesRegex(ValueError, "development"):
                runner.run_batch({"requests": [request(0)]})
        with patch.object(sys, "argv", ["runner", "/bin/sh"]), self.assertRaises(SystemExit):
            runner.main()
        self.child.assert_not_called()


class BinaryTests(unittest.TestCase):
    def test_rejects_scripts_and_symlinks(self):
        with TemporaryDirectory() as directory:
            path = Path(directory).resolve() / "transfer_rank"
            with patch.object(runner, "KG_BINARY", path):
                path.write_bytes(b"#!/bin/sh\n")
                path.chmod(0o700)
                with self.assertRaisesRegex(ValueError, "native"):
                    runner.check_binary()
                path.unlink()
                path.symlink_to(sys.executable)
                with self.assertRaisesRegex(ValueError, "symlinks"):
                    runner.check_binary()


if __name__ == "__main__":
    unittest.main()
