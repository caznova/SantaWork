"""Stage A: client contract + execution-environment compatibility.

client_os describes the device/UI; runtime_os describes where tools execute.
Windows + WSL is NOT native Windows. OS metadata is compatibility information,
never authorization (authorization lives in the registry/policy layer).
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Iterable, List, Mapping, Optional, Sequence, Tuple

KNOWN_OS = frozenset({"macos", "windows", "linux"})
KNOWN_RUNTIME_KINDS = frozenset({"native", "wsl", "remote", "container"})
KNOWN_ARCHS = frozenset({"x86_64", "arm64", "aarch64", "any"})

CLIENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

# Windows reserved device names (case-insensitive, with or without extension)
_WIN_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL",
     *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)


class ContractError(ValueError):
    """Registration/manifest violates the client contract."""


def _req_str(data: Mapping, key: str, *, regex: Optional[re.Pattern] = None) -> str:
    v = data.get(key)
    if not isinstance(v, str) or not v:
        raise ContractError(f"{key} must be a non-empty string")
    if regex is not None and not regex.match(v):
        raise ContractError(f"{key} value {v!r} violates its format")
    return v


def _enum(data: Mapping, key: str, allowed: frozenset) -> str:
    v = data.get(key)
    if v not in allowed:
        raise ContractError(f"{key} must be one of {sorted(allowed)}, got {v!r}")
    return str(v)


def _str_list(data: Mapping, key: str) -> List[str]:
    v = data.get(key, [])
    if not isinstance(v, list) or not all(isinstance(x, str) and x and re.match(r"^[A-Za-z0-9][A-Za-z0-9._+/ -]{0,63}$", x) for x in v):
        raise ContractError(f"{key} must be a list of short identifier-like strings")
    if len(set(v)) != len(v):
        raise ContractError(f"{key} contains duplicates")
    return list(v)


def is_unsafe_windows_name(name: str) -> bool:
    """True when *name* (a path component) is unsafe on a Windows client."""
    if not name or name in (".", ".."):
        return True
    if re.search(r'[<>:"|?*\x00-\x1f]', name):
        return True
    if name.endswith(".") or name.endswith(" "):
        return True
    stem = name.split(".")[0].upper()
    if stem in _WIN_RESERVED:
        return True
    return False


def is_unsafe_windows_relative_path(rel: str) -> bool:
    """Reject components/paths that cannot exist safely on Windows clients."""
    if not rel or "\\" in rel:
        return True
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return True
    # NOTE: a single pathname such as "docs/Docs" is an ordinary, representable
    # path on every platform. Case-insensitive *collisions* are a property of a
    # SET of entries and are detected by
    # ``find_case_insensitive_collisions`` over the whole package entry set.
    return any(is_unsafe_windows_name(p) for p in parts)


def find_case_insensitive_collisions(rel_paths: Iterable[str]) -> List[Tuple[str, str]]:
    """Return pairs of package entries that would collide on a case-insensitive
    filesystem (Windows/macOS default): two files whose full paths differ only
    by case, or a file whose path (or any of its ancestor directories) matches
    another entry's directory/file path ignoring case.

    Operates purely over the supplied entry set, so the check is independent of
    whether the host filesystem can represent both names simultaneously.
    """
    seen_files: dict = {}      # lower -> original
    seen_dirs: dict = {}       # lower dir -> original dir
    collisions: List[Tuple[str, str]] = []
    for rel in sorted(rel_paths):
        low = rel.lower()
        if low in seen_files and seen_files[low] != rel:
            collisions.append((seen_files[low], rel))
            continue
        if low in seen_dirs and seen_dirs[low] != rel:
            collisions.append((seen_dirs[low], rel))  # file vs directory
            continue
        seen_files[low] = rel
        parts = rel.split("/")
        for i in range(1, len(parts)):
            d = "/".join(parts[:i])
            dl = d.lower()
            if dl in seen_files and seen_files[dl] != d:
                collisions.append((seen_files[dl], rel))
            if dl in seen_dirs and seen_dirs[dl] != d:
                collisions.append((seen_dirs[dl], rel))  # docs/ vs Docs/
                break
            seen_dirs.setdefault(dl, d)
    return collisions


@dataclass(frozen=True)
class ClientRegistration:
    """Validated registration inventory (plan section 2)."""

    client_id: str
    profile_id: str
    client_os: str            # device/UI OS
    runtime_os: str           # where tools execute
    runtime_kind: str         # native | wsl | remote | container
    arch: str
    shell: str
    agent_version: str
    capabilities: Tuple[str, ...]
    catalog_generation: str
    schema_version: int = 1

    @staticmethod
    def validate(data: Mapping) -> "ClientRegistration":
        if not isinstance(data, Mapping):
            raise ContractError("registration must be a JSON object")
        if data.get("schema_version") != 1:
            raise ContractError("schema_version must be 1")
        reg = ClientRegistration(
            client_id=_req_str(data, "client_id", regex=CLIENT_ID_RE),
            profile_id=_req_str(data, "profile_id", regex=PROFILE_ID_RE),
            client_os=_enum(data, "client_os", KNOWN_OS),
            runtime_os=_enum(data, "runtime_os", KNOWN_OS),
            runtime_kind=_enum(data, "runtime_kind", KNOWN_RUNTIME_KINDS),
            arch=_enum(data, "arch", KNOWN_ARCHS),
            shell=_req_str(data, "shell"),
            agent_version=_req_str(data, "agent_version"),
            capabilities=tuple(_str_list(data, "capabilities")),
            catalog_generation=_req_str(data, "catalog_generation"),
        )
        if reg.runtime_kind == "wsl" and reg.runtime_os != "linux":
            raise ContractError("runtime_kind=wsl requires runtime_os=linux")
        if reg.runtime_kind == "native" and reg.client_os != reg.runtime_os:
            raise ContractError(
                "runtime_kind=native requires client_os == runtime_os "
                f"({reg.client_os} != {reg.runtime_os})"
            )
        return reg

    def environment_key(self) -> str:
        """Cache-key component covering execution environment + capabilities."""
        return hashlib.sha256(json.dumps(
            [self.client_os, self.runtime_os, self.runtime_kind, self.arch,
             sorted(self.capabilities)], sort_keys=True).encode()).hexdigest()[:16]

    def summary(self) -> dict:
        """Non-secret audit summary."""
        return {"client_id": self.client_id, "profile_id": self.profile_id,
                "client_os": self.client_os, "runtime_os": self.runtime_os,
                "runtime_kind": self.runtime_kind, "arch": self.arch,
                "agent_version": self.agent_version}


# ---------------------------------------------------------------------------
# Skill-side compatibility manifest (plan section 3)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SkillManifest:
    """Normalized resolver manifest for one skill (separate from SKILL.md)."""

    id: str
    source: str                       # builtin | hub | shared | local
    platforms: Tuple[str, ...]        # empty/unknown -> not automatically portable
    runtime_kinds: Tuple[str, ...]    # empty -> any
    architectures: Tuple[str, ...]    # empty -> any
    required_commands: Tuple[str, ...]
    required_tools: Tuple[str, ...]
    scopes: Tuple[str, ...]
    remote_targets: Tuple[str, ...]
    review_status: str = "unknown"    # approved | needs-review | unknown | rejected
    owner: Optional[str] = None
    package_sha256: Optional[str] = None
    revision: Optional[str] = None
    name: str = ""
    description: str = ""

    @staticmethod
    def from_mapping(data: Mapping) -> "SkillManifest":
        if not isinstance(data, Mapping):
            raise ContractError("skill manifest must be a mapping")
        sid = _req_str(data, "id")
        source = _enum(data, "source", frozenset({"builtin", "hub", "shared", "local"}))
        def _list(k):
            return tuple(_str_list(data, k) if k in data else [])
        platforms = _list("platforms")
        for p in platforms:
            if p not in KNOWN_OS:
                raise ContractError(f"unknown platform {p!r} for {sid}")
        rk = _list("runtime_kinds")
        for r in rk:
            if r not in KNOWN_RUNTIME_KINDS:
                raise ContractError(f"unknown runtime_kind {r!r} for {sid}")
        arch = _list("architectures")
        for a in arch:
            if a not in KNOWN_ARCHS:
                raise ContractError(f"unknown architecture {a!r} for {sid}")
        status = data.get("review_status", "unknown")
        if status not in {"approved", "needs-review", "unknown", "rejected"}:
            raise ContractError(f"invalid review_status {status!r} for {sid}")
        owner = data.get("owner")
        if owner is not None and not isinstance(owner, str):
            raise ContractError("owner must be a string or null")
        pkg = data.get("package_sha256")
        if pkg is not None and not (isinstance(pkg, str) and re.fullmatch(r"[0-9a-f]{64}", pkg)):
            raise ContractError("package_sha256 must be a lowercase hex sha256")
        rev = data.get("revision")
        if rev is not None and not isinstance(rev, str):
            raise ContractError("revision must be a string or null")
        return SkillManifest(
            id=sid, source=source, platforms=platforms, runtime_kinds=rk,
            architectures=arch, required_commands=_list("required_commands"),
            required_tools=_list("required_tools"), scopes=_list("scopes"),
            remote_targets=_list("remote_targets"), review_status=status,
            owner=owner, package_sha256=pkg, revision=rev,
            name=data.get("name", ""), description=data.get("description", ""),
        )


# Reason codes (audit-safe)
COMPAT_OK = "compat_ok"
COMPAT_PLATFORM_MISMATCH = "platform_mismatch"
COMPAT_PLATFORM_UNKNOWN = "platform_unknown_needs_review"
COMPAT_RUNTIME_KIND_MISMATCH = "runtime_kind_mismatch"
COMPAT_ARCH_MISMATCH = "arch_mismatch"
COMPAT_MISSING_COMMAND = "missing_command"
COMPAT_MISSING_TOOL = "missing_tool"
COMPAT_REVIEW_REJECTED = "review_rejected"


def check_compatibility(manifest: SkillManifest, reg: ClientRegistration,
                        *, capabilities: Optional[Sequence[str]] = None,
                        remote_target: Optional[str] = None) -> Tuple[bool, str]:
    """Compatibility-only check (plan: enforce BEFORE ranking; not authorization).

    Missing platform info => unknown => excluded from automatic selection.
    A declared remote_target widens nothing: skills whose remote_targets are
    non-empty only match when the *authorized* target equals it.
    """
    caps = set(capabilities if capabilities is not None else reg.capabilities)
    if manifest.review_status == "rejected":
        return False, COMPAT_REVIEW_REJECTED
    if not manifest.platforms:
        return False, COMPAT_PLATFORM_UNKNOWN
    if reg.runtime_os not in manifest.platforms:
        return False, COMPAT_PLATFORM_MISMATCH
    if manifest.runtime_kinds and reg.runtime_kind not in manifest.runtime_kinds:
        return False, COMPAT_RUNTIME_KIND_MISMATCH
    if manifest.architectures and reg.arch not in manifest.architectures and "any" not in manifest.architectures:
        return False, COMPAT_ARCH_MISMATCH
    if remote_target is not None:
        if remote_target not in manifest.remote_targets:
            return False, COMPAT_PLATFORM_MISMATCH
    elif manifest.remote_targets and not manifest.platforms:
        # target-only skill with no general platforms: not eligible generically
        return False, COMPAT_PLATFORM_MISMATCH
    for c in manifest.required_commands:
        if c not in caps:
            return False, COMPAT_MISSING_COMMAND
    for t in manifest.required_tools:
        if t not in caps:
            return False, COMPAT_MISSING_TOOL
    return True, COMPAT_OK
