import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import dev_probe_runner as runner


def request(i):
    return {"question": str(i), "pre_text": ["one\ntwo"], "post_text": [], "table": [["a"]]}


class ProbeTests(unittest.TestCase):
    def test_parallel_ndjson_preserves_order_and_duplicates(self):
        rows = [request(i) for i in range(10)] + [request(0)]
        ready = Barrier(4, timeout=5)

        def fake(payload):
            self.assertTrue(payload.endswith(b"\n"))
            part = [json.loads(line) for line in payload.splitlines()]
            ready.wait()
            return b"".join(json.dumps({"id": r["question"]}).encode() + b"\n" for r in part)

        self.assertEqual(runner.run_batch(rows, fake), {
            "observations": [{"id": row["question"]} for row in rows], "workers": 4,
        })

    def test_validates_all_requests_before_dispatch(self):
        worker = Mock()
        self.assertEqual(runner.run_batch([], worker), {"observations": [], "workers": 0})
        for bad in ({}, [None], [request(0), {**request(1), "gold": []}],
                    [{**request(2), "table": ["not a row"]}]):
            with self.assertRaises(ValueError):
                runner.run_batch(bad, worker)
        worker.assert_not_called()

    def test_rejects_compensating_count_errors(self):
        def fake(payload):
            return b"" if json.loads(payload)["question"] == "0" else b"{}\n{}\n"

        with self.assertRaisesRegex(ValueError, "count mismatch"):
            runner.run_batch([request(0), request(1)], fake)

    def test_no_partial_stdout_on_failure(self):
        rows = json.dumps([request(0), request(1)])
        for failure in (b"invalid\n", b"null\n", b"", b'{"score":NaN}\n',
                        subprocess.TimeoutExpired("kg", 90), subprocess.CalledProcessError(1, "kg")):
            with (self.subTest(failure=failure), patch.object(sys, "argv", ["runner", "kg"]),
                  patch.object(sys, "stdin", io.StringIO(rows)),
                  patch.object(sys, "stdout", io.StringIO()) as stdout,
                  patch.object(runner, "check_binary"),
                  patch.object(runner, "invoke", side_effect=[b"{}\n", failure])):
                with self.assertRaises(SystemExit) as error:
                    runner.main()
                self.assertTrue(error.exception.code)
                self.assertEqual(stdout.getvalue(), "")

    def test_binary_gate_rejects_scripts_links_and_other_paths(self):
        with TemporaryDirectory() as directory:
            binary = Path(directory).resolve() / "dev_evidence_batch"
            with patch.object(runner, "KG_BINARY", binary):
                with self.assertRaises(ValueError):
                    runner.check_binary(sys.executable)
                binary.write_bytes(b"#!/bin/sh\n")
                binary.chmod(0o700)
                with self.assertRaisesRegex(ValueError, "native"):
                    runner.check_binary(binary)
                binary.unlink()
                binary.symlink_to(sys.executable)
                with self.assertRaisesRegex(ValueError, "symlinks"):
                    runner.check_binary(binary)

    def test_isolated_child_and_single_response(self):
        with (patch.dict(os.environ, {"UNRELATED_SECRET": "private"}, clear=True),
              patch.object(sys, "argv", ["runner", str(runner.KG_BINARY)]),
              patch.object(sys, "stdin", io.StringIO(json.dumps([request(0)]))),
              patch.object(sys, "stdout", io.StringIO()) as stdout,
              patch.object(runner, "check_binary") as gate,
              patch.object(subprocess, "run") as run):
            run.return_value.stdout = b'{"ranked":[]}\n'
            runner.main()
            gate.assert_called_once_with(str(runner.KG_BINARY))
            self.assertEqual(json.loads(stdout.getvalue()), {"observations": [{"ranked": []}], "workers": 1})
            run.assert_called_once_with(
                [runner.KG_BINARY], input=(json.dumps(request(0), separators=(",", ":")) + "\n").encode(),
                stdout=subprocess.PIPE, check=True, timeout=90,
                env={"PATH": os.defpath, "LANG": "C", "RAYON_NUM_THREADS": "1"},
            )


if __name__ == "__main__":
    unittest.main()
