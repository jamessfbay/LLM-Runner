"""Recheck a precommitted Go repair panel with the sibling CTOLoop verifier."""

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from repair_pool import run_batch
    from repair_run import unique_fields
else:
    from .repair_pool import run_batch
    from .repair_run import unique_fields


VERIFIER = (Path(__file__).resolve().parents[2]
            / "CTOLoopRust-go-release/tools/repair_pair.py")
MAX_BYTES = 8 * 1024 * 1024
ROLES = ("baseline", "candidate")


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def recheck(item):
    packet = item["packet"]
    data = encode(packet)
    if len(data) > 2 * 1024 * 1024:
        raise ValueError("pair too large")
    proc = subprocess.run(
        [sys.executable, "-I", "-B", VERIFIER], input=data, capture_output=True,
        check=True, timeout=10, env={"PATH": os.defpath, "LANG": "C"},
    )
    result = json.loads(proc.stdout.decode("utf-8"), object_pairs_hook=unique_fields)
    if (not isinstance(result, dict)
            or result.keys() != {"case", "packet_sha256", *ROLES, "regression_tests",
                                 "production_authorized", "release_authorized"}
            or result["packet_sha256"] != sha256(data).hexdigest()
            or result["release_authorized"] is not False
            or result["production_authorized"] is not False
            or not isinstance(result["regression_tests"], list) or not result["regression_tests"]):
        raise ValueError("invalid independent recheck")
    for role in ROLES:
        receipt = result[role]
        expected = packet[role].copy()
        expected["test_sha256"] = sha256(encode(expected.pop("test"))).hexdigest()
        if (not isinstance(receipt, dict) or type(receipt.get("passed")) is not bool
                or encode(receipt) != encode(dict(expected, passed=receipt["passed"]))):
            raise ValueError("unbound arm receipt")
    return result


def evaluate(panel, manifest_sha256):
    if os.getenv("NODE_ENV", "").strip().lower() == "production" or os.getenv("NOX_DEPLOY_LEARNING") == "1":
        raise ValueError("development only")
    if not isinstance(panel, dict) or panel.keys() != {"manifest", "pairs"}:
        raise ValueError("expected manifest and pairs")
    manifest, pairs = panel["manifest"], panel["pairs"]
    if (not isinstance(manifest, dict) or manifest.keys() != {"plan", "tasks"}
            or sha256(encode(manifest)).hexdigest() != manifest_sha256):
        raise ValueError("unbound manifest")
    tasks = manifest["tasks"]
    if (not isinstance(tasks, list) or not 1 <= len(tasks) <= 32
            or not isinstance(pairs, list) or len(pairs) != len(tasks)
            or len(encode(panel)) > MAX_BYTES):
        raise ValueError("invalid panel size")
    if VERIFIER.resolve(strict=True) != VERIFIER or not VERIFIER.is_file():
        raise ValueError("expected local CTOLoop verifier without symlinks")

    items, seen = [], set()
    for task, pair in zip(tasks, pairs):
        if (not isinstance(task, dict) or not isinstance(pair, dict)
                or pair.keys() != {"case", "controls", *ROLES} or pair["case"] != task.get("case")):
            raise ValueError("misaligned pair")
        for role in ROLES:
            arm = pair[role]
            if (not isinstance(arm, dict) or arm.get("assisted") is not False
                    or not isinstance(arm.get("run_id"), str) or arm["run_id"] in seen):
                raise ValueError("assisted, missing or duplicate run")
            seen.add(arm["run_id"])
        packet = {"plan": manifest["plan"], "task": task, "controls": pair["controls"],
                  **{role: pair[role] for role in ROLES}}
        items.append({"case": pair["case"], "packet": packet})

    receipts = run_batch(items, recheck, workers=2)
    wins = sum(row["candidate"]["passed"] and not row["baseline"]["passed"] for row in receipts)
    losses = sum(row["baseline"]["passed"] and not row["candidate"]["passed"] for row in receipts)
    return {"manifest_sha256": manifest_sha256, "receipts": receipts,
            "wins": wins, "losses": losses, "ties": len(receipts) - wins - losses,
            "production_authorized": False, "release_authorized": False}


def main():
    try:
        if len(sys.argv) != 2:
            raise ValueError("expected frozen manifest SHA-256")
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("panel too large")
        panel = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
        print(encode(evaluate(panel, sys.argv[1])).decode("ascii"))
    except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError) as exc:
        sys.exit(f"paired_repair: {exc}")


if __name__ == "__main__":
    main()
