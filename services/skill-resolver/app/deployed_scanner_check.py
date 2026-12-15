"""Stdlib-only negative/positive checks runnable against a DEPLOYED copy.

No pytest, no installs. Exits non-zero on any failure.
Verifies, in the production app directory it is run from:
  * benign extras excluded (skill still publishes),
  * binaries outside assets/ excluded with diagnostics,
  * real credential material still quarantines the whole skill,
  * the local-no-auth allowance is exact, not a heuristic.
"""
import hashlib
import shutil
import sys
import tempfile
from pathlib import Path

from multi_client_resolver.central_store import (
    CentralSkillStore,
    StoreValidationError,
)
from multi_client_resolver.shared_ingest import _secret_hit

REAL_KEY = "sk-" + "A1b2C3d4E5f6G7h8J9k0LmNoPqRs"
fails = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" :: " + extra) if extra and not cond else ""))
    if not cond:
        fails.append(name)


def mkskill(root, name, body="Body"):
    d = root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\n---\n{body}\n", encoding="utf-8")
    return d


import os
_base = Path(os.environ.get("SCANCHK_BASE") or Path.home())
_base.mkdir(parents=True, exist_ok=True)
tmp = Path(tempfile.mkdtemp(prefix="scanchk-", dir=str(_base)))
try:
    # 1. benign extras -> published, diagnostics emitted
    d = mkskill(tmp, "benign")
    (d / "README.md").write_text("# r", encoding="utf-8")
    (d / "LICENSE").write_text("MIT", encoding="utf-8")
    (d / ".DS_Store").write_bytes(b"\x00junk")
    (d / "scripts").mkdir()
    (d / "scripts" / "t.py").write_text("print(1)\n", encoding="utf-8")
    (d / "scripts" / "__pycache__").mkdir()
    (d / "scripts" / "__pycache__" / "t.pyc").write_bytes(b"\x00c")
    diags = []
    snap = CentralSkillStore.scan_skill_directory(d, diagnostics=diags)
    pub = {c.rel_path for c in snap.companion_files}
    reasons = {e["path"]: e["reason"] for e in diags}
    check("benign extras publish skill", pub == {"scripts/t.py", "README.md", "LICENSE"}, str(pub))
    check("SKILL.md raw hash preserved",
          snap.sha256 == hashlib.sha256((d / "SKILL.md").read_bytes()).hexdigest())
    check("DS_Store diagnostic", reasons.get(".DS_Store") == "ignored_extra_file")
    check("pycache diagnostic",
          reasons.get("scripts/__pycache__/") == "ignored_cache_directory")

    # 2. binaries
    d = mkskill(tmp, "bins")
    (d / "scripts").mkdir(); (d / "assets").mkdir()
    (d / "scripts" / "x.bin").write_bytes(b"\xff\xfe\x00bin")
    (d / "assets" / "w.exe").write_bytes(b"MZ\x90\x00bin")
    (d / "assets" / "ok.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00")
    diags = []
    snap = CentralSkillStore.scan_skill_directory(d, diagnostics=diags)
    reasons = {e["path"]: e["reason"] for e in diags}
    pub = {c.rel_path for c in snap.companion_files}
    check("only safe asset published", pub == {"assets/ok.png"}, str(pub))
    check("binary outside assets excluded",
          reasons.get("scripts/x.bin") == "binary_outside_assets")
    check("bad asset ext excluded",
          reasons.get("assets/w.exe") == "unsupported_binary_extension")

    # 3. credentials still quarantine
    for rel, content in [
        (".env", "OPENAI_API_KEY=" + REAL_KEY),
        ("scripts/.env.local", "T=" + REAL_KEY),
        ("assets/server.key", "-----BEGIN RSA PRIVATE KEY-----\n"),
        ("references/c.pem", "-----BEGIN PRIVATE KEY-----\n"),
        ("scripts/credentials.json", '{"t":"x"}'),
        ("scripts/id_rsa", "-----BEGIN OPENSSH PRIVATE KEY-----\n"),
    ]:
        d = mkskill(tmp, "cred" + rel.replace("/", "_").replace(".", ""))
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        try:
            CentralSkillStore.scan_skill_directory(d, diagnostics=[])
            check("credential quarantines " + rel, False, "NOT rejected")
        except StoreValidationError as e:
            check("credential quarantines " + rel, True)
            check("no secret echoed " + rel, REAL_KEY not in str(e))

    d = mkskill(tmp, "secretmd", body="api_key = " + REAL_KEY)
    try:
        CentralSkillStore.scan_skill_directory(d, diagnostics=[])
        check("secret in SKILL.md quarantines", False, "NOT rejected")
    except StoreValidationError as e:
        check("secret in SKILL.md quarantines", True)
        check("no secret echoed SKILL.md", REAL_KEY not in str(e))

    d = mkskill(tmp, "secretcomp")
    (d / "references").mkdir()
    (d / "references" / "n.md").write_text("token: " + REAL_KEY, encoding="utf-8")
    try:
        CentralSkillStore.scan_skill_directory(d, diagnostics=[])
        check("secret in companion quarantines", False, "NOT rejected")
    except StoreValidationError:
        check("secret in companion quarantines", True)

    # 4. exact allowance only
    check("local-no-auth allowed", _secret_hit('api-key: "local-no-auth"') is False)
    check("near-miss still secret", _secret_hit('api-key: "local-no-auth-prod-7f3a9"') is True)
    check("real key still secret", _secret_hit("api_key = " + REAL_KEY) is True)
    check("private key still secret", _secret_hit("-----BEGIN RSA PRIVATE KEY-----") is True)
    check("slack token still secret", _secret_hit("xoxb-1234567890-abcdefghij") is True)
    check("gh token still secret", _secret_hit("ghp_" + "a" * 24) is True)
    check("allowance does not mask later secret",
          _secret_hit('api-key: "loc' 'al-no-auth"\nx: ghp_' + "c" * 24) is True)

    # 5. source-code expression assignments (comfyui coverage fix)
    COMFY = "    api_key = resolve_api_key(args.api_key)"
    check("exact comfyui source expression passes",
          _secret_hit(COMFY + "\n") is False)
    check("env lookup expression passes",
          _secret_hit("api_key = os.environ['OPENAI_API_KEY']\n") is False)
    check("attribute expression passes",
          _secret_hit("self.api_key = cfg.api_key\n") is False)
    check("annotated call expression passes",
          _secret_hit("api_key: str = resolve_api_key(a)\n") is False)
    check("quoted real key still secret",
          _secret_hit('api_key = "' + REAL_KEY + '"\n') is True)
    check("unquoted real key still secret",
          _secret_hit("api_key = " + REAL_KEY + "\n") is True)
    check("unquoted bare identifier still secret",
          _secret_hit("api_key = AKIAIOSFODNN7EXAMPLE1234\n") is True)
    check("json mapping literal still secret",
          _secret_hit('"api_key": "' + REAL_KEY + '"\n') is True)
    check("yaml unquoted literal still secret",
          _secret_hit("api-key: " + REAL_KEY + "\n") is True)
    check("code expression does not mask later secret",
          _secret_hit(COMFY + "\napi_key = " + REAL_KEY + "\n") is True)
    check("code expression does not mask later token",
          _secret_hit(COMFY + "\nxoxb-1234567890abcdefghij\n") is True)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print("\n%d checks failed" % len(fails))
sys.exit(1 if fails else 0)
