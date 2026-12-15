"""SantaClaude memory policy (where a memory lands and whether it is approved).

Interactive chat (not in a swarm) -- always approved:
  * in a project            -> that project; important -> shared
  * no project              -> project "default"; important -> shared
Swarm (any role)            -> PENDING proposal in the pipeline's project ("default" if none),
                               never approved here: an admin decides (/v1/admin/approve|reject).

The request body's role is a caller claim, so it never grants approval. (A body role of "boss"
used to approve immediately, and boss-review approved every pending row with no review.)
"""
from __future__ import annotations

from typing import Optional, Tuple

DEFAULT_PROJECT = "default"


def _project_or_default(project: Optional[str]) -> str:
    return (project or "").strip() or DEFAULT_PROJECT


def target(origin: str, project: Optional[str], important: bool) -> Tuple[str, Optional[str], bool]:
    """Return (scope, project, approve_now)."""
    proj = _project_or_default(project)
    if origin == "chat":
        return ("shared", None, True) if important else ("project", proj, True)
    return ("project", proj, False)


def read_scopes(project: Optional[str]) -> Tuple[Tuple[str, Optional[str]], ...]:
    """Recall always covers shared plus the project (or default)."""
    return (("shared", None), ("project", _project_or_default(project)))
