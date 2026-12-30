import unittest

from tools.decision_pool import run


class DecisionPoolTests(unittest.TestCase):
    def test_isolation_and_order(self):
        items = [{"case": str(i)} for i in range(4)]

        def check(item):
            i = int(item["case"])
            if i == 0:
                raise TimeoutError("secret")
            if i == 1:
                raise RuntimeError("secret")
            return dict(item, status="ok", production_authorized=(i == 2), data=42)

        out = run(items, check)
        self.assertEqual([x["case"] for x in out], ["0", "1", "2", "3"])
        self.assertEqual([x.get("error") for x in out],
                         ["timeout", "check_failed", "invalid_result", None])
        self.assertNotIn("secret", str(out))
        self.assertTrue(all(not x["production_authorized"] for x in out))
        self.assertEqual(out[-1]["data"], 42)

    def test_duplicate_not_executed(self):
        called = []
        with self.assertRaises(ValueError):
            run([{"case": "x"}] * 2, called.append)
        self.assertFalse(called)
