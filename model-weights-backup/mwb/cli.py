"""Command-line interface: ``mwb <command> ...``"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

from . import __version__, bench, recommend
from .backup import BackupError, backup, list_backups, plan, verify
from .hub import Hub, HubError
from .weights import human_bytes, human_params


def table(rows: list, cols: list, out=None) -> None:
    """Print rows (lists of str) as an aligned text table with header ``cols``."""
    out = out or sys.stdout
    if not rows:
        print("  (none)", file=out)
        return
    rows = [[("" if c is None else str(c)) for c in r] for r in rows]
    widths = [max(len(str(h)), *(len(r[i]) for r in rows if i < len(r))) for i, h in enumerate(cols)]
    widths = [min(w, 60) for w in widths]

    def fmt(r):
        return "  ".join(_trunc(r[i] if i < len(r) else "", w).ljust(w) for i, w in enumerate(widths)).rstrip()

    print(fmt(cols), file=out)
    print("  ".join("-" * w for w in widths), file=out)
    for r in rows:
        print(fmt(r), file=out)


def _trunc(s: str, w: int) -> str:
    return s if len(s) <= w else s[: w - 1] + "…"


def _emit_json(obj) -> None:
    json.dump(obj, sys.stdout, indent=2, default=str)
    print()


# ---------------------------------------------------------------- commands
def cmd_info(hub: Hub, a) -> int:
    rec = recommend.for_repo(hub, a.repo, a.revision, vram_gb=a.vram, related=not a.no_related)
    if a.json:
        _emit_json(rec)
        return 0
    print(f"{rec['repo']}  @ {rec['commit'][:12]}")
    print(f"  task: {rec['pipeline_tag'] or '-'}   license: {rec['license'] or '-'}   gated: {rec['gated'] or 'no'}")
    print(f"  params: {human_params(rec['params'])}   native weights: {human_bytes(rec['native_weight_bytes'])}   "
          f"repo size: {human_bytes(rec['repo_bytes'])}")
    print(f"  downloads (30d): {rec['downloads'] or 0:,}   likes: {rec['likes'] or 0:,}")
    print("\nWeight formats")
    table([[k, v["files"], human_bytes(v["bytes"])] for k, v in rec["formats"].items()], ["format", "files", "size"])
    if rec["gguf_variants"]:
        print("\nGGUF variants")
        best = (rec["recommended_gguf"] or {}).get("quant")
        table([[v["quant"], len(v["files"]), human_bytes(v["bytes"]), "<- recommended" if v["quant"] == best else ""]
               for v in rec["gguf_variants"]], ["quant", "files", "size", ""])
    if rec["memory"]:
        print("\nEstimated weight memory")
        cols = ["precision", "weights"] + (["fits"] if a.vram else [])
        table([[e["precision"], f"{e['gb']:.1f} GB"] + (["yes" if e.get("fits") else "no"] if a.vram else [])
               for e in rec["memory"]], cols)
    if rec["related"]:
        print("\nRelated repos")
        rows = []
        for kind, items in rec["related"].items():
            for it in items:
                if isinstance(it, dict):
                    rows.append([kind, it["id"], f"{it['downloads']:,}", it["likes"]])
                else:
                    rows.append([kind, it, "", ""])
        table(rows, ["relation", "repo", "downloads", "likes"])
    print("\nRecommendations")
    for t in rec["tips"] or ["Nothing special: `mwb backup " + a.repo + "` will do the right thing."]:
        print(f"  * {t}")
    if rec["suggested_include"]:
        inc = " ".join(f"--include '{p}'" for p in rec["suggested_include"])
        print(f"\n  mwb backup {a.repo} {inc}")
    return 0


def cmd_bench(hub: Hub, a) -> int:
    res = bench.collect(hub, a.repo, a.revision)
    if a.json:
        _emit_json(res)
        return 0
    print(f"Reported benchmarks for {a.repo} @ {res['commit'][:12]}")
    print("(numbers published by the model authors; not reproduced by mwb)\n")
    if res["model_index"]:
        print("From model-index metadata")
        table([[r["dataset"], r["metric"], _num(r["value"]), "yes" if r["verified"] else "", r["source"]]
               for r in res["model_index"]], ["dataset", "metric", "value", "verified", "source"])
        print()
    for t in res["readme_tables"][: a.max_tables]:
        title = t["heading"] or "README table"
        print(f"From README: {title}  [{', '.join(t['benchmarks'])}]")
        table(t["rows"], t["header"])
        print()
    if not res["model_index"] and not res["readme_tables"]:
        print("No benchmark results found in model-index or README tables.")
        return 1
    return 0


def _num(v) -> str:
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


def cmd_discover(hub: Hub, a) -> int:
    rows = recommend.discover(hub, task=a.task, search=a.search, vram_gb=a.vram, sort=a.sort, limit=a.limit,
                              library=a.library)
    if a.json:
        _emit_json(rows)
        return 0
    cols = ["model", "params", "weights", "downloads", "likes", "updated"] + (["fits as"] if a.vram else [])
    table([[r["id"], human_params(r["params"]), human_bytes(r["weights_bytes"]), f"{r['downloads']:,}", r["likes"],
            r["last_modified"]] + ([r.get("fits_as")] if a.vram else []) for r in rows], cols)
    if rows:
        print(f"\nNext: mwb info {rows[0]['id']}" + (f" --vram {a.vram:g}" if a.vram else "")
              + f"   |   mwb bench {rows[0]['id']}")
    return 0


def cmd_backup(hub: Hub, a) -> int:
    smart = not a.all_files
    if a.dry_run:
        p = plan(hub, a.repo, a.revision, a.include, a.exclude, smart)
        total = sum(f.size for f in p["selected"])
        if a.json:
            _emit_json({"commit": p["commit"], "selected": [f.to_dict() for f in p["selected"]],
                        "excluded": [f.path for f in p["excluded"]], "bytes": total})
            return 0
        print(f"{a.repo} @ {p['commit'][:12]}: would download {len(p['selected'])} files ({human_bytes(total)})")
        table([[f.path, human_bytes(f.size), "lfs" if f.is_lfs else ""] for f in p["selected"]], ["file", "size", ""])
        if p["excluded"]:
            print(f"\nexcluded {len(p['excluded'])} files ({human_bytes(sum(f.size for f in p['excluded']))}); "
                  "use --all-files to keep everything")
        return 0
    res = backup(hub, a.repo, Path(a.dest), a.revision, a.include, a.exclude, smart, a.workers, a.rehash)
    summary = {
        "snapshot": str(res.snapshot), "commit": res.commit, "downloaded": len(res.downloaded),
        "already_present": len(res.skipped_existing), "excluded": len(res.excluded), "failed": res.failed,
        "bytes": res.bytes_total,
    }
    if a.json:
        _emit_json(summary)
    else:
        print(f"{'OK' if res.ok else 'INCOMPLETE'}: {res.snapshot}")
        print(f"  downloaded {len(res.downloaded)}, already present {len(res.skipped_existing)}, "
              f"excluded {len(res.excluded)}, failed {len(res.failed)}  ({human_bytes(res.bytes_total)})")
        if not res.ok:
            print("  re-run the same command to resume")
    return 0 if res.ok else 2


def cmd_verify(hub: Optional[Hub], a) -> int:
    res = verify(Path(a.path))
    if a.json:
        _emit_json(res)
    else:
        status = "OK" if not res["problems"] else f"{len(res['problems'])} PROBLEM(S)"
        print(f"{status}: {res['repo']} @ {res['commit'][:12]}, {res['files']} files checked ({res['snapshot']})")
    return 0 if not res["problems"] else 3


def cmd_list(hub: Optional[Hub], a) -> int:
    rows = list_backups(Path(a.dest))
    if a.json:
        _emit_json(rows)
        return 0
    table([[r["repo"], r["revision"], r["commit"], r["files"], human_bytes(r["size"]), "yes" if r["complete"] else "NO",
            (r["backed_up_at"] or "")[:19], r["license"] or "-"] for r in rows],
          ["repo", "rev", "commit", "files", "size", "complete", "backed up (UTC)", "license"])
    return 0


def cmd_ui(hub: Hub, a) -> int:
    from .server import serve

    serve(hub, Path(a.dest), host=a.host, port=a.port, open_browser=a.open)
    return 0


# ------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mwb", description="Back up model weights from public Hugging Face repos, "
                                "with recommendations and reported benchmarks.")
    p.add_argument("--version", action="version", version=f"mwb {__version__}")
    p.add_argument("--endpoint", help="Hub endpoint (default: $HF_ENDPOINT or https://huggingface.co)")
    p.add_argument("--token", help="access token for gated repos (default: $HF_TOKEN)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, repo=True):
        if repo:
            sp.add_argument("repo", help="repo id, e.g. Qwen/Qwen3-8B")
            sp.add_argument("-r", "--revision", default="main", help="branch, tag or commit (default: main)")
        sp.add_argument("--json", action="store_true", help="machine-readable output")

    sp = sub.add_parser("info", help="repo summary: formats, sizes, memory fit, related repos, recommendations")
    common(sp)
    sp.add_argument("--vram", type=float, help="GPU/unified memory budget in GB for fit recommendations")
    sp.add_argument("--no-related", action="store_true", help="skip looking up quantized/finetuned derivatives")
    sp.set_defaults(func=cmd_info)

    sp = sub.add_parser("bench", help="benchmarks reported in the model card (model-index and README tables)")
    common(sp)
    sp.add_argument("--max-tables", type=int, default=5)
    sp.set_defaults(func=cmd_bench)

    sp = sub.add_parser("discover", help="recommend popular models for a task, optionally filtered by memory")
    common(sp, repo=False)
    sp.add_argument("-t", "--task", help="pipeline tag, e.g. text-generation, image-text-to-text, "
                    "automatic-speech-recognition, feature-extraction")
    sp.add_argument("-s", "--search", help="free-text search on model id")
    sp.add_argument("--library", help="library filter, e.g. transformers, gguf, mlx, diffusers")
    sp.add_argument("--vram", type=float, help="only show models whose weights fit this many GB")
    sp.add_argument("--sort", default="downloads", choices=["downloads", "likes", "trendingScore", "lastModified"])
    sp.add_argument("-n", "--limit", type=int, default=10)
    sp.set_defaults(func=cmd_discover)

    sp = sub.add_parser("backup", help="download a pinned, verified snapshot of a repo (resumable)")
    common(sp)
    sp.add_argument("-d", "--dest", default="./model-backups", help="backup root directory (default ./model-backups)")
    sp.add_argument("-i", "--include", action="append", default=[], help="glob of files to include (repeatable)")
    sp.add_argument("-x", "--exclude", action="append", default=[], help="glob of files to exclude (repeatable)")
    sp.add_argument("--all-files", action="store_true",
                    help="keep legacy/duplicate weight formats (by default .bin/.h5/.msgpack and onnx/ etc. are "
                         "skipped when safetensors exist)")
    sp.add_argument("-w", "--workers", type=int, default=4, help="parallel downloads (default 4)")
    sp.add_argument("--rehash", action="store_true", help="re-hash files already present instead of trusting size")
    sp.add_argument("-n", "--dry-run", action="store_true", help="show what would be downloaded")
    sp.set_defaults(func=cmd_backup)

    sp = sub.add_parser("verify", help="re-check a backup against its manifest (sha256 / git oid)")
    sp.add_argument("path", help="snapshot dir, or <dest>/<org>--<name> for the newest snapshot")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_verify)

    sp = sub.add_parser("ui", help="start the local web UI")
    sp.add_argument("-d", "--dest", default="./model-backups", help="backup root directory (default ./model-backups)")
    sp.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    sp.add_argument("-p", "--port", type=int, default=8765)
    sp.add_argument("--open", action="store_true", help="open a browser tab")
    sp.set_defaults(func=cmd_ui)

    sp = sub.add_parser("list", help="list backups under a directory")
    sp.add_argument("-d", "--dest", default="./model-backups")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_list)
    return p


def main(argv: Optional[list] = None) -> int:
    a = build_parser().parse_args(argv)
    kw = {}
    if a.endpoint:
        kw["endpoint"] = a.endpoint
    if a.token:
        kw["token"] = a.token
    hub = Hub(**kw)
    try:
        return a.func(hub, a)
    except (HubError, BackupError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ninterrupted; re-run to resume", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
