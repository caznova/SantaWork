"""Trusted-policy authorization for staged skill resolution.

Authority flows ONE way: operator-controlled policy file -> Authorization.
Nothing that comes back from retrieval, an LLM, or a worker packet can widen it.
Unknown project / role / scope, or a malformed policy, fails closed by raising.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Mapping, Optional, Tuple


class PolicyError(RuntimeError):
    """The policy document itself is unusable (missing, malformed, wrong schema)."""


class ScopeDenied(PolicyError):
    """The requested project/role/scope is not authorized. Always fail closed."""


@dataclass(frozen=True)
class Authorization:
    """An immutable, already-validated grant. The only source of authority downstream."""

    project: str
    role: str
    scope_label: Optional[str]
    allowed_skills: Tuple[str, ...]
    mandatory_skills: Tuple[str, ...]
    permitted_roots: Tuple[str, ...]
    forks: Mapping[str, str] = field(default_factory=dict)

    def permits(self, skill_id: str) -> bool:
        """Exact-ID membership only. No prefix, glob or fuzzy matching."""
        return skill_id in self.allowed_skills

    def fork_for(self, skill_id: str) -> Optional[str]:
        """Policy-declared project fork substitution for *skill_id* (None if no fork)."""
        return self.forks.get(skill_id)

    def resolve_id(self, skill_id: str) -> str:
        """Apply fork substitution; identity when no fork is declared."""
        return self.forks.get(skill_id, skill_id)

    def audit(self) -> Dict[str, object]:
        """Non-secret description of this grant, safe for logs and reports."""
        return {
            "project": self.project,
            "role": self.role,
            "scope": self.scope_label,
            "allowed_skills": list(self.allowed_skills),
            "mandatory_skills": list(self.mandatory_skills),
            "forks": dict(self.forks),
        }


class TrustedPolicy:
    """Parsed policy document. Construct via :func:`load_policy`."""

    def __init__(self, data: Mapping[str, object], source: Optional[Path] = None):
        if not isinstance(data, Mapping):
            raise PolicyError("Policy root must be a mapping")
        if data.get("schema_version") != 1:
            raise PolicyError("Policy requires schema_version == 1")
        projects = data.get("projects")
        if not isinstance(projects, Mapping):
            raise PolicyError("Policy requires a 'projects' mapping")
        roots = data.get("permitted_roots")
        if not isinstance(roots, list) or not all(isinstance(r, str) and r for r in roots):
            raise PolicyError("Policy requires 'permitted_roots' as a non-empty list of strings")
        self._projects = projects
        self._roots: Tuple[str, ...] = tuple(roots)
        self.source = source
        self.synthetic_fixture = bool(data.get("synthetic_fixture", False))

    @property
    def permitted_roots(self) -> Tuple[str, ...]:
        return self._roots

    def authorize(
        self, project: str, role: str, scope_name: Optional[str] = None
    ) -> Authorization:
        """Resolve the grant for *project*/*role*, optionally narrowed by a named scope."""
        if not isinstance(project, str) or not project:
            raise ScopeDenied("Project must be a non-empty string")
        if not isinstance(role, str) or not role:
            raise ScopeDenied("Role must be a non-empty string")
        proj = self._projects.get(project)
        if not isinstance(proj, Mapping):
            raise ScopeDenied(f"Unknown project {project!r}")
        roles = proj.get("roles")
        if not isinstance(roles, Mapping):
            raise ScopeDenied(f"Project {project!r} declares no roles")
        role_cfg = roles.get(role)
        if not isinstance(role_cfg, Mapping):
            raise ScopeDenied(f"Role {role!r} is not authorized for project {project!r}")

        declared = self._string_list(role_cfg.get("allowed_skills"), f"{project}/{role} allowed_skills")
        mandatory = self._string_list(
            role_cfg.get("mandatory_skills", []), f"{project}/{role} mandatory_skills", allow_empty=True
        )
        forks_raw = role_cfg.get("forks", {})
        if not isinstance(forks_raw, Mapping) or not all(
            isinstance(k, str) and isinstance(v, str) and k and v for k, v in forks_raw.items()
        ):
            raise ScopeDenied(f"Role {role!r} in {project!r} has a malformed 'forks' mapping")
        forks = dict(forks_raw)

        missing_mandatory = [s for s in mandatory if s not in declared]
        if missing_mandatory:
            raise PolicyError(
                f"Policy inconsistency: mandatory skills not in allowed set: {sorted(missing_mandatory)}"
            )

        allowed = tuple(sorted(set(declared)))
        label: Optional[str] = None

        if scope_name is not None:
            scopes = role_cfg.get("scopes")
            if not isinstance(scopes, Mapping) or scope_name not in scopes:
                raise ScopeDenied(
                    f"Unknown scope {scope_name!r} for {project!r}/{role!r} — failing closed"
                )
            scope = scopes[scope_name]
            if not isinstance(scope, Mapping):
                raise ScopeDenied(f"Scope {scope_name!r} must be a mapping")
            scoped = self._string_list(
                scope.get("allowed_skills"), f"scope {scope_name} allowed_skills"
            )
            widened = [s for s in scoped if s not in allowed]
            if widened:
                raise ScopeDenied(
                    f"Scope {scope_name!r} would widen authority with {sorted(widened)}; a scope may only narrow"
                )
            dropped = [s for s in mandatory if s not in scoped]
            if dropped:
                raise ScopeDenied(
                    f"Scope {scope_name!r} drops mandatory skills {sorted(dropped)}"
                )
            allowed = tuple(sorted(set(scoped)))
            label = scope_name

        return Authorization(
            project=project,
            role=role,
            scope_label=label,
            allowed_skills=allowed,
            mandatory_skills=tuple(mandatory),
            permitted_roots=self._roots,
            forks=forks,
        )

    @staticmethod
    def _string_list(value, what: str, *, allow_empty: bool = False):
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            raise ScopeDenied(f"{what} must be a list of non-empty strings")
        if not value and not allow_empty:
            raise ScopeDenied(f"{what} must not be empty")
        if len(set(value)) != len(value):
            raise ScopeDenied(f"{what} contains duplicates")
        return list(value)


def load_policy(path) -> TrustedPolicy:
    """Read and validate a policy JSON document. Any problem raises PolicyError."""
    p = Path(path)
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise PolicyError(f"Cannot read policy {p}: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise PolicyError(f"Policy {p} is not valid JSON: {exc}") from exc
    return TrustedPolicy(data, source=p)
