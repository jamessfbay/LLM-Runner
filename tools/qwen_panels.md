# Qwen3 CPU logits for the route panels

Run from LLM-Runner with Python 3.11 or newer, clang++ and the local
llama.cpp and ggml libraries. Use a new ignored directory for each run.
The two panel inputs and the 1.7B control logits are read-only.

```bash
set -euo pipefail
mkdir -p target
d=$(mktemp -d "$PWD/target/route-logits.XXXXXXXX")
echo "$d"
export TMPDIR="$d" TMP="$d" TEMP="$d" CLANG_MODULE_CACHE_PATH="$d/modules" XDG_CACHE_HOME="$d/cache"
old=../CTOLoopRust/target/screen-qwen.sqpkbp5d/prompts.json
extra=../CTOLoopRust/target/route-panel.prpilkbb/prompts.json
small="$HOME/.cache/huggingface/hub/models--Qwen--Qwen3-1.7B-GGUF/snapshots/90862c4b9d2787eaed51d12237eafdfe7c5f6077/Qwen3-1.7B-Q8_0.gguf"
prefix=/opt/homebrew
clang++ -std=c++17 -O2 -Wall -Wextra -Werror -I"$prefix/include" -L"$prefix/lib" -Wl,-rpath,"$prefix/lib" \
  tools/qwen_logits.cpp -lllama -lggml -lggml-base -o "$d/qwen_logits"
python3 -IB tools/qwen_panels.py sample "$d" "$old" "$extra" "$small"
```

The sample checks the pinned 1.7B model and compares indices 0–5, 71, 143
and 0 again with both frozen `logits.json` files. The check requires exact
numeric equality for every letter. See `sample-report.json`.

## Acquire the official 4B file

With network authorization, fetch the public metadata once. The pin command
reads its immutable revision, exact filename, size and LFS SHA-256, saves
`pin.json` and prints the public revision URL. Keep the original
`official.json` and `pin.json` to reproduce this revision later. To replay,
copy these two files into the fresh build directory, skip the metadata fetch
and pin command, and use the saved `url` field as `url`. Use only trusted
metadata obtained directly from the official endpoint.

```bash
public_get() {
  env -i TMPDIR="$d" /usr/bin/curl -q --proto '=https' --silent --fail --location \
    --remove-on-error --output "$2" "$1"
}
public_get 'https://huggingface.co/api/models/Qwen/Qwen3-4B-GGUF?blobs=true' "$d/official.json"
url=$(python3 -IB tools/qwen_panels.py pin "$d")
cat "$d/pin.json"
public_get "$url" "$d/Qwen3-4B-Q8_0.gguf"
```

The anonymous download follows HTTPS redirects without saving their signed
URLs. An existing copy of the same file can be used instead of the last
download. Place it at the same path. The offline runner rechecks the pin
against the metadata, then verifies the model size and SHA-256 before
launching the reader.

```bash
python3 -IB tools/qwen_panels.py run "$d" "$old" "$extra"
shasum -a 256 "$d"/{old,extra,unique,report}.json
```

## Ordering and interpretation

Both input hashes must equal
`85fdd6c944e94499c4f48484a249378cc00127acb1a3928e8c767e148318068d`.
Visit old then extra in array order. Assign each exact decoded prompt
string its zero-based index at first occurrence. Preserve whitespace and
UTF-8 bytes. A single LF frames each string on stdin. The reader removes
that delimiter and tokenizes with both special-token flags false.
No chat template or leading space is added. The CPU context, batch and
microbatch are 256 with four threads. Memory is cleared for each prompt.
Only the last token is selected. The reader prints a header with the model
width and A–F IDs followed by six raw logits per prompt at nine significant
digits. It emits no hidden vectors.

`unique.json` contains the 138 results in first-occurrence order.
For each panel, `report.json` records `panels[name].to_unique[i]`, the
index into that array for original row `i`. Rows 126–131 repeat 120–125.
The two inputs are byte-identical, so `old.json` and `extra.json` should
also be identical. Each contains 144 objects with only a `logits` field.
The runner re-reads both outputs, checks six finite numbers per row and
verifies every row against its original prompt by exact string lookup.
The report records the input and output hashes and a single
`inference.wall_seconds` for the reader process, including model load,
all unique decodes and shutdown. It excludes file verification and
panel reconstruction. There are no separate panel timings.
