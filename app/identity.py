"""Who is asking: identity of a request and the instance's people list
(knowledge_base/08, Phase B step 1).

Sign-in itself is not done here. An identity-aware proxy in front of the
instance (Cloudflare Access) signs people in and attaches a signed token
to every request it lets through; this module checks that token and reads
the e-mail address from it. The instance never sees a password.

Three kinds of caller:
  * a person      — a valid proxy token: {"id": e-mail, "via": "access"}
  * the shared key — ECONAI_TOKEN (scripts on the host, emergency access):
                     {"id": "shared-key", "via": "token"}
  * local         — a request from the machine itself, or any request on an
                     instance with no guard configured: {"id": "local"}

Configuration (environment; all optional — unset means the check is off and
the instance behaves as before):
  DEDUST_ACCESS_TEAM   the proxy's team name ("myteam") or team domain
                       ("https://myteam.cloudflareaccess.com")
  DEDUST_ACCESS_AUD    the application's audience tag(s), comma-separated
  DEDUST_ADMINS        e-mail addresses that are always admin, comma-separated
  DEDUST_PEOPLE_PATH   where the people list lives (a file on a volume in
                       Docker, so a rebuild keeps it)

The people list is instance data, never code: who has been seen, their
display name, whether they are an admin, whether they are blocked. The
proxy decides who gets in at all; this list decides what they are here.
"""
from __future__ import annotations

import calendar
import contextvars
import json
import os
import threading
import time
import urllib.request
from pathlib import Path
from typing import Optional

LOCAL = {"id": "local", "name": "local", "admin": True, "via": "local"}
SHARED_KEY = {"id": "shared-key", "name": "shared key", "admin": True, "via": "token"}

_USER = contextvars.ContextVar("dedust_user", default=LOCAL)

_KEYS: dict = {"at": 0.0, "by_kid": {}, "team": None}
_KEYS_LOCK = threading.Lock()
_KEYS_MAX_AGE = 12 * 3600        # the proxy rotates its key every few weeks; old keys stay valid for days
_KEYS_MIN_REFETCH = 60           # an unknown key id triggers a refetch, at most this often

_PEOPLE_LOCK = threading.Lock()
_SEEN_WRITE_EVERY = 600          # last_seen is written at most this often per person


def current() -> dict:
    """The caller of the request being handled."""
    return _USER.get()


def stamp() -> Optional[str]:
    """The caller's id for writing into data (who verified this page, who
    decided this record). None for the local caller: a single-user instance
    has nobody to name."""
    u = _USER.get()
    return None if u.get("via") == "local" else u.get("id")


def set_current(user: dict):
    return _USER.set(user)


def reset_current(tok) -> None:
    _USER.reset(tok)


# ── configuration ───────────────────────────────────────────────────────────

def team_domain() -> Optional[str]:
    t = (os.environ.get("DEDUST_ACCESS_TEAM") or "").strip().rstrip("/")
    if not t:
        return None
    if t.startswith("http://") or t.startswith("https://"):
        return t
    return f"https://{t}" if "." in t else f"https://{t}.cloudflareaccess.com"


def audiences() -> list:
    return [a.strip() for a in (os.environ.get("DEDUST_ACCESS_AUD") or "").split(",") if a.strip()]


def enabled() -> bool:
    """Proxy sign-in is configured (both the team and an audience tag)."""
    return bool(team_domain() and audiences())


def env_admins() -> set:
    return {a.strip().lower() for a in (os.environ.get("DEDUST_ADMINS") or "").split(",") if a.strip()}


def people_path() -> Path:
    return Path(os.environ.get("DEDUST_PEOPLE_PATH") or (Path(__file__).parent / "people.json"))


# ── the proxy's token ───────────────────────────────────────────────────────

def _fetch_keys(team: str) -> dict:
    import jwt
    with urllib.request.urlopen(f"{team}/cdn-cgi/access/certs", timeout=10) as r:
        doc = json.loads(r.read().decode("utf-8"))
    return {k["kid"]: jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(k))
            for k in doc.get("keys") or [] if k.get("kid")}


def _key_for(kid: str):
    """The proxy's public key with this id; the key set is cached and
    fetched again when it is old or the id is unknown (a rotation)."""
    team = team_domain()
    with _KEYS_LOCK:
        now = time.time()
        stale = _KEYS["team"] != team or now - _KEYS["at"] > _KEYS_MAX_AGE
        unknown = kid not in _KEYS["by_kid"] and now - _KEYS["at"] > _KEYS_MIN_REFETCH
        if stale or unknown:
            try:
                _KEYS.update(by_kid=_fetch_keys(team), at=now, team=team)
            except Exception:
                if _KEYS["team"] != team:
                    _KEYS.update(by_kid={}, at=now, team=team)
                else:
                    _KEYS["at"] = now          # keep the old keys, try again later
        return _KEYS["by_kid"].get(kid)


def verify(token: str) -> Optional[dict]:
    """The token's claims when it is a genuine, current token of OUR
    application from OUR team; None otherwise. Signature (RS256, the key
    named in the token header), issuer, audience and expiry are all checked."""
    if not token or not enabled():
        return None
    import jwt
    try:
        kid = jwt.get_unverified_header(token).get("kid")
        key = _key_for(kid) if kid else None
        if key is None:
            return None
        return jwt.decode(token, key=key, algorithms=["RS256"], audience=audiences(),
                          issuer=team_domain(), options={"require": ["exp", "iss", "aud"]})
    except Exception:
        return None


def user_from_claims(claims: dict) -> Optional[dict]:
    """A person (the token carries an e-mail address) or a service token of
    the proxy (no e-mail, a client id in `common_name`)."""
    email = str(claims.get("email") or "").strip().lower()
    if email:
        p = touch(email)
        return {"id": email, "name": p.get("name") or email, "admin": is_admin(email, p),
                "via": "access", "blocked": bool(p.get("blocked"))}
    cn = str(claims.get("common_name") or "").strip()
    if cn:
        return {"id": f"service:{cn}", "name": "service token", "admin": False, "via": "access"}
    return None


# ── the people list ─────────────────────────────────────────────────────────

def _load() -> dict:
    try:
        d = json.loads(people_path().read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("people"), dict):
            return d
    except (OSError, ValueError):
        pass
    return {"people": {}}


def _save(d: dict) -> None:
    p = people_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def is_admin(email: str, person: Optional[dict] = None) -> bool:
    email = email.lower()
    if email in env_admins():
        return True
    if person is None:
        person = _load()["people"].get(email) or {}
    return bool(person.get("admin")) and not person.get("blocked")


def touch(email: str) -> dict:
    """Note that this person was here (a first visit adds them to the list)
    and return their entry."""
    email = email.lower()
    with _PEOPLE_LOCK:
        d = _load()
        p = d["people"].get(email)
        now = _now()
        if p is None:
            p = d["people"][email] = {"first_seen": now, "last_seen": now}
            _save(d)
        else:
            try:
                age = time.time() - calendar.timegm(time.strptime(p.get("last_seen") or "", "%Y-%m-%dT%H:%M:%SZ"))
            except ValueError:
                age = _SEEN_WRITE_EVERY + 1
            if age > _SEEN_WRITE_EVERY:
                p["last_seen"] = now
                if not p.get("first_seen"):
                    p["first_seen"] = now
                _save(d)
        return dict(p)


def list_people() -> list:
    d = _load()
    fixed = env_admins()
    out = []
    for email in sorted(set(d["people"]) | fixed):
        p = d["people"].get(email) or {}
        out.append({"email": email, "name": p.get("name") or "", "admin": email in fixed or bool(p.get("admin")),
                    "admin_fixed": email in fixed, "blocked": bool(p.get("blocked")),
                    "first_seen": p.get("first_seen"), "last_seen": p.get("last_seen"),
                    "added_by": p.get("added_by")})
    return out


def allowed_emails() -> list:
    """Everyone who should get through the sign-in page: the people on the
    list who are not blocked, and the admins named in the configuration."""
    d = _load()
    return sorted(env_admins() | {e for e, p in d["people"].items() if not p.get("blocked")})


def set_person(email: str, name=None, admin=None, blocked=None, by: str = "") -> dict:
    """Add a person or change their name / admin / blocked flags."""
    email = email.strip().lower()
    if not email or "@" not in email or " " in email:
        raise ValueError("not an e-mail address")
    with _PEOPLE_LOCK:
        d = _load()
        p = d["people"].get(email)
        if p is None:
            p = d["people"][email] = {"added_by": by or None, "added": _now()}
        if name is not None:
            p["name"] = str(name).strip()
        if admin is not None:
            p["admin"] = bool(admin)
        if blocked is not None:
            p["blocked"] = bool(blocked)
        _save(d)
    return next(x for x in list_people() if x["email"] == email)


def remove_person(email: str) -> bool:
    email = email.strip().lower()
    with _PEOPLE_LOCK:
        d = _load()
        if email not in d["people"]:
            return False
        del d["people"][email]
        _save(d)
    return True
