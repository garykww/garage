"""Collect benchmark results for a model from what its repo publishes.

Sources, in order:

1. ``model-index`` metadata in the model card (structured, from the API).
2. Markdown tables in ``README.md`` that mention well-known benchmarks.

Nothing is run locally: these are the numbers the authors reported.
"""

from __future__ import annotations

import re
from typing import Optional

from .hub import Hub

KNOWN_BENCHMARKS = [
    "mmlu", "mmlu-pro", "mmlu-redux", "gpqa", "gsm8k", "math", "math-500", "aime", "humaneval", "humaneval+",
    "mbpp", "livecodebench", "swe-bench", "bigcodebench", "arc", "arc-c", "arc-challenge", "arc-e", "hellaswag",
    "winogrande", "truthfulqa", "bbh", "big-bench", "ifeval", "musr", "drop", "triviaqa", "naturalquestions",
    "piqa", "boolq", "siqa", "openbookqa", "agieval", "c-eval", "ceval", "cmmlu", "mt-bench", "alpacaeval",
    "arena-hard", "arena", "mmmu", "mathvista", "docvqa", "chartqa", "textvqa", "ai2d", "mmbench", "bfcl",
    "tau-bench", "simpleqa", "longbench", "ruler", "hle", "lambada", "squad", "glue", "superglue", "imagenet",
    "coco", "librispeech", "wer", "mteb", "beir", "ms marco",
]
_BENCH_RE = re.compile(
    r"(?<![a-z0-9])(" + "|".join(re.escape(b) for b in sorted(KNOWN_BENCHMARKS, key=len, reverse=True)) + r")(?![a-z0-9])",
    re.IGNORECASE,
)


def from_model_index(info: dict) -> list:
    """Flatten ``model-index`` into rows of {model, task, dataset, metric, value, source}."""
    card = info.get("cardData") or {}
    index = card.get("model-index") or info.get("model-index") or []
    rows = []
    for entry in index if isinstance(index, list) else []:
        model = entry.get("name", "")
        for res in entry.get("results") or []:
            task = (res.get("task") or {}).get("name") or (res.get("task") or {}).get("type") or ""
            ds = res.get("dataset") or {}
            ds_name = ds.get("name") or ds.get("type") or ""
            if ds.get("config") and ds.get("config") not in ds_name:
                ds_name += f" ({ds['config']})"
            src = (res.get("source") or {}).get("name") or (res.get("source") or {}).get("url") or "model card"
            for m in res.get("metrics") or []:
                rows.append(
                    {
                        "model": model,
                        "task": task,
                        "dataset": ds_name,
                        "metric": m.get("name") or m.get("type") or "",
                        "value": m.get("value"),
                        "verified": bool(m.get("verified")),
                        "source": src,
                    }
                )
    return rows


def parse_markdown_tables(text: str) -> list:
    """Return markdown tables as {'header': [...], 'rows': [[...]], 'heading': str}."""
    tables = []
    lines = text.splitlines()
    heading = ""
    i = 0
    in_code = False
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("```"):
            in_code = not in_code
        elif not in_code and line.startswith("#"):
            heading = line.lstrip("#").strip()
        elif (
            not in_code
            and line.startswith("|")
            and i + 1 < len(lines)
            and re.fullmatch(r"\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?", lines[i + 1].strip())
        ):
            header = _cells(line)
            rows = []
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(_cells(lines[i].strip()))
                i += 1
            tables.append({"heading": heading, "header": header, "rows": rows})
            continue
        i += 1
    return tables


def _cells(line: str) -> list:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [_clean(c) for c in re.split(r"(?<!\\)\|", line)]


def _clean(cell: str) -> str:
    cell = re.sub(r"<[^>]+>", "", cell)  # html tags
    cell = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", cell)  # links
    cell = cell.replace("**", "").replace("__", "").replace("\\|", "|")
    return cell.strip()


def benchmark_tables(readme: str) -> list:
    """Tables from a README that look like benchmark results."""
    out = []
    for t in parse_markdown_tables(readme):
        first_col = [r[0] for r in t["rows"] if r]
        haystack = " ".join(t["header"] + first_col + [t["heading"]])
        hits = sorted({m.lower() for m in _BENCH_RE.findall(haystack)})
        has_numbers = any(re.search(r"\d+(\.\d+)?", c) for r in t["rows"] for c in r[1:])
        if hits and has_numbers:
            t["benchmarks"] = hits
            out.append(t)
    return out


def collect(hub: Hub, repo: str, revision: Optional[str] = None, info: Optional[dict] = None) -> dict:
    info = info or hub.model_info(repo, revision)
    rev = info.get("sha") or revision or "main"
    readme = hub.read_text(repo, rev, "README.md") or ""
    return {
        "repo": repo,
        "commit": rev,
        "model_index": from_model_index(info),
        "readme_tables": benchmark_tables(readme),
    }
