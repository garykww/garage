import json
from pathlib import Path

import pytest

from mwb import bench, recommend
from mwb.backup import backup, list_backups, verify
from mwb.cli import main
from mwb.hub import Hub, HubError
from mwb.weights import gguf_quant, gguf_variants, select_files

from conftest import COMMIT


def hub_for(state, **kw):
    return Hub(endpoint=state.endpoint, token=kw.pop("token", None), retries=0, timeout=5, **kw)


# ------------------------------------------------------------------ hub
def test_tree_is_paginated_and_lfs_hashes_parsed(fake_hub):
    files = hub_for(fake_hub).list_files("acme/tiny", COMMIT)
    assert len(files) == 6
    st = next(f for f in files if f.path == "model.safetensors")
    assert st.is_lfs and len(st.sha256) == 64
    cfg = next(f for f in files if f.path == "config.json")
    assert not cfg.is_lfs and cfg.git_oid


def test_invalid_repo_id_rejected(fake_hub):
    with pytest.raises(HubError):
        hub_for(fake_hub).model_info("../../etc/passwd")


def test_missing_repo_404(fake_hub):
    with pytest.raises(HubError) as e:
        hub_for(fake_hub).model_info("acme/nope")
    assert e.value.status == 404


# ------------------------------------------------------------- selection
def test_smart_selection_skips_legacy_formats(fake_hub):
    files = hub_for(fake_hub).list_files("acme/tiny", COMMIT)
    sel, skipped = select_files(files, [], [])
    assert {f.path for f in skipped} == {"pytorch_model.bin", "onnx/model.onnx"}
    sel, skipped = select_files(files, [], [], smart=False)
    assert not skipped


def test_include_overrides_smart_excludes(fake_hub):
    files = hub_for(fake_hub).list_files("acme/tiny", COMMIT)
    sel, _ = select_files(files, ["*.bin"], [])
    assert [f.path for f in sel] == ["pytorch_model.bin"]


@pytest.mark.parametrize("name,quant", [
    ("tiny.Q4_K_M.gguf", "Q4_K_M"),
    ("Llama-3.1-8B-Instruct-IQ4_XS.gguf", "IQ4_XS"),
    ("model-q8_0-00001-of-00003.gguf", "Q8_0"),
    ("Qwen3-30B-A3B-BF16.gguf", "BF16"),
    ("config.json", None),
])
def test_gguf_quant_parsing(name, quant):
    assert gguf_quant(name) == quant


def test_gguf_shards_grouped(fake_hub):
    files = hub_for(fake_hub).list_files("acme/tiny-GGUF", "f" * 40)
    v = {g["quant"]: g for g in gguf_variants(files)}
    assert set(v) == {"Q2_K", "Q4_K_M", "Q8_0"}
    assert len(v["Q8_0"]["files"]) == 2 and v["Q8_0"]["bytes"] == 800


# ---------------------------------------------------------------- backup
def test_backup_verify_and_list(fake_hub, tmp_path):
    hub = hub_for(fake_hub, token="hf_secret")
    res = backup(hub, "acme/tiny", tmp_path, workers=3)
    assert res.ok, res.failed
    snap = tmp_path / "acme--tiny" / "snapshots" / COMMIT
    assert res.snapshot == snap
    assert (snap / "model.safetensors").stat().st_size == 1024 * 1024 + 4
    assert (snap / "sub dir" / "tok en.json").read_bytes() == b'{"x": 1}'
    assert not (snap / "pytorch_model.bin").exists()
    assert (tmp_path / "acme--tiny" / "refs" / "main").read_text().strip() == COMMIT
    manifest = json.loads((snap / ".mwb" / "manifest.json").read_text())
    assert manifest["complete"] and manifest["license"] == "apache-2.0" and len(manifest["files"]) == 4

    # token goes to the API host but never to the CDN host
    cdn = [h for p, h in fake_hub.requests if p.startswith("/cdn/")]
    api = [h for p, h in fake_hub.requests if p.startswith("/api/")]
    assert cdn and all("Authorization" not in h for h in cdn)
    assert all(h.get("Authorization") == "Bearer hf_secret" for h in api)

    assert verify(tmp_path / "acme--tiny")["problems"] == {}
    (snap / "config.json").write_bytes(b'{"hidden_size": 9}\n')
    assert verify(snap)["problems"] == {"config.json": "git oid mismatch"}

    rows = list_backups(tmp_path)
    assert rows[0]["repo"] == "acme/tiny" and rows[0]["files"] == 4


def test_second_run_skips_existing(fake_hub, tmp_path):
    hub = hub_for(fake_hub)
    backup(hub, "acme/tiny", tmp_path)
    fake_hub.requests.clear()
    res = backup(hub, "acme/tiny", tmp_path)
    assert res.ok and not res.downloaded and len(res.skipped_existing) == 4
    assert not any("/resolve/" in p or p.startswith("/cdn/") for p, _ in fake_hub.requests)


def test_resume_after_truncated_download(fake_hub, tmp_path):
    fake_hub.truncate_once.add("model.safetensors")
    res = backup(hub_for(fake_hub), "acme/tiny", tmp_path, include=["*.safetensors"])
    assert res.ok, res.failed
    ranges = [h.get("Range") for p, h in fake_hub.requests if p.endswith("model.safetensors") and p.startswith("/cdn/")]
    assert ranges[0] is None and ranges[-1] and ranges[-1].startswith("bytes=")
    assert verify(res.snapshot)["problems"] == {}


def test_resume_when_server_ignores_range(fake_hub, tmp_path):
    fake_hub.ignore_range = True
    snap = tmp_path / "acme--tiny" / "snapshots" / COMMIT
    snap.mkdir(parents=True)
    (snap / "model.safetensors.part").write_bytes(b"garbage-from-before")
    res = backup(hub_for(fake_hub), "acme/tiny", tmp_path, include=["model.safetensors"])
    assert res.ok, res.failed
    assert verify(snap)["problems"] == {}


def test_corrupt_partial_is_redownloaded(fake_hub, tmp_path):
    snap = tmp_path / "acme--tiny" / "snapshots" / COMMIT
    snap.mkdir(parents=True)
    (snap / "model.safetensors.part").write_bytes(b"X" * 100)  # wrong prefix, Range honoured
    res = backup(hub_for(fake_hub), "acme/tiny", tmp_path, include=["model.safetensors"])
    assert res.ok, res.failed


def test_gated_repo_needs_token(fake_hub, tmp_path):
    res = backup(hub_for(fake_hub), "acme/gated", tmp_path)
    assert not res.ok and "401" in res.failed["model.safetensors"]
    res = backup(hub_for(fake_hub, token="hf_good"), "acme/gated", tmp_path)
    assert res.ok


# ------------------------------------------------------------ benchmarks
def test_bench_collects_model_index_and_readme(fake_hub):
    res = bench.collect(hub_for(fake_hub), "acme/tiny")
    mi = res["model_index"]
    assert mi[0]["value"] == 51.25 and "ARC-Challenge" in mi[0]["dataset"]
    assert len(res["readme_tables"]) == 1  # hardware table is ignored
    t = res["readme_tables"][0]
    assert t["header"] == ["Benchmark", "Tiny-1B", "Other-1B"]
    assert t["rows"][0] == ["MMLU (5-shot)", "45.1", "43.0"]
    assert t["rows"][2][0] == "HumanEval"
    assert {"mmlu", "gsm8k", "humaneval"} <= set(t["benchmarks"])


def test_markdown_tables_inside_code_blocks_ignored():
    text = "```\n| MMLU | 1 |\n|---|---|\n| a | 2 |\n```\n"
    assert bench.parse_markdown_tables(text) == []


# ------------------------------------------------------- recommendations
def test_recommend_safetensors_repo(fake_hub):
    rec = recommend.for_repo(hub_for(fake_hub), "acme/tiny", vram_gb=2.0)
    assert rec["params"] == 1_000_000_000
    assert rec["native_weight_bytes"] == 2e9
    assert any("safetensors only" in t for t in rec["tips"])
    fit = {e["precision"]: e["fits"] for e in rec["memory"]}
    assert fit["BF16/FP16"] is False and fit["FP8/INT8"] is True
    assert rec["related"]["quantized"][0]["id"] == "acme/tiny-GGUF"


def test_recommend_gguf_pick(fake_hub):
    hub = hub_for(fake_hub)
    rec = recommend.for_repo(hub, "acme/tiny-GGUF", related=False)
    assert rec["recommended_gguf"]["quant"] == "Q4_K_M"
    assert rec["suggested_include"][0] == "*Q4_K_M*.gguf"
    assert any("mmproj" in t for t in rec["tips"]) and "*mmproj*" in rec["suggested_include"]
    # budget large enough for Q8_0 (800 B) -> pick the highest quality that fits
    rec = recommend.for_repo(hub, "acme/tiny-GGUF", related=False, vram_gb=1e-6)
    assert rec["recommended_gguf"]["quant"] == "Q8_0"
    assert any("License" in t for t in rec["tips"])


def test_discover_filters_by_vram(fake_hub):
    rows = recommend.discover(hub_for(fake_hub), task="text-generation", vram_gb=24)
    by_id = {r["id"]: r for r in rows}
    assert by_id["acme/tiny"]["fits_as"] == "BF16/FP16"
    assert by_id["acme/mid"]["fits_as"] == "FP8/INT8"
    assert "acme/huge" not in by_id  # 70B needs ~35 GB even at Q2_K
    rows = recommend.discover(hub_for(fake_hub), task="text-generation", vram_gb=48)
    assert {r["id"]: r for r in rows}["acme/huge"]["fits_as"] == "Q3_K_M"


# -------------------------------------------------------------------- cli
def test_cli_end_to_end(fake_hub, tmp_path, capsys):
    ep = ["--endpoint", fake_hub.endpoint]
    assert main(ep + ["info", "acme/tiny", "--vram", "24"]) == 0
    out = capsys.readouterr().out
    assert "Weight formats" in out and "Recommendations" in out and "acme/tiny-GGUF" in out

    assert main(ep + ["bench", "acme/tiny"]) == 0
    out = capsys.readouterr().out
    assert "MMLU (5-shot)" in out and "51.25" in out

    assert main(ep + ["bench", "acme/tiny-GGUF"]) == 1

    assert main(ep + ["discover", "-t", "text-generation", "--vram", "16"]) == 0
    assert "acme/mid" in capsys.readouterr().out

    assert main(ep + ["backup", "acme/tiny", "-d", str(tmp_path), "--dry-run"]) == 0
    assert "excluded 2 files" in capsys.readouterr().out

    assert main(ep + ["backup", "acme/tiny", "-d", str(tmp_path), "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["downloaded"] == 4 and not summary["failed"]

    assert main(["verify", str(Path(summary["snapshot"]))]) == 0
    assert main(["list", "-d", str(tmp_path)]) == 0
    assert "acme/tiny" in capsys.readouterr().out

    assert main(ep + ["info", "acme/missing"]) == 1
    assert "404" in capsys.readouterr().err
