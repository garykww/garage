"""Recommendations: what to back up from a repo, what fits your hardware,
and which popular models to consider for a task."""

from __future__ import annotations

from typing import Optional

from .hub import Hub, HubError
from .weights import (
    GGUF_BPW,
    GGUF_PREFERENCE,
    default_excludes,
    fits,
    gguf_variants,
    group_by_format,
    human_bytes,
    matches,
    native_weight_bytes,
    param_count,
    precision_estimates,
)

SEARCH_EXPAND = ["downloads", "likes", "safetensors", "pipeline_tag", "gated", "lastModified", "library_name", "trendingScore"]


def for_repo(hub: Hub, repo: str, revision: Optional[str] = None, vram_gb: Optional[float] = None,
             related: bool = True, info: Optional[dict] = None, files: Optional[list] = None) -> dict:
    info = info or hub.model_info(repo, revision)
    commit = info.get("sha") or revision or "main"
    files = files if files is not None else hub.list_files(repo, commit)
    formats = group_by_format(files)
    n_params = param_count(info)
    native = native_weight_bytes(info)
    tips: list = []

    # --- what to download ------------------------------------------------
    excludes = default_excludes(files)
    gg = gguf_variants(files)
    include: list = []
    if "safetensors" in formats:
        if excludes:
            skipped = sum(f.size for f in files if matches(f.path, excludes))
            if skipped:
                tips.append(f"Back up safetensors only; skipping legacy/duplicate formats saves {human_bytes(skipped)} "
                            f"(default behaviour of `mwb backup`).")
    elif "pytorch" in formats:
        tips.append("No safetensors in this repo: .bin/.pt files are pickles and can run code when loaded; "
                    "load with torch.load(weights_only=True) or convert to safetensors.")

    pick = None
    if gg:
        pick = _pick_gguf(gg, vram_gb)
        if pick:
            pat = "*" + pick["quant"] + "*.gguf" if pick["quant"] != "?" else pick["files"][0]
            include = [pat, "*.json", "*.md", "LICENSE*"]
            why = f"fits {vram_gb:g} GB" if vram_gb else "best quality/size default"
            tips.append(f"GGUF repo with {len(gg)} variants: back up only {pick['quant']} "
                        f"({human_bytes(pick['bytes'])}, {why}) with --include '{pat}'.")
        if any("mmproj" in f.path.lower() for f in files):
            tips.append("Repo has a vision projector (mmproj*.gguf): needed for image input, added to the include list.")
            if include:
                include.insert(1, "*mmproj*")

    # --- memory fit ------------------------------------------------------
    estimates = precision_estimates(n_params) if n_params else []
    if vram_gb and estimates:
        for e in estimates:
            e["fits"] = fits(e["gb"], vram_gb)
        fitting = [e for e in estimates if e["fits"]]
        if fitting:
            tips.append(f"With {vram_gb:g} GB, the highest precision that fits (weights + ~20% for KV cache) "
                        f"is {fitting[0]['precision']} (~{fitting[0]['gb']:.1f} GB of weights).")
        else:
            tips.append(f"Even 2-bit weights (~{estimates[-1]['gb']:.1f} GB) do not fit in {vram_gb:g} GB: "
                        "look at a smaller model or CPU/RAM offload.")

    # --- license / access ------------------------------------------------
    card = info.get("cardData") or {}
    license_ = card.get("license") or next((t.split(":", 1)[1] for t in info.get("tags", []) if t.startswith("license:")), None)
    if info.get("gated"):
        tips.append(f"Gated repo ({info['gated']}): accept the terms on the model page and set HF_TOKEN before backing up.")
    if license_ in (None, "other", "unknown"):
        tips.append("License is not a standard SPDX id: read LICENSE/README before redistributing your backup.")
    if info.get("disabled"):
        tips.append("Repo is disabled on the Hub: back it up now if you rely on it.")

    # --- related repos ---------------------------------------------------
    rel = {}
    if related:
        for kind in ("quantized", "finetune", "adapter"):
            try:
                models = hub.search_models(filters=[f"base_model:{kind}:{repo}"], sort="downloads", limit=5,
                                           expand=["downloads", "likes"])
            except HubError:
                models = []
            if models:
                rel[kind] = [{"id": m.get("id") or m.get("modelId"), "downloads": m.get("downloads", 0),
                              "likes": m.get("likes", 0)} for m in models]
        base = card.get("base_model")
        if base:
            rel["base_model"] = base if isinstance(base, list) else [base]

    return {
        "repo": repo,
        "commit": commit,
        "license": license_,
        "gated": info.get("gated", False),
        "pipeline_tag": info.get("pipeline_tag"),
        "downloads": info.get("downloads"),
        "likes": info.get("likes"),
        "params": n_params,
        "native_weight_bytes": native,
        "repo_bytes": sum(f.size for f in files),
        "formats": formats,
        "gguf_variants": gg,
        "recommended_gguf": pick,
        "suggested_include": include,
        "suggested_exclude": excludes,
        "memory": estimates,
        "related": rel,
        "tips": tips,
    }


def _pick_gguf(variants: list, vram_gb: Optional[float]) -> Optional[dict]:
    by_q = {v["quant"]: v for v in variants}
    if vram_gb:
        fitting = [v for v in variants if fits(v["bytes"] / 1e9, vram_gb)]
        if not fitting:
            return None
        # largest fitting among well-known quants (more bits = better quality)
        known = [v for v in fitting if v["quant"] in GGUF_BPW]
        pool = known or fitting
        return max(pool, key=lambda v: (GGUF_BPW.get(v["quant"], 0), v["bytes"]))
    for q in GGUF_PREFERENCE:
        if q in by_q:
            return by_q[q]
    return variants[len(variants) // 2] if variants else None


def discover(hub: Hub, task: Optional[str] = None, search: Optional[str] = None, vram_gb: Optional[float] = None,
             sort: str = "downloads", limit: int = 10, library: Optional[str] = None) -> list:
    """Popular models for a task, annotated with size and whether they fit."""
    filters = [library] if library else []
    fetch = limit * 4 if vram_gb else limit
    models = hub.search_models(search=search, task=task, filters=filters, sort=sort, limit=min(fetch, 100),
                               expand=SEARCH_EXPAND)
    rows = []
    for m in models:
        n = param_count(m)
        wb = native_weight_bytes(m)
        row = {
            "id": m.get("id") or m.get("modelId"),
            "task": m.get("pipeline_tag"),
            "params": n,
            "weights_bytes": wb,
            "downloads": m.get("downloads", 0),
            "likes": m.get("likes", 0),
            "trending": m.get("trendingScore"),
            "gated": m.get("gated", False),
            "last_modified": (m.get("lastModified") or "")[:10],
        }
        if vram_gb:
            if n:
                est = precision_estimates(n)
                fit = next((e for e in est if fits(e["gb"], vram_gb)), None)
                row["fits_as"] = fit["precision"] if fit else None
            else:
                row["fits_as"] = "unknown"
            if row["fits_as"] is None:
                continue
        rows.append(row)
        if len(rows) >= limit:
            break
    return rows
