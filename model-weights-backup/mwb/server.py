"""Local web UI: ``mwb ui`` serves a single page plus a small JSON API.

The server binds to 127.0.0.1 by default. It writes only under the backup
directory it was started with. Every API request must carry the
``X-MWB`` header: browsers cannot send that cross-origin without a CORS
preflight, which this server never approves, so other sites cannot drive it.
The Host header is checked too, which blocks DNS rebinding.
"""

from __future__ import annotations

import itertools
import json
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Optional

from . import __version__, bench, recommend
from .backup import BackupError, backup, list_backups, plan, verify
from .hub import Hub, HubError


class Job:
    _ids = itertools.count(1)

    def __init__(self, kind: str, title: str, params: dict):
        self.id = next(self._ids)
        self.kind = kind
        self.title = title
        self.params = params
        self.state = "queued"  # queued | running | done | failed | cancelled
        self.done = 0
        self.total = 0
        self.log: list = []
        self.result: Optional[dict] = None
        self.error: Optional[str] = None
        self.started = time.time()
        self.finished: Optional[float] = None
        self.cancel = threading.Event()
        self._rate_mark = (time.monotonic(), 0)
        self.rate = 0.0

    # listener protocol used by backup.Progress
    def on_progress(self, done: int, total: int) -> None:
        self.done, self.total = done, total
        now = time.monotonic()
        t0, d0 = self._rate_mark
        if now - t0 >= 1.0:
            self.rate = max(0.0, (done - d0) / (now - t0))
            self._rate_mark = (now, done)

    def on_log(self, msg: str) -> None:
        if msg:
            self.log.append(msg)
            del self.log[:-200]

    def to_dict(self) -> dict:
        return {
            "id": self.id, "kind": self.kind, "title": self.title, "params": self.params, "state": self.state,
            "done": self.done, "total": self.total, "rate": self.rate, "log": self.log[-50:],
            "result": self.result, "error": self.error, "started": self.started, "finished": self.finished,
        }


class App:
    def __init__(self, hub: Hub, dest: Path):
        self.hub = hub
        self.dest = Path(dest).resolve()
        self.jobs: dict = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------ jobs
    def start_job(self, job: Job, fn) -> Job:
        with self._lock:
            self.jobs[job.id] = job

        def run():
            job.state = "running"
            try:
                job.result = fn(job)
                if job.cancel.is_set():
                    job.state = "cancelled"
                elif job.result and job.result.get("failed"):
                    job.state = "failed"
                    job.error = f"{len(job.result['failed'])} file(s) failed; start again to resume"
                elif job.result and job.result.get("problems"):
                    job.state = "failed"
                    job.error = f"{len(job.result['problems'])} file(s) do not match the manifest"
                else:
                    job.state = "done"
            except (HubError, BackupError) as e:
                job.state, job.error = ("cancelled" if job.cancel.is_set() else "failed"), str(e)
            except Exception as e:  # noqa: BLE001
                job.state, job.error = "failed", f"{type(e).__name__}: {e}"
                job.on_log(traceback.format_exc())
            finally:
                job.finished = time.time()

        threading.Thread(target=run, daemon=True, name=f"mwb-job-{job.id}").start()
        return job

    def start_backup(self, body: dict) -> Job:
        repo = _req(body, "repo")
        revision = body.get("revision") or "main"
        include = [p for p in body.get("include") or [] if p]
        exclude = [p for p in body.get("exclude") or [] if p]
        smart = not body.get("all_files")
        workers = max(1, min(int(body.get("workers") or 4), 16))
        for j in self.jobs.values():
            if j.kind == "backup" and j.state in ("queued", "running") and j.params.get("repo") == repo:
                raise ValueError(f"a backup of {repo} is already running (job {j.id})")
        job = Job("backup", f"Backup {repo}@{revision}", {"repo": repo, "revision": revision, "include": include,
                                                           "exclude": exclude, "all_files": not smart})

        def fn(job):
            res = backup(self.hub, repo, self.dest, revision, include, exclude, smart, workers,
                         out=_NullOut(), listener=job, cancel=job.cancel)
            return {"snapshot": str(res.snapshot), "commit": res.commit, "downloaded": len(res.downloaded),
                    "already_present": len(res.skipped_existing), "excluded": len(res.excluded),
                    "failed": res.failed, "bytes": res.bytes_total}

        return self.start_job(job, fn)

    def start_verify(self, body: dict) -> Job:
        path = Path(_req(body, "path")).resolve()
        if self.dest not in path.parents:
            raise ValueError("path must be inside the backup directory")
        job = Job("verify", f"Verify {path.relative_to(self.dest)}", {"path": str(path)})
        return self.start_job(job, lambda job: verify(path, out=_NullOut(), listener=job, cancel=job.cancel))

    # ---------------------------------------------------------- routes
    def get(self, route: str, q: dict):
        if route == "/api/status":
            return {"version": __version__, "dest": str(self.dest), "endpoint": self.hub.endpoint,
                    "token": bool(self.hub.token)}
        if route == "/api/discover":
            return recommend.discover(self.hub, task=q.get("task") or None, search=q.get("search") or None,
                                      vram_gb=_float(q.get("vram")), sort=q.get("sort") or "downloads",
                                      limit=int(q.get("limit") or 20), library=q.get("library") or None)
        if route == "/api/info":
            return recommend.for_repo(self.hub, _req(q, "repo"), q.get("revision") or None,
                                      vram_gb=_float(q.get("vram")))
        if route == "/api/bench":
            return bench.collect(self.hub, _req(q, "repo"), q.get("revision") or None)
        if route == "/api/plan":
            p = plan(self.hub, _req(q, "repo"), q.get("revision") or "main", _split(q.get("include")),
                     _split(q.get("exclude")), smart=q.get("all_files") not in ("1", "true"))
            return {"commit": p["commit"], "selected": [f.to_dict() for f in p["selected"]],
                    "excluded": [f.to_dict() for f in p["excluded"]]}
        if route == "/api/backups":
            return list_backups(self.dest)
        if route == "/api/jobs":
            return [j.to_dict() for j in sorted(self.jobs.values(), key=lambda j: -j.id)]
        raise LookupError(route)

    def post(self, route: str, body: dict):
        if route == "/api/backup":
            return self.start_backup(body).to_dict()
        if route == "/api/verify":
            return self.start_verify(body).to_dict()
        if route.startswith("/api/jobs/") and route.endswith("/cancel"):
            job = self.jobs.get(int(route.split("/")[3]))
            if not job:
                raise LookupError(route)
            job.cancel.set()
            return job.to_dict()
        if route == "/api/jobs/clear":
            with self._lock:
                for jid in [j.id for j in self.jobs.values() if j.state not in ("queued", "running")]:
                    del self.jobs[jid]
            return {"ok": True}
        raise LookupError(route)


class _NullOut:
    def write(self, s):
        return len(s)

    def flush(self):
        pass

    def isatty(self):
        return False


def _req(d: dict, key: str) -> str:
    v = (d.get(key) or "").strip() if isinstance(d.get(key), str) else d.get(key)
    if not v:
        raise ValueError(f"missing '{key}'")
    return v


def _float(v) -> Optional[float]:
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        raise ValueError(f"not a number: {v!r}") from None


def _split(v: Optional[str]) -> list:
    return [p.strip() for p in (v or "").replace("\n", ",").split(",") if p.strip()]


def _index_html() -> bytes:
    return resources.files("mwb").joinpath("static/index.html").read_bytes()


def make_handler(app: App, allowed_hosts: Optional[set]):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"mwb/{__version__}"

        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                             "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj, default=str).encode(), "application/json")

        def _guard(self) -> bool:
            host = (self.headers.get("Host") or "").lower()
            if allowed_hosts is not None and host not in allowed_hosts:
                self._json(403, {"error": "unexpected Host header"})
                return False
            return True

        def _api(self, fn):
            if self.headers.get("X-MWB") != "1":
                return self._json(403, {"error": "missing X-MWB header"})
            try:
                self._json(200, fn())
            except LookupError as e:
                self._json(404, {"error": f"not found: {e}"})
            except ValueError as e:
                self._json(400, {"error": str(e)})
            except HubError as e:
                self._json(e.status if e.status in (401, 403, 404) else 502, {"error": str(e)})
            except BackupError as e:
                self._json(400, {"error": str(e)})

        def do_GET(self):
            if not self._guard():
                return
            u = urllib.parse.urlsplit(self.path)
            if u.path in ("/", "/index.html"):
                return self._send(200, _index_html(), "text/html; charset=utf-8")
            if u.path.startswith("/api/"):
                q = {k: v[-1] for k, v in urllib.parse.parse_qs(u.query).items()}
                return self._api(lambda: app.get(u.path, q))
            self._json(404, {"error": "not found"})

        def do_POST(self):
            if not self._guard():
                return
            u = urllib.parse.urlsplit(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            if n > 1_000_000:
                return self._json(413, {"error": "body too large"})
            raw = self.rfile.read(n) if n else b"{}"
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                return self._json(400, {"error": "invalid JSON"})
            self._api(lambda: app.post(u.path, body if isinstance(body, dict) else {}))

    return Handler


def serve(hub: Hub, dest: Path, host: str = "127.0.0.1", port: int = 8765, open_browser: bool = False):
    app = App(hub, dest)
    httpd = ThreadingHTTPServer((host, port), None)
    port = httpd.server_address[1]
    names = {"127.0.0.1", "localhost", "[::1]", host}
    allowed = None if host in ("0.0.0.0", "::", "") else {f"{n}:{port}" for n in names} | names
    httpd.RequestHandlerClass = make_handler(app, allowed)
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}/"
    print(f"mwb UI on {url}  (backups -> {app.dest})  Ctrl-C to stop")
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("warning: listening beyond localhost; anyone who can reach this port can start downloads")
    if open_browser:
        import webbrowser

        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return app
