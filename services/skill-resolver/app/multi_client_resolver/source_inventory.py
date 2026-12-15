"""Stage A: native/profile-aware client skill inventory adapter.

Discovers a profile's installed skills (builtin/hub/local provenance) WITHOUT
importing or mutating the agent's own modules: it reads the profile's skill
directories directly (the same discovery surface skill_view reads) and classifies
provenance from a classification manifest when one exists. Absence of a
classification manifest does NOT classify all builtins as custom (plan §1).

Produces a minimal inventory (id/name/source/body sha256/description) — no
bodies, no absolute-path emission to the server beyond what the client itself
owns. catalog_generation is the content hash of the sorted inventory.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Mapping, Optional, Sequence, Tuple

from .compatibility import ContractError, SkillManifest, is_unsafe_windows_name

#: builtin classification manifest file the profile may carry (version-specific;
#: disagreement is surfaced, never guessed away).
CLASSIFICATION_MANIFEST = "builtin-classification.json"


def parse_skill_md(text: str) -> Tuple[dict, str]:
    """Minimal frontmatter parser (id/name + description from SKILL.md)."""
    if not text.startswith("---"):
        return {}, text
    parts = text.split("\n---", 1)
    if len(parts) != 2:
        return {}, text
    fm_text = parts[0][3:]
    meta: dict = {}
    platforms: List[str] = []
    for line in fm_text.splitlines():
        m = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if not m:
            continue
        key, val = m.group(1).lower(), m.group(2).strip()
        if key == "platforms":
            platforms = [p.strip().strip("'\"") for p in val.split(",") if p.strip()]
        elif val:
            meta[key] = val
    if platforms:
        meta["platforms"] = platforms
    return meta, parts[1]


@dataclass(frozen=True)
class InventoryEntry:
    id: str
    source: str                 # builtin | hub | local
    name: str
    description: str
    sha256: str
    platforms: Tuple[str, ...]
    builtin_declared: Optional[bool] = None  # what the local manifest says

    def to_json(self) -> dict:
        return {"id": self.id, "source": self.source, "name": self.name,
                "description": self.description, "sha256": self.sha256,
                "platforms": list(self.platforms)}


class SourceInventory:
    """Profile-aware local skill inventory for one agent profile root."""

    def __init__(self, profile_root: Path):
        self.profile_root = Path(profile_root)

    # -- discovery ------------------------------------------------------------
    def _skill_dirs(self) -> List[Path]:
        """Skill dirs: <profile>/skills/<dir>/SKILL.md, one level (plus the
        project-local <profile>/profiles/<p>/skills/ variants are out of scope:
        this adapter is bound to exactly one profile root)."""
        root = self.profile_root / "skills"
        if not root.is_dir():
            return []
        out = []
        for child in sorted(root.iterdir()):
            if child.is_symlink():
                # recorded so scan() can quarantine it (reject, don't follow)
                self._symlinked = getattr(self, "_symlinked", []) + [child.name]
                continue
            skill_md = child / "SKILL.md"
            if child.is_dir() and skill_md.is_file() and not skill_md.is_symlink():
                out.append(child)
        return out

    def _builtin_names(self) -> Optional[set]:
        """Names the installed agent declares as its own, or None when the
        classification manifest is missing/corrupt (never a guess)."""
        mf = self.profile_root / CLASSIFICATION_MANIFEST
        if not mf.is_file():
            return None
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        names = data.get("builtins") if isinstance(data, dict) else None
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            return None
        return set(names)

    def scan(self) -> dict:
        """Build the inventory + catalog generation. Returns:
        {entries: [...], quarantined: [...], catalog_generation, warnings: [...]}."""
        builtins = self._builtin_names()
        self._symlinked = []
        self._skill_dirs()  # populate symlink record
        entries: List[InventoryEntry] = []
        quarantined = [{"id": n, "reason": "symlink"} for n in getattr(self, "_symlinked", [])]
        warnings: List[str] = []
        seen_ids: dict = {}
        for d in self._skill_dirs():
            sid = d.name
            reason = None
            if is_unsafe_windows_name(sid):
                reason = "unsafe_windows_name"
            skill_md = d / "SKILL.md"
            if skill_md.is_symlink() or d.is_symlink():
                reason = "symlink"
            if reason:
                quarantined.append({"id": sid, "reason": reason})
                continue
            body = skill_md.read_bytes()
            digest = hashlib.sha256(body).hexdigest()
            meta, _ = parse_skill_md(body.decode("utf-8", "replace"))
            declared_builtin = None
            if builtins is not None:
                declared_builtin = sid in builtins
            source = "local"
            if declared_builtin is True:
                source = "builtin"
            elif declared_builtin is False:
                # not in the installed builtin set -> hub only if a hub marker exists
                source = "hub" if (d / ".hub-install").exists() else "local"
            if builtins is None:
                warnings.append("classification manifest missing; provenance=local for all")
            entry = InventoryEntry(
                id=sid, source=source,
                name=meta.get("name", sid),
                description=meta.get("description", ""),
                sha256=digest,
                platforms=tuple(meta.get("platforms", [])),
                builtin_declared=declared_builtin,
            )
            if sid in seen_ids:
                quarantined.append({"id": sid, "reason": "duplicate_id"})
                continue
            seen_ids[sid] = entry
            entries.append(entry)
        h = hashlib.sha256()
        for e in sorted(entries, key=lambda x: x.id):
            h.update(e.id.encode()); h.update(b"\0")
            h.update(e.source.encode()); h.update(b"\0")
            h.update(e.sha256.encode()); h.update(b"\0")
        return {
            "schema_version": 1,
            "entries": [e.to_json() for e in entries],
            "quarantined": quarantined,
            "warnings": warnings,
            "catalog_generation": h.hexdigest(),
        }


# ---------------------------------------------------------------------------
# Namespaced logical IDs (plan §1)
# ---------------------------------------------------------------------------

NS_RE = re.compile(r"^(builtin|hub|shared|local):([A-Za-z0-9][A-Za-z0-9._-]{0,63})$")


def logical_id(source: str, name: str) -> str:
    return f"{source}:{name}"


def parse_logical_id(lid: str) -> Tuple[str, str]:
    m = NS_RE.match(lid or "")
    if not m:
        raise ContractError(f"malformed logical id {lid!r}")
    return m.group(1), m.group(2)


class NamespaceRegistry:
    """Maps logical IDs <-> native skill names, rejecting collisions."""

    def __init__(self):
        self._by_logical: dict = {}
        self._by_name: dict = {}

    def register(self, lid: str, native_name: str, *, fork_of: Optional[str] = None) -> None:
        parse_logical_id(lid)  # validate
        if not native_name or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", native_name):
            raise ContractError(f"invalid native name {native_name!r}")
        if lid in self._by_logical:
            raise ContractError(f"duplicate logical id {lid}")
        if native_name in self._by_name:
            raise ContractError(
                f"name collision: {native_name!r} already bound to "
                f"{self._by_name[native_name]!r}; refusing to shadow"
            )
        self._by_logical[lid] = native_name
        self._by_name[native_name] = lid

    def native_name(self, lid: str) -> str:
        try:
            return self._by_logical[lid]
        except KeyError:
            raise ContractError(f"unregistered logical id {lid}") from None

    def logical(self, native_name: str) -> str:
        try:
            return self._by_name[native_name]
        except KeyError:
            raise ContractError(f"unregistered native name {native_name}") from None
