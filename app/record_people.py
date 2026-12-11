"""People named in a record's JSON, and the surnames two records share.

A record's extracted object (`structured.data`, else `.llm`) may hold a list
of people: any top-level field whose value is a list of objects in which a
person's surname can be read. Nothing here knows a schema by name; a list
counts when its items follow these key conventions:

    surname   `family_names`, `family_name`, `surnames`, `surname`,
              `last_name`: a string or a list of strings, on the item itself
              or inside its `name_parts` / `parts` object
    name      `name_as_printed`, `full_name`, `name` (else the name parts
              joined)
    role      `role_original`, `role`, `title`, `position`, `role_en`

A list without a readable surname in any item (a list of other names, of
branches, of amounts) is not a list of people.

Two people match when they share a surname key: the surname with accents
and case folded and everything but letters dropped. A hyphenated surname
also matches on each of its parts. Spelling variants (Weisz / Weiss) are
different keys: the comparison is a reading aid for a person deciding, not
a decision.
"""
from __future__ import annotations

SURNAME_KEYS = ("family_names", "family_name", "surnames", "surname", "last_name")
NAME_KEYS = ("name_as_printed", "full_name", "name")
ROLE_KEYS = ("role_original", "role", "title", "position", "role_en")
PARTS_KEYS = ("name_parts", "parts")


def surname_key(s) -> str:
    """Accents and case folded, letters only."""
    try:
        from unidecode import unidecode
        s = unidecode(str(s or ""))
    except ImportError:
        s = str(s or "")
    return "".join(ch for ch in s.lower() if ch.isalpha())


def _strings(v) -> list:
    if isinstance(v, str):
        return [v.strip()] if v.strip() else []
    if isinstance(v, (list, tuple)):
        return [x.strip() for x in v if isinstance(x, str) and x.strip()]
    return []


def _person(item: dict) -> dict | None:
    """{"name", "role", "surnames", "keys"} for one list item, or None when
    no surname can be read from it."""
    parts = next((item[k] for k in PARTS_KEYS if isinstance(item.get(k), dict)), {})
    surnames = []
    for src in (item, parts):
        for k in SURNAME_KEYS:
            for s in _strings(src.get(k)):
                if s not in surnames:
                    surnames.append(s)
    keys = []
    for s in surnames:
        for piece in [s] + (s.replace("‐", "-").replace("–", "-").split("-") if "-" in s or "‐" in s or "–" in s else []):
            k = surname_key(piece)
            if len(k) >= 2 and k not in keys:
                keys.append(k)
    if not keys:
        return None
    name = next((item[k].strip() for k in NAME_KEYS if isinstance(item.get(k), str) and item[k].strip()), None)
    if not name:                                   # no printed name: the parts, in the order they are given
        bits = []
        for v in parts.values():
            bits += _strings(v)
        name = " ".join(bits) or " ".join(surnames)
    role = next((item[k].strip() for k in ROLE_KEYS if isinstance(item.get(k), str) and item[k].strip()), None)
    return {"name": name, "role": role, "surnames": surnames, "keys": keys}


def people_of(structured) -> list:
    """The people a record's structured object names, in the order they are
    listed; [] when it holds no list of people. One entry per person and
    role as extracted: nothing is merged."""
    if not isinstance(structured, dict):
        return []
    obj = structured.get("data") if structured.get("data") is not None else structured.get("llm")
    if not isinstance(obj, dict):
        return []
    out = []
    for field, v in obj.items():
        if not isinstance(v, list) or not v or not all(isinstance(x, dict) for x in v):
            continue
        found = [p for p in (_person(x) for x in v) if p]
        for p in found:
            p["field"] = field
        out += found
    return out


def _named(people: list) -> list:
    """[{"name", "roles"}]: a person listed under several roles is shown
    once, with every role, in the order of listing."""
    out = {}
    for p in people:
        e = out.setdefault(p["name"], {"name": p["name"], "roles": []})
        if p.get("role") and p["role"] not in e["roles"]:
            e["roles"].append(p["role"])
    return list(out.values())


def shared_surnames(a: list, b: list) -> list:
    """What two lists of people (as `people_of` returns them) share:
    [{"key", "surname", "a": [...], "b": [...]}], one entry per shared
    surname key, by surname. `a` / `b` are the people of each side who bear
    it, as {"name", "roles"}. `surname` is the spelling in `a`."""
    def by_key(people):
        m = {}
        for p in people or []:
            for k in p.get("keys") or []:
                m.setdefault(k, []).append(p)
        return m
    ma, mb = by_key(a), by_key(b)
    out = []
    for k in ma:
        if k not in mb:
            continue
        spelled = next((s for p in ma[k] for s in p.get("surnames") or [] if surname_key(s) == k), None) \
            or next((s for p in ma[k] for s in p.get("surnames") or []), k)
        out.append({"key": k, "surname": spelled, "a": _named(ma[k]), "b": _named(mb[k])})
    out.sort(key=lambda x: x["key"])
    return out
