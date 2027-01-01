"""Time frozen requests on both implementations. Never pool seed outcomes."""
from hashlib import sha256
import json
import subprocess
from time import perf_counter_ns


def paired(binary, request, encode, review):
    data = encode(request)
    reference = None
    results = []
    for mode in ("reference","optimized","optimized","reference"):
        baseline = mode=="reference"
        command = [binary,"--reference"] if baseline else [binary]
        begin = perf_counter_ns()
        raw = subprocess.check_output(command,env={},input=data,timeout=45)
        after = perf_counter_ns()
        if reference is None:
            reference = raw
        if raw!=reference:
            raise ValueError("worker output differs")
        answer = json.loads(raw)
        start = perf_counter_ns()
        review.verify(request["train"],request["queries"],answer,encode,request["select"],reference=baseline)
        end = perf_counter_ns()
        results.append(dict(mode=mode,worker_ns=after-begin,review_ns=end-start))
    return dict(input=sha256(data).hexdigest(),output=sha256(encode(answer)).hexdigest(),runs=results)
