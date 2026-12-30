import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"bench"))
from scoped_batch import ScopedRanker, rank_parallel


class ScopedTests(unittest.TestCase):
    def setUp(self):
        self.grant = ("tenant", "workspace", "user", "r1")
        self.worker = ScopedRanker(lambda: self.grant, capacity=2)

    @staticmethod
    def predict(inputs):
        return [[q] for q in inputs]

    def test_changed_inputs_only(self):
        first, n = self.worker.rank("v1", ["x","x","y"], self.predict)
        self.assertEqual(n,2)
        first[0].append("mutated")
        self.assertEqual(self.worker.rank("v1", ["x","z"], self.predict), ([["x"],["z"]],1))
        self.assertEqual(self.worker.rank("v2", ["x"], self.predict)[1],1)

    def test_revocation_and_namespace(self):
        self.worker.rank("v1", ["x"], self.predict)
        self.grant = ("tenant", "workspace", "user", "r2")
        self.assertEqual(self.worker.rank("v1", ["x"], self.predict)[1],1)
        self.grant = None
        with self.assertRaises(PermissionError):
            self.worker.rank("v1", ["x"], self.predict)
        self.assertFalse(self.worker.cache)

    def test_changed_during_run(self):
        def revoke(inputs):
            self.grant = ("tenant", "workspace", "user", "r3")
            return self.predict(inputs)
        with self.assertRaises(PermissionError):
            self.worker.rank("v1", ["x"], revoke)
        self.assertFalse(self.worker.cache)

    def test_failed_batch_does_not_commit_partial_results(self):
        with self.assertRaises(ValueError):
            self.worker.rank("v1", ["x","y"], lambda xs: [["x"]])
        self.assertFalse(self.worker.cache)

    def test_parallel_preserves_order_and_checks_each_shard(self):
        batch = list(range(259))
        self.assertEqual(rank_parallel(batch,self.predict),self.predict(batch))
        with self.assertRaises(ValueError):
            rank_parallel(batch,lambda part: [] if 73 in part else self.predict(part))
