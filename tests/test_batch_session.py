import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"bench"))
from batch_session import BatchSession, ReportBatch, encode, sha256


class BatchTests(unittest.TestCase):
    def test_multiple_calls_and_fail_closed(self):
        cmd = [sys.executable, "-u", "-c",
               'import sys\nfor line in sys.stdin: print(line.strip())']
        with BatchSession(cmd) as session:
            self.assertEqual(session.call({"id":1}),{"id":1})
            self.assertEqual(session.call({"id":2}),{"id":2})
            with self.assertRaises(ValueError):
                session.call({"error":"failed"})
            with self.assertRaises(RuntimeError):
                session.call({"id":3})

    def test_timeout_retires_worker(self):
        with BatchSession([sys.executable,"-c","import time;time.sleep(10)"],timeout=.1) as session:
            with self.assertRaises(TimeoutError):
                session.call({})
            self.assertIsNotNone(session.proc.poll())

    def test_snapshot_and_reference_binding(self):
        pages = [[{"id":"p","text":"one"}],[{"id":"q","text":"two"}]]
        key = sha256(encode(pages)).hexdigest()
        worker = Mock()
        worker.call.return_value = dict(pages=2,snapshot=key)
        service = ReportBatch(worker,pages)
        for response in (dict(snapshot=key,ranks=[["q"]]),dict(snapshot="bad",ranks=[["p"]]),
                         dict(snapshot=key,ranks=[]),dict(snapshot=key,ranks=[["p","p"]])):
            worker.call.return_value = response
            with self.assertRaises(ValueError):
                service.rank([(0,"test")])
        worker.call.return_value = dict(snapshot=key,ranks=[["p"]])
        self.assertEqual(service.rank([(0,"test")]),[["p"]])
