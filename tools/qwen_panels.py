"""Offline verifier and exact-string panel runner for tools/qwen_logits.cpp."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import time


REPO = "Qwen/Qwen3-4B-GGUF"
FILENAME = "Qwen3-4B-Q8_0.gguf"
PROMPTS = "85fdd6c944e94499c4f48484a249378cc00127acb1a3928e8c767e148318068d"
FROZEN = "132d68f0930f42f4799c380c189c9b9d53a7dc9d530eb3d180b6e409b85f0584"
SMALL = "061b54daade076b5d3362dac252678d17da8c68f07560be70818cace6590cb1a"
SAMPLE = [0, 1, 2, 3, 4, 5, 71, 143, 0]


def check(ok, message):
    if not ok:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def save(path, value):
    data = json.dumps(value, allow_nan=False, separators=(",", ":")).encode() + b"\n"
    with path.open("xb") as f:
        f.write(data)
    check(path.read_bytes() == data, f"write mismatch: {path}")
    return hashlib.sha256(data).hexdigest()


def pin(folder):
    raw = (folder / "official.json").read_bytes()
    metadata = json.loads(raw)
    revision = metadata["sha"]
    check(metadata["id"] == REPO and re.fullmatch("[0-9a-f]{40}", revision),
          "expected official Qwen3-4B-GGUF revision")
    entry, = [row for row in metadata["siblings"] if row["rfilename"] == FILENAME]
    lfs = entry["lfs"]
    check(type(entry["size"]) is int and entry["size"] == lfs["size"] > 0 and
          re.fullmatch("[0-9a-f]{64}", lfs["sha256"]), "missing or inconsistent LFS pin")
    return {"repo": REPO, "revision": revision, "filename": FILENAME,
            "bytes": entry["size"], "sha256": lfs["sha256"],
            "metadata_url": f"https://huggingface.co/api/models/{REPO}?blobs=true",
            "metadata_sha256": hashlib.sha256(raw).hexdigest(),
            "url": f"https://huggingface.co/{REPO}/resolve/{revision}/{FILENAME}"}


def read_pinned(path, expected):
    data = path.read_bytes()
    check(hashlib.sha256(data).hexdigest() == expected, f"hash mismatch: {path}")
    return json.loads(data)


def plan(inputs):
    indices = {}
    panels = {}
    for name, path in inputs.items():
        rows = read_pinned(path, PROMPTS)
        check(isinstance(rows, list) and len(rows) == 144, "invalid panel length")
        mapping = []
        for row in rows:
            text = row["prompt"]
            check(isinstance(text, str) and 0 < len(text.encode()) <= 1024 and
                  "\n" not in text, "invalid prompt")
            mapping.append(indices.setdefault(text, len(indices)))
        panels[name] = {"path": str(path), "sha256": PROMPTS, "to_unique": mapping}
    check(len(indices) == 138, "unexpected unique count")
    return list(indices), panels


def validate(rows, count):
    check(isinstance(rows, list) and len(rows) == count, "wrong result count")
    for row in rows:
        check(isinstance(row, dict) and row.keys() == {"logits"}, "unexpected fields")
        values = row["logits"]
        check(isinstance(values, list) and len(values) == 6 and
              all(type(v) in (int, float) and math.isfinite(v) for v in values),
              "expected six finite logits")
        row["logits"] = list(map(float, values))


def infer(binary, model, prompts, width):
    stdin = b"".join(p.encode("utf-8") + b"\n" for p in prompts)
    start = time.monotonic()
    process = subprocess.run([binary, model], input=stdin, stdout=subprocess.PIPE, check=True)
    elapsed = time.monotonic() - start
    header, *rows = map(json.loads, process.stdout.splitlines())
    check(header == {"width": width, "ids": list(range(32, 38))}, "unexpected width or IDs")
    validate(rows, len(prompts))
    return rows, {**header, "decodes": len(rows), "wall_seconds": elapsed,
                  "stdin_sha256": hashlib.sha256(stdin).hexdigest()}


def verify_order(inputs, panels, unique, rows, outputs):
    # Derive expected rows from string equality independently of the saved mapping.
    by_text = dict(zip(unique, rows, strict=True))
    for name, path in inputs.items():
        original = read_pinned(path, PROMPTS)
        actual = json.loads(outputs[name].read_bytes())
        validate(actual, 144)
        for i, prompt in enumerate(original):
            text = prompt["prompt"]
            check(unique[panels[name]["to_unique"][i]] == text and actual[i] == by_text[text],
                  f"order mismatch: {name} index {i}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    for name in ("pin", "sample", "run"):
        command = modes.add_parser(name)
        command.add_argument("folder", type=Path)
        if name != "pin":
            command.add_argument("old", type=Path)
            command.add_argument("extra", type=Path)
        if name == "sample":
            command.add_argument("small_model", type=Path)
    args = parser.parse_args()
    folder = args.folder.resolve(strict=True)
    target = Path(__file__).resolve().parents[1] / "target"
    check(folder.parent == target, "use a fresh directory directly under target/")
    if args.mode == "pin":
        info = pin(folder)
        save(folder / "pin.json", info)
        print(info["url"])
        return

    inputs = {"old": args.old.resolve(strict=True), "extra": args.extra.resolve(strict=True)}
    unique, panels = plan(inputs)
    binary = folder / "qwen_logits"
    report = {"panels": panels, "unique_count": len(unique), "binary_sha256": digest(binary),
              "reader_sha256": digest(Path(__file__).with_name("qwen_logits.cpp")),
              "runner_sha256": digest(Path(__file__))}
    if args.mode == "sample":
        model = args.small_model.absolute()
        info = {"path": str(model), "bytes": 1834426016, "sha256": SMALL}
        prompts = [unique[panels["old"]["to_unique"][i]] for i in SAMPLE]
        width = 2048
        report_path = folder / "sample-report.json"
    else:
        info = pin(folder)
        check(json.loads((folder / "pin.json").read_bytes()) == info, "pin changed")
        model = folder / FILENAME
        prompts = unique
        width = 2560
        report_path = folder / "report.json"
        outputs = {name: folder / f"{name}.json" for name in inputs}
        check(not any(p.exists() for p in [*outputs.values(), folder / "unique.json"]),
              "use a fresh output directory")
    check(not report_path.exists(), "report already exists")
    check(model.stat().st_size == info["bytes"] and digest(model) == info["sha256"],
          "model size or SHA-256 mismatch")
    rows, timing = infer(binary, model, prompts, width)
    report.update(model=info, inference=timing)
    if args.mode == "sample":
        for path in inputs.values():
            frozen = read_pinned(path.with_name("logits.json"), FROZEN)
            check(rows == [{"logits": frozen[i]} for i in SAMPLE], "frozen logits mismatch")
        report.update(indices=SAMPLE, rows=rows, frozen_sha256=FROZEN, exact_match=True)
    else:
        report["unique_sha256"] = save(folder / "unique.json", rows)
        for name, path in outputs.items():
            expanded = [rows[i] for i in panels[name]["to_unique"]]
            panels[name]["output_sha256"] = save(path, expanded)
        verify_order(inputs, panels, unique, rows, outputs)
        report["reread_verified_rows"] = sum(len(p["to_unique"]) for p in panels.values())
    print(report_path, save(report_path, report))
    print(timing)


if __name__ == "__main__":
    main()
