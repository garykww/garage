"""A local fake of the Hugging Face Hub API, served over real HTTP."""

import hashlib
import json
import re
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

COMMIT = "0123456789abcdef0123456789abcdef01234567"

README = """---
license: apache-2.0
---
# Tiny model

Some intro text with a | pipe.

## Evaluation

| Benchmark | Tiny-1B | Other-1B |
|-----------|--------:|---------:|
| MMLU (5-shot) | **45.1** | 43.0 |
| GSM8K | 30.2 | 28.9 |
| [HumanEval](https://example.com) | 20.1 | 18.0 |

## Hardware

| GPU | Count |
|---|---|
| H100 | 8 |
"""


def git_oid(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def make_repo(files: dict, lfs_suffixes=(".safetensors", ".bin", ".onnx", ".gguf")):
    entries = []
    for path, data in files.items():
        e = {"type": "file", "path": path, "size": len(data), "oid": git_oid(data)}
        if path.endswith(lfs_suffixes):
            e["lfs"] = {"oid": hashlib.sha256(data).hexdigest(), "size": len(data), "pointerSize": 130}
            e["size"] = len(data)
        entries.append(e)
    return entries


class FakeHubState:
    def __init__(self):
        big = bytes(range(256)) * 4096  # 1 MiB
        self.repos = {
            "acme/tiny": {
                "info": {
                    "id": "acme/tiny", "sha": COMMIT, "pipeline_tag": "text-generation", "gated": False,
                    "downloads": 1234, "likes": 56, "tags": ["license:apache-2.0"],
                    "safetensors": {"parameters": {"BF16": 1_000_000_000}, "total": 1_000_000_000},
                    "cardData": {
                        "license": "apache-2.0",
                        "model-index": [{
                            "name": "tiny",
                            "results": [{
                                "task": {"type": "text-generation"},
                                "dataset": {"name": "ARC Challenge", "type": "ai2_arc", "config": "ARC-Challenge"},
                                "metrics": [{"type": "acc_norm", "value": 51.25, "name": "normalized accuracy"}],
                                "source": {"name": "Open LLM Leaderboard", "url": "https://example.com"},
                            }],
                        }],
                    },
                },
                "files": {
                    "config.json": b'{"hidden_size": 8}\n',
                    "README.md": README.encode(),
                    "model.safetensors": big + b"tail",
                    "pytorch_model.bin": b"pickle" * 1000,
                    "onnx/model.onnx": b"onnx" * 500,
                    "sub dir/tok en.json": b'{"x": 1}',
                },
            },
            "acme/tiny-GGUF": {
                "info": {"id": "acme/tiny-GGUF", "sha": "f" * 40, "pipeline_tag": "text-generation",
                         "gguf": {"total": 8_000_000_000}, "cardData": {"license": "other", "base_model": "acme/tiny"}},
                "files": {
                    "tiny.Q2_K.gguf": b"a" * 300,
                    "tiny.Q4_K_M.gguf": b"b" * 500,
                    "tiny-Q8_0-00001-of-00002.gguf": b"c" * 400,
                    "tiny-Q8_0-00002-of-00002.gguf": b"c" * 400,
                    "mmproj-tiny-f16.gguf": b"m" * 50,
                    "README.md": b"# no benchmarks here\n",
                },
            },
            "acme/gated": {
                "info": {"id": "acme/gated", "sha": "e" * 40, "gated": "manual", "cardData": {"license": "llama3"}},
                "files": {"model.safetensors": b"secret" * 10},
                "token": "hf_good",
            },
        }
        for r in self.repos.values():
            r["tree"] = make_repo(r["files"])
        self.search_results = [
            {"id": "acme/huge", "downloads": 900, "likes": 10, "pipeline_tag": "text-generation",
             "safetensors": {"parameters": {"BF16": 70_000_000_000}, "total": 70_000_000_000}, "lastModified": "2026-10-01T00:00:00Z"},
            {"id": "acme/tiny", "downloads": 500, "likes": 5, "pipeline_tag": "text-generation",
             "safetensors": {"parameters": {"BF16": 1_000_000_000}, "total": 1_000_000_000}, "lastModified": "2026-11-01T00:00:00Z"},
            {"id": "acme/mid", "downloads": 300, "likes": 3, "pipeline_tag": "text-generation",
             "safetensors": {"parameters": {"BF16": 14_000_000_000}, "total": 14_000_000_000}},
        ]
        self.requests = []  # (path, headers)
        self.truncate_once = set()  # file paths to cut short on first download
        self.ignore_range = False
        self.tree_page_size = 2
        self.slow = 0.0  # seconds to sleep before serving file bytes


def make_handler(state: FakeHubState, cdn_host: str):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200, headers=None):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self, repo):
            tok = state.repos[repo].get("token")
            return tok is None or self.headers.get("Authorization") == f"Bearer {tok}"

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(u.path)
            q = urllib.parse.parse_qs(u.query)
            state.requests.append((path, dict(self.headers)))

            if path == "/api/models":
                filt = q.get("filter", [])
                if "base_model:quantized:acme/tiny" in filt:
                    return self._json([{"id": "acme/tiny-GGUF", "downloads": 77, "likes": 2}])
                if any(f.startswith("base_model:") for f in filt):
                    return self._json([])
                res = state.search_results
                if "search" in q:
                    res = [m for m in res if q["search"][0] in m["id"]]
                return self._json(res[: int(q.get("limit", ["20"])[0])])

            m = re.fullmatch(r"/api/models/([^/]+/[^/]+)/tree/([^/]+)", path)
            if m:
                repo = m.group(1)
                if repo not in state.repos:
                    return self._json({"error": "not found"}, 404)
                tree = state.repos[repo]["tree"]
                off = int(q.get("cursor", ["0"])[0])
                page = tree[off: off + state.tree_page_size]
                hdr = {}
                if off + state.tree_page_size < len(tree):
                    nxt = f"http://{self.headers['Host']}{u.path}?recursive=true&cursor={off + state.tree_page_size}"
                    hdr["Link"] = f'<{nxt}>; rel="next"'
                return self._json(page, headers=hdr)

            m = re.fullmatch(r"/api/models/([^/]+/[^/]+)(?:/revision/([^/]+))?", path)
            if m:
                repo = m.group(1)
                if repo not in state.repos:
                    return self._json({"error": "Repository not found"}, 404)
                return self._json(state.repos[repo]["info"])

            m = re.fullmatch(r"/([^/]+/[^/]+)/resolve/([^/]+)/(.+)", path)
            if m:
                repo, _rev, fpath = m.groups()
                r = state.repos.get(repo)
                if not r or fpath not in r["files"]:
                    return self._json({"error": "Entry not found"}, 404)
                if not self._authorized(repo):
                    return self._json({"error": "gated"}, 403 if self.headers.get("Authorization") else 401)
                if fpath.endswith((".safetensors", ".gguf", ".bin", ".onnx")):
                    # LFS-style: redirect to a "CDN" on a different host
                    loc = f"http://{cdn_host}/cdn/{urllib.parse.quote(repo, safe='')}/{urllib.parse.quote(fpath)}"
                    self.send_response(302)
                    self.send_header("Location", loc)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                return self._serve(r["files"][fpath], fpath)

            m = re.fullmatch(r"/cdn/([^/]+)/(.+)", u.path)
            if m:
                repo = urllib.parse.unquote(m.group(1))
                fpath = urllib.parse.unquote(m.group(2))
                if self.headers.get("Authorization"):
                    return self._json({"error": "Only one auth mechanism allowed"}, 400)
                return self._serve(state.repos[repo]["files"][fpath], fpath)

            self._json({"error": "unknown route"}, 404)

        def _serve(self, data, fpath):
            if state.slow:
                import time
                time.sleep(state.slow)
            start = 0
            rng = self.headers.get("Range")
            if rng and not state.ignore_range:
                start = int(re.match(r"bytes=(\d+)-", rng).group(1))
            body = data[start:]
            truncate = fpath in state.truncate_once
            if truncate:
                state.truncate_once.discard(fpath)
            self.send_response(206 if start else 200)
            self.send_header("Content-Length", str(len(body)))
            if start:
                self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
            self.end_headers()
            if truncate:
                self.wfile.write(body[: len(body) // 2])
                self.wfile.flush()
                self.connection.shutdown(2)
                return
            self.wfile.write(body)

    return H


@pytest.fixture
def fake_hub():
    state = FakeHubState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), None)
    port = server.server_address[1]
    # API on 127.0.0.1, "CDN" on localhost: a different host, so auth must be stripped.
    server.RequestHandlerClass = make_handler(state, f"localhost:{port}")
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    state.endpoint = f"http://127.0.0.1:{port}"
    yield state
    server.shutdown()
    server.server_close()
