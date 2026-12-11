# model-weights-backup (`mwb`)

Back up model weights from public Hugging Face repos, get recommendations on
what to download for your hardware, and see the benchmark numbers the authors
published. Pure Python standard library, with no runtime dependencies.

```bash
pip install -e .            # or: python -m mwb ...
mwb discover -t text-generation --vram 24          # what's popular and fits 24 GB?
mwb info Qwen/Qwen3-8B --vram 24                   # formats, sizes, fit, derivatives, tips
mwb bench Qwen/Qwen3-8B                            # reported benchmarks
mwb backup Qwen/Qwen3-8B -d /mnt/models --dry-run  # see what will be downloaded
mwb backup Qwen/Qwen3-8B -d /mnt/models            # download, verify, write manifest
mwb verify /mnt/models/Qwen--Qwen3-8B              # re-check hashes later
mwb list -d /mnt/models                            # inventory of backups
```

Every command takes `--json` for scripting.

## Commands

| Command | What it does |
|---|---|
| `backup <repo>` | Downloads a **pinned snapshot**: the revision (default `main`) is resolved to a commit sha first, so every file comes from the same commit. Downloads run in parallel (`-w`), **resume** from `.part` files with HTTP Range, and are **verified** against the Hub's hashes (sha256 for LFS/Xet files, the git blob sha1 for small files) before being moved into place. Re-running skips files already present. |
| `verify <dir>` | Re-hashes every file in a backup against its manifest. Exit code 3 on any mismatch. |
| `list` | Lists backups under `-d` with commit, size, completeness and license. |
| `info <repo>` | Weight formats and sizes, parameter count, estimated memory at BF16/FP8/Q6/Q4/Q3/Q2, GGUF variants, quantized/finetuned/adapter derivatives, license and gating, plus a ready-to-run `mwb backup` line. |
| `bench <repo>` | Benchmarks from the card's `model-index` metadata and from README markdown tables that mention known benchmarks (MMLU, GPQA, GSM8K, HumanEval, LiveCodeBench, SWE-bench, IFEval, …). These are the authors' reported numbers; `mwb` runs no evals. Exit code 1 if none are found. |
| `discover` | Popular models for a task (`-t text-generation`, `image-text-to-text`, `feature-extraction`, …), sorted by downloads/likes/trending, optionally keeping only those that fit `--vram` GB, with the best precision that fits. |

## What gets backed up by default

When a repo has `*.safetensors`, `backup` skips redundant copies of the same
weights: `*.bin`/`*.pt`/`*.ckpt` (pickles), `*.h5`, `*.msgpack`, and, if the
safetensors are at the repo root, the `onnx/`, `openvino/`, `coreml/`,
`tflite/` and `original/` export folders. Use `--all-files` to keep
everything, or `-i/--include` and `-x/--exclude` globs to choose files
yourself. Any `--include` turns the smart defaults off.

For GGUF repos with many quants, `info` picks one: the highest-quality quant
that fits `--vram`, or Q4_K_M by default. It prints the matching `--include`
line and adds the `mmproj` file when there is one.

## Layout on disk

```
<dest>/Qwen--Qwen3-8B/
  refs/main                         -> commit sha
  snapshots/<sha>/                  repo files, same paths as on the Hub
  snapshots/<sha>/.mwb/manifest.json   repo, commit, time, license, per-file size + hashes
  snapshots/<sha>/.mwb/model_info.json full API metadata at backup time
```

Backing up a newer revision adds a second snapshot beside the first, so older
snapshots are never overwritten.

## Gated repos, mirrors

- Gated repos (Llama, Gemma, …): accept the terms on the model page, then set
  `HF_TOKEN` (or `--token`). The token goes only to the Hub host. It is removed
  when a download redirects to the CDN, which rejects it and should not see it.
- `HF_ENDPOINT` / `--endpoint` points `mwb` at a Hub mirror.

## Memory estimates

`info` and `discover` estimate weight memory as params × bytes per weight and
require a 20% margin for KV cache and activations. Long contexts need more, so
treat the result as a first filter. The parameter count comes from the Hub's
safetensors metadata, or from GGUF metadata when that is all there is.

## Tests

```bash
pip install -e ".[dev]" && pytest
```

The tests start a local fake Hub over real HTTP that paginates the tree
listing, redirects LFS files to another host and serves Range requests, plus
gated files, truncated transfers, servers that ignore Range, and corrupt
partial files.
