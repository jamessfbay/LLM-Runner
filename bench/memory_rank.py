"""Read-only MemShare batch adapter. One instance per trusted worker identity."""
import hashlib
import http.client
import json
from threading import Lock
from urllib.parse import urlsplit
from uuid import UUID

from scoped_batch import ScopedRanker


def reader(origin, token):
    """Use the full response, not view=content, to check workspace and versions."""
    url = urlsplit(origin)
    if (not url.hostname or url.username is not None or url.password is not None or
            url.path not in ("","/") or url.query or url.fragment):
        raise ValueError("Expected a trusted service origin")
    transport = http.client.HTTPSConnection
    if url.scheme == "http" and url.hostname in ("localhost","127.0.0.1","::1"):
        transport = http.client.HTTPConnection
    elif url.scheme != "https":
        raise ValueError("HTTPS required")

    def read(ids):
        secret = token()
        if not isinstance(secret,str) or not secret.strip():
            raise PermissionError("Missing worker credential")
        conn = transport(url.hostname, url.port, timeout=5)
        try:
            conn.request("POST","/v1/memories/batch-read",json.dumps({"ids":ids}),
                         {"Content-Type":"application/json","Authorization":"Bearer "+secret})
            response = conn.getresponse()
            if response.status != 200:
                raise PermissionError("Memory check unavailable or denied")
            return json.load(response)["items"]
        finally:
            conn.close()
    return read


class MemoryRanker:
    """Rank authorized passages. Never expose cached memory text to the caller."""
    def __init__(self, tenant, workspace, principal, read):
        self.scope = (tenant, str(UUID(workspace)), principal)
        self.read = read
        self.lock = Lock()
        self._grant = None
        self._worker = ScopedRanker(lambda: self._grant)

    def _fetch(self, ids):
        items = self.read(ids)
        if not isinstance(items,list) or [r["id"] for r in items] != ids or any(
                r["workspace_id"] != self.scope[1] or type(r["version"]) is not int
                or r["version"] < 1 or not isinstance(r["content"], str) for r in items):
            raise PermissionError("Missing or changed memory authority")
        return [(r["id"],r["version"],r["content"]) for r in items]

    def rank(self, ids, questions, revision, engine):
        ids = [str(UUID(k)) for k in ids]
        if not 1 <= len(ids) <= 100 or len(set(ids)) != len(ids):
            raise ValueError("Expected 1-100 distinct memory IDs")
        with self.lock:
            try:
                before = self._fetch(ids)
                version = hashlib.sha256(json.dumps(before).encode()).hexdigest()
                self._grant = (*self.scope, version)
                docs = [{"id":k,"text":text} for k,_,text in before]
                result, misses = self._worker.rank(revision, [(q, docs) for q in questions], engine)
                if any(not set(row).issubset(ids) for row in result) or self._fetch(ids) != before:
                    raise PermissionError("Invalid reference or changed memory snapshot")
                return result, misses
            except Exception:
                self._worker.cache.clear()
                raise
            finally:
                self._grant = None
