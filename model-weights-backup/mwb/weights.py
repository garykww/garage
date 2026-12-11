"""Classify repo files by weight format and estimate memory needs."""

from __future__ import annotations

import fnmatch
import re
from typing import Iterable, Optional

from .hub import RepoFile

# Formats in order of preference for a backup of the canonical weights.
FORMAT_PATTERNS = {
    "safetensors": ["*.safetensors"],
    "gguf": ["*.gguf"],
    "pytorch": ["*.bin", "*.pt", "*.pth", "*.ckpt"],
    "tensorflow": ["*.h5", "*.keras", "*.tflite"],
    "flax": ["*.msgpack"],
    "onnx": ["*.onnx", "*.onnx_data", "*.onnx.data"],
    "openvino": ["openvino_model.bin", "openvino_model.xml"],
    "mlx": ["*.npz"],
    "coreml": ["*.mlmodel", "*.mlpackage/*"],
}

# Files that carry weights but are redundant when safetensors exist.
LEGACY_WHEN_SAFETENSORS = ["*.bin", "*.pt", "*.pth", "*.ckpt", "*.h5", "*.msgpack", "*.tflite"]
# Exports that live in subfolders and are usually not needed for a backup of the main weights.
EXPORT_DIRS = ["onnx/*", "openvino/*", "coreml/*", "tflite/*", "original/*"]

BYTES_PER_PARAM = {
    "F64": 8, "I64": 8, "U64": 8,
    "F32": 4, "I32": 4, "U32": 4,
    "F16": 2, "BF16": 2, "I16": 2, "U16": 2,
    "F8_E4M3": 1, "F8_E5M2": 1, "F8_E8M0": 1, "I8": 1, "U8": 1, "BOOL": 1,
    "F4": 0.5, "I4": 0.5, "U4": 0.5,
}

# Approximate bits-per-weight of common llama.cpp quant types (incl. scales).
GGUF_BPW = {
    "F32": 32.0, "F16": 16.0, "BF16": 16.0, "Q8_0": 8.5, "Q6_K": 6.56, "Q5_K_M": 5.69,
    "Q5_K_S": 5.54, "Q5_0": 5.5, "Q4_K_M": 4.85, "Q4_K_S": 4.58, "Q4_0": 4.5,
    "IQ4_XS": 4.25, "IQ4_NL": 4.5, "Q3_K_L": 4.27, "Q3_K_M": 3.91, "Q3_K_S": 3.5,
    "IQ3_M": 3.66, "IQ3_XS": 3.3, "Q2_K": 3.35, "IQ2_M": 2.7, "IQ2_XS": 2.31, "IQ1_M": 1.75,
}
# Best general-purpose GGUF quants, most preferred first (quality/size balance).
GGUF_PREFERENCE = ["Q4_K_M", "Q5_K_M", "Q6_K", "Q8_0", "IQ4_XS", "Q4_K_S", "Q5_K_S", "Q3_K_M", "IQ3_M", "Q2_K"]

_GGUF_QUANT_RE = re.compile(
    r"(?<![A-Za-z0-9])(I?Q\d(?:_[0-9A-Z]+)*|F16|BF16|F32)(?![A-Za-z0-9])", re.IGNORECASE
)
_SHARD_RE = re.compile(r"-\d{5}-of-\d{5}")


def matches(path: str, patterns: Iterable[str]) -> bool:
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(path, p) or fnmatch.fnmatch(name, p) for p in patterns)


def file_format(path: str) -> Optional[str]:
    for fmt, pats in FORMAT_PATTERNS.items():
        if matches(path, pats):
            return fmt
    return None


def group_by_format(files: Iterable[RepoFile]) -> dict:
    out: dict = {}
    for f in files:
        fmt = file_format(f.path)
        if fmt:
            g = out.setdefault(fmt, {"files": 0, "bytes": 0})
            g["files"] += 1
            g["bytes"] += f.size
    return out


def gguf_quant(path: str) -> Optional[str]:
    if not path.lower().endswith(".gguf"):
        return None
    stem = _SHARD_RE.sub("", path.rsplit("/", 1)[-1][: -len(".gguf")])
    found = _GGUF_QUANT_RE.findall(stem)
    return found[-1].upper() if found else None


def gguf_variants(files: Iterable[RepoFile]) -> list:
    """Group GGUF files (incl. split shards) by quant type."""
    groups: dict = {}
    for f in files:
        q = gguf_quant(f.path)
        if not f.path.lower().endswith(".gguf"):
            continue
        if "mmproj" in f.path.lower():
            continue  # vision projector, not a quant variant
        key = q or f.path
        g = groups.setdefault(key, {"quant": q or "?", "files": [], "bytes": 0})
        g["files"].append(f.path)
        g["bytes"] += f.size
    return sorted(groups.values(), key=lambda g: g["bytes"])


def default_excludes(files: list) -> list:
    """Exclude patterns that drop redundant weight copies when safetensors exist."""
    paths = [f.path for f in files]
    has_root_st = any(p.endswith(".safetensors") and "/" not in p for p in paths)
    has_any_st = any(p.endswith(".safetensors") for p in paths)
    excludes = []
    if has_any_st:
        excludes += LEGACY_WHEN_SAFETENSORS
    if has_root_st:
        excludes += EXPORT_DIRS
    return excludes


def select_files(files: list, include: list, exclude: list, smart: bool = True) -> tuple:
    """Return (selected, skipped) RepoFile lists."""
    excl = list(exclude)
    if smart and not include:
        excl += default_excludes(files)
    selected, skipped = [], []
    for f in files:
        if include and not matches(f.path, include):
            skipped.append(f)
        elif excl and matches(f.path, excl) and not (include and matches(f.path, include)):
            skipped.append(f)
        else:
            selected.append(f)
    return selected, skipped


def param_count(info: dict) -> Optional[int]:
    st = info.get("safetensors") or {}
    total = st.get("total")
    if total:
        return int(total)
    params = st.get("parameters") or {}
    if params:
        return int(sum(params.values()))
    gg = info.get("gguf") or {}
    if gg.get("total"):
        return int(gg["total"])
    return None


def native_weight_bytes(info: dict) -> Optional[float]:
    params = (info.get("safetensors") or {}).get("parameters") or {}
    if not params:
        return None
    return float(sum(n * BYTES_PER_PARAM.get(dt.upper(), 2) for dt, n in params.items()))


def precision_estimates(n_params: int) -> list:
    """Approximate weight memory (GB) at common precisions."""
    rows = [("BF16/FP16", 2.0), ("FP8/INT8", 1.0), ("Q6_K", 6.56 / 8), ("Q4_K_M / AWQ / GPTQ-4bit", 4.85 / 8),
            ("Q3_K_M", 3.91 / 8), ("Q2_K", 3.35 / 8)]
    return [{"precision": name, "gb": n_params * b / 1e9} for name, b in rows]


def fits(weight_gb: float, budget_gb: float, overhead: float = 0.2) -> bool:
    """True when weights plus a margin for KV cache/activations fit in budget."""
    return weight_gb * (1 + overhead) <= budget_gb


def human_bytes(n: Optional[float]) -> str:
    if n is None:
        return "-"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def human_params(n: Optional[int]) -> str:
    if not n:
        return "-"
    for div, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if n >= div:
            return f"{n / div:.1f}{suf}"
    return str(n)
