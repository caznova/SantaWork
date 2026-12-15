"""Built-in Code Index folder watcher: one daemon thread inside CentralServicesManager (no launchd).

Settings + folders persist in <state_dir>/central/codeindex_watcher.json. Each tick compares a
per-folder (rel_path -> (mtime_ns, size)) fingerprint; unchanged folders cost one stat walk and zero
embeddings. Changed folders are indexed locally on the Mesh Master (SHA-256 chunk cache keeps it
incremental) or delta-synced (/sync/begin -> /sync/files -> /sync/commit) to the remote Master
through manager.handle_http('code-index', ...) on a Follower.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

from .builtin_codeindex import BINARY_EXTS, MAX_FILE_BYTES, SKIP_DIRS, _gitignore_patterns, _ignored

DEFAULTS = {"enabled": True, "poll_interval_seconds": 5.0, "auto_add_active_projects": True,
            "auto_discover_roots": False, "scan_roots": ["~/projects"]}
JANITOR_EVERY_S = 3600.0
DISCOVER_EVERY_S = 300.0

def _project_id(path: Path) -> str:
    return re.sub(r"[^a-z0-9._-]+", "_", path.name.lower()).strip("_") or "project"

class CodeIndexWatcher:
    def __init__(self, manager):
        self.manager = manager
        self.codeindex = manager.codeindex
        self.path = Path(manager.state_dir) / "central" / "codeindex_watcher.json"
        self.temp_prefixes = [p for p in {"/tmp", "/private/tmp", "/var/folders", "/private/var/folders",
                                          os.path.realpath(tempfile.gettempdir())} if p]
        self._lock = threading.RLock()
        self._fp: dict = {}
        self._stop = threading.Event()
        self._thread = None
        self._last_janitor = self._last_discover = 0.0
        self.cfg = self._load()

    # ------------------------------------------------------------------ persistence

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            data = {}
        cfg = {**DEFAULTS, **{k: data[k] for k in DEFAULTS if k in data}}
        cfg["folders"] = [f for f in data.get("folders") or [] if isinstance(f, dict) and f.get("path")]
        return cfg

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.cfg, indent=2))
        os.replace(tmp, self.path)

    def settings(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self.cfg))

    def update_settings(self, body: dict) -> dict:
        with self._lock:
            for key in ("enabled", "auto_add_active_projects", "auto_discover_roots"):
                if key in body:
                    self.cfg[key] = bool(body[key])
            if "poll_interval_seconds" in body:
                self.cfg["poll_interval_seconds"] = max(1.0, min(float(body["poll_interval_seconds"]), 3600.0))
            if "scan_roots" in body:
                roots = body["scan_roots"]
                if isinstance(roots, str):
                    roots = [r for r in re.split(r"[\n,]", roots)]
                self.cfg["scan_roots"] = [str(r).strip() for r in roots or [] if str(r).strip()][:20]
            self._save()
            return self.settings()

    # ------------------------------------------------------------------ folders

    def _rejected(self, path: Path) -> str | None:
        s = str(path)
        if not path.is_dir():
            return "not a directory"
        if ".worktrees" in path.parts:
            return "linked .worktrees are not watched"
        if any(s == p or s.startswith(p.rstrip("/") + "/") for p in self.temp_prefixes):
            return "temporary directories are not watched"
        return None

    def _find(self, ref: str):
        ref = str(ref or "").strip()
        resolved = str(Path(ref).expanduser().resolve()) if ref else ""
        for f in self.cfg["folders"]:
            if f["path"] in (ref, resolved) or f.get("project_id") == ref:
                return f
        return None

    def add_folder(self, path, project_id=None, added_by: str = "manual", index_now: bool = True) -> dict:
        root = Path(str(path or "")).expanduser().resolve()
        why = self._rejected(root)
        if why:
            return {"status": "error", "error": f"{why}: {root}"}
        with self._lock:
            folder = self._find(str(root))
            if folder is None:
                pid = str(project_id or "").strip() or _project_id(root)
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", pid):
                    return {"status": "error", "error": "project_id must be an identifier"}
                folder = {"path": str(root), "project_id": pid, "enabled": True, "added_by": added_by,
                          "added_at": time.time(), "last_synced_at": None, "last_generation": None,
                          "files_indexed": 0, "status": "idle", "last_error": None}
                self.cfg["folders"].append(folder)
                self._save()
            else:
                folder["enabled"] = True
        if index_now:
            self.sync_folder(folder, force=True)
        return {"status": "ok", "folder": dict(folder)}

    def remove_folder(self, path_or_project_id, delete_index: bool = False) -> dict:
        with self._lock:
            folder = self._find(path_or_project_id)
            if folder is None:
                return {"status": "error", "error": "unknown folder"}
            self.cfg["folders"].remove(folder)
            self._fp.pop(folder["path"], None)
            self._save()
        if delete_index:
            self.codeindex.delete_project({"project_id": folder["project_id"]})
        return {"status": "ok", "removed": folder, "index_deleted": bool(delete_index)}

    def git_root(self, cwd) -> Path | None:
        try:
            cur = Path(str(cwd)).expanduser().resolve()
        except (OSError, RuntimeError):
            return None
        for d in (cur, *cur.parents):
            git = d / ".git"
            if git.is_dir():
                return None if self._rejected(d) else d
            if git.exists():  # .git file = linked worktree
                return None
        return None

    def notify_active_cwd(self, cwd) -> dict | None:
        if not (self.cfg["enabled"] and self.cfg["auto_add_active_projects"]):
            return None
        root = self.git_root(cwd)
        if root is None or self._find(str(root)):
            return None
        return self.add_folder(root, added_by="auto_session", index_now=False)

    def discover_roots(self) -> list:
        added = []
        for base in self.cfg.get("scan_roots") or []:
            try:
                children = sorted(Path(base).expanduser().iterdir())
            except OSError:
                continue
            for child in children:
                if (child / ".git").is_dir() and not self._find(str(child.resolve())):
                    res = self.add_folder(child, added_by="auto_root", index_now=False)
                    if res.get("status") == "ok":
                        added.append(res["folder"]["path"])
        return added

    # ------------------------------------------------------------------ scanning + sync

    def _scan(self, root: Path) -> dict:
        patterns = _gitignore_patterns(root)
        out = {}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            rel_dir = os.path.relpath(dirpath, root)
            for name in filenames:
                rel = name if rel_dir == "." else f"{rel_dir}/{name}"
                if name.startswith(".") or Path(name).suffix.lower() in BINARY_EXTS \
                        or _ignored(rel, name, patterns):
                    continue
                try:
                    st = os.stat(os.path.join(dirpath, name))
                except OSError:
                    continue
                if st.st_size <= MAX_FILE_BYTES:
                    out[rel] = (st.st_mtime_ns, st.st_size)
        return out

    def sync_folder(self, folder: dict, force: bool = False) -> dict:
        root = Path(folder["path"])
        if not root.is_dir():
            folder.update(status="error", last_error="folder missing")
            return {"status": "error", "error": "folder missing"}
        fp = self._scan(root)
        prev = self._fp.get(folder["path"])
        if not force and prev == fp:
            return {"status": "unchanged"}
        folder.update(status="indexing", last_error=None)
        try:
            if self.manager.is_master():
                res = self.codeindex.index_local_project(folder["project_id"], str(root))
                gone = [r[0] for r in self.codeindex._con.execute(
                    "SELECT path FROM files WHERE project_id=? AND worktree_id='local'",
                    (folder["project_id"],)).fetchall() if r[0] not in fp]
                for rel in gone:
                    self.codeindex._drop_file(folder["project_id"], "local", rel)
                res["deleted"] = len(gone)
                generation = None
            else:
                res = self._delta_sync(folder["project_id"], root, fp)
                generation = res.get("generation")
            if res.get("status") not in ("ok", "ready"):
                raise RuntimeError(res.get("error") or json.dumps(res)[:300])
            self._fp[folder["path"]] = fp
            folder.update(status="ready", last_synced_at=time.time(), files_indexed=len(fp),
                          last_generation=generation or folder.get("last_generation"))
        except Exception as exc:
            folder.update(status="error", last_error=str(exc)[:300])
            res = {"status": "error", "error": str(exc)}
        with self._lock:
            self._save()
        return res

    def _delta_sync(self, project_id: str, root: Path, fp: dict) -> dict:
        call = lambda sub, body: self.manager.handle_http("code-index", "POST", sub, {}, body, {})
        code, begin = call("sync/begin", {"project_id": project_id, "worktree_id": "main"})
        if code != 200:
            return {"status": "error", "error": f"sync/begin HTTP {code}: {begin}"}
        base = begin.get("base_files") or {}
        manifest, changed = {}, []
        for rel in fp:
            try:
                raw = (root / rel).read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:8192]:
                continue
            text = raw.decode("utf-8", errors="replace")
            sha = hashlib.sha256(text.encode(errors="replace")).hexdigest()
            manifest[rel] = sha
            if base.get(rel) != sha:
                changed.append({"path": rel, "sha256": sha,
                                "content_b64": base64.b64encode(text.encode()).decode()})
        gen = begin.get("generation")
        for i in range(0, len(changed), 50):
            code, res = call("sync/files", {"generation": gen, "files": changed[i:i + 50]})
            if code != 200:
                return {"status": "error", "error": f"sync/files HTTP {code}: {res}"}
        code, res = call("sync/commit", {"generation": gen, "manifest": {"files": manifest}})
        if code != 200:
            return {"status": "error", "error": f"sync/commit HTTP {code}: {res}"}
        return {**res, "status": "ok", "sent": len(changed)}

    def sync(self, ref=None) -> list:
        folders = [self._find(ref)] if ref else list(self.cfg["folders"])
        return [{"path": f["path"], **self.sync_folder(f, force=True)} for f in folders if f]

    # ------------------------------------------------------------------ daemon

    def tick(self) -> dict:
        out = {}
        if not self.cfg["enabled"]:
            return out
        now = time.time()
        if self.cfg["auto_discover_roots"] and now - self._last_discover >= DISCOVER_EVERY_S:
            self._last_discover = now
            self.discover_roots()
        for folder in list(self.cfg["folders"]):
            if folder.get("enabled", True):
                out[folder["path"]] = self.sync_folder(folder).get("status")
        if self.manager.is_master() and now - self._last_janitor >= JANITOR_EVERY_S:
            self._last_janitor = now
            self.codeindex.purge_stale_generations()
        return out

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()

        def loop():
            while not self._stop.wait(float(self.cfg.get("poll_interval_seconds") or 5.0)):
                try:
                    self.tick()
                except Exception:
                    pass
        self._thread = threading.Thread(target=loop, name="santawork-codeindex-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def status(self) -> dict:
        return {"status": "ok", "running": bool(self._thread and self._thread.is_alive()),
                "is_master": self.manager.is_master(), **self.settings()}
