"""Bounded, offline execution of independent local verification checks."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from copy import deepcopy


def run_batch(items, check, workers=3):
    """Check isolated copies of items and return results in input order.

    Inputs must be a nonempty list of dicts with unique, nonempty string
    ``case`` values. ``check`` must be callable and workers an integer 1..6
    (excluding bool). Each check must return a dict with its original case.
    Invalid inputs/results raise ValueError; checker exceptions propagate.
    No partial results are returned. On failure pending work is cancelled;
    already running checks finish before this function exits.
    """
    if type(workers) is not int or not 1 <= workers <= 6:
        raise ValueError("workers must be an integer from 1 to 6")
    if not callable(check):
        raise ValueError("check must be callable")
    if not isinstance(items, list) or not items:
        raise ValueError("items must be a nonempty list")
    cases = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("each item must be a dict")
        case = item.get("case")
        if not isinstance(case, str) or not case:
            raise ValueError("each case must be a nonempty string")
        if case in seen:
            raise ValueError("duplicate case: " + case)
        seen.add(case)
        cases.append(case)

    # Copy every item before starting any checker, including nested data.
    copies = [deepcopy(item) for item in items]
    results = [None] * len(items)
    executor = ThreadPoolExecutor(max_workers=workers)
    pending = {}
    next_index = 0
    try:
        while next_index < len(copies) or pending:
            while next_index < len(copies) and len(pending) < workers:
                future = executor.submit(check, copies[next_index])
                pending[future] = next_index
                next_index += 1
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                index = pending.pop(future)
                result = future.result()
                if not isinstance(result, dict) or result.get("case") != cases[index]:
                    raise ValueError("check result must be a dict matching case " + cases[index])
                results[index] = result
    finally:
        for future in pending:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
    return results
