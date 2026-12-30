"""Local replay adapter for deterministic, side-effect-free ranking operations only."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from threading import Lock


def rank_parallel(inputs, run, *, workers=4, minimum=64):
    """Only for independent read-only calls. Preserve order and reject partial shards."""
    if not (type(workers) is int and 1 <= workers <= 16 and type(minimum) is int and minimum > 0):
        raise ValueError("Invalid shard settings")
    if not inputs:
        return []
    n = max(1, min(workers, len(inputs) // minimum))

    def checked(part):
        rows = run(part)
        if len(rows) != len(part):
            raise ValueError("Incomplete shard")
        return rows

    if n == 1:
        return checked(inputs)
    parts = [inputs[i*len(inputs)//n:(i+1)*len(inputs)//n] for i in range(n)]
    with ThreadPoolExecutor(max_workers=n) as pool:
        return [r for shard in pool.map(checked, parts) for r in shard]


class ScopedRanker:
    """One operator-owned worker. Resolve the live grant before and after every batch."""

    def __init__(self, resolve_grant, *, capacity=4096):
        if type(capacity) is not int or capacity <= 0:
            raise ValueError("Invalid cache capacity")
        self.resolve = resolve_grant
        self.capacity = capacity
        self.cache = OrderedDict()
        self.lock = Lock()

    def _grant(self):
        grant = self.resolve()
        if (not isinstance(grant, tuple) or len(grant) != 4
                or not all(isinstance(v, str) and v.strip() for v in grant)):
            self.cache.clear()
            raise PermissionError("Missing tenant, workspace, principal or grant revision")
        return grant

    def rank(self, revision, inputs, run):
        if not isinstance(revision, str) or not revision:
            raise ValueError("Engine and model revision required")
        with self.lock:
            grant = self._grant()
            keys, misses, values = [], {}, {}
            for item in inputs:
                data = json.dumps(item, allow_nan=False, separators=(",", ":")).encode()
                key = (grant, revision, hashlib.sha256(data).digest())
                keys.append(key)
                if key in self.cache:
                    self.cache.move_to_end(key)
                    values[key] = self.cache[key]
                else:
                    misses[key] = item
            if misses:
                for key, result in zip(misses, run(list(misses.values())), strict=True):
                    if (not isinstance(result, list) or
                            not all(isinstance(x, str) and x for x in result)
                            or len(set(result)) != len(result)):
                        raise ValueError("Invalid ranking")
                    values[key] = tuple(result)
            if self._grant() != grant:
                self.cache.clear()
                raise PermissionError("Authorization changed in flight")
            for key in misses:
                self.cache[key] = values[key]
            while len(self.cache) > self.capacity:
                self.cache.popitem(last=False)
            return [list(values[k]) for k in keys], len(misses)
