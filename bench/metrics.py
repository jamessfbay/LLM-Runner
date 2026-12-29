import json
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from time import perf_counter


def measure(name, call, count, concurrency=1):
    if count < 1 or concurrency < 1:
        raise ValueError("positive sample size and concurrency required")

    def timed(i):
        start = perf_counter()
        call(i)
        return (perf_counter() - start) * 1000

    start = perf_counter()
    if concurrency == 1:
        samples = list(map(timed, range(count)))
    else:
        with ThreadPoolExecutor(concurrency) as pool:
            samples = list(pool.map(timed, range(count)))
    total = perf_counter() - start
    samples.sort()
    print(json.dumps(dict(name=name, n=count, concurrency=concurrency,
                          p50_ms=round(samples[ceil(count * .5) - 1], 4),
                          p95_ms=round(samples[ceil(count * .95) - 1], 4),
                          turns_per_s=round(count / total, 2))), flush=True)
