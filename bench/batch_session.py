"""Serialized JSONL calls to a trusted, local read-only worker."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from threading import Lock
import subprocess


def encode(value):
    return json.dumps(value, allow_nan=False, separators=(",", ":")).encode()


class BatchSession:
    def __init__(self, command, timeout=60):
        self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.timeout = timeout
        self.lock = Lock()
        self.io = ThreadPoolExecutor(max_workers=1)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.proc.kill()
        self.proc.wait()
        self.io.shutdown()
        self.proc.stdin.close()
        self.proc.stdout.close()

    def _request(self, data):
        self.proc.stdin.write(data + b"\n")
        self.proc.stdin.flush()
        response = self.proc.stdout.readline()
        if not response:
            raise RuntimeError("Worker stopped without a response")
        return json.loads(response)

    def call(self, data):
        with self.lock:
            if self.proc.poll() is not None:
                raise RuntimeError("Worker unavailable")
            try:
                reply = self.io.submit(self._request, encode(data)).result(timeout=self.timeout)
                if not isinstance(reply,dict) or "error" in reply:
                    raise ValueError("Invalid response or worker rejected input")
                return reply
            except Exception:
                # A late reply must never become the next request's result.
                self.proc.kill()
                self.proc.wait()
                raise


class ReportBatch:
    """Questions select pages from one immutable, label-free worker snapshot."""
    def __init__(self, session, pages):
        self.session = session
        self.snapshot = sha256(encode(pages)).hexdigest()
        self.ids = [frozenset(row["id"] for row in page) for page in pages]
        if session.call(pages) != {"snapshot":self.snapshot,"pages":len(pages)}:
            raise ValueError("Page snapshot mismatch")

    def rank(self, questions):
        if not questions:
            return []
        if any(type(i) is not int or not 0 <= i < len(self.ids) or not isinstance(q,str)
               for i,q in questions):
            raise ValueError("Invalid question batch")
        reply = self.session.call({"snapshot":self.snapshot,"questions":questions})
        if reply.get("snapshot") != self.snapshot or not isinstance(reply.get("ranks"),list):
            raise ValueError("Response snapshot mismatch")
        for (i,_), ranking in zip(questions,reply["ranks"],strict=True):
            if (not isinstance(ranking,list) or len(ranking) > 5 or len(set(ranking)) != len(ranking)
                    or not self.ids[i].issuperset(ranking)):
                raise ValueError("Invalid passage ID or budget")
        return reply["ranks"]
