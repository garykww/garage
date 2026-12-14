"""Minimal Hugging Face Hub client built on the standard library.

Only the public, unauthenticated-friendly endpoints are used:

* ``GET /api/models/{repo}[/revision/{rev}]``      model metadata
* ``GET /api/models/{repo}/tree/{rev}?recursive=1`` file listing (paginated)
* ``GET /api/models?search=...``                    model search
* ``GET /{repo}/resolve/{rev}/{path}``              file download (redirects to a CDN)

A token (``HF_TOKEN`` / ``--token``) is sent only to the Hub host itself; it is
stripped when a download redirects to another host, because signed CDN URLs
reject a second auth mechanism and the token should not leak there anyway.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional

DEFAULT_ENDPOINT = "https://huggingface.co"
USER_AGENT = "mwb/0.1 (model-weights-backup; python-urllib)"


class HubError(Exception):
    """An HTTP or protocol error talking to the Hub."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class _StripAuthOnCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            old_host = urllib.parse.urlsplit(req.full_url).netloc
            new_host = urllib.parse.urlsplit(new.full_url).netloc
            if old_host != new_host:
                for name in list(new.headers):
                    if name.lower() == "authorization":
                        del new.headers[name]
                new.unredirected_hdrs.pop("Authorization", None)
        return new


@dataclass
class RepoFile:
    path: str
    size: int
    git_oid: str = ""
    sha256: str = ""  # set for LFS / Xet-backed files

    @property
    def is_lfs(self) -> bool:
        return bool(self.sha256)

    @classmethod
    def from_tree_entry(cls, entry: dict) -> "RepoFile":
        lfs = entry.get("lfs") or {}
        return cls(
            path=entry["path"],
            size=int(lfs.get("size", entry.get("size", 0)) or 0),
            git_oid=entry.get("oid", ""),
            sha256=lfs.get("oid", "") or lfs.get("sha256", ""),
        )

    def to_dict(self) -> dict:
        return {"path": self.path, "size": self.size, "git_oid": self.git_oid, "sha256": self.sha256}


@dataclass
class Hub:
    endpoint: str = field(default_factory=lambda: os.environ.get("HF_ENDPOINT", DEFAULT_ENDPOINT))
    token: Optional[str] = field(
        default_factory=lambda: os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
    )
    timeout: float = 60.0
    retries: int = 3

    def __post_init__(self) -> None:
        self.endpoint = self.endpoint.rstrip("/")
        self._opener = urllib.request.build_opener(_StripAuthOnCrossHostRedirect())

    # ------------------------------------------------------------------ http
    def _headers(self, extra: Optional[dict] = None) -> dict:
        h = {"User-Agent": USER_AGENT}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        if extra:
            h.update(extra)
        return h

    def open(self, url: str, headers: Optional[dict] = None):
        """Open a URL with retries on transient errors. Returns the response."""
        delay = 1.0
        last: Optional[Exception] = None
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(url, headers=self._headers(headers))
            try:
                return self._opener.open(req, timeout=self.timeout)
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    retry_after = e.headers.get("Retry-After") if e.headers else None
                    time.sleep(float(retry_after) if retry_after and retry_after.isdigit() else delay)
                    delay *= 2
                    last = e
                    continue
                raise HubError(_describe_http_error(e, url), status=e.code) from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                last = e
                if attempt < self.retries:
                    time.sleep(delay)
                    delay *= 2
                    continue
        raise HubError(f"network error for {url}: {last}")

    def get_json(self, path: str, params: Optional[list] = None) -> Any:
        data, _ = self._get_json_with_link(self._url(path, params))
        return data

    def _get_json_with_link(self, url: str):
        with self.open(url, {"Accept": "application/json"}) as resp:
            body = resp.read()
            link = resp.headers.get("Link", "")
        try:
            return json.loads(body.decode("utf-8")), _next_link(link)
        except ValueError:
            raise HubError(f"invalid JSON from {url}") from None

    def _url(self, path: str, params: Optional[list] = None) -> str:
        url = self.endpoint + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return url

    # ------------------------------------------------------------------- api
    def model_info(self, repo: str, revision: Optional[str] = None) -> dict:
        path = f"/api/models/{_q(repo)}"
        if revision:
            path += f"/revision/{urllib.parse.quote(revision, safe='')}"
        return self.get_json(path)

    def list_files(self, repo: str, revision: str) -> list:
        url = self._url(
            f"/api/models/{_q(repo)}/tree/{urllib.parse.quote(revision, safe='')}",
            [("recursive", "true"), ("expand", "false")],
        )
        files = []
        while url:
            page, url = self._get_json_with_link(url)
            for entry in page:
                if entry.get("type") == "file":
                    files.append(RepoFile.from_tree_entry(entry))
        return files

    def search_models(
        self,
        search: Optional[str] = None,
        task: Optional[str] = None,
        filters: Optional[list] = None,
        sort: str = "downloads",
        limit: int = 20,
        expand: Optional[list] = None,
    ) -> list:
        params: list = []
        if search:
            params.append(("search", search))
        if task:
            params.append(("pipeline_tag", task))
        for f in filters or []:
            params.append(("filter", f))
        params += [("sort", sort), ("direction", "-1"), ("limit", str(limit))]
        for e in expand or []:
            params.append(("expand[]", e))
        return self.get_json("/api/models", params)

    def file_url(self, repo: str, revision: str, path: str) -> str:
        return (
            f"{self.endpoint}/{_q(repo)}/resolve/{urllib.parse.quote(revision, safe='')}/"
            f"{urllib.parse.quote(path)}"
        )

    def read_text(self, repo: str, revision: str, path: str, max_bytes: int = 2_000_000) -> Optional[str]:
        try:
            with self.open(self.file_url(repo, revision, path)) as resp:
                return resp.read(max_bytes).decode("utf-8", errors="replace")
        except HubError as e:
            if e.status == 404:
                return None
            raise

    def open_file(self, repo: str, revision: str, path: str, start: int = 0):
        """Open a file for streaming. With ``start`` > 0 a Range request is sent;
        check ``resp.status == 206`` to know whether the server honoured it."""
        headers = {"Range": f"bytes={start}-"} if start else None
        return self.open(self.file_url(repo, revision, path), headers)

def _q(repo: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.\-]+(/[A-Za-z0-9_.\-]+)?", repo):
        raise HubError(f"invalid repo id: {repo!r} (expected 'org/name')")
    return repo


def _next_link(link_header: str) -> Optional[str]:
    for part in link_header.split(","):
        m = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', part)
        if m:
            return m.group(1)
    return None


def _describe_http_error(e: urllib.error.HTTPError, url: str) -> str:
    hint = ""
    if e.code == 401:
        hint = " (repo is private/gated or the token is invalid; set HF_TOKEN)"
    elif e.code == 403:
        hint = " (gated repo: accept the license on the model page and set HF_TOKEN)"
    elif e.code == 404:
        hint = " (repo, revision or file not found)"
    return f"HTTP {e.code} for {url}{hint}"
