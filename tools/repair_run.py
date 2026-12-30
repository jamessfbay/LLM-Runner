"""Compile a development-only, pinned Remotion repair without executing it."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


PIN = "603db4dcbf410ab3b11affc4c783716ea65865e2d911628aadef556d4705b825"
STRATEGIES = ("unchanged", "scaled_even", "always_even")
TSC = Path(__file__).resolve().parents[2] / "NOX/node_modules/typescript/bin/tsc"
ENTRY = "validate-even-dimensions-with-codec"
STUBS = {
    "codec": """export type Codec = 'h264' | 'h264-mkv' | 'h264-ts' | 'h265'
        | 'vp8' | 'vp9' | 'prores';""",
    "log-level": "export type LogLevel = 'verbose' | 'info' | 'warn' | 'error';",
    "logger": """import type {LogLevel} from './log-level';
        export declare const Log: {
            verbose(options: {indent: boolean; logLevel: LogLevel}, message: string): void;
        };""",
    "truthy": "export declare function truthy<T>(value: T): boolean;",
}


def unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON field")
    return obj


def edit(source, strategy):
    if strategy == "unchanged":
        return source
    # Preserve the exact insertion and whitespace of PERFIT-Bench/repair.mjs.
    marker = "const displayName ="
    if source.count(marker) != 1:
        raise ValueError("unexpected repair site")
    guard = "if (scale !== 1) " if strategy == "scaled_even" else ""
    block = """{
    if (actualWidth > 1 && actualWidth % 2 === 1) actualWidth -= 1;
    if (actualHeight > 1 && actualHeight % 2 === 1) actualHeight -= 1;
  }
  """
    return source.replace(marker, guard + block + marker, 1)


def compile_candidate(candidate):
    node = shutil.which("node")
    if not node:
        raise ValueError("Node 24 required on PATH")
    node = Path(node).resolve(strict=True)
    if TSC.resolve(strict=True) != TSC or not TSC.is_file():
        raise ValueError("expected local TypeScript compiler without symlinks")

    with TemporaryDirectory(prefix="repair-run-") as tmp:
        root = Path(tmp)

        def invoke(*args):
            result = subprocess.run(
                [node, *args], cwd=root, env={"LANG": "C", "PATH": os.defpath},
                stdin=subprocess.DEVNULL, capture_output=True, timeout=15, check=True,
            )
            return result.stdout.decode("utf-8").strip()

        if not invoke("--version").startswith("v24."):
            raise ValueError("Node 24 required on PATH")
        version = invoke(TSC, "--version").removeprefix("Version ")
        if not version:
            raise ValueError("missing TypeScript version")
        for name, stub in STUBS.items():
            (root / f"{name}.d.ts").write_text(stub, encoding="utf-8")
        (root / f"{ENTRY}.ts").write_bytes(candidate)
        invoke(TSC, "--strict", "--noEmitOnError", "--target", "ES2022",
               "--module", "commonjs", "--lib", "ES2022", "--typeRoots", "./types",
               "--outDir", "out", f"{ENTRY}.ts")
        emitted = (root / "out" / f"{ENTRY}.js").read_bytes()
        if not emitted:
            raise ValueError("empty compiled entry")
        return version, hashlib.sha256(emitted).hexdigest()


def run(packet):
    if os.getenv("NODE_ENV", "").strip().lower() == "production" or os.getenv("NOX_DEPLOY_LEARNING") == "1":
        raise ValueError("development only")
    if not isinstance(packet, dict) or packet.keys() != {"source", "strategy", "source_sha256"}:
        raise ValueError("expected source, strategy and source_sha256")
    source, strategy = packet["source"], packet["strategy"]
    if strategy not in STRATEGIES:
        raise ValueError("unknown repair strategy")
    if (not isinstance(source, str) or packet["source_sha256"] != PIN
            or hashlib.sha256(source.encode("utf-8")).hexdigest() != PIN):
        raise ValueError("expected pinned Remotion source and checksum")
    candidate = edit(source, strategy)
    data = candidate.encode("utf-8")
    version, compiled_hash = compile_candidate(data)
    return {
        "strategy": strategy, "source_sha256": PIN, "candidate": candidate,
        "candidate_sha256": hashlib.sha256(data).hexdigest(),
        "compiled_sha256": compiled_hash, "compiled": True, "compiler": version,
    }


def main():
    if len(sys.argv) != 1:
        sys.exit("usage: python3 -I tools/repair_run.py")
    try:
        raw = sys.stdin.buffer.read(65537)
        if len(raw) > 65536:
            raise ValueError("request exceeds 64 KiB")
        packet = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
        print(json.dumps(run(packet), separators=(",", ":")))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"repair_run: {error}")


if __name__ == "__main__":
    main()
