import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import repair_run as runner


SOURCE = ROOT.parent / "PERFIT-Bench/data/validate-even-dimensions-with-codec.ts"
# Raw source, proposed and revised hashes from PERFIT-Bench/results/repair.json.
HASHES = {
    "unchanged": "603db4dcbf410ab3b11affc4c783716ea65865e2d911628aadef556d4705b825",
    "scaled_even": "431f269e9ae662d3a2896c890aaef48d0a8de8c32604b48ce3169a77ac872590",
    "always_even": "ad62d952c9e995902247b5969338d4e1f3f82c6462c3f5463ef3592d2a7e3fe0",
}


def cli(payload, *args):
    return subprocess.run(
        [sys.executable, "-I", runner.__file__, *args], input=payload,
        capture_output=True, text=True, timeout=50,
    )


class RepairTests(unittest.TestCase):
    def setUp(self):
        self.request = {"source": SOURCE.read_bytes().decode(), "strategy": "unchanged",
                        "source_sha256": HASHES["unchanged"]}

    def test_real_compiler_and_exact_reference_edits(self):
        compiled = set()
        for strategy, expected in HASHES.items():
            with self.subTest(strategy=strategy):
                proc = cli(json.dumps({**self.request, "strategy": strategy}))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                result = json.loads(proc.stdout)
                self.assertEqual(set(result), {"strategy", "source_sha256", "candidate",
                                              "candidate_sha256", "compiled_sha256",
                                              "compiled", "compiler"})
                self.assertEqual(result["strategy"], strategy)
                self.assertEqual(result["source_sha256"], HASHES["unchanged"])
                self.assertEqual(hashlib.sha256(result["candidate"].encode()).hexdigest(), expected)
                self.assertEqual(result["candidate_sha256"], expected)
                self.assertIs(result["compiled"], True)
                self.assertRegex(result["compiler"], r"^\d+\.\d+\.\d+")
                self.assertRegex(result["compiled_sha256"], "^[0-9a-f]{64}$")
                compiled.add(result["compiled_sha256"])
        self.assertEqual(len(compiled), 3)

    def test_bad_inputs_never_start_node(self):
        changed = self.request["source"] + "\n"
        with patch.object(subprocess, "run") as invoke:
            for update in ({"source": changed}, {"source_sha256": "0" * 64},
                           {"source": changed, "source_sha256": hashlib.sha256(changed.encode()).hexdigest()},
                           {"source": None}, {"strategy": "other"}, {"strategy": []}, {"args": []}):
                with self.subTest(fields=list(update)), self.assertRaises(ValueError):
                    runner.run({**self.request, **update})
            for env in ({"NODE_ENV": "production"}, {"NOX_DEPLOY_LEARNING": "1"}):
                with patch.dict(os.environ, env), self.assertRaisesRegex(ValueError, "development"):
                    runner.run(self.request)
            invoke.assert_not_called()

    def test_cli_errors_have_no_stdout(self):
        good = json.dumps(self.request)
        for payload, args in ((good, ["--help"]), (good + good, []),
                              ('{"strategy":"unchanged",' + good[1:], []), (" " * 65537, [])):
            proc = cli(payload, *args)
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(proc.stdout)
            self.assertTrue(proc.stderr)

    def test_strict_build_rejects_incompatible_declaration(self):
        with patch.dict(runner.STUBS, {"truthy": "export declare function truthy(x: number): boolean;"}):
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                runner.run(self.request)
        self.assertIn(b"error TS", failure.exception.stdout)

    def test_wrong_node_and_timeout_clean_up(self):
        with patch.object(subprocess, "run") as invoke:
            invoke.return_value.stdout = b"v22.0.0"
            with self.assertRaisesRegex(ValueError, "Node 24"):
                runner.run(self.request)
            invoke.side_effect = subprocess.TimeoutExpired("node", 15)
            with self.assertRaises(subprocess.TimeoutExpired):
                runner.run(self.request)
            for call in invoke.call_args_list:
                self.assertFalse(call.kwargs["cwd"].exists())
                self.assertEqual(call.kwargs["timeout"], 15)
                self.assertNotIn("NODE_OPTIONS", call.kwargs["env"])


if __name__ == "__main__":
    unittest.main()
