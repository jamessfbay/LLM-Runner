"""One local Orca self-hosted mock agent, one warm session and one continuous SSE stream."""
import argparse
from http.client import HTTPConnection
import json
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from metrics import measure


def benchmark(env_file, port, count):
    env = dict(line.split("=", 1) for line in env_file.read_text().splitlines()
               if line.startswith("ORCA_SELF_HOSTED_") and "=" in line)
    headers = {"x-api-key": env["ORCA_SELF_HOSTED_API_KEY"], "orca-beta": "true",
               "content-type": "application/json", "anthropic-beta": "managed-agents-2026-04-01"}
    client = HTTPConnection("127.0.0.1", port, timeout=60)
    stream = HTTPConnection("127.0.0.1", port, timeout=60)
    created = []

    def post(path, body):
        client.request("POST", path, json.dumps(body), headers)
        response = client.getresponse()
        raw = response.read()
        if response.status != 200:
            raise RuntimeError(f"{path}: {response.status} {raw[:200]}")
        return json.loads(raw)

    try:
        agent = post("/v1/agents", {
            "name": f"runner-bench-{uuid4().hex}", "model": {"provider": "mock", "id": "mock-1"},
            "system": "You are a deterministic mock agent.",
            "metadata": {"harness": "mock", "mode": "colocated"},
            "tools": [], "mcp_servers": [], "skills": [], "guardrail_ids": [],
        })
        created.append("/v1/agents/" + agent["id"])
        start = perf_counter()
        session = post("/v1/sessions", {"agent_id": agent["id"],
                                          "environment_id": env["ORCA_SELF_HOSTED_ENVIRONMENT_ID"]})
        created.append("/v1/sessions/" + session["id"])
        events = created[-1] + "/events"
        frames = None

        def turn(i):
            nonlocal frames
            text = f"runner benchmark {i}"
            post(events, {"events": [{"type": "user.message", "content": [{"type": "text", "text": text}]}],
                          "request_id": f"runner-{session['id']}-{i}"})
            if frames is None:
                stream.request("GET", events + "/stream?from_cursor=0",
                               headers={**headers, "accept": "text/event-stream"})
                frames = stream.getresponse()
                if frames.status != 200:
                    raise RuntimeError(f"SSE: {frames.status}")
            matched = False
            deadline = perf_counter() + 60
            while perf_counter() < deadline:
                line = frames.readline()
                if not line:
                    raise RuntimeError("SSE ended prematurely")
                if not line.startswith(b"data: "):
                    continue
                event = json.loads(line[6:])
                if event.get("type") == "agent.message":
                    matched = any(p.get("text") == "mock: " + text for p in event["content"])
                if event.get("type") == "agent.turn_completed":
                    if not matched:
                        raise RuntimeError("wrong turn output")
                    return
            raise TimeoutError("no terminal event")

        turn(-1)
        print(json.dumps({"orca_session_plus_first_ms": (perf_counter() - start) * 1000}), flush=True)
        measure("orca_warm", turn, count)
    finally:
        stream.close()
        for path in reversed(created):
            client.request("DELETE", path, headers=headers)
            response = client.getresponse()
            response.read()
            if response.status >= 400:
                print(f"Cleanup {path}: {response.status}")
        client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--samples", type=int, default=100)
    args = parser.parse_args()
    benchmark(args.env_file, args.port, args.samples)
