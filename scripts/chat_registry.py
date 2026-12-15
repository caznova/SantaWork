import re

SID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}")


def registry_owners(entries):
    """Map every live key, stable mail_sid, checker_agent_id, and alias to its authoritative stable owner."""
    mapping = {}
    if not isinstance(entries, dict):
        return mapping
    for sid, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        stable = entry.get("mail_sid", sid)
        if not isinstance(stable, str) or not stable:
            continue
        aliases = entry.get("aliases", [])
        names = [sid, stable]
        if entry.get("checker_agent_id"):
            names.append(entry["checker_agent_id"])
        if isinstance(aliases, list):
            names.extend(aliases)
        for name in names:
            if isinstance(name, str) and name:
                mapping[name] = stable
    return mapping


def validate_registry(entries, previous=None):
    if not isinstance(entries, dict):
        raise ValueError("invalid chat registry")
    owners = {}
    for sid, entry in entries.items():
        if not isinstance(entry, dict) or entry.get("session_id", sid) != sid:
            raise ValueError("invalid chat registry entry")
        aliases = entry.get("aliases", [])
        if not isinstance(aliases, list):
            raise ValueError("invalid chat aliases")
        for name in (sid, entry.get("mail_sid", sid), entry.get("checker_agent_id", sid), *aliases):
            if not isinstance(name, str) or not SID_RE.fullmatch(name) or owners.setdefault(name, sid) != sid:
                raise ValueError("invalid or conflicting chat identity")
        if sid in aliases or len(set(aliases)) != len(aliases):
            raise ValueError("duplicate chat alias")
    for name, stable in (previous or {}).items():
        if isinstance(stable, dict):
            stable = stable.get("mail_sid", name)
        for check in (name, stable):
            owner = owners.get(check)
            if owner and entries[owner].get("mail_sid", owner) != stable:
                raise ValueError("inconsistent chat mail_sid")
    return {name: sid for name, sid in owners.items() if name != sid}
