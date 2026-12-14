import json
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from mwb.hub import Hub
from mwb.server import App, make_handler

from conftest import COMMIT


@pytest.fixture
def ui(fake_hub, tmp_path):
    app = App(Hub(endpoint=fake_hub.endpoint, token=None, retries=0, timeout=5), tmp_path)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), None)
    port = srv.server_address[1]
    srv.RequestHandlerClass = make_handler(app, {f"127.0.0.1:{port}"})
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    def call(path, body=None, headers=None, method=None):
        h = {"X-MWB": "1", "Content-Type": "application/json"}
        h.update(headers or {})
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data, headers={k: v for k, v in h.items() if v is not None},
                                     method=method or ("POST" if data else "GET"))
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if r.headers.get_content_type() == "application/json" else raw)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    call.app, call.base = app, base
    yield call
    srv.shutdown()
    srv.server_close()


def wait_job(call, jid, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        _, jobs = call("/api/jobs")
        j = next(j for j in jobs if j["id"] == jid)
        if j["state"] not in ("queued", "running"):
            return j
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_index_served(ui):
    code, body = ui("/")
    assert code == 200 and b"<title>mwb" in body


def test_api_requires_header_and_host(ui):
    code, body = ui("/api/status", headers={"X-MWB": None})
    assert code == 403
    code, body = ui("/api/status", headers={"Host": "evil.example:80"})
    assert code == 403 and "Host" in body["error"]


def test_info_bench_discover_plan(ui):
    code, info = ui("/api/info?repo=acme/tiny&vram=24")
    assert code == 200 and info["params"] == 1_000_000_000 and info["memory"][0]["fits"]
    code, b = ui("/api/bench?repo=acme/tiny")
    assert code == 200 and b["readme_tables"][0]["rows"][0][0] == "MMLU (5-shot)"
    code, rows = ui("/api/discover?task=text-generation&vram=24")
    assert code == 200 and {r["id"] for r in rows} == {"acme/tiny", "acme/mid"}
    code, p = ui("/api/plan?repo=acme/tiny")
    assert code == 200 and len(p["selected"]) == 4 and len(p["excluded"]) == 2
    code, p = ui("/api/plan?repo=acme/tiny&all_files=1")
    assert len(p["selected"]) == 6


def test_errors_mapped(ui):
    assert ui("/api/info?repo=acme/missing")[0] == 404
    assert ui("/api/info")[0] == 400
    assert ui("/api/info?repo=acme/tiny&vram=lots")[0] == 400
    assert ui("/api/nope")[0] == 404


def test_backup_job_then_verify_job(ui):
    code, job = ui("/api/backup", {"repo": "acme/tiny", "workers": 2})
    assert code == 200
    j = wait_job(ui, job["id"])
    assert j["state"] == "done", j
    assert j["result"]["downloaded"] == 4 and j["done"] == j["total"] > 0

    code, rows = ui("/api/backups")
    assert rows[0]["repo"] == "acme/tiny" and rows[0]["complete"]

    code, job = ui("/api/verify", {"path": rows[0]["path"]})
    j = wait_job(ui, job["id"])
    assert j["state"] == "done" and j["result"]["problems"] == {}

    snap = ui.app.dest / "acme--tiny" / "snapshots" / COMMIT
    (snap / "config.json").write_text("tampered")
    _, job = ui("/api/verify", {"path": str(snap)})
    j = wait_job(ui, job["id"])
    assert j["state"] == "failed" and "config.json" in j["result"]["problems"]


def test_verify_outside_dest_refused(ui, tmp_path_factory):
    code, body = ui("/api/verify", {"path": str(tmp_path_factory.mktemp("elsewhere"))})
    assert code == 400 and "inside" in body["error"]


def test_failed_backup_reports_error(ui):
    _, job = ui("/api/backup", {"repo": "acme/gated"})
    j = wait_job(ui, job["id"])
    assert j["state"] == "failed" and "401" in j["result"]["failed"]["model.safetensors"]


def test_cancel_job(ui, fake_hub):
    fake_hub.slow = 0.3  # slow every file response down so the cancel lands mid-job
    _, job = ui("/api/backup", {"repo": "acme/tiny", "workers": 1})
    code, _ = ui(f"/api/jobs/{job['id']}/cancel", {})
    assert code == 200
    j = wait_job(ui, job["id"])
    assert j["state"] == "cancelled"
    code, _ = ui("/api/jobs/clear", {})
    assert ui("/api/jobs")[1] == []
