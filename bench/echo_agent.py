"""External agent for Harbor's Docker benchmark, using Runner's loopback mock."""
import asyncio
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import tempfile
import uuid

from harbor.agents.base import BaseAgent


def echo(instruction):
    request = dict(protocol="llm-runner/v1", operation="propose", scope=["local"],
                   request_id=uuid.uuid4().hex, timeout_seconds=60, expected_model="mock-1",
                   prompt=instruction, output_schema=json.loads(os.environ["BENCH_SCHEMA"]))
    binding = hashlib.sha256(json.dumps(request).encode()).hexdigest()
    payload = dict(request=request, binding=binding, agent="mock", revision="1",
                   model="mock-1", mode="read_only", timeout_seconds=60)
    conn = HTTPConnection("127.0.0.1", int(os.environ["BENCH_PORT"]), timeout=60)
    try:
        conn.request("POST", "/mock", json.dumps(payload),
                     {"Content-Type": "application/json", "Idempotency-Key": binding})
        response = conn.getresponse()
        data = json.loads(response.read())
        if response.status != 200 or data["binding"] != binding or data["status"] != "returned":
            raise ValueError("invalid gateway reply")
        return json.dumps(data["reply"]["output"], separators=(",", ":"))
    finally:
        conn.close()


class Echo(BaseAgent):
    @staticmethod
    def name():
        return "echo-local"

    def version(self):
        return "1"

    async def setup(self, environment):
        pass

    async def run(self, instruction, environment, context):
        output = await asyncio.to_thread(echo, instruction)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "output.json"
            path.write_text(output)
            await environment.upload_file(path, "/app/output.json")
