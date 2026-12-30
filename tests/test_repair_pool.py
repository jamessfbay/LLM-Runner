"""Offline tests for local verification scheduling."""

import threading
import unittest
from copy import deepcopy

from tools.repair_pool import run_batch


class RepairPoolTests(unittest.TestCase):
    def test_order_despite_reversed_completion(self):
        second_done = threading.Event()

        def check(item):
            if item["case"] == "first":
                self.assertTrue(second_done.wait(2))
            else:
                second_done.set()
            return {"case": item["case"], "verified": True}

        self.assertEqual(
            run_batch([{"case": "first"}, {"case": "second"}], check, 2),
            [{"case": "first", "verified": True},
             {"case": "second", "verified": True}],
        )

    def test_overlap_and_worker_limit(self):
        for workers in (1, 2, 3, 6):
            with self.subTest(workers=workers):
                barrier = threading.Barrier(workers)
                lock = threading.Lock()
                active = peak = 0

                def check(item):
                    nonlocal active, peak
                    with lock:
                        active += 1
                        peak = max(peak, active)
                    try:
                        barrier.wait(timeout=2)
                        # Keep the whole wave active until all have arrived.
                        barrier.wait(timeout=2)
                    finally:
                        with lock:
                            active -= 1
                    return item

                items = [{"case": str(i)} for i in range(workers * 2)]
                self.assertEqual(run_batch(items, check, workers), items)
                self.assertEqual(peak, workers)

    def test_invalid_inputs_never_call_check(self):
        calls = []

        def check(item):
            calls.append(item)
            return item

        invalid = [None, (), [], [{}], [None], [{"case": ""}],
                   [{"case": 1}], [{"case": "ok"}, {"case": "ok"}],
                   [{"case": "ok"}, {}]]
        for items in invalid:
            with self.subTest(items=items), self.assertRaises(ValueError):
                run_batch(items, check)
        for workers in (0, 7, -1, True, 2.0, "3", None):
            with self.subTest(workers=workers), self.assertRaises(ValueError):
                run_batch([{"case": "ok"}], check, workers)
        with self.assertRaises(ValueError):
            run_batch([{"case": "ok"}], None)
        self.assertEqual(calls, [])

    def test_nested_inputs_are_isolated(self):
        items = [{"case": "one", "data": {"values": [1]}}]
        original = deepcopy(items)

        def check(item):
            item["data"]["values"].append(2)
            return item

        result = run_batch(items, check)
        self.assertEqual(items, original)
        self.assertEqual(result[0]["data"]["values"], [1, 2])

    def test_failures_stop_unscheduled_work(self):
        for result in (None, [], {}, {"case": "wrong"}, RuntimeError("boom")):
            calls = []

            def check(item):
                calls.append(item["case"])
                item["case"] = "mutated"
                if isinstance(result, Exception):
                    raise result
                return result

            items = [{"case": str(i)} for i in range(5)]
            expected = RuntimeError if isinstance(result, Exception) else ValueError
            with self.subTest(result=result), self.assertRaises(expected):
                run_batch(items, check, workers=1)
            self.assertEqual(calls, ["0"])
            self.assertEqual(items, [{"case": str(i)} for i in range(5)])

    def test_mutating_case_cannot_rebind_result(self):
        def check(item):
            item["case"] = "different"
            return item

        with self.assertRaises(ValueError):
            run_batch([{"case": "original"}], check)

    def test_copy_failure_precedes_checks(self):
        class Uncopyable:
            def __deepcopy__(self, memo):
                raise RuntimeError("cannot isolate")

        calls = []
        with self.assertRaises(RuntimeError):
            run_batch([{"case": "one"}, {"case": "two", "data": Uncopyable()}],
                      lambda item: calls.append(item))
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
