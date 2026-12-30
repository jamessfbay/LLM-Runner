"""Materialize an isolated, version-checked engineering test stack from local Git clones."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess

HERE = Path(__file__).resolve().parent
LOCK = HERE / "engineering.lock.json"
ROOT = HERE.parents[1]
RUST = {
    "NOX": ("integrations/engineering", "1.91.1", "debug/nox-engineering"),
    "CTOLoopRust": (".", "1.91.1", "release/ctoloop"),
    "LLM-Runner": (".", "1.91.1", "debug/runner-pairs"),
    "LLM-KG": (".", "1.98.0", "release/llm-kg"),
    "LLM-KEE": (".", "1.98.0", "release/llm-kee"),
    "LLM-MemShare": (".", "1.98.0", "release/llm-memshare"),
    "PERFITRSI": (".", "1.91.1", "release/rsi"),
}


def output(*args, cwd):
    return subprocess.check_output(args, cwd=cwd, text=True).strip()


def check(root, pins):
    if set(pins) != set(RUST) | {"LLM-CLAW"}:
        raise SystemExit("incomplete engineering lock")
    for name, commit in pins.items():
        tree = root / name
        if output("git", "rev-parse", "HEAD", cwd=tree) != commit:
            raise SystemExit(f"{name}: incorrect revision; abort before evaluation")
        dirty = output("git", "status", "--porcelain", "--ignore-submodules=none", cwd=tree)
        if dirty:
            raise SystemExit(f"{name}: dirty checkout; abort before evaluation")


def checkout(root, pins):
    root.mkdir(exist_ok=False)
    for name, commit in pins.items():
        dest = root / name
        # Local clones avoid disturbing developer branches or sharing mutable refs.
        subprocess.run(["git", "clone", "--quiet", "--local", "--no-checkout", str(ROOT/name), dest],
                       check=True)
        subprocess.run(["git", "checkout", "--quiet", "--detach", commit], cwd=dest, check=True)


def rust_build(root):
    for name, (folder, version, binary) in RUST.items():
        cwd = root / name / folder
        matches = [tc.split("-", 1)[0] for tc in output("rustup", "toolchain", "list", cwd=cwd).splitlines()
                   if tc.startswith(version+"-")]
        channel = version if matches else "stable"
        if output("rustc", "+"+channel, "-V", cwd=cwd).split()[1] != version:
            raise SystemExit(f"install Rust {version} for {name}")
        cmd = ["cargo", "+"+channel, "build", "--locked", "--bins"]
        if name == "CTOLoopRust":
            subprocess.run(cmd, cwd=cwd, check=True)
        if binary.startswith("release/"):
            cmd.append("--release")
        if name == "PERFITRSI":
            cmd.remove("--bins")
            cmd.extend(["--bin", "rsi"])
        if name == "LLM-MemShare":
            cmd.extend(["--config", 'profile.release.strip="none"'])
        subprocess.run(cmd, cwd=cwd, check=True)


def digest(path):
    with path.open("rb") as fd:
        return hashlib.file_digest(fd, "sha256").hexdigest()


def inventory(root, lock):
    paths = [root / n / d / "target" / b for n, (d, _, b) in RUST.items()]
    paths.extend([root / "CTOLoopRust/target/debug/ctoloop", root / "LLM-Runner/target/debug/llm-runner",
                  root / "LLM-CLAW/.venv/bin/llm-claw", root / "NOX/package-lock.json"])
    if output(root / "PERFITRSI/target/release/rsi", "--version", cwd=root) != "rsi " + lock["contracts"]["rsi"]:
        raise SystemExit("unexpected RSI runtime version")
    return {str(p.relative_to(root)): digest(p) for p in paths}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--checkout", action="store_true", help="create a new directory of pinned local clones")
    parser.add_argument("--build", action="store_true", help="build the Rust binaries")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--record", type=Path, help="record binary inventory to a NEW file outside the clones")
    group.add_argument("--test", type=Path, help="check a trusted inventory before both isolated test suites")
    args = parser.parse_args()
    root = args.directory.resolve()
    lock = json.loads(LOCK.read_bytes())
    pins = lock["revisions"]
    if args.checkout:
        checkout(root, pins)
    check(root, pins)
    if args.build:
        rust_build(root)
        check(root, pins)
    if args.record or args.test:
        report = dict(lock_sha256=digest(LOCK), stack=lock, artifacts=inventory(root, lock))
        if args.record:
            with args.record.open("x") as file:
                json.dump(report, file, indent=2)
        if args.test:
            if report != json.loads(args.test.read_bytes()):
                raise SystemExit("approval inventory mismatch; refusing to start tests")
            for cmd in [["tests/hosts.py"], ["tests/engineering.py", "--system"]]:
                subprocess.run(["python3", *cmd], cwd=root / "LLM-Runner", check=True)
    print("Checked eight pinned source revisions.")


if __name__ == "__main__":
    main()
