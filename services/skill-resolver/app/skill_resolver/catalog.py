"""Build canonical skill catalogs from explicit approved roots only.

This module never discovers skill roots itself. Callers must supply exact roots;
content is read locally and only its SHA-256 plus path/metadata becomes the index.
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable, Sequence

from .loader import sha256_text


class CatalogError(RuntimeError):
    """An approved catalog input is malformed or unsafe."""


def _skill_id(root: Path, file: Path) -> str:
    relative = file.relative_to(root)
    if len(relative.parts) != 2 or relative.name != "SKILL.md":
        raise CatalogError("Skill files must be direct <skill-id>/SKILL.md children")
    skill_id = relative.parts[0]
    if not skill_id or skill_id in {".", ".."} or "/" in skill_id:
        raise CatalogError("Invalid skill directory name")
    return skill_id


def build_catalog(approved_roots: Iterable[object]) -> dict:
    """Return fresh id/path/SHA-256 entries from explicitly approved roots.

    Symlinked files are refused rather than followed; each canonical source belongs to
    exactly one supplied root. Duplicate IDs fail closed.
    """
    roots = []
    for raw in approved_roots or ():
        root = Path(raw).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise CatalogError(f"Approved root is not a directory: {root}")
        roots.append(root)
    if not roots:
        raise CatalogError("At least one explicit approved root is required")
    result = {}
    for root in roots:
        for child in sorted(root.iterdir()):
            if child.is_symlink() or not child.is_dir():
                continue
            skill = child / "SKILL.md"
            if not skill.exists():
                continue
            if skill.is_symlink() or not skill.is_file():
                raise CatalogError(f"Refusing symlink or non-regular SKILL.md: {skill}")
            resolved = skill.resolve(strict=True)
            try:
                resolved.relative_to(root)
            except ValueError as exc:
                raise CatalogError(f"Skill escapes explicit root: {resolved}") from exc
            sid = _skill_id(root, resolved)
            if sid in result:
                raise CatalogError(f"Duplicate skill ID in approved inputs: {sid}")
            body = resolved.read_text(encoding="utf-8")
            result[sid] = {"id": sid, "path": str(resolved), "sha256": sha256_text(body)}
    return result


def build_draft_policy(root: object, *, project: str, role: str,
                       allowed_ids: Sequence[str], mandatory_ids: Sequence[str]) -> dict:
    """Produce an explicit, non-production proposal; does not infer permissions."""
    allowed = list(allowed_ids)
    mandatory = list(mandatory_ids)
    if not project or not role or not allowed or any(not isinstance(s, str) or not s for s in allowed):
        raise CatalogError("Draft project, role, and non-empty explicit allowed IDs are required")
    if any(s not in allowed for s in mandatory):
        raise CatalogError("Draft mandatory IDs must be present in the explicit allowed IDs")
    return {
        "schema_version": 1,
        "draft_unapproved_for_production": True,
        "permitted_roots": [str(Path(root).expanduser().resolve(strict=True))],
        "projects": {project: {"roles": {role: {
            "allowed_skills": allowed,
            "mandatory_skills": mandatory,
        }}}},
    }
