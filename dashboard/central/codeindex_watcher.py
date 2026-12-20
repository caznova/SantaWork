"""Built-in async Code Index folder watcher: non-blocking background worker inside CentralServicesManager.

All HTTP watcher mutations (`add`, `sync`) return immediately and enqueue indexing onto the background
daemon thread (`_wake` event + `_forced_paths` set) with cooperative CPU yields, so indexing large
repositories never stalls or blocks the main HTTP server process.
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

DEFAULTS = {"enabled": True, "poll_interval_seconds": 10.0, "auto_add_active_projects": True,
            "auto_discover_roots": False, "scan_roots": ["~/projects"]}
JANITOR_EVERY_S = 3600.0
DISCOVER_EVERY_S = 300.0


PROJECT_ALIASES: dict[str, str] = {}


def _project_id(path: Path) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", path.name.lower()).strip("_") or "default"
    return PROJECT_ALIASES.get(cleaned, cleaned)


class CodeIndexWatcher:
    def __init__(self, manager):
        self.manager = manager
        self.codeindex = manager.codeindex
        self.path = Path(manager.state_dir) / "central" / "codeindex_watcher.json"
        self.temp_prefixes = [p for p in {"/tmp", "/private/tmp", "/var/folders", "/private/var/folders",
                                          os.path.realpath(tempfile.gettempdir())} if p]
        self._lock = threading.RLock()
        self._sync_lock = threading.Lock()
        self._fp: dict = {}
        self._forced_paths: set[str] = set()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self._last_janitor = self._last_discover = 0.0
        self.cfg = self._load()

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            data = {}
        cfg = {**DEFAULTS, **{k: data[k] for k in DEFAULTS if k in data}}
        cfg["folders"] = [f for f in data.get("folders") or [] if isinstance(f, dict) and f.get("path")]
        for f in cfg["folders"]:
            if f.get("status") == "indexing":
                f["status"] = "idle"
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
            out = self.settings()
        self._wake.set()
        return out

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
        resolved = ""
        if ref and ("/" in ref or ref.startswith("~")):
            try:
                resolved = str(Path(ref).expanduser().resolve())
            except OSError:
                resolved = ""
        for f in self.cfg["folders"]:
            if f["path"] in (ref, resolved) or f.get("project_id") == ref:
                return f
        return None

    def add_folder(self, path, project_id=None, added_by: str = "manual",
                   index_now: bool = True, async_index: bool = False) -> dict:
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
                          "files_indexed": 0, "status": "indexing" if (index_now and async_index) else "idle",
                          "last_error": None}
                self.cfg["folders"].append(folder)
                self._save()
            else:
                folder["enabled"] = True
                if index_now and async_index:
                    folder["status"] = "indexing"
                self._save()
        if index_now:
            if async_index:
                self._enqueue_path(folder["path"])
            else:
                self.sync_folder(folder, force=True)
        return {"status": "ok", "folder": dict(folder)}

    def _enqueue_path(self, folder_path: str) -> None:
        with self._lock:
            self._forced_paths.add(folder_path)
        if not (self._thread and self._thread.is_alive()):
            self.start()
        self._wake.set()

    def enqueue_sync(self, ref=None) -> list:
        with self._lock:
            folders = [self._find(ref)] if ref else list(self.cfg["folders"])
            queued = []
            for f in folders:
                if not f:
                    continue
                f["status"] = "indexing"
                f["last_error"] = None
                self._forced_paths.add(f["path"])
                queued.append({"path": f["path"], "project_id": f.get("project_id"), "status": "indexing"})
            if queued:
                self._save()
        if queued:
            if not (self._thread and self._thread.is_alive()):
                self.start()
            self._wake.set()
        return queued

    def remove_folder(self, path_or_project_id, delete_index: bool = False) -> dict:
        with self._lock:
            folder = self._find(path_or_project_id)
            if folder is None:
                return {"status": "error", "error": "unknown folder"}
            self.cfg["folders"].remove(folder)
            self._fp.pop(folder["path"], None)
            self._forced_paths.discard(folder["path"])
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
            if git.exists():
                return None
        return None

    def notify_active_cwd(self, cwd) -> dict | None:
        if not (self.cfg["enabled"] and self.cfg["auto_add_active_projects"]):
            return None
        root = self.git_root(cwd)
        if root is None:
            return None
        with self._lock:
            if self._find(str(root)):
                return None
        res = self.add_folder(root, added_by="auto_session", index_now=True, async_index=True)
        return res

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

    def _scan(self, root: Path) -> dict:
        patterns = _gitignore_patterns(root)
        out = {}
        files_seen = 0
        for dirpath, dirnames, filenames in os.walk(root):
            if self._stop.is_set():
                break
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
                files_seen += 1
                if files_seen % 500 == 0:
                    time.sleep(0.001)
        return out

    def sync_folder(self, folder: dict, force: bool = False, yield_s: float = 0.0) -> dict:
        with self._sync_lock:
            root = Path(folder["path"])
            if not root.is_dir():
                with self._lock:
                    folder.update(status="error", last_error="folder missing")
                    self._save()
                return {"status": "error", "error": "folder missing"}
            fp = self._scan(root)
            prev = self._fp.get(folder["path"])
            if not force and prev == fp:
                if folder.get("status") == "indexing":
                    with self._lock:
                        folder["status"] = "ready"
                        self._save()
                return {"status": "unchanged"}
            with self._lock:
                folder.update(status="indexing", last_error=None)
                self._save()
            try:
                if self.manager.is_master():
                    res = self.codeindex.index_local_project(
                        folder["project_id"], str(root), yield_s=yield_s, stop_event=self._stop)
                    if res.get("status") == "stopped":
                        return res
                    with self.codeindex._db_lock:
                        gone = [r[0] for r in self.codeindex._con.execute(
                            "SELECT path FROM files WHERE project_id=? AND worktree_id='local'",
                            (folder["project_id"],)).fetchall() if r[0] not in fp]
                    for rel in gone:
                        self.codeindex._drop_file(folder["project_id"], "local", rel)
                    res["deleted"] = len(gone)
                    generation = None
                else:
                    res = self._delta_sync(folder["project_id"], root, fp, yield_s=yield_s)
                    generation = res.get("generation")
                if res.get("status") not in ("ok", "ready"):
                    raise RuntimeError(res.get("error") or json.dumps(res)[:300])
                self._fp[folder["path"]] = fp
                with self._lock:
                    folder.update(status="ready", last_synced_at=time.time(), files_indexed=len(fp),
                                  last_generation=generation or folder.get("last_generation"))
                    self._save()
            except Exception as exc:
                with self._lock:
                    folder.update(status="error", last_error=str(exc)[:300])
                    self._save()
                res = {"status": "error", "error": str(exc)}
            return res

    def _host_worktree_id(self) -> str:
        state_dir = Path(self.manager.state_dir)
        for rel, key in (("code-index/host.json", "worktree_id"), ("mesh.json", "node_id")):
            try:
                raw = json.loads((state_dir / rel).read_text(encoding="utf-8"))
                val = str(raw.get(key) or "").strip() if isinstance(raw, dict) else ""
                if val and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", val):
                    return val
            except (OSError, ValueError):
                continue
        return "main"

    def _delta_sync(self, project_id: str, root: Path, fp: dict, yield_s: float = 0.0) -> dict:
        call = lambda sub, body: self.manager.handle_http("code-index", "POST", sub, {}, body, {})
        code, begin = call("sync/begin", {"project_id": project_id, "worktree_id": self._host_worktree_id()})
        if code != 200:
            return {"status": "error", "error": f"sync/begin HTTP {code}: {begin}"}
        base = begin.get("base_files") or {}
        manifest, changed = {}, []
        for idx, rel in enumerate(fp):
            if self._stop.is_set():
                return {"status": "stopped"}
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
            if yield_s > 0 and idx % 100 == 0:
                time.sleep(yield_s)
        gen = begin.get("generation")
        for i in range(0, len(changed), 50):
            if self._stop.is_set():
                return {"status": "stopped"}
            code, res = call("sync/files", {"generation": gen, "files": changed[i:i + 50]})
            if code != 200:
                return {"status": "error", "error": f"sync/files HTTP {code}: {res}"}
            if yield_s > 0:
                time.sleep(yield_s)
        code, res = call("sync/commit", {"generation": gen, "manifest": {"files": manifest}})
        if code != 200:
            return {"status": "error", "error": f"sync/commit HTTP {code}: {res}"}
        return {**res, "status": "ok", "sent": len(changed)}

    def sync(self, ref=None) -> list:
        folders = [self._find(ref)] if ref else list(self.cfg["folders"])
        return [{"path": f["path"], **self.sync_folder(f, force=True)} for f in folders if f]

    def tick(self, yield_s: float = 0.002) -> dict:
        out = {}
        with self._lock:
            forced = set(self._forced_paths)
            self._forced_paths.clear()
            enabled = bool(self.cfg["enabled"])
            folders = list(self.cfg["folders"])
        if not enabled and not forced:
            return out
        now = time.time()
        if enabled and self.cfg["auto_discover_roots"] and now - self._last_discover >= DISCOVER_EVERY_S:
            self._last_discover = now
            self.discover_roots()
            with self._lock:
                folders = list(self.cfg["folders"])
        for folder in folders:
            if self._stop.is_set():
                break
            is_forced = folder["path"] in forced
            if is_forced or (enabled and folder.get("enabled", True)):
                out[folder["path"]] = self.sync_folder(folder, force=is_forced, yield_s=yield_s).get("status")
        if self.manager.is_master() and now - self._last_janitor >= JANITOR_EVERY_S:
            self._last_janitor = now
            self.codeindex.purge_stale_generations()
        return out

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()

        def loop():
            # Initial pass runs asynchronously right after startup without blocking server boot.
            while not self._stop.is_set():
                try:
                    self.tick(yield_s=0.002)
                except Exception:
                    pass
                wait_s = max(1.0, float(self.cfg.get("poll_interval_seconds") or 10.0))
                self._wake.wait(timeout=wait_s)
                self._wake.clear()
        self._thread = threading.Thread(target=loop, name="santaclaude-codeindex-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def status(self) -> dict:
        return {"status": "ok", "running": bool(self._thread and self._thread.is_alive()),
                "is_master": self.manager.is_master(), **self.settings()}
