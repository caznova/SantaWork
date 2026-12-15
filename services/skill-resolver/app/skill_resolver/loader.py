"""Canonical skill loading with integrity and filesystem-containment guarantees.

Retrieval may only ever propose an *exact skill ID*. The path and expected hash come
from the trusted local index; the file must resolve inside a permitted root (symlinks
included) and its live SHA256 must match the recorded one, or loading fails closed.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence, Tuple


class LoaderError(RuntimeError):
    """Skill could not be loaded (missing, malformed index entry, unreadable)."""


class ContainmentError(LoaderError):
    """Resolved path escapes every permitted root (traversal / symlink / absolute)."""


class IntegrityError(LoaderError):
    """Live file content does not match the recorded SHA256 (tampered or stale)."""


@dataclass(frozen=True)
class SkillRecord:
    """A verified, fully loaded canonical skill."""

    skill_id: str
    path: str
    sha256: str
    content: str

    def audit(self) -> dict:
        return {
            "skill_id": self.skill_id,
            "path": self.path,
            "sha256": self.sha256,
            "bytes": len(self.content.encode("utf-8")),
        }


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class CanonicalLoader:
    """Loads full SKILL.md bodies, restricted to *permitted_roots*."""

    def __init__(self, permitted_roots: Iterable):
        roots = []
        for r in permitted_roots or []:
            try:
                roots.append(Path(r).expanduser().resolve(strict=False))
            except OSError:
                continue
        self._roots: Tuple[Path, ...] = tuple(roots)

    @property
    def permitted_roots(self) -> Tuple[Path, ...]:
        return self._roots

    def _contain(self, raw_path: str) -> Path:
        """Fully resolve *raw_path* (following symlinks) and require a permitted root."""
        if not self._roots:
            raise ContainmentError("No permitted roots configured; refusing to load any skill")
        try:
            resolved = Path(raw_path).expanduser().resolve(strict=True)
        except OSError as exc:
            raise LoaderError(f"Cannot resolve skill path {raw_path!r}: {exc}") from exc
        for root in self._roots:
            try:
                resolved.relative_to(root)
            except ValueError:
                continue
            return resolved
        raise ContainmentError(
            f"Skill path {resolved} is outside every permitted root {[str(r) for r in self._roots]}"
        )

    def load(self, skill_id: str, index: Mapping[str, Mapping[str, object]]) -> SkillRecord:
        """Load and verify the canonical skill for the exact *skill_id*."""
        if not isinstance(skill_id, str) or not skill_id:
            raise LoaderError("Skill id must be a non-empty string")
        if not isinstance(index, Mapping):
            raise LoaderError("Skill index must be a mapping")
        entry = index.get(skill_id)
        if not isinstance(entry, Mapping):
            raise LoaderError(f"No trusted index entry for skill id {skill_id!r}")
        raw_path = entry.get("path")
        expected = entry.get("sha256")
        if not isinstance(raw_path, str) or not raw_path:
            raise LoaderError(f"Index entry for {skill_id!r} has no usable 'path'")
        if not isinstance(expected, str) or len(expected) != 64:
            raise LoaderError(f"Index entry for {skill_id!r} has no valid 'sha256'")

        resolved = self._contain(raw_path)
        if not resolved.is_file():
            raise LoaderError(f"Skill path {resolved} is not a regular file")
        try:
            content = resolved.read_text(encoding="utf-8")
        except OSError as exc:
            raise LoaderError(f"Cannot read skill {skill_id!r} at {resolved}: {exc}") from exc

        actual = sha256_text(content)
        if actual != expected.lower():
            raise IntegrityError(
                f"SHA256 mismatch for {skill_id!r} at {resolved}: "
                f"recorded {expected.lower()[:12]}… != actual {actual[:12]}…"
            )
        return SkillRecord(skill_id=skill_id, path=str(resolved), sha256=actual, content=content)

    def load_many(
        self, skill_ids: Sequence[str], index: Mapping[str, Mapping[str, object]]
    ) -> Tuple[Tuple[SkillRecord, ...], Tuple[dict, ...]]:
        """Load each id; return (records, failures) so one bad skill cannot silently vanish."""
        records = []
        failures = []
        for sid in skill_ids:
            try:
                records.append(self.load(sid, index))
            except LoaderError as exc:
                failures.append({"skill_id": sid, "error_type": type(exc).__name__, "reason": str(exc)})
        return tuple(records), tuple(failures)


def build_index(entries: Iterable[Mapping[str, object]]) -> dict:
    """Build an id->entry index from trusted local manifest entries."""
    index = {}
    for e in entries or []:
        if not isinstance(e, Mapping):
            continue
        sid = e.get("id")
        if isinstance(sid, str) and sid:
            index[sid] = dict(e)
    return index
