"""JIT skill pick by TypeSafe Jev: one Choice question over the embedding top_k skills plus a no-skill option.

Replaces the LIKE + LIMIT 10 prefilter and the client's 0.52 embedding cutoff for the SantaClaude JIT
path. Benchmark (bench/jev_jit, 22 labelled prompts): 22/22 correct vs 16/22 for the old path, p50 324 ms.
Embeddings rank every store skill first and Jev sees only the top_k (default 20), so the request stays the
same size as the store grows and never reaches the API's 255-option cap; in that benchmark the right skill
was always within the embedding top 2.

Egress: the user's prompt plus the top_k skills' ids and frontmatter descriptions (clipped) go to TypeSafe.
Skill bodies never leave the host. The key comes from TYPESAFE_API_KEY or the macOS Keychain and is
never logged or echoed. Any failure raises JevUnavailable so the caller can fall back to embeddings.
"""

from __future__ import annotations

import json
import logging
import os
import ssl
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

ENDPOINT = "https://api.typesafe.ai/v1/systemone"
MODEL = "jev-latest"
NO_SKILL = "none_of_these"
MAX_OPTIONS = 255  # API limit per Choice question
# python.org framework Pythons ship no CA bundle (urllib then fails CERTIFICATE_VERIFY_FAILED); macOS's is here
SYSTEM_CA_FILE = "/etc/ssl/cert.pem"
QUESTION = ("An AI coding assistant receives `user_message`. Which skill's instructions would it need to read "
            "to handle this message well?")
NO_SKILL_CRITERION = ("No listed skill is specifically needed; the message is chit-chat, general coding, "
                      "or about something none of the skills cover.")

# (url, body, headers, timeout_s) -> parsed JSON response; injectable for tests
Transport = Callable[[str, bytes, Mapping[str, str], float], Any]


class JevUnavailable(Exception):
    """Jev could not give a usable answer; the message is a short reason, never provider text or the key."""


@dataclass(frozen=True)
class JevPick:
    skill_id: Optional[str]  # None = Jev chose no skill
    probability: float

    @property
    def choice(self) -> Optional[str]:
        """The chosen option id of a generic choose() question (None = its none option)."""
        return self.skill_id


def _urllib_transport(url: str, body: bytes, headers: Mapping[str, str], timeout_s: float,
                      context: Optional[ssl.SSLContext] = None) -> Any:
    req = urllib.request.Request(url, data=body, method="POST", headers=dict(headers))
    try:
        with urllib.request.urlopen(req, timeout=timeout_s, context=context) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise JevUnavailable(f"http_{e.code}") from None
    except Exception as e:  # timeout, DNS, TLS, bad JSON
        raise JevUnavailable(f"transport_{type(e).__name__}") from None


class JevChoiceSelector:
    def __init__(self, api_key: str, *, endpoint: str = ENDPOINT, model: str = MODEL, timeout_s: float = 1.5,
                 max_desc_chars: int = 300, transport: Optional[Transport] = None,
                 ca_file: Optional[str] = None, top_k: int = 20) -> None:
        if not api_key:
            raise ValueError("api_key required")
        if not 1 <= top_k < MAX_OPTIONS:
            raise ValueError(f"top_k must be 1..{MAX_OPTIONS - 1}")
        self.top_k = top_k
        self._api_key = api_key
        self.endpoint = endpoint
        self.model = model
        self.timeout_s = timeout_s
        self.max_desc_chars = max_desc_chars
        if transport is None:
            ctx = ssl.create_default_context(cafile=ca_file)  # raises if ca_file is missing or not PEM
            transport = lambda url, body, headers, t: _urllib_transport(url, body, headers, t, ctx)  # noqa: E731
        self._transport = transport

    def __repr__(self) -> str:  # never leak the key
        return f"<JevChoiceSelector model={self.model!r} top_k={self.top_k} timeout_s={self.timeout_s}>"

    def _clip(self, text: str) -> str:
        text = " ".join(str(text).split())
        return text if len(text) <= self.max_desc_chars else text[: self.max_desc_chars] + "…"

    def choose(self, state: Mapping[str, Any], question_id: str, instructions: str, options: Mapping[str, str],
               none_option: Optional[Tuple[str, str]] = None) -> JevPick:
        """One Choice question. options: id -> criterion (clipped); none_option: (id, criterion), appended last and
        answered as choice None. Only `state` and the criteria leave the host. Raises JevUnavailable."""
        if not options:
            raise JevUnavailable("no_options")
        if none_option and none_option[0] in options:
            raise JevUnavailable("option_collides_with_none_option")
        if len(options) + (1 if none_option else 0) > MAX_OPTIONS:
            raise JevUnavailable("too_many_options")
        criteria = {oid: self._clip(desc) for oid, desc in options.items()}
        if none_option:
            criteria[none_option[0]] = none_option[1]
        body = json.dumps({"state": dict(state), "model": self.model,
                           "questions": {question_id: {"type": "choice", "instructions": instructions,
                                                       "criteria": criteria}}}).encode("utf-8")
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        res = self._transport(self.endpoint, body, headers, self.timeout_s)
        try:
            ans = res["answers"][question_id]
            choice = ans["choice"]
            prob = float(ans["probabilities"][choice])
        except (KeyError, TypeError, ValueError):
            raise JevUnavailable("malformed_response") from None
        if choice not in criteria:
            raise JevUnavailable("choice_outside_options")
        return JevPick(None if none_option and choice == none_option[0] else choice, prob)

    def pick(self, query: str, skills: Mapping[str, str]) -> JevPick:
        """skills: id -> description. Returns the chosen skill id, or None when Jev picks no skill."""
        if not skills:
            return JevPick(None, 1.0)
        if NO_SKILL in skills:
            raise JevUnavailable("skill_id_collides_with_no_skill_option")
        if len(skills) + 1 > MAX_OPTIONS:
            raise JevUnavailable("too_many_skills")
        return self.choose({"user_message": query}, "skill", QUESTION, skills, (NO_SKILL, NO_SKILL_CRITERION))


def keychain_key(service: str) -> Optional[str]:
    """Read a generic password from the login Keychain; None if absent, locked or not on macOS."""
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", service, "-w"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    key = r.stdout.strip()
    return key if r.returncode == 0 and key else None


def file_key(path: str) -> Optional[str]:
    """Read the key from a file only this user can read; a group/other-readable file is refused."""
    p = os.path.expanduser(path)
    try:
        if os.stat(p).st_mode & 0o077:
            logger.warning("jev_choice: %s is readable by group/others; refusing it (chmod 600)", p)
            return None
        with open(p, encoding="utf-8") as f:
            key = f.read().strip()
    except OSError:
        return None
    return key or None


def lookup_key(keychain_service: str = "typesafe", key_file: str = "~/.santaclaude/typesafe.key") -> Optional[str]:
    """TypeSafe key: env TYPESAFE_API_KEY, then the Keychain, then key_file (mode 600). Needs no server config;
    the key is returned to the caller only and never logged."""
    return (os.environ.get("TYPESAFE_API_KEY", "").strip()
            or keychain_key(keychain_service)
            or file_key(key_file))


def from_config(config: Mapping[str, Any]) -> Optional[JevChoiceSelector]:
    """Build the selector from server config {"jev_choice": {...}}; None (logged) when disabled or keyless.

    Key lookup: env TYPESAFE_API_KEY, then the Keychain (unreachable from SSH and from launchd before a GUI
    login on a headless host), then key_file (default ~/.santaclaude/typesafe.key, mode 600).
    """
    cfg = config.get("jev_choice") or {}
    if not cfg.get("enabled"):
        logger.info("jev_choice: disabled in config; JIT uses embeddings only")
        return None
    key = lookup_key(cfg.get("keychain_service", "typesafe"), cfg.get("key_file", "~/.santaclaude/typesafe.key"))
    if not key:
        logger.warning("jev_choice: enabled but no TypeSafe key (env TYPESAFE_API_KEY, Keychain or key_file); "
                       "JIT uses embeddings only")
        return None
    ca_file = cfg.get("ca_file") or (SYSTEM_CA_FILE if os.path.exists(SYSTEM_CA_FILE) else None)
    try:
        sel = JevChoiceSelector(key, endpoint=cfg.get("endpoint", ENDPOINT), model=cfg.get("model", MODEL),
                                timeout_s=float(cfg.get("timeout_s", 1.5)), ca_file=ca_file,
                                top_k=int(cfg.get("top_k", 20)))
    except (OSError, ssl.SSLError) as e:
        logger.warning("jev_choice: CA file %s unusable (%s); JIT uses embeddings only", ca_file, type(e).__name__)
        return None
    except (TypeError, ValueError) as e:
        logger.warning("jev_choice: bad config (%s); JIT uses embeddings only", e)
        return None
    logger.info("jev_choice: enabled (%r)", sel)
    return sel
