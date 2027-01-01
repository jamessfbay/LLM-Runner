import json
from pathlib import Path
import subprocess
from tempfile import TemporaryFile
import unittest
from unittest.mock import patch

from tools import branch_review as subject


class BranchReview(unittest.TestCase):
    def test_rejected_edits_require_contiguous_history(self):
        record = dict(year=2023, seed=7, feedback=None, chain="abc",
                      arms={"branch": dict(verdict="hold", program=[0, 22])})
        self.assertEqual(subject.history([record], 7, 2024), ([[0, 22]], "abc"))
        for seed, year in [(17, 2024), (7, 2025)]:
            with self.assertRaisesRegex(ValueError, "missing history"):
                subject.history([record], seed, year)
        with self.assertRaisesRegex(ValueError, "broken feedback"):
            subject.history([dict(record, feedback="extra")], 7, 2024)
        record["arms"]["branch"]["verdict"] = "replicate"
        with self.assertRaisesRegex(ValueError, "replication needed"):
            subject.history([record], 7, 2024)

    def test_missing_or_extra_search_nodes(self):
        starts = {(0, op): 1 for op in range(1, 25)}
        self.assertEqual(subject.reconstruct(starts, 2, set(), 1), [0])
        with self.assertRaisesRegex(ValueError, "unexpected expansion"):
            subject.reconstruct(starts, 2, {1}, 1)
        del starts[(0, 1)]
        with self.assertRaisesRegex(ValueError, "missing expansion"):
            subject.reconstruct(starts, 2, set(), 1)

    def test_duplicate_or_nonfinite(self):
        node = dict(op=1, prefix=[0], loss=[1, 2, 3])
        for search in [[node, node], [dict(node, loss=[1, 2, float("nan")])]]:
            with self.assertRaises(ValueError):
                subject.check_search(dict(rejected=[]), "greedy", dict(width=1, search=search))

    def test_failure_charges_cpu_and_closes_journal_entry(self):
        spent = dict(branch=0)
        for error in [subprocess.TimeoutExpired("worker", 30), ValueError("audit")]:
            with TemporaryFile() as log, patch.object(subject, "attempt", side_effect=error), \
                    patch.object(subject.runner, "cpu", side_effect=[1, 501]):
                prior = spent["branch"]
                with self.assertRaises(type(error)):
                    subject.measured(log, {"seed": 7}, spent, "branch")
                log.seek(0)
                start, end = map(json.loads, log)
                self.assertEqual([start["status"], end["status"]], ["started", "failed"])
                self.assertGreaterEqual(spent["branch"], prior+500)
                self.assertEqual(spent["branch"], end["cumulative_us"])

    def test_exhaustion_never_returns_success(self):
        with TemporaryFile() as log, patch.object(subject, "attempt", return_value={"hits": 10}):
            with self.assertRaisesRegex(ValueError, "over_budget"):
                subject.measured(log, {}, {"greedy": subject.limit+1}, "greedy")
