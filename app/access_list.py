"""The sign-in proxy's allow list, kept the same as the people list
(knowledge_base/08, Phase B step 1b: inviting from the People window).

The proxy (Cloudflare Access) decides who reaches the instance at all. Its
policy admits the members of one *rule group*; this module owns that group
and rewrites it from the people list every time the list changes, so an
admin invites, blocks and removes people in Dedust and never has to open
the proxy's dashboard for it.

The group holds one "this e-mail address" rule per person who is on the
people list and not blocked, plus the admins named in DEDUST_ADMINS. It
belongs to Dedust: a rule put into it by hand is overwritten at the next
change. Rules for anyone else go into the proxy's policy next to the group.

Configuration (environment; unset = off, the people list then only says
what people are here and the proxy's list is kept by hand):
  DEDUST_ACCESS_ACCOUNT     the proxy account's id
  DEDUST_ACCESS_API_TOKEN   an API token that may edit the account's Access
                            rule groups (a secret: it can open the door)
  DEDUST_ACCESS_GROUP       the rule group's name (default "Dedust people";
                            a second instance on the same account needs its own)
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

from app import identity

API = "https://api.cloudflare.com/client/v4"

_LOCK = threading.Lock()
_STATE: dict = {"ok": None, "at": None, "error": None, "count": None, "emails": None}


def _account() -> str:
    return (os.environ.get("DEDUST_ACCESS_ACCOUNT") or "").strip()


def _token() -> str:
    return (os.environ.get("DEDUST_ACCESS_API_TOKEN") or "").strip()


def group_name() -> str:
    return (os.environ.get("DEDUST_ACCESS_GROUP") or "").strip() or "Dedust people"


def configured() -> bool:
    return bool(_account() and _token())


def status() -> dict:
    """What an admin needs to see: is the proxy's list connected, and is it
    the same as the people list right now."""
    return {"configured": configured(), "group": group_name(), "ok": _STATE["ok"], "at": _STATE["at"],
            "error": _STATE["error"], "count": _STATE["count"]}


def _call(method: str, path: str, body: Optional[dict] = None):
    """One call to the proxy's API; the `result` of a successful answer.
    A refusal raises RuntimeError with the API's own message."""
    req = urllib.request.Request(
        API + path, method=method,
        data=None if body is None else json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            doc = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            doc = json.loads(e.read().decode("utf-8"))
        except Exception:
            raise RuntimeError(f"the sign-in service answered HTTP {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"the sign-in service could not be reached ({getattr(e, 'reason', e)})") from None
    if not isinstance(doc, dict) or not doc.get("success"):
        msgs = [str(x.get("message") or x.get("code")) for x in (doc.get("errors") or []) if isinstance(x, dict)] \
            if isinstance(doc, dict) else []
        raise RuntimeError("; ".join(m for m in msgs if m) or "the sign-in service refused the request")
    return doc.get("result")


def _groups_path() -> str:
    return f"/accounts/{urllib.parse.quote(_account(), safe='')}/access/groups"


def _find() -> Optional[dict]:
    name = group_name()
    found = _call("GET", _groups_path() + "?" + urllib.parse.urlencode({"name": name, "per_page": 1000})) or []
    return next((g for g in found if isinstance(g, dict) and g.get("name") == name), None)


def _only_emails(group: dict) -> Optional[list]:
    """The group's addresses when it is exactly a list of e-mail rules and
    nothing else; None when it holds anything we did not put there."""
    if group.get("exclude") or group.get("require"):
        return None
    out = []
    for rule in group.get("include") or []:
        email = (rule.get("email") or {}).get("email") if isinstance(rule, dict) and set(rule) == {"email"} else None
        if not email:
            return None
        out.append(str(email).lower())
    return sorted(out)


def sync(force: bool = False) -> dict:
    """Make the proxy's rule group the same as the people list. Never
    raises: the outcome is in the returned status (and in status() after).
    Without `force` nothing is sent when the list is as it was at the last
    successful run."""
    with _LOCK:
        if not configured():
            return status()
        want = identity.allowed_emails()
        if not force and _STATE["ok"] and _STATE["emails"] == want:
            return status()
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            if not want:
                raise RuntimeError("the people list is empty: there is nobody to let in")
            body = {"name": group_name(), "include": [{"email": {"email": e}} for e in want],
                    "exclude": [], "require": [], "is_default": False}
            g = _find()
            if g is None:
                _call("POST", _groups_path(), body)
            elif _only_emails(g) != want:
                _call("PUT", f"{_groups_path()}/{urllib.parse.quote(str(g.get('id')), safe='')}", body)
            _STATE.update(ok=True, at=now, error=None, count=len(want), emails=want)
        except Exception as e:
            _STATE.update(ok=False, at=now, error=str(e)[:300], emails=None)
        return status()
