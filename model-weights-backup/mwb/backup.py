"""Download a pinned snapshot of a model repo, resumably, with integrity checks.

Layout under ``dest``::

    <dest>/<org>--<name>/
        refs/<revision>               -> commit sha the revision resolved to
        snapshots/<sha>/...           the files, as in the repo
        snapshots/<sha>/.mwb/manifest.json
        snapshots/<sha>/.mwb/model_info.json
"""

from __future__ import annotations

import concurrent.futures as cf
import datetime as _dt
import hashlib
import http.client
import json
import os
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .hub import Hub, HubError, RepoFile
from .weights import human_bytes, select_files

MANIFEST_DIR = ".mwb"
MANIFEST = "manifest.json"
CHUNK = 1 << 20


class BackupError(Exception):
    pass


class BackupCancelled(BackupError):
    pass


def repo_dir(dest: Path, repo: str) -> Path:
    return Path(dest) / repo.replace("/", "--")


def _safe_join(root: Path, rel: str) -> Path:
    p = (root / rel).resolve()
    if root.resolve() not in p.parents and p != root.resolve():
        raise BackupError(f"refusing path outside snapshot: {rel!r}")
    return p


def file_hashes(path: Path, size: int, progress: Optional[Callable[[int], None]] = None) -> tuple:
    """Return (sha256, git_blob_sha1) of a file."""
    sha = hashlib.sha256()
    git = hashlib.sha1(b"blob %d\0" % size)
    with open(path, "rb") as fh:
        while True:
            buf = fh.read(CHUNK)
            if not buf:
                break
            sha.update(buf)
            git.update(buf)
            if progress:
                progress(len(buf))
    return sha.hexdigest(), git.hexdigest()


def check_file(path: Path, rf: RepoFile, progress: Optional[Callable[[int], None]] = None) -> Optional[str]:
    """Return None if ``path`` matches ``rf``, else a reason string."""
    if not path.exists():
        return "missing"
    actual = path.stat().st_size
    if actual != rf.size:
        return f"size {actual} != expected {rf.size}"
    sha, git = file_hashes(path, rf.size, progress)
    if rf.sha256 and sha != rf.sha256:
        return "sha256 mismatch"
    if not rf.sha256 and rf.git_oid and git != rf.git_oid:
        return "git oid mismatch"
    return None


@dataclass
class Progress:
    total: int
    out: object = field(default_factory=lambda: sys.stderr)
    done: int = 0
    listener: Optional[object] = None  # has on_progress(done, total) and on_log(msg)
    cancel: Optional[threading.Event] = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _last: float = 0.0
    _start: float = field(default_factory=time.monotonic)

    def add(self, n: int) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise BackupCancelled("cancelled")
        with self._lock:
            self.done += n
            if self.listener is not None:
                self.listener.on_progress(self.done, self.total)
            now = time.monotonic()
            tty = getattr(self.out, "isatty", lambda: False)()
            if tty and (now - self._last >= 1.0 or self.done >= self.total):
                self._last = now
                self._render(now)

    def log(self, msg: str) -> None:
        if self.listener is not None:
            self.listener.on_log(msg.strip())
        with self._lock:
            prefix = "\r\033[K" if getattr(self.out, "isatty", lambda: False)() else ""
            print(f"{prefix}{msg}", file=self.out, flush=True)

    def _render(self, now: float) -> None:
        pct = 100.0 * self.done / self.total if self.total else 100.0
        rate = self.done / max(now - self._start, 1e-6)
        print(
            f"\r\033[K  {pct:5.1f}%  {human_bytes(self.done)} / {human_bytes(self.total)}  "
            f"{human_bytes(rate)}/s",
            end="",
            file=self.out,
            flush=True,
        )


@dataclass
class BackupResult:
    snapshot: Path
    commit: str
    downloaded: list
    skipped_existing: list
    excluded: list
    failed: dict
    bytes_total: int

    @property
    def ok(self) -> bool:
        return not self.failed


def plan(hub: Hub, repo: str, revision: str = "main", include=(), exclude=(), smart: bool = True) -> dict:
    info = hub.model_info(repo, revision)
    commit = info.get("sha") or revision
    files = hub.list_files(repo, commit)
    selected, excluded = select_files(files, list(include), list(exclude), smart=smart)
    return {"info": info, "commit": commit, "selected": selected, "excluded": excluded}


def backup(
    hub: Hub,
    repo: str,
    dest: Path,
    revision: str = "main",
    include=(),
    exclude=(),
    smart: bool = True,
    workers: int = 4,
    rehash_existing: bool = False,
    out=None,
    listener=None,
    cancel: Optional[threading.Event] = None,
) -> BackupResult:
    out = out or sys.stderr
    p = plan(hub, repo, revision, include, exclude, smart)
    info, commit, selected = p["info"], p["commit"], p["selected"]
    if not selected:
        raise BackupError("no files matched the include/exclude filters")

    rdir = repo_dir(dest, repo)
    snap = rdir / "snapshots" / commit
    snap.mkdir(parents=True, exist_ok=True)

    todo, existing = [], []
    for rf in selected:
        target = _safe_join(snap, rf.path)
        if target.exists() and target.stat().st_size == rf.size:
            if not rehash_existing or check_file(target, rf) is None:
                existing.append(rf)
                continue
        todo.append(rf)

    need = sum(rf.size - _part_size(_safe_join(snap, rf.path)) for rf in todo)
    free = shutil.disk_usage(snap).free
    if need > free:
        raise BackupError(f"not enough disk space: need {human_bytes(need)}, free {human_bytes(free)}")

    total = sum(rf.size for rf in todo)
    print(
        f"{repo}@{commit[:12]}: {len(selected)} files ({human_bytes(sum(f.size for f in selected))}), "
        f"{len(existing)} already present, {len(todo)} to download ({human_bytes(total)})",
        file=out,
    )
    if listener is not None:
        listener.on_log(f"{len(selected)} files, {len(existing)} already present, {len(todo)} to download")
    prog = Progress(total=total, out=out, listener=listener, cancel=cancel, done=sum(_part_size(_safe_join(snap, rf.path)) for rf in todo))
    failed: dict = {}
    done: list = []
    if todo:
        with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futs = {pool.submit(_download_one, hub, repo, commit, snap, rf, prog): rf for rf in todo}
            for fut in cf.as_completed(futs):
                rf = futs[fut]
                try:
                    fut.result()
                    done.append(rf)
                except BackupCancelled:
                    failed[rf.path] = "cancelled"
                except Exception as e:  # noqa: BLE001 - record and continue with other files
                    failed[rf.path] = str(e)
                    prog.log(f"FAILED {rf.path}: {e}")
        print(file=out)

    _write_manifest(snap, repo, revision, commit, info, selected, failed)
    (rdir / "refs").mkdir(exist_ok=True)
    (rdir / "refs" / revision.replace("/", "--")).write_text(commit + "\n")
    return BackupResult(snap, commit, done, existing, p["excluded"], failed, sum(f.size for f in selected))


def _part_size(target: Path) -> int:
    part = target.with_name(target.name + ".part")
    return part.stat().st_size if part.exists() else 0


def _download_one(hub: Hub, repo: str, commit: str, snap: Path, rf: RepoFile, prog: Progress) -> None:
    if prog.cancel is not None and prog.cancel.is_set():
        raise BackupCancelled("cancelled")
    target = _safe_join(snap, rf.path)
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")

    for attempt in range(3):
        start = part.stat().st_size if part.exists() else 0
        if start > rf.size:
            part.unlink()
            start = 0
        sha = hashlib.sha256()
        git = hashlib.sha1(b"blob %d\0" % rf.size)
        if start:
            with open(part, "rb") as fh:  # re-hash what we already have
                for buf in iter(lambda: fh.read(CHUNK), b""):
                    sha.update(buf)
                    git.update(buf)
        try:
            if start == rf.size:
                pass  # fully downloaded earlier, only verification left
            else:
                resp = hub.open_file(repo, commit, rf.path, start=start)
                with resp:
                    mode = "ab"
                    if start and resp.status != 206:  # server ignored Range: restart
                        prog.add(-start)
                        start, mode = 0, "wb"
                        sha = hashlib.sha256()
                        git = hashlib.sha1(b"blob %d\0" % rf.size)
                    with open(part, mode) as fh:
                        for buf in iter(lambda: resp.read(CHUNK), b""):
                            fh.write(buf)
                            sha.update(buf)
                            git.update(buf)
                            prog.add(len(buf))
        except (HubError, OSError, http.client.HTTPException) as e:
            permanent = isinstance(e, HubError) and e.status is not None and 400 <= e.status < 500 and e.status != 429
            if permanent or attempt == 2:
                raise
            prog.log(f"retrying {rf.path} after error: {e}")
            time.sleep(2 ** attempt)
            continue

        got = part.stat().st_size
        if got != rf.size:
            if attempt == 2:
                raise BackupError(f"incomplete download: {got} of {rf.size} bytes")
            continue
        bad = None
        if rf.sha256 and sha.hexdigest() != rf.sha256:
            bad = "sha256 mismatch"
        elif not rf.sha256 and rf.git_oid and git.hexdigest() != rf.git_oid:
            bad = "git blob oid mismatch"
        if bad:
            part.unlink()
            prog.add(-got)
            if attempt == 2:
                raise BackupError(f"{bad} (corrupt download removed)")
            prog.log(f"{rf.path}: {bad}, downloading again")
            continue
        os.replace(part, target)
        prog.log(f"  ok  {rf.path} ({human_bytes(rf.size)})")
        return


def _write_manifest(snap: Path, repo: str, revision: str, commit: str, info: dict, files: list, failed: dict):
    mdir = snap / MANIFEST_DIR
    mdir.mkdir(exist_ok=True)
    card = info.get("cardData") or {}
    manifest = {
        "tool": "mwb",
        "repo": repo,
        "revision": revision,
        "commit": commit,
        "backed_up_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "endpoint": "huggingface",
        "license": card.get("license") or _tag_value(info.get("tags") or [], "license"),
        "gated": info.get("gated", False),
        "pipeline_tag": info.get("pipeline_tag"),
        "complete": not failed,
        "failed": failed,
        "files": [rf.to_dict() for rf in files],
    }
    (mdir / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
    (mdir / "model_info.json").write_text(json.dumps(info, indent=2, default=str) + "\n")


def _tag_value(tags: list, prefix: str) -> Optional[str]:
    for t in tags:
        if t.startswith(prefix + ":"):
            return t.split(":", 1)[1]
    return None


def load_manifest(snapshot: Path) -> dict:
    mpath = Path(snapshot) / MANIFEST_DIR / MANIFEST
    if not mpath.exists():
        raise BackupError(f"no manifest at {mpath}")
    return json.loads(mpath.read_text())


def resolve_snapshot(path: Path) -> Path:
    """Accept a snapshot dir or a repo dir (uses the newest snapshot)."""
    path = Path(path)
    if (path / MANIFEST_DIR / MANIFEST).exists():
        return path
    snaps = sorted((path / "snapshots").glob("*/" + MANIFEST_DIR + "/" + MANIFEST), key=lambda p: p.stat().st_mtime)
    if snaps:
        return snaps[-1].parent.parent
    raise BackupError(f"{path} is not a snapshot or repo backup directory")


def verify(snapshot: Path, out=None, listener=None, cancel: Optional[threading.Event] = None) -> dict:
    out = out or sys.stderr
    snap = resolve_snapshot(snapshot)
    m = load_manifest(snap)
    problems = {}
    prog = Progress(total=sum(d["size"] for d in m["files"]), out=out, listener=listener, cancel=cancel)
    for d in m["files"]:
        rf = RepoFile(path=d["path"], size=d["size"], git_oid=d.get("git_oid", ""), sha256=d.get("sha256", ""))
        reason = check_file(_safe_join(snap, rf.path), rf, prog.add)
        if reason:
            problems[rf.path] = reason
            print(f"  BAD  {rf.path}: {reason}", file=out)
    return {"snapshot": str(snap), "repo": m["repo"], "commit": m["commit"], "files": len(m["files"]), "problems": problems}


def list_backups(dest: Path) -> list:
    rows = []
    for mpath in sorted(Path(dest).glob(f"*/snapshots/*/{MANIFEST_DIR}/{MANIFEST}")):
        try:
            m = json.loads(mpath.read_text())
        except ValueError:
            continue
        rows.append(
            {
                "repo": m.get("repo"),
                "revision": m.get("revision"),
                "commit": m.get("commit", "")[:12],
                "files": len(m.get("files", [])),
                "size": sum(f.get("size", 0) for f in m.get("files", [])),
                "complete": m.get("complete", False),
                "backed_up_at": m.get("backed_up_at"),
                "license": m.get("license"),
                "path": str(mpath.parent.parent),
            }
        )
    return rows
