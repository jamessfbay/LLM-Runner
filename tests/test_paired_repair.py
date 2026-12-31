"""Exercise Runner and the sibling CTOLoop checker without running any model."""

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from tools import paired_repair as runner


def digest(value):
    return sha256(runner.encode(value)).hexdigest()


def events(outcome):
    return {"exit": int(outcome == "fail"), "log": "\n".join(
        json.dumps({"Package": "example.org/repo", "Action": action, **data})
        for action, data in [("start", {}), ("run", {"Test": "TestOne"}),
                             (outcome, {"Test": "TestOne"}), (outcome, {})])}


def panel(verifier):
    common = dict(snapshot_sha256="1" * 64, scope="example/repo", model="offline",
                  verifier_sha256=verifier, budget=dict(calls=1, tokens=100, elapsed_ms=1000))
    plan = dict(common, baseline_policy_sha256="2" * 64, candidate_policy_sha256="3" * 64)
    tasks, pairs = [], []
    for case, before, after in [("win", "fail", "pass"), ("loss", "pass", "fail"),
                                ("tie", "pass", "pass")]:
        controls = dict(original=events("pass"), regression=events("fail"))
        tasks.append(dict(case=case, package=".", controls_sha256=digest(controls)))
        pair = dict(case=case, controls=controls)
        for role, status in [("baseline", before), ("candidate", after)]:
            pair[role] = dict(common, case=case, role=role, run_id=role + case, assisted=False,
                              usage=dict(common["budget"]), artifact_sha256=digest([case, role]),
                              policy_sha256=plan[role + "_policy_sha256"], test=events(status))
        pairs.append(pair)
    return dict(manifest=dict(plan=plan, tasks=tasks), pairs=pairs)


class PanelTests(unittest.TestCase):
    def setUp(self):
        self.data = panel("f" * 64)
        self.pin = digest(self.data["manifest"])
        if not runner.VERIFIER.is_file():
            # Unit tests mock the subprocess and need only a regular path.
            local = patch.object(runner, "VERIFIER", Path(__file__).resolve())
            local.start()
            self.addCleanup(local.stop)

    def test_no_partial_or_assisted_panel(self):
        for change in ("missing", "duplicate", "reorder", "assisted", "unbound", "empty"):
            data = panel("f" * 64)
            pairs = data["pairs"]
            if change == "missing":
                pairs.pop()
            elif change == "duplicate":
                pairs[2]["baseline"]["run_id"] = pairs[0]["candidate"]["run_id"]
            elif change == "reorder":
                pairs.reverse()
            elif change == "assisted":
                pairs[1]["candidate"]["assisted"] = True
            elif change == "unbound":
                data["manifest"]["plan"]["model"] = "other"
            else:
                pairs.clear()
            with self.subTest(change=change), patch.object(runner, "recheck") as check:
                with self.assertRaises(ValueError):
                    runner.evaluate(data, self.pin)
                check.assert_not_called()

    def test_production_and_timeout(self):
        with patch.dict(os.environ, NODE_ENV="production"), self.assertRaises(ValueError):
            runner.evaluate(self.data, self.pin)
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("verify", 10)):
            with self.assertRaises(subprocess.TimeoutExpired):
                runner.evaluate(self.data, self.pin)

    @unittest.skipUnless(runner.VERIFIER.is_file(), "requires sibling CTOLoop checker")
    def test_cli_rechecks_each_arm_and_fails_closed(self):
        verifier = subprocess.check_output(
            [sys.executable, "-I", "-B", runner.VERIFIER, "--fingerprint"], text=True, timeout=5)
        data = panel(verifier.strip())
        cmd = [sys.executable, "-I", "-B", Path(runner.__file__), digest(data["manifest"])]

        def invoke(raw):
            return subprocess.run(cmd, input=raw, capture_output=True, timeout=15)

        raw = runner.encode(data)
        result = invoke(raw)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual([report[key] for key in ("wins", "losses", "ties")], [1, 1, 1])
        self.assertEqual([row["case"] for row in report["receipts"]], ["win", "loss", "tie"])
        self.assertIs(report["production_authorized"], False)
        self.assertIs(report["release_authorized"], False)
        data["pairs"][-1]["candidate"]["usage"]["tokens"] = 101
        for bad in (runner.encode(data), b'{"pairs":[],' + raw[1:]):
            result = invoke(bad)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
