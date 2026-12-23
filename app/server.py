"""
EconAI FastAPI backend.

Serves LabelMe JSON + images from any folder on disk.
Accepts corrections and writes them back to the JSON.

Run:
  python -m uvicorn app.server:app --reload --port 8000
or via econai.py (coming soon).
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import asyncio
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from typing import Any, List

from app.pipeline import (
    list_projects,
    load_config,
    load_pipeline,
    save_pipeline,
    stages_for,
    project_dir,
    advance_stage,
    set_stage,
    normalize_tags,
)

from contextlib import asynccontextmanager

# ---------------------------------------------------------------------------
# Atomic JSON writes — concurrent handlers (SSE OCR/LLM runs, row edits,
# shape patches) may write the same page JSON; a plain write_text can leave
# an interleaved/corrupt file.  Serialize writes and use temp-file + replace
# so readers always see a complete document.
# ---------------------------------------------------------------------------
_JSON_WRITE_LOCK = threading.Lock()


def _write_json(path, obj):
    path = Path(path)
    text = json.dumps(obj, indent=2, ensure_ascii=False)
    with _JSON_WRITE_LOCK:
        fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                                   prefix=path.name + ".", suffix=".tmp")
        try:
            # mkstemp makes the file 0600; in Docker that is root-only, and a
            # host-side backup running as another user cannot read it. Give
            # it the ordinary mode before it takes the real file's place.
            try:
                os.chmod(tmp, 0o644)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            # Windows: os.replace fails while ANYTHING holds the target open —
            # Dropbox sync and antivirus scanners routinely do for a second or
            # two.  Retry with backoff for up to ~10 s before giving up.
            delay = 0.05
            for attempt in range(12):
                try:
                    os.replace(tmp, str(path))
                    return
                except PermissionError:
                    if attempt == 11:
                        break
                    time.sleep(delay)
                    delay = min(delay * 1.7, 2.0)
            # Last resort: direct write.  Not crash-atomic, but we hold the
            # global write lock so no other server thread interleaves, and it
            # beats losing the data outright.
            print(f"[write_json] os.replace blocked for {path.name} — "
                  f"falling back to direct write", flush=True)
            path.write_text(text, encoding="utf-8")
            try:
                os.unlink(tmp)
            except OSError:
                pass
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


@asynccontextmanager
async def lifespan(app):
    # Warm up EasyOCR on startup so the first user request is fast
    import asyncio, concurrent.futures
    def _warmup():
        try:
            _get_easyocr_reader(["en", "hu"])
            print("EasyOCR warmed up (GPU)", flush=True)
        except Exception as e:
            print(f"EasyOCR warmup failed: {e}", flush=True)
    asyncio.get_event_loop().run_in_executor(
        concurrent.futures.ThreadPoolExecutor(max_workers=1), _warmup
    )
    yield

app = FastAPI(title="Dedust", version="0.1.0", lifespan=lifespan)

from app.validator import router as _validator_router
app.include_router(_validator_router)

import os as _os

# Allow the browser (same host, any port) to call the API
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Remote-access guard (Phase A). INERT unless the ECONAI_TOKEN environment
# variable is set — with no token, behavior is identical to before (and the
# default bind is 127.0.0.1, so nothing is reachable remotely anyway).
# With a token set:
#   * requests from localhost stay unrestricted (local workflow unchanged),
#   * remote requests need the token (Bearer header, X-Econai-Token, cookie
#     set by /static/login.html, or ?token=),
#   * remote requests may only touch folders under <repo>/projects/ (the
#     `folder` param otherwise accepts arbitrary filesystem paths).
#
# Identity (Phase B step 1, app/identity.py). When a sign-in proxy is
# configured (DEDUST_ACCESS_TEAM + DEDUST_ACCESS_AUD), a remote request that
# carries the proxy's signed token is let in as THAT PERSON (the e-mail in
# the token, after signature / issuer / audience / expiry checks). The
# shared token keeps working, as the "shared key" (scripts on the host,
# emergency access). Every request has a caller: `identity.current()`.
# ---------------------------------------------------------------------------
import contextvars
import secrets as _secrets
from app import identity as _identity
from app import access_list as _access_list
from app import access_policy as _policy
from app import activity as _activity
from starlette.routing import Match as _RouteMatch

_REMOTE_REQ = contextvars.ContextVar("econai_remote_request", default=False)
PROJECTS_ROOT = (Path(__file__).parent.parent / "projects").resolve()

_AUTH_EXEMPT = ("/static/login.html", "/api/login", "/static/manifest.json",
                "/static/sw.js", "/static/icon-192.png", "/static/icon-512.png")


def _req_token(request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get("x-econai-token")
            or request.cookies.get("econai_token")
            or request.query_params.get("token") or "")


def _route_of(scope) -> tuple:
    """The route this request will be given to, and its path parameters."""
    for r in app.router.routes:
        if getattr(r, "endpoint", None) is None:
            continue
        try:
            m, child = r.matches(scope)
        except Exception:
            continue
        if m == _RouteMatch.FULL:
            return r, (child.get("path_params") or {})
    return None, {}


_ROLE_WORDS = {"none": "no access to", "view": "view access to", "edit": "edit access to",
               "manage": "manage access to"}


def _role_refusal(project: Optional[str], need: str, have: str) -> str:
    where = f"project '{project}'" if project else "this"
    return (f"You have {_ROLE_WORDS[have]} {where}; this needs {need} access. "
            "Ask an admin of this Dedust instance.")


def _require(project: Optional[str], need: str) -> None:
    """The caller must be at least `need` in `project` (roles: app/identity.py).
    Every request about a project passes here at least once: in the guard
    when the address names the project, in `_folder_gate` when a folder
    does, or called by the handler when only the request's body does."""
    i = _activity.info()
    if i is not None:
        i["gated"] = True
    u = _identity.current()
    if u.get("admin"):
        return
    if not project or project == "_trash":          # projects/ itself, the trash
        raise HTTPException(status_code=403, detail="Only an admin of this instance can open this folder")
    have = _identity.role_of(u, project)
    if _identity.ROLES.index(have) < _identity.ROLES.index(need):
        raise HTTPException(status_code=403, detail=_role_refusal(project, need, have))


def _require_any(need: str) -> None:
    """The caller must be at least `need` in some project."""
    if not _identity.may_any(_identity.current(), need):
        raise HTTPException(status_code=403,
                            detail=f"This needs {need} access to at least one project. "
                                   "Ask an admin of this Dedust instance.")


def _made_project(name: str) -> None:
    """Whoever makes a project manages it."""
    u = _identity.current()
    if u.get("via") == "access" and "@" in str(u.get("id")):
        _identity.set_role(u["id"], name, "manage")


def _role_check(user: dict, role: str, info: dict, request) -> Optional[str]:
    """Why `user` may not call a route of class `role` (app/access_policy.py);
    None when they may. For a route about one project the check is made here
    when the address says which project (its name, or a `folder`); otherwise
    `info["need"]` is left for `_folder_gate` / `_require` to check."""
    if user.get("admin") or role in ("open", "any"):
        info["gated"] = True
        return None
    if role == "admin":
        return "Only an admin of this instance can do this"
    if role in ("any_edit", "any_manage"):
        info["gated"] = True
        need = role[4:]
        return None if _identity.may_any(user, need) else (
            f"This needs {need} access to at least one project. Ask an admin of this Dedust instance.")
    info["need"] = role
    project = info.get("project")
    if project is None and request.query_params.get("folder"):
        p = Path(request.query_params["folder"])
        try:
            parts = (p if p.is_absolute() else Path.cwd() / p).resolve().relative_to(PROJECTS_ROOT).parts
        except (ValueError, OSError):
            return "Remote sessions may only access folders under projects/"
        project = parts[0] if parts else ""
        if not project or project == "_trash":
            return "Only an admin of this instance can open this folder"
    if project is not None:
        info["gated"] = True
        have = _identity.role_of(user, project)
        if _identity.ROLES.index(have) < _identity.ROLES.index(role):
            return _role_refusal(project, role, have)
    return None


async def _served(request, call_next, user: dict):
    """Run a request the guard has let through as `user`: check the caller's
    role against the route's class, and hand the finished request to the
    activity log (app/activity.py). Class and log kind are the route's row
    in app/access_policy.py."""
    if request.url.path.startswith("/static/"):
        return await call_next(request)
    route, params = _route_of(request.scope)
    if route is None:
        return await call_next(request)
    fn = getattr(route.endpoint, "__name__", "")
    role, kind, label = _policy.of(fn, request.method)
    info = {"fn": fn}
    if route.path.startswith("/api/project/{name}"):
        info["project"] = params.get("name")
    tok = _activity.begin(info)
    t0, status = time.time(), 500
    try:
        from fastapi.responses import JSONResponse
        refusal = _role_check(user, role, info, request)
        if refusal:
            status = 403
            return JSONResponse({"detail": refusal}, status_code=403)
        resp = await call_next(request)
        status = resp.status_code
        if status < 400 and not info.get("gated"):
            # A route about a project that never said which one. Nothing is
            # handed out unchecked; tests/test_roles.py keeps this from happening.
            status = 403
            return JSONResponse({"detail": "This request was not checked against a project "
                                           "(a fault in Dedust: tell the person who runs it)"},
                                status_code=403)
        return resp
    finally:
        _activity.end(tok)
        if kind:
            try:
                detail = dict(info.get("detail") or {})
                detail.update({k: v for k, v in params.items() if k != "name"})
                _activity.record(user, kind, label, info.get("project"), status,
                                 ms=int((time.time() - t0) * 1000),
                                 page=request.query_params.get("stem"), detail=detail or None)
            except Exception:
                pass                              # the log never breaks a request


@app.middleware("http")
async def _remote_guard(request, call_next):
    token = os.environ.get("ECONAI_TOKEN")
    signin = _identity.enabled()
    if not token and not signin:
        return await _served(request, call_next, _identity.LOCAL)   # guard disabled — legacy behavior
    host = request.client.host if request.client else ""
    if host in ("127.0.0.1", "::1"):
        return await _served(request, call_next, _identity.LOCAL)   # local stays unrestricted
    path = request.url.path
    if path in _AUTH_EXEMPT:
        return await call_next(request)
    from fastapi.responses import JSONResponse, RedirectResponse
    user = None
    if signin:                                   # a person, vouched for by the sign-in proxy
        def _who(tok_):                           # may fetch the proxy's keys and write the people list
            claims = _identity.verify(tok_)
            return _identity.user_from_claims(claims) if claims else None
        user = await asyncio.to_thread(_who, request.headers.get("cf-access-jwt-assertion")
                                       or request.cookies.get("CF_Authorization") or "")
        if user and user.get("blocked"):
            return JSONResponse({"detail": "Your access to this Dedust instance has been closed. "
                                           "Ask the person who runs it."}, status_code=403)
    if user is None and token and _secrets.compare_digest(_req_token(request), token):
        user = _identity.SHARED_KEY
    if user is not None:
        tok = _REMOTE_REQ.set(True)              # authorized remote → caged folders
        utok = _identity.set_current(user)
        try:
            return await _served(request, call_next, user)
        finally:
            _identity.reset_current(utok)
            _REMOTE_REQ.reset(tok)
    wants_html = "text/html" in request.headers.get("accept", "")
    if request.method == "GET" and wants_html:
        return RedirectResponse("/static/login.html")
    return JSONResponse({"detail": "Missing or invalid token"}, status_code=401)


class LoginBody(BaseModel):
    token: str


@app.post("/api/login")
def api_login(body: LoginBody):
    """Exchange the shared token for a long-lived cookie (used by the login
    page so remote browsers authenticate once per device)."""
    real = os.environ.get("ECONAI_TOKEN")
    if not real:
        raise HTTPException(status_code=400, detail="Remote access is not enabled on this server")
    if not _secrets.compare_digest(body.token, real):
        raise HTTPException(status_code=401, detail="Wrong token")
    from fastapi.responses import JSONResponse
    resp = JSONResponse({"ok": True})
    resp.set_cookie("econai_token", real, max_age=60 * 60 * 24 * 30,
                    httponly=True, samesite="lax")
    return resp


# ── who am I, and the people list (admins) ──────────────────────────────────

def _require_admin() -> dict:
    u = _identity.current()
    if not u.get("admin"):
        raise HTTPException(status_code=403, detail="Only an admin of this instance can do this")
    return u


@app.get("/api/me")
def api_me():
    """The caller: a signed-in person (e-mail), the shared key, or local.
    `signin` says whether this instance has a sign-in proxy configured."""
    u = _identity.current()
    out = {"id": u["id"], "name": u.get("name") or u["id"], "admin": bool(u.get("admin")),
           "via": u.get("via"), "signin": _identity.enabled()}
    if u.get("via") == "access":
        out["logout"] = "/cdn-cgi/access/logout"
    out.update(_identity.roles_view(u))           # default_role + roles {project: role}
    out["any_edit"], out["any_manage"] = _identity.may_any(u, "edit"), _identity.may_any(u, "manage")
    return out


class PersonBody(BaseModel):
    name:    Optional[str] = None
    admin:   Optional[bool] = None
    blocked: Optional[bool] = None
    roles:   Optional[dict] = None       # {project: "none"|"view"|"edit"|"manage", or null = the default again}


class DefaultRoleBody(BaseModel):
    role: str


@app.get("/api/people")
def api_people():
    """Everyone this instance knows: invited by an admin, or seen signing
    in. `door` says whether the sign-in side's allow list is kept by this
    instance and whether it is the same as this list right now."""
    _require_admin()
    return {"people": _identity.list_people(), "signin": _identity.enabled(), "door": _access_list.status(),
            "default_role": _identity.default_role(), "roles": list(_identity.ROLES),
            "projects": [p["name"] for p in list_projects()]}


@app.put("/api/people/{email}")
def api_people_set(email: str, body: PersonBody):
    """Invite a person, or change their name, admin right or blocked state.
    An admin cannot block themself or give up their own admin right (so the
    instance is never left without one by a slip). The change is saved
    here first, then the sign-in side's allow list is brought in line; if
    that fails the change stays and `door` carries the reason."""
    me = _require_admin()
    email = email.strip().lower()
    if email == me["id"] and (body.blocked or body.admin is False):
        raise HTTPException(status_code=400, detail="You cannot block yourself or remove your own admin right")
    if email in _identity.env_admins() and (body.admin is False or body.blocked):
        raise HTTPException(status_code=400, detail="This admin is set in the server's configuration (DEDUST_ADMINS) "
                                                    "and can only be changed there")
    try:
        person = _identity.set_person(email, body.name, body.admin, body.blocked, by=me["id"],
                                      roles=body.roles)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if body.roles:
        by_role: dict = {}                    # one short line for the log, however many projects
        for project, role in body.roles.items():
            by_role.setdefault(role or "default", []).append(str(project))
        _activity.note(person=email, roles="; ".join(
            f"{role}: {', '.join(names[:5])}" + (f" and {len(names) - 5} more" if len(names) > 5 else "")
            for role, names in by_role.items()))
    only_roles = body.roles and body.name is None and body.admin is None and body.blocked is None
    return {"ok": True, "person": person,
            "door": _access_list.status() if only_roles else _access_list.sync()}


@app.put("/api/people-default-role")
def api_people_default_role(body: DefaultRoleBody):
    """What a signed-in person may do in a project where they have no role
    of their own: none, view, edit or manage."""
    _require_admin()
    try:
        role = _identity.set_default_role(body.role)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _activity.note(role=role)
    return {"ok": True, "default_role": role}


@app.delete("/api/people/{email}")
def api_people_remove(email: str):
    """Take a person off the list. Where this instance keeps the sign-in
    side's allow list they no longer get in; where it does not, the
    sign-in side may still admit them and they are listed again at their
    next visit (block them instead)."""
    me = _require_admin()
    email = email.strip().lower()
    if email == me["id"]:
        raise HTTPException(status_code=400, detail="You cannot remove yourself")
    if email in _identity.env_admins():
        raise HTTPException(status_code=400, detail="This admin is set in the server's configuration (DEDUST_ADMINS) "
                                                    "and can only be removed there")
    return {"ok": _identity.remove_person(email), "door": _access_list.sync()}


@app.get("/api/activity")
def api_activity(limit: int = Query(200, ge=1, le=2000), who: Optional[str] = Query(None),
                 project: Optional[str] = Query(None)):
    """The activity log, newest first (admins): who did what, in which
    project, when, and how it ended. `enabled` is false on an instance that
    keeps no log (DEDUST_ACTIVITY_DIR unset)."""
    _require_admin()
    return {"enabled": _activity.enabled(), "rows": _activity.read(limit, who or None, project or None)}


@app.post("/api/people/sync")
def api_people_sync():
    """Send the whole allow list to the sign-in side again (after a failed
    update, or the first time, which also creates the list there)."""
    _require_admin()
    if not _access_list.configured():
        raise HTTPException(status_code=400, detail="This instance is not connected to the sign-in side's allow list")
    return {"door": _access_list.sync(force=True)}


# ---------------------------------------------------------------------------
# Who has a page open (knowledge_base/08, Phase B step 4): a warning for the
# editor, never a block. Kept in memory — nothing is written into the page
# file, and a restart forgets it until the next heartbeats (seconds).
# One process serves everybody (uvicorn workers=1), so one table is enough.
# ---------------------------------------------------------------------------
_PRESENCE: dict = {}              # (folder key, stem) -> {(caller id, tab): {name, via, since, at}}
_PRESENCE_TAB: dict = {}          # (caller id, tab) -> (folder key, stem): a window is on one page
_PRESENCE_LOCK = threading.Lock()
PRESENCE_TTL = 75                 # seconds without a heartbeat (the editor sends one every 25 s)


def _presence_drop(me: tuple) -> Optional[dict]:
    key = _PRESENCE_TAB.pop(me, None)
    here = _PRESENCE.get(key) if key else None
    if not here:
        return None
    old = here.pop(me, None)
    if not here:
        _PRESENCE.pop(key, None)
    return dict(old, key=key) if old else None


@app.get("/api/page/presence")
def api_page_presence(folder: str = Query(...), stem: str = Query(...), tab: str = Query(...),
                      leave: bool = Query(False)):
    """The editor's heartbeat for an open page. Notes that this caller's
    window `tab` has the page open (a caller who may only view is not
    noted: they cannot overwrite anything), and answers who else has it
    open: `others` = [{id, name, via, same_person, since}]. `leave` takes
    the window off the page."""
    d = _resolve_folder(folder)
    u = _identity.current()
    key, me, now = (str(d).lower(), stem.lower()), (u["id"], tab[:40]), time.time()
    iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
    with _PRESENCE_LOCK:
        if len(_PRESENCE_TAB) > 2000:                         # windows that closed without saying so
            for k in [k for k, pk in _PRESENCE_TAB.items()
                      if now - ((_PRESENCE.get(pk) or {}).get(k) or {}).get("at", 0) > PRESENCE_TTL]:
                _presence_drop(k)
        old = _presence_drop(me)
        if not leave and _identity.may(u, _project_of(d), "edit"):
            since = old["since"] if old and old["key"] == key and now - old["at"] <= PRESENCE_TTL else now
            _PRESENCE.setdefault(key, {})[me] = {"name": u.get("name") or u["id"], "via": u.get("via"),
                                                  "since": since, "at": now}
            _PRESENCE_TAB[me] = key
        here = _PRESENCE.get(key) or {}
        for k in [k for k, e in here.items() if now - e["at"] > PRESENCE_TTL]:
            _presence_drop(k)
        others = [{"id": k[0], "name": e["name"], "via": e["via"], "same_person": k[0] == u["id"],
                   "since": iso(e["since"])}
                  for k, e in sorted((_PRESENCE.get(key) or {}).items(), key=lambda x: x[1]["since"]) if k != me]
    return {"others": others}


# ---------------------------------------------------------------------------
# Per-page mutation serialization — handlers do read-modify-write on the page
# JSON, so two concurrent mutations of the same page (second browser tab,
# batch op overlapping a click) could each read the old file and the later
# write would silently erase the earlier change.  _write_json makes each
# write crash-atomic; this middleware makes the whole request atomic by
# queueing mutating requests per (folder, stem).  SSE/streaming runs release
# the lock when the stream starts — long OCR/LLM runs stay unserialized by
# design (they write once at the end and the client serializes its own ops).
# ---------------------------------------------------------------------------
_PAGE_MUT_LOCKS: dict = {}
_PAGE_MUT_GUARD = threading.Lock()

def _page_mut_lock(folder: str, stem: str):
    try:
        fkey = str(Path(folder).resolve()).lower()
    except OSError:
        fkey = folder.lower()
    key = (fkey, stem.lower())
    with _PAGE_MUT_GUARD:
        lock = _PAGE_MUT_LOCKS.get(key)
        if lock is None:
            lock = _PAGE_MUT_LOCKS[key] = asyncio.Lock()
    return lock

@app.middleware("http")
async def _serialize_page_mutations(request, call_next):
    if request.method in ("PATCH", "POST", "PUT", "DELETE") \
            and request.url.path.startswith("/api/page") \
            and not request.url.path.startswith("/api/page/shape/llm"):
        # LLM endpoints are exempt: they run in parallel by design and use
        # merge-safe per-shape writes (_merge_shape_fields) instead of
        # whole-document read-modify-write.
        folder = request.query_params.get("folder")
        stem   = request.query_params.get("stem")
        if folder and stem:
            async with _page_mut_lock(folder, stem):
                return await call_next(request)
    return await call_next(request)

# Serve the frontend from app/static/
STATIC_DIR = Path(__file__).parent / "static"
STATIC_DIR.mkdir(exist_ok=True)

class _NoCacheStaticFiles(StaticFiles):
    """Static files with Cache-Control: no-cache.

    The browser may keep a copy but must revalidate on every request
    (a cheap 304 when unchanged), so a plain reload always picks up
    edits to index.html & co — no more stale-build hard-reload ritual."""
    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp

app.mount("/static", _NoCacheStaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _project_of(p: Path) -> Optional[str]:
    """The project a folder belongs to: the first folder under projects/,
    or, for a folder elsewhere (local use), the one that holds annotations/."""
    try:
        parts = p.resolve().relative_to(PROJECTS_ROOT).parts
        return parts[0] if parts else None
    except (ValueError, OSError):
        return p.parent.name if p.name == "annotations" else p.name


def _folder_gate(p: Path, need: Optional[str] = None) -> Path:
    """Every folder a request names passes here: authorized REMOTE requests
    (see _remote_guard) are caged to the repo's projects/ root, the project
    is written down for the activity log, and the caller's role in it is
    checked against what the route needs (`need` overrides that, for a
    second folder the request only reads from)."""
    if _REMOTE_REQ.get():
        try:
            rp = p.resolve()
            rp.relative_to(PROJECTS_ROOT)
        except (ValueError, OSError):
            raise HTTPException(status_code=403,
                detail="Remote sessions may only access folders under projects/")
        p = rp
    project = _project_of(p)
    _activity.note_project(project)
    need = need or (_activity.info() or {}).get("need")
    if need:
        _require(project, need)
    return p


def _resolve_folder(folder: str) -> Path:
    """Resolve a folder path that may be absolute or relative to cwd.
    Authorized REMOTE requests (see _remote_guard) are caged to the repo's
    projects/ root — locally the historic any-path behavior is unchanged."""
    p = Path(folder)
    if not p.is_absolute():
        p = Path.cwd() / p
    p = _folder_gate(p)
    if not p.exists():
        raise HTTPException(status_code=404, detail=f"Folder not found: {p}")
    if not p.is_dir():
        raise HTTPException(status_code=400, detail=f"Not a directory: {p}")
    return p


def _find_image(folder: Path, stem: str) -> Optional[Path]:
    for ext in (".jpg", ".jpeg", ".png", ".tif", ".tiff"):
        candidate = folder / (stem + ext)
        if candidate.exists():
            return candidate
    return None


def _resolve_pdf_source(ann_dir: Path, pdf_source: str) -> Optional[Path]:
    """Locate the source PDF for a page on THIS machine.

    `pdf_source` in older JSONs is an absolute path baked in at import time
    (machine-specific). The PDF itself is copied into <project>/sources/ at
    import, so we resolve robustly: relative-to-project first, then a basename
    fallback in sources/ — which repairs the legacy absolute-path JSONs too."""
    if not pdf_source:
        return None
    proj = ann_dir.parent                 # annotations/ -> project root
    # The basename must survive a path from the OTHER operating system: a
    # Windows path has no forward slashes, so on Linux Path(...).name would
    # be the whole string and the sources/ fallback could never match
    # (foldbirtok1935 on Azure, 2026-10-21). Split on both separators.
    base = re.split(r"[\\/]", pdf_source.rstrip("\\/"))[-1]
    cands = []
    p = Path(pdf_source)
    if p.is_absolute():
        cands.append(p)                   # same machine / unchanged path
    else:
        cands += [proj / pdf_source, ann_dir / pdf_source]
    cands += [proj / "sources" / base, ann_dir / "sources" / base,
              proj / base, ann_dir / base]
    for c in cands:
        try:
            if c.exists():
                return c
        except OSError:
            pass
    return None


def _page_sort_key(name: str) -> tuple:
    """Sort page_1 < page_2 < ... < page_10 (natural sort)."""
    parts = re.split(r"(\d+)", name)
    return tuple(int(p) if p.isdigit() else p.lower() for p in parts)


# ---------------------------------------------------------------------------
# Routes — page listing
# ---------------------------------------------------------------------------

@app.get("/api/pages")
def list_pages(folder: str = Query(..., description="Absolute or relative path to the annotations folder")):
    """Return a sorted list of page stems that have both a JSON and an image."""
    d = _resolve_folder(folder)
    pages = []
    for jf in sorted(d.glob("*.json"), key=lambda p: _page_sort_key(p.stem)):
        img = _find_image(d, jf.stem)
        if img:
            pages.append({
                "stem": jf.stem,
                "json": jf.name,
                "image": img.name,
            })
    return {"folder": str(d), "pages": pages}


@app.get("/api/json-stems")
def list_json_stems(folder: str = Query(...)):
    """Return every JSON stem in the folder sorted naturally — no image required."""
    d = _resolve_folder(folder)
    stems = [jf.stem for jf in sorted(d.glob("*.json"),
                                       key=lambda p: _page_sort_key(p.stem))]
    return {"stems": stems}


@app.get("/api/search")
def api_search(
    folder: str = Query(...),
    q:      str = Query(..., description="Text to find (case/accent-insensitive substring)"),
    label:  str = Query("", description="Comma-sep annotation labels to restrict to; empty = all"),
    layer:  str = Query("best", description="best | any | human | llm | ocr | pdf"),
    limit:  int = Query(500, description="Max results returned (the total keeps counting)"),
):
    """Full-text search across every page JSON of the folder.

    Cells with an internal row structure are searched row by row (the
    canonical view — one hit per matching row); cells without are searched in
    their flat text layers line by line. Matching uses the authority
    matcher's folding: case-insensitive, accent-insensitive, punctuation- and
    whitespace-tolerant. `layer`: "best" follows Human > LLM > OCR > PDF and
    searches only the winning layer; "any" reports the first layer (in that
    order) whose text matches; a named layer searches just that one."""
    d  = _resolve_folder(folder)
    qf = _auth_fold(q)
    if not qf:
        raise HTTPException(status_code=400, detail="Empty query")
    labels  = {l.strip() for l in label.split(",") if l.strip()}
    _LAYERS = ("human", "llm", "ocr", "pdf")
    if layer not in ("best", "any") and layer not in _LAYERS:
        raise HTTPException(status_code=400, detail=f"Unknown layer: {layer}")

    def flat(sh, L):
        if L == "human":
            return (sh.get("human_output") or {}).get("human_corrected_text") or ""
        if L == "llm":
            return (sh.get("openai_output") or {}).get("response") or ""
        if L == "ocr":
            return ((sh.get("tesseract_output") or {}).get("ocr_text")
                    or (sh.get("easyocr_output") or {}).get("ocr_text") or "")
        return sh.get("pdf_text") or ""

    def candidates(get):
        """(layer, text) pairs to test for one unit, honoring the layer choice."""
        if layer == "best":
            for L in _LAYERS:
                t = (get(L) or "").strip()
                if t:
                    return [(L, t)]
            return []
        if layer == "any":
            return [(L, get(L) or "") for L in _LAYERS]
        return [(layer, get(layer) or "")]

    def first_match(text):
        """The first line of `text` containing the query, else None."""
        for ln in text.split("\n"):
            if ln.strip() and qf in _auth_fold(ln):
                return ln.strip()
        return None

    results, total = [], 0
    for jf in sorted(d.glob("*.json"), key=lambda p: _page_sort_key(p.stem)):
        try:
            shapes = json.loads(jf.read_text(encoding="utf-8")).get("shapes", [])
        except Exception:
            continue
        for idx, sh in enumerate(shapes):
            if labels and sh.get("label", "") not in labels:
                continue
            rows = (sh.get("row_struct") or {}).get("rows") or []
            hits = []                     # (row_n, layer, matched line)
            if rows:
                for i, r in enumerate(rows):
                    for L, t in candidates(lambda L, r=r: r.get(L)):
                        ln = first_match(t)
                        if ln is not None:
                            hits.append((r.get("n") or i + 1, L, ln))
                            break         # first matching layer wins per row
            else:
                for L, t in candidates(lambda L: flat(sh, L)):
                    matched = [ln.strip() for ln in t.split("\n")
                               if ln.strip() and qf in _auth_fold(ln)]
                    if matched:
                        hits.extend((None, L, ln) for ln in matched)
                        break             # first matching layer wins per cell
            for row_n, L, line in hits:
                total += 1
                if len(results) < limit:
                    results.append({
                        "stem": jf.stem, "idx": idx,
                        "label": sh.get("label", ""),
                        "table": sh.get("table") or 0,
                        "super_row": sh.get("super_row"),
                        "super_col": sh.get("super_column"),
                        "row_n": row_n, "layer": L,
                        "text": line[:200],
                    })
    return {"query": q, "total": total,
            "truncated": total > len(results), "results": results}


# ---------------------------------------------------------------------------
# Routes — serving files
# ---------------------------------------------------------------------------

@app.get("/api/image")
def get_image(folder: str = Query(...), stem: str = Query(...)):
    """Serve the image file for a given page stem."""
    d = _resolve_folder(folder)
    img = _find_image(d, stem)
    if img is None:
        raise HTTPException(status_code=404, detail=f"No image found for '{stem}'")
    return FileResponse(str(img), media_type="image/jpeg",
                        headers={"Cache-Control": "no-store"})


@app.get("/api/page")
def get_page(folder: str = Query(...), stem: str = Query(...)):
    """Return the LabelMe JSON for a page, with shape indices added."""
    d = _resolve_folder(folder)
    jf = d / f"{stem}.json"
    if not jf.exists():
        raise HTTPException(status_code=404, detail=f"JSON not found: {jf}")

    data = json.loads(jf.read_text(encoding="utf-8"))

    # Inject a stable index into each shape so the frontend can reference them
    for i, shape in enumerate(data.get("shapes", [])):
        shape["_idx"] = i

    return data


# ---------------------------------------------------------------------------
# Routes — saving corrections
# ---------------------------------------------------------------------------

class ShapeUpdate(BaseModel):
    human_corrected_text: Optional[str] = None
    points: Optional[list] = None          # [[x1,y1],[x2,y2]] for box edits
    label: Optional[str] = None            # label rename
    # §H5 record chaining (per-shape, label-agnostic): True sets, False clears
    continuation:   Optional[bool] = None  # continues the previous box in reading order
    group_locked:   Optional[bool] = None  # hand-assigned record id, kept by the sweep
    group_id:       Optional[int]  = None  # record id (with clear_group_id to unset)
    clear_group_id: Optional[bool] = None


@app.patch("/api/page/shape")
def update_shape(
    folder: str = Query(...),
    stem:   str = Query(...),
    idx:    int = Query(..., description="Shape index (_idx from GET /api/page)"),
    body:   ShapeUpdate = ...,
):
    """Patch one shape in the JSON and write the file back."""
    d  = _resolve_folder(folder)
    jf = d / f"{stem}.json"
    if not jf.exists():
        raise HTTPException(status_code=404, detail=f"JSON not found: {jf}")

    data   = json.loads(jf.read_text(encoding="utf-8"))
    shapes = data.get("shapes", [])

    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail=f"Shape index {idx} out of range (0–{len(shapes)-1})")

    shape = shapes[idx]

    if body.human_corrected_text is not None:
        if "human_output" not in shape:
            shape["human_output"] = {}
        shape["human_output"]["human_corrected_text"] = body.human_corrected_text
        _distribute_flat_to_rows(shape, "human", body.human_corrected_text)

    if body.points is not None:
        _rescale_row_struct(shape, shape.get("points"), body.points)
        shape["points"] = body.points

    if body.label is not None:
        shape["label"] = body.label

    if body.continuation is not None:
        if body.continuation:
            shape["continuation"] = True
        else:
            shape.pop("continuation", None)
    if body.group_locked is not None:
        if body.group_locked:
            shape["group_locked"] = True
        else:
            shape.pop("group_locked", None)
    if body.clear_group_id:
        shape["group_id"] = None
        shape.pop("group_locked", None)
    elif body.group_id is not None:
        shape["group_id"] = int(body.group_id)

    _write_json(jf, data)
    return {"ok": True, "idx": idx, "shape": {k: shape.get(k) for k in
            ("label", "continuation", "group_id", "group_locked")}}


# ---------------------------------------------------------------------------
# Routes — add / delete shapes
# ---------------------------------------------------------------------------

class NewShape(BaseModel):
    label: str
    points: list
    shape_type: str = "rectangle"


@app.post("/api/page/shape")
def add_shape(
    folder: str = Query(...),
    stem:   str = Query(...),
    body:   NewShape = ...,
):
    """Append a new shape to the JSON and return its index."""
    d  = _resolve_folder(folder)
    jf = d / f"{stem}.json"
    if not jf.exists():
        raise HTTPException(status_code=404, detail=f"JSON not found: {jf}")

    data = json.loads(jf.read_text(encoding="utf-8"))
    new_shape = {
        "label":      body.label,
        "points":     body.points,
        "group_id":   None,
        "shape_type": body.shape_type,
        "flags":      {},
    }
    data["shapes"].append(new_shape)
    new_idx = len(data["shapes"]) - 1
    _write_json(jf, data)
    return {"ok": True, "idx": new_idx}


class ShapesReplace(BaseModel):
    shapes: list


@app.put("/api/page/shapes")
def replace_shapes(
    folder: str = Query(...),
    stem:   str = Query(...),
    body:   ShapesReplace = ...,
):
    """Replace the entire shapes array (used by undo)."""
    d  = _resolve_folder(folder)
    jf = d / f"{stem}.json"
    if not jf.exists():
        raise HTTPException(status_code=404, detail=f"JSON not found: {jf}")
    data = json.loads(jf.read_text(encoding="utf-8"))
    data["shapes"] = body.shapes
    _write_json(jf, data)
    return {"ok": True, "count": len(body.shapes)}


# ---------------------------------------------------------------------------
# Row rules — arithmetic checks between lattice columns (e.g. "1+2=4"),
# stored as JSON in the annotation folder.  Deliberately NOT a .json file so
# the page-listing globs (*.json) never mistake it for a page.
# ---------------------------------------------------------------------------

_RULES_FILENAME = "econai_rules.cfg"


@app.get("/api/rules")
def api_get_rules(folder: str = Query(...)):
    d  = _resolve_folder(folder)
    rf = d / _RULES_FILENAME
    if not rf.exists():
        return {"rules": []}
    try:
        return {"rules": json.loads(rf.read_text(encoding="utf-8")).get("rules", [])}
    except Exception:
        return {"rules": []}


class RulesBody(BaseModel):
    rules: list    # [{"expr": "1+2=4", "name": "male + female = all"}, ...]


@app.put("/api/rules")
def api_put_rules(folder: str = Query(...), body: RulesBody = ...):
    d = _resolve_folder(folder)
    _write_json(d / _RULES_FILENAME, {"rules": body.rules})
    return {"ok": True, "count": len(body.rules)}


# ---------------------------------------------------------------------------
# Clips — a shared integer id stamped on annotations to link the same data
# unit across pages (shape["clip"]).  This endpoint scans every page JSON and
# returns the document-wide index clip -> [{stem, idx}] plus the max id, so
# the editor can show "dangling" clips and mint fresh numbers.
# ---------------------------------------------------------------------------

@app.get("/api/clips")
def api_get_clips(folder: str = Query(...)):
    d = _resolve_folder(folder)
    index: dict = {}
    mx = 0
    for jf in sorted(d.glob("*.json")):
        try:
            shapes = json.loads(jf.read_text(encoding="utf-8")).get("shapes", [])
        except Exception:
            continue
        for i, s in enumerate(shapes):
            c = s.get("clip")
            if c is None:
                continue
            try:
                c = int(c)
            except (TypeError, ValueError):
                continue
            index.setdefault(str(c), []).append({"stem": jf.stem, "idx": i})
            mx = max(mx, c)
    return {"clips": index, "max": mx}


class RuleLlmBody(BaseModel):
    prompt: str
    idxs:   Optional[list] = None    # legacy: whole-shape crops
    labels: Optional[list] = None    # parallel text labels for the images
    crops:  Optional[list] = None    # [{idx, label, y0, y1}] — y in abs page px;
                                     # band crop of one internal row (preferred)


@app.post("/api/page/rule-llm")
def api_rule_llm(
    folder: str = Query(...),
    stem:   str = Query(...),
    model:  str = Query("gpt-4o"),
    body:   RuleLlmBody = ...,
):
    """Rule-fix helper: send one prompt + several labeled cell crops to the
    LLM in a single message and return its raw reply."""
    import base64, io as _io
    from PIL import Image as PILImage

    d        = _resolve_folder(folder)
    jf       = d / f"{stem}.json"
    img_path = _find_image(d, stem)
    if not jf.exists():
        raise HTTPException(status_code=404, detail="JSON not found")
    if img_path is None:
        raise HTTPException(status_code=404, detail="Image not found")

    data   = json.loads(jf.read_text(encoding="utf-8"))
    shapes = data.get("shapes", [])
    img    = PILImage.open(str(img_path)).convert("RGB")
    w, h   = img.size

    # Normalize the two request shapes into one crop-spec list
    specs = []
    if body.crops:
        specs = body.crops
    elif body.idxs:
        labels = body.labels or [f"Image {i}" for i in body.idxs]
        specs  = [{"idx": i, "label": l} for i, l in zip(body.idxs, labels)]

    content = [{"type": "text", "text": body.prompt}]
    for spec in specs:
        idx = int(spec.get("idx", -1))
        if idx < 0 or idx >= len(shapes):
            continue
        x1, y1, x2, y2 = _shape_bbox(shapes[idx])
        pad = 4
        if spec.get("y0") is not None and spec.get("y1") is not None:
            cy0 = max(0, int(spec["y0"]) - 2)
            cy1 = min(h, int(spec["y1"]) + 2)
        else:
            cy0 = max(0, int(y1) - pad)
            cy1 = min(h, int(y2) + pad)
        crop = img.crop((max(0, int(x1) - pad), cy0,
                         min(w, int(x2) + pad), max(cy0 + 1, cy1)))
        # Upscale small band crops so digits stay readable for the LLM
        if crop.height < 48:
            scale = 48 / max(1, crop.height)
            crop  = crop.resize((max(1, int(crop.width * scale)), 48),
                                PILImage.LANCZOS)
        buf = _io.BytesIO()
        crop.save(buf, format="JPEG", quality=92)
        b64 = base64.b64encode(buf.getvalue()).decode()
        content.append({"type": "text", "text": str(spec.get("label", ""))})
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b64}",
                                      "detail": "high"}})

    try:
        client = _make_llm_client(model)
        resp   = _llm_complete(client, model,
                               [{"role": "user", "content": content}], 2048)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return {"response": (resp.choices[0].message.content or "").strip()}


# ---------------------------------------------------------------------------
# Route — LLM layout detection (experimental: whole page -> annotation boxes)
# ---------------------------------------------------------------------------

class LlmLayoutBody(BaseModel):
    prompt: str


@app.post("/api/page/llm-layout")
def api_llm_layout(
    folder: str = Query(...),
    stem:   str = Query(...),
    model:  str = Query("gpt-4o"),
    body:   LlmLayoutBody = ...,
):
    """Send the whole page image to the LLM and parse its returned bounding
    boxes into LabelMe shapes. Coordinates are expected as fractions of the
    image (0..1); a 0..1000 convention is auto-detected. Returns the parsed
    shapes (image-pixel points) + the raw reply — the client applies them so
    undo works."""
    import base64, io, json as _json, re
    from PIL import Image as PILImage

    d        = _resolve_folder(folder)
    img_path = _find_image(d, stem)
    if img_path is None:
        raise HTTPException(status_code=404, detail="Image not found")

    img = PILImage.open(str(img_path)).convert("RGB")
    W, H = img.size
    # Downscale for the LLM (coords are normalized, so the original W,H still
    # map correctly); keep aspect ratio, long side <= 2048
    send = img
    longest = max(W, H)
    if longest > 2048:
        scale = 2048 / longest
        send = img.resize((max(1, int(W * scale)), max(1, int(H * scale))), PILImage.LANCZOS)
    buf = io.BytesIO(); send.save(buf, format="JPEG", quality=90)
    b64 = base64.b64encode(buf.getvalue()).decode()

    content = [
        {"type": "text", "text": body.prompt},
        {"type": "image_url",
         "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "high"}},
    ]
    try:
        client = _make_llm_client(model)
        resp   = _llm_complete(client, model, [{"role": "user", "content": content}], 4096)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    raw = (resp.choices[0].message.content or "").strip()

    # Parse the first JSON array in the reply
    a, b = raw.find("["), raw.rfind("]")
    items = []
    if 0 <= a < b:
        try:
            items = _json.loads(raw[a:b + 1])
        except Exception:
            items = []

    # Auto-detect coordinate scale: fractions (<=1) vs 0..1000
    allnums = []
    for it in items:
        box = it.get("box") or it.get("bbox") or it.get("points")
        if isinstance(box, list) and len(box) >= 4:
            allnums += [float(x) for x in box[:4] if isinstance(x, (int, float))]
    scale = 1000.0 if (allnums and max(allnums) > 1.5) else 1.0

    shapes = []
    for it in items:
        if not isinstance(it, dict):
            continue
        label = str(it.get("label") or it.get("name") or "region").strip()
        box = it.get("box") or it.get("bbox") or it.get("points")
        if not (isinstance(box, list) and len(box) >= 4):
            continue
        try:
            x1, y1, x2, y2 = (float(box[0]), float(box[1]), float(box[2]), float(box[3]))
        except (TypeError, ValueError):
            continue
        x1, x2 = sorted((x1 / scale * W, x2 / scale * W))
        y1, y2 = sorted((y1 / scale * H, y2 / scale * H))
        x1 = max(0, min(W, x1)); x2 = max(0, min(W, x2))
        y1 = max(0, min(H, y1)); y2 = max(0, min(H, y2))
        if x2 - x1 < 1 or y2 - y1 < 1:
            continue
        shapes.append({"label": label,
                       "points": [[round(x1, 1), round(y1, 1)], [round(x2, 1), round(y2, 1)]],
                       "group_id": None, "shape_type": "rectangle", "flags": {},
                       "llm_layout": True})

    return {"response": raw, "shapes": shapes, "count": len(shapes),
            "image_w": W, "image_h": H}


# ---------------------------------------------------------------------------
# Internal row structure (row_struct)
#
# Each shape may carry exactly one row_struct describing its internal rows:
#   {"version": 1, "origin": "linebyline|anchored|converted|manual",
#    "rows": [{"n": 1, "y0": <abs page Y>, "y1": <abs page Y>,
#              "ocr": "...", "llm": "...", "human": "..."}, ...]}
# Coordinates are absolute page pixels; X is implicit (the shape bbox).
# The legacy flat text fields are re-derived from row_struct on every write,
# so all existing consumers (Excel export, diagnostics, batch conditions,
# anchoring source lookups) keep working unchanged.
# ---------------------------------------------------------------------------

_ROW_LAYERS = ("ocr", "llm", "human")


def _shape_bbox(shape):
    pts = shape["points"]
    xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def _sync_flat_from_rows(shape, layers=("human",)):
    """Re-derive flat text fields from row_struct for the given layers.

    Default = HUMAN ONLY. The flat OCR/LLM fields are the models' original
    outputs — overwriting them with the row-join on every row save (the old
    behavior) silently destroyed the originals: after inserting a row the
    flat text gained a phantom empty line, which made the panel's ⟳
    "re-distribute" a circular no-op forever. Only a line-by-line run that
    rewrites a layer should sync that layer's flat (pass it in `layers`).
    A layer whose rows are all empty is left untouched."""
    rs = shape.get("row_struct")
    if not rs or not rs.get("rows"):
        return
    rows = rs["rows"]

    def joined(layer):
        vals = [(r.get(layer) or "") for r in rows]
        return "\n".join(vals) if any(v.strip() for v in vals) else None

    if "ocr" in layers:
        t = joined("ocr")
        if t is not None:
            if not isinstance(shape.get("tesseract_output"), dict):
                shape["tesseract_output"] = {}
            shape["tesseract_output"]["ocr_text"] = t
    if "llm" in layers:
        t = joined("llm")
        if t is not None:
            if not isinstance(shape.get("openai_output"), dict):
                shape["openai_output"] = {}
            shape["openai_output"]["response"] = t
    if "human" in layers:
        t = joined("human")
        if t is not None:
            if not isinstance(shape.get("human_output"), dict):
                shape["human_output"] = {}
            shape["human_output"]["human_corrected_text"] = t


def _apply_layer_rows(shape, bands_abs, layer, texts, origin, force_boxes=False):
    """Write one layer's per-row texts into the shape's row_struct.
    If a structure with the same row count already exists, its boxes are kept
    and only this layer's values change; otherwise the structure is rebuilt
    from bands_abs (other layers survive when the row count matches).
    force_boxes=True always adopts bands_abs as the stored boxes — used by
    row-structure anchoring, where the projected bands are authoritative."""
    rs = shape.get("row_struct")
    if not force_boxes and rs and len(rs.get("rows", [])) == len(texts):
        for r, t in zip(rs["rows"], texts):
            r[layer] = t
            if layer == "llm":
                r.pop("llm_fixed", None)   # fresh LLM read replaces a rule-fix
    else:
        old = (rs or {}).get("rows", [])
        new_rows = []
        for i, ((b0, b1), t) in enumerate(zip(bands_abs, texts)):
            row = {"n": i + 1, "y0": float(b0), "y1": float(b1),
                   "ocr": "", "llm": "", "human": ""}
            row[layer] = t
            if len(old) == len(texts):
                for lay in _ROW_LAYERS:
                    if lay != layer and old[i].get(lay):
                        row[lay] = old[i][lay]
                        if lay == "llm" and old[i].get("llm_fixed"):
                            row["llm_fixed"] = True
                if old[i].get("pdf") is not None:
                    row["pdf"] = old[i]["pdf"]
            new_rows.append(row)
        shape["row_struct"] = {"version": 1, "origin": origin, "rows": new_rows}

    # A flat Human correction must never vanish from the table: if the rows'
    # human column is empty but flat human text exists (e.g. the structure
    # was just created by anchoring), pull it in top-aligned — extra lines
    # beyond the row count are truncated.
    rows_now = shape["row_struct"]["rows"]
    if layer != "human" and not any((r.get("human") or "").strip() for r in rows_now):
        flat_h = (shape.get("human_output") or {}).get("human_corrected_text") or ""
        if flat_h.strip():
            for r, t in zip(rows_now, _split_lines(flat_h)):
                r["human"] = t

    # Same protection for the model layers: when a rebuild changed the row
    # count, the OTHER layers were dropped from the rows while their flat
    # originals survived — a whole-cell LLM output then silently vanished
    # from the table and from exports (OCR-only export bug, foldbirtok1935).
    # Pull a flat layer back in when the rows are empty for it and the line
    # count matches the structure EXACTLY (a positional fit; anything else
    # stays manual via the panel's ⟳ / import-anyway buttons).
    def _pull_flat(lay, flat_text):
        if lay == layer or any((r.get(lay) or "").strip() for r in rows_now):
            return
        lines = _split_lines(flat_text or "")
        if lines and len(lines) == len(rows_now):
            for r, t in zip(rows_now, lines):
                r[lay] = t
    _pull_flat("llm", (shape.get("openai_output") or {}).get("response"))
    _pull_flat("ocr", (shape.get("tesseract_output") or {}).get("ocr_text")
                      or (shape.get("easyocr_output") or {}).get("ocr_text"))

    # a line-by-line run REWROTE this layer — its flat mirrors the new rows
    _sync_flat_from_rows(shape, layers=(layer, "human"))


def _split_lines(text):
    """Line split that PRESERVES row positions: leading/interior empty lines
    are kept — in a row-join they mark empty rows, and stripping them (the old
    behavior) shifted every value up so imports landed in the first N rows.
    Only CRs and trailing blank lines (a stray final newline) are dropped."""
    lines = [l.rstrip("\r") for l in (text or "").split("\n")]
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def _distribute_flat_to_rows(shape, layer, text):
    """Whole-cell OCR/LLM/human writes: push the flat text into the existing
    row_struct when the line counts match, so the table view stays in sync."""
    rs = shape.get("row_struct")
    if not rs or not rs.get("rows"):
        return
    lines = _split_lines(text)
    # fewer lines than rows = the missing tail rows are empty (a row-join
    # loses trailing empty rows on split); more lines than rows = a real
    # mismatch, leave the rows alone
    if lines and len(lines) <= len(rs["rows"]):
        lines += [""] * (len(rs["rows"]) - len(lines))
        for r, t in zip(rs["rows"], lines):
            r[layer] = t
            if layer == "llm":
                r.pop("llm_fixed", None)


def _existing_row_bands_rel(shape, crop_top, crop_h):
    """Return the existing row_struct bands converted to crop-relative
    coordinates (clamped), or None.  Used so re-running a layer reuses the
    established structure instead of re-detecting rows."""
    rs = shape.get("row_struct")
    if not rs or not rs.get("rows"):
        return None
    bands = []
    for r in rs["rows"]:
        t = max(0, int(round(r["y0"] - crop_top)))
        b = min(crop_h, int(round(r["y1"] - crop_top)))
        if b <= t:
            b = min(crop_h, t + 1)
        bands.append((t, b))
    return bands


def _rows_for_source(shape, crop, crop_top, cell_height, rows_source):
    """Row bands for a per-internal-row run, honoring the scope choice:
    'existing' = the cell's stored bands (400 if none), 'detect' = always
    re-detect from pixels, 'auto' = existing else detect."""
    existing = _existing_row_bands_rel(shape, crop_top, crop.height)
    if rows_source == "existing":
        if not existing:
            raise HTTPException(status_code=400,
                detail="This cell has no internal row structure — build one "
                       "first, or use 're-detect rows'")
        return existing
    if rows_source == "detect":
        return _detect_text_rows(crop, cell_height)
    return existing or _detect_text_rows(crop, cell_height)


def _project_ref_bands(ref_shape, crop_top, crop_h, ty1, ty2):
    """Project a reference shape's row_struct bands onto a target cell:
    linear map from the reference bbox y-range to the target bbox y-range,
    returned crop-relative and clamped.  None if the reference has no rows."""
    rows = ((ref_shape or {}).get("row_struct") or {}).get("rows") or []
    if not rows:
        return None
    _, ry1, _, ry2 = _shape_bbox(ref_shape)
    rh = (ry2 - ry1) or 1.0
    th = ty2 - ty1
    bands = []
    for r in rows:
        a = ty1 + (r["y0"] - ry1) * th / rh
        b = ty1 + (r["y1"] - ry1) * th / rh
        t  = max(0, int(round(a - crop_top)))
        bb = min(crop_h, int(round(b - crop_top)))
        if bb <= t:
            bb = min(crop_h, t + 1)
        bands.append((t, bb))
    return bands


def _rescale_row_struct(shape, old_pts, new_pts):
    """Linearly remap row bands when the shape bbox changes (move / resize)."""
    rs = shape.get("row_struct")
    if not rs or not rs.get("rows") or not old_pts or not new_pts:
        return
    oy = [p[1] for p in old_pts]; ny = [p[1] for p in new_pts]
    oy1, oy2 = min(oy), max(oy)
    ny1, ny2 = min(ny), max(ny)
    oh, nh = oy2 - oy1, ny2 - ny1
    if oh <= 0 or nh <= 0 or (oy1 == ny1 and oy2 == ny2):
        return
    for r in rs["rows"]:
        r["y0"] = ny1 + (r["y0"] - oy1) * nh / oh
        r["y1"] = ny1 + (r["y1"] - oy1) * nh / oh


class RowStructBody(BaseModel):
    rows:   list                    # [{y0, y1, ocr, llm, human}, ...] abs page Y
    origin: Optional[str] = None


class RowFieldPatch(BaseModel):
    row_i:         int                       # index into row_struct.rows
    human:         Optional[str] = None      # set the row's human value
    authority:     Optional[dict] = None     # entity record to assign
    set_authority: bool = False              # True + authority=None → clear


@app.patch("/api/page/shape/row-field")
def api_row_field(folder: str = Query(...), stem: str = Query(...),
                  idx: int = Query(...), body: RowFieldPatch = ...):
    """Targeted edit of ONE internal row's human text and/or authority,
    leaving every other row and field untouched (unlike the rows PATCH,
    which replaces the whole structure). Used by cross-page tools (the
    authority duplicate report) that edit rows on pages the editor hasn't
    loaded — the read-modify-write happens server-side under the lock."""
    d  = _resolve_folder(folder)
    jf = d / f"{stem}.json"
    if not jf.exists():
        raise HTTPException(status_code=404, detail=f"JSON not found: {jf}")
    with _SHAPE_MERGE_LOCK:
        data   = json.loads(jf.read_text(encoding="utf-8"))
        shapes = data.get("shapes", [])
        if idx < 0 or idx >= len(shapes):
            raise HTTPException(status_code=400, detail="Shape index out of range")
        shape = shapes[idx]
        rows  = (shape.get("row_struct") or {}).get("rows") or []
        if body.row_i < 0 or body.row_i >= len(rows):
            raise HTTPException(status_code=400, detail="Row index out of range")
        row = rows[body.row_i]
        if body.human is not None:
            row["human"] = body.human
            _sync_flat_from_rows(shape)
        if body.set_authority:
            if body.authority:
                row["authority"] = body.authority
            else:
                row.pop("authority", None)
        _write_json(jf, data)
    return {"ok": True, "row": row}


@app.patch("/api/page/shape/rows")
def update_row_struct(
    folder: str = Query(...),
    stem:   str = Query(...),
    idx:    int = Query(...),
    body:   RowStructBody = ...,
):
    """Replace a shape's internal row structure (divider edits, human cell
    edits, removal).  An empty rows list deletes the structure."""
    d  = _resolve_folder(folder)
    jf = d / f"{stem}.json"
    if not jf.exists():
        raise HTTPException(status_code=404, detail=f"JSON not found: {jf}")
    data   = json.loads(jf.read_text(encoding="utf-8"))
    shapes = data.get("shapes", [])
    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail="Shape index out of range")
    shape = shapes[idx]

    if not body.rows:
        shape.pop("row_struct", None)
    else:
        rs = shape.get("row_struct") or {"version": 1, "origin": body.origin or "manual"}
        if body.origin:
            rs["origin"] = body.origin
        rows = []
        for r in body.rows:
            row = {"n": 0, "y0": float(r["y0"]), "y1": float(r["y1"]),
                   "ocr": r.get("ocr") or "", "llm": r.get("llm") or "",
                   "human": r.get("human") or ""}
            if r.get("pdf") is not None:
                row["pdf"] = r["pdf"]
            if r.get("llm_fixed"):
                row["llm_fixed"] = True
            if r.get("authority"):          # resolved gazetteer entity (per row)
                row["authority"] = r["authority"]
            if r.get("blank"):              # structural blank (ink scan)
                row["blank"] = True
            rows.append(row)
        rows.sort(key=lambda r: r["y0"])
        for i, r in enumerate(rows):
            r["n"] = i + 1
        rs["rows"] = rows
        shape["row_struct"] = rs
        _sync_flat_from_rows(shape)

    _write_json(jf, data)
    return {"ok": True, "row_struct": shape.get("row_struct")}


@app.post("/api/page/shape/rows/convert")
def api_rows_convert(
    folder: str  = Query(...),
    stem:   str  = Query(...),
    idx:    int  = Query(...),
    force:  bool = Query(False, description="Rebuild even if row_struct exists"),
):
    """Build row_struct for a legacy annotation: the line count of the best
    text layer (Human > LLM > OCR) fixes N, then the same histogram-valley
    algorithm used by anchoring finds the band boundaries.  Layers whose line
    count matches N are distributed into the rows; mismatched layers stay
    empty in the table (their flat text is preserved)."""
    d        = _resolve_folder(folder)
    jf       = d / f"{stem}.json"
    img_path = _find_image(d, stem)
    if not jf.exists():
        raise HTTPException(status_code=404, detail="JSON not found")
    if img_path is None:
        raise HTTPException(status_code=404, detail="Image not found")

    data   = json.loads(jf.read_text(encoding="utf-8"))
    shapes = data.get("shapes", [])
    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail="Shape index out of range")
    shape = shapes[idx]

    if shape.get("row_struct") and not force:
        raise HTTPException(status_code=400, detail="row_struct already exists (use force=true)")

    human = (shape.get("human_output")    or {}).get("human_corrected_text") or ""
    llm   = (shape.get("openai_output")   or {}).get("response") or ""
    ocr   = ((shape.get("tesseract_output") or {}).get("ocr_text")
             or (shape.get("easyocr_output") or {}).get("ocr_text") or "")
    best  = human or llm or ocr
    if not best.strip():
        raise HTTPException(status_code=400, detail="Shape has no text in any layer")
    n = len(_split_lines(best))

    x1, y1, x2, y2 = _shape_bbox(shape)
    shadow = _get_shadow_page(folder, stem, img_path)
    iw, ih = shadow.size
    pad    = 4
    cy1    = max(0, int(y1) - pad)
    crop   = shadow.crop((
        max(0, int(x1) - pad), cy1,
        min(iw, int(x2) + pad), min(ih, int(y2) + pad),
    ))
    bands     = _split_into_n_rows(crop, n)
    bands_abs = [(t + cy1, b + cy1) for t, b in bands]

    layers = {"human": _split_lines(human) if human.strip() else None,
              "llm":   _split_lines(llm)   if llm.strip()   else None,
              "ocr":   _split_lines(ocr)   if ocr.strip()   else None}
    rows = []
    for i, (b0, b1) in enumerate(bands_abs):
        row = {"n": i + 1, "y0": float(b0), "y1": float(b1),
               "ocr": "", "llm": "", "human": ""}
        for lay, lines in layers.items():
            if lines and len(lines) == n:
                row[lay] = lines[i]
        rows.append(row)

    shape["row_struct"] = {"version": 1, "origin": "converted", "rows": rows}
    _sync_flat_from_rows(shape)
    _write_json(jf, data)
    return {"ok": True, "rows": len(rows), "row_struct": shape["row_struct"]}


@app.post("/api/page/shape/rows/pdf-refresh")
def api_rows_pdf_refresh(
    folder: str = Query(...),
    stem:   str = Query(...),
    idx:    int = Query(...),
):
    """Re-extract the PDF text layer for one shape, clipped per internal row
    band — each row gets exactly the PDF words inside its own band, stored as
    row['pdf'] (display-only, not part of the OCR/LLM/Human layer triad)."""
    import fitz

    d  = _resolve_folder(folder)
    jf = d / f"{stem}.json"
    if not jf.exists():
        raise HTTPException(status_code=404, detail="JSON not found")
    data   = json.loads(jf.read_text(encoding="utf-8"))
    shapes = data.get("shapes", [])
    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail="Shape index out of range")
    shape = shapes[idx]
    rs    = shape.get("row_struct")
    if not rs or not rs.get("rows"):
        raise HTTPException(status_code=400, detail="Shape has no internal row structure")

    pdf_page  = data.get("pdf_page")
    pdf_scale = data.get("pdf_scale", 2.0)
    if not data.get("pdf_source") or pdf_page is None:
        raise HTTPException(status_code=400, detail="No PDF source recorded for this page")
    pdf_path = _resolve_pdf_source(d, data.get("pdf_source"))
    if pdf_path is None:
        raise HTTPException(status_code=404,
            detail=f"Source PDF not found (looked for '{Path(data['pdf_source']).name}' "
                   f"in the project's sources/ folder)")

    doc  = fitz.open(str(pdf_path))
    page = doc[int(pdf_page)]
    x1, _, x2, _ = _shape_bbox(shape)
    for r in rs["rows"]:
        rect = fitz.Rect(x1 / pdf_scale, r["y0"] / pdf_scale,
                         x2 / pdf_scale, r["y1"] / pdf_scale)
        r["pdf"] = " ".join(page.get_text("text", clip=rect).split())
    doc.close()

    _write_json(jf, data)
    return {"ok": True, "row_struct": shape["row_struct"]}


@app.delete("/api/page/shape")
def delete_shape(
    folder: str = Query(...),
    stem:   str = Query(...),
    idx:    int = Query(...),
):
    """Remove one shape from the JSON by index."""
    d  = _resolve_folder(folder)
    jf = d / f"{stem}.json"
    if not jf.exists():
        raise HTTPException(status_code=404, detail=f"JSON not found: {jf}")

    data   = json.loads(jf.read_text(encoding="utf-8"))
    shapes = data.get("shapes", [])
    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail=f"Shape index {idx} out of range")

    shapes.pop(idx)
    _write_json(jf, data)
    return {"ok": True, "remaining": len(shapes)}


# ---------------------------------------------------------------------------
# Routes — PDF text layer extraction
# ---------------------------------------------------------------------------

@app.post("/api/page/pdf-text-layer")
def api_pdf_text_layer(
    folder: str = Query(...),
    stem:   str = Query(...),
):
    """Extract text from the PDF text layer for every shape on a page.

    Requires the page JSON to have pdf_source / pdf_page / pdf_scale fields,
    which are written automatically when importing from a PDF.
    Saves pdf_text on each shape and returns the updated shapes list.
    """
    import fitz

    d   = _resolve_folder(folder)
    jf  = d / f"{stem}.json"
    if not jf.exists():
        raise HTTPException(status_code=404, detail=f"JSON not found: {jf}")

    data = json.loads(jf.read_text(encoding="utf-8"))

    pdf_page  = data.get("pdf_page")
    pdf_scale = data.get("pdf_scale", 2.0)

    if not data.get("pdf_source") or pdf_page is None:
        raise HTTPException(
            status_code=400,
            detail="No PDF source recorded for this page. "
                   "Only pages imported from a PDF with the current version "
                   "of the app have this information."
        )

    pdf_path = _resolve_pdf_source(d, data.get("pdf_source"))
    if pdf_path is None:
        raise HTTPException(
            status_code=404,
            detail=f"Source PDF '{Path(data['pdf_source']).name}' not found in the "
                   "project's sources/ folder. Re-import the PDF or place it there."
        )

    doc  = fitz.open(str(pdf_path))
    page = doc[int(pdf_page)]

    shapes  = data.get("shapes", [])
    updated = 0

    for shape in shapes:
        pts = shape.get("points", [])
        if len(pts) < 2:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        # Convert image pixel coords → PDF point coords
        x0, y0 = min(xs) / pdf_scale, min(ys) / pdf_scale
        x1, y1 = max(xs) / pdf_scale, max(ys) / pdf_scale
        rect = fitz.Rect(x0, y0, x1, y1)
        text = page.get_text("text", clip=rect).strip()
        shape["pdf_text"] = text
        updated += 1

    doc.close()

    _write_json(jf, data)
    return {"ok": True, "updated": updated, "shapes": shapes}


# ---------------------------------------------------------------------------
# Routes — cell image crop
# ---------------------------------------------------------------------------

@app.get("/api/cell")
def get_cell(
    folder: str  = Query(...),
    stem:   str  = Query(...),
    idx:    int  = Query(...),
    pad:    int  = Query(4, description="Padding in pixels"),
    shadow: bool = Query(False, description="Return shadow (line-erased) version"),
    y0:     Optional[float] = Query(None, description="Crop only this y-band (abs page px) — for one internal row"),
    y1:     Optional[float] = Query(None, description="Band bottom (abs page px)"),
):
    """Return a cropped image of a single cell (for the right panel zoom).
    With y0/y1, crops just that vertical band — a single internal row."""
    from PIL import Image
    import io
    from fastapi.responses import StreamingResponse

    d   = _resolve_folder(folder)
    jf  = d / f"{stem}.json"
    img_path = _find_image(d, stem)

    if not jf.exists():
        raise HTTPException(status_code=404, detail="JSON not found")
    if img_path is None:
        raise HTTPException(status_code=404, detail="Image not found")

    data   = json.loads(jf.read_text(encoding="utf-8"))
    shapes = data.get("shapes", [])
    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail="Shape index out of range")

    pts = shapes[idx]["points"]
    xs  = [p[0] for p in pts]
    ys  = [p[1] for p in pts]
    x1, y1b, x2, y2 = min(xs), min(ys), max(xs), max(ys)
    top = y0 if y0 is not None else y1b
    bot = y1 if y1 is not None else y2

    img  = _get_shadow_page(folder, stem, img_path) if shadow else Image.open(str(img_path))
    w, h = img.size
    crop = img.crop((
        max(0, int(x1) - pad),
        max(0, int(top) - pad),
        min(w, int(x2) + pad),
        min(h, int(bot) + pad),
    ))

    buf = io.BytesIO()
    crop.save(buf, format="JPEG", quality=90)
    buf.seek(0)
    return StreamingResponse(buf, media_type="image/jpeg")


# What a cell crop's edges leave in Tesseract's reading: the grid lines as
# bars and brackets, specks as quotes and dots, at the start or end of a line.
_OCR_EDGE_LEAD  = re.compile(r"""^[\s|\[\]{}()<>!'"´`‘’“”.,:;_\-—–~*^°]+""")
_OCR_EDGE_TRAIL = re.compile(r"""[\s|\[\]{}()<>!'"´`‘’“”,:;_\-—–~*^°]+$""")   # a trailing "." stays: "Jós."


_OCR_PAD = 12   # px around a cell for OCR: the box edge cuts ascenders, and a cut first line is a lost line


def _ocr_strip_edges(line: str) -> str:
    """Drop grid-line debris from both ends of an OCR line ("| Masszaner
    Gyula |" → "Masszaner Gyula"; "[TT" → ""); a line with no letter or
    digit left is dropped by the caller."""
    t = _OCR_EDGE_TRAIL.sub("", _OCR_EDGE_LEAD.sub("", line or ""))
    return t if re.search(r"[\w]", t) else ""


def _tess_group_lines(tess: dict) -> tuple:
    """Group confident Tesseract words by (block, paragraph, line), sorted by
    visual top coordinate (block_num order ≠ top-to-bottom order). Returns
    (ocr_text, mean_conf). Shared by the single-cell endpoint and batch OCR."""
    from collections import defaultdict
    line_words: dict = defaultdict(list)
    line_top:   dict = defaultdict(lambda: float("inf"))
    conf_values: list = []
    for txt, conf, blk, par, ln, top in zip(
        tess["text"], tess["conf"],
        tess["block_num"], tess["par_num"], tess["line_num"],
        tess["top"],
    ):
        c = int(conf)
        if txt.strip() and c > 0:
            key = (blk, par, ln)
            line_words[key].append(txt)
            line_top[key] = min(line_top[key], int(top))
            conf_values.append(c)
    sorted_keys = sorted(line_words.keys(), key=lambda k: line_top[k])
    lines = [l for l in (_ocr_strip_edges(" ".join(line_words[k])) for k in sorted_keys) if l]
    if len(lines) > 1:                       # a one-character line beside real lines is grid debris
        lines = [l for l in lines if len(l.strip()) > 1] or lines
    ocr_text  = "\n".join(lines).strip()
    mean_conf = round(sum(conf_values) / len(conf_values), 1) if conf_values else 0.0
    return ocr_text, mean_conf


@app.post("/api/page/shape/ocr")
def api_ocr_cell(
    folder: str = Query(...),
    stem:   str = Query(...),
    idx:    int = Query(...),
    lang:   str = Query("hun", description="Tesseract language code"),
):
    """Run Tesseract OCR on a single cell and store the result in the page JSON."""
    import pytesseract
    from PIL import Image
    # Ensure Tesseract binary is found on Windows even if not on PATH
    import shutil
    if not shutil.which("tesseract"):
        pytesseract.pytesseract.tesseract_cmd = r"C:\Program Files\Tesseract-OCR\tesseract.exe"

    d        = _resolve_folder(folder)
    jf       = d / f"{stem}.json"
    img_path = _find_image(d, stem)

    if not jf.exists():
        raise HTTPException(status_code=404, detail="JSON not found")
    if img_path is None:
        raise HTTPException(status_code=404, detail="Image not found")

    data   = json.loads(jf.read_text(encoding="utf-8"))
    shapes = data.get("shapes", [])
    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail="Shape index out of range")

    pts = shapes[idx]["points"]
    xs  = [p[0] for p in pts]
    ys  = [p[1] for p in pts]
    x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)

    shadow     = _get_shadow_page(folder, stem, img_path)
    sw, sh     = shadow.size
    pad        = _OCR_PAD
    crop_grey  = shadow.crop((
        max(0, int(x1) - pad), max(0, int(y1) - pad),
        min(sw, int(x2) + pad), min(sh, int(y2) + pad),
    )).convert("L")

    tess = pytesseract.image_to_data(
        crop_grey, lang=lang,
        config="--psm 4",          # single column, preserves line breaks
        output_type=pytesseract.Output.DICT,
    )

    ocr_text, mean_conf = _tess_group_lines(tess)

    shapes[idx]["tesseract_output"] = {
        "ocr_text":  ocr_text,
        "mean_conf": mean_conf,
        "lang":      lang,
    }
    _distribute_flat_to_rows(shapes[idx], "ocr", ocr_text)
    _write_json(jf, data)

    return {"ocr_text": ocr_text, "mean_conf": mean_conf}


# ---------------------------------------------------------------------------
# Shadow page cache — long table-line removal for cleaner OCR input
# ---------------------------------------------------------------------------
# OCR settings — tunable preprocessing parameters, persisted to disk
# ---------------------------------------------------------------------------
_OCR_SETTINGS_PATH = Path(__file__).parent / "ocr_settings.json"

_OCR_SETTINGS_DEFAULTS: dict = {
    "line_removal_fraction":  0.22,
    "v_line_fraction":        0.0,   # vertical line min-length override (0 = use line_removal_fraction)
    "use_adaptive_threshold": True,
    "adaptive_block_size":    15,
    "adaptive_c":             10,
    "morph_open_kernel":      2,
    # Line detection tuning
    "line_close_kernel":      0,     # horizontal close before detection (bridges dashes, 0=off)
    "line_dilate_thickness":  3,     # dilation after detection to cover line thickness
    # Post-line-removal output processing
    "blur_sigma":             0,     # Gaussian blur σ applied to output (0 = off)
    "output_binarize":        False, # binarize the final output image
    "output_open_kernel":     0,     # morphological opening on output (0 = off)
}


def _load_ocr_settings() -> dict:
    if _OCR_SETTINGS_PATH.exists():
        try:
            return {**_OCR_SETTINGS_DEFAULTS,
                    **json.loads(_OCR_SETTINGS_PATH.read_text(encoding="utf-8"))}
        except Exception:
            pass
    return dict(_OCR_SETTINGS_DEFAULTS)


_ocr_settings: dict = _load_ocr_settings()


class OcrSettingsBody(BaseModel):
    line_removal_fraction:  Optional[float] = None
    use_adaptive_threshold: Optional[bool]  = None
    adaptive_block_size:    Optional[int]   = None
    adaptive_c:             Optional[int]   = None
    morph_open_kernel:      Optional[int]   = None
    v_line_fraction:        Optional[float] = None
    line_close_kernel:      Optional[int]   = None
    line_dilate_thickness:  Optional[int]   = None
    blur_sigma:             Optional[int]   = None
    output_binarize:        Optional[bool]  = None
    output_open_kernel:     Optional[int]   = None


@app.get("/api/ocr-settings")
def api_get_ocr_settings():
    return _ocr_settings


@app.post("/api/ocr-settings")
def api_set_ocr_settings(body: OcrSettingsBody, save: bool = Query(False)):
    global _ocr_settings
    if body.line_removal_fraction is not None:
        _ocr_settings["line_removal_fraction"] = max(0.01, min(0.9, body.line_removal_fraction))
    if body.use_adaptive_threshold is not None:
        _ocr_settings["use_adaptive_threshold"] = body.use_adaptive_threshold
    if body.adaptive_block_size is not None:
        bs = max(3, body.adaptive_block_size)
        if bs % 2 == 0: bs += 1
        _ocr_settings["adaptive_block_size"] = bs
    if body.adaptive_c is not None:
        _ocr_settings["adaptive_c"] = max(0, min(50, body.adaptive_c))
    if body.morph_open_kernel is not None:
        _ocr_settings["morph_open_kernel"] = max(0, min(10, body.morph_open_kernel))
    if body.v_line_fraction is not None:
        _ocr_settings["v_line_fraction"] = max(0.0, min(0.9, body.v_line_fraction))
    if body.line_close_kernel is not None:
        _ocr_settings["line_close_kernel"] = max(0, min(30, body.line_close_kernel))
    if body.line_dilate_thickness is not None:
        _ocr_settings["line_dilate_thickness"] = max(1, min(15, body.line_dilate_thickness))
    if body.blur_sigma is not None:
        _ocr_settings["blur_sigma"] = max(0, min(10, body.blur_sigma))
    if body.output_binarize is not None:
        _ocr_settings["output_binarize"] = body.output_binarize
    if body.output_open_kernel is not None:
        _ocr_settings["output_open_kernel"] = max(0, min(10, body.output_open_kernel))
    _shadow_page_cache.clear()
    if save:
        _OCR_SETTINGS_PATH.write_text(
            json.dumps(_ocr_settings, indent=2), encoding="utf-8"
        )
    return _ocr_settings


# ---------------------------------------------------------------------------
# Shadow page cache — table line removal for cleaner OCR input
# ---------------------------------------------------------------------------
_shadow_page_cache: dict = {}


def _build_shadow_page(pil_image, settings: dict):
    """
    Line removal only — the original grayscale is preserved intact.

    Binarisation (adaptive threshold or Otsu) is used solely to make line
    detection reliable.  After the line mask is found, we revert to the
    original grayscale and paint only the detected line pixels white.
    EasyOCR therefore sees the natural scan, minus the table rules.
    """
    import cv2
    import numpy as np
    from PIL import Image as _PIL

    img = np.array(pil_image.convert("L"))   # original grayscale — final output base
    h, w = img.shape

    # ── Step 1: binarise for line detection only ──────────────────────────────
    if settings.get("use_adaptive_threshold", True):
        block = settings.get("adaptive_block_size", 15)
        if block % 2 == 0:
            block += 1
        binary = cv2.adaptiveThreshold(
            img, 255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY,
            block, settings.get("adaptive_c", 10),
        )
        k_sz = settings.get("morph_open_kernel", 0)
        if k_sz > 0:
            _k     = cv2.getStructuringElement(cv2.MORPH_RECT, (k_sz, k_sz))
            binary = cv2.morphologyEx(binary, cv2.MORPH_OPEN, _k)
        morph_in = cv2.bitwise_not(binary)   # text/lines = 255, bg = 0
    else:
        # Otsu for line detection only
        _, morph_in = cv2.threshold(img, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)

    # ── Step 2: detect long lines in the binarised image ─────────────────────
    frac   = settings.get("line_removal_fraction", 0.22)
    v_frac = settings.get("v_line_fraction", 0.0) or frac  # 0 means "use same as horizontal"

    # Optional: close gaps in dashed/dotted lines before detection
    close_k = settings.get("line_close_kernel", 0)
    detect_in = morph_in
    if close_k > 0:
        hc = cv2.getStructuringElement(cv2.MORPH_RECT, (close_k, 1))
        vc = cv2.getStructuringElement(cv2.MORPH_RECT, (1, close_k))
        detect_in = cv2.morphologyEx(detect_in, cv2.MORPH_CLOSE, hc)
        detect_in = cv2.morphologyEx(detect_in, cv2.MORPH_CLOSE, vc)

    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (max(1, int(w * frac)),  1))
    v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(1, int(h * v_frac))))

    dilate_t = settings.get("line_dilate_thickness", 3)
    mask = cv2.dilate(
        cv2.bitwise_or(
            cv2.morphologyEx(detect_in, cv2.MORPH_OPEN, h_kernel),
            cv2.morphologyEx(detect_in, cv2.MORPH_OPEN, v_kernel),
        ),
        np.ones((dilate_t, dilate_t), np.uint8),
    )

    # ── Step 3: revert to original grayscale, paint line pixels white ─────────
    result = img.copy()
    result[mask > 0] = 255

    # ── Step 4 (optional): Gaussian blur to smooth noise ─────────────────────
    blur_sigma = settings.get("blur_sigma", 0)
    if blur_sigma > 0:
        result = cv2.GaussianBlur(result, (0, 0), blur_sigma)

    # ── Step 5 (optional): binarize the output image ──────────────────────────
    if settings.get("output_binarize", False):
        block = settings.get("adaptive_block_size", 15)
        if block % 2 == 0:
            block += 1
        result = cv2.adaptiveThreshold(
            result, 255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY,
            block, settings.get("adaptive_c", 10),
        )

    # ── Step 6 (optional): morphological opening on output (speckle removal) ─
    out_open = settings.get("output_open_kernel", 0)
    if out_open > 0:
        _k = cv2.getStructuringElement(cv2.MORPH_RECT, (out_open, out_open))
        result = cv2.morphologyEx(result, cv2.MORPH_OPEN, _k)

    return _PIL.fromarray(result).convert("RGB")


def _get_shadow_page(folder: str, stem: str, img_path):
    """Return (and cache) the fully-preprocessed shadow page.
    Cache key includes every setting that affects the output."""
    from PIL import Image as _PIL
    s   = _ocr_settings
    key = (
        folder, stem,
        s["line_removal_fraction"],
        s.get("v_line_fraction", 0.0),
        s["use_adaptive_threshold"],
        s["adaptive_block_size"],
        s["adaptive_c"],
        s["morph_open_kernel"],
        s.get("line_close_kernel", 0),
        s.get("line_dilate_thickness", 3),
        s.get("blur_sigma", 0),
        s.get("output_binarize", False),
        s.get("output_open_kernel", 0),
    )
    if key not in _shadow_page_cache:
        if len(_shadow_page_cache) >= 10:
            _shadow_page_cache.clear()
        full = _PIL.open(str(img_path)).convert("RGB")
        _shadow_page_cache[key] = _build_shadow_page(full, dict(s))
    return _shadow_page_cache[key]


@app.get("/api/shadow-preview")
def api_shadow_preview(folder: str = Query(...), stem: str = Query(...)):
    """Return the fully preprocessed shadow page as JPEG (OCR view preview)."""
    import io as _io

    d        = _resolve_folder(folder)
    img_path = _find_image(d, stem)
    if img_path is None:
        raise HTTPException(status_code=404, detail="Image not found")

    shadow = _get_shadow_page(folder, stem, img_path)

    buf = _io.BytesIO()
    shadow.save(buf, format="JPEG", quality=85)
    buf.seek(0)
    return StreamingResponse(buf, media_type="image/jpeg",
                             headers={"Cache-Control": "no-cache, no-store"})


# ---------------------------------------------------------------------------
# EasyOCR — cached reader (initialisation takes a few seconds the first time)
# ---------------------------------------------------------------------------
_easyocr_reader = None

def _get_easyocr_reader(langs: list[str]):
    global _easyocr_reader
    import easyocr, io, sys
    key = tuple(sorted(langs))
    if _easyocr_reader is None or _easyocr_reader[0] != key:
        # Suppress stdout/stderr during init to avoid cp1250 UnicodeEncodeError
        # from EasyOCR's progress-bar block characters on Windows
        old_out, old_err = sys.stdout, sys.stderr
        sys.stdout = sys.stderr = io.StringIO()
        try:
            reader = easyocr.Reader(langs, gpu=True)
        finally:
            sys.stdout, sys.stderr = old_out, old_err
        _easyocr_reader = (key, reader)
    return _easyocr_reader[1]


@app.post("/api/page/shape/ocr/easyocr")
def api_ocr_easyocr(
    folder: str = Query(...),
    stem:   str = Query(...),
    idx:    int = Query(...),
    langs:  str = Query("en,hu", description="Comma-separated EasyOCR language codes"),
):
    """Run EasyOCR on a single cell and store the result in the page JSON."""
    import numpy as np
    from PIL import Image as PILImage

    d        = _resolve_folder(folder)
    jf       = d / f"{stem}.json"
    img_path = _find_image(d, stem)

    if not jf.exists():
        raise HTTPException(status_code=404, detail="JSON not found")
    if img_path is None:
        raise HTTPException(status_code=404, detail="Image not found")

    data_doc = json.loads(jf.read_text(encoding="utf-8"))
    shapes   = data_doc.get("shapes", [])
    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail="Shape index out of range")

    pts = shapes[idx]["points"]
    xs  = [p[0] for p in pts]; ys = [p[1] for p in pts]
    x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)

    shadow = _get_shadow_page(folder, stem, img_path)
    iw, ih = shadow.size
    pad    = 4
    crop   = shadow.crop((
        max(0, int(x1) - pad), max(0, int(y1) - pad),
        min(iw, int(x2) + pad), min(ih, int(y2) + pad),
    )).convert("RGB")

    lang_list = [l.strip() for l in langs.split(",") if l.strip()]
    reader    = _get_easyocr_reader(lang_list)

    results = reader.readtext(
        np.array(crop),
        allowlist="0123456789-",
        min_size=6,          # catch single-digit cells (default 20 misses them)
        text_threshold=0.5,  # slightly more permissive for sparse content
        low_text=0.3,
    )
    # results: [([[x1,y1],[x2,y2],[x3,y3],[x4,y4]], text, confidence), ...]
    # Sort top-to-bottom by the minimum y of each bounding box
    results.sort(key=lambda r: min(pt[1] for pt in r[0]))

    lines      = [text for _, text, _ in results]
    confs      = [conf for _, _, conf in results]
    ocr_text   = "\n".join(lines).strip()
    mean_conf  = round(sum(confs) / len(confs) * 100, 1) if confs else 0.0

    shapes[idx]["tesseract_output"] = {
        "ocr_text":  ocr_text,
        "mean_conf": mean_conf,
        "engine":    "easyocr",
        "langs":     lang_list,
    }
    _distribute_flat_to_rows(shapes[idx], "ocr", ocr_text)
    _write_json(jf, data_doc)

    return {"ocr_text": ocr_text, "mean_conf": mean_conf}


@app.post("/api/page/shape/ocr/linebyline")
async def api_ocr_linebyline(
    folder:      str = Query(...),
    stem:        str = Query(...),
    idx:         int = Query(...),
    cell_height: int = Query(26),
    lang:        str = Query("hun"),
    rows_source: str = Query("auto", description="existing (fail if none) | detect | auto"),
):
    """
    Row-by-row Tesseract OCR with digit/dash whitelist.
    Uses the same row-detection and SSE streaming as the LLM line-by-line endpoint.
    Each row is read with --psm 7 and tessedit_char_whitelist=0123456789-
    Results are saved to shape['tesseract_output'] and streamed as SSE.
    """
    import asyncio, concurrent.futures, shutil
    import json as _json
    import pytesseract
    from PIL import Image as PILImage, ImageOps

    if not shutil.which("tesseract"):
        pytesseract.pytesseract.tesseract_cmd = r"C:\Program Files\Tesseract-OCR\tesseract.exe"

    d        = _resolve_folder(folder)
    jf       = d / f"{stem}.json"
    img_path = _find_image(d, stem)

    if not jf.exists():
        raise HTTPException(status_code=404, detail="JSON not found")
    if img_path is None:
        raise HTTPException(status_code=404, detail="Image not found")

    data_doc = json.loads(jf.read_text(encoding="utf-8"))
    shapes   = data_doc.get("shapes", [])
    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail="Shape index out of range")

    shape = shapes[idx]
    pts   = shape["points"]
    xs    = [p[0] for p in pts]; ys = [p[1] for p in pts]
    x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)

    shadow   = _get_shadow_page(folder, stem, img_path)
    iw, ih   = shadow.size
    pad      = 4
    crop     = shadow.crop((
        max(0, int(x1) - pad), max(0, int(y1) - pad),
        min(iw, int(x2) + pad), min(ih, int(y2) + pad),
    ))

    crop_top = max(0, int(y1) - pad)
    rows = _rows_for_source(shape, crop, crop_top, cell_height, rows_source)

    tess_config = "--psm 7 -c tessedit_char_whitelist=0123456789-"

    def gen():
        yield _json.dumps({"type": "lines_detected", "count": len(rows),
                           "lines": [list(r) for r in rows]})

        line_texts: list[str] = []
        conf_values: list[float] = []

        for i, (top, bottom) in enumerate(rows):
            row_pad = max(4, cell_height // 6)
            rt = max(0, top - row_pad)
            rb = min(crop.height, bottom + row_pad)
            row_img = crop.crop((0, rt, crop.width, rb))

            # Upscale small rows
            if row_img.height < 48:
                scale   = 48 / row_img.height
                row_img = row_img.resize(
                    (int(row_img.width * scale), 48), PILImage.LANCZOS
                )

            grey = ImageOps.autocontrast(row_img.convert("L"))

            try:
                tess = pytesseract.image_to_data(
                    grey, lang=lang, config=tess_config,
                    output_type=pytesseract.Output.DICT,
                )
                words = [
                    (txt, int(conf))
                    for txt, conf in zip(tess["text"], tess["conf"])
                    if txt.strip() and int(conf) > 0
                ]
                text = " ".join(t for t, _ in words).strip() or "-"
                conf = round(sum(c for _, c in words) / len(words), 1) if words else 0.0
            except Exception as exc:
                text = f"[err: {exc}]"
                conf = 0.0

            line_texts.append(text)
            conf_values.append(conf)
            yield _json.dumps({"type": "row_result", "row": i, "text": text,
                               "top": top, "bottom": bottom})

        combined  = "\n".join(line_texts)
        mean_conf = round(sum(conf_values) / len(conf_values), 1) if conf_values else 0.0

        _apply_layer_rows(shape, [(t + crop_top, b + crop_top) for t, b in rows],
                          "ocr", line_texts, "linebyline")
        shape["tesseract_output"] = {
            "ocr_text":  combined,
            "mean_conf": mean_conf,
            "lang":      lang,
            "mode":      "linebyline",
        }
        _write_json(jf, data_doc)

        yield _json.dumps({"type": "done", "ocr_text": combined, "mean_conf": mean_conf})

    async def event_gen():
        loop = asyncio.get_event_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            it = iter(gen())
            while True:
                item = await loop.run_in_executor(pool, _safe_next, it)
                if item is _SSE_DONE:
                    break
                yield f"data: {item}\n\n"

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/page/shape/ocr/easyocr/linebyline")
async def api_ocr_easyocr_linebyline(
    folder:      str = Query(...),
    stem:        str = Query(...),
    idx:         int = Query(...),
    cell_height: int = Query(26),
    langs:       str = Query("en,hu"),
    rows_source: str = Query("auto", description="existing (fail if none) | detect | auto"),
):
    """Row-by-row EasyOCR using the comb-filter row detector. Streams SSE."""
    import asyncio, concurrent.futures
    import json as _json
    import numpy as np
    from PIL import Image as PILImage, ImageOps

    d        = _resolve_folder(folder)
    jf       = d / f"{stem}.json"
    img_path = _find_image(d, stem)

    if not jf.exists():
        raise HTTPException(status_code=404, detail="JSON not found")
    if img_path is None:
        raise HTTPException(status_code=404, detail="Image not found")

    data_doc = json.loads(jf.read_text(encoding="utf-8"))
    shapes   = data_doc.get("shapes", [])
    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail="Shape index out of range")

    shape = shapes[idx]
    pts   = shape["points"]
    xs    = [p[0] for p in pts]; ys = [p[1] for p in pts]
    x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)

    shadow   = _get_shadow_page(folder, stem, img_path)
    iw, ih   = shadow.size
    pad      = 4
    crop     = shadow.crop((
        max(0, int(x1) - pad), max(0, int(y1) - pad),
        min(iw, int(x2) + pad), min(ih, int(y2) + pad),
    ))

    crop_top  = max(0, int(y1) - pad)
    rows      = _rows_for_source(shape, crop, crop_top, cell_height, rows_source)
    lang_list = [l.strip() for l in langs.split(",") if l.strip()]
    reader    = _get_easyocr_reader(lang_list)

    # crop is already fully preprocessed (threshold + line removal) by _get_shadow_page
    crop_bin = crop.convert("L")

    def gen():
        yield _json.dumps({"type": "lines_detected", "count": len(rows),
                           "lines": [list(r) for r in rows]})

        line_texts:  list[str]   = []
        conf_values: list[float] = []

        for i, (top, bottom) in enumerate(rows):
            row_pad = max(4, cell_height // 6)
            # Clamp padding to the midpoint between adjacent rows so we never
            # bleed content from the row above or below into this slice
            prev_bottom = rows[i - 1][1] if i > 0 else 0
            next_top    = rows[i + 1][0] if i < len(rows) - 1 else crop_bin.height
            rt = max(top    - row_pad, (prev_bottom + top)    // 2)
            rb = min(bottom + row_pad, (bottom      + next_top) // 2)
            rt = max(0, rt)
            rb = min(crop_bin.height, rb)
            row_img = crop_bin.crop((0, rt, crop_bin.width, rb))

            # Upscale with LANCZOS — soft edges match EasyOCR's training distribution
            # better than blocky NEAREST, which can make digit strokes look like
            # separate characters to the CRAFT detector
            target_h = 128
            scale    = target_h / row_img.height
            row_img  = row_img.resize(
                (int(row_img.width * scale), target_h), PILImage.LANCZOS
            ).convert("RGB")

            # Encode preprocessed image for the frontend preview panel
            import io as _io2, base64 as _b64
            _buf = _io2.BytesIO()
            row_img.save(_buf, format="PNG")
            img_b64 = _b64.b64encode(_buf.getvalue()).decode("ascii")

            try:
                results = reader.readtext(
                    np.array(row_img),
                    allowlist="0123456789-",
                    min_size=4,
                    text_threshold=0.4,
                    low_text=0.3,
                )
                results.sort(key=lambda r: min(pt[1] for pt in r[0]))
                texts = [t for _, t, _ in results]
                confs = [c for _, _, c in results]
                text  = " ".join(texts).strip()
                conf  = round(sum(confs) / len(confs) * 100, 1) if confs else 0.0
            except Exception as exc:
                text = ""
                conf = 0.0

            text = text or "-"

            line_texts.append(text)
            conf_values.append(conf)
            yield _json.dumps({"type": "row_result", "row": i, "text": text,
                               "img_b64": img_b64,
                               "top": top, "bottom": bottom})

        combined  = "\n".join(line_texts)
        mean_conf = round(sum(conf_values) / len(conf_values), 1) if conf_values else 0.0

        _apply_layer_rows(shape, [(t + crop_top, b + crop_top) for t, b in rows],
                          "ocr", line_texts, "linebyline")
        shape["tesseract_output"] = {
            "ocr_text":  combined,
            "mean_conf": mean_conf,
            "engine":    "easyocr",
            "mode":      "linebyline",
        }
        _write_json(jf, data_doc)

        yield _json.dumps({"type": "done", "ocr_text": combined, "mean_conf": mean_conf})

    async def event_gen():
        loop = asyncio.get_event_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            it = iter(gen())
            while True:
                item = await loop.run_in_executor(pool, _safe_next, it)
                if item is _SSE_DONE:
                    break
                yield f"data: {item}\n\n"

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# EasyOCR — anchored (forced-N-row split guided by reference column)
# ---------------------------------------------------------------------------

def _split_into_n_rows(crop_image, n_rows: int) -> list[tuple[int, int]]:
    """
    Cut crop_image into exactly n_rows bands using histogram valley search.
    For each expected cut position (i * h // n_rows) we search a small window
    for the brightest (whitest = least ink = inter-row gap) pixel row and use
    that as the actual cut.  Returns a list of n_rows (top, bottom) tuples.
    """
    import numpy as np
    gray = np.array(crop_image.convert("L"))
    h = gray.shape[0]
    if n_rows <= 1 or h == 0:
        return [(0, h)]
    hist    = gray.mean(axis=1)          # per-row brightness (higher = whiter)
    window  = max(3, h // (n_rows * 3)) # search ±window around each nominal cut
    cuts    = [0]
    for i in range(1, n_rows):
        center = i * h // n_rows
        lo     = max(0, center - window)
        hi     = min(h - 1, center + window)
        best_y = lo + int(np.argmax(hist[lo : hi + 1]))
        cuts.append(best_y)
    cuts.append(h)
    return [(cuts[i], cuts[i + 1]) for i in range(n_rows)]


@app.post("/api/page/shape/ocr/easyocr/anchored")
async def api_ocr_easyocr_anchored(
    folder:  str = Query(...),
    stem:    str = Query(...),
    idx:     int = Query(...),
    n_rows:  int = Query(...),
    langs:   str = Query("en,hu"),
    ref_idx: int = Query(-1, description="Project this shape's row_struct bands instead of the histogram split"),
):
    """
    EasyOCR with a forced n_rows split derived from a reference column.
    Streams SSE in the same format as /easyocr/linebyline.
    """
    import asyncio, concurrent.futures
    import json as _json
    import numpy as np
    from PIL import Image as PILImage

    d        = _resolve_folder(folder)
    jf       = d / f"{stem}.json"
    img_path = _find_image(d, stem)

    if not jf.exists():
        raise HTTPException(status_code=404, detail="JSON not found")
    if img_path is None:
        raise HTTPException(status_code=404, detail="Image not found")

    data_doc = json.loads(jf.read_text(encoding="utf-8"))
    shapes   = data_doc.get("shapes", [])
    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail="Shape index out of range")

    shape = shapes[idx]
    pts   = shape["points"]
    xs    = [p[0] for p in pts]; ys = [p[1] for p in pts]
    x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)

    shadow  = _get_shadow_page(folder, stem, img_path)
    iw, ih  = shadow.size
    pad     = 4
    crop    = shadow.crop((
        max(0, int(x1) - pad), max(0, int(y1) - pad),
        min(iw, int(x2) + pad), min(ih, int(y2) + pad),
    ))

    crop_top = max(0, int(y1) - pad)
    # Anchor at row structure: project the reference shape's bands directly
    projected = (_project_ref_bands(shapes[ref_idx], crop_top, crop.height, y1, y2)
                 if 0 <= ref_idx < len(shapes) else None)
    existing  = _existing_row_bands_rel(shape, crop_top, crop.height)
    # Anchoring is an explicit structural directive: keep the existing
    # structure only when its row count already matches the anchor
    rows      = projected or (existing if (existing and len(existing) == n_rows)
                              else _split_into_n_rows(crop, n_rows))
    lang_list = [l.strip() for l in langs.split(",") if l.strip()]
    reader    = _get_easyocr_reader(lang_list)
    crop_bin  = crop.convert("L")

    def gen():
        yield _json.dumps({"type": "lines_detected", "count": len(rows),
                           "lines": [list(r) for r in rows]})

        line_texts:  list[str]   = []
        conf_values: list[float] = []

        for i, (top, bottom) in enumerate(rows):
            # Small symmetric padding, clamped by neighbours
            row_pad     = max(2, (bottom - top) // 6)
            prev_bottom = rows[i - 1][1] if i > 0 else 0
            next_top    = rows[i + 1][0] if i < len(rows) - 1 else crop_bin.height
            rt = max(top    - row_pad, (prev_bottom + top)    // 2)
            rb = min(bottom + row_pad, (bottom      + next_top) // 2)
            rt = max(0, rt);  rb = min(crop_bin.height, rb)
            row_img = crop_bin.crop((0, rt, crop_bin.width, rb))

            target_h = 128
            scale    = target_h / max(1, row_img.height)
            row_img  = row_img.resize(
                (max(1, int(row_img.width * scale)), target_h), PILImage.LANCZOS
            ).convert("RGB")

            import io as _io2, base64 as _b64
            _buf = _io2.BytesIO()
            row_img.save(_buf, format="PNG")
            img_b64 = _b64.b64encode(_buf.getvalue()).decode("ascii")

            try:
                results = reader.readtext(
                    np.array(row_img),
                    allowlist="0123456789-",
                    min_size=4,
                    text_threshold=0.4,
                    low_text=0.3,
                )
                results.sort(key=lambda r: min(pt[1] for pt in r[0]))
                texts = [t for _, t, _ in results]
                confs = [c for _, _, c in results]
                text  = " ".join(texts).strip()
                conf  = round(sum(confs) / len(confs) * 100, 1) if confs else 0.0
            except Exception:
                text, conf = "", 0.0

            text = text or "-"
            line_texts.append(text)
            conf_values.append(conf)
            yield _json.dumps({"type": "row_result", "row": i, "text": text,
                               "img_b64": img_b64, "top": top, "bottom": bottom})

        combined  = "\n".join(line_texts)
        mean_conf = round(sum(conf_values) / len(conf_values), 1) if conf_values else 0.0
        _apply_layer_rows(shape, [(t + crop_top, b + crop_top) for t, b in rows],
                          "ocr", line_texts, "anchored",
                          force_boxes=projected is not None)
        shape["tesseract_output"] = {
            "ocr_text": combined, "mean_conf": mean_conf,
            "engine": "easyocr", "mode": "anchored",
        }
        _write_json(jf, data_doc)
        yield _json.dumps({"type": "done", "ocr_text": combined, "mean_conf": mean_conf})

    async def event_gen():
        loop = asyncio.get_event_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            it = iter(gen())
            while True:
                item = await loop.run_in_executor(pool, _safe_next, it)
                if item is _SSE_DONE:
                    break
                yield f"data: {item}\n\n"

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# Routes — LLM cleaner
# ---------------------------------------------------------------------------

def _detect_text_rows(crop_image, cell_height: int = 28) -> list[tuple[int, int]]:
    """
    Comb-filter phase search + sequential gap snap.

    Pass 1 — comb filter finds the best global starting offset (phase).
    Pass 2 — each subsequent boundary is placed at prev + cell_height, then
    nudged ±snap_r pixels to the nearest local ink minimum (inter-row gap).
    Because each snap is relative to the previous boundary (not the ideal
    grid), corrections compound and any amount of cumulative drift is tracked,
    while the small snap_r prevents jumping over sparse rows (dashes/blanks).
    """
    import numpy as np

    gray       = np.array(crop_image.convert("L"))
    binary     = (gray < 180).astype(np.float32)
    projection = binary.sum(axis=1)

    roi_h = len(projection)
    if roi_h < cell_height:
        return [(0, roi_h)] if roi_h > 0 else []

    # Smooth projection — damps isolated ink blobs without washing out gaps
    k        = max(3, cell_height // 6)
    smoothed = np.convolve(projection, np.ones(k) / k, mode='same')

    cum = np.concatenate(([0.0], np.cumsum(projection)))

    def window_sum(t: int, b: int) -> float:
        t = max(0, t); b = min(roi_h, b)
        return float(cum[b] - cum[t]) if b > t else 0.0

    # Pass 1: find best phase via comb filter
    best_score, best_start = -1.0, 0
    for start in range(cell_height):
        score = 0.0; top = start
        while top + cell_height <= roi_h:
            score += window_sum(top, top + cell_height); top += cell_height
        if score > best_score:
            best_score = score; best_start = start

    # Pass 2: sequential snap — small radius, relative to previous boundary
    snap_r   = max(2, cell_height // 6)   # ~4 px at default 26 px height
    snapped  = [best_start]               # first boundary: trust comb filter

    while True:
        expected = snapped[-1] + cell_height
        if expected > roi_h:
            break
        lo  = max(0,        expected - snap_r)
        hi  = min(roi_h - 1, expected + snap_r)
        new = (lo + int(np.argmin(smoothed[lo: hi + 1]))) if lo < hi else expected
        new = max(new, snapped[-1] + 1)   # strict monotonicity
        snapped.append(new)

    # Partial last row only if ≥ 60 % of cell_height remains
    if snapped and roi_h - snapped[-1] >= cell_height * 0.6:
        snapped.append(roi_h)

    rows = [
        (snapped[i], min(snapped[i + 1], roi_h))
        for i in range(len(snapped) - 1)
        if snapped[i + 1] > snapped[i] and snapped[i] < roi_h
    ]
    return rows


class LlmRequest(BaseModel):
    prompt: str
    json_schema: Optional[dict] = None   # when set → structured-output (JSON) mode
    schema_name: Optional[str] = None    # which project schema was used (for provenance)


# Models served locally via ollama (OpenAI-compatible endpoint)
_LOCAL_MODELS: set[str] = {"qwen2.5vl:7b"}

# Azure model prefix — "azure:gpt-5-mini" routes to Azure OpenAI, strips prefix before the API call
_AZURE_PREFIX = "azure:"
# Second Azure resource ("digitization-US") — its own endpoint + key env vars.
# On Azure the bare name is the DEPLOYMENT name (e.g. "gpt-5.4-mini-batch").
_AZURE_US_PREFIX = "azure-us:"

# TK (institutional GPU server) prefix — "tk:vllm/..." routes to the OpenAI-compatible vllm endpoint
_TK_PREFIX = "tk:"
_TK_BASE_URL = "http://193.224.38.28:9000/v1"

def _bare_model(model: str) -> str:
    """Strip any routing prefix, returning the raw model name for the API call."""
    return (model.removeprefix(_AZURE_US_PREFIX)
                 .removeprefix(_AZURE_PREFIX)
                 .removeprefix(_TK_PREFIX))

# Always appended to every LLM prompt to suppress hallucinations on empty/dash cells
_EMPTY_CELL_GUARD = (
    "\nIf the cell is empty, contains only a dash, or the image shows no readable content, "
    "return exactly -."
)

def _make_llm_client(model: str):
    """Return an OpenAI-compatible client for the given model.
    Local models (ollama) → ollama server.
    azure:-prefixed models → Azure OpenAI (AZURE_OPENAI_ENDPOINT + AZURE_OPENAI_API_KEY).
    All others → OpenAI (OPENAI_API_KEY)."""
    import os
    from openai import OpenAI
    if model in _LOCAL_MODELS:
        host = os.environ.get("OLLAMA_HOST", "http://gpu.koren.work:11434")
        return OpenAI(api_key="ollama", base_url=f"{host}/v1")
    if model.startswith(_AZURE_US_PREFIX) or model.startswith(_AZURE_PREFIX):
        suffix = "_US" if model.startswith(_AZURE_US_PREFIX) else ""
        endpoint = os.environ.get(f"AZURE_OPENAI_ENDPOINT{suffix}")
        api_key  = os.environ.get(f"AZURE_OPENAI_API_KEY{suffix}")
        if not endpoint or not api_key:
            raise HTTPException(status_code=500,
                detail=f"AZURE_OPENAI_ENDPOINT{suffix} and AZURE_OPENAI_API_KEY{suffix} "
                       f"must be set for {model.split(':', 1)[0]}: models")
        # Normalize to scheme://host only — the portal's "Target URI" includes
        # a full path + api-version query (…/openai/deployments/…/chat/
        # completions?api-version=…); appending /openai/v1 to THAT yields a
        # 404. Keep just the resource host so files/batches resolve.
        from urllib.parse import urlparse
        u = urlparse(endpoint if "://" in endpoint else "https://" + endpoint)
        base = f"{u.scheme or 'https'}://{u.netloc}/openai/v1"
        return OpenAI(api_key=api_key, base_url=base + "/")
    if model.startswith(_TK_PREFIX):
        return OpenAI(api_key="none", base_url=_TK_BASE_URL)
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise HTTPException(status_code=500, detail="OPENAI_API_KEY environment variable is not set")
    return OpenAI(api_key=api_key)


def _is_reasoning_model(model: str) -> bool:
    """GPT-5 family and the o-series are reasoning models: via chat completions
    they reject `max_tokens` (need `max_completion_tokens`), reject any
    temperature other than the default 1, and burn tokens on hidden reasoning."""
    m = _bare_model(model or "").lower()
    return m.startswith(("gpt-5", "o1", "o1-", "o3", "o3-", "o4", "o4-"))


# ── LLM response cache ───────────────────────────────────────────────────────
# Answers already paid for are reused: keyed on the full request (model,
# messages incl. image bytes, token budget, temperature, response_format).
# Opt-in per call (use_cache=True) — bulk/batch endpoints use it so re-runs
# are instant and free; interactive "give me a fresh attempt" paths (rule fix,
# LLM test modal) don't.
_LLM_CACHE_PATH = Path(os.environ.get("ECONAI_LLM_CACHE")
                       or Path(__file__).parent.parent / ".llm_cache.sqlite")
_LLM_CACHE_LOCK = threading.Lock()


def _llm_cache_conn():
    import sqlite3
    conn = sqlite3.connect(str(_LLM_CACHE_PATH))
    conn.execute("CREATE TABLE IF NOT EXISTS cache ("
                 "key TEXT PRIMARY KEY, content TEXT, model TEXT,"
                 "tokens_in INT, tokens_out INT, ts TEXT)")
    return conn


def _llm_cache_key(model, messages, max_out, temperature, response_format):
    import hashlib
    blob = json.dumps([_bare_model(model), messages, max_out, temperature,
                       response_format], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _llm_cache_get(key):
    from types import SimpleNamespace
    try:
        with _LLM_CACHE_LOCK, _llm_cache_conn() as conn:
            row = conn.execute("SELECT content, tokens_in, tokens_out "
                               "FROM cache WHERE key=?", (key,)).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    return SimpleNamespace(
        cached=True,
        choices=[SimpleNamespace(message=SimpleNamespace(content=row[0]))],
        usage=SimpleNamespace(prompt_tokens=row[1] or 0,
                              completion_tokens=row[2] or 0))


def _llm_cache_put(key, model, content, tokens_in, tokens_out):
    import datetime as _dt
    try:
        with _LLM_CACHE_LOCK, _llm_cache_conn() as conn:
            conn.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?,?,?,?)",
                         (key, content, _bare_model(model), tokens_in, tokens_out,
                          _dt.datetime.utcnow().isoformat() + "Z"))
    except Exception as e:
        print(f"[llm-cache] write failed: {e}", flush=True)


def _llm_complete_raw(client, model, messages, max_out, temperature=0, response_format=None):
    model = _bare_model(model)
    rf = {"response_format": response_format} if response_format else {}
    if _is_reasoning_model(model):
        # Same reasoning-headroom logic as _llm_batch_line: JSON answers need
        # budget beyond the hidden reasoning tokens or they truncate.
        _floor = 8000 if response_format else 2000
        kwargs = dict(model=model, messages=messages,
                      max_completion_tokens=max(max_out, _floor), **rf)
        try:
            return client.chat.completions.create(reasoning_effort="low", **kwargs)
        except Exception:
            # SDK / model that doesn't accept reasoning_effort — retry without it
            return client.chat.completions.create(**kwargs)
    return client.chat.completions.create(
        model=model, messages=messages, max_tokens=max_out,
        temperature=temperature, **rf)


def _llm_complete(client, model, messages, max_out, temperature=0,
                  response_format=None, use_cache=False):
    """Model-family-aware chat completion so reasoning models work alongside
    the classic chat models with one call signature.  Reasoning models get a
    token floor (reasoning tokens count against the budget) and low effort to
    stay fast/cheap on these simple digit-transcription tasks.
    `response_format` (e.g. a json_schema spec) is passed through when given.
    With use_cache=True an identical past request is answered from the local
    cache (free, instant); the response then has .cached == True."""
    key = None
    if use_cache:
        key = _llm_cache_key(model, messages, max_out, temperature, response_format)
        hit = _llm_cache_get(key)
        if hit is not None:
            return hit
    resp = _llm_complete_raw(client, model, messages, max_out, temperature, response_format)
    if key is not None:
        content = None
        try:
            content = resp.choices[0].message.content
        except Exception:
            pass
        if content:
            u = getattr(resp, "usage", None)
            _llm_cache_put(key, model, content,
                           getattr(u, "prompt_tokens", 0) if u else 0,
                           getattr(u, "completion_tokens", 0) if u else 0)
    return resp


def _json_schema_response_format(schema: dict, name: str = "record", strict: bool = True):
    """Wrap a JSON Schema for OpenAI Structured Outputs."""
    return {"type": "json_schema",
            "json_schema": {"name": (name or "record")[:60] or "record",
                            "strict": strict, "schema": schema}}


def _llm_complete_json(client, model, messages, max_out, schema, name, use_cache=False):
    """Structured-output completion: try strict json_schema, then non-strict,
    then plain json_object (for models/schemas that reject strict mode)."""
    try:
        return _llm_complete(client, model, messages, max_out, temperature=0,
                             response_format=_json_schema_response_format(schema, name, True),
                             use_cache=use_cache)
    except Exception:
        try:
            return _llm_complete(client, model, messages, max_out, temperature=0,
                                 response_format=_json_schema_response_format(schema, name, False),
                                 use_cache=use_cache)
        except Exception:
            return _llm_complete(client, model, messages, max_out, temperature=0,
                                 response_format={"type": "json_object"},
                                 use_cache=use_cache)


# ── Merge-safe shape writes ──────────────────────────────────────────────────
# Parallel LLM runs on the SAME page each hold their own copy of the page
# JSON; writing the whole document back would clobber sibling results. This
# re-reads the file and writes only the given fields of one shape.
_SHAPE_MERGE_LOCK = threading.Lock()


def _merge_shape_fields(jf, idx: int, fields: dict) -> bool:
    with _SHAPE_MERGE_LOCK:
        try:
            data = json.loads(Path(jf).read_text(encoding="utf-8"))
        except Exception:
            return False
        shapes = data.get("shapes", [])
        if idx < 0 or idx >= len(shapes):
            return False
        shapes[idx].update(fields)
        _write_json(jf, data)
        return True


def _fold_structured(jf, idx: int, parsed: dict, schema_name, model, ts, extra=None):
    """Fold a model's JSON answer into the shape's ONE structured object
    (app/structured.py), read fresh under the merge lock so parallel runs
    and other schemas' fields are not lost. Returns the stored object, None
    when the page or shape is gone; raises FieldClash when the answer names
    a field the object already holds from elsewhere (nothing is written)."""
    from app import structured as _st
    with _SHAPE_MERGE_LOCK:
        try:
            data = json.loads(Path(jf).read_text(encoding="utf-8"))
        except Exception:
            return None
        shapes = data.get("shapes", [])
        if idx < 0 or idx >= len(shapes):
            return None
        obj = _st.fold(shapes[idx].get("structured"), parsed, schema_name, model, ts, extra)
        shapes[idx]["structured"] = obj
        _write_json(jf, data)
        return obj


def _clash_detail(rows: list, what: str = "record", lead: str = "Nothing was written: ") -> str:
    """One sentence for a refused run. rows = [{"id", "clashes": [{"field",
    "owner"}]}] (id = record id, or "stem#idx" for a box)."""
    by = {}
    for r in rows:
        for c in r["clashes"]:
            by.setdefault((c["field"], c.get("owner")), []).append(r["id"])
    parts = []
    for (field, owner), ids in by.items():
        src = f'from schema "{owner}"' if owner else "added by hand"
        shown = ", ".join(str(i) for i in ids[:8]) + ("…" if len(ids) > 8 else "")
        parts.append(f'field "{field}" is already there ({src}) in {len(ids)} {what}(s): {shown}')
    text = "; ".join(parts)
    if not lead:
        text = text[:1].upper() + text[1:]
    return (lead + text +
            ". Two schemas cannot write the same field: rename the field in one of them.")


# ---------------------------------------------------------------------------
# Overnight LLM batches (OpenAI / Azure Batch API — 50% price, ≤24h)
# A separate lane from the live batch: requests are packaged into one file,
# submitted to the provider's batch service, and applied to the pages later.
# Job manifests live per project in intermediate/llm_batch_jobs.json.
# ---------------------------------------------------------------------------

_LLM_JOBS_LOCK = threading.Lock()


def _llm_jobs_path(folder: str) -> Path:
    p = _resolve_folder(folder).parent / "intermediate"
    p.mkdir(exist_ok=True)
    return p / "llm_batch_jobs.json"


def _llm_jobs_load(folder: str) -> list:
    p = _llm_jobs_path(folder)
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8")).get("jobs", [])
    except Exception:
        return []


def _llm_jobs_save(folder: str, jobs: list):
    _write_json(_llm_jobs_path(folder), {"jobs": jobs})


def _llm_batch_supported(model: str) -> bool:
    m = (model or "").lower()
    return not (m.startswith(_TK_PREFIX) or _bare_model(model) in _LOCAL_MODELS)


def _llm_batch_line(custom_id: str, model: str, messages, max_out: int,
                    temperature: float, response_format=None) -> dict:
    """One JSONL request mirroring _llm_complete_raw's model-family handling."""
    body = {"model": _bare_model(model), "messages": messages}
    if response_format:
        body["response_format"] = response_format
    if _is_reasoning_model(model):
        # Reasoning models spend completion budget on HIDDEN reasoning before
        # writing the answer (observed: ~1500 reasoning tokens of a 2048 cap,
        # leaving ~500 for the JSON → finish_reason=length, unparseable).
        # Structured JSON answers can be thousands of tokens, so give them
        # real headroom; the cap costs nothing unless used.
        floor = 8000 if response_format else 2000
        body["max_completion_tokens"] = max(max_out, floor)
        body["reasoning_effort"] = "low"
    else:
        body["max_tokens"] = max_out
        body["temperature"] = temperature
    return {"custom_id": custom_id, "method": "POST",
            "url": "/v1/chat/completions", "body": body}


def _img_part(crop) -> dict:
    import base64, io as _io
    buf = _io.BytesIO()
    crop.save(buf, format="JPEG", quality=92)
    b64 = base64.b64encode(buf.getvalue()).decode()
    return {"type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "high"}}


class LlmBatchSubmit(BaseModel):
    targets:     List[dict]                 # [{stem, idx}]
    model:       str
    mode:        str = "image"              # image | image+ocr | ocr | linebyline
    prompt:      str
    cell_height: int = 26
    use_shadow:  bool = False
    json_schema: Optional[dict] = None
    schema_name: Optional[str] = None
    payload:     str = "image"              # per-row content: image | ocr | image+ocr
    rows_source: str = "auto"               # existing | detect | auto


# Providers cap the batch input file (Azure: 200 MB). Flush a chunk into its
# own job when it nears the limit so a big submission becomes several jobs.
# Kept WELL below the cap: Azure's file ingest intermittently 408s ("The
# operation was timeout") on ~75-100 MB uploads even over a healthy line
# (observed 2026-07-19/20); ~50 MB chunks upload in seconds and pass. More,
# smaller jobs cost nothing — each applies independently.
_BATCH_CHUNK_BYTES = int(os.environ.get("ECONAI_BATCH_CHUNK_MB", "50")) * 1024 * 1024
_BATCH_CHUNK_MAX_REQ = 20000


def _gen_batch_requests(d, folder, body, json_mode, rf, stats=None):
    """Yield (jsonl_line_dict, cell_key, meta_val_or_None) per request.
    meta_val (row bands) is attached only to the FIRST line of a linebyline
    cell; other lines carry None. Cells with broken geometry (bbox outside
    the image, or stale row bands outside the cell) are SKIPPED and counted
    in stats["bad_geometry"] — one such cell used to raise inside PIL and
    abort the whole submit."""
    from collections import defaultdict
    from PIL import Image as PILImage
    by_stem = defaultdict(list)
    for t in body.targets:
        by_stem[t["stem"]].append(int(t["idx"]))
    # a target may carry its own prompt (the declarations' per-column
    # prompts); the job's prompt is the default
    _prompt_by_key = {f"{t['stem']}|{int(t['idx'])}": t["prompt"] for t in body.targets if t.get("prompt")}
    for stem, idxs in by_stem.items():
        jf = d / f"{stem}.json"
        img_path = _find_image(d, stem)
        if not jf.exists():
            continue
        shapes = json.loads(jf.read_text(encoding="utf-8")).get("shapes", [])
        img = None
        if body.mode in ("image", "image+ocr", "linebyline") and img_path is not None:
            img = (_get_shadow_page(folder, stem, img_path).convert("RGB")
                   if body.use_shadow else PILImage.open(str(img_path)).convert("RGB"))
        for idx in idxs:
            if idx < 0 or idx >= len(shapes):
                continue
            shape = shapes[idx]
            pts = shape.get("points") or []
            if not pts:
                continue
            xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
            x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
            pad = 4
            ckey = f"{stem}|{idx}"
            cell_prompt = _prompt_by_key.get(ckey) or body.prompt

            if body.mode == "linebyline":
                if img is None:
                    continue
                cl, ct = max(0, int(x1) - pad), max(0, int(y1) - pad)
                cr, cb = min(img.width, int(x2) + pad), min(img.height, int(y2) + pad)
                if cr <= cl or cb <= ct:               # bbox outside the image
                    if stats is not None:
                        stats["bad_geometry"] += 1
                    continue
                crop_top = ct
                crop = img.crop((cl, ct, cr, cb))
                existing = _existing_row_bands_rel(shape, crop_top, crop.height)
                if body.rows_source == "existing":
                    rows = existing
                elif body.rows_source == "detect":
                    rows = _detect_text_rows(crop, body.cell_height)
                else:
                    rows = existing or _detect_text_rows(crop, body.cell_height)
                if not rows:
                    continue
                row_pad = max(4, body.cell_height // 6)
                # Stale row bands (cell resized without rescaling its rows)
                # can lie outside the crop → inverted per-row crops.
                if any(min(crop.height, b0 + row_pad) <= max(0, t0 - row_pad)
                       for t0, b0 in rows):
                    if stats is not None:
                        stats["bad_geometry"] += 1
                    continue
                row_ocr = ([(r.get("ocr") or "") for r in
                            (shape.get("row_struct") or {}).get("rows") or []]
                           if (existing and rows is existing) else [])
                mval = {"stem": stem, "idx": idx,
                        "bands": [[t0 + crop_top, b0 + crop_top] for t0, b0 in rows]}
                for i, (top, bottom) in enumerate(rows):
                    txt = cell_prompt
                    if body.payload in ("ocr", "image+ocr"):
                        txt = f"{cell_prompt}\n\nOCR text:\n{row_ocr[i] if i < len(row_ocr) else ''}"
                    content = [{"type": "text", "text": txt}]
                    if body.payload in ("image", "image+ocr"):
                        rt = max(0, top - row_pad)
                        rb = min(crop.height, bottom + row_pad)
                        row_img = crop.crop((0, rt, crop.width, rb))
                        if row_img.height < 48:
                            scale = 48 / row_img.height
                            row_img = row_img.resize((int(row_img.width * scale), 48),
                                                     PILImage.LANCZOS)
                        content.append(_img_part(row_img))
                    messages = ([{"role": "user", "content": txt}]
                                if body.payload == "ocr"
                                else [{"role": "user", "content": content}])
                    yield (_llm_batch_line(f"{stem}|{idx}|{i}", body.model, messages, 64, 0),
                           ckey, mval if i == 0 else None)
                continue

            # whole-cell modes (mirrors api_llm_cell)
            content = []
            if body.mode in ("image", "image+ocr"):
                if img is None:
                    continue
                cl, ct = max(0, int(x1) - pad), max(0, int(y1) - pad)
                cr, cb = min(img.width, int(x2) + pad), min(img.height, int(y2) + pad)
                if cr <= cl or cb <= ct:               # bbox outside the image
                    if stats is not None:
                        stats["bad_geometry"] += 1
                    continue
                crop = img.crop((cl, ct, cr, cb))
                content.append(_img_part(crop))
            prompt_text = cell_prompt
            ocr_text = (shape.get("tesseract_output") or {}).get("ocr_text", "")
            if body.mode == "image+ocr" and ocr_text:
                prompt_text = f"{cell_prompt}\n\nOCR text:\n{ocr_text}"
            elif body.mode == "ocr":
                prompt_text = f"{cell_prompt}\n\n{ocr_text}"
            content.append({"type": "text", "text": prompt_text})
            messages = ([{"role": "user", "content": prompt_text}] if body.mode == "ocr"
                        else [{"role": "user", "content": content}])
            yield (_llm_batch_line(f"{stem}|{idx}|-1", body.model, messages,
                                   2048 if json_mode else 1024,
                                   0 if json_mode else 0.2, rf),
                   ckey, None)


def _batch_submit_stream(client, provider: str, folder: str, job_base: dict, lines,
                         unit: str = "cells"):
    """Shared by the cell lane and the record lane: consume `lines` —
    (jsonl_line_dict, unit_key, meta_or_None) — chunk them under the
    provider's file cap, upload each chunk as one job, append it to the
    project's job manifest (fields from `job_base` + counts + meta), and
    yield SSE progress strings: building / uploading / chunk_done / done /
    error."""
    import datetime as _dt, time as _time
    import json as _json
    chunk, chunk_bytes, chunk_meta, chunk_units = [], 0, {}, set()
    made, req_total, unit_total = [], 0, 0

    def flush():
        nonlocal chunk, chunk_bytes, chunk_meta, chunk_units, unit_total
        if not chunk:
            return None
        jsonl = "\n".join(_json.dumps(l, ensure_ascii=False) for l in chunk)
        mb = len(jsonl.encode("utf-8")) / 1048576
        # ONE bounded attempt, loud failure. The SDK default (600 s timeout
        # × 2 silent full retries) meant a stalled Azure ingest looked like
        # "uploading…" for up to half an hour with no feedback. A healthy
        # upload of even a 200 MB chunk finishes in well under 300 s.
        up = (client.with_options(timeout=300.0, max_retries=0)
              if hasattr(client, "with_options") else client)
        _t0 = _time.time()
        try:
            fobj = up.files.create(file=("econai_batch.jsonl", jsonl.encode("utf-8")),
                                   purpose="batch")
            remote = up.batches.create(input_file_id=fobj.id,
                                       endpoint="/v1/chat/completions",
                                       completion_window="24h")
        except Exception as exc:
            raise RuntimeError(
                f"upload of {mb:.1f} MB to {provider} failed after "
                f"{_time.time() - _t0:.0f}s: {exc}") from exc
        with _LLM_JOBS_LOCK:
            jobs = _llm_jobs_load(folder)
            job = {
                "id": f"job-{len(jobs) + 1}", "remote_id": remote.id,
                "provider": provider, **job_base,
                "n_requests": len(chunk), "n_cells": len(chunk_units), "unit": unit,
                "submitted": _dt.datetime.utcnow().isoformat() + "Z",
                "status": getattr(remote, "status", "validating"),
                "meta": chunk_meta,
            }
            jobs.append(job); _llm_jobs_save(folder, jobs)
        info = {"id": job["id"], "requests": len(chunk),
                "cells": len(chunk_units), "mb": round(mb, 1)}
        made.append(info)
        unit_total += len(chunk_units)
        chunk, chunk_bytes, chunk_meta, chunk_units = [], 0, {}, set()
        return info

    try:
        for line, ukey, mval in lines:
            b = len(_json.dumps(line, ensure_ascii=False).encode("utf-8")) + 1
            if chunk and (chunk_bytes + b > _BATCH_CHUNK_BYTES
                          or len(chunk) >= _BATCH_CHUNK_MAX_REQ):
                yield _json.dumps({"type": "uploading",
                                   "mb": round(chunk_bytes / 1048576, 1),
                                   "requests": len(chunk)})
                info = flush()
                yield _json.dumps({"type": "chunk_done", **info})
            chunk.append(line); chunk_bytes += b
            chunk_units.add(ukey)
            if mval is not None:
                chunk_meta[ukey] = mval
            req_total += 1
            if req_total % 400 == 0:
                yield _json.dumps({"type": "building", "requests": req_total,
                                   "cells": unit_total + len(chunk_units),
                                   "mb": round((chunk_bytes) / 1048576, 1)})
        if chunk:
            yield _json.dumps({"type": "uploading",
                               "mb": round(chunk_bytes / 1048576, 1),
                               "requests": len(chunk)})
            info = flush()
            yield _json.dumps({"type": "chunk_done", **info})
        if not made:
            yield _json.dumps({"type": "error", "error": "No usable requests could be built"})
            return
        yield _json.dumps({"type": "done", "jobs": made, "unit": unit,
                           "requests": sum(m["requests"] for m in made),
                           "cells": sum(m["cells"] for m in made)})
    except Exception as exc:
        yield _json.dumps({"type": "error",
            "error": f"Batch submit failed: {exc}"
            + (f" — NOTE: {len(made)} chunk job(s) were already submitted "
               f"before the failure (they appear in the jobs list below); "
               f"only the remaining {unit} need resubmitting."
               if made else " — nothing was submitted, safe to try again.")})


def _sse_from_gen(gen):
    """Run a blocking generator of SSE payload strings in a worker thread."""
    import asyncio, concurrent.futures

    async def event_gen():
        loop = asyncio.get_event_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            it = iter(gen)
            while True:
                item = await loop.run_in_executor(pool, _safe_next, it)
                if item is _SSE_DONE:
                    break
                yield f"data: {item}\n\n"

    return StreamingResponse(event_gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _batch_provider(model: str) -> str:
    return ("azure-us" if model.startswith(_AZURE_US_PREFIX)
            else "azure" if model.startswith(_AZURE_PREFIX) else "openai")


@app.post("/api/llm_batch/submit")
def api_llm_batch_submit(folder: str = Query(...), body: LlmBatchSubmit = ...):
    """Build the batch request file(s) and submit them. Streams SSE progress
    (phase / requests built / running MB / per-chunk upload) and auto-splits
    into multiple provider jobs when the file nears the 200 MB limit."""
    import json as _json

    if not _llm_batch_supported(body.model):
        raise HTTPException(status_code=400,
            detail="Overnight batches need an OpenAI-hosted (or Azure) model — "
                   "TK/local models have no batch service.")
    if not body.targets:
        raise HTTPException(status_code=400, detail="No target cells")
    d = _resolve_folder(folder)
    json_mode = bool(body.json_schema)
    rf = (_json_schema_response_format(body.json_schema, body.schema_name or "record", True)
          if json_mode else None)
    client = _make_llm_client(body.model)   # fail early if unconfigured
    provider = _batch_provider(body.model)
    job_base = {"model": body.model, "mode": body.mode, "prompt": body.prompt,
                "payload": body.payload, "rows_source": body.rows_source,
                "json": json_mode, "schema_name": body.schema_name}
    build_stats = {"bad_geometry": 0}

    def gen():
        lines = _gen_batch_requests(d, folder, body, json_mode, rf, build_stats)
        for ev in _batch_submit_stream(client, provider, folder, job_base, lines, "cells"):
            if ev.startswith('{"type": "done"'):
                obj = _json.loads(ev)
                obj["skipped_bad_geometry"] = build_stats["bad_geometry"]
                ev = _json.dumps(obj)
            yield ev

    return _sse_from_gen(gen())


def _llm_job_public(j: dict) -> dict:
    return {k: v for k, v in j.items() if k not in ("meta", "prompt")}


@app.get("/api/llm_batch/jobs")
def api_llm_batch_jobs(folder: str = Query(...), refresh: bool = Query(True)):
    """List this project's overnight jobs; live statuses re-checked with the provider."""
    with _LLM_JOBS_LOCK:
        jobs = _llm_jobs_load(folder)
        changed = False
        for j in jobs:
            if not refresh:
                continue
            terminal = j.get("status") in ("completed", "failed", "cancelled",
                                           "expired", "applied")
            # failed jobs get ONE more lookup to fetch the failure reason
            if terminal and not (j.get("status") == "failed"
                                 and "status_note" not in j):
                continue
            try:
                client = _make_llm_client(j["model"])
                remote = client.batches.retrieve(j["remote_id"])
                j["status"] = remote.status
                rc = getattr(remote, "request_counts", None)
                if rc:
                    j["counts"] = {"completed": getattr(rc, "completed", 0),
                                   "failed": getattr(rc, "failed", 0),
                                   "total": getattr(rc, "total", 0)}
                # surface the provider's failure reason (e.g. missing Global
                # Batch deployment) instead of a bare 'failed'
                errs = getattr(remote, "errors", None)
                data = getattr(errs, "data", None) if errs else None
                if data:
                    j["status_note"] = "; ".join(
                        f"{getattr(e, 'code', '')}: {getattr(e, 'message', '')}".strip(": ")
                        for e in data[:3])
                elif remote.status == "failed" and "status_note" not in j:
                    j["status_note"] = "no further detail from the provider"
                changed = True
            except Exception as e:
                j["status_note"] = f"status check failed: {e}"
        if changed:
            _llm_jobs_save(folder, jobs)
    return {"jobs": [_llm_job_public(j) for j in jobs]}


@app.post("/api/llm_batch/cancel")
def api_llm_batch_cancel(folder: str = Query(...), job: str = Query(...)):
    with _LLM_JOBS_LOCK:
        jobs = _llm_jobs_load(folder)
        j = next((x for x in jobs if x["id"] == job), None)
        if j is None:
            raise HTTPException(status_code=404, detail=f"Job not found: {job}")
        try:
            client = _make_llm_client(j["model"])
            remote = client.batches.cancel(j["remote_id"])
            j["status"] = getattr(remote, "status", "cancelling")
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Cancel failed: {exc}")
        _llm_jobs_save(folder, jobs)
    return {"ok": True, "status": j["status"]}


@app.post("/api/llm_batch/remove")
def api_llm_batch_remove(folder: str = Query(...), job: Optional[str] = Query(None),
                         finished: bool = Query(False)):
    """Forget job(s) from the local list. Does NOT cancel/delete anything on the
    provider — just prunes the manifest. `finished=1` drops all terminal jobs;
    otherwise `job` removes one (any status)."""
    _TERMINAL = {"applied", "failed", "cancelled", "expired", "completed"}
    with _LLM_JOBS_LOCK:
        jobs = _llm_jobs_load(folder)
        before = len(jobs)
        if finished:
            jobs = [j for j in jobs if j.get("status") not in _TERMINAL]
        elif job:
            jobs = [j for j in jobs if j.get("id") != job]
        else:
            raise HTTPException(status_code=400, detail="Pass job=<id> or finished=1")
        _llm_jobs_save(folder, jobs)
    return {"ok": True, "removed": before - len(jobs)}


@app.post("/api/llm_batch/apply")
def api_llm_batch_apply(folder: str = Query(...), job: str = Query(...)):
    """Download a completed job's answers and write them into the pages exactly
    like the live path (openai_output / row_struct / structured)."""
    import datetime as _dt
    from collections import defaultdict

    d = _resolve_folder(folder)
    with _LLM_JOBS_LOCK:
        jobs = _llm_jobs_load(folder)
    j = next((x for x in jobs if x["id"] == job), None)
    if j is None:
        raise HTTPException(status_code=404, detail=f"Job not found: {job}")

    try:
        client = _make_llm_client(j["model"])
        remote = client.batches.retrieve(j["remote_id"])
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Job lookup failed: {exc}")
    if remote.status != "completed":
        raise HTTPException(status_code=400, detail=f"Job is {remote.status}, not completed")
    if not getattr(remote, "output_file_id", None):
        raise HTTPException(status_code=503, detail="Completed job has no output file")

    raw = client.files.content(remote.output_file_id).text
    answers, failed = {}, []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        cid = rec.get("custom_id", "")
        resp = rec.get("response") or {}
        if rec.get("error") or resp.get("status_code") != 200:
            failed.append(cid)
            continue
        try:
            answers[cid] = (resp["body"]["choices"][0]["message"]["content"] or "").strip()
        except Exception:
            failed.append(cid)

    timestamp = _dt.datetime.utcnow().isoformat() + "Z"
    meta = j.get("meta") or {}
    mode, json_mode = j.get("mode"), bool(j.get("json"))

    if j.get("kind") == "records":
        # Record lane (13 §1b): one answer per record, stored on the head
        # fragment exactly like the live extract-records path.
        # The answer is folded into the record's ONE object; a record that
        # meanwhile holds one of the fields from elsewhere is a clash: the
        # job's on_clash says whether nothing is applied ("stop") or that
        # record is left out and named ("skip").
        from app import record_extract as _rx
        from app import structured as _st
        applied, bad_json = 0, 0
        todo, clashed, _pages = [], [], {}
        for cid, text in answers.items():
            gid_s = cid.split("|", 1)[1] if cid.startswith("rec|") else None
            m = meta.get(gid_s) if gid_s is not None else None
            if not m:
                failed.append(cid); continue
            try:
                parsed = json.loads(text)
                if not isinstance(parsed, dict):
                    raise ValueError("non-object")
            except Exception:
                bad_json += 1; continue
            jf = d / f"{m['stem']}.json"
            if not jf.exists():
                failed.append(cid); continue
            if m["stem"] not in _pages:
                try:
                    _pages[m["stem"]] = json.loads(jf.read_text(encoding="utf-8")).get("shapes") or []
                except Exception:
                    _pages[m["stem"]] = None
            shapes_now = _pages[m["stem"]]
            if shapes_now is None or not (0 <= m["idx"] < len(shapes_now)):
                failed.append(cid); continue
            cl = _st.clashes(shapes_now[m["idx"]].get("structured"), j.get("schema_name"), list(parsed))
            if cl:
                clashed.append({"id": int(gid_s), "clashes": cl}); continue
            todo.append((cid, gid_s, m, jf, parsed))
        if clashed and (j.get("on_clash") or "stop") == "stop":
            raise HTTPException(status_code=409, detail=_clash_detail(clashed))
        for cid, gid_s, m, jf, parsed in todo:
            try:
                payload = _fold_structured(jf, m["idx"], parsed, j.get("schema_name"), j["model"], timestamp,
                                           {"record": _rx.record_note({"fragments": m.get("fragments") or []}, int(gid_s)),
                                            "batch_job": j["id"]})
            except _st.FieldClash as e:
                clashed.append({"id": int(gid_s), "clashes": e.clashes}); continue
            if payload is not None:
                applied += 1
            else:
                failed.append(cid)
        with _LLM_JOBS_LOCK:
            jobs = _llm_jobs_load(folder)
            j2 = next((x for x in jobs if x["id"] == job), None)
            if j2 is not None:
                j2["status"] = "applied"; j2["applied_ts"] = timestamp
                j2["applied_cells"] = applied; j2["failed_requests"] = len(failed)
                _llm_jobs_save(folder, jobs)
        return {"ok": True, "applied_cells": applied, "failed_requests": len(failed),
                "bad_json": bad_json, "failed_ids": failed[:50], "unit": "records",
                "n_clash": len(clashed), "clashes": clashed[:200],
                "clash_text": _clash_detail(clashed, lead="Left out: ") if clashed else None}

    # group per page, write each page once under the merge lock
    per_stem = defaultdict(dict)          # stem -> idx -> {row -> text}
    for cid, text in answers.items():
        stem, idx, row = cid.rsplit("|", 2)
        per_stem[stem].setdefault(int(idx), {})[int(row)] = text

    from app import structured as _st
    if json_mode:
        # one object per box: a field that is already there from another
        # schema is a clash — nothing is applied (same rule as the records)
        clashed = []
        for stem, shapes_res in per_stem.items():
            jf = d / f"{stem}.json"
            if not jf.exists():
                continue
            try:
                shapes_now = json.loads(jf.read_text(encoding="utf-8")).get("shapes", [])
            except Exception:
                continue
            for idx, rows_res in shapes_res.items():
                if idx < 0 or idx >= len(shapes_now):
                    continue
                try:
                    parsed = json.loads(rows_res.get(-1, ""))
                except Exception:
                    continue
                if isinstance(parsed, dict):
                    cl = _st.clashes(shapes_now[idx].get("structured"), j.get("schema_name"), list(parsed))
                    if cl:
                        clashed.append({"id": f"{stem}#{idx}", "clashes": cl})
        if clashed:
            raise HTTPException(status_code=409, detail=_clash_detail(clashed, "box"))

    applied, bad_json = 0, 0
    for stem, shapes_res in per_stem.items():
        jf = d / f"{stem}.json"
        if not jf.exists():
            continue
        with _SHAPE_MERGE_LOCK:
            data = json.loads(jf.read_text(encoding="utf-8"))
            shapes = data.get("shapes", [])
            for idx, rows_res in shapes_res.items():
                if idx < 0 or idx >= len(shapes):
                    continue
                shape = shapes[idx]
                if mode == "linebyline":
                    bands = (meta.get(f"{stem}|{idx}") or {}).get("bands") or []
                    texts = [rows_res.get(i, "") for i in range(len(bands))]
                    if not bands:
                        continue
                    _apply_layer_rows(shape, [tuple(b) for b in bands],
                                      "llm", texts, "linebyline")
                    shape["openai_output"] = {
                        "response": "\n".join(texts), "model": j["model"],
                        "mode": "linebyline", "timestamp": timestamp,
                        "lines_detected": len(bands), "batch_job": j["id"],
                    }
                elif json_mode:
                    try:
                        parsed = json.loads(rows_res.get(-1, ""))
                        shape["structured"] = _st.fold(shape.get("structured"), parsed, j.get("schema_name"),
                                                       j["model"], timestamp, {"batch_job": j["id"]})
                    except Exception:      # not JSON, not an object, or a clash that arrived meanwhile
                        bad_json += 1
                        continue
                else:
                    result = rows_res.get(-1, "")
                    shape["openai_output"] = {
                        "response": result, "model": j["model"], "mode": mode,
                        "timestamp": timestamp, "batch_job": j["id"],
                    }
                    _distribute_flat_to_rows(shape, "llm", result)
                applied += 1
            _write_json(jf, data)

    with _LLM_JOBS_LOCK:
        jobs = _llm_jobs_load(folder)
        j2 = next((x for x in jobs if x["id"] == job), None)
        if j2 is not None:
            j2["status"] = "applied"
            j2["applied_ts"] = timestamp
            j2["applied_cells"] = applied
            j2["failed_requests"] = len(failed)
            _llm_jobs_save(folder, jobs)

    return {"ok": True, "applied_cells": applied, "failed_requests": len(failed),
            "bad_json": bad_json, "failed_ids": failed[:50]}


# ---------------------------------------------------------------------------
# Batch undo — one-generation snapshot of the page JSONs a batch is about to
# touch (a zip in the project's intermediate/), restorable with one click.
# ---------------------------------------------------------------------------

_BATCH_UNDO_LOCK = threading.Lock()


def _batch_undo_path(folder: str) -> Path:
    p = _resolve_folder(folder).parent / "intermediate"
    p.mkdir(exist_ok=True)
    return p / "batch_undo.zip"


class BatchSnapshotBody(BaseModel):
    stems: List[str]
    op:    str = ""


@app.post("/api/batch_snapshot")
def api_batch_snapshot(folder: str = Query(...), body: BatchSnapshotBody = ...):
    """Snapshot the given pages' JSONs before a batch runs (replaces the
    previous snapshot — one undo generation)."""
    import datetime as _dt
    import zipfile
    d = _resolve_folder(folder)
    stems = [s for s in body.stems if s][:2000]
    with _BATCH_UNDO_LOCK:
        zp = _batch_undo_path(folder)
        n = 0
        with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as z:
            for stem in stems:
                jf = d / f"{stem}.json"
                if jf.exists():
                    z.writestr(f"{stem}.json", jf.read_text(encoding="utf-8"))
                    n += 1
            z.writestr("_meta.json", json.dumps({
                "ts": _dt.datetime.utcnow().isoformat() + "Z",
                "op": body.op, "pages": n}))
    return {"ok": True, "pages": n}


@app.get("/api/batch_snapshot")
def api_batch_snapshot_meta(folder: str = Query(...)):
    import zipfile
    zp = _batch_undo_path(folder)
    if not zp.exists():
        return {"snapshot": None}
    try:
        with zipfile.ZipFile(zp) as z:
            return {"snapshot": json.loads(z.read("_meta.json").decode("utf-8"))}
    except Exception:
        return {"snapshot": None}


@app.post("/api/batch_snapshot/restore")
def api_batch_snapshot_restore(folder: str = Query(...)):
    """Restore every page in the snapshot to its pre-batch state."""
    import zipfile
    d = _resolve_folder(folder)
    zp = _batch_undo_path(folder)
    if not zp.exists():
        raise HTTPException(status_code=404, detail="No batch snapshot to restore")
    restored = 0
    with _BATCH_UNDO_LOCK, zipfile.ZipFile(zp) as z:
        for name in z.namelist():
            if name == "_meta.json" or not name.endswith(".json"):
                continue
            try:
                data = json.loads(z.read(name).decode("utf-8"))
            except Exception:
                continue
            _write_json(d / name, data)      # atomic per page
            restored += 1
    return {"ok": True, "restored": restored}


# ---------------------------------------------------------------------------
# Background batch OCR — a server-side job over many pages, so a 1000-page run
# survives closing the browser and skips the per-cell HTTP + per-cell JSON-
# rewrite overhead of the old client-driven loop: per page the image/shadow is
# loaded ONCE, all selected cells are OCRed, and the JSON is written ONCE.
# Same job pattern as the inbox import (in-memory registry + polling + stop
# flag); the job dies with the server process (restart = re-run; with
# overwrite=False finished cells are skipped, so re-runs are cheap).
# ---------------------------------------------------------------------------

_OCR_JOBS: dict = {}          # resolved folder path (str) -> job status dict
_OCR_JOBS_LOCK = threading.Lock()


class OcrBatchBody(BaseModel):
    stems:       List[str]
    labels:      List[str]
    engine:      str = "tesseract"     # tesseract | easyocr
    scope:       str = "whole"         # whole | rows-keep | rows-detect
    cell_height: int = 26
    overwrite:   bool = False
    col_filter:  Optional[str] = None  # super_column ranges, e.g. "3, 2-4, 7-"
    lang:        str = "hun"           # tesseract language
    langs:       str = "en,hu"         # easyocr languages


def _parse_col_ranges_srv(raw):
    ranges = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, _, hi = part.partition("-")
            try:
                ranges.append((int(lo), int(hi) if hi.strip() else 10 ** 9))
            except ValueError:
                return None
        else:
            try:
                v = int(part)
                ranges.append((v, v))
            except ValueError:
                return None
    return ranges or None


def _tess_parse_tsv(tsv_text: str, n_pages: int) -> list:
    """Tesseract's TSV output for a list of images → one pytesseract-style
    dict per image (the keys `_tess_group_lines` reads: text, conf,
    block_num, par_num, line_num, top), in list order; `page_num` in the
    TSV counts the images from 1."""
    empty = lambda: {"text": [], "conf": [], "block_num": [], "par_num": [], "line_num": [], "top": []}
    out = [empty() for _ in range(n_pages)]
    lines = tsv_text.splitlines()
    if not lines:
        return out
    col = {h: i for i, h in enumerate(lines[0].split("\t"))}
    need = ("page_num", "conf", "block_num", "par_num", "line_num", "top", "text")
    if any(k not in col for k in need):
        return out
    for line in lines[1:]:
        f = line.split("\t")
        if len(f) <= col["top"]:
            continue
        try:
            pg = int(f[col["page_num"]]) - 1
        except ValueError:
            continue
        if not 0 <= pg < n_pages:
            continue
        d = out[pg]
        d["text"].append(f[col["text"]] if len(f) > col["text"] else "")
        try:
            d["conf"].append(float(f[col["conf"]]))
        except ValueError:
            d["conf"].append(-1.0)
        for k in ("block_num", "par_num", "line_num", "top"):
            try:
                d[k].append(int(f[col[k]]))
            except ValueError:
                d[k].append(0)
    return out


def _tess_batch_data(crops: list, lang: str, config: str = "--psm 4", workers=None) -> list:
    """Tesseract over many crops with ONE process per worker (a list file,
    TSV output) instead of one process per crop. The language models load
    once per process, and OMP_THREAD_LIMIT=1 keeps each process on one
    core so the workers do not fight for the machine. Measured on the
    2-vCPU VM, hun+deu: 0.26 s per cell one by one → 0.03 s per cell this
    way. Returns one pytesseract-style dict per crop, in order; raises
    when tesseract fails (the caller falls back to cell-by-cell)."""
    import shutil, subprocess, tempfile
    from concurrent.futures import ThreadPoolExecutor
    n = len(crops)
    if not n:
        return []
    exe = shutil.which("tesseract") or r"C:\Program Files\Tesseract-OCR\tesseract.exe"
    workers = max(1, min(int(workers or (os.cpu_count() or 1)), 4, n))
    chunks = [list(range(k, n, workers)) for k in range(workers)]      # round-robin: even chunks
    env = dict(os.environ, OMP_THREAD_LIMIT="1")
    out = [None] * n

    def _run(chunk):
        with tempfile.TemporaryDirectory(prefix="tess_") as td:
            paths = []
            for j, k in enumerate(chunk):
                pth = os.path.join(td, f"c{j:05d}.png")
                crops[k].save(pth); paths.append(pth)
            lst = os.path.join(td, "list.txt")
            with open(lst, "w", encoding="utf-8") as fh:
                fh.write("\n".join(paths) + "\n")
            args = [exe, lst, os.path.join(td, "out"), "-l", lang] + config.split() + ["tsv"]
            r = subprocess.run(args, capture_output=True, env=env)
            if r.returncode != 0:
                raise RuntimeError((r.stderr or b"").decode("utf-8", "replace").strip()[-300:] or f"tesseract rc {r.returncode}")
            with open(os.path.join(td, "out.tsv"), encoding="utf-8", errors="replace") as fh:
                parsed = _tess_parse_tsv(fh.read(), len(chunk))
        for j, k in enumerate(chunk):
            out[k] = parsed[j]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(_run, chunks))
    return out


def _ocr_shape_whole(engine, crop, lang, langs):
    """OCR one whole-cell crop. Mirrors the single-cell endpoints exactly."""
    if engine == "tesseract":
        import pytesseract, shutil
        if not shutil.which("tesseract"):
            pytesseract.pytesseract.tesseract_cmd = \
                r"C:\Program Files\Tesseract-OCR\tesseract.exe"
        tess = pytesseract.image_to_data(
            crop.convert("L"), lang=lang, config="--psm 4",
            output_type=pytesseract.Output.DICT)
        text, conf = _tess_group_lines(tess)
        return text, conf, {"lang": lang}
    import numpy as np
    reader = _get_easyocr_reader([l.strip() for l in langs.split(",") if l.strip()])
    results = reader.readtext(np.array(crop.convert("RGB")),
                              allowlist="0123456789-", min_size=6,
                              text_threshold=0.5, low_text=0.3)
    results.sort(key=lambda r: min(pt[1] for pt in r[0]))
    lines = [t for _, t, _ in results]
    confs = [c for _, _, c in results]
    text = "\n".join(lines).strip()
    conf = round(sum(confs) / len(confs) * 100, 1) if confs else 0.0
    return text, conf, {"engine": "easyocr", "langs": langs}


def _ocr_shape_rows(engine, shape, crop, crop_top, cell_height, rows_source,
                    lang, langs):
    """Row-by-row OCR of one crop. Mirrors the linebyline endpoints (digit
    whitelist, per-engine upscaling); writes rows via _apply_layer_rows and
    returns (combined_text, mean_conf, extra_fields)."""
    from PIL import Image as PILImage, ImageOps
    rows = _rows_for_source(shape, crop, crop_top, cell_height, rows_source)
    line_texts, conf_values = [], []
    if engine == "tesseract":
        import pytesseract, shutil
        if not shutil.which("tesseract"):
            pytesseract.pytesseract.tesseract_cmd = \
                r"C:\Program Files\Tesseract-OCR\tesseract.exe"
        for i, (top, bottom) in enumerate(rows):
            row_pad = max(4, cell_height // 6)
            rt = max(0, top - row_pad)
            rb = min(crop.height, bottom + row_pad)
            row_img = crop.crop((0, rt, crop.width, rb))
            if row_img.height < 48:
                scale = 48 / row_img.height
                row_img = row_img.resize(
                    (int(row_img.width * scale), 48), PILImage.LANCZOS)
            grey = ImageOps.autocontrast(row_img.convert("L"))
            try:
                tess = pytesseract.image_to_data(
                    grey, lang=lang,
                    config="--psm 7 -c tessedit_char_whitelist=0123456789-",
                    output_type=pytesseract.Output.DICT)
                words = [(t, int(c)) for t, c in zip(tess["text"], tess["conf"])
                         if t.strip() and int(c) > 0]
                text = " ".join(t for t, _ in words).strip() or "-"
                conf = round(sum(c for _, c in words) / len(words), 1) if words else 0.0
            except Exception:
                text, conf = "-", 0.0
            line_texts.append(text); conf_values.append(conf)
        extra = {"lang": lang, "mode": "linebyline"}
    else:
        import numpy as np
        reader = _get_easyocr_reader([l.strip() for l in langs.split(",") if l.strip()])
        crop_bin = crop.convert("L")
        for i, (top, bottom) in enumerate(rows):
            row_pad = max(4, cell_height // 6)
            prev_bottom = rows[i - 1][1] if i > 0 else 0
            next_top    = rows[i + 1][0] if i < len(rows) - 1 else crop_bin.height
            rt = max(0, max(top - row_pad, (prev_bottom + top) // 2))
            rb = min(crop_bin.height, min(bottom + row_pad, (bottom + next_top) // 2))
            row_img = crop_bin.crop((0, rt, crop_bin.width, rb))
            target_h = 128
            row_img = row_img.resize(
                (int(row_img.width * (target_h / row_img.height)), target_h),
                PILImage.LANCZOS).convert("RGB")
            try:
                results = reader.readtext(np.array(row_img),
                                          allowlist="0123456789-", min_size=4,
                                          text_threshold=0.4, low_text=0.3)
                results.sort(key=lambda r: min(pt[1] for pt in r[0]))
                texts = [t for _, t, _ in results]
                confs = [c for _, _, c in results]
                text = " ".join(texts).strip() or "-"
                conf = round(sum(confs) / len(confs) * 100, 1) if confs else 0.0
            except Exception:
                text, conf = "-", 0.0
            line_texts.append(text); conf_values.append(conf)
        extra = {"engine": "easyocr", "mode": "linebyline"}
    combined  = "\n".join(line_texts)
    mean_conf = round(sum(conf_values) / len(conf_values), 1) if conf_values else 0.0
    _apply_layer_rows(shape, [(t + crop_top, b + crop_top) for t, b in rows],
                      "ocr", line_texts, "linebyline")
    return combined, mean_conf, extra


def _run_ocr_batch_job(folder: str, d: Path, body: OcrBatchBody, job: dict):
    from PIL import Image as PILImage
    label_set = set(body.labels)
    ranges = _parse_col_ranges_srv(body.col_filter) if body.col_filter else None
    col_ok = (lambda c: c is not None and any(lo <= c <= hi for lo, hi in ranges)) \
             if ranges else (lambda c: True)
    rows_source = "detect" if body.scope == "rows-detect" else "existing"
    has_ocr = lambda sh: bool((sh.get("tesseract_output") or {}).get("ocr_text")
                              or (sh.get("easyocr_output") or {}).get("ocr_text"))
    try:
        for stem in body.stems:
            if job["stop"]:
                job["state"] = "stopped"
                break
            job["current"] = stem
            jf = d / f"{stem}.json"
            img_path = _find_image(d, stem)
            if not jf.exists() or img_path is None:
                job["stems_done"] += 1
                continue
            try:
                data = json.loads(jf.read_text(encoding="utf-8"))
            except Exception as exc:
                job["errors"].append(f"{stem}: JSON unreadable ({exc})")
                job["stems_done"] += 1
                continue
            shapes = data.get("shapes", [])
            todo = [i for i, sh in enumerate(shapes)
                    if sh.get("label") in label_set
                    and len(sh.get("points") or []) >= 2
                    and col_ok(sh.get("super_column"))
                    and (body.overwrite or not has_ocr(sh))]
            if not todo:
                job["stems_done"] += 1
                continue
            shadow = _get_shadow_page(folder, stem, img_path)
            sw, sh_ = shadow.size
            touched = []
            if body.engine == "tesseract" and body.scope == "whole" and todo:
                # the fast path: every cell of the page through a few tesseract
                # processes at once (see _tess_batch_data); cell-by-cell below
                # only when that fails
                crops, idxs = [], []
                for i in todo:
                    pts = shapes[i]["points"]
                    xs = [pt[0] for pt in pts]; ys = [pt[1] for pt in pts]
                    x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
                    crops.append(shadow.crop((max(0, int(x1) - _OCR_PAD), max(0, int(y1) - _OCR_PAD),
                                              min(sw, int(x2) + _OCR_PAD), min(sh_, int(y2) + _OCR_PAD))).convert("L"))
                    idxs.append(i)
                try:
                    results = _tess_batch_data(crops, body.lang, "--psm 4")
                except Exception as exc:
                    results = None
                    if len(job["errors"]) < 50:
                        job["errors"].append(f"{stem}: batch tesseract failed ({exc}); cells read one by one")
                if results is not None:
                    for i, tess in zip(idxs, results):
                        text, conf = _tess_group_lines(tess)
                        shapes[i]["tesseract_output"] = {"ocr_text": text, "mean_conf": conf, "lang": body.lang}
                        _distribute_flat_to_rows(shapes[i], "ocr", text)
                        touched.append(i)
                        job["cells_done"] += 1
                    todo = []
            for i in todo:
                if job["stop"]:
                    break
                sh = shapes[i]
                pts = sh["points"]
                xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
                x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
                pad = _OCR_PAD
                crop = shadow.crop((max(0, int(x1) - pad), max(0, int(y1) - pad),
                                    min(sw, int(x2) + pad), min(sh_, int(y2) + pad)))
                try:
                    if body.scope == "whole":
                        text, conf, extra = _ocr_shape_whole(
                            body.engine, crop, body.lang, body.langs)
                        sh["tesseract_output"] = {"ocr_text": text,
                                                  "mean_conf": conf, **extra}
                        _distribute_flat_to_rows(sh, "ocr", text)
                    else:
                        crop_top = max(0, int(y1) - pad)
                        text, conf, extra = _ocr_shape_rows(
                            body.engine, sh, crop, crop_top, body.cell_height,
                            rows_source, body.lang, body.langs)
                        sh["tesseract_output"] = {"ocr_text": text,
                                                  "mean_conf": conf, **extra}
                    touched.append(i)
                    job["cells_done"] += 1
                except Exception as exc:
                    job["cells_err"] += 1
                    if len(job["errors"]) < 50:
                        job["errors"].append(f"{stem}[{i}]: {exc}")
            if touched:
                # Re-read under the lock and graft only the OCRed shapes onto
                # the fresh document, so edits made in the editor on OTHER
                # shapes while this page was being OCRed are not clobbered.
                with _SHAPE_MERGE_LOCK:
                    try:
                        fresh = json.loads(jf.read_text(encoding="utf-8"))
                        if len(fresh.get("shapes", [])) == len(shapes):
                            for i in touched:
                                fresh["shapes"][i] = shapes[i]
                            _write_json(jf, fresh)
                        else:               # page restructured meanwhile — ours wins
                            _write_json(jf, data)
                    except Exception:
                        _write_json(jf, data)
            job["stems_done"] += 1
        if job["state"] == "running":
            job["state"] = "done"
    except Exception as exc:
        job["state"] = "error"
        job["errors"].append(f"job crashed: {exc}")
    finally:
        job["finished"] = time.time()
        job["current"] = ""


@app.post("/api/batch/ocr/start")
def api_batch_ocr_start(folder: str = Query(...), body: OcrBatchBody = ...):
    """Start a background batch-OCR job over the given stems. One job per
    folder; poll /api/batch/ocr/status, stop via /api/batch/ocr/stop. The job
    runs in the server process (survives browser close, dies with the server)."""
    if body.engine not in ("tesseract", "easyocr"):
        raise HTTPException(status_code=400, detail=f"Unknown engine {body.engine!r}")
    if body.scope not in ("whole", "rows-keep", "rows-detect"):
        raise HTTPException(status_code=400, detail=f"Unsupported scope {body.scope!r}")
    if not body.stems or not body.labels:
        raise HTTPException(status_code=400, detail="stems and labels required")
    d = _resolve_folder(folder)
    key = str(d)
    with _OCR_JOBS_LOCK:
        j = _OCR_JOBS.get(key)
        if j and j["state"] == "running":
            raise HTTPException(status_code=409,
                                detail="A batch OCR job is already running for this folder")
        job = {"state": "running", "stop": False, "current": "",
               "stems_total": len(body.stems), "stems_done": 0,
               "cells_done": 0, "cells_err": 0, "errors": [],
               "engine": body.engine, "scope": body.scope,
               "started": time.time(), "finished": None}
        _OCR_JOBS[key] = job
    threading.Thread(target=_run_ocr_batch_job, args=(folder, d, body, job),
                     daemon=True).start()
    return {"ok": True, "stems": len(body.stems)}


@app.get("/api/batch/ocr/status")
def api_batch_ocr_status(folder: str = Query(...)):
    d = _resolve_folder(folder)
    with _OCR_JOBS_LOCK:
        j = _OCR_JOBS.get(str(d))
        return {"job": dict(j) if j else None}


@app.post("/api/batch/ocr/stop")
def api_batch_ocr_stop(folder: str = Query(...)):
    d = _resolve_folder(folder)
    with _OCR_JOBS_LOCK:
        j = _OCR_JOBS.get(str(d))
        if not j or j["state"] != "running":
            return {"ok": False, "detail": "No running job"}
        j["stop"] = True
    return {"ok": True}


# ---------------------------------------------------------------------------
# Structural-blank detection — a FREE, local ink scan (no API). Lattice grids
# generate cells that are blank BY DESIGN (e.g. a district-header row over
# settlement columns). OCR yields dashes/noise on them and LLM hallucinates +
# wastes money. This marks inkless cells/rows `blank:true` so batches skip
# them and export emits them as missing (not a dash, not a zero).
# Ink test ported verbatim from the client _classifyEmptyRowBands (Otsu on the
# shadow crop, capped at 180; trim 3px borders; count pixels below threshold).
# ---------------------------------------------------------------------------

_BLANK_BORDER_PAD = 4     # px trimmed on ALL FOUR sides — excludes residual
                          # table border lines the shadow didn't fully erase
                          # (vertical borders were the main false-"has ink")
_BLANK_MIN_INK    = 4     # ink pixels below Otsu → NOT blank. A dash ≈ 15-40,
                          # so 4 tolerates a few stray border/dust pixels while
                          # still keeping any real mark.


def _otsu_threshold_np(gray) -> int:
    import numpy as np
    hist = np.bincount(gray.astype(np.uint8).ravel(), minlength=256).astype(np.float64)
    n = gray.size
    total = float((np.arange(256) * hist).sum())
    sumB = wB = 0.0
    max_var, thr = 0.0, 128
    for i in range(256):
        wB += hist[i]
        if wB == 0:
            continue
        wF = n - wB
        if wF == 0:
            break
        sumB += i * hist[i]
        mB = sumB / wB
        mF = (total - sumB) / wF
        v = wB * wF * (mB - mF) ** 2
        if v > max_var:
            max_var, thr = v, i
    return thr


def _band_has_ink(gray, y0: int, y1: int, otsu: int) -> bool:
    p = _BLANK_BORDER_PAD
    y0 = max(0, y0 + p)
    y1 = min(gray.shape[0], y1 - p)
    x0 = min(p, gray.shape[1] // 4)              # trim left/right borders too
    x1 = max(x0 + 1, gray.shape[1] - p)
    if y1 <= y0:
        return True   # too thin to judge → treat as non-blank (safe: never auto-skip)
    region = gray[y0:y1, x0:x1]
    return int((region <= otsu).sum()) >= _BLANK_MIN_INK


class MarkBlanksBody(BaseModel):
    stems:      List[str] = []
    col_filter: Optional[str] = None


@app.post("/api/batch/mark_blanks")
def api_mark_blanks(folder: str = Query(...), body: MarkBlanksBody = ...):
    """Ink-scan lattice cells over the given pages; mark blank cells/rows so
    OCR/LLM batches skip them and export treats them as missing. Idempotent:
    re-running clears the flag where ink is now present."""
    import numpy as np
    from PIL import Image as PILImage

    d = _resolve_folder(folder)
    col_ranges = _parse_col_ranges(body.col_filter)

    def col_ok(sc):
        if col_ranges is None:
            return True
        return any(lo <= sc <= (hi if hi is not None else sc) for lo, hi in col_ranges)

    stems = [s for s in (body.stems or []) if s] or \
            [jf.stem for jf in sorted(d.glob("*.json"), key=lambda p: _page_sort_key(p.stem))]
    totals = dict(cells_blank=0, cells_inked=0, rows_blank=0, scanned=0)
    per_page = []

    for stem in stems:
        jf = d / f"{stem}.json"
        img_path = _find_image(d, stem)
        if not jf.exists() or img_path is None:
            continue
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        try:
            page_img = _get_shadow_page(folder, stem, img_path).convert("L")
        except Exception:
            page_img = PILImage.open(str(img_path)).convert("L")
        page = np.asarray(page_img)
        iw = page.shape[1]; ih = page.shape[0]
        changed = False
        pc = dict(cells_blank=0, cells_inked=0, rows_blank=0, scanned=0)

        for sh in data.get("shapes", []):
            sr, sc = sh.get("super_row"), sh.get("super_column")
            if sr is None or sc is None or not col_ok(int(sc)):
                continue
            x1, y1, x2, y2 = _shape_bbox(sh)
            cx1, cy1 = max(0, int(x1)), max(0, int(y1))
            cx2, cy2 = min(iw, int(x2)), min(ih, int(y2))
            if cx2 <= cx1 + 2 or cy2 <= cy1 + 2:
                continue
            crop = page[cy1:cy2, cx1:cx2]
            otsu = min(_otsu_threshold_np(crop), 180)
            pc["scanned"] += 1

            rows = (sh.get("row_struct") or {}).get("rows") or []
            if rows:
                all_blank = True
                for r in rows:
                    ry0 = int(round(r["y0"] - cy1)); ry1 = int(round(r["y1"] - cy1))
                    blank = not _band_has_ink(crop, ry0, ry1, otsu)
                    if blank and not r.get("blank"):
                        r["blank"] = True; changed = True; pc["rows_blank"] += 1
                    elif not blank and r.get("blank"):
                        r.pop("blank", None); changed = True
                    all_blank = all_blank and blank
                if all_blank and not sh.get("blank"):
                    sh["blank"] = True; changed = True; pc["cells_blank"] += 1
                elif not all_blank and sh.get("blank"):
                    sh.pop("blank", None); changed = True; pc["cells_inked"] += 1
            else:
                blank = not _band_has_ink(crop, 0, crop.shape[0], otsu)
                if blank and not sh.get("blank"):
                    sh["blank"] = True; changed = True; pc["cells_blank"] += 1
                elif not blank and sh.get("blank"):
                    sh.pop("blank", None); changed = True; pc["cells_inked"] += 1

        if changed:
            _write_json(jf, data)
        for k in totals:
            totals[k] += pc[k]
        per_page.append({"stem": stem, **pc})

    return {"ok": True, "pages": len(per_page), "totals": totals, "per_page": per_page}


# ---------------------------------------------------------------------------
# Row-structure builder — the SINGLE authoritative structure step (free,
# local, no API). Detects internal rows per cell, OR projects one anchor
# column's structure across the lattice row. Row count comes from the image
# (auto) or from a chosen content layer's line count. Content extraction is
# then a separate OCR/LLM pass with Scope = "keep structure". This replaces
# the anchored-OCR / anchored-LLM batch ops (which conflated the two).
# ---------------------------------------------------------------------------

def _cell_layer_text(shape, source):
    human = (shape.get("human_output") or {}).get("human_corrected_text") or ""
    llm   = (shape.get("openai_output") or {}).get("response") or ""
    ocr   = ((shape.get("tesseract_output") or {}).get("ocr_text")
             or (shape.get("easyocr_output") or {}).get("ocr_text") or "")
    pdf   = shape.get("pdf_text") or ""
    return {"pdf": pdf, "ocr": ocr, "llm": llm, "human": human,
            "best": human or llm or ocr or pdf}.get(source, "")


def _bands_for_cell(shadow, shape, source, cell_height):
    """Return absolute-y (y0, y1) bands for one cell, or None if undeterminable."""
    # "existing" → use the cell's own hand-made row_struct bands verbatim
    if source == "existing":
        rows = (shape.get("row_struct") or {}).get("rows") or []
        return [(float(r["y0"]), float(r["y1"])) for r in rows] if rows else None
    x1, y1, x2, y2 = _shape_bbox(shape)
    iw, ih = shadow.size
    pad = 4
    cy1 = max(0, int(y1) - pad)
    crop = shadow.crop((max(0, int(x1) - pad), cy1,
                        min(iw, int(x2) + pad), min(ih, int(y2) + pad)))
    if source == "image":
        bands = _detect_text_rows(crop, cell_height)
    else:
        txt = _cell_layer_text(shape, source)
        if not txt.strip():
            return None
        bands = _split_into_n_rows(crop, len(_split_lines(txt)))
    return [(t + cy1, b + cy1) for t, b in bands] if bands else None


def _project_abs_bands(bands_abs, ry1, ry2, ty1, ty2):
    """Linear-map absolute bands from a reference bbox y-range to a target's."""
    rh = (ry2 - ry1) or 1.0
    th = ty2 - ty1
    return [(ty1 + (b0 - ry1) * th / rh, ty1 + (b1 - ry1) * th / rh)
            for b0, b1 in bands_abs]


def _set_row_struct(shape, bands_abs, origin):
    """Write row_struct from absolute bands; distribute each flat layer whose
    line count matches the band count (mirrors the Convert op)."""
    n = len(bands_abs)
    layers = {}
    for lay, txt in (("human", (shape.get("human_output") or {}).get("human_corrected_text") or ""),
                     ("llm",   (shape.get("openai_output") or {}).get("response") or ""),
                     ("ocr",   ((shape.get("tesseract_output") or {}).get("ocr_text")
                                or (shape.get("easyocr_output") or {}).get("ocr_text") or ""))):
        lines = _split_lines(txt) if txt.strip() else None
        layers[lay] = lines if (lines and len(lines) == n) else None
    rows = []
    for i, (b0, b1) in enumerate(bands_abs):
        row = {"n": i + 1, "y0": float(b0), "y1": float(b1),
               "ocr": "", "llm": "", "human": ""}
        for lay, lines in layers.items():
            if lines:
                row[lay] = lines[i]
        rows.append(row)
    shape["row_struct"] = {"version": 1, "origin": origin, "rows": rows}
    _sync_flat_from_rows(shape)


class RowsBuildBody(BaseModel):
    stems:          List[str] = []
    anchor_pattern: Optional[str] = None   # cyclic per page; slot = anchor super_column,
                                           # empty slot = skip page; whole thing blank = no anchoring
    col_filter:     Optional[str] = None
    source:         str = "image"          # image | pdf | ocr | llm | human | best
    cell_height:    int = 26
    overwrite:      bool = False


@app.post("/api/rows/build")
def api_rows_build(folder: str = Query(...), body: RowsBuildBody = ...):
    """Build internal-row structure across pages — the one place row geometry
    is decided. Free, local, no API."""
    from collections import defaultdict
    d = _resolve_folder(folder)
    stems = [s for s in (body.stems or []) if s] or \
            [jf.stem for jf in sorted(d.glob("*.json"), key=lambda p: _page_sort_key(p.stem))]
    col_ok = _auth_col_pred(body.col_filter)

    # anchor pattern: cyclic over stems; empty slot skips the page; whole-blank = no anchoring
    pat = [p.strip() for p in (body.anchor_pattern or "").split(",")]
    pat = pat if any(pat) else []
    anchoring = bool(pat)

    totals = dict(built=0, projected=0, skipped=0, no_rows=0, pages=0)
    per_page = []

    for pi, stem in enumerate(stems):
        jf = d / f"{stem}.json"
        img_path = _find_image(d, stem)
        if not jf.exists() or img_path is None:
            continue
        anchor_col = None
        if anchoring:
            slot = pat[pi % len(pat)]
            if not slot:
                continue                    # empty slot → skip this page
            try:
                anchor_col = int(slot)
            except ValueError:
                continue
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        try:
            shadow = _get_shadow_page(folder, stem, img_path)
        except Exception:
            from PIL import Image as _PIL
            shadow = _PIL.open(str(img_path))
        shapes = data.get("shapes", [])
        pc = dict(built=0, projected=0, skipped=0, no_rows=0)
        changed = False

        def eligible(sh):
            sc = sh.get("super_column")
            if sc is None or sh.get("super_row") is None:
                return False
            if not col_ok(int(sc)):
                return False
            if sh.get("blank"):
                return False
            if sh.get("row_struct") and not body.overwrite:
                return False
            return True

        if not anchoring:
            for sh in shapes:
                if not eligible(sh):
                    if sh.get("super_column") is not None:
                        pc["skipped"] += 1
                    continue
                bands = _bands_for_cell(shadow, sh, body.source, body.cell_height)
                if not bands:
                    pc["no_rows"] += 1; continue
                _set_row_struct(sh, bands, "detected")
                pc["built"] += 1; changed = True
        else:
            # group lattice cells by (table, super_row); project the anchor col
            groups = defaultdict(dict)   # (table, sr) -> {sc: shape}
            for sh in shapes:
                sr, sc = sh.get("super_row"), sh.get("super_column")
                if sr is not None and sc is not None:
                    groups[(sh.get("table") or 0, int(sr))][int(sc)] = sh
            for (_tbl, _sr), cells in groups.items():
                anchor = cells.get(anchor_col)
                if anchor is None:
                    continue
                abands = _bands_for_cell(shadow, anchor, body.source, body.cell_height)
                if not abands:
                    pc["no_rows"] += 1; continue
                _, ay1, _, ay2 = _shape_bbox(anchor)
                for sc, sh in cells.items():
                    if not eligible(sh):
                        if not (sh.get("row_struct") and not body.overwrite):
                            pc["skipped"] += 1
                        continue
                    if sc == anchor_col:
                        _set_row_struct(sh, abands, "anchor")
                        pc["built"] += 1; changed = True
                    else:
                        _, ty1, _, ty2 = _shape_bbox(sh)
                        proj = _project_abs_bands(abands, ay1, ay2, ty1, ty2)
                        _set_row_struct(sh, proj, "projected")
                        pc["projected"] += 1; changed = True

        if changed:
            _write_json(jf, data)
        for k in ("built", "projected", "skipped", "no_rows"):
            totals[k] += pc[k]
        totals["pages"] += 1
        per_page.append({"stem": stem, **pc})

    return {"ok": True, "totals": totals, "per_page": per_page}


# ---------------------------------------------------------------------------
# P3 — page status scoreboard. Status lives in the page's flags.status
# (predicted | corrected | verified | problem | skip); set via PATCH
# /api/page/flags. "skip" = this page receives no annotations (clutter, or
# deliberately left unannotated): excluded from inference (apply-predictions
# never populates it) and the review queue, and shown as its own bar (not
# counted as work).
# ---------------------------------------------------------------------------

class BulkStatusBody(BaseModel):
    stems:  List[str]
    status: str
    exclude_current: List[str] = []   # leave pages whose CURRENT status is in
                                      # this list unchanged (e.g. ["skip"] for
                                      # "bulk-verify everything I didn't skip")


_PAGE_STATUSES = ("predicted", "corrected", "verified", "problem", "skip")


@app.post("/api/pages/status")
def api_bulk_set_status(folder: str = Query(...), body: BulkStatusBody = ...):
    """Set flags.status on many pages at once (batch 'set page status' op).
    Used to mark clutter ranges 'skip', bulk-verify a finished chapter, etc."""
    if body.status not in _PAGE_STATUSES:
        raise HTTPException(status_code=400,
                            detail=f"Unknown status {body.status!r}; allowed: {_PAGE_STATUSES}")
    d = _resolve_folder(folder)
    excl = set(body.exclude_current or [])
    changed = excluded = 0
    for stem in body.stems:
        jf = d / f"{stem}.json"
        if not jf.exists():
            continue
        with _SHAPE_MERGE_LOCK:
            data = json.loads(jf.read_text(encoding="utf-8"))
            cur = (data.get("flags") or {}).get("status") or "predicted"
            if cur in excl:
                excluded += 1
                continue
            data.setdefault("flags", {})["status"] = body.status
            if cur != body.status:
                _stamp_status(data["flags"])
            _write_json(jf, data)
        if cur != body.status:
            from app import training_meta
            training_meta.record_correction(d.parent, stem, cur, body.status)
        changed += 1
    return {"ok": True, "changed": changed, "excluded": excluded,
            "status": body.status}


class DeletePagesBody(BaseModel):
    stems: List[str]


@app.post("/api/pages/delete")
def api_delete_pages(folder: str = Query(...), body: DeletePagesBody = ...):
    """Soft-delete pages: move each page's files (annotation JSON + image, any
    extension, plus its predictions/<stem>.json if present) into
    <project>/_trash_pages/ next to the annotation folder. Recoverable by
    moving the files back; mirrors the project-level soft delete."""
    import shutil
    d = _resolve_folder(folder)
    if not body.stems:
        raise HTTPException(status_code=400, detail="No stems given")
    trash = d.parent / "_trash_pages"
    trash.mkdir(exist_ok=True)
    moved, missing = 0, 0
    for stem in body.stems:
        with _SHAPE_MERGE_LOCK:
            found = [p for p in d.iterdir() if p.is_file() and p.stem == stem]
            if not found:
                missing += 1
                continue
            for p in found:
                dst = trash / p.name
                if dst.exists():
                    dst.unlink()
                shutil.move(str(p), str(dst))
            pred = d.parent / "predictions" / f"{stem}.json"
            if pred.exists():
                (trash / "predictions").mkdir(exist_ok=True)
                dstp = trash / "predictions" / pred.name
                if dstp.exists():
                    dstp.unlink()
                shutil.move(str(pred), str(dstp))
            moved += 1
    return {"ok": True, "deleted": moved, "not_found": missing, "trash": str(trash)}


@app.get("/api/project/status")
def api_project_status(folder: str = Query(...)):
    """Per-status page counts for a project's annotation folder — the dashboard
    progress board and the editor's 'next unreviewed page' both read this."""
    d = _resolve_folder(folder)
    counts = {"predicted": 0, "corrected": 0, "verified": 0, "problem": 0, "skip": 0}
    pages = []
    for jf in sorted(d.glob("*.json"), key=lambda p: _page_sort_key(p.stem)):
        if jf.name.endswith(_RULES_FILENAME):
            continue
        try:
            flags = (json.loads(jf.read_text(encoding="utf-8")).get("flags") or {})
        except Exception:
            flags = {}
        st = flags.get("status") or "predicted"
        if st not in counts:
            st = "predicted"
        counts[st] += 1
        pages.append({"stem": jf.stem, "status": st,
                      "assignee": flags.get("assignee")})
    # "skip" (clutter) is excluded from the work total — it is not part of the
    # dataset; the dashboard shows it as its own bar. total_work drives the
    # "how much is left" framing so clutter doesn't inflate the denominator.
    return {"counts": counts, "total": sum(counts.values()),
            "total_work": sum(counts.values()) - counts["skip"], "pages": pages}


# ---------------------------------------------------------------------------
# P1 — review queue. A project-wide, frequency/severity-ranked list of suspect
# UNITS (a cell, or one internal row) so review is "fix the flagged, ignore the
# rest". Signals are all computable from the page JSON (no API): OCR≠LLM
# disagreement, numeric column outliers, unresolved authority, unverified.
# ---------------------------------------------------------------------------

def _norm_txt(t: str) -> str:
    return re.sub(r"\s+", " ", (t or "")).strip().lower()


def _parse_num(t: str):
    """Parse a Hungarian-style number ('1.446' = 1446, '1 234' = 1234)."""
    s = re.sub(r"[.\s ]", "", (t or "").strip())
    if re.fullmatch(r"-?\d+", s):
        try:
            return int(s)
        except ValueError:
            return None
    return None


class ReviewQueueBody(BaseModel):
    stems:      List[str] = []
    pattern:    Optional[str] = None
    col_filter: Optional[str] = None
    signals:    List[str] = ["disagree", "outlier", "unverified"]
    layer:      str = "best_llm"
    limit:      int = 50000
    exclude_verified: bool = True     # skip pages already marked verified


@app.post("/api/review/queue")
def api_review_queue(folder: str = Query(...), body: ReviewQueueBody = ...):
    from collections import defaultdict
    d = _resolve_folder(folder)
    pages = _auth_select_pages(d, body.stems, body.pattern)
    col_allowed = _auth_col_pred(body.col_filter)
    sig = set(body.signals or [])
    items = []

    # severity weight per signal → ranks the queue (higher = worse, shown first)
    W = {"rule": 5, "disagree": 4, "outlier": 3, "unresolved": 2, "unverified": 1}

    def best_of(human, ocr, llm, pdf):
        h, o, l, p = (human or "").strip(), (ocr or "").strip(), \
                     (llm or "").strip(), (pdf or "").strip()
        if body.layer == "ocr":  return o or h or l
        if body.layer == "llm":  return l or h or o
        return h or l or o or p

    for stem in pages:
        jf = d / f"{stem}.json"
        if not jf.exists():
            continue
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        _pstatus = (data.get("flags") or {}).get("status")
        if _pstatus == "skip":                       # skip pages are never reviewed
            continue
        if body.exclude_verified and _pstatus == "verified":
            continue
        shapes = data.get("shapes", [])

        # gather numeric values per (table, col) for outlier detection
        colvals = defaultdict(list)     # (table, col) -> [(value, ref)]

        def consider(i, sh, row_n, human, ocr, llm, pdf, y0=None, y1=None):
            # A human value = resolved. Accepting/typing in the review strip
            # writes Human, so a reviewed unit must never come back — even if
            # OCR≠LLM still differ or it's a numeric outlier.
            if (human or "").strip():
                return
            o, l = _norm_txt(ocr), _norm_txt(llm)
            best = best_of(human, ocr, llm, pdf)
            reasons = []
            if "disagree" in sig and o and l and o != l:
                reasons.append("OCR≠LLM")
            if "unverified" in sig and best:
                reasons.append("unverified")
            unit = {"stem": stem, "idx": i, "row": row_n, "best": best,
                    "y0": y0, "y1": y1,
                    "col": sh.get("super_column"), "table": sh.get("table") or 0}
            if reasons:
                sev = max(W.get(_reason_key(r), 1) for r in reasons)
                items.append({**unit, "why": ", ".join(reasons), "sev": sev})
            # collect numbers for the outlier pass (unverified cells only)
            if "outlier" in sig and sh.get("super_column") is not None:
                v = _parse_num(best)
                if v is not None:
                    colvals[(sh.get("table") or 0, int(sh["super_column"]))].append(
                        (v, {**unit, "why": "numeric outlier"}))

        for i, sh in enumerate(shapes):
            sc = sh.get("super_column")
            if sc is not None and not col_allowed(int(sc)):
                continue
            # unresolved-authority: in a column that HAS an authority mapping
            rows = (sh.get("row_struct") or {}).get("rows") or []
            if rows:
                for r in rows:
                    if r.get("blank"):
                        continue      # structural blanks never enter the queue
                    consider(i, sh, r.get("n"), r.get("human"), r.get("ocr"),
                             r.get("llm"), r.get("pdf"), r.get("y0"), r.get("y1"))
            elif not sh.get("blank"):
                consider(i, sh, None,
                         (sh.get("human_output") or {}).get("human_corrected_text"),
                         ((sh.get("tesseract_output") or {}).get("ocr_text") or
                          (sh.get("easyocr_output") or {}).get("ocr_text")),
                         (sh.get("openai_output") or {}).get("response"),
                         sh.get("pdf_text"))

        # outliers: values > 3 MADs from the column median
        for (_t, _c), vals in colvals.items():
            if len(vals) < 5:
                continue
            nums = sorted(v for v, _ in vals)
            med = nums[len(nums) // 2]
            devs = sorted(abs(v - med) for v in nums)
            mad = devs[len(devs) // 2] or 1
            for v, ref in vals:
                if abs(v - med) > 6 * mad and abs(v - med) > 10:
                    items.append({**ref, "sev": W["outlier"],
                                  "extra": f"{v} vs median {med}"})

    # de-dup (a unit can trip several signals), keep the highest severity
    best_by_key = {}
    for it in items:
        k = (it["stem"], it["idx"], it["row"])
        if k not in best_by_key or it["sev"] > best_by_key[k]["sev"]:
            best_by_key[k] = it
    ranked = sorted(best_by_key.values(), key=lambda x: -x["sev"])[:body.limit]
    return {"queue": ranked, "total": len(best_by_key), "pages": len(pages)}


def _reason_key(reason: str) -> str:
    return {"OCR≠LLM": "disagree", "unverified": "unverified",
            "numeric outlier": "outlier"}.get(reason, "unverified")


class ReviewAcceptBody(BaseModel):
    stem:  str
    idx:   int
    row:   Optional[int] = None      # internal row number (1-based), None = whole cell
    value: str = ""
    restore_blank: Optional[bool] = None   # set → explicit write (undo path),
                                           # None → empty value marks blank


@app.post("/api/review/accept")
def api_review_accept(folder: str = Query(...), body: ReviewAcceptBody = ...):
    """The single source of truth for a review decision (desktop strip and the
    mobile page both use it). Writes the value to the Human layer; an EMPTY
    value marks the unit a structural blank so it never re-enters the queue.
    Returns the previous state so clients can implement undo (re-post it with
    restore_blank set)."""
    d  = _resolve_folder(folder)
    jf = d / f"{body.stem}.json"
    if not jf.exists():
        raise HTTPException(status_code=404, detail=f"JSON not found: {jf}")
    with _SHAPE_MERGE_LOCK:
        data = json.loads(jf.read_text(encoding="utf-8"))
        shapes = data.get("shapes", [])
        if body.idx < 0 or body.idx >= len(shapes):
            raise HTTPException(status_code=400, detail="Shape index out of range")
        shape = shapes[body.idx]
        is_empty = not body.value.strip()
        make_blank = body.restore_blank if body.restore_blank is not None else is_empty

        if body.row is not None:
            rows = (shape.get("row_struct") or {}).get("rows") or []
            r = next((x for x in rows if x.get("n") == body.row), None)
            if r is None:
                raise HTTPException(status_code=400, detail=f"Row {body.row} not found")
            prev = {"human": r.get("human") or "", "blank": bool(r.get("blank"))}
            r["human"] = body.value
            if make_blank:
                r["blank"] = True
            else:
                r.pop("blank", None)
            _sync_flat_from_rows(shape)
        else:
            prev = {"human": (shape.get("human_output") or {}).get("human_corrected_text") or "",
                    "blank": bool(shape.get("blank"))}
            shape.setdefault("human_output", {})["human_corrected_text"] = body.value
            if make_blank:
                shape["blank"] = True
            else:
                shape.pop("blank", None)
            _distribute_flat_to_rows(shape, "human", body.value)
        _write_json(jf, data)
    return {"ok": True, "blank": bool(make_blank), "prev": prev}


@app.post("/api/page/shape/llm")
def api_llm_cell(
    folder:     str  = Query(...),
    stem:       str  = Query(...),
    idx:        int  = Query(...),
    model:      str  = Query("gpt-4o-mini"),
    mode:       str  = Query("image", description="image | image+ocr | ocr | linebyline"),
    use_shadow: bool = Query(False, description="Use OCR shadow (line-erased) image instead of original"),
    dry_run:    bool = Query(False, description="Return result without writing to JSON (for testing)"),
    cached:     bool = Query(True, description="Reuse an identical past answer from the local cache"),
    body:       LlmRequest = ...,
):
    """Send a cell to an LLM and store the result in the page JSON."""
    import os, base64, io, datetime
    from PIL import Image as PILImage

    d        = _resolve_folder(folder)
    jf       = d / f"{stem}.json"
    img_path = _find_image(d, stem)

    if not jf.exists():
        raise HTTPException(status_code=404, detail="JSON not found")
    if img_path is None and mode in ("image", "image+ocr"):
        raise HTTPException(status_code=404, detail="Image not found")

    data   = json.loads(jf.read_text(encoding="utf-8"))
    shapes = data.get("shapes", [])
    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail="Shape index out of range")

    shape = shapes[idx]
    pts   = shape["points"]
    xs    = [p[0] for p in pts]; ys = [p[1] for p in pts]
    x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)

    # Build the message content
    content: list = []

    if mode in ("image", "image+ocr"):
        if use_shadow:
            img = _get_shadow_page(folder, stem, img_path).convert("RGB")
        else:
            img = PILImage.open(str(img_path)).convert("RGB")
        w, h = img.size
        pad  = 4
        crop = img.crop((
            max(0, int(x1) - pad), max(0, int(y1) - pad),
            min(w, int(x2) + pad), min(h, int(y2) + pad),
        ))
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=92)
        b64 = base64.b64encode(buf.getvalue()).decode()
        content.append({
            "type":      "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "high"},
        })

    prompt_text = body.prompt
    if mode == "image+ocr":
        ocr_text = shape.get("tesseract_output", {}).get("ocr_text", "")
        if ocr_text:
            prompt_text = f"{body.prompt}\n\nOCR text:\n{ocr_text}"
    elif mode == "ocr":
        ocr_text = shape.get("tesseract_output", {}).get("ocr_text", "")
        prompt_text = f"{body.prompt}\n\n{ocr_text}"

    content.append({"type": "text", "text": prompt_text})

    # For text-only mode, skip the content list and use a plain string
    if mode == "ocr":
        messages = [{"role": "user", "content": prompt_text}]
    else:
        messages = [{"role": "user", "content": content}]

    print(f"[LLM] model={model} mode={mode} dry_run={dry_run} "
          f"prompt={prompt_text!r}", flush=True)

    json_mode = bool(body.json_schema)
    use_cache = cached and not dry_run
    if json_mode and not dry_run:
        # one object per box: a field that is already there from another
        # schema is a clash — refused before the model is called
        from app import structured as _st
        _cl = _st.clashes(shape.get("structured"), body.schema_name, _st.schema_fields(body.json_schema))
        if _cl:
            raise HTTPException(status_code=409, detail=_clash_detail(
                [{"id": f"{stem}#{idx}", "clashes": _cl}], "box"))
    try:
        client = _make_llm_client(model)
        if json_mode:
            response = _llm_complete_json(client, model, messages, 2048,
                                          body.json_schema, body.schema_name or "record",
                                          use_cache=use_cache)
        else:
            # temperature 0.2 for classic models — a tiny bit of freedom to
            # self-correct; reasoning models ignore temperature (see _llm_complete)
            response = _llm_complete(client, model, messages, 1024, temperature=0.2,
                                     use_cache=use_cache)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc))

    from_cache  = bool(getattr(response, "cached", False))
    raw_content = response.choices[0].message.content
    result      = (raw_content or "").strip()
    tokens_in   = response.usage.prompt_tokens     if response.usage else 0
    tokens_out  = response.usage.completion_tokens if response.usage else 0
    print(f"[LLM] result={result!r}  tokens={tokens_in}→{tokens_out}"
          + ("  (cache hit)" if from_cache else ""), flush=True)
    timestamp = datetime.datetime.utcnow().isoformat() + "Z"

    # ── JSON / structured mode: parse and store on shape["structured"] ───────
    if json_mode:
        try:
            parsed = json.loads(result)
        except Exception as exc:
            raise HTTPException(status_code=503,
                detail=f"LLM did not return valid JSON: {exc}. Raw: {result[:200]}")
        stored = None
        if not dry_run:
            # folded into the box's ONE object (other schemas' fields and
            # hand-edited fields stay); read fresh under the merge lock so
            # parallel runs on the same page do not clobber each other
            from app import structured as _st
            try:
                stored = _fold_structured(jf, idx, parsed, body.schema_name, model, timestamp)
            except _st.FieldClash as e:
                raise HTTPException(status_code=409, detail=_clash_detail(
                    [{"id": f"{stem}#{idx}", "clashes": e.clashes}], "box"))
            except ValueError as e:
                raise HTTPException(status_code=503, detail=f"LLM did not return a JSON object: {e}")
        return {"structured": parsed, "stored": stored, "schema_name": body.schema_name,
                "model": model, "mode": mode, "timestamp": timestamp,
                "tokens_in": tokens_in, "tokens_out": tokens_out,
                "cached": from_cache}

    if not dry_run:
        shape["openai_output"] = {
            "response":  result,
            "model":     model,
            "mode":      mode,
            "timestamp": timestamp,
        }
        _distribute_flat_to_rows(shape, "llm", result)
        fields = {"openai_output": shape["openai_output"]}
        if shape.get("row_struct"):
            fields["row_struct"] = shape["row_struct"]
        _merge_shape_fields(jf, idx, fields)

    return {"response": result, "model": model, "mode": mode,
            "timestamp": timestamp, "prompt_sent": prompt_text,
            "tokens_in": tokens_in, "tokens_out": tokens_out,
            "cached": from_cache}


@app.post("/api/page/shape/llm/linebyline")
async def api_llm_linebyline(
    folder:      str  = Query(...),
    stem:        str  = Query(...),
    idx:         int  = Query(...),
    model:       str  = Query("gpt-4o-mini"),
    cell_height: int  = Query(28, description="Expected height of one text row in pixels"),
    use_shadow:  bool = Query(False, description="Use OCR shadow (line-erased) image instead of original"),
    dry_run:     bool = Query(False, description="Return result without writing to JSON (for testing)"),
    cached:      bool = Query(True, description="Reuse identical past answers from the local cache"),
    payload:     str  = Query("image", description="What the model sees per row: image | ocr | image+ocr"),
    rows_source: str  = Query("auto", description="Row bands: existing (fail if none) | detect (always re-detect) | auto (existing else detect)"),
    body:        LlmRequest = ...,
):
    """
    Per-internal-row LLM: slice the cell into rows and send each row to the
    LLM individually, streaming results as SSE.  `payload` picks what the
    model sees (row image, that row's OCR text, or both); `rows_source` picks
    where the bands come from (the cell's stored structure or fresh pixel
    detection).

    SSE message types:
      {"type": "lines_detected", "count": N, "lines": [[top,bottom], ...]}
      {"type": "row_result",     "row": i,  "text": "...", "top": t, "bottom": b}
      {"type": "done",           "response": "...", "model": "...", "timestamp": "..."}
    """
    import os, asyncio, base64, io as _io, datetime, concurrent.futures
    import json as _json
    from PIL import Image as PILImage

    d        = _resolve_folder(folder)
    jf       = d / f"{stem}.json"
    img_path = _find_image(d, stem)

    if not jf.exists():
        raise HTTPException(status_code=404, detail="JSON not found")
    if img_path is None:
        raise HTTPException(status_code=404, detail="Image not found")

    data_doc = json.loads(jf.read_text(encoding="utf-8"))
    shapes   = data_doc.get("shapes", [])
    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail="Shape index out of range")

    shape = shapes[idx]
    pts   = shape["points"]
    xs    = [p[0] for p in pts]; ys = [p[1] for p in pts]
    x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)

    if use_shadow:
        full_img = _get_shadow_page(folder, stem, img_path).convert("RGB")
    else:
        full_img = PILImage.open(str(img_path)).convert("RGB")
    iw, ih   = full_img.size
    pad      = 4
    crop     = full_img.crop((
        max(0, int(x1) - pad), max(0, int(y1) - pad),
        min(iw, int(x2) + pad), min(ih, int(y2) + pad),
    ))

    crop_top = max(0, int(y1) - pad)
    existing = _existing_row_bands_rel(shape, crop_top, crop.height)
    if rows_source == "existing":
        if not existing:
            raise HTTPException(status_code=400,
                detail="This cell has no internal row structure — pick "
                       "'re-detect rows' or create the structure first")
        rows = existing
    elif rows_source == "detect":
        rows = _detect_text_rows(crop, cell_height)
    else:                                   # auto: existing, else detect
        rows = existing or _detect_text_rows(crop, cell_height)
    # per-row OCR text is only meaningful when the bands ARE the structure's
    # rows (index-aligned); freshly detected bands have no per-row OCR
    row_ocr = ([(r.get("ocr") or "") for r in
                (shape.get("row_struct") or {}).get("rows") or []]
               if (existing and rows is existing) else [])
    prompt_text = body.prompt
    # Create the client BEFORE streaming starts: a missing API key / endpoint
    # becomes a clean HTTP 500 the editor can display, not a dead SSE stream.
    client = _make_llm_client(model)

    def gen():
        yield _json.dumps({"type": "lines_detected", "count": len(rows),
                           "lines": [list(r) for r in rows]})

        print(f"[LLM/linebyline] model={model} rows={len(rows)} payload={payload} "
              f"rows_source={rows_source} dry_run={dry_run} "
              f"prompt={prompt_text!r}", flush=True)

        line_responses: list[str] = []

        for i, (top, bottom) in enumerate(rows):
            txt = prompt_text
            if payload in ("ocr", "image+ocr"):
                txt = f"{prompt_text}\n\nOCR text:\n{row_ocr[i] if i < len(row_ocr) else ''}"
            content = [{"type": "text", "text": txt}]
            if payload in ("image", "image+ocr"):
                # Add a few pixels of vertical breathing room so ascenders /
                # descenders aren't clipped, then upscale very small rows so
                # the LLM can read digits reliably.
                row_pad = max(4, cell_height // 6)
                rt = max(0, top    - row_pad)
                rb = min(crop.height, bottom + row_pad)
                row_img = crop.crop((0, rt, crop.width, rb))
                if row_img.height < 48:
                    scale   = 48 / row_img.height
                    row_img = row_img.resize(
                        (int(row_img.width * scale), 48), PILImage.LANCZOS
                    )
                buf = _io.BytesIO()
                row_img.save(buf, format="JPEG", quality=92)
                b64 = base64.b64encode(buf.getvalue()).decode()
                content.append({"type": "image_url",
                                "image_url": {"url": f"data:image/jpeg;base64,{b64}",
                                              "detail": "high"}})

            messages = ([{"role": "user", "content": txt}] if payload == "ocr"
                        else [{"role": "user", "content": content}])
            try:
                resp = _llm_complete(client, model, messages, 64,
                                     use_cache=(cached and not dry_run))
                text = (resp.choices[0].message.content or "").strip()
            except Exception as exc:
                text = f"[error: {exc}]"

            line_responses.append(text)
            yield _json.dumps({"type": "row_result", "row": i, "text": text,
                               "top": top, "bottom": bottom})

        combined  = "\n".join(line_responses)
        timestamp = datetime.datetime.utcnow().isoformat() + "Z"

        if not dry_run:
            _apply_layer_rows(shape, [(t + crop_top, b + crop_top) for t, b in rows],
                              "llm", line_responses, "linebyline")
            shape["openai_output"] = {
                "response":       combined,
                "model":          model,
                "mode":           "linebyline",
                "timestamp":      timestamp,
                "lines_detected": len(rows),
            }
            fields = {"openai_output": shape["openai_output"]}
            if shape.get("row_struct"):
                fields["row_struct"] = shape["row_struct"]
            _merge_shape_fields(jf, idx, fields)   # parallel-safe per-shape write

        yield _json.dumps({"type": "done", "response": combined,
                           "model": model, "timestamp": timestamp,
                           "prompt_sent": prompt_text})

    # Stream the sync generator as SSE
    async def event_gen():
        loop = asyncio.get_event_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            it = iter(gen())
            while True:
                item = await loop.run_in_executor(pool, _safe_next, it)
                if item is _SSE_DONE:
                    break
                yield f"data: {item}\n\n"

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/page/shape/llm/anchored")
async def api_llm_anchored(
    folder:     str  = Query(...),
    stem:       str  = Query(...),
    idx:        int  = Query(...),
    n_rows:     int  = Query(...),
    model:      str  = Query("gpt-4o-mini"),
    use_shadow: bool = Query(False),
    ref_idx:    int  = Query(-1, description="Project this shape's row_struct bands instead of the histogram split"),
    cached:     bool = Query(True, description="Reuse identical past answers from the local cache"),
    body:       LlmRequest = ...,
):
    """
    LLM anchored: same SSE format as /llm/linebyline but uses forced n_rows
    split (histogram valley search) instead of auto-detecting row count.
    """
    import os, asyncio, base64, io as _io, datetime, concurrent.futures
    import json as _json
    from PIL import Image as PILImage

    d        = _resolve_folder(folder)
    jf       = d / f"{stem}.json"
    img_path = _find_image(d, stem)

    if not jf.exists():
        raise HTTPException(status_code=404, detail="JSON not found")
    if img_path is None:
        raise HTTPException(status_code=404, detail="Image not found")

    data_doc = json.loads(jf.read_text(encoding="utf-8"))
    shapes   = data_doc.get("shapes", [])
    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail="Shape index out of range")

    shape = shapes[idx]
    pts   = shape["points"]
    xs    = [p[0] for p in pts]; ys = [p[1] for p in pts]
    x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)

    if use_shadow:
        full_img = _get_shadow_page(folder, stem, img_path).convert("RGB")
    else:
        full_img = PILImage.open(str(img_path)).convert("RGB")
    iw, ih = full_img.size
    pad    = 4
    crop   = full_img.crop((
        max(0, int(x1) - pad), max(0, int(y1) - pad),
        min(iw, int(x2) + pad), min(ih, int(y2) + pad),
    ))

    crop_top  = max(0, int(y1) - pad)
    projected = (_project_ref_bands(shapes[ref_idx], crop_top, crop.height, y1, y2)
                 if 0 <= ref_idx < len(shapes) else None)
    existing  = _existing_row_bands_rel(shape, crop_top, crop.height)
    rows        = projected or (existing if (existing and len(existing) == n_rows)
                                else _split_into_n_rows(crop, n_rows))
    prompt_text = body.prompt

    # Fail before the stream starts if the model's API isn't configured.
    client = _make_llm_client(model)

    def gen():
        yield _json.dumps({"type": "lines_detected", "count": len(rows),
                           "lines": [list(r) for r in rows]})

        line_responses: list[str] = []

        for i, (top, bottom) in enumerate(rows):
            row_pad = max(4, (bottom - top) // 6)
            rt = max(0, top    - row_pad)
            rb = min(crop.height, bottom + row_pad)
            row_img = crop.crop((0, rt, crop.width, rb))
            if row_img.height < 48:
                scale   = 48 / max(1, row_img.height)
                row_img = row_img.resize(
                    (max(1, int(row_img.width * scale)), 48), PILImage.LANCZOS
                )
            buf = _io.BytesIO()
            row_img.save(buf, format="JPEG", quality=92)
            b64 = base64.b64encode(buf.getvalue()).decode()

            messages = [{"role": "user", "content": [
                {"type": "text",      "text": prompt_text},
                {"type": "image_url", "image_url": {
                    "url": f"data:image/jpeg;base64,{b64}", "detail": "high"}},
            ]}]
            try:
                resp = _llm_complete(client, model, messages, 64, use_cache=cached)
                text = (resp.choices[0].message.content or "").strip()
            except Exception as exc:
                text = f"[error: {exc}]"

            line_responses.append(text)
            yield _json.dumps({"type": "row_result", "row": i, "text": text,
                               "top": top, "bottom": bottom})

        combined  = "\n".join(line_responses)
        timestamp = datetime.datetime.utcnow().isoformat() + "Z"
        _apply_layer_rows(shape, [(t + crop_top, b + crop_top) for t, b in rows],
                          "llm", line_responses, "anchored",
                          force_boxes=projected is not None)
        shape["openai_output"] = {
            "response":       combined,
            "model":          model,
            "mode":           "anchored",
            "timestamp":      timestamp,
            "lines_detected": len(rows),
        }
        fields = {"openai_output": shape["openai_output"]}
        if shape.get("row_struct"):
            fields["row_struct"] = shape["row_struct"]
        _merge_shape_fields(jf, idx, fields)   # parallel-safe per-shape write
        yield _json.dumps({"type": "done", "response": combined,
                           "model": model, "timestamp": timestamp})

    async def event_gen():
        loop = asyncio.get_event_loop()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            it = iter(gen())
            while True:
                item = await loop.run_in_executor(pool, _safe_next, it)
                if item is _SSE_DONE:
                    break
                yield f"data: {item}\n\n"

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# Routes — project management
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Routes — Notes (dashboard → Notes): topics of timestamped notes, app/notes.py
# ---------------------------------------------------------------------------

class NoteTopicBody(BaseModel):
    title: str


class NoteBody(BaseModel):
    text: str


def _notes_call(fn, *args):
    from app import notes as _notes
    try:
        return fn(*args)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=f"not found: {e.args[0] if e.args else e}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/notes")
def api_notes_topics():
    """Every topic with its note count and last change."""
    from app import notes as _notes
    return {"topics": _notes.list_topics(), "path": str(_notes.NOTES_PATH)}


@app.post("/api/notes")
def api_notes_add_topic(body: NoteTopicBody):
    from app import notes as _notes
    return {"ok": True, "topic": _notes_call(_notes.add_topic, body.title)}


@app.get("/api/notes/{tid}")
def api_notes_topic(tid: str):
    """One topic with its notes, newest first."""
    from app import notes as _notes
    return {"topic": _notes_call(_notes.get_topic, tid)}


@app.patch("/api/notes/{tid}")
def api_notes_rename_topic(tid: str, body: NoteTopicBody):
    from app import notes as _notes
    return {"ok": True, "topic": _notes_call(_notes.rename_topic, tid, body.title)}


@app.delete("/api/notes/{tid}")
def api_notes_delete_topic(tid: str):
    from app import notes as _notes
    return {"ok": True, "notes_removed": _notes_call(_notes.delete_topic, tid)}


@app.post("/api/notes/{tid}/notes")
def api_notes_add(tid: str, body: NoteBody):
    from app import notes as _notes
    return {"ok": True, "note": _notes_call(_notes.add_note, tid, body.text)}


@app.patch("/api/notes/{tid}/notes/{nid}")
def api_notes_edit(tid: str, nid: str, body: NoteBody):
    from app import notes as _notes
    return {"ok": True, "note": _notes_call(_notes.edit_note, tid, nid, body.text)}


@app.delete("/api/notes/{tid}/notes/{nid}")
def api_notes_delete(tid: str, nid: str):
    from app import notes as _notes
    _notes_call(_notes.delete_note, tid, nid)
    return {"ok": True}


@app.get("/api/projects")
def api_list_projects():
    """Every project, each with the caller's `role` in it and the names of
    the people it is `assigned` to. A project the caller may not open (role
    "none") is still listed."""
    u = _identity.current()
    out = list_projects()
    people = _identity.people_names()
    for p in out:
        p["role"] = _identity.role_of(u, p["name"])
        p["assigned"] = [people[e]["name"] for e in p.pop("assigned_to", []) if e in people]
    return {"projects": out}


@app.get("/api/project/{name}")
def api_get_project(name: str):
    try:
        cfg   = load_config(name)
        state = load_pipeline(name)
        pdir  = project_dir(name)
        ann   = pdir / "annotations"
        n_json = len(list(ann.glob("*.json"))) if ann.exists() else 0
        n_img  = len(list(ann.glob("*.png")) + list(ann.glob("*.jpg"))) if ann.exists() else 0
        return {
            "config":  cfg,
            "pipeline": state,
            "stats":   {"json": n_json, "images": n_img},
            "stages":  stages_for(cfg["type"]),
            "trained_labels": _trained_labels(name),
            "annotations_path": str(ann),
        }
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))


class ConfigUpdate(BaseModel):
    server: Optional[dict] = None
    llm:    Optional[dict] = None
    labels: Optional[list] = None
    server_profile: Optional[str] = None   # "" clears (back to inline/custom)
    # §H8: "page" | "within:<label>"; "" or "page" clears (whole-page default)
    detection_scope: Optional[str] = None
    # §H5 record chaining: the label records are built from ("" clears) and
    # the column layout for reading order ("auto" | 1 | 2; "auto"/"" clears)
    record_label:   Optional[str] = None
    layout_columns: Optional[str] = None
    # fragment derivation (app/fragments.py): {label: start | stop | ignore};
    # the whole mapping is replaced ("" / missing role = no role; {} clears)
    record_roles:   Optional[dict] = None
    # records from lattice rows (13 §6): dataset declaration names whose rows
    # are the project's records; [] clears (back to the label sweep)
    record_datasets: Optional[list] = None
    # "census" | "ledger" (13 §6b); "" / "census" clears
    record_source_kind: Optional[str] = None
    # PDF import resolution (app/page_import.py): render_scale = number or
    # "native" ("" / 2.0 clears → default); render_longest_px = int (0 / ""
    # clears; wins over render_scale when set)
    render_scale:      Optional[object] = None
    render_longest_px: Optional[object] = None
    # dashboard: free-text project notes ("" clears) and tags (list of short
    # strings — trimmed, blanks dropped, de-duplicated; [] clears)
    notes: Optional[str]  = None
    tags:  Optional[list] = None
    # Record-level entity resolution (13 §2): the authority file records of
    # this project resolve against, and the year the source describes
    # (slices are keyed on it). "" / null clear.
    record_authority: Optional[str] = None
    source_year:      Optional[object] = None
    # P13: the model's classes, a subset of labels ([] or the whole palette
    # clears → every label is a class); further projects whose pages train
    # with this one's, and projects only scored (held out) — [] clears
    train_labels:     Optional[list] = None
    training_sources: Optional[list] = None
    eval_projects:    Optional[list] = None


@app.patch("/api/project/{name}/config")
def api_update_config(name: str, body: ConfigUpdate):
    from app import records as _records
    from app import fragments as _fragments
    try:
        cfg  = load_config(name)
        pdir = project_dir(name)
        if body.record_label is not None:
            lbl = body.record_label.strip()
            if not lbl:
                cfg.pop("record_label", None)
            else:
                if lbl not in (cfg.get("labels") or []):
                    raise HTTPException(status_code=400,
                                        detail=f"record_label {lbl!r} is not a label of "
                                               f"project '{name}' (labels: {cfg.get('labels')})")
                cfg["record_label"] = lbl
                if (cfg.get("record_roles") or {}).get(lbl):
                    cfg["record_roles"].pop(lbl, None)   # the output label carries no role
        if body.record_roles is not None:
            try:
                roles = _fragments.normalize_roles(body.record_roles, cfg.get("labels") or [],
                                                   _records.record_label_for(cfg))
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
            if roles:
                cfg["record_roles"] = roles
            else:
                cfg.pop("record_roles", None)
        if body.record_datasets is not None:
            names = [str(x).strip() for x in body.record_datasets if str(x).strip()]
            ddir = pdir / "datasets"
            missing = [n for n in names if not (ddir / f"{n}.dataset.json").exists()]
            if missing:
                raise HTTPException(status_code=400,
                                    detail=f"no such dataset declaration in project '{name}': {missing}")
            if names:
                cfg["record_datasets"] = names
            else:
                cfg.pop("record_datasets", None)
        if body.record_source_kind is not None:
            kind = body.record_source_kind.strip().lower()
            if kind not in ("", "census", "ledger"):
                raise HTTPException(status_code=400, detail="record_source_kind must be census or ledger")
            if kind == "ledger":
                cfg["record_source_kind"] = "ledger"
            else:
                cfg.pop("record_source_kind", None)
        if body.layout_columns is not None:
            try:
                mode = _records.normalize_layout(body.layout_columns)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
            if mode == "auto":
                cfg.pop("layout_columns", None)
            else:
                cfg["layout_columns"] = mode
        if body.server_profile is not None:
            if body.server_profile == "":
                cfg.pop("server_profile", None)
            else:
                cfg["server_profile"] = body.server_profile
        if body.detection_scope is not None:
            s = _resolve_scope(cfg, body.detection_scope)
            if s == "page":
                cfg.pop("detection_scope", None)
            else:
                cfg["detection_scope"] = s
        if body.server is not None:
            cfg["server"] = {**cfg.get("server", {}), **body.server}
        if body.llm is not None:
            cfg["llm"] = {**cfg.get("llm", {}), **body.llm}
        if body.labels is not None:
            cfg["labels"] = body.labels
        if body.train_labels is not None:
            palette = list(cfg.get("labels") or [])
            unknown = [l for l in body.train_labels if l not in palette]
            if unknown:
                raise HTTPException(status_code=400,
                                    detail=f"train_labels {unknown} are not labels of "
                                           f"project '{name}' (labels: {palette})")
            picked = [l for l in palette if l in body.train_labels]
            if not picked or picked == palette:
                cfg.pop("train_labels", None)
            else:
                cfg["train_labels"] = picked
        for field in ("training_sources", "eval_projects"):
            value = getattr(body, field)
            if value is None:
                continue
            lst = _normalize_project_list(name, value, field)
            if lst:
                cfg[field] = lst
            else:
                cfg.pop(field, None)
        both = set(cfg.get("training_sources") or []) & set(cfg.get("eval_projects") or [])
        if both:
            raise HTTPException(status_code=400,
                                detail=f"{sorted(both)} cannot both train and be held out")
        if body.notes is not None:
            if body.notes.strip():
                cfg["notes"] = body.notes
            else:
                cfg.pop("notes", None)
        if body.record_authority is not None:
            ra = body.record_authority.strip()
            if not ra:
                cfg.pop("record_authority", None)
            else:
                if not (AUTHORITIES_DIR / ra).exists():
                    raise HTTPException(status_code=400, detail=f"Authority file not found: {ra}")
                cfg["record_authority"] = ra
        if body.source_year is not None:
            sy = body.source_year
            if sy in ("", None):
                cfg.pop("source_year", None)
            else:
                try:
                    cfg["source_year"] = int(str(sy).strip())
                except ValueError:
                    raise HTTPException(status_code=400, detail="source_year must be an integer year")
        if ((body.record_authority is not None or body.source_year is not None)
                and cfg.get("record_authority") and not isinstance(cfg.get("source_year"), int)):
            # a project tied to an authority always has its year: the records
            # it writes there are dated by it, and the authority's views list
            # the project under it
            raise HTTPException(status_code=400, detail=(
                "Set the source year first: a project that resolves against an authority needs the year of its source."
                if body.record_authority else
                f"This project resolves against {cfg['record_authority']}: its source year can be changed, not cleared "
                "(clear the authority first)."))
        if body.tags is not None:
            try:
                tags = normalize_tags(body.tags)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
            if tags:
                cfg["tags"] = tags
            else:
                cfg.pop("tags", None)
        if body.render_scale is not None or body.render_longest_px is not None:
            from app.page_import import normalize_render_settings, DEFAULT_SCALE
            rs = cfg.get("render_scale") if body.render_scale is None else body.render_scale
            lp = (cfg.get("render_longest_px") if body.render_longest_px is None
                  else body.render_longest_px)
            try:
                norm = normalize_render_settings(rs, lp)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
            cfg.pop("render_scale", None)
            cfg.pop("render_longest_px", None)
            if norm["mode"] == "longest":
                cfg["render_longest_px"] = norm["longest_px"]
            elif norm["mode"] == "native":
                cfg["render_scale"] = "native"
            elif abs(norm["scale"] - DEFAULT_SCALE) > 1e-9:
                cfg["render_scale"] = norm["scale"]
        _write_json(pdir / "config.json", cfg)   # atomic + Dropbox/AV retry
        return {"ok": True, "config": cfg}
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ── Who a project is assigned to ─────────────────────────────────────────────
# `assigned_to` in the project's config.json: the e-mails of people on this
# instance's list whose work the project is. Shown as a tag in the project
# list. A label, not a right — but assigning a person who has less than edit
# in the project gives them edit there (taking the assignment away leaves
# the role as it is).

def _assigned_view(cfg: dict, people: Optional[dict] = None) -> list:
    """The assigned people who are still on the people list."""
    people = _identity.people_names() if people is None else people
    return [{"id": e, "name": people[e]["name"]} for e in (cfg.get("assigned_to") or []) if e in people]


def _assigned_get_edit(project: str, emails) -> list:
    """Whoever of `emails` has less than edit in `project` gets edit.
    Returns those whose role was raised."""
    raised = []
    for e in emails:
        if _identity.ROLES.index(_identity.role_of_email(e, project)) < _identity.ROLES.index("edit"):
            _identity.set_role(e, project, "edit")
            raised.append(e)
    return raised


class AssignBody(BaseModel):
    people: list                       # e-mails; [] = assigned to nobody


@app.get("/api/project/{name}/assigned")
def api_project_assigned(name: str):
    """Who the project is assigned to. A manager of the project also gets
    `people`: everyone on the list who can be assigned."""
    try:
        cfg = load_config(name)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    people = _identity.people_names()
    out = {"assigned": _assigned_view(cfg, people)}
    if _identity.may(_identity.current(), name, "manage"):
        out["people"] = sorted(({"id": e, "name": p["name"]} for e, p in people.items() if not p["blocked"]),
                               key=lambda x: (x["name"].lower(), x["id"]))
    return out


@app.put("/api/project/{name}/assigned")
def api_project_assign(name: str, body: AssignBody):
    """Set who the project is assigned to (the whole list is replaced).
    A newly assigned person with less than edit in the project gets edit."""
    try:
        cfg = load_config(name)
        pdir = project_dir(name)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    people = _identity.people_names()
    before = [e for e in (cfg.get("assigned_to") or []) if e in people]
    want = []
    for e in body.people or []:
        e = str(e).strip().lower()
        if not e or e in want:
            continue
        if e not in people:
            raise HTTPException(status_code=400, detail=f"{e} is not on this instance's people list")
        if people[e]["blocked"] and e not in before:
            raise HTTPException(status_code=400, detail=f"{people[e]['name']} is blocked and cannot be assigned")
        want.append(e)
    if want:
        cfg["assigned_to"] = want
    else:
        cfg.pop("assigned_to", None)
    _write_json(pdir / "config.json", cfg)
    raised = _assigned_get_edit(name, [e for e in want if e not in before])
    _activity.note(assigned=want, gave_edit=raised or None)
    return {"ok": True, "assigned": _assigned_view(cfg, people),
            "gave_edit": [people[e]["name"] for e in raised]}


class NewProject(BaseModel):
    name:   str
    type:   str = "A"
    labels: list = []

@app.post("/api/project/new")
def api_new_project(body: NewProject):
    from app.pipeline import create_project
    try:
        pdir = create_project(body.name, body.type, body.labels)
        _made_project(pdir.name)
        return {"ok": True, "path": str(pdir)}
    except (FileExistsError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


class RenameProject(BaseModel):
    new_name: str

@app.post("/api/project/{name}/rename")
def api_rename_project(name: str, body: RenameProject):
    from app.pipeline import rename_project
    try:
        pdir = rename_project(name, body.new_name)
        _identity.rename_project(name, pdir.name)     # everybody's role moves along
        return {"ok": True, "name": pdir.name, "path": str(pdir)}
    except (FileNotFoundError, FileExistsError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except OSError as e:
        raise HTTPException(status_code=409,
            detail=f"Rename failed — is the folder open in another program? {e}")


@app.delete("/api/project/{name}")
def api_delete_project(name: str):
    """Soft delete: the folder moves to projects/_trash (recoverable)."""
    from app.pipeline import delete_project
    try:
        dst = delete_project(name)
        return {"ok": True, "trash": str(dst)}
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except OSError as e:
        raise HTTPException(status_code=409,
            detail=f"Delete failed — is the folder open in another program? {e}")


# ── Trash management (P9.6) — restore / purge without SSH ────────────────────

class TrashProjectBody(BaseModel):
    entry: str                       # folder name under projects/_trash

class TrashPagesBody(BaseModel):
    project: str
    stems:   Optional[List[str]] = None   # None in purge = empty whole trash


@app.get("/api/trash")
def api_trash_list():
    from app import trash
    from app.pipeline import PROJECTS_ROOT
    return trash.list_trash(PROJECTS_ROOT)


@app.post("/api/trash/restore-project")
def api_trash_restore_project(body: TrashProjectBody):
    from app import trash
    from app.pipeline import PROJECTS_ROOT
    try:
        name = trash.restore_project(PROJECTS_ROOT, body.entry)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except FileExistsError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"ok": True, "restored": name}


@app.post("/api/trash/restore-pages")
def api_trash_restore_pages(body: TrashPagesBody):
    from app import trash
    from app.pipeline import PROJECTS_ROOT
    if not body.stems:
        raise HTTPException(status_code=400, detail="No stems given")
    _require(body.project, "manage")
    _activity.note_project(body.project)
    try:
        result = trash.restore_pages(PROJECTS_ROOT, body.project, body.stems)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True, **result}


@app.post("/api/trash/purge-project")
def api_trash_purge_project(body: TrashProjectBody):
    from app import trash
    from app.pipeline import PROJECTS_ROOT
    try:
        freed = trash.purge_project(PROJECTS_ROOT, body.entry)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True, "bytes": freed}


@app.post("/api/trash/purge-pages")
def api_trash_purge_pages(body: TrashPagesBody):
    from app import trash
    from app.pipeline import PROJECTS_ROOT
    try:
        result = trash.purge_pages(PROJECTS_ROOT, body.project, body.stems)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True, **result}


class CloneProject(BaseModel):
    new_name: str

@app.post("/api/project/{name}/clone")
def api_clone_project(name: str, body: CloneProject):
    from app.pipeline import clone_project
    try:
        _require_any("manage")                        # a clone is a new project
        pdir = clone_project(name, body.new_name)
        _made_project(pdir.name)
        people = _identity.people_names()             # the copy keeps the assignment
        _assigned_get_edit(pdir.name, [e for e in (load_config(pdir.name).get("assigned_to") or [])
                                       if e in people and not people[e]["blocked"]])
        return {"ok": True, "path": str(pdir)}
    except (FileNotFoundError, FileExistsError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/project/{name}/advance")
def api_advance(name: str):
    try:
        new_stage = advance_stage(name)
        return {"ok": True, "stage": new_stage}
    except (FileNotFoundError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/project/{name}/set-stage")
def api_set_stage(name: str, stage: str = Query(...)):
    try:
        set_stage(name, stage)
        return {"ok": True, "stage": stage}
    except (FileNotFoundError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


# ---------------------------------------------------------------------------
# Docker container configuration
# ---------------------------------------------------------------------------
from app import docker_config as _docker_cfg_mod

def _docker_cfg() -> dict:
    return _docker_cfg_mod.load()

def _ns_suffix(host_path: str) -> str:
    """A stable, docker-safe suffix derived from the host workspace path a
    container will mount. Each distinct workspace gets its own container, so
    two users on the same GPU host (whose /workspace binds differ) never
    share — and can never clobber — one another's container. A short hash of
    the path (no directory names, to keep container names brand-clean).
    Empty path → no suffix (legacy single-user behavior)."""
    import hashlib
    host_path = (host_path or "").rstrip("/")
    if not host_path:
        return ""
    return hashlib.sha1(host_path.encode("utf-8")).hexdigest()[:10]

def _predict_workspace_root(srv: dict) -> str:
    """Host dir the predict container mounts as /workspace."""
    return (srv.get("predict_remote_path") or srv.get("remote_path") or "").rstrip("/")

def _predict_container(srv: dict | None = None) -> str:
    base = _docker_cfg()["predict_container"]
    sfx = _ns_suffix(_predict_workspace_root(srv)) if srv else ""
    return f"{base}_{sfx}" if sfx else base

def _train_container(srv: dict | None = None) -> str:
    base = _docker_cfg()["train_container"]
    sfx = _ns_suffix((srv.get("remote_path") or "").rstrip("/")) if srv else ""
    return f"{base}_{sfx}" if sfx else base

def _stop_container_gen(srv: dict, passphrase, container: str, tag: str, keep: bool):
    """Stop a Docker container after a job finishes, yielding SSE log lines.
    No-op when keep=True. Best-effort: failures are reported, not raised."""
    if keep:
        yield f"[{tag}] keep_container set — leaving '{container}' running."
        return
    from app import ssh_ops
    yield f"[{tag}] Job finished — stopping container '{container}'..."
    try:
        c = ssh_ops._client(srv["host"], srv["user"], srv["key_path"], passphrase)
        _, out, _ = c.exec_command(f"docker stop {container}")
        out.read()
        c.close()
        yield f"[{tag}] Container '{container}' stopped."
    except Exception as e:
        yield f"[{tag}] Could not stop container '{container}': {e}"


class DockerConfigBody(BaseModel):
    predict_container: Optional[str] = None
    train_container:   Optional[str] = None
    image_name:        Optional[str] = None


@app.get("/api/docker-config")
def api_get_docker_config():
    return _docker_cfg()


@app.post("/api/docker-config")
def api_set_docker_config(body: DockerConfigBody):
    update = {k: v for k, v in body.dict().items() if v is not None}
    return _docker_cfg_mod.save(update)


@app.get("/api/docker-config/status")
def api_docker_container_status(body: SshRequest = None,
                                passphrase: Optional[str] = Query(None)):
    """Check whether predict/train containers exist on the GPU server.
    Returns exists/running status for each. Requires a project with server cfg."""
    # Use the first server-configured project (list_projects() yields dicts).
    from app import ssh_ops
    names = _server_project_names()
    if not names:
        raise HTTPException(status_code=400, detail="Server not configured on any project")
    srv = _server_cfg(names[0])

    pw = passphrase or srv.get("passphrase") or ""
    result = {}
    for role, cname in [("predict", _predict_container(srv)),
                        ("train",   _train_container(srv))]:
        try:
            c = ssh_ops._client(srv["host"], srv["user"], srv["key_path"], pw)
            _, out, _ = c.exec_command(
                f"docker ps -a --filter name=^{cname}$ --format '{{{{.Status}}}}'"
            )
            status_str = out.read().decode().strip()
            c.close()
            if not status_str:
                result[role] = {"name": cname, "exists": False, "running": False}
            else:
                result[role] = {"name": cname, "exists": True,
                                "running": status_str.lower().startswith("up")}
        except Exception as e:
            result[role] = {"name": cname, "exists": None, "error": str(e)}
    return result


@app.post("/api/docker-config/build")
async def api_docker_build(passphrase: Optional[str] = Query(None),
                           role: str = Query("predict"),
                           project: Optional[str] = Query(None)):
    """Build the dedust-layout image on the GPU server and create the named
    container(s). role: 'predict' | 'train' | 'both'. If `project` is given the
    SSH connection uses that project's server config; otherwise the first
    server-configured project. Because container names/mounts are per-workspace,
    we create one container per DISTINCT workspace across all projects on the
    same host — so whichever project you later infer from, its container exists.
    Streams SSE log lines."""
    from app import ssh_ops
    import posixpath as pp

    names = _server_project_names()
    if not names:
        raise HTTPException(status_code=400, detail="Server not configured on any project")
    srv = _server_cfg(project) if project else _server_cfg(names[0])

    cfg      = _docker_cfg()
    image    = cfg["image_name"]
    pw       = passphrase or srv.get("passphrase") or ""

    # Read the local Dockerfile and upload it
    dockerfile_path = Path(__file__).parent.parent / "Dockerfile"
    if not dockerfile_path.exists():
        raise HTTPException(status_code=500, detail="Dockerfile not found in repo root")
    dockerfile_content = dockerfile_path.read_text(encoding="utf-8")

    # All server configs sharing this host — one container per distinct
    # workspace root so every project on the host is covered.
    host_srvs = []
    for nm in names:
        try:
            s = _server_cfg(nm)
        except HTTPException:
            continue
        if s.get("host") == srv["host"]:
            host_srvs.append(s)

    roles_to_build = []
    if role in ("predict", "both"):
        for r in sorted({_predict_workspace_root(s) for s in host_srvs
                         if _predict_workspace_root(s)}):
            roles_to_build.append(("predict", _predict_container({"predict_remote_path": r}), r))
    if role in ("train", "both"):
        for r in sorted({(s.get("remote_path") or "").rstrip("/") for s in host_srvs
                         if (s.get("remote_path") or "").strip()}):
            roles_to_build.append(("train", _train_container({"remote_path": r}), r))
    # Deduplicate — same name = only create once
    seen = set()
    roles_unique = []
    for r, n, ws in roles_to_build:
        if n not in seen:
            seen.add(n)
            roles_unique.append((r, n, ws))

    def build_gen():
        c = ssh_ops._client(srv["host"], srv["user"], srv["key_path"], pw)
        sftp = c.open_sftp()
        try:
            # Upload Dockerfile to server
            remote_df = "/tmp/dedust_Dockerfile"
            yield f"[docker] Uploading Dockerfile to {remote_df}..."
            with sftp.open(remote_df, "w") as f:
                f.write(dockerfile_content)
            sftp.close()

            # Build image
            yield f"[docker] Building image '{image}' (this can take 10-30 min)..."
            build_cmd = f"docker build -t {image} -f {remote_df} /tmp"
            yield from ssh_ops.stream_command(
                srv["host"], srv["user"], srv["key_path"], build_cmd, pw)

            # Create each new container, each bound to its own workspace root
            # (deterministic from config — no cross-container mount inheritance).
            for _role, cname, workspace_host in roles_unique:
                if not workspace_host:
                    yield (f"[docker] SKIP {_role}: no workspace path configured "
                           f"(set remote_path / predict_remote_path first).")
                    continue
                yield f"[docker] {_role} container '{cname}'  /workspace <- {workspace_host}"
                # Is it already there, and running?
                _, chk, _ = c.exec_command(
                    f"docker ps -a --filter name=^{cname}$ --format '{{{{.Status}}}}'"
                )
                existing = chk.read().decode().strip()
                if existing:
                    if existing.lower().startswith("up"):
                        yield f"[docker] Container '{cname}' is running — left as-is."
                        continue
                    # Stopped/exited: remove and recreate so it picks up the
                    # current mount + keep-alive config (self-healing rebuild).
                    yield f"[docker] Container '{cname}' exists but stopped — recreating."
                    _, rmo, rme = c.exec_command(f"docker rm {cname}")
                    rmo.read(); rme.read()
                yield f"[docker] Creating container '{cname}'..."
                # Keep-alive = a sentinel loop instead of `tail -f /dev/null`:
                # a job's last act can `touch /tmp/dedust_selfstop` and the
                # container stops ITSELF (a container cannot docker-stop itself
                # and PID 1 ignores in-namespace kill signals). This is what
                # frees the GPU even when the browser that launched the job is
                # long gone. The stale sentinel is cleared on every start.
                create_cmd = (
                    f"docker create --name {cname} --gpus all --shm-size=8g "
                    f"-v {workspace_host}:/workspace {image} "
                    f"bash -c 'rm -f /tmp/dedust_selfstop; "
                    f"while [ ! -f /tmp/dedust_selfstop ]; do sleep 5; done'"
                )
                _, co, ce = c.exec_command(create_cmd)
                out_txt = co.read().decode().strip()
                err_txt = ce.read().decode().strip()
                if out_txt:
                    yield f"[docker] Created: {out_txt[:64]}"
                if err_txt:
                    yield f"[docker] {err_txt}"

            yield "[docker] Done."
        finally:
            try:
                c.close()
            except Exception:
                pass

    return await _sse_stream(build_gen())


# ---------------------------------------------------------------------------
# Routes — SSH / server operations
# ---------------------------------------------------------------------------

def _server_project_names() -> list[str]:
    """Names of projects that have a usable server config. list_projects()
    returns summary DICTS, so callers must not pass those straight to
    _server_cfg (which expects a project name)."""
    names = []
    for p in list_projects():
        nm = p["name"] if isinstance(p, dict) else p
        try:
            _server_cfg(nm)
            names.append(nm)
        except HTTPException:
            continue
    return names


def _server_cfg(name: str) -> dict:
    """Resolve a project's GPU server settings.

    If the project references a named profile (config.json "server_profile"),
    the profile — defined per-instance in app/gpu_servers.json — wins entirely;
    the same logical server needs different key paths from different machines,
    so profiles are resolved on the instance that executes the job. Projects
    without a profile keep the legacy inline server block. A profile may carry
    a stored key passphrase; endpoints use it when the request has none."""
    from app import gpu_profiles
    cfg = load_config(name)
    profile_name = cfg.get("server_profile")
    if profile_name:
        srv = gpu_profiles.get(profile_name)
        if srv is None:
            raise HTTPException(
                status_code=400,
                detail=(f"GPU profile '{profile_name}' is not defined on this "
                        f"instance — add it in the dashboard's GPU Server card "
                        f"(or switch the project to different settings)."))
    else:
        srv = cfg.get("server", {})
    if not srv.get("host"):
        raise HTTPException(status_code=400, detail="Server host not configured")
    if not srv.get("user"):
        raise HTTPException(status_code=400, detail="Server user not configured")
    # key_path may be empty: password-auth servers (VPN + plain login) use the
    # passphrase field / stored profile passphrase as the password instead.
    srv.setdefault("key_path", "")
    return srv


# ── GPU server profiles (named backends: koren / azure-gpu / …) ──────────────

class GpuProfileBody(BaseModel):
    name:   str
    server: dict


@app.get("/api/gpu-profiles")
def api_gpu_profiles_list():
    """All profiles on this instance. Passphrases are masked — the UI only
    needs to know whether one is stored."""
    from app import gpu_profiles
    out = {}
    for pname, srv in gpu_profiles.load_all().items():
        out[pname] = {**{k: v for k, v in srv.items() if k != "passphrase"},
                      "has_passphrase": bool(srv.get("passphrase"))}
    return {"profiles": out}


@app.post("/api/gpu-profiles")
def api_gpu_profiles_save(body: GpuProfileBody):
    from app import gpu_profiles
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Profile name required")
    server = dict(body.server or {})
    # empty passphrase in the payload = keep the stored one (the UI never
    # echoes it back); to actually clear it the UI sends passphrase=None + clear
    old = gpu_profiles.get(name) or {}
    if not server.get("passphrase") and not server.pop("clear_passphrase", False):
        if old.get("passphrase"):
            server["passphrase"] = old["passphrase"]
    # the Azure VM behind the profile is set in the Models view, not here:
    # a save from a project's GPU Server card keeps it
    if "azure_vm" not in server and old.get("azure_vm"):
        server["azure_vm"] = old["azure_vm"]
    gpu_profiles.save(name, server)
    return {"ok": True}


@app.delete("/api/gpu-profiles/{name}")
def api_gpu_profiles_delete(name: str):
    from app import gpu_profiles
    gpu_profiles.delete(name)
    return {"ok": True}


# ── Models view: the GPU servers and the trained models on each ─────────────

# Upstream failures (an unreachable GPU host, Azure, the LLM provider) answer
# 503, never 502 or 504: a Cloudflare tunnel in front replaces an origin's
# 502/504 with its own HTML error page, and the browser would lose the reason.

def _models_profile(profile: str) -> dict:
    from app import gpu_profiles
    srv = gpu_profiles.get(profile)
    if srv is None:
        raise HTTPException(status_code=404, detail=f"GPU profile '{profile}' is not defined on this instance")
    srv = dict(srv)
    srv.setdefault("key_path", "")
    return srv


_coco_count_cache: dict = {}


def _coco_image_count(path: Path) -> int | None:
    """The number of images in a COCO export, counted from the text (the file
    can be tens of MB; one `"file_name"` per image) and cached by size + mtime."""
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_size, int(st.st_mtime))
    if key not in _coco_count_cache:
        try:
            _coco_count_cache[key] = path.read_text(encoding="utf-8", errors="replace").count('"file_name"')
        except OSError:
            return None
    return _coco_count_cache[key]


def _project_training_facts(name: str) -> dict:
    """What the project's current model was trained on. From the prepare
    step's train_summary.json when there is one: the number of training
    pages, the pooled projects and each one's page count. A project prepared
    before Dedust wrote that summary falls back to its COCO export (the image
    count, `from: "coco"`, the export's date). `model_of` names another
    project when the scripts train and infer with THAT project's model (a
    clone that kept its source's scripts). Empty when it never prepared."""
    inter = project_dir(name) / "intermediate"
    out: dict = {}
    try:
        summ = json.loads((inter / "train_summary.json").read_text(encoding="utf-8"))
    except Exception:
        summ = None
    if summ:
        for k in ("n_train_pages", "n_test_pages", "n_negatives"):
            if isinstance(summ.get(k), int):
                out[k] = summ[k]
        srcs = summ.get("training_sources") or []
        if srcs:
            per = summ.get("sources") or {}
            out["training_sources"] = [str(x) for x in srcs]
            out["sources"] = {str(k): (v.get("n_train_pages") if isinstance(v, dict) else None) for k, v in per.items()}
        if summ.get("model_labels"):
            out["n_labels"] = len(summ["model_labels"])
    else:
        coco = inter / "annotations.json"
        n = _coco_image_count(coco)
        if n is not None:
            out["n_train_pages"] = n
            out["from"] = "coco"
            out["prepared_at"] = time.strftime("%Y-%m-%d", time.localtime(coco.stat().st_mtime))
    for script in ("train.sh", "infer.sh"):
        try:
            m = re.search(r"outputs/([A-Za-z0-9_.\-]+)/", (inter / script).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        if m and m.group(1) != name:
            out["model_of"] = m.group(1)
            break
    return out


def _models_local_info(name: str, profile: str) -> dict:
    """What this instance knows about a model's project: whether the project
    exists, whether it points at this server, its trained classes, its
    training sources and the last training-ledger row."""
    from app import training_meta
    pdir = project_dir(name)
    if not pdir.exists():
        return {"project": False}
    info: dict = {"project": True}
    try:
        cfg = load_config(name)
        info["this_server"] = cfg.get("server_profile") == profile
        info["server_profile"] = cfg.get("server_profile")
        info["training_sources"] = list(cfg.get("training_sources") or [])
    except Exception:
        pass
    info["labels"] = _trained_labels(name)
    info["training"] = _project_training_facts(name)
    try:
        rows = training_meta.load_ledger(pdir)
        if rows:
            last = rows[-1]
            info["ledger"] = {k: last.get(k) for k in ("mode", "status", "started", "finished",
                                                       "n_train_pages", "n_test_pages", "ap") if k in last}
            info["n_runs"] = len(rows)
    except Exception:
        pass
    return info


@app.get("/api/models/servers")
def api_models_servers():
    """The GPU server profiles of this instance, each with the projects that
    point at it and whether an Azure VM is configured behind it."""
    from app import gpu_profiles
    by_profile: dict = {}
    for p in list_projects():
        nm = p["name"] if isinstance(p, dict) else p
        try:
            prof = load_config(nm).get("server_profile")
        except Exception:
            continue
        if prof:
            by_profile.setdefault(prof, []).append(nm)
    out = []
    for pname, srv in gpu_profiles.load_all().items():
        az = srv.get("azure_vm") or {}
        names = sorted(by_profile.get(pname, []))
        out.append({"name": pname, "host": srv.get("host"), "user": srv.get("user"),
                    "remote_path": srv.get("remote_path"),
                    "predict_remote_path": srv.get("predict_remote_path"),
                    "has_passphrase": bool(srv.get("passphrase")),
                    "projects": names,
                    "project_info": {n: _project_training_facts(n) for n in names},
                    "azure_vm": {k: az.get(k) for k in ("subscription_id", "resource_group", "name", "ntfy_topic")} if az else None,
                    "train_container": _train_container(srv), "predict_container": _predict_container(srv)})
    return {"servers": out}


@app.get("/api/models/servers/{profile}/models")
def api_models_list(profile: str, passphrase: Optional[str] = Query(None)):
    """One SSH call: the models in the server's workspace (weights date and
    size, the model's own AP), the GPU, the Dedust containers, the disk —
    plus what this instance knows about each model's project."""
    from app import ssh_ops, model_registry
    srv = _models_profile(profile)
    pw = passphrase or srv.get("passphrase") or None
    remote = (srv.get("remote_path") or "").rstrip("/")
    if not remote:
        raise HTTPException(status_code=400, detail=f"Profile '{profile}' has no remote_path")
    script = model_registry.listing_script(remote, _train_container(srv), _predict_container(srv))
    res = ssh_ops.run_command(srv["host"], srv["user"], srv["key_path"], f"bash -s <<'DEDUST_EOF'\n{script}\nDEDUST_EOF", pw)
    if res.get("error") or (not res.get("ok") and not (res.get("stdout") or "").strip()):
        raise HTTPException(status_code=503, detail=f"Could not reach {srv.get('host')}: {res.get('error') or res.get('stderr') or 'no answer'}")
    data = model_registry.parse_listing(res.get("stdout") or "")
    if data.get("complete"):
        from app import auto_tags
        auto_tags.remember_models(profile, [m["name"] for m in data["models"]])
    for m in data["models"]:
        m["local"] = _models_local_info(m["name"], profile)
    for m in data["partial"]:
        m["local"] = _models_local_info(m["name"], profile)
    for w in data.get("workspace") or []:
        pdir = project_dir(w["name"])
        w["local"] = {"project": pdir.exists()}
        if pdir.exists():
            try:
                w["local"]["server_profile"] = load_config(w["name"]).get("server_profile")
            except Exception:
                pass
    data["profile"] = profile
    data["host"] = srv.get("host")
    data["remote_path"] = remote
    return data


@app.delete("/api/models/servers/{profile}/models/{model}")
def api_models_delete(profile: str, model: str, passphrase: Optional[str] = Query(None)):
    """Remove a model's output folder (weights, metrics, checkpoints) from the
    server. The project, its pages and its training ledger stay; the project
    simply has no model until it trains again."""
    from app import ssh_ops
    if not re.fullmatch(r"[A-Za-z0-9_.\-]+", model) or model in (".", ".."):
        raise HTTPException(status_code=400, detail="Bad model name")
    srv = _models_profile(profile)
    pw = passphrase or srv.get("passphrase") or None
    remote = (srv.get("remote_path") or "").rstrip("/")
    if not remote:
        raise HTTPException(status_code=400, detail=f"Profile '{profile}' has no remote_path")
    target = f"{remote}/layout-model-training/outputs/{model}"
    res = ssh_ops.run_command(srv["host"], srv["user"], srv["key_path"],
                              f"test -d '{target}' && rm -rf '{target}' && echo removed || echo missing", pw)
    if res.get("error"):
        raise HTTPException(status_code=503, detail=f"Could not reach {srv.get('host')}: {res['error']}")
    out = (res.get("stdout") or "").strip()
    if out != "removed":
        raise HTTPException(status_code=404 if out == "missing" else 503,
                            detail=f"{model}: {out or res.get('stderr') or 'not removed'}")
    from app import auto_tags
    auto_tags.forget_model(profile, model)
    return {"ok": True, "removed": target}


class RemoveBody(BaseModel):
    items: list[dict] = []        # [{"project": name, "kinds": ["images", "predictions", "parents", "eval", "data", "model"]}]
    passphrase: Optional[str] = None


@app.post("/api/models/servers/{profile}/remove")
def api_models_remove(profile: str, body: RemoveBody):
    """Remove what Dedust has put on the server for any number of projects,
    in one SSH call: their images, predictions, parents, scoring runs (or
    the whole data folder), their models (output folder + configs + scripts).
    Everything is reported path by path as removed / missing / failed. The
    projects themselves (local) stay; a removed model loses its has-model tag."""
    from app import ssh_ops, model_registry, auto_tags
    srv = _models_profile(profile)
    pw = body.passphrase or srv.get("passphrase") or None
    remote = (srv.get("remote_path") or "").rstrip("/")
    if not remote:
        raise HTTPException(status_code=400, detail=f"Profile '{profile}' has no remote_path")
    roots = [remote]
    pr = (srv.get("predict_remote_path") or "").rstrip("/")
    if pr and pr != remote:
        roots.append(pr)
    items = []
    for it in body.items or []:
        if not isinstance(it, dict):
            raise HTTPException(status_code=400, detail="each item is {project, kinds}")
        items.append({"project": str(it.get("project") or ""), "kinds": [str(k) for k in (it.get("kinds") or [])]})
    if not items:
        raise HTTPException(status_code=400, detail="Nothing selected")
    try:
        script = model_registry.remove_script(remote, roots, items)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    res = ssh_ops.run_command(srv["host"], srv["user"], srv["key_path"], f"bash -s <<'DEDUST_EOF'\n{script}\nDEDUST_EOF", pw)
    if res.get("error") or (not res.get("ok") and not (res.get("stdout") or "").strip()):
        raise HTTPException(status_code=503, detail=f"Could not reach {srv.get('host')}: {res.get('error') or res.get('stderr') or 'no answer'}")
    out = model_registry.parse_removal(res.get("stdout") or "")
    for it in items:
        if "model" in it["kinds"]:
            auto_tags.forget_model(profile, it["project"])
    out["ok"] = not out["failed"] and out["complete"]
    out["items"] = items
    return out


class AzureVmBody(BaseModel):
    subscription_id: Optional[str] = None
    resource_group: Optional[str] = None
    name: Optional[str] = None
    ntfy_topic: Optional[str] = None      # a phone push via https://ntfy.sh/<topic> when "Keep trying" ends


@app.post("/api/models/servers/{profile}/azure")
def api_models_azure_save(profile: str, body: AzureVmBody):
    """Remember which Azure VM a profile's server is (empty = forget it)."""
    from app import gpu_profiles
    srv = dict(_models_profile(profile))
    az = {k: (getattr(body, k) or "").strip() for k in ("subscription_id", "resource_group", "name", "ntfy_topic")}
    if any(az.values()):
        if not (az["resource_group"] and az["name"]):
            raise HTTPException(status_code=400, detail="Resource group and VM name are required")
        srv["azure_vm"] = {k: v for k, v in az.items() if v}
    else:
        srv.pop("azure_vm", None)
    gpu_profiles.save(profile, srv)
    return {"ok": True, "azure_vm": srv.get("azure_vm")}


def _azure_vm_of(profile: str) -> tuple:
    srv = _models_profile(profile)
    az = srv.get("azure_vm") or {}
    sub = az.get("subscription_id") or os.environ.get("AZURE_SUBSCRIPTION_ID")
    if not (az.get("resource_group") and az.get("name")):
        raise HTTPException(status_code=400, detail=f"Profile '{profile}' has no Azure VM configured")
    if not sub:
        raise HTTPException(status_code=400, detail="No subscription id: set it on the profile or AZURE_SUBSCRIPTION_ID")
    return sub, az["resource_group"], az["name"]


def _azure_compute_client(subscription_id: str):
    """Azure Compute, authenticated as this instance (the VM's managed
    identity, or a developer's az login). Monkeypatched in tests."""
    try:
        from azure.identity import DefaultAzureCredential
        from azure.mgmt.compute import ComputeManagementClient
    except ImportError as exc:
        raise HTTPException(status_code=501, detail=f"Azure SDK not installed on this instance ({exc}); pip install azure-mgmt-compute")
    return ComputeManagementClient(DefaultAzureCredential(), subscription_id)


def _azure_vm_call(profile: str, what: str):
    from app import model_registry, vm_events
    sub, rg, name = _azure_vm_of(profile)
    try:
        client = _azure_compute_client(sub)
        vms = client.virtual_machines
        if what == "start":
            vms.begin_start(rg, name)          # not awaited: the view polls the state
            vm_events.record(profile, "start requested", by=_identity.stamp())
            return {"ok": True, "state": "starting", "vm": name}
        if what == "stop":
            vms.begin_deallocate(rg, name)
            vm_events.record(profile, "stop requested", by=_identity.stamp())
            return {"ok": True, "state": "deallocating", "vm": name}
        iv = vms.instance_view(rg, name)
        state = model_registry.power_state(iv.statuses)
        message = model_registry.provisioning_message(iv.statuses)
        vm_events.observe(profile, state, at=model_registry.provisioning_time(iv.statuses), note=message)
        out = {"ok": True, "state": state, "vm": name, "resource_group": rg}
        kt = _vm_waiters.get(profile)
        if kt:
            out["keep_trying"] = dict(kt["status"])
        if message:
            out["message"] = message
            if "AllocationFailed" in message:
                out["hint"] = ("Azure had no machine of this size free in the region when it tried; "
                               "nothing is running or billed. Try again in a few minutes (or at another hour), "
                               "or resize the VM / move it in the portal.")
        return out
    except HTTPException:
        raise
    except Exception as exc:
        msg = str(exc)
        hint = ""
        if "AuthorizationFailed" in msg or "does not have authorization" in msg:
            hint = (" — give this instance's identity the 'Virtual Machine Contributor' role "
                    "(or a custom role with start/deallocate/read) on the VM or its resource group")
        raise HTTPException(status_code=503, detail=f"Azure: {msg[:400]}{hint}")


@app.get("/api/models/servers/{profile}/vm")
def api_models_vm_state(profile: str):
    return _azure_vm_call(profile, "state")


@app.post("/api/models/servers/{profile}/vm/start")
def api_models_vm_start(profile: str):
    return _azure_vm_call(profile, "start")


@app.post("/api/models/servers/{profile}/vm/stop")
def api_models_vm_stop(profile: str):
    """Deallocate: the VM stops billing for compute (the disk stays)."""
    return _azure_vm_call(profile, "stop")


# ── Keep trying: start the VM again every few minutes until Azure has capacity ──
# The server-side twin of gpu_scaffold/wait_for_vm.ps1: one background thread
# per profile retries `start` on capacity errors only, stops on any other
# error, on a deadline or on Stop, and notifies (ntfy topic from the Azure
# settings; the dashboard shows the outcome too).

_CAPACITY_RE = re.compile(r"AllocationFailed|ZonalAllocationFailed|OverconstrainedAllocationRequest|"
                          r"OverconstrainedZonalAllocationRequest|SkuNotAvailable|AllocationTimedOut")
_vm_waiters: dict = {}            # profile → {"stop": Event, "status": dict, "thread": Thread}
_vm_waiters_lock = threading.Lock()


def _ntfy_push(topic: str, title: str, body: str) -> bool:
    """POST a message to https://ntfy.sh/<topic> (a free push to the ntfy
    app on a phone). Never raises."""
    if not topic:
        return False
    try:
        import urllib.request
        req = urllib.request.Request(f"https://ntfy.sh/{topic}", data=body.encode("utf-8"),
                                     headers={"Title": title.encode("ascii", "replace").decode(), "Content-Type": "text/plain; charset=utf-8"},
                                     method="POST")
        with urllib.request.urlopen(req, timeout=10):
            return True
    except Exception:
        return False


def _vm_keep_trying_loop(profile: str, sub: str, rg: str, name: str, interval_s: float,
                         deadline: float, stop: threading.Event, status: dict, ntfy_topic: str = ""):
    """The retry loop (run in a thread; synchronous in tests). Outcomes in
    status["result"]: running / error / gave_up / stopped."""
    from app import model_registry, vm_events

    def finish(result: str, note: str = ""):
        status.update({"active": False, "result": result, "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "next_try": None})
        vm_events.record(profile, f"keep trying: {result}" + (f" ({note[:80]})" if note else ""), source="server")
        titles = {"running": f"{name} is running", "error": f"{name}: start failed", "gave_up": f"{name}: gave up"}
        bodies = {"running": f"Azure VM {name} started on attempt {status['attempts']}. It bills until you stop it.",
                  "error": f"Not a capacity error, so retrying stopped: {note[:200]}",
                  "gave_up": f"No capacity after {status['attempts']} attempts over {status['max_hours']} hours."}
        if result in titles:
            status["notified"] = _ntfy_push(ntfy_topic, titles[result], bodies[result])

    try:
        vms = _azure_compute_client(sub).virtual_machines
    except Exception as exc:
        finish("error", str(getattr(exc, "detail", exc)))
        return
    while not stop.is_set():
        status["attempts"] += 1
        status["last_try"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        try:
            iv = vms.instance_view(rg, name)
            if model_registry.power_state(iv.statuses) == "running":
                vm_events.observe(profile, "running", at=model_registry.provisioning_time(iv.statuses))
                finish("running")
                return
            poller = vms.begin_start(rg, name)
            if hasattr(poller, "result"):
                poller.result()                      # raises when Azure could not start it
            iv = vms.instance_view(rg, name)
            state = model_registry.power_state(iv.statuses)
            if state == "running":
                vm_events.observe(profile, "running", at=model_registry.provisioning_time(iv.statuses))
                finish("running")
                return
            status["last_error"] = model_registry.provisioning_message(iv.statuses) or f"state after start: {state}"
        except Exception as exc:
            msg = str(exc)
            status["last_error"] = msg[:300]
            if not _CAPACITY_RE.search(msg):
                finish("error", msg)
                return
        if stop.is_set():
            break
        if time.time() + interval_s > deadline:
            finish("gave_up")
            return
        status["next_try"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + interval_s))
        stop.wait(interval_s)
    finish("stopped")


class KeepTryingBody(BaseModel):
    interval_min: float = Field(5, ge=0.5, le=120)
    max_hours: float = Field(12, ge=0.1, le=72)


@app.post("/api/models/servers/{profile}/vm/keep_trying")
def api_models_vm_keep_trying(profile: str, body: KeepTryingBody = KeepTryingBody()):
    """Start the VM again every `interval_min` minutes until it runs, a
    non-capacity error, `max_hours` pass, or Stop. Returns the job's status;
    409 while one is already running for the profile."""
    from app import vm_events
    sub, rg, name = _azure_vm_of(profile)
    topic = (_models_profile(profile).get("azure_vm") or {}).get("ntfy_topic") or ""
    with _vm_waiters_lock:
        cur = _vm_waiters.get(profile)
        if cur and cur["status"].get("active"):
            raise HTTPException(status_code=409, detail="Already trying — stop it first")
        status = {"active": True, "profile": profile, "vm": name, "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                  "attempts": 0, "interval_min": body.interval_min, "max_hours": body.max_hours,
                  "last_try": None, "last_error": None, "next_try": None, "result": None, "finished_at": None,
                  "ntfy": bool(topic)}
        stop = threading.Event()
        th = threading.Thread(target=_vm_keep_trying_loop, name=f"keep-trying-{profile}", daemon=True,
                              args=(profile, sub, rg, name, body.interval_min * 60, time.time() + body.max_hours * 3600, stop, status, topic))
        _vm_waiters[profile] = {"stop": stop, "status": status, "thread": th}
    vm_events.record(profile, f"keep trying started (every {body.interval_min:g} min, up to {body.max_hours:g} h)",
                     by=_identity.stamp())
    th.start()
    return {"ok": True, "keep_trying": dict(status)}


@app.delete("/api/models/servers/{profile}/vm/keep_trying")
def api_models_vm_keep_trying_stop(profile: str):
    _models_profile(profile)
    cur = _vm_waiters.get(profile)
    if not cur:
        return {"ok": True, "keep_trying": None}
    cur["stop"].set()
    if cur["status"].get("active"):
        cur["status"].update({"active": False, "result": "stopped", "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "next_try": None})
    return {"ok": True, "keep_trying": dict(cur["status"])}


@app.get("/api/models/servers/{profile}/vm/keep_trying")
def api_models_vm_keep_trying_status(profile: str):
    _models_profile(profile)
    cur = _vm_waiters.get(profile)
    return {"ok": True, "keep_trying": dict(cur["status"]) if cur else None}


@app.get("/api/models/servers/{profile}/vm/history")
def api_models_vm_history(profile: str, limit: int = Query(40, ge=1, le=500)):
    """When the server was started and stopped recently, as Dedust saw it:
    the dashboard's own requests and every state change a poll observed.
    A request carries `by_name`: who pressed the button, where known."""
    from app import vm_events
    _models_profile(profile)
    events = vm_events.recent(profile, limit)
    people = _identity.people_names() if any(e.get("by") for e in events) else {}
    for e in events:
        by = e.pop("by", None)                    # the name, not the address, goes to the screen
        if by:
            e["by_name"] = "shared key" if by == "shared-key" else (people.get(by) or {}).get("name") or by.split("@")[0]
    return {"profile": profile, "events": events}


def _ssh_port_open(host: str, timeout: float = 2.0) -> bool:
    """A TCP knock on port 22 — the cheap liveness test for a server that is
    not an Azure VM Dedust can ask about."""
    import socket
    try:
        with socket.create_connection((host, 22), timeout=timeout):
            return True
    except Exception:
        return False


def _server_alive(pname: str, srv: dict) -> dict:
    """{"name", "alive": bool | None, "state", "how"}: an Azure VM by its
    power state (logged like any poll), another host by port 22."""
    if srv.get("azure_vm"):
        try:
            d = _azure_vm_call(pname, "state")
            return {"name": pname, "alive": d["state"] == "running", "state": d["state"], "how": "azure"}
        except HTTPException as exc:
            return {"name": pname, "alive": None, "state": "unknown", "how": "azure", "error": str(exc.detail)[:200]}
    host = srv.get("host") or ""
    up = bool(host) and _ssh_port_open(host)
    return {"name": pname, "alive": up, "state": "running" if up else "unreachable", "how": "ssh"}


@app.get("/api/models/alive")
def api_models_alive():
    """Which GPU servers are alive right now — the dashboard's cloud badge.
    Every profile is probed at once (a dead private address costs the
    probe's two-second timeout)."""
    from app import gpu_profiles
    import concurrent.futures
    profiles = gpu_profiles.load_all()
    if not profiles:
        return {"servers": [], "any_alive": False}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(8, len(profiles)))) as pool:
        rows = list(pool.map(lambda kv: _server_alive(kv[0], kv[1]), profiles.items()))
    return {"servers": rows, "any_alive": any(r["alive"] for r in rows)}


class SshRequest(BaseModel):
    passphrase: Optional[str] = None

class SshPullRequest(BaseModel):
    passphrase: Optional[str] = None
    subfolder:  str = "annotations"

class JobSubmit(BaseModel):
    command:    str
    passphrase: Optional[str] = None


@app.post("/api/project/{name}/server/test")
def api_server_test(name: str, body: SshRequest = SshRequest()):
    from app import ssh_ops
    try:
        srv = _server_cfg(name)
        return ssh_ops.test_connection(srv["host"], srv["user"], srv["key_path"],
                                       body.passphrase or srv.get("passphrase"))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/project/{name}/server/push")
def api_server_push(name: str, body: SshRequest = SshRequest()):
    """Upload the project's annotations/ folder to the server."""
    from app import ssh_ops
    try:
        srv  = _server_cfg(name)
        pdir = project_dir(name)
        local_ann  = pdir / "annotations"
        remote_ann = posixpath.join(srv["remote_path"], name, "annotations")
        if not local_ann.exists():
            raise HTTPException(status_code=400, detail="annotations/ folder does not exist")
        return ssh_ops.push_folder(
            srv["host"], srv["user"], srv["key_path"],
            local_ann, remote_ann, body.passphrase or srv.get("passphrase"),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/project/{name}/server/pull")
def api_server_pull(name: str, body: SshPullRequest = SshPullRequest()):
    """Download a subfolder (default: annotations/) back from the server."""
    from app import ssh_ops
    try:
        srv  = _server_cfg(name)
        pdir = project_dir(name)
        remote = posixpath.join(srv["remote_path"], name, body.subfolder)
        local  = pdir / body.subfolder
        return ssh_ops.pull_folder(
            srv["host"], srv["user"], srv["key_path"],
            remote, local, body.passphrase or srv.get("passphrase"),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/project/{name}/job/submit")
def api_job_submit(name: str, body: JobSubmit):
    """Submit an arbitrary shell command as a background job on the server."""
    from app import ssh_ops
    import time as _time
    try:
        srv      = _server_cfg(name)
        log_path = posixpath.join(
            srv["remote_path"], name, f"job_{int(_time.time())}.log"
        )
        result = ssh_ops.submit_job(
            srv["host"], srv["user"], srv["key_path"],
            body.command, log_path, body.passphrase or srv.get("passphrase"),
        )
        if result["ok"]:
            state = load_pipeline(name)
            state["job"] = {"pid": result["pid"], "log_path": log_path,
                            "command": body.command}
            save_pipeline(name, state)
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/project/{name}/job/status")
def api_job_status(name: str, passphrase: Optional[str] = Query(None)):
    """Poll the status of the last submitted background job."""
    from app import ssh_ops
    try:
        srv   = _server_cfg(name)
        state = load_pipeline(name)
        job   = state.get("job")
        if not job:
            return {"ok": True, "running": False, "log_tail": "(no job submitted yet)"}
        return ssh_ops.job_status(
            srv["host"], srv["user"], srv["key_path"],
            job.get("pid"), job["log_path"], passphrase or srv.get("passphrase"),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# Routes — page import
# ---------------------------------------------------------------------------

class ImportRequest(BaseModel):
    source_path: str  # local folder or single file path

# ── Label palette editing (dashboard Labels card + editor "new label…") ─────

class LabelEditBody(BaseModel):
    folder:    str
    action:    str                 # add | rename | remove | set_region
    label:     str
    new_label: Optional[str] = None
    is_region: Optional[bool] = None


@app.post("/api/labels")
def api_labels_edit(body: LabelEditBody):
    """Edit the owning project's label palette from its annotations folder.
    Renames PROPAGATE to every shape; deletes are refused while in use."""
    from app import labels as lab
    from app.regions import REGION_LABELS_DEFAULT
    ann_dir = _resolve_folder(body.folder)
    if lab.config_path_for(ann_dir) is None:
        raise HTTPException(status_code=404,
                            detail="No project config.json next to this folder — "
                                   "labels can't be persisted here")
    try:
        if body.action == "add":
            if not lab.valid_label(body.label):
                raise ValueError(f"Invalid label {body.label!r} — use letters, "
                                 f"digits, _ . - (no spaces)")
            return lab.add_label(ann_dir, body.label)
        if body.action == "rename":
            if not lab.valid_label(body.new_label or ""):
                raise ValueError(f"Invalid new label {body.new_label!r}")
            return lab.rename_label(ann_dir, body.label, body.new_label)
        if body.action == "remove":
            return lab.remove_label(ann_dir, body.label)
        if body.action == "set_region":
            return lab.set_region_flag(ann_dir, body.label,
                                       bool(body.is_region), REGION_LABELS_DEFAULT)
        raise ValueError(f"Unknown action {body.action!r}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ── Blob inbox: self-service bulk import (dashboard 📥 Inbox) ────────────────

class InboxIngestBody(BaseModel):
    folder:  str
    project: str
    create:  bool = False
    labels:  List[str] = []
    type:    str = "A"


@app.get("/api/inbox/config")
def api_inbox_config():
    """Cheap probe: is this instance inbox-enabled? (No Azure call.)"""
    from app import inbox
    return {"configured": inbox.configured()}


@app.get("/api/inbox")
def api_inbox_list():
    """Folders in the inbox container with importable-file counts."""
    from app import inbox
    if not inbox.configured():
        return {"configured": False, "folders": []}
    try:
        return {"configured": True, "folders": inbox.list_folders()}
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Inbox listing failed: {e}")


@app.post("/api/inbox/ingest")
def api_inbox_ingest(body: InboxIngestBody):
    """Start a background download+render job: inbox/<folder> → project pages.
    One active job per project and per folder."""
    from app import inbox
    from app.pipeline import create_project
    if not inbox.configured():
        raise HTTPException(status_code=400, detail="No inbox configured on this instance")
    if not inbox.valid_folder(body.folder):
        raise HTTPException(status_code=400, detail=f"Invalid folder name: {body.folder!r}")
    busy = inbox.active_job(project=body.project, folder=body.folder)
    if busy:
        raise HTTPException(status_code=409,
                            detail=f"An import for '{busy[0]}' is already running")
    if body.create:
        _require_any("manage")
        try:
            create_project(body.project, body.type, body.labels)
        except (FileExistsError, ValueError) as e:
            raise HTTPException(status_code=400, detail=str(e))
        _made_project(body.project)
    _require(body.project, "manage")
    _activity.note_project(body.project)
    pdir = project_dir(body.project)
    if not pdir.exists():
        raise HTTPException(status_code=404, detail=f"No project '{body.project}'")
    job = inbox.start_ingest(body.folder, body.project,
                             pdir / "annotations", pdir / "sources")
    return {"ok": True, "job": job}


@app.get("/api/inbox/status")
def api_inbox_status():
    from app import inbox
    return {"jobs": inbox.jobs_snapshot()}


@app.get("/api/label-presets")
def api_label_presets():
    """Named label sets (git-tracked app/label_presets.json) for project
    creation — shared by every instance via the repo."""
    p = Path(__file__).parent / "label_presets.json"
    try:
        return {"presets": json.loads(p.read_text(encoding="utf-8"))}
    except Exception:
        return {"presets": {}}


@app.post("/api/project/{name}/import")
def api_import_pages(name: str, body: ImportRequest):
    """Import PDFs/images from a local path directly — no upload needed."""
    from app.page_import import import_from_path
    try:
        pdir    = project_dir(name)
        ann_dir = pdir / "annotations"
        results = import_from_path(Path(body.source_path), ann_dir)
        return {"ok": True, "pages": results, "total": len(results)}
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        import traceback
        raise HTTPException(status_code=500, detail=traceback.format_exc())


@app.post("/api/project/{name}/upload-pages")
async def api_upload_pages(name: str, files: List[UploadFile] = File(...)):
    """Accept uploaded PDF/image files, convert them and add to the project's annotations/ folder."""
    import tempfile
    from app.page_import import _import_pdf, _save_image_file, _sanitize, IMAGE_EXTS

    try:
        pdir    = project_dir(name)
        ann_dir = pdir / "annotations"
        ann_dir.mkdir(parents=True, exist_ok=True)

        src_dir = pdir / "sources"
        src_dir.mkdir(exist_ok=True)

        results = []
        for uf in files:
            filename  = uf.filename or "upload"
            orig_stem = Path(filename).stem
            ext       = Path(filename).suffix.lower()

            content  = await uf.read()
            tmp_path = None
            try:
                if ext == ".pdf":
                    # Save PDF permanently so pdf_source stays valid for text-layer extraction
                    saved_pdf = src_dir / filename
                    saved_pdf.write_bytes(content)
                    base  = _sanitize(orig_stem)
                    pages = _import_pdf(saved_pdf, ann_dir, base=base)
                    results.extend(pages)
                elif ext in IMAGE_EXTS:
                    with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
                        tmp.write(content)
                        tmp_path = Path(tmp.name)
                    stem = _sanitize(orig_stem)
                    info = _save_image_file(tmp_path, ann_dir, stem)
                    results.append(info)
                else:
                    results.append({"stem": filename, "error": f"Unsupported extension: {ext}"})
            except Exception as e:
                import traceback
                results.append({"stem": filename, "error": traceback.format_exc()})
            finally:
                if tmp_path and tmp_path.exists():
                    tmp_path.unlink()

        return {"ok": True, "pages": results, "total": len(results)}
    except Exception as e:
        import traceback
        raise HTTPException(status_code=500, detail=traceback.format_exc())


# ---------------------------------------------------------------------------
# Routes — re-render pages at another scale (app/rerender.py)
# ---------------------------------------------------------------------------

class RerenderRequest(BaseModel):
    scale:      Optional[float] = None    # target PDF-points → px scale
    longest_px: Optional[int]   = None    # or: longest page side in px (wins)
    mode:       Optional[str]   = None    # or: "native" (embedded scan resolution)
    dry_run:    bool = True               # plan only (counts, factor, refused pages)
    backup:     bool = True               # zip old images + JSONs under <project>/backups/
    stems:      Optional[List[str]] = None   # subset; None = every page


@app.post("/api/project/{name}/rerender")
def api_rerender(name: str, body: RerenderRequest):
    """Re-rasterize the project's PDF-imported pages at another scale and
    rescale every coordinate in their JSONs (shapes, row bands, markers,
    predictions, records registry) by the exact factor; stems unchanged.
    Target: `scale`, `longest_px` or `mode: native`; none → the project's
    configured render settings. `dry_run` (default) returns the plan:
    pages to render with the factor, pages already at the target, and the
    refused pages (no PDF source, PDF missing, image missing, image altered
    since import). Otherwise a background job starts (poll
    GET .../rerender/status); the old files are zipped first unless
    `backup` is false. A re-run at the same scale is a no-op."""
    from app import rerender as _rr
    from app.page_import import render_settings_from_config
    try:
        cfg = load_config(name)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    pdir = project_dir(name)
    try:
        if body.scale is None and body.longest_px is None and not body.mode:
            settings = render_settings_from_config(cfg)
        else:
            settings = _rr.target_settings(body.scale, body.longest_px, body.mode)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if _rr.active_job(name):
        raise HTTPException(status_code=409,
                            detail="A re-render is already running for this project")
    the_plan = _rr.plan(pdir, settings, stems=body.stems)
    if body.dry_run:
        return {"ok": True, "dry_run": True, **the_plan}
    if not the_plan["pages"]:
        return {"ok": True, "dry_run": False, "job": None, **the_plan}

    def _on_done():
        _shadow_page_cache.clear()      # OCR shadow pages are keyed by path, not mtime

    try:
        job = _rr.start_job(name, pdir, the_plan, backup=body.backup, on_done=_on_done)
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    slim = {k: v for k, v in the_plan.items() if k != "pages"}
    return {"ok": True, "dry_run": False, "job": job, **slim}


@app.get("/api/project/{name}/rerender/status")
def api_rerender_status(name: str):
    """The last / running re-render job of the project (None when none ran
    since the server started)."""
    from app import rerender as _rr
    return {"job": _rr.job_status(name)}


# ---------------------------------------------------------------------------
# Routes — prepare training data (LabelMe → COCO)
# ---------------------------------------------------------------------------

BASE_YAML = Path(__file__).parent.parent / "samples" / "ertesito2" / "fast_rcnn_R_50_FPN_3x.yaml"

# Shared, project-independent authority files (gazetteers / controlled vocabs).
# Data files here are git-ignored; see authorities/README.md for the schema.
AUTHORITIES_DIR = Path(__file__).parent.parent / "authorities"
AUTHORITIES_DIR.mkdir(exist_ok=True)


# ---------------------------------------------------------------------------
# Authority resolver — match OCR'd place names to gazetteer entity IDs
# ---------------------------------------------------------------------------
# Index a *.authority.json (see authorities/README.md) into in-memory lookup
# structures and fuzzy-match query strings (place names) against every entity
# name + alias, optionally constrained to descendants of a parent (county /
# district). rapidfuzz preferred; degrades to difflib if unavailable.

_AUTH_DEFAULT_FILE = "places_hu.authority.json"
_AUTH_PARENT_BOOST = 12.0    # soft ranking bonus for candidates under the context parent
_AUTH_MIN_ACCEPT   = 70.0    # batch auto-accept floor: below this = no real string match → don't guess
_AUTH_LOCK = threading.Lock()


def _auth_strip_status(s: str, tokens: set, phrases: tuple = ()) -> str:
    """Authority-declared query normalisation, read from the file, never
    hardcoded. `tokens` = trailing single tokens to drop (`query_strip`, e.g.
    places_hu 'Szombathely rtv' -> 'szombathely'); `phrases` = normalised
    token tuples to drop WHEREVER they occur (`normalize.strip_tokens`, e.g.
    legal forms for firms: 'Pesti Hengermalom Részvénytársaság' ->
    'pesti hengermalom'). At least one token always survives."""
    toks = s.split()
    if phrases and len(toks) > 1:
        out, i = [], 0
        while i < len(toks):
            hit = next((ph for ph in phrases if tuple(toks[i:i + len(ph)]) == ph), None)
            if hit and (len(out) + len(toks) - i - len(hit)) >= 1:
                i += len(hit)
            else:
                out.append(toks[i]); i += 1
        toks = out or toks
    if tokens:
        while len(toks) > 1 and toks[-1] in tokens:
            toks.pop()
    return " ".join(toks) if toks else s


def _auth_via_rank(via: str) -> int:
    """Tie-break preference: primary period name beats period aliases, which
    beat modern/foreign aliases. Lower = preferred."""
    if via == "name":
        return 0
    if via in ("modern", "english"):
        return 2
    return 1
_AUTH_CACHE: dict = {}   # filename -> {"mtime": float, "index": dict}


def _auth_norm(s: str) -> str:
    """Casefold, strip punctuation, collapse whitespace — accent-preserving key."""
    s = (s or "").strip().casefold()
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip()


# Import ONCE at module scope. A failed import inside the per-call function is
# a performance landmine: Python does not cache import failures, so every call
# re-scans sys.path (with the 32k-entry places index that was ~40 s of nt.stat
# calls per index build — the "authority resolve freezes the server" bug).
try:
    from unidecode import unidecode as _unidecode
except ImportError:
    _unidecode = None


def _auth_fold(s: str) -> str:
    """Accent-folded key (Vágagyagos -> vagagyagos) — tolerant of OCR dropping diacritics."""
    if _unidecode is not None:
        s = _unidecode(s or "")
    return _auth_norm(s)


def _auth_entity_view(e: dict) -> dict:
    """Flatten one authority entity to the fields the editor cares about.
    Uses the first slice (period-specific name/type/parent + county/district)."""
    sl = (e.get("slices") or [{}])
    s0 = sl[0] if sl else {}
    sattrs = s0.get("attrs") or {}
    eattrs = e.get("attrs") or {}
    return {
        "id":            e.get("id"),
        "name":          s0.get("name") or e.get("name"),
        "type":          s0.get("type"),
        "parent":        s0.get("parent"),
        "county_name":   sattrs.get("county_name"),
        "district_name": sattrs.get("district_name"),
        "lat":           eattrs.get("lat"),
        "lon":           eattrs.get("lon"),
        "modern_name":   eattrs.get("modern_name"),
    }


def _build_auth_index(data: dict) -> dict:
    by_id: dict = {}
    raw_by_id: dict = {}
    children: dict = {}
    pools: dict = {"county": [], "district": [], "settlement": []}
    for e in data.get("entities", []):
        v = _auth_entity_view(e)
        if not v["id"]:
            continue
        by_id[v["id"]] = v
        raw_by_id[v["id"]] = e
        if v["parent"]:
            children.setdefault(v["parent"], []).append(v["id"])
        t = v["type"] or "settlement"
        cands = [(v["name"], "name")]
        for a in (e.get("aliases") or []):
            an = a.get("name")
            if an:
                cands.append((an, a.get("source") or "alias"))
        seen = set()
        for raw, via in cands:
            key = _auth_norm(raw)
            if not key or (key, via) in seen:
                continue
            seen.add((key, via))
            pools.setdefault(t, []).append({
                "id": v["id"], "raw": raw, "norm": key,
                "fold": _auth_fold(raw), "via": via, "parent": v["parent"],
            })
    # Precompute, once per load, the structures the matcher would otherwise
    # rebuild on every request: folded-key lists (for rapidfuzz) and exact
    # normalized-key maps (O(1) exact lookup instead of scanning the pool).
    folds_by_type = {t: [c["fold"] for c in pool] for t, pool in pools.items()}
    exact_by_type = {}
    for t, pool in pools.items():
        em: dict = {}
        for c in pool:
            em.setdefault(c["norm"], []).append(c)
        exact_by_type[t] = em
    pool_all, folds_all = [], []
    for t in pools:
        pool_all.extend(pools[t]); folds_all.extend(folds_by_type[t])
    exact_all: dict = {}
    for c in pool_all:
        exact_all.setdefault(c["norm"], []).append(c)
    # Authority-declared query normalization: trailing tokens to strip from a
    # query before matching (e.g. admin-status suffixes "rtv"/"tjv" for places).
    strip = {(_auth_norm(t)) for t in (data.get("query_strip") or []) if str(t).strip()}
    strip.discard("")
    # `normalize.strip_tokens`: phrases (one or more tokens) dropped wherever
    # they occur in a query AND in every candidate key — legal forms, status
    # words. Declared per authority file; the places file has none.
    norm_cfg = data.get("normalize") or {}
    phrases = tuple(sorted({tuple(_auth_norm(t).split())
                            for t in (norm_cfg.get("strip_tokens") or []) if _auth_norm(t)},
                           key=len, reverse=True))
    fold_phrases = tuple(tuple(_auth_fold(" ".join(ph)).split()) for ph in phrases)
    if phrases:
        for pool in pools.values():
            for c in pool:
                c["norm"] = _auth_strip_status(c["norm"], set(), phrases)
                c["fold"] = _auth_strip_status(c["fold"], set(), fold_phrases)
        folds_by_type = {t: [c["fold"] for c in pool] for t, pool in pools.items()}
        exact_by_type = {}
        for t, pool in pools.items():
            em = {}
            for c in pool:
                em.setdefault(c["norm"], []).append(c)
            exact_by_type[t] = em
        folds_all = [c["fold"] for c in pool_all]
        exact_all = {}
        for c in pool_all:
            exact_all.setdefault(c["norm"], []).append(c)
    # Token rarity over every candidate key (names + aliases, folded and
    # stripped): the record lane weights name tokens by it, so a generic
    # word shared by hundreds of names ("takarékpénztár") counts for little
    # and the distinguishing token (the town adjective) for a lot.
    import math as _math
    df: dict = {}
    n_keys = 0
    for c in pool_all:
        n_keys += 1
        for t in set(c["fold"].split()):
            df[t] = df.get(t, 0) + 1
    idf = {t: _math.log((n_keys + 1) / (d + 1)) + 1.0 for t, d in df.items()}
    idf_unknown = _math.log(n_keys + 1) + 1.0 if n_keys else 1.0
    # Edges (entity -> entity, typed): indexed both ways; `duplicate_of`
    # chains collapse to the surviving entity (`canonical`).
    edges_by_id: dict = {}
    dup_of: dict = {}
    for ed in (data.get("edges") or []):
        a, b = ed.get("from"), ed.get("to")
        if not a or not b:
            continue
        edges_by_id.setdefault(a, []).append(ed)
        edges_by_id.setdefault(b, []).append(ed)
        if ed.get("type") == "duplicate_of":
            dup_of[a] = b
    # Ledger sources: which entities have an event in which issue of which
    # volume (slice provenance.issue), for rows citing an earlier issue.
    by_source_issue: dict = {}
    for e in data.get("entities", []):
        for sl in e.get("slices") or []:
            prov = sl.get("provenance") or {}
            if prov.get("issue") is not None and prov.get("project") and e.get("id"):
                try:
                    by_source_issue.setdefault((prov["project"], int(prov["issue"])), []).append(e["id"])
                except (TypeError, ValueError):
                    pass
    # Ledger sources: the registry position (court + folio) an entity holds,
    # from its slices' registry_no, for the key lane.
    from app import record_resolve as _rr_idx
    by_key: dict = {}
    for e in data.get("entities", []):
        _auth_key_entries(by_key, e, _rr_idx)
    canonical: dict = {}
    members: dict = {}        # survivor -> the ids merged into it (13 §5.3)
    for a in dup_of:
        cur, seen = a, set()
        while cur in dup_of and cur not in seen:
            seen.add(cur); cur = dup_of[cur]
        canonical[a] = cur
        members.setdefault(cur, []).append(a)
    return {"by_id": by_id, "children": children, "pools": pools, "members": members,
            "by_source_issue": by_source_issue, "by_key": by_key,
            "folds_by_type": folds_by_type, "exact_by_type": exact_by_type,
            "pool_all": pool_all, "folds_all": folds_all, "exact_all": exact_all,
            "strip": strip, "phrases": phrases, "fold_phrases": fold_phrases,
            "edges_by_id": edges_by_id, "canonical": canonical, "raw_by_id": raw_by_id,
            "idf": idf, "idf_unknown": idf_unknown}


def _load_authority(name: Optional[str] = None) -> dict:
    fname = name or _AUTH_DEFAULT_FILE
    path = AUTHORITIES_DIR / fname
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Authority file not found: {fname}")
    mtime = path.stat().st_mtime
    # Build INSIDE the lock: concurrent requests after an mtime change (server
    # start, file update, Dropbox touch) must wait for ONE build — building
    # outside the lock let every in-flight request start its own multi-second
    # build (thundering herd = the editor freezing for minutes).
    with _AUTH_LOCK:
        sess = _AUTH_SESSIONS.get(fname)
        if sess:
            return sess["index"]                  # a batch holds this file in memory
        cached = _AUTH_CACHE.get(fname)
        if cached and cached["mtime"] == mtime:
            return cached["index"]
        data = json.loads(path.read_text(encoding="utf-8"))
        index = _build_auth_index(data)
        _AUTH_CACHE[fname] = {"mtime": mtime, "index": index}
        return index


_AUTH_META_CACHE: dict = {}   # filename -> {"mtime", "meta"}

# ── Authority sessions ──────────────────────────────────────────────────────
# A batch resolving thousands of records cannot rewrite a 15 MB file and
# rebuild its index per decision. While a session is open for a file,
# `_load_authority` serves the session's index and `_auth_file_update`
# applies updates to the session's data in memory, adding new entities to
# the index incrementally; the file is written every ~60 s and at the end.
_AUTH_SESSIONS: dict = {}     # fname -> {"data", "index", "dirty", "last_flush", "started"}
_AUTH_FLUSH_EVERY = 60.0


def _auth_session_begin(fname: str) -> None:
    path = AUTHORITIES_DIR / fname
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Authority file not found: {fname}")
    with _AUTH_LOCK:
        if fname in _AUTH_SESSIONS:
            raise HTTPException(status_code=409, detail=f"A batch is already running on {fname}; wait for it to finish")
        data = json.loads(path.read_text(encoding="utf-8"))
        _AUTH_SESSIONS[fname] = {"data": data, "index": _build_auth_index(data), "dirty": False,
                                 "last_flush": time.time(), "started": time.time()}


def _auth_session_flush(fname: str, end: bool = False) -> None:
    """Write the session's data to the file (counts and slices_present
    refreshed); with `end` the session closes and the loaded-index cache
    takes over the session's index, so nothing is rebuilt."""
    with _AUTH_LOCK:
        sess = _AUTH_SESSIONS.get(fname)
        if not sess:
            return
        if sess["dirty"] or end:
            data = sess["data"]
            counts = data.setdefault("counts", {})
            if isinstance(counts, dict):
                counts["entities"] = len(data.get("entities") or [])
                counts["aliases"] = sum(len(e.get("aliases") or []) for e in data.get("entities") or [])
                counts["edges"] = len(data.get("edges") or [])
            years = {sl.get("as_of") for e in data.get("entities") or []
                     for sl in (e.get("slices") or []) if sl.get("as_of") is not None}
            data["slices_present"] = sorted(years, key=lambda y: str(y))
            path = AUTHORITIES_DIR / fname
            if sess["dirty"]:
                _write_json(path, data)
            sess["dirty"], sess["last_flush"] = False, time.time()
            if end:
                try:                               # one rebuild per batch, not one per decision
                    _AUTH_CACHE[fname] = {"mtime": path.stat().st_mtime, "index": _build_auth_index(data)}
                except OSError:
                    _AUTH_CACHE.pop(fname, None)
                _AUTH_META_CACHE.pop(fname, None)
        if end:
            _AUTH_SESSIONS.pop(fname, None)


def _auth_key_entries(by_key: dict, e: dict, _rr, slices=None) -> None:
    """Add an entity's registry positions to the key map: (court key,
    folio) → ids. The court is the slice's, else the entity's."""
    eid = e.get("id")
    if not eid:
        return
    ecourt = (e.get("attrs") or {}).get("court")
    for sl in (slices if slices is not None else (e.get("slices") or [])):
        rn = sl.get("registry_no") if isinstance(sl.get("registry_no"), dict) else None
        court = (sl.get("attrs") or {}).get("court") or ecourt
        if not rn or rn.get("folio") is None or not court:
            continue
        ck = _rr.court_key(court)
        if not ck:
            continue
        lst = by_key.setdefault((ck, int(rn["folio"])), [])
        if eid not in lst:
            lst.append(eid)


def _auth_session_note_slice(fname: str, e: dict, sl: dict, new_aliases: list) -> None:
    """During a session a 'same' decision adds a slice (and maybe an alias)
    to an existing entity: keep the issue map and the name pools current so
    later rows of the same run find it."""
    with _AUTH_LOCK:
        sess = _AUTH_SESSIONS.get(fname)
        if not sess or not e.get("id"):
            return
        index = sess["index"]
        from app import record_resolve as _rr_k
        _auth_key_entries(index.setdefault("by_key", {}), e, _rr_k, slices=[sl] if sl else [])
        prov = (sl or {}).get("provenance") or {}
        if prov.get("issue") is not None and prov.get("project"):
            try:
                lst = index.setdefault("by_source_issue", {}).setdefault((prov["project"], int(prov["issue"])), [])
                if e["id"] not in lst:
                    lst.append(e["id"])
            except (TypeError, ValueError):
                pass
        v = index["by_id"].get(e["id"]) or _auth_entity_view(e)
        t = v.get("type") or "settlement"
        phrases, fold_phrases = index.get("phrases") or (), index.get("fold_phrases") or ()
        for a in new_aliases or []:
            raw = a.get("name") if isinstance(a, dict) else a
            key = _auth_norm(raw or "")
            if not key:
                continue
            c = {"id": e["id"], "raw": raw, "norm": key, "fold": _auth_fold(raw),
                 "via": (a.get("source") if isinstance(a, dict) else None) or "alias", "parent": v.get("parent")}
            if phrases:
                c["norm"] = _auth_strip_status(c["norm"], set(), phrases)
                c["fold"] = _auth_strip_status(c["fold"], set(), fold_phrases)
            index["pools"].setdefault(t, []).append(c); index["folds_by_type"].setdefault(t, []).append(c["fold"])
            index["exact_by_type"].setdefault(t, {}).setdefault(c["norm"], []).append(c)
            index["pool_all"].append(c); index["folds_all"].append(c["fold"])
            index["exact_all"].setdefault(c["norm"], []).append(c)


def _auth_index_add_entity(index: dict, data: dict, e: dict) -> None:
    """Add one entity to a built index (the session's), the way
    `_build_auth_index` would have: views, pools and exact maps, folds,
    the issue map. Token rarity (idf) is left as built — a new token
    counts as rare, which is what it is."""
    v = _auth_entity_view(e)
    if not v["id"]:
        return
    index["by_id"][v["id"]] = v
    index["raw_by_id"][v["id"]] = e
    if v["parent"]:
        index["children"].setdefault(v["parent"], []).append(v["id"])
    t = v["type"] or "settlement"
    phrases, fold_phrases = index.get("phrases") or (), index.get("fold_phrases") or ()
    cands = [(v["name"], "name")] + [(a.get("name"), a.get("source") or "alias")
                                      for a in (e.get("aliases") or []) if a.get("name")]
    seen = set()
    pool = index["pools"].setdefault(t, [])
    folds = index["folds_by_type"].setdefault(t, [])
    exact = index["exact_by_type"].setdefault(t, {})
    for raw, via in cands:
        key = _auth_norm(raw)
        if not key or (key, via) in seen:
            continue
        seen.add((key, via))
        c = {"id": v["id"], "raw": raw, "norm": key, "fold": _auth_fold(raw), "via": via, "parent": v["parent"]}
        if phrases:
            c["norm"] = _auth_strip_status(c["norm"], set(), phrases)
            c["fold"] = _auth_strip_status(c["fold"], set(), fold_phrases)
        pool.append(c); folds.append(c["fold"]); exact.setdefault(c["norm"], []).append(c)
        index["pool_all"].append(c); index["folds_all"].append(c["fold"])
        index["exact_all"].setdefault(c["norm"], []).append(c)
    for sl in e.get("slices") or []:
        prov = sl.get("provenance") or {}
        if prov.get("issue") is not None and prov.get("project"):
            try:
                index.setdefault("by_source_issue", {}).setdefault((prov["project"], int(prov["issue"])), []).append(v["id"])
            except (TypeError, ValueError):
                pass
    from app import record_resolve as _rr_k
    _auth_key_entries(index.setdefault("by_key", {}), e, _rr_k)


def _authority_meta(fname: str) -> dict:
    """Header metadata for one authority file (no entity indexing). Cached by mtime."""
    path = AUTHORITIES_DIR / fname
    mtime = path.stat().st_mtime
    cached = _AUTH_META_CACHE.get(fname)
    if cached and cached["mtime"] == mtime:
        return cached["meta"]
    data = json.loads(path.read_text(encoding="utf-8"))
    meta = {
        "file":           fname,
        "authority":      data.get("authority"),
        "version":        data.get("version"),
        "entity_types":   data.get("entity_types") or [],
        "slices_present": data.get("slices_present") or [],
        "counts":         data.get("counts") or {},
        "id_scheme":      data.get("id_scheme"),
        "normalize":      data.get("normalize"),
        # periodical sources: the year of volume I, so "Lásd a II. évf." → a year
        "first_volume_year": data.get("first_volume_year"),
        "n_edges":        len(data.get("edges") or []),
        "n_entities":     len(data.get("entities") or []),
    }
    _AUTH_META_CACHE[fname] = {"mtime": mtime, "meta": meta}
    return meta


@app.get("/api/authorities")
def api_list_authorities():
    """List the *.authority.json files available in AUTHORITIES_DIR with header
    metadata (entity types, counts). Powers the in-editor authority picker."""
    out = []
    for p in sorted(AUTHORITIES_DIR.glob("*.authority.json")):
        try:
            out.append(_authority_meta(p.name))
        except Exception as e:
            out.append({"file": p.name, "error": str(e)})
    return {"authorities": out, "default": _AUTH_DEFAULT_FILE}


def _auth_is_descendant(by_id: dict, node_id: str, ancestor_id: str) -> bool:
    cur, seen = node_id, set()
    while cur and cur not in seen:
        if cur == ancestor_id:
            return True
        seen.add(cur)
        cur = (by_id.get(cur) or {}).get("parent")
    return False


def _authority_match(q: str, type: Optional[str] = None, parent: Optional[str] = None,
                     k: int = 8, name: Optional[str] = None) -> list:
    index = _load_authority(name)
    by_id = index["by_id"]
    strip = index.get("strip") or set()
    nq = _auth_strip_status(_auth_norm(q), strip, index.get("phrases") or ())
    fq = _auth_strip_status(_auth_fold(q), strip, index.get("fold_phrases") or ())
    if not nq:
        return []
    canonical = index.get("canonical") or {}
    single = type in index["pools"]
    # Always search the full (cached) pool — `parent` is a SOFT preference
    # applied at ranking time, not a hard filter (see below).
    pool  = index["pools"][type]        if single else index["pool_all"]
    folds = index["folds_by_type"][type] if single else index["folds_all"]
    emap  = index["exact_by_type"][type] if single else index["exact_all"]
    if not pool:
        return []

    best: dict = {}   # id -> {"score", "via", "matched"}  (score = raw similarity)

    def _add(c, score):
        cid = canonical.get(c["id"], c["id"])   # a duplicate resolves to its survivor
        cur = best.get(cid)
        if not cur or score > cur["score"]:
            best[cid] = {"score": float(score), "via": c["via"], "matched": c["raw"]}

    for c in emap.get(nq, []):           # exact (accent-preserving), O(1)
        _add(c, 100.0)

    limit = max(k * 5, 50)
    try:
        from rapidfuzz import process, fuzz
        # folds are already normalized → processor=None skips rapidfuzz's
        # per-comparison preprocessing (meaningfully faster over a big pool).
        for _, score, i in process.extract(fq, folds, scorer=fuzz.WRatio,
                                            processor=None, limit=limit,
                                            score_cutoff=55):
            _add(pool[i], 100.0 if pool[i]["norm"] == nq else score)
    except ImportError:
        import difflib
        for c in pool:
            if c["norm"] == nq:
                continue
            r = difflib.SequenceMatcher(None, fq, c["fold"]).ratio() * 100.0
            if r >= 55:
                _add(c, r)

    # Parent context is a SOFT preference: a strong string match OUTSIDE the
    # context (e.g. a district-seat town that lives under the county, not the
    # district) still beats a weak in-context match, while same-named places are
    # tie-broken toward the context. `score` stays the raw similarity so callers
    # can reject low-similarity guesses on real similarity (not the boost).
    def _sort_key(kv):
        cid, m = kv
        boost = _AUTH_PARENT_BOOST if (parent and _auth_is_descendant(by_id, cid, parent)) else 0.0
        # primary tie-break: adjusted score; secondary: matched via primary name
        return (-(m["score"] + boost), _auth_via_rank(m["via"]))

    out = []
    for cid, m in sorted(best.items(), key=_sort_key)[:k]:
        v = by_id.get(cid, {})
        out.append({**v, "score": round(m["score"], 1),
                    "via": m["via"], "matched": m["matched"]})
    return out


@app.get("/api/authority/resolve")
def api_authority_resolve(q: str = Query(...), type: Optional[str] = Query(None),
                          parent: Optional[str] = Query(None), k: int = Query(8),
                          name: Optional[str] = Query(None)):
    """Fuzzy-match a place string against the authority; return top-k candidates."""
    return {"query": q, "candidates": _authority_match(q, type, parent, k, name)}


@app.get("/api/authority/children")
def api_authority_children(parent: Optional[str] = Query(None),
                           name: Optional[str] = Query(None)):
    """List entities directly under `parent`; omit `parent` for the roots
    (entities with no parent — counties for places, top groups for industries).
    Authority-agnostic, so it powers the context pickers for any authority."""
    index = _load_authority(name)
    by_id = index["by_id"]
    if parent:
        ids = index["children"].get(parent, [])
    else:
        ids = [i for i, v in by_id.items() if not v.get("parent")]
    items = sorted((by_id[i] for i in ids if i in by_id),
                   key=lambda v: (v.get("name") or ""))
    return {"parent": parent, "count": len(items), "items": items}


@app.get("/api/authority/entity")
def api_authority_entity(id: str = Query(...), name: Optional[str] = Query(None)):
    index = _load_authority(name)
    v = index["by_id"].get(id)
    if not v:
        raise HTTPException(status_code=404, detail=f"Entity not found: {id}")
    canon = (index.get("canonical") or {}).get(id, id)
    return {**v, "edges": (index.get("edges_by_id") or {}).get(id, []),
            "canonical_id": canon}


class AuthorityAssign(BaseModel):
    id:     Optional[str] = None    # entity id, or null/omitted to clear
    source: Optional[str] = "human"
    name:   Optional[str] = None    # authority filename override


@app.post("/api/page/shape/authority")
def api_shape_authority(folder: str = Query(...), stem: str = Query(...),
                        idx: int = Query(...), body: AuthorityAssign = ...):
    """Assign (or clear) the resolved authority entity on one shape."""
    d  = _resolve_folder(folder)
    jf = d / f"{stem}.json"
    if not jf.exists():
        raise HTTPException(status_code=404, detail=f"JSON not found: {jf}")
    data   = json.loads(jf.read_text(encoding="utf-8"))
    shapes = data.get("shapes", [])
    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail=f"Shape index {idx} out of range")
    shape = shapes[idx]
    if not body.id:
        shape.pop("authority", None)
        _write_json(jf, data)
        return {"ok": True, "authority": None}
    v = _load_authority(body.name)["by_id"].get(body.id)
    if not v:
        raise HTTPException(status_code=404, detail=f"Entity not found: {body.id}")
    import datetime as _dt
    shape["authority"] = {
        "id":            v["id"],
        "name":          v["name"],
        "type":          v["type"],
        "parent":        v["parent"],
        "county_name":   v.get("county_name"),
        "district_name": v.get("district_name"),
        "lat":           v.get("lat"),
        "lon":           v.get("lon"),
        "source":        body.source or "human",
        "ts":            _dt.datetime.utcnow().isoformat() + "Z",
    }
    if (body.source or "human") == "human" and _identity.stamp():
        shape["authority"]["by"] = _identity.stamp()
    _write_json(jf, data)
    return {"ok": True, "authority": shape["authority"]}


class PageFlagsUpdate(BaseModel):
    flags: dict


def _stamp_status(flags: dict) -> None:
    """A page's status has just changed: write down who did it and when
    (`status_by`, `status_at`; `verified_by`, `verified_at` when the page
    became verified, and those stay when the status moves on). Nothing is
    written for the local caller of a single-user instance."""
    who = _identity.stamp()
    if not who:
        return
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    flags["status_by"], flags["status_at"] = who, at
    if flags.get("status") == "verified":
        flags["verified_by"], flags["verified_at"] = who, at


@app.patch("/api/page/flags")
def api_page_flags(folder: str = Query(...), stem: str = Query(...),
                   body: PageFlagsUpdate = ...):
    """Merge top-level keys into a page's `flags` object (page-level metadata
    such as the per-table authority context). Last-writer-wins per key."""
    d  = _resolve_folder(folder)
    jf = d / f"{stem}.json"
    if not jf.exists():
        raise HTTPException(status_code=404, detail=f"JSON not found: {jf}")
    data = json.loads(jf.read_text(encoding="utf-8"))
    flags = data.get("flags") or {}
    old_status = flags.get("status") or "predicted"
    flags.update(body.flags or {})
    if "status" in (body.flags or {}) and flags.get("status") != old_status:
        _stamp_status(flags)
    data["flags"] = flags
    _write_json(jf, data)
    # correction telemetry (P10.6): predicted → corrected/verified gets diffed
    # against the stored prediction — the free, continuous learning curve
    if "status" in (body.flags or {}) and flags.get("status") != old_status:
        from app import training_meta
        training_meta.record_correction(d.parent, stem,
                                        old_status, flags["status"])
    return {"ok": True, "flags": flags}


# ---------------------------------------------------------------------------
# Structured extraction — per-project JSON schemas + per-shape structured data
# ---------------------------------------------------------------------------

def _schemas_dir(folder: str) -> Path:
    """Project-level schemas live next to annotations/ at <project>/schemas/."""
    return _resolve_folder(folder).parent / "schemas"


def _safe_schema_name(name: str) -> str:
    base = re.sub(r"[^A-Za-z0-9_\- ]+", "", (name or "")).strip().replace(" ", "_")
    return base or "schema"


@app.get("/api/schemas")
def api_list_schemas(folder: str = Query(...)):
    """List the project's JSON extraction schemas (<project>/schemas/*.json)."""
    sdir = _schemas_dir(folder)
    out = []
    if sdir.exists():
        for p in sorted(sdir.glob("*.json")):
            try:
                out.append({"name": p.stem, "schema": json.loads(p.read_text(encoding="utf-8"))})
            except Exception as e:
                out.append({"name": p.stem, "error": str(e)})
    return {"schemas": out}


@app.put("/api/schemas")
def api_save_schema(folder: str = Query(...), name: str = Query(...),
                    schema_obj: dict = ...):
    """Save a JSON schema (the request body IS the schema object)."""
    sdir = _schemas_dir(folder)
    sdir.mkdir(parents=True, exist_ok=True)
    fname = _safe_schema_name(name)
    (sdir / f"{fname}.json").write_text(
        json.dumps(schema_obj, indent=2, ensure_ascii=False), encoding="utf-8")
    # a field can be written by one schema only (app/structured.py): say
    # which fields of this schema another schema of the project also names
    from app import structured as _st
    mine, shared = set(_st.schema_fields(schema_obj)), []
    for p in sorted(sdir.glob("*.json")):
        if p.stem == fname:
            continue
        try:
            other = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        shared += [{"field": f, "schema": p.stem} for f in _st.schema_fields(other) if f in mine]
    return {"ok": True, "name": fname, "shared_fields": shared}


@app.get("/api/schemas/catalog")
def api_schema_catalog():
    """Every project's extraction schemas (project, name, the schema), so a
    schema made for one volume can be copied to the next from the editor."""
    out = []
    if PROJECTS_ROOT.exists():
        for pdir in sorted(PROJECTS_ROOT.iterdir()):
            sdir = pdir / "schemas"
            if not pdir.is_dir() or not sdir.is_dir():
                continue
            for f in sorted(sdir.glob("*.json")):
                try:
                    out.append({"project": pdir.name, "name": f.stem,
                                "schema": json.loads(f.read_text(encoding="utf-8"))})
                except Exception:
                    continue
    return {"schemas": out}


class SchemaCopy(BaseModel):
    from_project: str
    name:         str
    as_name:      Optional[str] = None     # default: the same name


@app.post("/api/schemas/copy")
def api_copy_schema(folder: str = Query(...), body: SchemaCopy = ...):
    """Copy another project's schema into this project's schemas/ folder
    (never overwrites: 409 when the name is taken here)."""
    if not body.from_project or any(ch in body.from_project for ch in "/\\") or body.from_project.startswith("."):
        raise HTTPException(status_code=400, detail="from_project must be a project name")
    _require(body.from_project, "view")
    src = PROJECTS_ROOT / body.from_project / "schemas" / f"{_safe_schema_name(body.name)}.json"
    if not src.exists():
        raise HTTPException(status_code=404, detail=f"No schema {body.name!r} in project {body.from_project!r}")
    sdir = _schemas_dir(folder)
    sdir.mkdir(parents=True, exist_ok=True)
    fname = _safe_schema_name(body.as_name or body.name)
    dst = sdir / f"{fname}.json"
    if dst.exists():
        raise HTTPException(status_code=409, detail=f"This project already has a schema named {fname!r}")
    dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    return {"ok": True, "name": fname, "from_project": body.from_project}


@app.delete("/api/schemas")
def api_delete_schema(folder: str = Query(...), name: str = Query(...)):
    p = _schemas_dir(folder) / f"{_safe_schema_name(name)}.json"
    if p.exists():
        p.unlink()
    return {"ok": True}


class StructuredSave(BaseModel):
    data: Optional[dict] = None          # null/omitted to clear
    schema_name: Optional[str] = None


@app.patch("/api/page/shape/structured")
def api_shape_structured(folder: str = Query(...), stem: str = Query(...),
                         idx: int = Query(...), body: StructuredSave = ...):
    """Save the human-edited structured record for a shape (or clear it)."""
    d  = _resolve_folder(folder)
    jf = d / f"{stem}.json"
    if not jf.exists():
        raise HTTPException(status_code=404, detail=f"JSON not found: {jf}")
    data   = json.loads(jf.read_text(encoding="utf-8"))
    shapes = data.get("shapes", [])
    if idx < 0 or idx >= len(shapes):
        raise HTTPException(status_code=400, detail="Shape index out of range")
    shape = shapes[idx]
    if body.data is None:
        shape.pop("structured", None)
        _write_json(jf, data)
        return {"ok": True, "structured": None}
    # every top-level field whose value changed is marked as edited by hand:
    # a later run of its schema leaves it alone (app/structured.py)
    from app import structured as _st
    import datetime as _dt
    st = _st.apply_edit(shape.get("structured"), body.data, body.schema_name,
                        _dt.datetime.utcnow().isoformat() + "Z")
    shape["structured"] = st
    _write_json(jf, data)
    return {"ok": True, "structured": st}


# ---------------------------------------------------------------------------
# Authority — batch resolution across pages / columns (server-side, in-process)
# ---------------------------------------------------------------------------

_DITTO_RE = re.compile(r'^[\s.,\-–—―_=~:;"\'’‘”“„«»<>]+$')
_DITTO_WORDS = {"do", "dto", "ditto", "detto", "idem", "id", "ua", "uaz",
                "ugyanaz", "ugyanott", "uo", "uott", "azelobbi"}


def _auth_is_ditto(s: str) -> bool:
    s = (s or "").strip()
    if not s:
        return False
    if _DITTO_RE.match(s):
        return True
    return re.sub(r"[.\s]", "", s.lower()) in _DITTO_WORDS


_AUTH_MAX_QLEN = 80   # a single place/industry name is short; longer = not a name


def _auth_resolvable(s: str) -> bool:
    """Worth a lookup: has ≥2 non-space chars and isn't an insanely long blob
    (a mis-segmented paragraph etc., which would never be a single entity)."""
    s = (s or "").strip()
    return len(re.sub(r"\s", "", s)) >= 2 and len(s) <= _AUTH_MAX_QLEN


def _auth_layer_text(human, ocr, llm, pdf, layer):
    h, o, l, p = (human or "").strip(), (ocr or "").strip(), (llm or "").strip(), (pdf or "").strip()
    if layer == "human":    return h
    if layer == "ocr":      return o
    if layer == "llm":      return l
    if layer == "pdf":      return p
    if layer == "best_ocr": return h or o or l
    if layer == "best_pdf": return h or l or o or p
    return h or l or o      # best_llm (default)


def _auth_obj_from_cand(cand: dict, source: str) -> dict:
    import datetime as _dt
    out = {k: cand.get(k) for k in ("id", "name", "type", "parent",
                                    "county_name", "district_name", "lat", "lon",
                                    "score", "via")}
    out["source"] = source
    out["ts"] = _dt.datetime.utcnow().isoformat() + "Z"
    return out


def _parse_col_ranges(col_filter: Optional[str]):
    """1-indexed column spec → predicate on super_column (1-indexed). None = all."""
    if not col_filter or not col_filter.strip():
        return None
    ranges = []
    for part in col_filter.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            if "-" in part:
                lo_s, _, hi_s = part.partition("-")
                lo = int(lo_s) if lo_s.strip() else 1
                hi = int(hi_s) if hi_s.strip() else None
                ranges.append((lo, hi))
            else:
                v = int(part); ranges.append((v, v))
        except ValueError:
            pass
    return ranges


class AuthorityBatch(BaseModel):
    stems:       List[str] = []            # ordered page stems to consider
    pattern:     Optional[str] = None      # 1/0 cyclic over stems; 1 = process
    col_filter:  Optional[str] = None      # 1-indexed lattice columns / ranges
    name:        Optional[str] = None      # authority filename
    type:        Optional[str] = None      # restrict to one entity type
    layer:       str = "best_llm"          # which text layer to read
    overwrite:   bool = True               # re-resolve auto/empty (human always kept)
    use_context: bool = True               # use each page's per-table county/district context


@app.post("/api/authority/batch")
def api_authority_batch(folder: str = Query(...), body: AuthorityBatch = ...):
    """Resolve authority entities across many pages/columns in one server-side
    pass. Ditto marks inherit the entity above (per column, reading order);
    empty/1-char cells are skipped; existing manual (human) picks are kept."""
    d = _resolve_folder(folder)
    from collections import defaultdict

    # Page selection: cyclic 1/0 pattern over the given ordered stems.
    stems = [s for s in (body.stems or []) if s]
    if not stems:
        stems = [jf.stem for jf in sorted(d.glob("*.json"), key=lambda p: _page_sort_key(p.stem))]
    bits = [1 if p.strip() == "1" else 0 for p in (body.pattern or "").split(",") if p.strip() != ""]
    if not bits:
        bits = [1]
    pages = [s for i, s in enumerate(stems) if bits[i % len(bits)] == 1]

    col_ranges = _parse_col_ranges(body.col_filter)

    def col_allowed(sc):
        if col_ranges is None:
            return True
        return any(lo <= sc <= (hi if hi is not None else sc) for lo, hi in col_ranges)

    layer = body.layer or "best_llm"
    totals = dict(resolved=0, ditto=0, kept=0, skipped=0, nomatch=0)
    per_page = []

    for stem in pages:
        jf = d / f"{stem}.json"
        if not jf.exists():
            continue
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        shapes = data.get("shapes", [])
        ctx_map = (data.get("flags") or {}).get("authority_context") or {}
        pc = dict(resolved=0, ditto=0, kept=0, skipped=0, nomatch=0)

        # Group lattice cells by (table, super_column) within the column filter
        cols = defaultdict(list)
        for sh in shapes:
            sr, sc = sh.get("super_row"), sh.get("super_column")
            if sr is None or sc is None or not col_allowed(int(sc)):
                continue
            cols[(sh.get("table") or 0, int(sc))].append((int(sr), sh))

        changed = False
        for (tbl, sc), items in cols.items():
            items.sort(key=lambda x: x[0])                 # reading order, top→bottom
            parent = None
            if body.use_context:
                c = ctx_map.get(str(tbl)) or {}
                parent = c.get("district") or c.get("county")
            # `last` carries the entity for ditto inheritance, but ONLY within a
            # single lattice cell's internal rows — a ditto in a cell's top row
            # must not inherit from a different cell. Reset per cell below.
            last = None

            def handle(container, text):
                nonlocal last, changed
                cur = container.get("authority")
                if cur and cur.get("source") == "human":
                    pc["kept"] += 1; last = cur; return
                if _auth_is_ditto(text):
                    if last:
                        container["authority"] = {**last, "source": "auto", "via": "ditto",
                                                  "ts": _auth_obj_from_cand({}, "auto")["ts"]}
                        pc["ditto"] += 1; changed = True
                    else:
                        if container.pop("authority", None) is not None: changed = True
                        pc["skipped"] += 1
                    return
                if not _auth_resolvable(text):
                    if container.pop("authority", None) is not None: changed = True
                    pc["skipped"] += 1; return
                if not body.overwrite and cur:
                    pc["kept"] += 1; last = cur; return
                cands = _authority_match(text, body.type, parent, 1, body.name)
                # Reject low-similarity tops: no real string match → don't guess
                # (e.g. don't grab a random village just because of the context).
                if not cands or cands[0].get("score", 0) < _AUTH_MIN_ACCEPT:
                    if container.pop("authority", None) is not None: changed = True
                    pc["nomatch"] += 1; return
                container["authority"] = _auth_obj_from_cand(cands[0], "auto")
                last = container["authority"]; pc["resolved"] += 1; changed = True

            for _sr, sh in items:
                last = None                          # ditto never crosses cells
                rows = (sh.get("row_struct") or {}).get("rows") or []
                if rows:
                    for r in rows:
                        handle(r, _auth_layer_text(r.get("human"), r.get("ocr"),
                                                   r.get("llm"), r.get("pdf"), layer))
                    # keep flat fields / row_struct in sync after edits
                    sh["row_struct"]["rows"] = rows
                else:
                    handle(sh, _auth_layer_text(
                        (sh.get("human_output") or {}).get("human_corrected_text"),
                        ((sh.get("tesseract_output") or {}).get("ocr_text") or
                         (sh.get("easyocr_output") or {}).get("ocr_text")),
                        (sh.get("openai_output") or {}).get("response"),
                        sh.get("pdf_text"), layer))

        if changed:
            _write_json(jf, data)
        for k in totals:
            totals[k] += pc[k]
        per_page.append({"stem": stem, **pc})

    return {"ok": True, "pages": len(pages), "totals": totals, "per_page": per_page,
            "authority": body.name or _AUTH_DEFAULT_FILE}


# ---------------------------------------------------------------------------
# Authority — unresolved worklist, apply-by-string, alias promotion, LLM pick
# ---------------------------------------------------------------------------

def _auth_select_pages(d, stems, pattern):
    """Ordered stems filtered by the cyclic 1/0 pattern (same as the batch op)."""
    stems = [s for s in (stems or []) if s]
    if not stems:
        stems = [jf.stem for jf in sorted(d.glob("*.json"), key=lambda p: _page_sort_key(p.stem))]
    bits = [1 if p.strip() == "1" else 0 for p in (pattern or "").split(",") if p.strip() != ""]
    if not bits:
        bits = [1]
    return [s for i, s in enumerate(stems) if bits[i % len(bits)] == 1]


def _auth_iter_units(shapes, col_allowed, layer):
    """Yield (shape_idx, container, row_n|None, text) for every lattice cell /
    internal row within the column filter, in reading order per column."""
    from collections import defaultdict
    cols = defaultdict(list)
    for i, sh in enumerate(shapes):
        sr, sc = sh.get("super_row"), sh.get("super_column")
        if sr is None or sc is None or not col_allowed(int(sc)):
            continue
        cols[(sh.get("table") or 0, int(sc))].append((int(sr), i, sh))
    for key in sorted(cols):
        items = cols[key]
        items.sort(key=lambda x: x[0])
        for _sr, i, sh in items:
            rows = (sh.get("row_struct") or {}).get("rows") or []
            if rows:
                for r in rows:
                    yield i, r, r.get("n"), _auth_layer_text(
                        r.get("human"), r.get("ocr"), r.get("llm"), r.get("pdf"), layer)
            else:
                yield i, sh, None, _auth_layer_text(
                    (sh.get("human_output") or {}).get("human_corrected_text"),
                    ((sh.get("tesseract_output") or {}).get("ocr_text") or
                     (sh.get("easyocr_output") or {}).get("ocr_text")),
                    (sh.get("openai_output") or {}).get("response"),
                    sh.get("pdf_text"), layer)


def _auth_col_pred(col_filter):
    ranges = _parse_col_ranges(col_filter)
    if ranges is None:
        return lambda sc: True
    return lambda sc: any(lo <= sc <= (hi if hi is not None else sc) for lo, hi in ranges)


class AuthorityScanBody(BaseModel):
    stems:      List[str] = []
    pattern:    Optional[str] = None
    col_filter: Optional[str] = None
    name:       Optional[str] = None       # authority filename
    type:       Optional[str] = None       # restrict candidate lookup to one type
    layer:      str = "best_llm"


@app.post("/api/authority/worklist")
def api_authority_worklist(folder: str = Query(...), body: AuthorityScanBody = ...):
    """Distinct unresolved strings across the selected pages/columns, grouped by
    folded form and sorted by frequency — fix the most common ones first, once."""
    from collections import Counter
    d = _resolve_folder(folder)
    index = _load_authority(body.name)
    strip = index.get("strip") or set()
    pages = _auth_select_pages(d, body.stems, body.pattern)
    col_allowed = _auth_col_pred(body.col_filter)

    groups: dict = {}   # fold -> {"count", "texts": Counter, "locations": []}
    for stem in pages:
        jf = d / f"{stem}.json"
        if not jf.exists():
            continue
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        for i, container, row_n, text in _auth_iter_units(data.get("shapes", []), col_allowed, body.layer):
            if container.get("authority"):
                continue
            if _auth_is_ditto(text) or not _auth_resolvable(text):
                continue
            fold = _auth_strip_status(_auth_fold(text), strip)
            if not fold:
                continue
            g = groups.setdefault(fold, {"count": 0, "texts": Counter(), "locations": []})
            g["count"] += 1
            g["texts"][text.strip()] += 1
            if len(g["locations"]) < 20:
                g["locations"].append({"stem": stem, "idx": i, "row": row_n})

    ordered = sorted(groups.items(), key=lambda kv: -kv[1]["count"])[:500]
    out = []
    for fold, g in ordered:
        display = g["texts"].most_common(1)[0][0]
        item = {"fold": fold, "text": display, "count": g["count"],
                "locations": g["locations"]}
        # Prefill candidates for the most frequent strings (one match per
        # distinct string — cheap thanks to the cached index).
        if len(out) < 200:
            item["candidates"] = _authority_match(display, body.type, None, 5, body.name)
        out.append(item)
    return {"groups": out, "distinct": len(groups),
            "total_unresolved": sum(g["count"] for g in groups.values()),
            "pages": len(pages), "authority": body.name or _AUTH_DEFAULT_FILE}


class AuthorityDuplicatesBody(BaseModel):
    stems:      List[str] = []
    pattern:    Optional[str] = None
    col_filter: Optional[str] = None
    min_count:  Optional[int] = None   # default: 2 (duplicates) / 1 (otherwise)
    unresolved: bool = False    # True = the counterpart report: units with
                                # text but NO resolved authority, grouped by
                                # folded text, min_count applies to the group
    lookup:     Optional[List[str]] = None   # entity IDs and/or resolved names:
                                # report ONLY units resolved to these (id =
                                # exact, name = accent-folded); groups follow
                                # the order of the terms; unmatched terms are
                                # returned in "not_found"


@app.post("/api/authority/duplicates")
def api_authority_duplicates(folder: str = Query(...),
                             body: AuthorityDuplicatesBody = ...):
    """Duplicate report: every resolved unit (internal row or whole cell)
    across the selected pages/columns, grouped by resolved entity id; only
    entities resolved in ≥ min_count places are returned. Each item carries
    the text layers and the crop band so the client can render an editable
    review table without loading the pages.

    With unresolved=True the filter flips: units whose best text is non-empty
    but which have NO authority, grouped by accent-folded text (identical
    strings cluster), sorted most-frequent first, min_count default 1.
    Structural blanks (cell- or row-level) are skipped in this mode."""
    d = _resolve_folder(folder)
    stems       = _auth_select_pages(d, body.stems, body.pattern)
    col_allowed = _auth_col_pred(body.col_filter)

    # Lookup terms: (raw, fold) preserving the user's order; a term matches a
    # resolved unit by exact entity id or accent-folded resolved name.
    terms = [(t.strip(), _auth_fold(t)) for t in (body.lookup or []) if t and t.strip()]
    terms_found: set = set()
    if terms:
        body.unresolved = False    # lookup targets RESOLVED units by definition

    groups: dict = {}       # entity id -> {"name","type","items":[...]}
    total_resolved = 0
    for stem in stems:
        jf = d / f"{stem}.json"
        if not jf.exists():
            continue
        try:
            shapes = json.loads(jf.read_text(encoding="utf-8")).get("shapes", [])
        except Exception:
            continue
        for idx, sh in enumerate(shapes):
            sr, sc = sh.get("super_row"), sh.get("super_column")
            if sr is None or sc is None or not col_allowed(int(sc)):
                continue
            base = {"stem": stem, "idx": idx, "table": sh.get("table") or 0,
                    "super_row": sr, "super_col": sc}
            rows = (sh.get("row_struct") or {}).get("rows") or []
            units = []
            if rows:
                for ri, r in enumerate(rows):
                    units.append(dict(base, row_i=ri, row_n=r.get("n") or ri + 1,
                                      y0=r.get("y0"), y1=r.get("y1"),
                                      pdf=r.get("pdf") or "", ocr=r.get("ocr") or "",
                                      llm=r.get("llm") or "", human=r.get("human") or "",
                                      authority=r.get("authority"),
                                      blank=bool(r.get("blank"))))
            else:
                units.append(dict(base, row_i=None, row_n=None, y0=None, y1=None,
                                  pdf=(sh.get("pdf_text") or "")[:300],
                                  ocr=((sh.get("tesseract_output") or {}).get("ocr_text")
                                       or (sh.get("easyocr_output") or {}).get("ocr_text") or "")[:300],
                                  llm=((sh.get("openai_output") or {}).get("response") or "")[:300],
                                  human=(sh.get("human_output") or {}).get("human_corrected_text") or "",
                                  authority=sh.get("authority"),
                                  blank=bool(sh.get("blank"))))
            for u in units:
                blank = u.pop("blank", False)
                a = u.get("authority")
                resolved = bool(a and a.get("id"))
                if resolved:
                    total_resolved += 1
                if body.unresolved:
                    if resolved or blank:
                        continue
                    best = (u["human"] or u["llm"] or u["ocr"] or u["pdf"] or "").strip()
                    if not best:
                        continue
                    key = _auth_fold(best)
                    if not key:
                        continue
                    u["authority"] = None
                    g = groups.setdefault(key, {"id": key, "name": best,
                                                "type": None, "items": []})
                    g["items"].append(u)
                else:
                    if not resolved:
                        continue
                    if terms:
                        afold = _auth_fold(a.get("name") or "")
                        hit = [i for i, (raw, fold) in enumerate(terms)
                               if raw == a["id"] or (fold and fold == afold)]
                        if not hit:
                            continue
                        terms_found.update(hit)
                        ordv = min(hit)
                    g = groups.setdefault(a["id"], {
                        "id": a["id"], "name": a.get("name") or a["id"],
                        "type": a.get("type"), "items": []})
                    if terms:
                        g["_ord"] = min(g.get("_ord", 10**9), ordv)
                    g["items"].append(u)

    loose = body.unresolved or bool(terms)   # these modes list singles too
    floor = max(1 if loose else 2,
                body.min_count if body.min_count is not None
                else (1 if loose else 2))
    out = [g for g in groups.values() if len(g["items"]) >= floor]
    for g in out:
        g["count"] = len(g["items"])
    if terms:
        out.sort(key=lambda g: g.get("_ord", 10**9))   # the user's list order
        for g in out:
            g.pop("_ord", None)
    elif body.unresolved:
        out.sort(key=lambda g: (-g["count"], (g["name"] or "").casefold()))
    else:
        out.sort(key=lambda g: (g["name"] or "").casefold())
    # Cap the payload: whole groups are kept until ~3000 items are reached.
    truncated, kept, n_items = False, [], 0
    for g in out:
        if n_items >= 3000:
            truncated = True
            break
        kept.append(g)
        n_items += g["count"]
    return {"pages": len(stems), "total_resolved": total_resolved,
            "distinct_entities": len(groups), "duplicate_entities": len(kept),
            "mode": ("lookup" if terms else
                     "unresolved" if body.unresolved else "duplicates"),
            "not_found": [raw for i, (raw, _f) in enumerate(terms)
                          if i not in terms_found] if terms else [],
            "truncated": truncated, "groups": kept}


class AuthorityApplyString(BaseModel):
    stems:      List[str] = []
    pattern:    Optional[str] = None
    col_filter: Optional[str] = None
    name:       Optional[str] = None
    layer:      str = "best_llm"
    fold:       str                        # target folded string from the worklist
    entity_id:  str                        # chosen entity


@app.post("/api/authority/apply_string")
def api_authority_apply_string(folder: str = Query(...), body: AuthorityApplyString = ...):
    """Resolve EVERY unresolved cell/row whose folded text equals `fold` to the
    chosen entity — one human decision applied to all occurrences. Written with
    source='human' (it is a human decision), so batches keep it."""
    d = _resolve_folder(folder)
    index = _load_authority(body.name)
    strip = index.get("strip") or set()
    v = index["by_id"].get(body.entity_id)
    if not v:
        raise HTTPException(status_code=404, detail=f"Entity not found: {body.entity_id}")
    proto = _auth_obj_from_cand({**v, "score": 100.0, "via": "worklist"}, "human")

    pages = _auth_select_pages(d, body.stems, body.pattern)
    col_allowed = _auth_col_pred(body.col_filter)
    applied, pages_changed = 0, 0
    for stem in pages:
        jf = d / f"{stem}.json"
        if not jf.exists():
            continue
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        changed = False
        for i, container, row_n, text in _auth_iter_units(data.get("shapes", []), col_allowed, body.layer):
            if container.get("authority"):
                continue
            if _auth_is_ditto(text) or not _auth_resolvable(text):
                continue
            if _auth_strip_status(_auth_fold(text), strip) != body.fold:
                continue
            container["authority"] = dict(proto)
            applied += 1
            changed = True
        if changed:
            _write_json(jf, data)
            pages_changed += 1
    return {"ok": True, "applied": applied, "pages_changed": pages_changed,
            "entity": {"id": v["id"], "name": v["name"]}}


@app.post("/api/authority/alias_candidates")
def api_authority_alias_candidates(folder: str = Query(...), body: AuthorityScanBody = ...):
    """Strings a human resolved to an entity that are NOT yet a name/alias of
    that entity in the authority file — candidates for alias promotion, so
    every future project matches them automatically."""
    from collections import Counter
    d = _resolve_folder(folder)
    index = _load_authority(body.name)
    strip = index.get("strip") or set()
    known: dict = {}                       # id -> set of known folds
    for c in index["pool_all"]:
        known.setdefault(c["id"], set()).add(c["fold"])

    pages = _auth_select_pages(d, body.stems, body.pattern)
    col_allowed = _auth_col_pred(body.col_filter)
    cands: dict = {}                       # (id, fold) -> {"count", "texts": Counter, "name"}
    for stem in pages:
        jf = d / f"{stem}.json"
        if not jf.exists():
            continue
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        for i, container, row_n, text in _auth_iter_units(data.get("shapes", []), col_allowed, body.layer):
            a = container.get("authority")
            if not a or a.get("source") != "human" or a.get("via") == "ditto":
                continue
            if _auth_is_ditto(text) or not _auth_resolvable(text):
                continue
            eid = a.get("id")
            if eid not in known:           # belongs to a different authority
                continue
            fold = _auth_strip_status(_auth_fold(text), strip)
            if not fold or fold in known[eid]:
                continue
            c = cands.setdefault((eid, fold), {"count": 0, "texts": Counter(),
                                               "name": a.get("name")})
            c["count"] += 1
            c["texts"][text.strip()] += 1

    out = [{"id": eid, "entity_name": c["name"],
            "alias": c["texts"].most_common(1)[0][0], "count": c["count"]}
           for (eid, fold), c in sorted(cands.items(), key=lambda kv: -kv[1]["count"])[:300]]
    return {"candidates": out, "authority": body.name or _AUTH_DEFAULT_FILE}


class AuthorityPromote(BaseModel):
    name:    Optional[str] = None
    aliases: List[dict] = []               # [{id, alias}]


@app.post("/api/authority/promote_aliases")
def api_authority_promote_aliases(body: AuthorityPromote = ...):
    """Append human-confirmed aliases to the authority FILE (source
    'econai_confirmed'). The file is git-tracked — review the diff before
    committing. The matcher picks the change up automatically (mtime cache)."""
    fname = body.name or _AUTH_DEFAULT_FILE
    path = AUTHORITIES_DIR / fname
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Authority file not found: {fname}")
    data = json.loads(path.read_text(encoding="utf-8"))
    by_id = {e.get("id"): e for e in data.get("entities", [])}
    added = 0
    for a in body.aliases:
        e = by_id.get(a.get("id"))
        alias = (a.get("alias") or "").strip()
        if not e or not alias:
            continue
        existing = {_auth_norm(x.get("name", "")) for x in (e.get("aliases") or [])}
        existing.add(_auth_norm(e.get("name") or ""))
        for sl in (e.get("slices") or []):
            existing.add(_auth_norm(sl.get("name") or ""))
        if _auth_norm(alias) in existing:
            continue
        e.setdefault("aliases", []).append({"name": alias, "source": "econai_confirmed"})
        added += 1
    if added:
        counts = data.get("counts")
        if isinstance(counts, dict) and "aliases" in counts:
            counts["aliases"] = counts["aliases"] + added
        _write_json(path, data)
    return {"ok": True, "added": added, "file": fname}


# ── Write primitives: mint an entity, add a slice, add an edge ───────────────
# The three operations the record-level resolve needs (knowledge_base/13 §2.2:
# same → slice, new → mint, successor → mint + edge; duplicates → edge). All
# three are read-modify-write of the git-tracked authority file under one
# lock; the matcher picks the change up through its mtime cache.

_AUTH_WRITE_LOCK = threading.Lock()
AUTH_EDGE_TYPES = ("rename", "merger", "split", "legal_form", "successor", "duplicate_of")


def _auth_file_update(fname: str, fn) -> dict:
    """Apply `fn(data) -> result` to the authority file under the write lock,
    refresh `counts` and `slices_present`, write atomically. Returns fn's result."""
    path = AUTHORITIES_DIR / fname
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Authority file not found: {fname}")
    with _AUTH_WRITE_LOCK:
        sess = _AUTH_SESSIONS.get(fname)
        if sess:                                  # in memory; new entities join the index at once
            data = sess["data"]
            ents = data.setdefault("entities", [])
            n0 = len(ents)
            result = fn(data)
            for e in ents[n0:]:
                _auth_index_add_entity(sess["index"], data, e)
            sess["dirty"] = True
            if time.time() - sess["last_flush"] > _AUTH_FLUSH_EVERY:
                _auth_session_flush(fname)
            return result
        data = json.loads(path.read_text(encoding="utf-8"))
        result = fn(data)
        counts = data.setdefault("counts", {})
        if isinstance(counts, dict):
            counts["entities"] = len(data.get("entities") or [])
            counts["aliases"] = sum(len(e.get("aliases") or []) for e in data.get("entities") or [])
            counts["edges"] = len(data.get("edges") or [])
        years = {sl.get("as_of") for e in data.get("entities") or []
                 for sl in (e.get("slices") or []) if sl.get("as_of") is not None}
        data["slices_present"] = sorted(years, key=lambda y: str(y))
        _write_json(path, data)
    return result


def _auth_next_id(data: dict) -> str:
    """Opaque sequential id from the file's `id_scheme` {prefix, width}
    (decision 13 §5.1): one more than the largest numeric suffix in use."""
    scheme = data.get("id_scheme") or {}
    prefix, width = scheme.get("prefix"), int(scheme.get("width") or 6)
    if not prefix:
        raise HTTPException(status_code=400, detail=(
            "This authority declares no id_scheme {prefix, width}; minting needs one."))
    return f"{prefix}{_auth_id_hi(data, prefix) + 1:0{width}d}"


def _auth_id_hi(data: dict, prefix: str) -> int:
    """The largest numeric id suffix ever given out: those in use, and
    `id_scheme.last`, which remembers removed entities (an id is never
    given to a second entity)."""
    hi = 0
    try:
        hi = int((data.get("id_scheme") or {}).get("last") or 0)
    except (TypeError, ValueError):
        pass
    for e in data.get("entities") or []:
        i = str(e.get("id") or "")
        if i.startswith(prefix) and i[len(prefix):].isdigit():
            hi = max(hi, int(i[len(prefix):]))
    return hi


def _auth_clean_alias(a) -> Optional[dict]:
    if isinstance(a, str):
        a = {"name": a}
    nm = (a.get("name") or "").strip() if isinstance(a, dict) else ""
    if not nm:
        return None
    out = {"name": nm, "source": a.get("source") or "econai"}
    if a.get("lang"):
        out["lang"] = a["lang"]
    return out


def _auth_clean_slice(sl: dict, fallback_name: str, fallback_type) -> dict:
    out = {"as_of": sl.get("as_of"), "source": sl.get("source") or "econai",
           "type": sl.get("type") or fallback_type,
           "parent": sl.get("parent"), "name": sl.get("name") or fallback_name,
           "attrs": sl.get("attrs") or {}}
    if sl.get("provenance"):
        out["provenance"] = sl["provenance"]      # {project, stem, group_id | idx, row}
    if sl.get("seq") is not None:
        out["seq"] = sl["seq"]                    # position in its source (sequence prior)
    return out


class AuthorityMint(BaseModel):
    name:   Optional[str] = None               # authority file
    entity: dict                               # {name, type, aliases[], attrs, xref}
    slice:  Optional[dict] = None              # first slice (as_of, source, provenance…)


@app.post("/api/authority/mint")
def api_authority_mint(body: AuthorityMint):
    """Create a new entity (outcome "new"): opaque sequential id, display
    name = the name given, optional aliases with `lang`, first slice with
    provenance. Returns the entity plus `existing_exact`: ids whose
    normalised name or alias equals the new name, so a caller can warn
    before minting a duplicate (minting one is still allowed — it is fixed
    later by a duplicate_of edge, never by rewriting ids)."""
    fname = body.name or _AUTH_DEFAULT_FILE
    nm = (body.entity.get("name") or "").strip()
    if not nm:
        raise HTTPException(status_code=400, detail="entity.name is required")

    def _do(data):
        types = data.get("entity_types") or []
        et = body.entity.get("type") or (types[0] if len(types) == 1 else None)
        if types and et not in types:
            raise HTTPException(status_code=400, detail=f"entity.type must be one of {types}")
        key = _auth_norm(nm)
        existing = [e["id"] for e in data.get("entities") or []
                    if _auth_norm(e.get("name") or "") == key
                    or any(_auth_norm(a.get("name") or "") == key for a in (e.get("aliases") or []))]
        ent = {"id": _auth_next_id(data), "name": nm,
               "aliases": [x for x in (_auth_clean_alias(a) for a in (body.entity.get("aliases") or [])) if x],
               "xref": body.entity.get("xref") or {},
               "attrs": body.entity.get("attrs") or {},
               "slices": [_auth_clean_slice(body.slice, nm, et)] if body.slice else []}
        if et:
            ent["type"] = et
        data.setdefault("entities", []).append(ent)
        return {"ok": True, "entity": ent, "existing_exact": existing, "file": fname}
    return _auth_file_update(fname, _do)


class AuthoritySlice(BaseModel):
    name:  Optional[str] = None
    id:    str
    slice: dict
    alias: Optional[dict] = None               # the name as printed, if it differs: {name, lang, source}


@app.post("/api/authority/slice")
def api_authority_slice(body: AuthoritySlice):
    """Attach a source-year slice to an existing entity (outcome "same"), and
    optionally the name as printed as a new alias. Idempotent on
    (as_of, source, provenance): re-running a batch replaces, never stacks."""
    fname = body.name or _AUTH_DEFAULT_FILE

    def _do(data):
        e = next((x for x in data.get("entities") or [] if x.get("id") == body.id), None)
        if not e:
            raise HTTPException(status_code=404, detail=f"Entity not found: {body.id}")
        s0 = (e.get("slices") or [{}])[0]
        sl = _auth_clean_slice(body.slice, e.get("name") or "", e.get("type") or s0.get("type"))
        def _sig(x):
            return (x.get("as_of"), x.get("source"), json.dumps(x.get("provenance"), sort_keys=True))
        slices = e.setdefault("slices", [])
        replaced = False
        for i, old in enumerate(slices):
            if _sig(old) == _sig(sl):
                slices[i] = sl; replaced = True; break
        if not replaced:
            slices.append(sl)
        added_alias = False
        a = _auth_clean_alias(body.alias) if body.alias else None
        if a:
            known = {_auth_norm(e.get("name") or "")} | {_auth_norm(x.get("name") or "") for x in e.get("aliases") or []}
            if _auth_norm(a["name"]) not in known:
                e.setdefault("aliases", []).append(a); added_alias = True
        return {"ok": True, "id": body.id, "replaced": replaced, "added_alias": added_alias,
                "n_slices": len(slices), "file": fname}
    return _auth_file_update(fname, _do)


class AuthorityEdge(BaseModel):
    name:    Optional[str] = None
    from_id: str = Field(..., alias="from")
    to_id:   str = Field(..., alias="to")
    type:    str
    as_of:   Optional[Any] = None
    source:  Optional[str] = None
    note:    Optional[str] = None
    model_config = {"populate_by_name": True}


@app.post("/api/authority/edge")
def api_authority_edge(body: AuthorityEdge):
    """Typed entity→entity link: rename / merger / split / legal_form /
    successor (outcome "successor") and duplicate_of (decision 13 §5.3: two
    ids that are one entity are joined by an edge; ids are never rewritten).
    Both ids must exist; an identical edge is not stacked; a duplicate_of
    that would form a cycle is refused."""
    fname = body.name or _AUTH_DEFAULT_FILE
    if body.type not in AUTH_EDGE_TYPES:
        raise HTTPException(status_code=400, detail=f"type must be one of {AUTH_EDGE_TYPES}")
    if body.from_id == body.to_id:
        raise HTTPException(status_code=400, detail="from and to must differ")

    def _do(data):
        ids = {e.get("id") for e in data.get("entities") or []}
        for i in (body.from_id, body.to_id):
            if i not in ids:
                raise HTTPException(status_code=404, detail=f"Entity not found: {i}")
        edges = data.setdefault("edges", [])
        if body.type == "duplicate_of":
            dup = {ed["from"]: ed["to"] for ed in edges if ed.get("type") == "duplicate_of"}
            cur, seen = body.to_id, set()
            while cur in dup and cur not in seen:
                seen.add(cur); cur = dup[cur]
            if cur == body.from_id:
                raise HTTPException(status_code=400, detail="duplicate_of would form a cycle")
        ed = {"from": body.from_id, "to": body.to_id, "type": body.type,
              "as_of": body.as_of, "source": body.source or "econai",
              "note": body.note, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        for old in edges:
            if all(old.get(k) == ed[k] for k in ("from", "to", "type", "as_of")):
                return {"ok": True, "edge": old, "added": False, "file": fname}
        edges.append(ed)
        return {"ok": True, "edge": ed, "added": True, "file": fname}
    return _auth_file_update(fname, _do)


class AuthorityMerge(BaseModel):
    name:   Optional[str] = None
    ids:    List[str]
    source: Optional[str] = None
    note:   Optional[str] = None


def _auth_dup_groups(data: dict) -> tuple:
    """(canonical, members) from the file's duplicate_of edges, as the index
    computes them, for use inside a file update."""
    dup = {ed["from"]: ed["to"] for ed in data.get("edges") or []
           if ed.get("type") == "duplicate_of" and ed.get("from") and ed.get("to")}
    canonical, members = {}, {}
    for a in dup:
        cur, seen = a, set()
        while cur in dup and cur not in seen:
            seen.add(cur); cur = dup[cur]
        canonical[a] = cur
        members.setdefault(cur, []).append(a)
    return canonical, members


@app.post("/api/authority/merge")
def api_authority_merge(body: AuthorityMerge):
    """Two entities are one (13 §5.3): a duplicate_of edge from the loser to
    the survivor; ids are never rewritten and both keep resolving. The
    survivor is the LOWER id of the two groups' survivors (the first
    minted, so a chain keeps its oldest name); an entity already merged is
    taken by its survivor. Returns the same-year conflicts: years (sources)
    in which BOTH groups hold a slice — evidence that they are two firms,
    or that one year lists the firm twice — shown, not blocking."""
    fname = body.name or _AUTH_DEFAULT_FILE
    ids = [str(x).strip() for x in body.ids if str(x).strip()]
    if len(ids) != 2 or ids[0] == ids[1]:
        raise HTTPException(status_code=400, detail="ids must be two different entity ids")

    def _do(data):
        by_id = {e.get("id"): e for e in data.get("entities") or [] if e.get("id")}
        for i in ids:
            if i not in by_id:
                raise HTTPException(status_code=404, detail=f"Entity not found: {i}")
        canonical, members = _auth_dup_groups(data)
        a, b = (canonical.get(i, i) for i in ids)
        if a == b:
            return {"ok": True, "survivor": a, "loser": None, "added": False, "conflicts": [], "file": fname}
        survivor, loser = min(a, b), max(a, b)
        groups = {x: [x] + members.get(x, []) for x in (a, b)}

        def _years(x):
            out = {}
            for m in groups[x]:
                for sl in (by_id.get(m) or {}).get("slices") or []:
                    out.setdefault((sl.get("as_of"), sl.get("source")), []).append(sl.get("name") or by_id[m].get("name"))
            return out
        ya, yb = _years(survivor), _years(loser)
        conflicts = [{"as_of": k[0], "source": k[1], "survivor_names": ya[k], "loser_names": yb[k]}
                     for k in sorted(set(ya) & set(yb), key=lambda k: (str(k[0]), str(k[1])))]
        ed = {"from": loser, "to": survivor, "type": "duplicate_of", "as_of": None,
              "source": body.source or "econai", "note": body.note,
              "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        data.setdefault("edges", []).append(ed)
        return {"ok": True, "survivor": survivor, "loser": loser, "edge": ed, "added": True,
                "survivor_name": by_id[survivor].get("name"), "loser_name": by_id[loser].get("name"),
                "conflicts": conflicts, "file": fname}
    return _auth_file_update(fname, _do)


class AuthorityUnmerge(BaseModel):
    name: Optional[str] = None
    id:   str


@app.post("/api/authority/unmerge")
def api_authority_unmerge(body: AuthorityUnmerge):
    """Undo a merge: drop every duplicate_of edge FROM `id` (the loser), so
    it is its own entity again with the slices it always kept."""
    fname = body.name or _AUTH_DEFAULT_FILE

    def _do(data):
        edges = data.get("edges") or []
        keep = [ed for ed in edges if not (ed.get("type") == "duplicate_of" and ed.get("from") == body.id)]
        if len(keep) == len(edges):
            raise HTTPException(status_code=404, detail=f"{body.id} is not merged into anything")
        data["edges"] = keep
        return {"ok": True, "id": body.id, "removed": len(edges) - len(keep), "file": fname}
    return _auth_file_update(fname, _do)


@app.get("/api/authority/edges")
def api_authority_edges(id: str = Query(...), name: Optional[str] = Query(None)):
    """Edges touching an entity, and the id it collapses to through
    duplicate_of chains (itself when it is not a duplicate)."""
    index = _load_authority(name)
    if id not in index["by_id"]:
        raise HTTPException(status_code=404, detail=f"Entity not found: {id}")
    return {"id": id, "canonical_id": (index.get("canonical") or {}).get(id, id),
            "edges": (index.get("edges_by_id") or {}).get(id, [])}


class AuthorityLlmPick(BaseModel):
    stem:       str
    idx:        int
    text:       str
    model:      str = "gpt-4o-mini"
    candidates: List[dict] = []            # [{id, name, type, county_name, district_name}]


@app.post("/api/authority/llm_pick")
def api_authority_llm_pick(folder: str = Query(...), body: AuthorityLlmPick = ...):
    """Disambiguate a near-tie: send the cell image + the candidate entities to
    the LLM and return the id it picks (or none)."""
    import base64, io as _io
    from PIL import Image as PILImage

    if not body.candidates:
        raise HTTPException(status_code=400, detail="No candidates given")
    d = _resolve_folder(folder)
    img_path = _find_image(d, body.stem)
    jf = d / f"{body.stem}.json"
    if img_path is None or not jf.exists():
        raise HTTPException(status_code=404, detail="Page not found")
    shapes = json.loads(jf.read_text(encoding="utf-8")).get("shapes", [])
    if body.idx < 0 or body.idx >= len(shapes):
        raise HTTPException(status_code=400, detail="Shape index out of range")

    img = PILImage.open(str(img_path)).convert("RGB")
    x1, y1, x2, y2 = _shape_bbox(shapes[body.idx])
    pad = 6
    crop = img.crop((max(0, int(x1) - pad), max(0, int(y1) - pad),
                     min(img.width, int(x2) + pad), min(img.height, int(y2) + pad)))
    if crop.height < 48:
        scale = 48 / max(1, crop.height)
        crop = crop.resize((max(1, int(crop.width * scale)), 48), PILImage.LANCZOS)
    buf = _io.BytesIO(); crop.save(buf, format="JPEG", quality=92)
    b64 = base64.b64encode(buf.getvalue()).decode()

    lines = []
    for c in body.candidates:
        ctx = ", ".join(x for x in (c.get("type"), c.get("county_name"),
                                    c.get("district_name")) if x)
        lines.append(f"{c.get('id')}: {c.get('name')} ({ctx})")
    prompt = (
        "The image is a cell from a historical Hungarian document. Its OCR "
        f"reading is: \"{body.text}\".\n"
        "Which of these gazetteer entries does the cell refer to?\n"
        + "\n".join(lines)
        + "\nReply with ONLY the id of the best match, or NONE if none of them fit."
    )
    content = [{"type": "text", "text": prompt},
               {"type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "high"}}]
    try:
        client = _make_llm_client(body.model)
        resp = _llm_complete(client, body.model, [{"role": "user", "content": content}], 256)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    raw = (resp.choices[0].message.content or "").strip()
    choice = next((c.get("id") for c in body.candidates
                   if c.get("id") and c.get("id") in raw), None)
    return {"choice": choice, "raw": raw}


class PrepareRequest(BaseModel):
    max_iter:      Optional[int]   = None
    base_lr:       Optional[float] = None
    ims_per_batch: Optional[int]   = None
    num_workers:   Optional[int]   = None
    # P10.2 export hygiene — defaults are the safe choices
    status_filter:          bool = True   # only corrected+verified pages train
    include_empty_verified: bool = True   # verified-empty page = negative example
    train_fraction:         float = 1.0   # P10.5: nested subset for learning curves
    # §H8 nested detection scope: None → the project's config detection_scope
    scope:                  Optional[str] = None
    crop_margin:            Optional[float] = None


def _resolve_scope(cfg: dict, requested: Optional[str] = None) -> str:
    """The detection scope for an operation: the request's value when given,
    else the project's config `detection_scope`, else "page". Validates the
    string and that a within-scope's parent label exists in the project's
    label set (400 otherwise)."""
    from app import scope as _scope
    raw = requested if requested is not None else cfg.get("detection_scope")
    try:
        s = _scope.normalize_scope(raw)
        parent = _scope.parent_label_of(s)
        if parent is not None:
            if parent not in (cfg.get("labels") or []):
                raise ValueError(f"scope parent label '{parent}' is not one of "
                                 f"the project's labels {cfg.get('labels')}")
            _scope.scope_labels(cfg.get("labels") or [], s)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return s


def _train_labels(cfg: dict) -> list:
    """The project's chosen model classes (config `train_labels`, roadmap
    P13) in palette order; the whole palette when none are chosen. Labels
    no longer in the palette are dropped; if none remain, the whole palette."""
    palette = list(cfg.get("labels") or [])
    chosen = set(cfg.get("train_labels") or [])
    picked = [l for l in palette if l in chosen]
    return picked or palette


def _model_labels(cfg: dict, scope: str) -> list:
    """The class list a Prepare under `scope` produces: the chosen classes
    minus a nested scope's parent label."""
    from app import scope as _scope
    return _scope.scope_labels(
        [l for l in cfg.get("labels") or []
         if l in _train_labels(cfg) or l == _scope.parent_label_of(scope)], scope)


def _check_label_coverage(name: str, other: str, model_labels: list) -> None:
    """400 unless `other`'s palette holds every model class: its verified
    pages would otherwise teach "no X here" for a class it never annotates."""
    try:
        palette = load_config(other).get("labels") or []
    except FileNotFoundError:
        raise HTTPException(status_code=404,
                            detail=f"'{name}' lists project '{other}', which does not exist")
    gap = [l for l in model_labels if l not in palette]
    if gap:
        raise HTTPException(
            status_code=400,
            detail=(f"Project '{other}' has no label {gap} (its labels: {palette}), "
                    f"so its pages cannot train or score '{name}''s classes "
                    f"{model_labels}. Drop it, or untick those classes."))


def _training_sources(name: str, cfg: dict, model_labels: list) -> list:
    """The export's further projects (config `training_sources`, P13), each
    with its annotations folder and frozen test set. Every one must exist and
    hold all model classes (400 / 404 otherwise)."""
    out = []
    for src in cfg.get("training_sources") or []:
        _check_label_coverage(name, src, model_labels)
        sdir = project_dir(src)
        out.append({"name": src, "ann_dir": sdir / "annotations",
                    "test_stems": _frozen_test_stems(sdir)})
    return out


def _normalize_project_list(name: str, value, field: str) -> list:
    """A list of other project names for the config (training_sources /
    eval_projects): existing projects only, never the project itself,
    duplicates dropped, order kept."""
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise HTTPException(status_code=400, detail=f"{field} must be a list of project names")
    out = []
    for v in (x.strip() for x in value):
        if not v or v in out:
            continue
        if v == name:
            raise HTTPException(status_code=400,
                                detail=f"{field}: a project cannot list itself")
        if not (project_dir(v) / "config.json").exists():
            raise HTTPException(status_code=404, detail=f"{field}: no project '{v}'")
        out.append(v)
    return out


def _frozen_test_stems(pdir) -> list:
    """Frozen test-set stems for the training export, [] when none frozen."""
    from app import training_meta
    ts = training_meta.load_test_set(pdir)
    return list(ts.get("stems", [])) if ts else []


@app.post("/api/project/{name}/prepare")
def api_prepare(name: str, body: Optional[PrepareRequest] = None):
    """Convert annotated LabelMe JSONs → COCO JSON + generate training scripts.
    Optional solver params (max_iter / base_lr / ims_per_batch / num_workers) are
    hand-edited in the dashboard and baked into the generated train.sh.
    Status filter + frozen test set are applied here (P10.1/P10.2)."""
    from app.coco_convert import prepare_training_data
    body = body or PrepareRequest()
    try:
        cfg  = load_config(name)
        pdir = project_dir(name)
        scope = _resolve_scope(cfg, body.scope)
        result = prepare_training_data(
            project_name    = name,
            ann_dir         = pdir / "annotations",
            labels          = cfg["labels"],
            intermediate_dir= pdir / "intermediate",
            base_yaml_path  = BASE_YAML,
            max_iter        = body.max_iter      or 2000,
            base_lr         = body.base_lr       or 0.00125,
            ims_per_batch   = body.ims_per_batch or 2,
            num_workers     = 2 if body.num_workers is None else body.num_workers,
            status_filter          = body.status_filter,
            include_empty_verified = body.include_empty_verified,
            test_stems             = _frozen_test_stems(pdir),
            train_fraction         = body.train_fraction,
            scope                  = scope,
            crop_margin            = body.crop_margin if body.crop_margin is not None else 12.0,
            train_labels           = _train_labels(cfg),
            sources                = _training_sources(name, cfg, _model_labels(cfg, scope)),
        )
        return {"ok": True, **result}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Frozen test set + training ledger (P10.1–P10.4) ─────────────────────────

class FreezeRequest(BaseModel):
    n:     int = 0
    stems: Optional[list] = None
    force: bool = False


@app.get("/api/project/{name}/test-set")
def api_test_set_get(name: str):
    from app import training_meta
    return training_meta.test_set_status(project_dir(name))


@app.post("/api/project/{name}/test-set")
def api_test_set_freeze(name: str, body: FreezeRequest):
    from app import training_meta
    try:
        ts = training_meta.freeze_test_set(project_dir(name), n=body.n,
                                           stems=body.stems, force=body.force)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "n": len(ts["stems"]), "stems": ts["stems"]}


@app.delete("/api/project/{name}/test-set")
def api_test_set_unfreeze(name: str):
    from app import training_meta
    return {"ok": True,
            "removed": training_meta.unfreeze_test_set(project_dir(name))}


RECONCILE_MIN_AGE_S = 15 * 60   # a younger "running" row may still be pushing
                                # data / launching — don't race the launch


def _reconcile_running_ledger_rows(name: str, pdir: Path) -> bool:
    """P10.3 gap-closer: the ledger's completion update rides on the SSE
    stream, so a detached training that outlives the browser connection leaves
    a forever-"running" row. On listing, probe each stale running row's pid on
    the GPU server (same pid-file + cmdline check the re-attach uses): still
    alive → leave it; gone → close the row, attaching the final eval scores
    from metrics.json when they postdate the row's start ("finished"),
    otherwise marking it "interrupted". Best-effort: SSH trouble leaves rows
    untouched. Returns True if any row changed."""
    from app import ssh_ops, training_meta
    rows = training_meta.load_ledger(pdir)
    now = time.time()

    def _epoch(ts: str) -> float:
        try:
            return time.mktime(time.strptime(ts or "", "%Y-%m-%dT%H:%M:%S"))
        except Exception:
            return 0.0

    stale = [r for r in rows if r.get("status") == "running"
             and now - _epoch(r.get("started")) > RECONCILE_MIN_AGE_S]
    if not stale:
        return False

    srv = _server_cfg(name)
    passphrase = srv.get("passphrase")
    remote = srv["remote_path"].rstrip("/")

    def _quick(cmd: str) -> str:
        c = ssh_ops._client(srv["host"], srv["user"], srv["key_path"], passphrase)
        _, out, _ = c.exec_command(cmd)
        result = out.read().decode(errors="replace").strip()
        c.close()
        return result

    changed = False
    for r in stale:
        if r.get("mode") == "finetune":
            pid_path    = f"/workspace/layout-model-training/logs/{name}_ft.pid"
            script_path = (f"/workspace/layout-model-training/scripts/"
                           f"{name}_finetune_from_{r.get('source', '')}.sh")
        else:
            pid_path    = f"/workspace/layout-model-training/logs/{name}_train.pid"
            script_path = f"/workspace/layout-model-training/scripts/{name}.sh"
        try:
            status = _quick(_job_running_cmd(_train_container(srv),
                                             pid_path, script_path))
        except Exception:
            return changed          # server unreachable — leave the rest alone
        if "RUNNING" in status:
            continue
        # Job is gone: close the row. Scores only count when metrics.json was
        # written AFTER this row started — an older file belongs to a previous
        # run and must not dress up a crashed launch as a finished one.
        fields = {"finished": time.strftime("%Y-%m-%dT%H:%M:%S")}
        ap = None
        try:
            metrics_path = (f"{remote}/layout-model-training/outputs/{name}/"
                            f"fast_rcnn_R_50_FPN_3x/metrics.json")
            mt = _quick(f"stat -c %Y {metrics_path} 2>/dev/null || true")
            if mt.isdigit() and int(mt) > _epoch(r.get("started")):
                from app.training_meta import parse_d2_metrics
                text = _quick(f"tail -c 200000 {metrics_path} 2>/dev/null || true")
                ap = parse_d2_metrics(text)
                fields["finished"] = time.strftime(
                    "%Y-%m-%dT%H:%M:%S", time.localtime(int(mt)))
        except Exception:
            ap = None
        fields["status"] = "finished" if ap else "interrupted"
        if ap:
            fields["ap"] = ap
        training_meta.ledger_update(pdir, r["id"], **fields)
        changed = True
    return changed


@app.get("/api/project/{name}/training-log")
def api_training_log(name: str):
    from app import training_meta
    pdir = project_dir(name)
    try:
        _reconcile_running_ledger_rows(name, pdir)
    except Exception:
        pass                        # reconcile never breaks the listing
    rows = training_meta.load_ledger(pdir)
    return {"rows": list(reversed(rows))}


@app.get("/api/project/{name}/corrections-log")
def api_corrections_log(name: str, window: int = 20):
    """Correction telemetry (P10.6): logged predicted→corrected page diffs and
    the rolling corrections-per-page average — the free learning curve."""
    from app import training_meta
    return training_meta.corrections_summary(project_dir(name), window=window)


class TestEvalRequest(BaseModel):
    iou_match: float = 0.5
    iou_tight: float = 0.9
    record:    bool  = True    # attach the result to the latest ledger row
    # the classes to score; None → the project's current model classes
    labels:    Optional[list] = None


@app.post("/api/project/{name}/test-eval")
def api_test_eval(name: str, body: TestEvalRequest = TestEvalRequest()):
    """Score pulled predictions against the frozen test set's verified
    annotations: added / deleted / moved per label and page — the
    corrections-per-page number for the learning curve (P10.4)."""
    from app import training_meta, eval_diff
    pdir = project_dir(name)
    ts = training_meta.load_test_set(pdir)
    if not ts:
        raise HTTPException(status_code=400,
                            detail="No frozen test set — freeze one first.")
    pred_dir = pdir / "predictions"
    if not pred_dir.exists():
        raise HTTPException(status_code=400,
                            detail="No predictions pulled yet — run inference "
                                   "and 'Pull predictions' first.")
    labels = body.labels or _trained_labels(name) or _train_labels(load_config(name))
    result = eval_diff.evaluate_test_set(pdir / "annotations", pred_dir,
                                         ts.get("stems", []),
                                         iou_match=body.iou_match,
                                         iou_tight=body.iou_tight,
                                         labels=labels)
    if body.record:
        rows = training_meta.load_ledger(pdir)
        if rows:
            compact = {k: result[k] for k in
                       ("n_pages", "totals", "corrections_total",
                        "corrections_per_page", "per_label",
                        "n_missing_predictions", "labels")}
            training_meta.ledger_update(pdir, rows[-1]["id"],
                                        test_eval=compact)
    return result


# ---------------------------------------------------------------------------
# Routes — train / infer with SSE streaming
# ---------------------------------------------------------------------------

class TrainRequest(BaseModel):
    passphrase:     Optional[str] = None
    keep_container: bool = False        # leave the container running after the job

class InferRequest(BaseModel):
    passphrase:          Optional[str] = None
    skip_image_upload:   bool = False
    keep_container:      bool = False
    scope:               Optional[str] = None   # §H8; None → config detection_scope


_SSE_DONE = object()


def _safe_next(it):
    """Return next item, or _SSE_DONE sentinel — never raises.

    An exception escaping a streaming generator after the response has started
    kills the connection with no message (ASGI: "response already started"),
    so any failure is converted into a {"type": "error"} SSE event the client
    can show. The generator is dead after raising, so the next call returns
    _SSE_DONE and the stream ends cleanly."""
    try:
        return next(it)
    except StopIteration:
        return _SSE_DONE
    except HTTPException as exc:
        return json.dumps({"type": "error", "error": str(exc.detail)})
    except Exception as exc:
        return json.dumps({"type": "error", "error": f"{type(exc).__name__}: {exc}"})


async def _sse_stream(gen):
    """Wrap a sync generator as an SSE response."""
    import asyncio
    import json as _json

    async def event_gen():
        loop = asyncio.get_event_loop()
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            it = iter(gen)
            while True:
                try:
                    line = await loop.run_in_executor(pool, _safe_next, it)
                    if line is _SSE_DONE:
                        yield "data: {\"done\": true}\n\n"
                        break
                    payload = _json.dumps({"line": line.rstrip("\n")})
                    yield f"data: {payload}\n\n"
                except Exception as e:
                    yield f"data: {_json.dumps({'error': str(e)})}\n\n"
                    break

    return StreamingResponse(event_gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


def _sftp_put_force(sftp, local: str, dest: str):
    """sftp.put that survives a root-owned remote leftover: jobs running inside
    the training container write as root (e.g. cocosplit's train/test.json
    before the frozen-split era), and the SSH user can't OVERWRITE those — but
    the parent dir is ours, so delete + re-upload works. Failures name the
    destination; a bare 'PermissionError: [Errno 13]' in an SSE stream is
    undebuggable."""
    try:
        sftp.put(local, dest)
    except OSError:
        try:
            sftp.remove(dest)
            sftp.put(local, dest)
        except Exception as e:
            raise RuntimeError(f"Upload failed for {dest}: {e}") from e


def _sftp_write_force(sftp, content: bytes, dest: str):
    """Same as _sftp_put_force for content written via sftp.open."""
    try:
        with sftp.open(dest, "wb") as fh:
            fh.write(content)
    except OSError:
        try:
            sftp.remove(dest)
            with sftp.open(dest, "wb") as fh:
                fh.write(content)
        except Exception as e:
            raise RuntimeError(f"Upload failed for {dest}: {e}") from e


def _source_image_files(inter: Path, name: str) -> dict:
    """{project: [image file names]} of the OTHER projects a multi-project
    export (P13) references — COCO file names are "<project>/images/<file>"."""
    try:
        coco = json.loads((inter / "annotations.json").read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: dict = {}
    for im in coco.get("images") or []:
        parts = str(im.get("file_name", "")).split("/")
        if len(parts) == 3 and parts[1] == "images" and parts[0] != name:
            out.setdefault(parts[0], []).append(parts[2])
    return out


def _upload_missing_images(sftp, local_dir: Path, names: list, remote_dir: str,
                           tag: str):
    """Generator: upload the named images from local_dir that remote_dir lacks
    (or holds at a different size) — another project's images normally sit on
    the server already, from its own training or inference."""
    from app import ssh_ops
    ssh_ops._sftp_mkdir_p(sftp, remote_dir)
    try:
        have = {a.filename: a.st_size for a in sftp.listdir_attr(remote_dir)}
    except OSError:
        have = {}
    todo, missing_local = [], []
    for n in names:
        p = local_dir / n
        if not p.exists():
            missing_local.append(n)
        elif have.get(n) != p.stat().st_size:
            todo.append(p)
    yield (f"[push] {tag}: {len(names) - len(todo) - len(missing_local)} image(s) "
           f"already in {remote_dir}, uploading {len(todo)}")
    if missing_local:
        yield (f"[push] ⚠ {tag}: {len(missing_local)} image(s) not found locally, "
               f"e.g. {missing_local[0]}")
    for i, p in enumerate(todo, 1):
        _sftp_put_force(sftp, str(p), f"{remote_dir}/{p.name}")
        if i % 10 == 0 or i == len(todo):
            yield f"[push]   {tag}: {i}/{len(todo)}  {p.name}"


def _push_training_data_gen(name: str, srv: dict, passphrase: str,
                            skip_images: bool = False):
    """Generator: push images + COCO JSON + config + scripts, yielding progress lines."""
    from app import ssh_ops
    pdir   = project_dir(name)
    inter  = pdir / "intermediate"
    remote = srv["remote_path"].rstrip("/")

    # §H8: a nested-scope export trains on crops, not page images. The scope
    # comes from what Prepare actually produced (train_summary.json), so the
    # upload always matches the COCO files being pushed.
    from app import scope as _scope
    from app.coco_convert import images_subdir
    try:
        _summary = json.loads((inter / "train_summary.json").read_text(encoding="utf-8"))
    except Exception:
        _summary = {}
    scope = _scope.normalize_scope(_summary.get("scope"))
    img_subdir = images_subdir(scope)

    yield f"[push] remote_path = {remote}"
    if _scope.is_nested(scope):
        yield f"[push] detection scope = {scope} → uploading crops instead of page images"
    yield f"[push] Connecting to {srv['host']} as {srv['user']}..."
    c = ssh_ops._client(srv["host"], srv["user"], srv["key_path"], passphrase)
    sftp = c.open_sftp()
    try:
        dirs = [
            f"{remote}/{name}/{img_subdir}",
            f"{remote}/layout-model-training/configs/{name}",
            f"{remote}/layout-model-training/tools",
            f"{remote}/layout-model-training/scripts",
        ]
        for d in dirs:
            yield f"[push] mkdir -p {d}"
            ssh_ops._sftp_mkdir_p(sftp, d)

        IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}
        src_dir = (inter / "crops") if _scope.is_nested(scope) else (pdir / "annotations")
        images = [p for p in src_dir.iterdir()
                  if p.suffix.lower() in IMAGE_EXTS] if src_dir.exists() else []
        total = len(images)
        if skip_images:
            yield f"[push] Skipping image upload ({total} {img_subdir} assumed already on server)."
        else:
            yield f"[push] Uploading {total} image(s) → {remote}/{name}/{img_subdir}/"
            for i, img in enumerate(images, 1):
                dest = f"{remote}/{name}/{img_subdir}/{img.name}"
                _sftp_put_force(sftp, str(img), dest)
                if i % 5 == 0 or i == total:
                    yield f"[push]   {i}/{total}  {img.name} → {dest}"

        # P13: the other training projects' images, in their own folders
        for src, files in sorted(_source_image_files(inter, name).items()):
            yield from _upload_missing_images(sftp, project_dir(src) / "annotations",
                                              files, f"{remote}/{src}/images", src)

        dest = f"{remote}/{name}/annotations.json"
        yield f"[push] {inter/'annotations.json'} → {dest}"
        _sftp_put_force(sftp, str(inter / "annotations.json"), dest)

        # Frozen-test-set mode: the split was computed locally — upload it
        # (train.sh then skips cocosplit, so these files are authoritative).
        for split in ("train.json", "test.json"):
            if (inter / split).exists():
                dest = f"{remote}/{name}/{split}"
                yield f"[push] {inter/split} → {dest}  (frozen split)"
                _sftp_put_force(sftp, str(inter / split), dest)

        cfg_local = inter / "configs" / name / "fast_rcnn_R_50_FPN_3x.yaml"
        dest = f"{remote}/layout-model-training/configs/{name}/fast_rcnn_R_50_FPN_3x.yaml"
        yield f"[push] {cfg_local} → {dest}"
        _sftp_put_force(sftp, str(cfg_local), dest)

        dest = f"{remote}/layout-model-training/tools/infer_layout.py"
        yield f"[push] infer_layout.py → {dest}"
        _sftp_put_force(sftp, str(Path(__file__).parent / "infer_layout.py"), dest)

        def sftp_put_lf(local: Path, remote_dest: str):
            """Upload a text file with LF line endings (strip Windows CRLF)."""
            content = local.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            _sftp_write_force(sftp, content, remote_dest)

        dest_train = f"{remote}/layout-model-training/scripts/{name}.sh"
        dest_infer = f"{remote}/layout-model-training/scripts/{name}_infer.sh"
        yield f"[push] train.sh → {dest_train}"
        sftp_put_lf(inter / "train.sh", dest_train)
        yield f"[push] infer.sh → {dest_infer}"
        sftp_put_lf(inter / "infer.sh", dest_infer)

        yield "[push] All files uploaded successfully."
        yield f"[push] Verifying: ls {remote}/layout-model-training/scripts/"
        _, stdout, _ = c.exec_command(f"ls -1 {remote}/layout-model-training/scripts/")
        for ln in stdout.read().decode().splitlines():
            yield f"[push]   {ln}"
    finally:
        sftp.close()
        c.close()


# ── Detached-job plumbing shared by Train and Fine-tune ──────────────────────
# The .pid file lives on the /workspace bind mount, so it SURVIVES container
# restarts — and container PIDs are small numbers that get reused. A bare
# `kill -0 <old pid>` therefore eventually matches some unrelated process and
# the endpoint "re-attaches" to a dead log forever (the fine-tune-blocked-
# until-container-killed bug). Three defenses:
#   1. the launch wrapper DELETES the pid file when the job exits,
#   2. the running-probe verifies /proc/<pid>/cmdline names our script,
#   3. the tail loop / still-running probe treat a missing pid file as done.

def _job_running_cmd(container: str, pid_path: str, script_path: str) -> str:
    import posixpath as pp
    script_name = pp.basename(script_path)
    return (
        f"docker exec {container} bash -c "
        f"'[ -f {pid_path} ] && pid=$(cat {pid_path}) && "
        f"kill -0 $pid 2>/dev/null && "
        f"tr \"\\0\" \" \" </proc/$pid/cmdline 2>/dev/null | grep -qF \"{script_name}\" "
        f"&& echo RUNNING || echo STOPPED' 2>/dev/null || echo STOPPED"
    )

def _job_launch_cmd(container: str, script_path: str, log_path: str,
                    pid_path: str, self_stop: bool = True) -> str:
    # self_stop: after the job exits, touch the sentinel that makes the
    # container's keep-alive loop terminate → the container stops itself and
    # frees the GPU even if no browser/SSE stream survived to do the cleanup.
    finale = "; touch /tmp/dedust_selfstop" if self_stop else ""
    return (
        f"docker start {container} && "
        f"docker exec {container} bash -c "
        f"'mkdir -p /workspace/layout-model-training/logs && "
        f"nohup bash -c \"bash {script_path} >{log_path} 2>&1; rm -f {pid_path}{finale}\" "
        f">/dev/null 2>&1 & echo $! >{pid_path}; "
        f"echo LAUNCHED:$(cat {pid_path})'"
    )

def _job_tail_cmd(container: str, log_path: str, pid_path: str,
                  done_msg: str) -> str:
    return (
        f"docker exec {container} bash -c '"
        f"tail -n 0 -f {log_path} & TAIL=$!; "
        f"pid=$(cat {pid_path} 2>/dev/null); "
        f"[ -n \"$pid\" ] && while [ -f {pid_path} ] && kill -0 $pid 2>/dev/null; "
        f"do sleep 5; done; "
        f"sleep 2; kill $TAIL 2>/dev/null; "
        f"echo \"{done_msg}\"'"
    )

def _job_still_running_cmd(container: str, pid_path: str) -> str:
    return (
        f"docker exec {container} bash -c '"
        f"{{ [ -f {pid_path} ] && pid=$(cat {pid_path}) && "
        f"kill -0 $pid 2>/dev/null && echo RUNNING; }} || echo DONE'"
        f" 2>/dev/null || echo DONE"
    )


def _job_instant_death_check(_quick, launch_result: str, container: str,
                             log_path: str, tag: str):
    """A healthy launch echoes LAUNCHED:<pid>. An empty pid means the job died
    within milliseconds (bad path, missing scaffolding, …) and its wrapper
    already removed the pid file — surface the log instead of a silent
    'complete'."""
    if re.search(r"LAUNCHED:\d+", launch_result or ""):
        return
    yield f"[{tag}] ⚠ Launch returned no PID — the job likely died instantly. Log tail:"
    try:
        tail = _quick(f"docker exec {container} tail -n 30 {log_path} 2>/dev/null || true")
        for ln in (tail or "").splitlines():
            yield f"[{tag}]   {ln}"
    except Exception as e:
        yield f"[{tag}]   (could not read log: {e})"


def _gpu_busy_warning(_quick, tag: str):
    """Preflight: warn (don't block) when other processes already hold the GPU.
    On shared hosts in exclusive-process mode a second CUDA client dies with
    the cryptic 'No CUDA GPUs are available' — this names the real culprit."""
    try:
        procs = _quick("nvidia-smi --query-compute-apps=pid,process_name "
                       "--format=csv,noheader 2>/dev/null")
    except Exception:
        return
    procs = (procs or "").strip()
    if procs:
        yield f"[{tag}] ⚠ GPU already in use by other process(es):"
        for ln in procs.splitlines()[:5]:
            yield f"[{tag}]     {ln.strip()}"
        yield (f"[{tag}] ⚠ If the job fails with 'No CUDA GPUs are available', "
               f"another container holds the GPU (exclusive mode) — "
               f"`docker ps` on the server, stop the culprit, retry.")


def _ledger_row_from_summary(inter: Path, mode: str, **extra) -> dict:
    """Build a training-ledger row from the prepare step's train_summary.json
    (counts + export hygiene facts), plus mode-specific extras."""
    summary = {}
    try:
        summary = json.loads((inter / "train_summary.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    keys = ("max_iter", "base_lr", "ims_per_batch", "n_train_pages",
            "n_test_pages", "n_negatives", "n_excluded_status",
            "n_annotations", "status_filter", "include_empty_verified",
            "server_side_split", "status_counts", "train_fraction",
            "n_train_pool",
            # §H8 nested detection scope
            "scope", "n_parents", "n_crop_negatives", "n_scope_pages",
            "model_labels",
            # P13 several training projects
            "training_sources", "sources")
    row = {"mode": mode, **{k: summary[k] for k in keys if k in summary}}
    row.update(extra)
    return row


def _ledger_finish(_quick, pdir: Path, ledger_id: str, remote: str,
                   name: str, tag: str):
    """Mark the ledger row finished + pull detectron2's final eval scores
    (bbox AP) from the remote metrics.json. Generator: yields log lines."""
    from app import training_meta
    import time as _time
    fields = {"status": "finished",
              "finished": _time.strftime("%Y-%m-%dT%H:%M:%S")}
    try:
        metrics_path = (f"{remote}/layout-model-training/outputs/{name}/"
                        f"fast_rcnn_R_50_FPN_3x/metrics.json")
        text = _quick(f"tail -c 200000 {metrics_path} 2>/dev/null || true")
        ap = training_meta.parse_d2_metrics(text)
        if ap:
            fields["ap"] = ap
            yield (f"[{tag}] Eval on test set: AP={ap.get('AP')}  "
                   f"AP50={ap.get('AP50')}  (ledger updated)")
        else:
            yield f"[{tag}] No eval scores found in metrics.json (ledger row closed without AP)."
    except Exception as e:
        yield f"[{tag}] Could not fetch eval metrics: {e}"
    training_meta.ledger_update(pdir, ledger_id, **fields)


@app.post("/api/project/{name}/train")
async def api_train(name: str, body: TrainRequest = TrainRequest()):
    """Push data to server then run training inside Docker. Streams log via SSE.

    Training is launched detached (nohup + disown) so it survives webapp
    restarts and browser disconnects.  The log is streamed via tail -f;
    closing the browser does NOT kill training.  Clicking Train again while
    training is running re-attaches to the existing log instead of starting
    a second job.
    """
    from app import ssh_ops

    try:
        cfg = load_config(name)
        srv = _server_cfg(name)
        passphrase = body.passphrase or srv.get("passphrase")

        pdir  = project_dir(name)
        inter = pdir / "intermediate"

        script_path = f"/workspace/layout-model-training/scripts/{name}.sh"
        log_path    = f"/workspace/layout-model-training/logs/{name}_train.log"
        pid_path    = f"/workspace/layout-model-training/logs/{name}_train.pid"

        def _quick(cmd: str) -> str:
            """Run a non-streaming SSH command, return stdout."""
            c = ssh_ops._client(srv["host"], srv["user"], srv["key_path"], passphrase)
            _, out, _ = c.exec_command(cmd)
            result = out.read().decode(errors="replace").strip()
            c.close()
            return result

        def full_gen():
            from app import training_meta
            ledger_id = None

            # ── Check if training is already running ──────────────────────────
            already_running = False
            try:
                status = _quick(_job_running_cmd(_train_container(srv),
                                                 pid_path, script_path))
                already_running = "RUNNING" in status
            except Exception:
                already_running = False

            if already_running:
                yield "[train] Training already running — re-attaching to log..."
                rows = training_meta.load_ledger(pdir)
                ledger_id = next((r["id"] for r in reversed(rows)
                                  if r.get("status") == "running"
                                  and r.get("mode") == "train"), None)
            else:
                # ── Validate + push data ──────────────────────────────────────
                if not (inter / "annotations.json").exists():
                    yield "ERROR: Run 'Prepare training data' first."
                    return
                yield from _push_training_data_gen(name, srv, passphrase)

                # ── Launch detached training ──────────────────────────────────
                yield from _gpu_busy_warning(_quick, "train")
                yield "[train] Launching detached training (safe to close browser)..."
                launch_result = _quick(_job_launch_cmd(_train_container(srv),
                                                       script_path, log_path, pid_path,
                                                       self_stop=not body.keep_container))
                yield f"[train] {launch_result.strip()}"
                yield from _job_instant_death_check(_quick, launch_result,
                                                    _train_container(srv), log_path, "train")
                if re.search(r"LAUNCHED:\d+", launch_result or ""):
                    ledger_id = training_meta.ledger_append(
                        pdir, _ledger_row_from_summary(inter, mode="train"))

            # ── Stream log, stop when process exits ───────────────────────────
            yield "[train] Streaming log — closing browser won't stop training..."
            tail_cmd = _job_tail_cmd(_train_container(srv), log_path, pid_path,
                                     "[Training complete — process has exited]")
            yield from ssh_ops.stream_command(
                srv["host"], srv["user"], srv["key_path"], tail_cmd, passphrase)

            # Stream ended naturally → the training process has exited (a browser
            # disconnect closes this generator before reaching here, so a detached
            # job is never killed). Verify the PID is gone, then stop the
            # container to free the GPU / host resources.
            finished = True
            if not body.keep_container:
                still = _quick(_job_still_running_cmd(_train_container(srv), pid_path))
                if "RUNNING" in still:
                    yield "[train] Stream ended but training still running — container left up."
                    finished = False
                else:
                    yield f"[train] Training finished — stopping container '{_train_container(srv)}'..."
                    _quick(f"docker stop {_train_container(srv)}")
                    yield f"[train] Container '{_train_container(srv)}' stopped."

            if finished and ledger_id:
                yield from _ledger_finish(_quick, pdir, ledger_id,
                                          srv["remote_path"].rstrip("/"),
                                          name, "train")

        return await _sse_stream(full_gen())

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _push_infer_data_gen(name: str, srv: dict, passphrase: str, skip_images: bool = False,
                         scope: str = "page"):
    """Generator: push images + scripts + config for inference (no annotations.json needed).

    Uses predict_remote_path (if set) as the Docker-container root for placing
    the infer script — necessary when the predict container mounts a parent
    directory compared to the training container.
    skip_images=True skips the (slow) image upload and only pushes config/scripts.
    scope (§H8): infer.sh is regenerated from the current labels + scope; a
    nested scope also exports the current parent shapes to intermediate/parents/
    and uploads them so infer_layout.py can run in --parents mode.
    """
    from app import ssh_ops
    from app import scope as _scope
    from app.coco_convert import make_infer_script
    import posixpath as pp
    pdir         = project_dir(name)
    inter        = pdir / "intermediate"
    remote       = srv["remote_path"].rstrip("/")        # where data lives on host
    predict_root = srv.get("predict_remote_path", remote).rstrip("/")  # predict container ws root on host
    cfg          = load_config(name)
    scope        = _scope.normalize_scope(scope)
    parent_label = _scope.parent_label_of(scope)

    # infer.sh always reflects the CURRENT scope (the yaml + weights are the
    # model's own, prepared under the same scope). Class names come from what
    # the weights were trained with — the palette may hold further labels.
    inter.mkdir(parents=True, exist_ok=True)
    (inter / "infer.sh").write_text(
        make_infer_script(name, _trained_labels(name) or _train_labels(cfg),
                          scope=scope), encoding="utf-8")
    if parent_label is not None:
        pstats = _scope.export_parents(pdir / "annotations", inter / "parents", parent_label)
        yield (f"[push] detection scope = {scope}: {pstats['n_parents']} parent shape(s) "
               f"on {pstats['n_pages']} page(s) exported for crop inference")

    yield f"[push] remote_path (data)    = {remote}"
    yield f"[push] predict_remote_path   = {predict_root}"
    yield f"[push] Connecting to {srv['host']} as {srv['user']}..."
    c = ssh_ops._client(srv["host"], srv["user"], srv["key_path"], passphrase)

    # Detect the actual bind mount so we get the correct ws_prefix regardless
    # of how remote_path / predict_remote_path are configured.
    _, _out, _ = c.exec_command(
        f"docker inspect {_predict_container(srv)} "
        "--format '{{range .Mounts}}{{.Source}}:{{.Destination}}{{println}}{{end}}'"
    )
    container_ws_host = predict_root
    for _bind in _out.read().decode().strip().splitlines():
        _parts = _bind.strip().split(':')
        if len(_parts) >= 2 and _parts[1].rstrip('/') == '/workspace':
            container_ws_host = _parts[0].rstrip('/')
            break
    if remote.startswith(container_ws_host + "/"):
        ws_prefix = remote[len(container_ws_host) + 1:]
    else:
        ws_prefix = ""

    yield f"[push] container /workspace ← {container_ws_host}"
    yield f"[push] container ws prefix   = '{ws_prefix}'"
    sftp = c.open_sftp()
    try:
        # All paths that must be visible inside the predict container go under predict_root.
        # Images live under remote (data workspace, mounted into both containers).
        dirs = [
            f"{remote}/{name}/images",
            f"{predict_root}/layout-model-training/configs/{name}",
            f"{predict_root}/layout-model-training/tools",
            f"{predict_root}/layout-model-training/scripts",
        ]
        for d in dirs:
            yield f"[push] mkdir -p {d}"
            ssh_ops._sftp_mkdir_p(sftp, d)

        IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}
        if skip_images:
            images = [p for p in (pdir / "annotations").iterdir()
                      if p.suffix.lower() in IMAGE_EXTS]
            yield f"[push] Skipping image upload ({len(images)} images already on server)."
        else:
            images = [p for p in (pdir / "annotations").iterdir()
                      if p.suffix.lower() in IMAGE_EXTS]
            total = len(images)
            yield f"[push] Uploading {total} image(s) → {remote}/{name}/images/"
            for i, img in enumerate(images, 1):
                dest = f"{remote}/{name}/images/{img.name}"
                _sftp_put_force(sftp, str(img), dest)
                if i % 10 == 0 or i == total:
                    yield f"[push]   {i}/{total}  {img.name}"

        if parent_label is not None:
            pdir_remote = f"{remote}/{name}/parents"
            ssh_ops._sftp_mkdir_p(sftp, pdir_remote)
            # stale parent files would resurrect deleted parents on the server
            _, _ls, _ = c.exec_command(f"rm -f {pdir_remote}/*.json")
            _ls.read()
            pfiles = sorted((inter / "parents").glob("*.json"))
            yield f"[push] Uploading {len(pfiles)} parent file(s) → {pdir_remote}/"
            for pf in pfiles:
                _sftp_put_force(sftp, str(pf), f"{pdir_remote}/{pf.name}")

        cfg_local = inter / "configs" / name / "fast_rcnn_R_50_FPN_3x.yaml"
        dest = f"{predict_root}/layout-model-training/configs/{name}/fast_rcnn_R_50_FPN_3x.yaml"
        yield f"[push] config YAML → {dest}"
        _sftp_put_force(sftp, str(cfg_local), dest)

        dest = f"{predict_root}/layout-model-training/tools/infer_layout.py"
        yield f"[push] infer_layout.py → {dest}"
        _sftp_put_force(sftp, str(Path(__file__).parent / "infer_layout.py"), dest)

        def sftp_put_lf(local: Path, remote_dest: str):
            content = local.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            _sftp_write_force(sftp, content, remote_dest)

        def sftp_put_infer_sh(local: Path, remote_dest: str):
            """Upload infer.sh, patching all /workspace/ paths to include ws_prefix.
            Every path in the generated infer.sh lives under the prefixed workspace,
            so we replace all /workspace/ occurrences at once.
            """
            content = local.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            if ws_prefix:
                content = content.replace(b"/workspace/",
                                          f"/workspace/{ws_prefix}/".encode())
            _sftp_write_force(sftp, content, remote_dest)

        dest_infer = f"{predict_root}/layout-model-training/scripts/{name}_infer.sh"
        yield f"[push] infer.sh → {dest_infer}" + (f" (ws_prefix='{ws_prefix}')" if ws_prefix else "")
        sftp_put_infer_sh(inter / "infer.sh", dest_infer)

        yield "[push] All files uploaded successfully."
        yield f"[push] Verifying scripts dir ({predict_root}/layout-model-training/scripts/):"
        _, stdout, _ = c.exec_command(f"ls -la {predict_root}/layout-model-training/scripts/")
        for ln in stdout.read().decode().splitlines():
            yield f"[push]   {ln}"
    finally:
        sftp.close()
        c.close()


@app.post("/api/project/{name}/infer")
async def api_infer(name: str, body: InferRequest = InferRequest()):
    """Run inference on the server. Streams log via SSE."""
    from app import ssh_ops
    try:
        try:
            scope    = _resolve_scope(load_config(name), body.scope)
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e))
        srv          = _server_cfg(name)
        passphrase   = body.passphrase or srv.get("passphrase")
        remote       = srv["remote_path"].rstrip("/")
        predict_root = srv.get("predict_remote_path", remote).rstrip("/")

        # Detect bind mount to build the correct in-container script path.
        def _detect_script_path() -> str:
            try:
                c = ssh_ops._client(srv["host"], srv["user"], srv["key_path"], passphrase)
                _, _out, _ = c.exec_command(
                    f"docker inspect {_predict_container(srv)} "
                    "--format '{{range .Mounts}}{{.Source}}:{{.Destination}}{{println}}{{end}}'"
                )
                container_ws_host = predict_root
                for _bind in _out.read().decode().strip().splitlines():
                    _parts = _bind.strip().split(':')
                    if len(_parts) >= 2 and _parts[1].rstrip('/') == '/workspace':
                        container_ws_host = _parts[0].rstrip('/')
                        break
                c.close()
                if remote.startswith(container_ws_host + "/"):
                    pfx = remote[len(container_ws_host) + 1:] + "/"
                else:
                    pfx = ""
                return f"/workspace/{pfx}layout-model-training/scripts/{name}_infer.sh"
            except Exception:
                return f"/workspace/layout-model-training/scripts/{name}_infer.sh"

        def full_gen():
            yield from _push_infer_data_gen(name, srv, passphrase,
                                            skip_images=body.skip_image_upload,
                                            scope=scope)
            script_path = _detect_script_path()
            _cn = _predict_container(srv)
            # Verify the script is actually visible inside the container before
            # running — guards against a /workspace mount that doesn't match the
            # upload path (the cross-user clobbering failure mode). The sentinel
            # touch after the script makes the container stop ITSELF when the
            # job ends, even if the browser/SSE stream is long gone.
            _fin = "" if body.keep_container else "; ec=$?; touch /tmp/dedust_selfstop; exit $ec"
            docker_cmd = (
                f"docker start {_cn} && "
                f"if docker exec {_cn} test -f {script_path}; then "
                f"docker exec {_cn} bash -c 'bash {script_path}{_fin}'; "
                f"else echo '[ERROR] {script_path} not found inside container {_cn}. "
                f"Its /workspace mount does not match where files were uploaded. "
                f"Rebuild the predict container in Docker settings so /workspace maps "
                f"to this project remote_path.'; exit 1; fi"
            )
            yield f"[push] Starting Docker inference (script: {script_path})..."
            yield from ssh_ops.stream_command(srv["host"], srv["user"],
                                              srv["key_path"], docker_cmd, passphrase)
            # Stream ended naturally → the foreground inference exec finished.
            yield from _stop_container_gen(srv, passphrase, _predict_container(srv),
                                           "infer", body.keep_container)

        return await _sse_stream(full_gen())

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _trained_labels(name: str):
    """The class list the project's CURRENT model was trained with, in
    class-id order — what the weights actually know. From the prepare
    step's train_summary.json (`model_labels`), else the COCO categories it
    exported; None when the project never trained. The palette may have
    grown since (a label added for a later step), which must not block
    reusing the model."""
    inter = project_dir(name) / "intermediate"
    try:
        summ = json.loads((inter / "train_summary.json").read_text(encoding="utf-8"))
        ml = summ.get("model_labels")
        if ml:
            return [str(l) for l in ml]
    except Exception:
        pass
    try:
        coco = json.loads((inter / "annotations.json").read_text(encoding="utf-8"))
        cats = sorted(coco.get("categories") or [], key=lambda c: c.get("id", 0))
        if cats:
            return [str(c["name"]) for c in cats]
    except Exception:
        pass
    return None


def _require_label_subset(target_name: str, target_labels: list,
                          source_name: str, source_labels: list) -> None:
    """400 unless every source label exists in the target palette. The
    source may predict a subset of the target's labels (a one-label parent
    detector onto a project that also holds the part labels); the reverse
    is refused because the model would predict labels the target cannot
    hold."""
    from app import scope as _scope
    missing = _scope.missing_labels(source_labels, target_labels)
    if missing:
        raise HTTPException(
            status_code=400,
            detail=(f"Label mismatch: '{source_name}' predicts {missing} "
                    f"which '{target_name}' does not have (its labels: "
                    f"{target_labels}). Add the missing label(s) to "
                    f"'{target_name}' or pick a source whose labels are a "
                    f"subset of the target's."))


def _push_infer_from_gen(new_name: str, source_name: str,
                         srv: dict, passphrase: str,
                         skip_images: bool = False,
                         threshold: float = 0.3,
                         scope: str = "page"):
    """Generator: run inference on new_name's images using source_name's trained model.

    Identical to _push_infer_data_gen except the --weights and --config paths
    point at the source project, while --images and --output point at the new project.
    The source project's config YAML is expected to already be on the server
    (from a previous prepare+push cycle on that project).
    scope (§H8): the SOURCE model's scope; a nested scope exports the target
    project's current parent shapes and runs the tool in --parents mode.
    """
    from app import ssh_ops
    from app import scope as _scope
    from app.coco_convert import make_infer_script
    import posixpath as pp

    new_cfg  = load_config(new_name)
    src_cfg  = load_config(source_name)
    scope        = _scope.normalize_scope(scope)
    parent_label = _scope.parent_label_of(scope)

    # Label compatibility: every label the source model predicts must exist
    # in the target palette (subset, not identity); the source order defines
    # the model's class ids and is what the infer script receives.
    new_labels = new_cfg.get("labels", [])
    src_labels = _trained_labels(source_name) or src_cfg.get("labels", [])
    _require_label_subset(new_name, new_labels, source_name, src_labels)
    model_labels = _scope.scope_labels(src_labels, scope)
    untouched    = [l for l in new_labels if l not in model_labels]

    pdir         = project_dir(new_name)
    remote       = srv["remote_path"].rstrip("/")
    predict_root = srv.get("predict_remote_path", remote).rstrip("/")

    if remote.startswith(predict_root + "/"):
        ws_prefix = remote[len(predict_root) + 1:]
    else:
        ws_prefix = ""

    yield f"[infer-from] source model : {source_name}"
    yield f"[infer-from] target project: {new_name}"
    yield f"[infer-from] remote_path   : {remote}"
    yield f"[infer-from] ws_prefix     : '{ws_prefix}'"
    yield f"[infer-from] model predicts labels: {', '.join(model_labels)}"
    if untouched:
        yield (f"[infer-from] target labels the model does not predict "
               f"(left untouched): {', '.join(untouched)}")
    if parent_label is not None:
        pstats = _scope.export_parents(pdir / "annotations",
                                       pdir / "intermediate" / "parents", parent_label)
        yield (f"[infer-from] detection scope: {scope} — {pstats['n_parents']} parent "
               f"shape(s) on {pstats['n_pages']} page(s) exported for crop inference")
    yield f"[infer-from] Connecting to {srv['host']} as {srv['user']}..."

    c    = ssh_ops._client(srv["host"], srv["user"], srv["key_path"], passphrase)
    sftp = c.open_sftp()
    try:
        # Determine the actual host directory that the predicting container mounts as /workspace.
        # This may differ from predict_root/remote if predict_remote_path isn't configured.
        _, _out, _ = c.exec_command(
            f"docker inspect {_predict_container(srv)} "
            "--format '{{range .Mounts}}{{.Source}}:{{.Destination}}{{println}}{{end}}'"
        )
        container_ws_host = predict_root  # fallback
        for _bind in _out.read().decode().strip().splitlines():
            _parts = _bind.strip().split(':')
            if len(_parts) >= 2 and _parts[1].rstrip('/') == '/workspace':
                container_ws_host = _parts[0].rstrip('/')
                break
        # Recompute ws_prefix from the real container mount rather than config assumptions
        if remote.startswith(container_ws_host + "/"):
            ws_prefix = remote[len(container_ws_host) + 1:]
        else:
            ws_prefix = ""
        yield f"[infer-from] container /workspace ← {container_ws_host}"
        yield f"[infer-from] effective ws_prefix  : '{ws_prefix}'"

        # Ensure directories exist for the new project
        dirs = [
            f"{remote}/{new_name}/images",
            f"{remote}/{new_name}/predictions",
            f"{predict_root}/layout-model-training/tools",
            f"{predict_root}/layout-model-training/scripts",
        ]
        for d in dirs:
            yield f"[infer-from] mkdir -p {d}"
            ssh_ops._sftp_mkdir_p(sftp, d)

        # Verify source model weights exist on the server
        host_weights = (f"{remote}/layout-model-training/outputs/{source_name}/"
                        f"fast_rcnn_R_50_FPN_3x/model_final.pth")
        _, out, _ = c.exec_command(f"test -f {host_weights} && echo OK || echo MISSING")
        status = out.read().decode().strip()
        if status != "OK":
            raise HTTPException(
                status_code=404,
                detail=f"Model weights not found on server: {host_weights}\n"
                       f"Run 'Train model' on project '{source_name}' first.",
            )
        yield f"[infer-from] ✓ weights found: {host_weights}"

        # Upload images for the new project
        IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}
        images = [p for p in (pdir / "annotations").iterdir()
                  if p.suffix.lower() in IMAGE_EXTS]
        if skip_images:
            yield f"[infer-from] Skipping image upload ({len(images)} images already on server)."
        else:
            total = len(images)
            yield f"[infer-from] Uploading {total} image(s) → {remote}/{new_name}/images/"
            for i, img in enumerate(images, 1):
                _sftp_put_force(sftp, str(img), f"{remote}/{new_name}/images/{img.name}")
                if i % 10 == 0 or i == total:
                    yield f"[infer-from]   {i}/{total}  {img.name}"

        # Upload the inference tool
        dest = f"{predict_root}/layout-model-training/tools/infer_layout.py"
        yield f"[infer-from] infer_layout.py → {dest}"
        _sftp_put_force(sftp, str(Path(__file__).parent / "infer_layout.py"), dest)

        # Nested scope: the target project's current parent shapes
        if parent_label is not None:
            pdir_remote = f"{remote}/{new_name}/parents"
            ssh_ops._sftp_mkdir_p(sftp, pdir_remote)
            _, _ls, _ = c.exec_command(f"rm -f {pdir_remote}/*.json")
            _ls.read()
            pfiles = sorted((pdir / "intermediate" / "parents").glob("*.json"))
            yield f"[infer-from] Uploading {len(pfiles)} parent file(s) → {pdir_remote}/"
            for pf in pfiles:
                _sftp_put_force(sftp, str(pf), f"{pdir_remote}/{pf.name}")

        # Build an infer script: source model weights/config, new project images/output
        pfx = (ws_prefix + "/") if ws_prefix else ""
        script = make_infer_script(
            new_name, src_labels, scope=scope, threshold=threshold,
            config_path  = f"/workspace/{pfx}layout-model-training/configs/{source_name}/fast_rcnn_R_50_FPN_3x.yaml",
            weights_path = f"/workspace/{pfx}layout-model-training/outputs/{source_name}/fast_rcnn_R_50_FPN_3x/model_final.pth",
            images_path  = f"/workspace/{pfx}{new_name}/images",
            output_path  = f"/workspace/{pfx}{new_name}/predictions",
            tool_path    = f"/workspace/{pfx}layout-model-training/tools/infer_layout.py",
            parents_path = f"/workspace/{pfx}{new_name}/parents",
            title        = f"EconAI: {new_name} inference from {source_name} model",
        ).encode()

        script_dest = f"{predict_root}/layout-model-training/scripts/{new_name}_infer_from_{source_name}.sh"
        yield f"[infer-from] script → {script_dest}"
        _sftp_write_force(sftp, script, script_dest)

        yield "[infer-from] All files uploaded successfully."
    finally:
        sftp.close()
        c.close()

    # Translate the host script path to the container path via the bind mount
    if script_dest.startswith(container_ws_host + "/"):
        container_script = "/workspace/" + script_dest[len(container_ws_host) + 1:]
    else:
        container_script = f"/workspace/{(ws_prefix + '/') if ws_prefix else ''}layout-model-training/scripts/{new_name}_infer_from_{source_name}.sh"
    yield f"[infer-from] container script path: {container_script}"
    yield f"__docker_cmd__:{container_script}"


class InferFromRequest(BaseModel):
    passphrase:        Optional[str] = None
    skip_image_upload: bool = False
    threshold:         float = 0.1
    keep_container:    bool = False
    scope:             Optional[str] = None   # §H8; None → source's detection_scope


@app.post("/api/project/{name}/infer-from/{source}")
async def api_infer_from(name: str, source: str, body: InferFromRequest = InferFromRequest()):
    """Run inference on name's images using source project's trained model. Streams log via SSE."""
    from app import ssh_ops
    _require(source, "view")
    try:
        # The scope belongs to the SOURCE model; the parent label must exist
        # in the target project too (its pages supply the parents).
        try:
            cfg, src_cfg = load_config(name), load_config(source)
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e))
        scope = _resolve_scope(cfg, body.scope if body.scope is not None
                               else src_cfg.get("detection_scope"))
        # Cheap label gate before the GPU-server gate, so a bad pairing is
        # a plain 400 rather than an error line deep in the SSE stream.
        _require_label_subset(name, cfg.get("labels", []), source,
                              _trained_labels(source) or src_cfg.get("labels", []))
        srv = _server_cfg(name)
        passphrase = body.passphrase or srv.get("passphrase")

        def full_gen():
            docker_cmd = None
            for line in _push_infer_from_gen(name, source, srv,
                                             passphrase, body.skip_image_upload,
                                             body.threshold, scope=scope):
                if line.startswith("__docker_cmd__:"):
                    docker_cmd = line[len("__docker_cmd__:"):]
                else:
                    yield line
            if docker_cmd:
                container_script = docker_cmd
                yield "[infer-from] Starting Docker inference..."
                _cn = _predict_container(srv)
                _fin = "" if body.keep_container else "; ec=$?; touch /tmp/dedust_selfstop; exit $ec"
                cmd = (
                    f"docker start {_cn} && "
                    f"if docker exec {_cn} test -f {container_script}; then "
                    f"docker exec {_cn} bash -c 'bash {container_script}{_fin}'; "
                    f"else echo '[ERROR] {container_script} not found inside container {_cn}. "
                    f"Its /workspace mount does not match where files were uploaded. "
                    f"Rebuild the predict container in Docker settings so /workspace maps "
                    f"to this project remote_path.'; exit 1; fi"
                )
                yield from ssh_ops.stream_command(
                    srv["host"], srv["user"], srv["key_path"], cmd, passphrase)
                yield from _stop_container_gen(srv, passphrase,
                                               _predict_container(srv), "infer-from",
                                               body.keep_container)

        return await _sse_stream(full_gen())

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Per-project scoring of a (pooled) model (roadmap P13) ────────────────────

def _score_targets(name: str, cfg: dict, labels: list) -> list:
    """The projects a model is scored on, each by its frozen test set: the
    project itself (if it has one), its training sources and its held-out
    eval projects. Every target must hold all model classes."""
    out = []
    roles = ([(name, "own")] +
             [(p, "train") for p in cfg.get("training_sources") or []] +
             [(p, "held out") for p in cfg.get("eval_projects") or []])
    for proj, role in roles:
        if proj != name:
            _check_label_coverage(name, proj, labels)
        pdir = project_dir(proj)
        stems = [s for s in _frozen_test_stems(pdir)
                 if (pdir / "annotations" / f"{s}.json").exists()]
        if not stems:
            continue
        images = []
        for s in stems:
            data = json.loads((pdir / "annotations" / f"{s}.json").read_text(encoding="utf-8"))
            images.append(Path(data.get("imagePath") or f"{s}.jpg").name)
        out.append({"project": proj, "role": role, "stems": stems, "images": images})
    return out


def _score_pulled(name: str, targets: list, labels: list) -> dict:
    """Score the pulled per-project predictions (intermediate/eval/<target>/)
    against each target's verified annotations — the test-eval metric,
    restricted to the model's classes. Reads the targets, never writes them."""
    from app import eval_diff
    out = {}
    for t in targets:
        res = eval_diff.evaluate_test_set(
            project_dir(t["project"]) / "annotations",
            project_dir(name) / "intermediate" / "eval" / t["project"],
            t["stems"], labels=labels)
        out[t["project"]] = {"role": t["role"], **{k: res[k] for k in
                             ("n_pages", "totals", "corrections_per_page",
                              "per_label", "n_missing_predictions")}}
    return out


@app.get("/api/project/{name}/training-candidates")
def api_training_candidates(name: str):
    """Other projects that could train with this one or be held out (P13):
    for each, its role in the config, the model classes its palette lacks
    (non-empty = not usable), its trainable pages (corrected + verified) and
    its frozen test-set size. Pages are only counted for usable projects."""
    from app.coco_convert import TRAIN_STATUSES
    try:
        cfg = load_config(name)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    classes = _model_labels(cfg, "page")
    sources = cfg.get("training_sources") or []
    held = cfg.get("eval_projects") or []
    out = []
    for p in list_projects():
        other = p["name"]
        if other == name:
            continue
        try:
            ocfg = load_config(other)
        except Exception:
            continue
        missing = [l for l in classes if l not in (ocfg.get("labels") or [])]
        row = {"name": other, "missing": missing, "pages": p.get("pages", 0),
               "role": "train" if other in sources else "held out" if other in held else "",
               "scope": ocfg.get("detection_scope") or "page"}
        if not missing:
            n_train = 0
            for jf in (project_dir(other) / "annotations").glob("*.json"):
                try:
                    st = (json.loads(jf.read_text(encoding="utf-8")).get("flags") or {}).get("status")
                except Exception:
                    continue
                n_train += st in TRAIN_STATUSES
            row["n_trainable"] = n_train
            row["n_test"] = len(_frozen_test_stems(project_dir(other)))
        out.append(row)
    out.sort(key=lambda r: (bool(r["missing"]), r["name"]))
    return {"classes": classes, "candidates": out}


class ScoreProjectsRequest(BaseModel):
    passphrase:     Optional[str] = None
    threshold:      float = 0.5       # the own-inference default
    keep_container: bool = False


@app.post("/api/project/{name}/score-projects")
async def api_score_projects(name: str, body: ScoreProjectsRequest = ScoreProjectsRequest()):
    """Run this project's model on the frozen test pages of itself, its
    training sources and its held-out eval projects, pull the predictions
    and score each project separately (corrections per page, model classes
    only). The result goes on the latest ledger row as `score_by_project`.
    Target projects are only read. Streams the log via SSE."""
    from app import ssh_ops, training_meta
    from app.coco_convert import make_score_script
    try:
        try:
            cfg = load_config(name)
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e))
        labels = _trained_labels(name)
        if not labels:
            raise HTTPException(status_code=400, detail=f"'{name}' has no trained model yet")
        targets = _score_targets(name, cfg, labels)
        if not targets:
            raise HTTPException(status_code=400,
                                detail="No frozen test set on this project, its training "
                                       "sources or its held-out projects — freeze one first.")
        srv = _server_cfg(name)
        passphrase   = body.passphrase or srv.get("passphrase")
        remote       = srv["remote_path"].rstrip("/")
        predict_root = srv.get("predict_remote_path", remote).rstrip("/")
        pdir = project_dir(name)

        def full_gen():
            yield f"[score] model {name} · classes {', '.join(labels)}"
            for t in targets:
                yield f"[score] {t['project']} ({t['role']}): {len(t['stems'])} frozen test page(s)"
            c = ssh_ops._client(srv["host"], srv["user"], srv["key_path"], passphrase)
            try:
                _, _out, _ = c.exec_command(
                    f"docker inspect {_predict_container(srv)} "
                    "--format '{{range .Mounts}}{{.Source}}:{{.Destination}}{{println}}{{end}}'")
                container_ws_host = predict_root
                for _bind in _out.read().decode().strip().splitlines():
                    _parts = _bind.strip().split(':')
                    if len(_parts) >= 2 and _parts[1].rstrip('/') == '/workspace':
                        container_ws_host = _parts[0].rstrip('/')
                        break
                pfx = (remote[len(container_ws_host) + 1:] + "/"
                       if remote.startswith(container_ws_host + "/") else "")
                sftp = c.open_sftp()
                try:
                    for t in targets:
                        yield from _upload_missing_images(
                            sftp, project_dir(t["project"]) / "annotations", t["images"],
                            f"{remote}/{t['project']}/images", t["project"])
                    for d in (f"{predict_root}/layout-model-training/tools",
                              f"{predict_root}/layout-model-training/scripts"):
                        ssh_ops._sftp_mkdir_p(sftp, d)
                    _sftp_put_force(sftp, str(Path(__file__).parent / "infer_layout.py"),
                                    f"{predict_root}/layout-model-training/tools/infer_layout.py")
                    script = make_score_script(name, labels, targets, ws=f"/workspace/{pfx}",
                                               threshold=body.threshold)
                    script_host = f"{predict_root}/layout-model-training/scripts/{name}_score.sh"
                    _sftp_write_force(sftp, script.encode(), script_host)
                finally:
                    sftp.close()
            finally:
                c.close()
            if script_host.startswith(container_ws_host + "/"):
                container_script = "/workspace/" + script_host[len(container_ws_host) + 1:]
            else:
                container_script = f"/workspace/{pfx}layout-model-training/scripts/{name}_score.sh"

            _cn = _predict_container(srv)
            _fin = "" if body.keep_container else "; ec=$?; touch /tmp/dedust_selfstop; exit $ec"
            yield f"[score] Running the model ({container_script})..."
            yield from ssh_ops.stream_command(
                srv["host"], srv["user"], srv["key_path"],
                f"docker start {_cn} && docker exec {_cn} bash -c 'bash {container_script}{_fin}'",
                passphrase)
            yield from _stop_container_gen(srv, passphrase, _cn, "score", body.keep_container)

            import shutil
            for t in targets:
                local = pdir / "intermediate" / "eval" / t["project"]
                shutil.rmtree(local, ignore_errors=True)
                r = ssh_ops.pull_folder(srv["host"], srv["user"], srv["key_path"],
                                        f"{remote}/{name}/eval/{t['project']}/pred",
                                        local, passphrase)
                if not r.get("ok"):
                    yield f"ERROR: could not pull {t['project']}'s predictions: {r.get('error')}"
                    return
                yield f"[score] pulled {r['files_downloaded']} prediction(s) for {t['project']}"
            scores = _score_pulled(name, targets, labels)
            _write_json(pdir / "intermediate" / "eval" / "scores.json",
                        {"labels": labels, "scores": scores,
                         "when": time.strftime("%Y-%m-%dT%H:%M:%S")})
            rows = training_meta.load_ledger(pdir)
            if rows:
                training_meta.ledger_update(pdir, rows[-1]["id"], score_by_project=scores)
            for proj, s in scores.items():
                yield (f"[score] {proj} ({s['role']}): {s['corrections_per_page']} corrections "
                       f"per page on {s['n_pages']} test page(s)")
            yield "[score] Done — saved on the latest training-history row."

        return await _sse_stream(full_gen())
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class FinetuneFromRequest(BaseModel):
    passphrase:        Optional[str] = None
    max_iter:          int = 500          # short: we start from good weights
    base_lr:           float = 0.00025    # gentle: don't wreck what the model knows
    skip_image_upload: bool = False
    keep_container:    bool = False
    status_filter:          bool = True   # P10.2: only corrected+verified train
    include_empty_verified: bool = True
    scope:                  Optional[str] = None   # §H8; None → config detection_scope


@app.post("/api/project/{name}/finetune-from/{source}")
async def api_finetune_from(name: str, source: str,
                            body: FinetuneFromRequest = FinetuneFromRequest()):
    """Fine-tune: train `name`'s own model on its (hand-corrected) annotations,
    warm-started from `source`'s trained weights (MODEL.WEIGHTS override)
    instead of the generic COCO backbone. Short + low-LR by default. The result
    lands in outputs/{name}/ — the source model is never touched. Launched
    detached (like Train) so it survives browser disconnects; streams the log.
    """
    from app import ssh_ops
    from app.coco_convert import prepare_training_data

    _require(source, "view")
    try:
        try:
            cfg     = load_config(name)
            src_cfg = load_config(source)
        except FileNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e))
        scope      = _resolve_scope(cfg, body.scope)
        # Deliberately STRICT (unlike infer-from's subset rule): the warm
        # start copies the source's class head, whose rows are the source's
        # class ids. A target with more (or fewer) classes has a different
        # NUM_CLASSES, detectron2 silently drops the mismatched head and
        # re-initialises it, and the "fine-tune" degrades to a backbone-only
        # warm start without telling anyone. The comparison is against the
        # class list the source MODEL was trained with (not its palette,
        # which may have grown since), in order — class ids follow it.
        trained = _trained_labels(source) or list(src_cfg.get("labels", []))
        want    = _model_labels(cfg, scope)
        if want != trained:
            if set(want) == set(trained):
                detail = (f"Label order differs: '{name}' lists {want} but the "
                          f"'{source}' model's classes are {trained}. Class ids "
                          f"follow the palette order — reorder '{name}'s labels "
                          f"to match (dashboard label palette).")
            else:
                detail = (f"Label mismatch: '{name}' trains the classes {want} but "
                          f"the '{source}' model was trained with {trained}. "
                          f"Fine-tune-from needs the same class list (the class "
                          f"head is copied) — pick the model classes in Prepare "
                          f"Training Data; infer-from accepts a subset.")
            raise HTTPException(status_code=400, detail=detail)

        srv        = _server_cfg(name)
        passphrase = body.passphrase or srv.get("passphrase")
        pdir       = project_dir(name)
        inter      = pdir / "intermediate"
        remote     = srv["remote_path"].rstrip("/")

        max_iter = max(1, int(body.max_iter or 500))
        base_lr  = float(body.base_lr or 0.00025)

        # Regenerate COCO + config locally from the CURRENT (corrected)
        # annotations. Standard solver params here so the normal train.sh that
        # gets pushed alongside is not silently rewritten with fine-tune values.
        from app.coco_convert import make_split_block, images_subdir
        prep = prepare_training_data(
            project_name     = name,
            ann_dir          = pdir / "annotations",
            labels           = cfg["labels"],
            intermediate_dir = inter,
            base_yaml_path   = BASE_YAML,
            status_filter          = body.status_filter,
            include_empty_verified = body.include_empty_verified,
            test_stems             = _frozen_test_stems(pdir),
            scope                  = scope,
            train_labels           = _train_labels(cfg),
            sources                = _training_sources(name, cfg, want),
        )
        image_root = prep["image_root"]

        # The fine-tune script: identical to train.sh except MODEL.WEIGHTS
        # points at the source model and the solver is short + gentle.
        out_dir = (f"/workspace/layout-model-training/outputs/{name}/"
                   f"fast_rcnn_R_50_FPN_3x")
        src_weights = (f"/workspace/layout-model-training/outputs/{source}/"
                       f"fast_rcnn_R_50_FPN_3x/model_final.pth")
        # Self-fine-tune (source == target): the checkpoint cleanup below would
        # delete the very weights we warm-start from — copy them aside first.
        bootstrap_block = ""
        if source == name:
            bootstrap_block = f"""
echo "=== Self-fine-tune: copying current weights aside ==="
cp {src_weights} {out_dir}/bootstrap_weights.pth
"""
            src_weights = f"{out_dir}/bootstrap_weights.pth"
        split_block = make_split_block(name, prep.get("server_side_split"))
        extra_opts = (" \\\n    DATALOADER.FILTER_EMPTY_ANNOTATIONS False"
                      if prep.get("n_negatives") else "")
        ft_script = f"""#!/bin/bash
set -e
echo "=== Dedust: fine-tune {name} from {source} model ==="
{split_block}
{bootstrap_block}
echo "=== Cleaning previous checkpoints of {name} ==="
rm -f {out_dir}/model_*.pth {out_dir}/last_checkpoint

echo "=== Starting fine-tune (warm start from {source}) ==="
cd /workspace/layout-model-training/tools
python3 train_net.py \\
    --dataset_name          {name}-layout \\
    --json_annotation_train /workspace/{name}/train.json \\
    --image_path_train      {image_root} \\
    --json_annotation_val   /workspace/{name}/test.json \\
    --image_path_val        {image_root} \\
    --config-file           /workspace/layout-model-training/configs/{name}/fast_rcnn_R_50_FPN_3x.yaml \\
    OUTPUT_DIR  {out_dir}/ \\
    MODEL.WEIGHTS {src_weights} \\
    SOLVER.IMS_PER_BATCH 2 \\
    SOLVER.BASE_LR {base_lr} \\
    SOLVER.MAX_ITER {max_iter} \\
    DATALOADER.NUM_WORKERS 2{extra_opts}
echo "=== Fine-tune complete ==="
"""

        script_path = f"/workspace/layout-model-training/scripts/{name}_finetune_from_{source}.sh"
        log_path    = f"/workspace/layout-model-training/logs/{name}_ft.log"
        pid_path    = f"/workspace/layout-model-training/logs/{name}_ft.pid"

        def _quick(cmd: str) -> str:
            c = ssh_ops._client(srv["host"], srv["user"], srv["key_path"], passphrase)
            _, out, _ = c.exec_command(cmd)
            result = out.read().decode(errors="replace").strip()
            c.close()
            return result

        def full_gen():
            from app import training_meta
            ledger_id = None

            # ── Re-attach if a fine-tune is already running ────────────────────
            already_running = False
            try:
                status = _quick(_job_running_cmd(_train_container(srv),
                                                 pid_path, script_path))
                already_running = "RUNNING" in status
            except Exception:
                already_running = False

            if already_running:
                yield "[ft] Fine-tune already running — re-attaching to log..."
                rows = training_meta.load_ledger(pdir)
                ledger_id = next((r["id"] for r in reversed(rows)
                                  if r.get("status") == "running"
                                  and r.get("mode") == "finetune"), None)
            else:
                yield f"[ft] source model : {source}"
                yield f"[ft] target project: {name}"
                yield f"[ft] MAX_ITER={max_iter}  BASE_LR={base_lr}"
                if prep.get("n_parents"):
                    yield (f"[ft] detection scope {scope}: {prep['n_parents']} crop(s) "
                           f"from {prep.get('n_scope_pages')} page(s), "
                           f"{prep.get('n_crop_negatives')} childless parent(s) as negatives")

                # Source weights must exist on the server
                host_weights = (f"{remote}/layout-model-training/outputs/{source}/"
                                f"fast_rcnn_R_50_FPN_3x/model_final.pth")
                st = _quick(f"test -f {host_weights} && echo OK || echo MISSING")
                if st != "OK":
                    yield (f"ERROR: model weights not found on server: {host_weights} — "
                           f"run 'Train model' on '{source}' first.")
                    return
                yield f"[ft] ✓ weights found: {host_weights}"

                # Push images + COCO + config + tools (same as Train)
                yield from _push_training_data_gen(name, srv, passphrase,
                                                   skip_images=body.skip_image_upload)

                # Upload the fine-tune script (LF endings)
                c2 = ssh_ops._client(srv["host"], srv["user"], srv["key_path"], passphrase)
                sftp2 = c2.open_sftp()
                try:
                    dest = f"{remote}/layout-model-training/scripts/{name}_finetune_from_{source}.sh"
                    yield f"[ft] finetune script → {dest}"
                    _sftp_write_force(sftp2,
                                      ft_script.replace("\r\n", "\n").encode(),
                                      dest)
                finally:
                    sftp2.close()
                    c2.close()

                # ── Launch detached (survives browser disconnects) ─────────────
                yield from _gpu_busy_warning(_quick, "ft")
                yield "[ft] Launching detached fine-tune (safe to close browser)..."
                launch_result = _quick(_job_launch_cmd(_train_container(srv),
                                                       script_path, log_path, pid_path,
                                                       self_stop=not body.keep_container))
                yield f"[ft] {launch_result.strip()}"
                yield from _job_instant_death_check(_quick, launch_result,
                                                    _train_container(srv), log_path, "ft")
                if re.search(r"LAUNCHED:\d+", launch_result or ""):
                    ledger_id = training_meta.ledger_append(
                        pdir, _ledger_row_from_summary(
                            inter, mode="finetune", source=source,
                            max_iter=max_iter, base_lr=base_lr))

            # ── Stream log until the process exits ─────────────────────────────
            yield "[ft] Streaming log — closing browser won't stop the fine-tune..."
            tail_cmd = _job_tail_cmd(_train_container(srv), log_path, pid_path,
                                     "[Fine-tune complete — process has exited]")
            yield from ssh_ops.stream_command(
                srv["host"], srv["user"], srv["key_path"], tail_cmd, passphrase)

            finished = True
            if not body.keep_container:
                still = _quick(_job_still_running_cmd(_train_container(srv), pid_path))
                if "RUNNING" in still:
                    yield "[ft] Stream ended but fine-tune still running — container left up."
                    finished = False
                else:
                    yield f"[ft] Finished — stopping container '{_train_container(srv)}'..."
                    _quick(f"docker stop {_train_container(srv)}")
                    yield f"[ft] Container '{_train_container(srv)}' stopped."
                    yield (f"[ft] Done. '{name}' now has its own fine-tuned model — "
                           f"'Run inference' on this project will use it.")

            if finished and ledger_id:
                yield from _ledger_finish(_quick, pdir, ledger_id, remote,
                                          name, "ft")

        return await _sse_stream(full_gen())

    except HTTPException:
        raise
    except ValueError as e:                    # export refused (labels / scope)
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/project/{name}/pull-predictions")
def api_pull_predictions(name: str, body: TrainRequest = TrainRequest()):
    """Pull predicted JSONs from server into local predictions/ folder (never touches annotations/)."""
    from app import ssh_ops
    try:
        srv       = _server_cfg(name)
        pdir      = project_dir(name)
        remote    = srv["remote_path"].rstrip("/")
        pred_dir  = pdir / "predictions"
        pred_dir.mkdir(parents=True, exist_ok=True)
        result = ssh_ops.pull_folder(
            srv["host"], srv["user"], srv["key_path"],
            f"{remote}/{name}/predictions",
            pred_dir,
            body.passphrase or srv.get("passphrase"),
        )
        return {**result, "local_path": str(pred_dir)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/project/{name}/apply-predictions")
def api_apply_predictions(name: str):
    """Copy predicted shapes into annotation JSONs that have no shapes yet."""
    import json as _json
    pdir     = project_dir(name)
    pred_dir = pdir / "predictions"
    ann_dir  = pdir / "annotations"
    if not pred_dir.exists():
        raise HTTPException(status_code=400, detail="No predictions pulled yet")
    applied = skipped = skipped_clutter = 0
    for pred_file in pred_dir.glob("*.json"):
        ann_file = ann_dir / pred_file.name
        if not ann_file.exists():
            continue
        ann = _json.loads(ann_file.read_text(encoding="utf-8"))
        # status "skip" = the page receives no annotations — never populate
        if (ann.get("flags") or {}).get("status") == "skip":
            skipped_clutter += 1
            continue
        if ann.get("shapes"):  # already has hand annotations — skip
            skipped += 1
            continue
        pred = _json.loads(pred_file.read_text(encoding="utf-8"))
        ann["shapes"] = pred.get("shapes", [])
        _write_json(ann_file, ann)
        applied += 1
    return {"applied": applied, "skipped_had_annotations": skipped,
            "skipped_clutter": skipped_clutter}


class MergeApplyRequest(BaseModel):
    scope:    Optional[str] = None        # None → config detection_scope
    labels:   Optional[list[str]] = None  # page scope: the label set the predictions carry
    statuses: Optional[list[str]] = None  # pages that may be written; None → ["predicted"]
                                          # (corrected / verified pages are a person's work)


@app.post("/api/project/{name}/apply-predictions-merge")
def api_apply_predictions_merge(name: str, body: MergeApplyRequest = MergeApplyRequest()):
    """§H8 merge-apply: write predictions onto pages that already have
    shapes, replacing only earlier PREDICTED shapes (ones with a score) and
    never touching shapes without a score. Two modes, chosen by the scope:

    * nested (`within:<parent>`): insert the predicted children into pages
      that carry the parent shapes; earlier predicted children inside the
      parents are replaced; pages without parents are skipped;
    * page scope + `labels`: the predictions carry a label set (typically
      the labels of a source model run via infer-from); earlier predicted
      shapes of those labels are replaced on every page, other labels are
      left alone. `labels` is required and must exist in the project.

    Skip pages and pages where nothing changes are never written."""
    from app import scope as _scope
    try:
        cfg = load_config(name)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    scope = _resolve_scope(cfg, body.scope)
    parent = _scope.parent_label_of(scope)
    pdir     = project_dir(name)
    pred_dir = pdir / "predictions"
    statuses = [st for st in (body.statuses or []) if st] or list(_scope.MERGE_STATUSES_DEFAULT)
    if "skip" in statuses:
        raise HTTPException(status_code=400, detail="skip pages never receive predictions")
    if parent is None:
        labels = [l for l in (body.labels or []) if l]
        if not labels:
            raise HTTPException(
                status_code=400,
                detail="Page-scope merge-apply needs `labels` (the label set the "
                       "predictions carry); use 'Apply to empty pages' to fill "
                       "empty pages with everything, or a within:<label> scope "
                       "to merge children into parents.")
        unknown = _scope.missing_labels(labels, cfg.get("labels") or [])
        if unknown:
            raise HTTPException(status_code=400,
                                detail=f"Labels {unknown} are not in project '{name}' "
                                       f"(its labels: {cfg.get('labels')}).")
        if not pred_dir.exists():
            raise HTTPException(status_code=400, detail="No predictions pulled yet")
        stats = _scope.merge_apply_labels(pdir / "annotations", pred_dir, labels,
                                          _write_json, statuses=statuses)
        return {"ok": True, "scope": scope, "labels": labels, "statuses": statuses, **stats}
    if not pred_dir.exists():
        raise HTTPException(status_code=400, detail="No predictions pulled yet")
    stats = _scope.merge_apply(pdir / "annotations", pred_dir, parent,
                               _scope.scope_labels(cfg["labels"], scope), _write_json,
                               statuses=statuses)
    return {"ok": True, "scope": scope, "statuses": statuses, **stats}


# ---------------------------------------------------------------------------
# Routes — record chaining (§H5 applied to one parent label; app/records.py)
# ---------------------------------------------------------------------------

def _records_pages(ann: Path, include_skip: bool = False) -> list:
    """[(stem, data)] in natural page order; skip (clutter) pages left out."""
    out = []
    for jf in sorted(ann.glob("*.json"), key=lambda p: _page_sort_key(p.stem)):
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not include_skip and (data.get("flags") or {}).get("status") == "skip":
            continue
        out.append((jf.stem, data))
    return out


def _record_datasets_for(cfg: dict) -> list:
    """The dataset declarations a project's records come from (13 §6);
    [] = records come from the record-label sweep."""
    v = (cfg or {}).get("record_datasets")
    return [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else []


def _record_kind(cfg: dict) -> str:
    """"census" (a directory: one entry per firm per volume) or "ledger" (a
    registry gazette: many events of one firm per volume — no same-source
    exclusion, slices carry the event's date and kind; 13 §6b)."""
    return "ledger" if (cfg or {}).get("record_source_kind") == "ledger" else "census"


def _records_settings(cfg: dict, record_label=None, layout_columns=None):
    from app import records as _records
    label = (record_label or "").strip() or _records.record_label_for(cfg)
    if not label:
        raise HTTPException(status_code=400,
                            detail="No record label: set `record_label` in the project "
                                   "config (dashboard → Records) or pass it in the request.")
    if label not in (cfg.get("labels") or []):
        raise HTTPException(status_code=400,
                            detail=f"record_label {label!r} is not a project label "
                                   f"(labels: {cfg.get('labels')})")
    try:
        mode = (_records.normalize_layout(layout_columns) if layout_columns is not None
                else _records.layout_columns_for(cfg))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return label, mode


@app.get("/api/records/context")
def api_records_context(folder: str = Query(...)):
    """What the editor needs to offer record tools for an annotation folder:
    the owning project (annotations/ → parent with config.json), its record
    label and column layout. `project` is None outside a project."""
    from app import records as _records
    d = _resolve_folder(folder)
    cfgp = d.parent / "config.json"
    if not cfgp.exists():
        return {"project": None, "record_label": None, "layout_columns": "auto",
                "record_roles": {}, "record_authority": None, "source_year": None,
                "record_datasets": [], "record_source_kind": "census",
                "labels": [], "projects_root": str(PROJECTS_ROOT)}
    try:
        cfg = json.loads(cfgp.read_text(encoding="utf-8"))
    except Exception:
        cfg = {}
    from app import fragments as _fragments
    return {"project": d.parent.name,
            "record_label": _records.record_label_for(cfg),
            "layout_columns": _records.layout_columns_for(cfg),
            "record_roles": _fragments.record_roles_for(cfg),
            "record_authority": cfg.get("record_authority"),
            "source_year": cfg.get("source_year"),
            "record_datasets": _record_datasets_for(cfg),
            "record_source_kind": _record_kind(cfg),
            "labels": cfg.get("labels") or [],
            "projects_root": str(PROJECTS_ROOT)}


class SweepRecordsRequest(BaseModel):
    dry_run:        bool = False
    from_stem:      Optional[str] = None   # forward resweep: pages before it keep their ids
    record_label:   Optional[str] = None   # default: config.record_label
    layout_columns: Optional[str] = None   # default: config.layout_columns


@app.post("/api/project/{name}/sweep-records")
def api_sweep_records(name: str, body: SweepRecordsRequest = SweepRecordsRequest()):
    """Reading-order sweep assigning record ids (`group_id`) to every box of
    the record label across the volume: pages in natural order (skip pages
    left out), boxes per page by column then y, a running id; a box starts
    a new record unless `continuation` is set; `group_locked` ids are kept
    and continued from. Idempotent given the same inputs. Writes changed
    pages via the atomic writer and rebuilds intermediate/records.json.
    `dry_run` reports what would change (plus the page-order check) without
    writing; `from_stem` resweeps forward from that page, keeping the ids on
    earlier pages as they are."""
    from app import records as _records
    try:
        cfg = load_config(name)
        if _record_datasets_for(cfg):
            raise HTTPException(status_code=400, detail=(
                "This project's records are the rows of its dataset declarations "
                "(record_datasets); there is nothing to sweep."))
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    label, mode = _records_settings(cfg, body.record_label, body.layout_columns)
    pdir = project_dir(name)
    ann  = pdir / "annotations"
    pages = _records_pages(ann)
    all_stems = [s for s, _ in pages]
    start_id, carry = 1, None
    if body.from_stem:
        if body.from_stem not in all_stems:
            raise HTTPException(status_code=400,
                                detail=f"from_stem {body.from_stem!r} is not a non-skip "
                                       f"page of project '{name}'")
        k = all_stems.index(body.from_stem)
        start_id, carry = _records.seed_from_pages(pages[:k], label, mode)
        pages = pages[k:]
    res = _records.sweep(pages, label, mode, start_id=start_id, carry_id=carry)
    order = _records.page_order_check(all_stems)
    written = 0
    if not body.dry_run:
        for stem, data in pages:
            if _records.apply_assignments(data, res["assignments"].get(stem, {})):
                _write_json(ann / f"{stem}.json", data)
                written += 1
        # the derived registry: rebuilt from the (now written) shapes
        full = _records_pages(ann)
        coll = _records.collect_records(full, label, mode)
        reg  = _records.build_registry(coll, label, mode)
        inter = pdir / "intermediate"
        inter.mkdir(parents=True, exist_ok=True)
        _write_json(inter / "records.json", reg)
    return {"ok": True, "dry_run": body.dry_run, "record_label": label,
            "layout_columns": mode, "from_stem": body.from_stem,
            "pages": len(pages), "boxes": res["n_boxes"],
            "records": len(res["records"]),
            "pages_changed": len(res["changed"]), "boxes_changed": sum(res["changed"].values()),
            "pages_written": written, "next_id": res["next_id"],
            "orphans": res["orphans"], "page_order": order}


class DeriveFragmentsRequest(BaseModel):
    statuses:       Optional[list[str]] = None   # pages to derive on (default: every non-skip page)
    pattern:        Optional[str] = None         # regex on the stem
    margin:         float = 4.0                  # px around the inked extent
    threshold:      int = 160                    # grey level below which a pixel is ink
    untrimmed_without_image: bool = False        # pages without an image: derive untrimmed (else skip)
    sweep:          bool = False                 # then run the record sweep over the volume
    dry_run:        bool = False
    record_label:   Optional[str] = None         # default: config.record_label
    layout_columns: Optional[str] = None         # default: config.layout_columns


@app.post("/api/project/{name}/derive-fragments")
def api_derive_fragments(name: str, body: DeriveFragmentsRequest = DeriveFragmentsRequest()):
    """Build the record-label fragment boxes from the shapes that carry a
    role in `config.record_roles` ({label: start | stop | ignore}): per page
    and column (the sweep's geometry), [column top → first start/stop) is a
    ⛓ continuation fragment while a record is open, [start → next start or
    stop) and [last start → column bottom] are fragments, a stop closes the
    record, ignore boxes are skipped and masked out of the ink; every
    fragment is trimmed to the ink of the page image (+ margin) and dropped
    when empty. The open/closed state is carried from page to page over
    every non-skip page in order, so a page with no starts and no stops
    yields one continuation fragment per column while a record is open
    (a record running over several pages) and nothing otherwise.

    Re-runs replace only shapes that carry the `derived_from` marker, still
    sit where the derivation put them, keep the derived continuation mark,
    are not locked and hold no content (see fragments.is_replaceable);
    hand-drawn and edited record-label shapes are kept and a new fragment
    overlapping one is suppressed. Identical fragments are left in place
    (ids survive). Writes via the atomic writer; `dry_run` reports per-page
    counts and the pages with zero starts and zero stops (candidate
    continuation pages); `sweep` chains into the record sweep afterwards."""
    from app import fragments as _fragments
    try:
        cfg = load_config(name)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    label, mode = _records_settings(cfg, body.record_label, body.layout_columns)
    try:
        roles = _fragments.normalize_roles(cfg.get("record_roles"), cfg.get("labels") or [], label)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Bad record_roles in config: {e}")
    if not any(r == "start" for r in roles.values()):
        raise HTTPException(status_code=400,
                            detail="No label has the start role: set `record_roles` in the "
                                   "project config (batch op ⛓ Records: derive fragments).")
    if body.pattern:
        try:
            re.compile(body.pattern)
        except re.error as e:
            raise HTTPException(status_code=400, detail=f"Bad page pattern: {e}")
    ann = project_dir(name) / "annotations"
    pages = _records_pages(ann)
    st = _fragments.derive_project(pages, ann, roles, label, _write_json,
                                   statuses=body.statuses, pattern=body.pattern, layout=mode,
                                   margin=body.margin, threshold=body.threshold,
                                   dry_run=body.dry_run,
                                   no_ink_untrimmed=body.untrimmed_without_image)
    st["layout_columns"] = mode
    if body.sweep and not body.dry_run:
        st["sweep"] = api_sweep_records(name, SweepRecordsRequest())
    return {"ok": True, **st}


@app.get("/api/project/{name}/records")
def api_list_records(name: str, max_pages: int = Query(2, ge=1),
                     flagged_only: bool = Query(False)):
    """The record browser's data: records as stored on the shapes
    (`group_id`), each with its fragments in reading order, first-fragment
    text as the name, page span, flags — `orphan` (first fragment is
    marked continuation) and `long` (spans more than `max_pages` pages) —
    and the head fragment's record-level `structured` object (13 §1b).
    Boxes without an id are returned under `unswept`. Read-only."""
    from app import records as _records
    from app import record_extract as _record_extract
    from app import record_resolve as _record_resolve
    from app import record_judge as _record_judge
    try:
        cfg = load_config(name)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    ds_names = _record_datasets_for(cfg)
    label, mode = (None, None) if ds_names else _records_settings(cfg)
    ann = project_dir(name) / "annotations"
    pages = _records_pages(ann)
    stem_order = {s: i for i, (s, _) in enumerate(pages)}
    coll = (_ds_collect_records(ann, pages, ds_names) if ds_names
            else _records.collect_records(pages, label, mode, stem_order))
    items = []
    for gid in sorted(coll["records"]):
        r = coll["records"][gid]
        flags = []
        if r["orphan"]:
            flags.append("orphan")
        if r["n_pages"] > max_pages:
            flags.append("long")
        if flagged_only and not flags:
            continue
        head = r["fragments"][0]
        head_shape = (dict(pages).get(head["stem"]) or {}).get("shapes", [])
        structured = (head_shape[head["idx"]].get("structured")
                      if 0 <= head["idx"] < len(head_shape) else None)
        authority = (head_shape[head["idx"]].get("authority")
                     if 0 <= head["idx"] < len(head_shape) else None)
        items.append({"id": gid, "name": r["name"], "n_fragments": len(r["fragments"]),
                      "page_span": r["page_span"], "n_pages": r["n_pages"],
                      "flags": flags, "fragments": r["fragments"],
                      "values": r.get("values"), "dataset": r.get("dataset"),
                      "structured": _record_extract.summary(structured),
                      "authority": _record_resolve.summary(authority),
                      "suggestion": _record_judge.summary(head_shape[head["idx"]].get("authority_suggestion")
                                                          if 0 <= head["idx"] < len(head_shape) else None)})
    n_orphan = sum(1 for r in coll["records"].values() if r["orphan"])
    n_long = sum(1 for r in coll["records"].values() if r["n_pages"] > max_pages)
    n_resolved = sum(1 for i in items if i["authority"])
    return {"record_label": label, "layout_columns": mode, "max_pages": max_pages,
            "record_source": "dataset" if ds_names else "sweep", "record_datasets": ds_names,
            "record_source_kind": _record_kind(cfg),
            "record_authority": cfg.get("record_authority"), "source_year": cfg.get("source_year"),
            "n_resolved": n_resolved,
            "pages": len(pages), "boxes": coll["n_boxes"],
            "n_records": len(coll["records"]), "n_orphans": n_orphan, "n_long": n_long,
            "n_unswept": len(coll["unswept"]), "unswept": coll["unswept"],
            "page_order": _records.page_order_check([s for s, _ in pages]),
            "records": items}


# ---------------------------------------------------------------------------
# Routes — record-level entity resolution (app/record_resolve.py, 13 §2 E3)
# ---------------------------------------------------------------------------

def _records_resolve_ctx(name: str):
    """(cfg, label, mode, ann, authority file, source_year) or 400 when the
    project names no record authority."""
    try:
        cfg = load_config(name)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    label, mode = (None, None) if _record_datasets_for(cfg) else _records_settings(cfg)
    fname = cfg.get("record_authority")
    if not fname:
        raise HTTPException(status_code=400, detail=(
            "No record authority: set `record_authority` in the project config "
            "(⚙ Batch → Records: resolve) to the authority file records resolve against."))
    if not (AUTHORITIES_DIR / fname).exists():
        raise HTTPException(status_code=404, detail=f"Authority file not found: {fname}")
    return cfg, label, mode, project_dir(name) / "annotations", fname, cfg.get("source_year")


def _require_source_year(name: str, sy) -> None:
    """Refuse a write into an authority from a project with no source year:
    the slice (and a succession edge) is dated by it, and an observation
    with no year cannot be placed in time."""
    if not isinstance(sy, int) or isinstance(sy, bool):
        raise HTTPException(status_code=400, detail=(
            f"The source year of project '{name}' is not set. Set it first (⚙ Batch → Records: resolve, "
            "beside the authority): every record written to an authority carries the year of its source."))


def _auth_name_tokens(folded: str, index: dict) -> list:
    """The tokens the whole-name score compares: a folded string with the
    authority's phrases (legal forms) and trailing status tokens dropped."""
    return _auth_strip_status(folded, index.get("strip") or set(), index.get("fold_phrases") or ()).split()


def _auth_token_sim():
    """Similarity of two tokens, 0..1."""
    try:
        from rapidfuzz import fuzz
        return lambda x, y: fuzz.ratio(x, y) / 100.0
    except ImportError:
        import difflib
        return lambda x, y: difflib.SequenceMatcher(None, x, y).ratio()


def _whole_name_score_tokens(a: list, b: list, w, sim) -> float:
    """`_auth_whole_name_score` on two token lists; `w(token)` is the
    token's weight, `sim(x, y)` the similarity of two tokens."""
    if not a or not b:
        return 0.0
    if list(a) == list(b):
        return 100.0
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    # units on the long side: single tokens, and adjacent pairs joined —
    # Hungarian writes compounds together or apart ("Marmarosszigeti" /
    # "Marmaros-Szigeti"); a joined pair carries both tokens' weight
    units = [((j,), long_[j], w(long_[j])) for j in range(len(long_))]
    units += [((j, j + 1), long_[j] + long_[j + 1], w(long_[j]) + w(long_[j + 1]))
              for j in range(len(long_) - 1)]
    used, m_short, m_long = set(), 0.0, 0.0
    for t in short:
        best, bu = 0.0, None
        for idxs, u, wu in units:
            if any(j in used for j in idxs):
                continue
            r = 1.0 if t == u else sim(t, u)
            if r > best:
                best, bu = r, (idxs, wu)
        if bu is not None and best >= 0.8:
            used.update(bu[0])
            m_short += w(t) * best          # matched weight, each side in its own weights
            m_long += bu[1] * best
    t_short, t_long = sum(w(t) for t in short), sum(w(t) for t in long_)
    if not t_short or not t_long:
        return 0.0
    return round(100.0 * (m_short / t_short + m_long / t_long) / 2.0, 1)


def _auth_whole_name_score(q: str, matched: str, index: dict) -> float:
    """Whole-name similarity for record resolution, weighted by token
    rarity: both strings folded and stripped of the authority's phrases
    (legal forms); each token of the shorter side is matched to its most
    similar token on the other side (fuzzy, so Bartfai ~ Bártfai), and the
    score is the matched weight over the mean total weight, weights = idf
    from the index. "Adonyi takarékpénztár" vs "Baáni takarékpénztár" ≈ 20;
    "Deési takarékpénztár" vs "Déési takarékpénztár" = 100."""
    a = _auth_name_tokens(_auth_fold(q), index)
    b = _auth_name_tokens(_auth_fold(matched), index)
    idf, unk = index.get("idf") or {}, index.get("idf_unknown") or 1.0
    return _whole_name_score_tokens(a, b, lambda t: idf.get(t, unk), _auth_token_sim())


# ── Whole-name search over every spelling of every entity ───────────────────
# `_authority_match` ranks by character similarity, keeps a limited number
# of keys and one spelling per entity; the whole-name score then sees only
# that spelling. A name whose distinguishing word is misspelled or written
# apart can fall out of that list while dozens of names sharing a generic
# word stay in it, and the record is then minted as a new entity although
# the entity exists. This search finds candidates with the whole-name score
# itself, on all names and aliases, without scoring every key: a key can
# only score when one of its tokens (or two adjacent ones joined) is at
# least 80% similar to a token of the query, so the keys are reached
# through a token map, an upper bound of the score is computed from the
# tokens that can match, and only keys whose bound reaches the floor are
# scored.

_AUTH_NAMES_MIN = 40.0     # below this a name cannot matter: no tier accepts it and no boost lifts it to one
_AUTH_NAME_LOCK = threading.Lock()


def _auth_name_index(index: dict) -> dict:
    """The token map of a loaded authority, built on first use and extended
    when a batch adds names to the pool: every spelling as tokens with
    their weights, and for every token and joined adjacent pair the
    spellings that hold it."""
    ni = index.get("name_index")
    pool = index.get("pool_all") or []
    if ni is not None and ni["n_pool"] == len(pool):
        return ni
    with _AUTH_NAME_LOCK:
        ni = index.get("name_index") or {"keys": [], "post_tok": {}, "post_pair": {}, "vocab": [],
                                         "units": set(), "seen": set(), "near": {}, "n_pool": 0}
        idf, unk = index.get("idf") or {}, index.get("idf_unknown") or 1.0
        n = len(pool)
        keys, post_tok, post_pair = ni["keys"], ni["post_tok"], ni["post_pair"]
        for c in pool[ni["n_pool"]:n]:
            toks = tuple(_auth_name_tokens(c.get("fold") or "", index))
            if not toks or (c["id"], toks) in ni["seen"]:
                continue                          # the same spelling of the same entity twice
            ni["seen"].add((c["id"], toks))
            ws = tuple(idf.get(t, unk) for t in toks)
            ki, nt = len(keys), len(toks)
            keys.append((c, toks, ws, sum(ws)))
            units = [(toks[j], 1 << j, post_tok) for j in range(nt)]
            units += [(toks[j] + toks[j + 1], 3 << j, post_pair) for j in range(nt - 1)]
            for u, mask, post in units:
                post.setdefault(u, []).append((ki, mask, nt))
                if u not in ni["units"]:
                    ni["units"].add(u); ni["vocab"].append(u)
        ni["n_pool"] = n
        index["name_index"] = ni
    return ni


def _auth_near_units(ni: dict, u: str) -> list:
    """The tokens and joined pairs of the authority's names that are at
    least 80% similar to `u` (remembered; only units added since are
    compared again)."""
    vocab, near = ni["vocab"], ni["near"]
    n0, out = near.get(u) or (0, [])
    n = len(vocab)
    if n0 < n:
        new = vocab[n0:n] if n0 else vocab[:n]
        try:
            from rapidfuzz import process, fuzz
            hits = [v for v, _s, _i in process.extract(u, new, scorer=fuzz.ratio, processor=None,
                                                         score_cutoff=80, limit=None)]
        except ImportError:
            import difflib
            hits = [v for v in new if v == u or difflib.SequenceMatcher(None, u, v).ratio() >= 0.8]
        out = out + hits
        if len(near) > 50000:
            near.clear()
        near[u] = (n, out)
    return out


def _authority_match_names(q: str, k: int = 24, name: Optional[str] = None,
                           min_score: float = _AUTH_NAMES_MIN) -> list:
    """Entities by whole-name score (`_auth_whole_name_score`), the best of
    all their names and aliases counting: the `k` best that reach
    `min_score`, in the shape `_authority_match` returns (`score` is the
    whole-name score, `matched` the spelling that earned it). Exact: the
    same result as scoring every key."""
    index = _load_authority(name)
    a = _auth_name_tokens(_auth_fold(q), index)
    if not a:
        return []
    ni = _auth_name_index(index)
    keys, post_tok, post_pair = ni["keys"], ni["post_tok"], ni["post_pair"]
    idf, unk = index.get("idf") or {}, index.get("idf_unknown") or 1.0
    w = lambda t: idf.get(t, unk)
    wq = [w(t) for t in a]
    tq, la = sum(wq), len(a)
    cq: dict = {}     # key -> query tokens that can match (bit mask)
    ck: dict = {}     # key -> key tokens that can match (bit mask)

    def _cover(ki, qmask, kmask):
        cq[ki] = cq.get(ki, 0) | qmask
        ck[ki] = ck.get(ki, 0) | kmask

    # the score matches the tokens of the shorter name to tokens or joined
    # pairs of the longer one: token ~ token always, a query token ~ a key
    # pair when the key is the longer, a query pair ~ a key token when the
    # query is
    for i, t in enumerate(a):
        for v in _auth_near_units(ni, t):
            for ki, mask, nt in post_tok.get(v, ()):
                _cover(ki, 1 << i, mask)
            for ki, mask, nt in post_pair.get(v, ()):
                if la <= nt:
                    _cover(ki, 1 << i, mask)
    for i in range(la - 1):
        for v in _auth_near_units(ni, a[i] + a[i + 1]):
            for ki, mask, nt in post_tok.get(v, ()):
                if la > nt:
                    _cover(ki, 3 << i, mask)

    def _wsum(ws, mask):
        s, j = 0.0, 0
        while mask:
            if mask & 1:
                s += ws[j]
            mask >>= 1; j += 1
        return s

    canonical = index.get("canonical") or {}
    sim = _auth_token_sim()
    best: dict = {}   # entity id -> (score, pool entry)
    for ki, qmask in cq.items():
        c, toks, ws, tw = keys[ki]
        if not tq or not tw:
            continue
        bound = 50.0 * (_wsum(wq, qmask) / tq + _wsum(ws, ck[ki]) / tw)
        if bound + 0.05 < min_score:
            continue
        s = _whole_name_score_tokens(a, toks, w, sim)
        if s < min_score:
            continue
        cid = canonical.get(c["id"], c["id"])   # a duplicate resolves to its survivor
        cur = best.get(cid)
        if not cur or (s, -_auth_via_rank(c["via"])) > (cur[0], -_auth_via_rank(cur[1]["via"])):
            best[cid] = (s, c)
    by_id = index["by_id"]
    out = []
    for cid, (s, c) in sorted(best.items(), key=lambda kv: (-kv[1][0], _auth_via_rank(kv[1][1]["via"]), kv[0]))[:k]:
        out.append({**by_id.get(cid, {}), "score": s, "via": c["via"], "matched": c["raw"]})
    return out


def _rr_own_gid(rec: dict):
    """The record's own id (its slices on an entity are not 'another record')."""
    return rec.get("gid")


def _attach_candidate_crops(cands: list) -> None:
    """Where each candidate's nearest listing can be seen: the head box of
    the record it came from (`crop` = folder, stem, idx), in place."""
    for c in cands:
        prov = (c.get("last_slice") or {}).get("provenance") or {}
        if not prov.get("project"):
            continue
        crop = {"folder": str(PROJECTS_ROOT / prov["project"] / "annotations"),
                "stem": prov.get("stem"), "idx": prov.get("idx"), "group_id": prov.get("group_id")}
        try:
            heads, _l, _a = _project_heads(prov["project"])
            h = next((x for x in heads.values() if (x.get("mark") or {}).get("id") == c.get("id")), None)
            if h:
                crop.update({"stem": h["stem"], "idx": h["idx"]})
        except Exception:
            pass
        c["crop"] = crop


def _attach_candidate_people(cands: list, people: list, pages: dict) -> None:
    """For each candidate, in place: how many people its nearest listing
    names (`n_people`; None when that listing cannot be read: no crop, page
    gone) and the surnames it shares with the record's own `people`
    (`shared_surnames`, as `record_people.shared_surnames` returns them:
    `a` = the record, `b` = the candidate). The nearest listing is the one
    the candidate's crop shows. `pages` caches the page files read,
    {(folder, stem): data}, for the length of one call."""
    from app import record_people as _rp
    for c in cands:
        c["n_people"], c["shared_surnames"] = None, []
        crop = c.get("crop") or {}
        if not crop.get("folder") or not crop.get("stem") or crop.get("idx") is None:
            continue
        key = (crop["folder"], crop["stem"])
        if key not in pages:
            try:
                pages[key] = json.loads((Path(crop["folder"]) / f"{crop['stem']}.json").read_text(encoding="utf-8"))
            except Exception:
                pages[key] = None
        shapes = (pages[key] or {}).get("shapes") or []
        idx = crop["idx"]
        if pages[key] is None or not isinstance(idx, int) or not 0 <= idx < len(shapes):
            continue
        theirs = _rp.people_of(shapes[idx].get("structured"))
        c["n_people"] = len({p["name"] for p in theirs})
        c["shared_surnames"] = _rp.shared_surnames(people, theirs)


def _record_candidates(name: str, rec: dict, by_stem: dict, fname: str, k: int,
                       q: str | None = None, crops: bool = True, keep: set | None = None) -> dict:
    """Candidates for one collected record: queries from its identity object
    (13 §1b) or its name text; union over the queries; blocking boosts.
    A keyword `q` (the panel's search box) replaces the record's own names:
    the same ranking, facts and crops for whatever the user types — a name
    fragment, an alias, a seat, or an entity id. `keep` = entity ids listed
    even when they already hold another record of this source."""
    from app import record_resolve as _rr
    head = rec["fragments"][0]
    shapes = (by_stem.get(head["stem"]) or {}).get("shapes") or []
    head_shape = shapes[head["idx"]] if 0 <= head["idx"] < len(shapes) else {}
    ident = rec.get("identity") or _rr.identity_of(head_shape.get("structured"))
    q = (q or "").strip()
    queries = [(q, "search")] if q else _rr.queries_for(rec.get("name") or "", ident)
    index = _load_authority(fname)
    per_query = [(qq, lang, _authority_match(qq, None, None, max(k * 3, 24), fname)) for qq, lang in queries]
    # ...and every spelling of every entity scored on the whole name: the
    # rough search above ranks by characters and can leave the entity out
    per_query += [(qq, lang, _authority_match_names(qq, max(k * 3, 24), fname)) for qq, lang in queries]
    if q:
        raw = index.get("raw_by_id") or {}
        ent = raw.get(q) or raw.get(q.upper())
        if ent:   # an entity id typed verbatim
            per_query.append((q, "id", [{"id": ent.get("id"), "score": 100.0, "via": "id", "raw": ent.get("name") or q}]))
    cfg = load_config(name)
    kind = _record_kind(cfg)
    raw = index.get("raw_by_id") or {}
    q0 = queries[0][0] if queries else (rec.get("name") or "")

    def _lane(ids, via):
        return (q0, via, [{"id": i, "score": _auth_whole_name_score(q0, (raw.get(i) or {}).get("name") or "", index),
                           "via": via, "raw": (raw.get(i) or {}).get("name") or ""} for i in ids])
    cited = None
    pointed = None
    ref = ident.get("issue_ref") if isinstance(ident.get("issue_ref"), dict) else None
    if ref and ref.get("issue") is not None:
        # the row cites an earlier issue — of another volume by year or
        # ordinal ("Lásd az I. évfolyam 14. számát"), or by number alone
        # ("»Közp. Ért.« 97. sz."): then this volume and the one before it
        # are both looked up and the name decides. The entities printed
        # there are candidates by name, boosted (13 §6b).
        srcs = []
        if ref.get("year") or ref.get("volume_no"):
            year = ref.get("year")
            if year is None:
                base = (_authority_meta(fname).get("first_volume_year"))
                year = base + int(ref["volume_no"]) - 1 if base else None
            srcs = [lp["name"] for lp in _linked_projects_cached(fname) if lp.get("source_year") == year]
        else:
            own_year = load_config(name).get("source_year")
            srcs = [name] + [lp["name"] for lp in _linked_projects_cached(fname)
                             if own_year is not None and lp.get("source_year") == own_year - 1]
        ids = []
        for src in srcs:
            for i in (index.get("by_source_issue") or {}).get((src, int(ref["issue"]))) or []:
                if i not in ids:
                    ids.append(i)
        if ids:
            cited = set(ids)
            per_query.append(_lane(ids, "issue"))
    if ref and ref.get("previous") and rec.get("prev_head"):
        # "Lásd az előbbi bejegyzést": the entity of the record printed above
        ph = rec["prev_head"]
        pshapes = (by_stem.get(ph["stem"]) or {}).get("shapes") or []
        pm = (pshapes[ph["idx"]].get("authority") if 0 <= ph["idx"] < len(pshapes) else None) or {}
        if pm.get("id"):
            pid = (index.get("canonical") or {}).get(pm["id"], pm["id"])
            pointed = {pid}
            per_query.append(_lane([pid], "previous"))
    keyed = None
    rn = ident.get("registry_no") if isinstance(ident.get("registry_no"), dict) else None
    if rn and rn.get("folio") is not None and ident.get("court"):
        # the registry key: the entity that holds this court + folio (13 §6b)
        ids = (index.get("by_key") or {}).get((_rr.court_key(ident["court"]), int(rn["folio"]))) or []
        if ids:
            keyed = set(ids)
            per_query.append(_lane(ids, "key"))
    cands = _rr.merge_candidates(per_query, index.get("raw_by_id") or {}, ident, k,
                                 rescore=lambda q, m: _auth_whole_name_score(q, m, index),
                                 exclude_source=None if kind == "ledger" else name,
                                 own_gid=_rr_own_gid(rec),
                                 members=index.get("members"), cited=cited, keyed=keyed, pointed=pointed,
                                 as_of=cfg.get("source_year"), keep=keep)
    if crops:                  # the batch needs no crop locations (each lookup walks a project's records)
        _attach_candidate_crops(cands)
    cur = _rr.summary(head_shape.get("authority"))
    if cur:   # the mark may name an id since merged into a survivor
        cur["canonical_id"] = (index.get("canonical") or {}).get(cur["id"], cur["id"])
    return {"queries": queries, "identity": ident, "candidates": cands, "search": q or None,
            "kind": kind, "key_hits": len(keyed) if keyed else 0,
            "head": {"stem": head["stem"], "idx": head["idx"]}, "current": cur}


def _collect_for(name: str, label, mode):
    """The project's records: the rows of its record datasets (13 §6) when
    the config lists any, else the record-label sweep."""
    from app import records as _records
    ann = project_dir(name) / "annotations"
    pages = _records_pages(ann)
    ds_names = _record_datasets_for(load_config(name))
    if ds_names:
        return _ds_collect_records(ann, pages, ds_names), dict(pages)
    stem_order = {s: i for i, (s, _) in enumerate(pages)}
    coll = _records.collect_records(pages, label, mode, stem_order)
    return coll, dict(pages)


def _ds_collect_records(ann: Path, pages: list, ds_names: list) -> dict:
    """Records from dataset declarations (13 §6): one record per lattice row
    of each declaration named in `record_datasets`, in page order. The head
    fragment is the key column's cell (the resolution mark lives there, as
    on a swept record's head); the other variables' cells follow in
    declaration order. `values` = best-layer text per variable; `identity`
    = the declaration's identity map applied to the values (letter-spaced
    print collapsed, years and serials as ints). The id is derived from
    (dataset, page order, table, row): a session handle like a swept id —
    the mark on the cell is the fact. Same shape as
    records.collect_records, with no unswept boxes."""
    from app import records as _records
    from app import record_resolve as _rr
    from app import ledger as _ledger
    by_stem = dict(pages)
    stem_order = {st: i for i, (st, _) in enumerate(pages)}
    issues = _ledger.issue_of_pages(pages)             # {stem: issue number} from the mastheads
    records: dict = {}
    n_boxes = 0
    for di, dsn in enumerate(ds_names):
        prev_head = None                                   # the record printed above, within a declaration
        prev_court = None                                  # its court, for readings without a town
        try:
            decl = _ds_load_decl(str(ann), dsn)
        except HTTPException as e:
            raise HTTPException(status_code=400, detail=f"record dataset {dsn!r}: {e.detail}")
        if decl.record.unit != "lattice_row":
            raise HTTPException(status_code=400,
                                detail=f"record dataset {dsn!r} must have record.unit = lattice_row")
        ident_map = decl.record.identity or {}
        recs, _findings, _stats = _ds_build(ann, decl)
        for r in recs:
            if r.get("excluded"):
                continue
            stem = r["key"]["stem"]
            if stem not in by_stem:
                continue                                   # a skip page
            shapes = by_stem[stem].get("shapes") or []

            def frag(idx):
                sh = shapes[idx] if 0 <= idx < len(shapes) else {}
                bb = _records._bbox(sh) if sh else None
                return {"stem": stem, "idx": idx, "bbox": list(bb) if bb else None,
                        "continuation": False, "locked": False,
                        "text": _ds_best(_ds_cell_layers(sh))[1][:80] if sh else ""}
            head_idx = r["key"]["idx"]
            frags = [frag(head_idx)]
            seen = {head_idx}
            values = {}
            for var in decl.variables:
                v = r["values"].get(var.name) or {}
                values[var.name] = v.get("text") or ""
                if v.get("idx") is not None and v.get("stem") == stem and v["idx"] not in seen:
                    seen.add(v["idx"]); frags.append(frag(v["idx"]))
            identity = {}
            for ik, vn in ident_map.items():
                t = _rr.unspace(values.get(vn) or "")
                if not t:
                    continue
                if ik in ("founded", "serial_no") and re.fullmatch(r"\d{1,4}", t):
                    identity[ik] = int(t)
                elif ik == "other_names":
                    identity[ik] = [x.strip() for x in re.split(r"\s*[;/|]\s*|\n", t) if x.strip()]
                else:
                    identity[ik] = t
            if "court" in ident_map:
                # a court without a distinguishing token ("törvényszék" alone:
                # the OCR dropped the town line) takes another layer's reading
                # of the same cell, else the court of the record above
                if not _rr.court_key(identity.get("court", "")):
                    v = r["values"].get(ident_map["court"]) or {}
                    cell = shapes[v["idx"]] if v.get("idx") is not None and 0 <= v["idx"] < len(shapes) else {}
                    for lt in _ds_cell_layers(cell).values():
                        if _rr.court_key(_rr.unspace(lt or "")):
                            identity["court"] = _rr.unspace(lt); break
                if not _rr.court_key(identity.get("court", "")) and prev_court:
                    identity["court"] = prev_court
                if _rr.court_key(identity.get("court", "")):
                    prev_court = identity["court"]
            for dk, dv in (r.get("derived") or {}).items():    # parsed ledger fields (13 §6b)
                if dv not in (None, "", {}):
                    identity[dk] = dv
            if issues.get(stem) is not None:
                identity["issue"] = issues[stem]
            gid = ((di + 1) * 10**8 + stem_order[stem] * 10**4
                   + int(r.get("table") or 0) * 1000 + int(r.get("unit_i") or 0))
            name = _rr.display_name(_rr.unspace(r["key"].get("text") or ""), identity)
            records[gid] = {"fragments": frags, "first_stem": stem, "page_span": [stem, stem],
                            "n_pages": 1, "orphan": False, "name": name,
                            "values": values, "identity": identity, "dataset": dsn,
                            "derived": r.get("derived") or {}, "prev_head": prev_head,
                            "table": r.get("table"), "lattice_row": r.get("lattice_row")}
            prev_head = {"stem": stem, "idx": head_idx}
            n_boxes += len(frags)
    return {"records": records, "unswept": [], "n_boxes": n_boxes}


@app.get("/api/project/{name}/records/candidates")
def api_record_candidates(name: str, gid: int = Query(...), k: int = Query(8, ge=1, le=30),
                          q: Optional[str] = Query(None)):
    """Ranked entity candidates for one record, with each candidate's facts
    (seat, founded…), its last slice (year, source, provenance → crop of
    the record it came from) and why it was boosted. `q` searches the
    authority by keyword instead of the record's names (no batch verdict
    then — the scores are against the keyword). Read-only."""
    cfg, label, mode, ann, fname, sy = _records_resolve_ctx(name)
    coll, by_stem = _collect_for(name, label, mode)
    rec = coll["records"].get(gid)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Record {gid} not found")
    rec["gid"] = gid
    out = _record_candidates(name, rec, by_stem, fname, k, q=q)
    from app import record_resolve as _rr
    auto = None
    if not out.get("search"):
        verdict, reason = _rr.decide(out["candidates"], _rr.GOOD_NAME, 5.0)
        auto = {"verdict": verdict, "reason": reason}
    out.update({"gid": gid, "name": rec.get("name"), "authority_file": fname, "source_year": sy,
                "accept_floor": _rr.GOOD_NAME, "auto": auto})
    return out


_CAND_POOL_K = 30      # candidates ranked before the list is cut to the few shown

@app.get("/api/project/{name}/records/candidates-many")
def api_record_candidates_many(name: str, gids: str = Query(...), k: int = Query(5, ge=1, le=30)):
    """The candidates of several records in one call: the project's pages
    are read once instead of once per record (a screen that walks the open
    records asks for the next few ahead). `gids` = record ids, comma
    separated, at most 20. Each item is what …/records/candidates returns
    for that record, or {"error"} for an id that is not a record. Each item
    also carries `mintable` (the record has a name an entity can be made
    from), `n_people`, how many people the record's JSON names, and
    each candidate `n_people` and `shared_surnames`: the surnames its
    nearest listing shares with the record, with the full names and roles
    on both sides (app/record_people.py). Read-only."""
    from app import record_resolve as _rr
    from app import record_people as _rp
    page_cache: dict = {}
    try:
        ids = [int(x) for x in gids.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(status_code=400, detail="gids: record ids separated by commas")
    if not ids or len(ids) > 20:
        raise HTTPException(status_code=400, detail="gids: 1 to 20 record ids")
    cfg, label, mode, ann, fname, sy = _records_resolve_ctx(name)
    coll, by_stem = _collect_for(name, label, mode)
    index = _load_authority(fname)
    items = {}
    for gid in ids:
        rec = coll["records"].get(gid)
        if not rec:
            items[str(gid)] = {"gid": gid, "error": f"Record {gid} not found"}
            continue
        rec["gid"] = gid
        # ranked over a wide pool, then cut: a short list is drawn from the
        # few names a rough search finds first, and can leave out an entity
        # that ranks near the top once its facts are counted
        out = _record_candidates(name, rec, by_stem, fname, max(k, _CAND_POOL_K), crops=False)
        wide = out["candidates"]
        verdict, reason = _rr.decide(wide, _rr.GOOD_NAME, 5.0)
        cands = wide[:k]
        # the entity a model suggested for this record is always listed, first
        head = rec["fragments"][0]
        shapes = (by_stem.get(head["stem"]) or {}).get("shapes") or []
        hs = shapes[head["idx"]] if 0 <= head["idx"] < len(shapes) else {}
        sid = (hs.get("authority_suggestion") or {}).get("entity_id") if not (hs.get("authority") or {}).get("id") else None
        if sid:
            sid = (index.get("canonical") or {}).get(sid, sid)
            sc = next((c for c in wide if c.get("id") == sid), None)
            if sc is None:         # not in the wide pool (far in name, or it already holds
                                   # another record of this source): look it up by its id
                sc = next((c for c in _record_candidates(name, rec, by_stem, fname, 3, q=sid, crops=False,
                                                         keep={sid})["candidates"]
                           if c.get("id") == sid), None)
                if sc is not None:
                    sc.update({"score": None, "boost": None, "via": "suggestion"})
            if sc is not None:
                sc["suggested"] = True
                if not sc.get("name"):   # a lookup by id carries no display name
                    sc["name"] = ((index.get("raw_by_id") or {}).get(sid) or {}).get("name")
                cands = [sc] + [c for c in cands if c.get("id") != sid]
        _attach_candidate_crops(cands)
        mine = _rp.people_of(hs.get("structured"))
        _attach_candidate_people(cands, mine, page_cache)
        out.update({"candidates": cands, "gid": gid, "name": rec.get("name"),
                    "mintable": bool(_rr.display_name(rec.get("name") or "", out.get("identity") or {})),
                    "n_people": len({p["name"] for p in mine}),
                    "auto": {"verdict": verdict, "reason": reason}})
        items[str(gid)] = out
    return {"authority_file": fname, "source_year": sy, "accept_floor": _rr.GOOD_NAME, "items": items}


class ResolveRecordRequest(BaseModel):
    gid:       int
    outcome:   str                          # same | new | successor | clear
    entity_id: Optional[str] = None         # same: the entity; successor: the predecessor
    entity_ids: Optional[list[str]] = None  # successor of several entities: all the predecessors
    edge_type: Optional[str] = None         # successor: rename | merger | split | legal_form | successor
    note:      Optional[str] = None
    source:    str = "human"                # human | auto
    score:     Optional[float] = None
    typed_name: Optional[str] = None        # new | successor: a name typed by hand for a record that has
                                            # none to make an entity from; added to the record's other_names


def _record_add_name(rec: dict, by_stem: dict, ann: Path, typed: str) -> None:
    """Add a name typed by hand to the record: one more item of
    `other_names` ({"name", "lang": null}) in the structured object of its
    head fragment, marked as a hand edit like any edit of that object
    (app/structured.py), so a later model run leaves it alone. A record
    with no structured object gets one, owned by the project schema that
    declares `other_names` when there is one. `rec` and `by_stem` are
    brought up to date in place."""
    from app import structured as _st
    import datetime as _dt
    head = rec["fragments"][0]
    jf = ann / f"{head['stem']}.json"
    with _SHAPE_MERGE_LOCK:
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
            shape = data["shapes"][head["idx"]]
        except Exception:
            raise HTTPException(status_code=500, detail="could not read the head fragment")
        prev = shape.get("structured") if isinstance(shape.get("structured"), dict) else None
        obj = dict(_st.data_of(prev) or {})
        names = list(obj.get("other_names")) if isinstance(obj.get("other_names"), list) else []
        if not any(isinstance(o, dict) and str(o.get("name") or "").strip() == typed for o in names):
            names.append({"name": typed, "lang": None})
        obj["other_names"] = names
        schema = None
        if prev is None:
            for p in sorted((ann.parent / "schemas").glob("*.json")):
                try:
                    if "other_names" in _st.schema_fields(json.loads(p.read_text(encoding="utf-8"))):
                        schema = p.stem
                        break
                except Exception:
                    continue
        st = _st.apply_edit(prev, obj, schema, _dt.datetime.utcnow().isoformat() + "Z")
        shape["structured"] = st
        _write_json(jf, data)
    shapes = (by_stem.get(head["stem"]) or {}).get("shapes") or []
    if 0 <= head["idx"] < len(shapes):
        shapes[head["idx"]]["structured"] = st
    if isinstance(rec.get("identity"), dict):
        rec["identity"] = {**rec["identity"], "other_names": names}


def _apply_resolution(name: str, rec: dict, by_stem: dict, ann: Path, fname: str,
                      source_year, gid: int, outcome: str, entity_id, edge_type, note,
                      source: str, score, entity_ids=None) -> dict:
    """Write one resolution: the authority file (slice / mint / edge) and the
    head fragment's `authority` mark. Returns what was written. A successor
    may follow several entities (`entity_ids`): one entity is made, with one
    edge from each predecessor."""
    from app import record_resolve as _rr
    head = rec["fragments"][0]
    jf = ann / f"{head['stem']}.json"
    shapes = (by_stem.get(head["stem"]) or {}).get("shapes") or []
    head_shape = shapes[head["idx"]] if 0 <= head["idx"] < len(shapes) else {}
    ident = rec.get("identity") or _rr.identity_of(head_shape.get("structured"))
    rname = rec.get("name") or ""
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    seq = ident.get("serial_no") if isinstance(ident.get("serial_no"), int) else None

    if outcome == "clear":
        if "authority" in head_shape:
            with _SHAPE_MERGE_LOCK:
                data = json.loads(jf.read_text(encoding="utf-8"))
                data["shapes"][head["idx"]].pop("authority", None)
                _write_json(jf, data)
        return {"gid": gid, "outcome": "clear"}

    index = _load_authority(fname)
    types = (_authority_meta(fname).get("entity_types") or [])
    etype = types[0] if len(types) == 1 else None
    edge = None
    edges_made = []
    if outcome == "same":
        if not entity_id or entity_id not in index["by_id"]:
            raise HTTPException(status_code=400, detail="same: entity_id must name an existing entity")
        entity_id = (index.get("canonical") or {}).get(entity_id, entity_id)
        sl = _rr.slice_from(ident, rname, name, head["stem"], gid, seq, source_year, etype)
        printed = _rr.display_name(rname, ident)
        alias = {"name": printed, "lang": "hu" if ident.get("name_hu") else None, "source": name} if printed else None
        extra = [a for a in _rr.aliases_from(ident, name) if a["name"] != printed]

        def _do(data):
            e = next((x for x in data.get("entities") or [] if x.get("id") == entity_id), None)
            if not e:
                raise HTTPException(status_code=404, detail=f"Entity not found: {entity_id}")
            slices = e.setdefault("slices", [])
            sig = json.dumps(sl.get("provenance"), sort_keys=True)
            for i, old in enumerate(slices):
                if json.dumps(old.get("provenance"), sort_keys=True) == sig and old.get("source") == sl["source"]:
                    slices[i] = sl; break
            else:
                slices.append(sl)
            known = {_auth_norm(e.get("name") or "")} | {_auth_norm(a.get("name") or "") for a in e.get("aliases") or []}
            added = []
            for a in ([alias] if alias else []) + extra:
                if _auth_norm(a["name"]) not in known:
                    e.setdefault("aliases", []).append({k: v for k, v in a.items() if v is not None})
                    known.add(_auth_norm(a["name"])); added.append(a)
            e["_added_aliases"] = added
            return e
        ent = _auth_file_update(fname, _do)
        _auth_session_note_slice(fname, ent, sl, ent.pop("_added_aliases", []))
    elif outcome in ("new", "successor"):
        preds = []
        if outcome == "successor":
            for p in (list(entity_ids) if entity_ids else [entity_id]):
                if not p or p not in index["by_id"]:
                    raise HTTPException(status_code=400, detail="successor: entity_id must name the predecessor"
                                        if not entity_ids else f"successor: {p!r} is not an entity of this authority")
                if p not in preds:
                    preds.append(p)
            if edge_type not in AUTH_EDGE_TYPES or edge_type == "duplicate_of":
                raise HTTPException(status_code=400, detail=f"successor: edge_type must be one of "
                                                            f"{[t for t in AUTH_EDGE_TYPES if t != 'duplicate_of']}")
        printed = _rr.display_name(rname, ident)
        if not printed:
            raise HTTPException(status_code=400, detail="the record has no name to mint from")
        sl = _rr.slice_from(ident, rname, name, head["stem"], gid, seq, source_year, etype)

        def _do(data):
            if types and etype not in types:
                raise HTTPException(status_code=400, detail=f"the authority declares several entity types {types}; "
                                                            "record resolution needs exactly one")
            ent = {"id": _auth_next_id(data), "name": printed,
                   "aliases": [{k: v for k, v in a.items() if v is not None}
                               for a in _rr.aliases_from(ident, name) if a["name"] != printed],
                   "xref": {}, "attrs": _rr.entity_attrs(ident), "slices": [sl]}
            if etype:
                ent["type"] = etype
            data.setdefault("entities", []).append(ent)
            made = []
            for p in preds:
                ed = {"from": p, "to": ent["id"], "type": edge_type, "as_of": source_year,
                      "source": name, "note": note, "ts": ts}
                data.setdefault("edges", []).append(ed)
                made.append(ed)
            return ent, made
        ent, edges_made = _auth_file_update(fname, _do)
        edge = edges_made[0] if edges_made else None
    else:
        raise HTTPException(status_code=400, detail="outcome must be same | new | successor | clear")

    m = _rr.mark(ent, outcome, source, score, fname, gid, ts, edge, edges_made)
    if source == "human" and _identity.stamp():
        m["by"] = _identity.stamp()                # who decided this record
    if not _merge_shape_fields(jf, head["idx"], {"authority": m}):
        raise HTTPException(status_code=500, detail="could not write the head fragment")
    return {"gid": gid, "outcome": outcome, "entity": {"id": ent.get("id"), "name": ent.get("name")},
            "edge": edge, "edges": edges_made, "mark": m}


@app.post("/api/project/{name}/records/resolve")
def api_resolve_record(name: str, body: ResolveRecordRequest):
    """One record, one decision (13 §2.2): same → slice (+ printed-name
    alias) on the entity; new → mint; successor → mint + typed edge from
    the predecessor (from each of `entity_ids` when the record follows
    several entities); clear → drop the mark. The head fragment's `authority`
    records the decision with `outcome` and `source` (human | auto).
    `typed_name` (new, successor): a name typed by hand for a record that
    has none to make an entity from; it is added to the record's
    `other_names` first (`_record_add_name`), then the decision is stored."""
    if body.outcome not in ("same", "new", "successor", "clear"):
        raise HTTPException(status_code=400, detail="outcome must be same | new | successor | clear")
    cfg, label, mode, ann, fname, sy = _records_resolve_ctx(name)
    if body.outcome != "clear":
        _require_source_year(name, sy)
    coll, by_stem = _collect_for(name, label, mode)
    rec = coll["records"].get(body.gid)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Record {body.gid} not found")
    if body.entity_ids is not None and (body.outcome != "successor" or not body.entity_ids):
        raise HTTPException(status_code=400, detail="entity_ids: one or more predecessors, with outcome successor only")
    typed = " ".join((body.typed_name or "").split())
    if body.typed_name is not None:
        if body.outcome not in ("new", "successor"):
            raise HTTPException(status_code=400, detail="typed_name: with outcome new or successor only")
        if not typed:
            raise HTTPException(status_code=400, detail="typed_name: the name is empty")
        if len(typed) > 300:
            raise HTTPException(status_code=400, detail="typed_name: at most 300 characters")
        _record_add_name(rec, by_stem, ann, typed)
    return _apply_resolution(name, rec, by_stem, ann, fname, sy, body.gid, body.outcome,
                             body.entity_id, body.edge_type, body.note, body.source, body.score,
                             entity_ids=body.entity_ids)


class UndoDecisionRequest(BaseModel):
    gid: int


@app.post("/api/project/{name}/records/undo-decision")
def api_undo_record_decision(name: str, body: UndoDecisionRequest):
    """Take back the decision on ONE record, with what it wrote
    (`record_resolve.undo_one`): the mark leaves the head fragment; in the
    authority file the slice goes (same), or the entity the decision made
    and its succession edge or edges (new, successor). Unlike `clear`, which only
    drops the mark. Refused (409, nothing changed) when the entity the
    decision made has since been linked to another one or holds a listing
    of another record, and while a batch is running on the authority."""
    from app import record_resolve as _rr
    cfg, label, mode, ann, fname, sy = _records_resolve_ctx(name)
    with _RESOLVE_JOBS_LOCK:
        j = _RESOLVE_JOBS.get(name)
        if j and j["state"] == "running":
            raise HTTPException(status_code=409, detail="A resolve job is running for this project; wait for it or stop it")
    if fname in _AUTH_SESSIONS:
        raise HTTPException(status_code=409, detail=f"A batch is running on {fname}; wait for it to finish")
    coll, by_stem = _collect_for(name, label, mode)
    rec = coll["records"].get(body.gid)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Record {body.gid} not found")
    head = rec["fragments"][0]
    shapes = (by_stem.get(head["stem"]) or {}).get("shapes") or []
    a = (shapes[head["idx"]].get("authority") if 0 <= head["idx"] < len(shapes) else None) or {}
    if not (a.get("id") and isinstance(a.get("record"), dict)):
        raise HTTPException(status_code=409, detail=f"Record {body.gid} has no decision to take back")
    if a.get("file") != fname:
        raise HTTPException(status_code=409, detail=f"The decision on record {body.gid} points into {a.get('file')}, not {fname}")
    mark = {"stem": head["stem"], "idx": head["idx"], "id": a["id"], "outcome": a.get("outcome"),
            "group_id": a["record"].get("group_id"), "edge": a.get("edge"), "edges": a.get("edges")}

    def _do(data):
        res = _rr.undo_one(data, name, mark)
        if res["refused"]:
            raise HTTPException(status_code=409, detail=f"Not taken back: {res['refused']}. "
                                                        "Nothing was changed; sort it out in the entity browser.")
        return res
    res = _auth_file_update(fname, _do)
    _AUTH_CACHE.pop(fname, None); _AUTH_META_CACHE.pop(fname, None)
    jf = ann / f"{head['stem']}.json"
    with _SHAPE_MERGE_LOCK:
        data = json.loads(jf.read_text(encoding="utf-8"))
        sh = data["shapes"][head["idx"]]
        cur = sh.get("authority")
        if isinstance(cur, dict) and cur.get("id") == a["id"] and cur.get("file") == fname:
            sh.pop("authority", None)
            _write_json(jf, data)
    return {"gid": body.gid, "outcome": a.get("outcome"), "entity": {"id": a.get("id"), "name": a.get("name")},
            "counts": res["counts"], "edge": res["edge"], "edges": res["edges"]}


class ResolveRecordsBatch(BaseModel):
    record_ids:     Optional[list[int]] = None
    pattern:        Optional[str] = None     # regex on the head fragment's stem
    accept_floor:   float = 85.0             # the GOOD tier (record_resolve.decide); sure = +10, weak = -15
    margin:         float = 5.0              # best must lead the runner-up by this (ranked score) to be unambiguous
    mint_unmatched: bool = False             # bootstrap: records with no plausible candidate become new entities;
                                             # a record whose candidate was held back (unsure) stays open
    mint_changes:   bool = False             # ledger: mint change / deletion events too (a first volume: the firms
                                             # were registered before it); otherwise such events stay open
    overwrite:      bool = False             # re-decide records already marked by auto (human marks are never touched)
    dry_run:        bool = False
    background:     bool = False             # run as a server job; poll …/resolve-records/status


_RESOLVE_JOBS: dict = {}       # project name -> job status dict
_RESOLVE_JOBS_LOCK = threading.Lock()


@app.post("/api/project/{name}/resolve-records")
def api_resolve_records_batch(name: str, body: ResolveRecordsBatch):
    """Resolve many records: best candidate at or above `accept_floor` and
    unambiguous (leads by `margin`) → same (source auto); otherwise → new
    when `mint_unmatched` (the bootstrap of a first source) and no candidate
    could plausibly be the same entity, else left for the browser (a record
    whose candidate was held back as unsure is never minted). Human decisions are never overwritten; auto ones only with
    `overwrite`. Dry run reports the decisions without writing. A write run
    holds the authority in memory (an authority session) and writes it at
    the end; `background` runs it as a server job with live progress
    (`GET …/resolve-records/status`, `POST …/resolve-records/stop`)."""
    sy = _records_resolve_ctx(name)[5]              # fail early on a bad project
    if not body.dry_run:
        _require_source_year(name, sy)
    if not body.background:
        return _resolve_records(name, body)
    with _RESOLVE_JOBS_LOCK:
        j = _RESOLVE_JOBS.get(name)
        if j and j["state"] == "running":
            raise HTTPException(status_code=409, detail="A resolve job is already running for this project")
        job = {"state": "running", "stop": False, "phase": 1, "done": 0, "total": None,
               "counts": {}, "current": "", "started": time.time(), "finished": None,
               "error": None, "result": None, "dry_run": body.dry_run}
        _RESOLVE_JOBS[name] = job

    def _run():
        try:
            job["result"] = _resolve_records(name, body, job)
            job["state"] = "stopped" if job["stop"] else "finished"
        except HTTPException as e:
            job["state"], job["error"] = "failed", e.detail
        except Exception as e:
            job["state"], job["error"] = "failed", f"{type(e).__name__}: {e}"
        finally:
            job["finished"] = time.time()
    threading.Thread(target=_run, daemon=True).start()
    return {"ok": True, "job": {k: v for k, v in job.items() if k != "result"}}


@app.get("/api/project/{name}/resolve-records/status")
def api_resolve_records_status(name: str, items: bool = Query(False)):
    """The project's resolve job: state (running / finished / stopped /
    failed), pass, done / total, counts so far; with `items` the finished
    run's full result."""
    with _RESOLVE_JOBS_LOCK:
        j = _RESOLVE_JOBS.get(name)
        if not j:
            return {"job": None}
        out = {k: v for k, v in j.items() if k != "result"}
        if items and j.get("result") is not None:
            out["result"] = j["result"]
        return {"job": out}


@app.post("/api/project/{name}/resolve-records/stop")
def api_resolve_records_stop(name: str):
    with _RESOLVE_JOBS_LOCK:
        j = _RESOLVE_JOBS.get(name)
        if not j or j["state"] != "running":
            return {"ok": False, "detail": "No running job"}
        j["stop"] = True
    return {"ok": True}


class UndoResolveRecords(BaseModel):
    dry_run: bool = True


def _record_marks(ann: Path, fname: str) -> tuple:
    """(auto, human): the record marks on a project's head fragments that
    point into `fname`, as {stem, idx, id, outcome, group_id}."""
    auto, human = [], []
    for jf in sorted(ann.glob("*.json")):
        try:
            shapes = json.loads(jf.read_text(encoding="utf-8")).get("shapes") or []
        except (OSError, ValueError):
            continue
        for idx, sh in enumerate(shapes):
            a = sh.get("authority") if isinstance(sh, dict) else None
            if not (isinstance(a, dict) and a.get("id") and a.get("file") == fname and isinstance(a.get("record"), dict)):
                continue
            m = {"stem": jf.stem, "idx": idx, "id": a["id"], "outcome": a.get("outcome"),
                 "group_id": a["record"].get("group_id")}
            (auto if a.get("source") == "auto" else human).append(m)
    return auto, human


@app.post("/api/project/{name}/resolve-records/undo")
def api_resolve_records_undo(name: str, body: UndoResolveRecords):
    """Take back the project's AUTOMATIC resolutions (`record_resolve.undo_auto`):
    the auto marks leave the head fragments; in the authority file the slices
    those marks wrote, the aliases this source added and the entities the
    run minted are removed. Human decisions stay, and so does an entity the
    run minted that someone has since linked to another. The dry run (the
    default) only counts. A real run first saves the authority file and the
    pages it will change to `intermediate/resolve_undo_<time>.zip`."""
    from app import record_resolve as _rr
    cfg, label, mode, ann, fname, sy = _records_resolve_ctx(name)
    with _RESOLVE_JOBS_LOCK:
        j = _RESOLVE_JOBS.get(name)
        if j and j["state"] == "running":
            raise HTTPException(status_code=409, detail="A resolve job is running for this project; wait for it or stop it")
    if fname in _AUTH_SESSIONS:
        raise HTTPException(status_code=409, detail=f"A batch is running on {fname}; wait for it to finish")
    path = AUTHORITIES_DIR / fname
    auto, human = _record_marks(ann, fname)
    plan = _rr.undo_auto(json.loads(path.read_text(encoding="utf-8")), name, auto, human)
    by_stem: dict = {}
    for m in plan["undone"]:
        by_stem.setdefault(m["stem"], []).append(m)
    out = {"authority_file": fname, "dry_run": body.dry_run, "counts": plan["counts"], "pages": len(by_stem),
           "kept_linked": [{"id": m["id"], "stem": m["stem"], "group_id": m["group_id"]} for m in plan["kept_linked"]][:200]}
    if body.dry_run or not plan["undone"]:
        return out
    import zipfile
    snap = project_dir(name) / "intermediate"
    snap.mkdir(exist_ok=True)
    snap = snap / f"resolve_undo_{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.zip"
    with zipfile.ZipFile(snap, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(path, f"authorities/{fname}")
        for stem in by_stem:
            z.write(ann / f"{stem}.json", f"annotations/{stem}.json")
    # the authority first: if the pages are not all reached, a second run
    # still finds the marks and finishes the job
    res = _auth_file_update(fname, lambda data: _rr.undo_auto(data, name, auto, human))
    _AUTH_CACHE.pop(fname, None); _AUTH_META_CACHE.pop(fname, None)
    dropped = 0
    for stem, marks in by_stem.items():
        jf = ann / f"{stem}.json"
        with _SHAPE_MERGE_LOCK:
            data = json.loads(jf.read_text(encoding="utf-8"))
            shapes = data.get("shapes") or []
            n = 0
            for m in marks:
                a = shapes[m["idx"]].get("authority") if 0 <= m["idx"] < len(shapes) else None
                if isinstance(a, dict) and a.get("source") == "auto" and a.get("id") == m["id"] and a.get("file") == fname:
                    shapes[m["idx"]].pop("authority", None)
                    n += 1
            if n:
                _write_json(jf, data)
                dropped += n
    out["counts"] = dict(res["counts"], marks=dropped)
    out["snapshot"] = f"intermediate/{snap.name}"
    return out


def _resolve_records(name: str, body: ResolveRecordsBatch, job: dict | None = None) -> dict:
    """A write run holds the authority in memory and writes it once at the
    end (and every ~60 s); a dry run touches nothing."""
    cfg, label, mode, ann, fname, sy = _records_resolve_ctx(name)
    if body.dry_run:
        return _resolve_records_run(name, body, job)
    _auth_session_begin(fname)
    try:
        return _resolve_records_run(name, body, job)
    finally:
        _auth_session_flush(fname, end=True)


def _resolve_records_run(name: str, body: ResolveRecordsBatch, job: dict | None = None) -> dict:
    from app import record_resolve as _rr
    cfg, label, mode, ann, fname, sy = _records_resolve_ctx(name)
    try:
        rx = re.compile(body.pattern) if body.pattern else None
    except re.error as e:
        raise HTTPException(status_code=400, detail=f"Bad pattern: {e}")
    coll, by_stem = _collect_for(name, label, mode)
    wanted = set(body.record_ids) if body.record_ids is not None else None
    items, counts = [], {"same": 0, "new": 0, "unresolved": 0, "kept": 0}
    # A ledger volume registers thousands of firms (13 §6b): minting them one
    # by one would rewrite the authority file and rebuild its index per row.
    # So: pass 1 = the registrations (no verb of change, no cited issue), in
    # reading order, minted together in one update and one write per page;
    # pass 2 = every other row, one by one, against the index that now holds
    # the year's registrations. A census keeps the single pass.
    kind = _record_kind(cfg)
    bulk = kind == "ledger" and body.mint_unmatched and not body.dry_run

    def _is_reg(r):
        ident = r.get("identity") or {}
        return ident.get("event_type") in (None, "registered") and not ident.get("issue_ref")
    order = sorted(coll["records"])
    if bulk:
        order = [g for g in order if _is_reg(coll["records"][g])] + [g for g in order if not _is_reg(coll["records"][g])]
    pending: list = []                       # pass 1: (gid, rec, head, item)
    if job is not None:
        job["total"] = len(order) if wanted is None else len([g for g in order if g in wanted])

    def _flush_pending():
        if pending:
            if job is not None:
                job["current"] = f"writing {len(pending)} new entities and their marks"
            _bulk_mint(name, ann, fname, sy, pending, by_stem)
            pending.clear()
    for gid in order:
        rec = coll["records"][gid]
        head = rec["fragments"][0]
        if job is not None:
            if job.get("stop"):
                break
            job["phase"] = 2 if (bulk and not _is_reg(rec)) else 1
            job["current"] = (rec.get("name") or "")[:60]
            job["counts"] = dict(counts)
        if bulk and pending and not _is_reg(rec):
            _flush_pending()                 # pass 2 begins: later rows must see the minted entities
        if wanted is not None and gid not in wanted:
            continue
        if rx and not rx.search(head["stem"]):
            continue
        shapes = (by_stem.get(head["stem"]) or {}).get("shapes") or []
        cur = (shapes[head["idx"]].get("authority") if 0 <= head["idx"] < len(shapes) else None) or {}
        if cur.get("id") and (cur.get("source") == "human" or not body.overwrite):
            counts["kept"] += 1
            items.append({"id": gid, "name": rec.get("name"), "decision": "kept", "entity": cur.get("id")})
            continue
        rec["gid"] = gid
        ident0 = rec.get("identity") or {}
        rn0 = ident0.get("registry_no") if isinstance(ident0.get("registry_no"), dict) else None
        if (kind == "ledger" and rn0 and rn0.get("sub") == 1 and rn0.get("folio") is not None
                and ident0.get("event_type") in (None, "registered") and not ident0.get("issue_ref")):
            # a ledger row whose sub-number is 1 is the FIRST entry at its registry
            # position: a new entry by definition, no candidate search needed
            # (four fifths of a volume's rows; the search is the batch's cost)
            c = {"candidates": [], "identity": ident0, "kind": kind, "key_hits": 0}
            cands, best, verdict, reason, held = [], None, "open", "first entry at its registry position", False
        else:
            # 8, not only the two the decision compares: a candidate with a close
            # name ranked below fact-boosted ones still holds the record back
            c = _record_candidates(name, rec, by_stem, fname, 8, crops=False)
            cands = c["candidates"]
            best = cands[0] if cands else None
            verdict, reason, held = _rr.decide3(cands, body.accept_floor, body.margin)
        ev = (c.get("identity") or {}).get("event_type")
        rn = (c.get("identity") or {}).get("registry_no")
        has_new_key = (c.get("kind") == "ledger" and isinstance(rn, dict) and rn.get("folio") is not None
                       and not c.get("key_hits"))
        if verdict == "same":
            decision, ent = "same", best["id"]
        elif body.mint_unmatched and held and not has_new_key:
            # a candidate that may be the same entity was held back: a question
            # for a human, never a new entity (minting it would make a duplicate)
            decision, ent, reason = "unresolved", None, f"{reason}; possible match, not minted"
        elif body.mint_unmatched and (c.get("kind") != "ledger" or ev in (None, "registered") or body.mint_changes):
            decision, ent = "new", None
        elif body.mint_unmatched and has_new_key:
            # a ledger row at a registry position nobody holds is a new
            # entry whatever its verb (its registration predates the series)
            decision, ent, reason = "new", None, f"{reason}; new registry position"
        elif body.mint_unmatched:
            # ledger: a later event of a firm nobody registered is a gap to look at, not a new firm
            decision, ent, reason = "unresolved", None, f"{reason}; a '{ev}' event is not minted"
        else:
            decision, ent = "unresolved", None
        item = {"id": gid, "name": rec.get("name") or _rr.display_name("", c.get("identity") or {}),
                "decision": decision, "entity": ent, "reason": reason,
                "best": ({"id": best["id"], "name": best.get("name"), "score": best["score"],
                          "boost_why": best.get("boost_why"), "seat_agree": best.get("seat_agree"),
                          "year_agree": best.get("year_agree")} if best else None)}
        if not body.dry_run and decision in ("same", "new"):
            if bulk and decision == "new" and _is_reg(rec):
                pending.append((gid, rec, head, item))
            else:
                try:
                    res = _apply_resolution(name, rec, by_stem, ann, fname, sy, gid, decision, ent, None, None,
                                            "auto", best["score"] if (best and decision == "same") else None)
                    item["entity"] = res["entity"]["id"]
                    # the file changed: later records must see the new entity
                    by_stem[head["stem"]] = json.loads((ann / f"{head['stem']}.json").read_text(encoding="utf-8"))
                except HTTPException as e:
                    item["decision"], item["error"] = "error", e.detail
        counts[decision] = counts.get(decision, 0) + 1
        items.append(item)
        if job is not None:
            job["done"] += 1
    if bulk:
        _flush_pending()
    if job is not None:
        job["counts"], job["current"] = dict(counts), ""
    for it in items:                         # bulk mints that failed are errors, not news
        if it.get("error") and it.get("decision") == "error":
            counts["new"] = max(0, counts.get("new", 0) - 1); counts["error"] = counts.get("error", 0) + 1
    return {"authority_file": fname, "source_year": sy, "dry_run": body.dry_run,
            "n_records": len(coll["records"]), "counts": counts, "items": items}


def _bulk_mint(name: str, ann: Path, fname: str, source_year, pending: list, by_stem: dict) -> int:
    """Mint many records as new entities in ONE authority update and one
    write per page: the ledger bootstrap's pass 1 (see the batch). Each
    item gets its entity id; a record without a name becomes an error."""
    from app import record_resolve as _rr
    types = (_authority_meta(fname).get("entity_types") or [])
    etype = types[0] if len(types) == 1 else None
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    docs = []
    for gid, rec, head, item in pending:
        ident = rec.get("identity") or {}
        rname = rec.get("name") or ""
        printed = _rr.display_name(rname, ident)
        if not printed:
            item["decision"], item["error"] = "error", "the record has no name to mint from"
            continue
        seq = ident.get("serial_no") if isinstance(ident.get("serial_no"), int) else None
        sl = _rr.slice_from(ident, rname, name, head["stem"], gid, seq, source_year, etype)
        ent = {"name": printed,
               "aliases": [{k: v for k, v in a.items() if v is not None}
                           for a in _rr.aliases_from(ident, name) if a["name"] != printed],
               "xref": {}, "attrs": _rr.entity_attrs(ident), "slices": [sl]}
        if etype:
            ent["type"] = etype
        docs.append((gid, head, item, ent))
    if not docs:
        return 0

    def _do(data):
        if types and etype not in types:
            raise HTTPException(status_code=400, detail=f"the authority declares several entity types {types}; "
                                                        "record resolution needs exactly one")
        scheme = data.get("id_scheme") or {}
        prefix, width = scheme.get("prefix"), int(scheme.get("width") or 6)
        if not prefix:
            raise HTTPException(status_code=400, detail="This authority declares no id_scheme {prefix, width}; minting needs one.")
        hi = _auth_id_hi(data, prefix)
        ents = data.setdefault("entities", [])
        for _g, _h, _i, ent in docs:
            hi += 1
            ent["id"] = f"{prefix}{hi:0{width}d}"
            ents.append(ent)
        return len(docs)
    _auth_file_update(fname, _do)
    marks_by_stem: dict = {}
    for gid, head, item, ent in docs:
        item["entity"] = ent["id"]
        marks_by_stem.setdefault(head["stem"], {})[head["idx"]] = _rr.mark(ent, "new", "auto", None, fname, gid, ts)
    for stem, marks in marks_by_stem.items():
        jf = ann / f"{stem}.json"
        with _SHAPE_MERGE_LOCK:
            data = json.loads(jf.read_text(encoding="utf-8"))
            shapes = data.get("shapes") or []
            for idx, m in marks.items():
                if 0 <= idx < len(shapes):
                    shapes[idx]["authority"] = m
            _write_json(jf, data)
        by_stem[stem] = data
    return len(docs)


# ---------------------------------------------------------------------------
# Routes — the entity view: linked projects per authority + the cross-source
# table (app/entities.py, 13 §2.4 / P12 item 2)
# ---------------------------------------------------------------------------

def _linked_projects(fname: str) -> list:
    """Projects whose records resolve against `fname`, with their year."""
    out = []
    for p in list_projects():
        if p.get("record_authority") == fname:
            out.append({"name": p["name"], "source_year": p.get("source_year"), "pages": p.get("pages")})
    return out


_LINKED_CACHE: dict = {}      # fname -> (time, list)


def _linked_projects_cached(fname: str, ttl: float = 30.0) -> list:
    """`_linked_projects` with a short cache: the candidate function asks per
    record and a batch asks thousands of times."""
    hit = _LINKED_CACHE.get(fname)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    out = _linked_projects(fname)
    _LINKED_CACHE[fname] = (time.time(), out)
    return out


def _project_heads(name: str):
    """(heads, label, annotations folder) for a linked project: record heads
    with their marks. The pages are read only when the folder changed since
    the heads were last made (or the record settings did): this is asked
    once per candidate when candidates are listed, and reading a whole
    volume each time was most of that call's time."""
    from app import entities as _ent
    cfg = load_config(name)
    ds_names = _record_datasets_for(cfg)
    label, mode = (None, None) if ds_names else _records_settings(cfg)
    ann = project_dir(name) / "annotations"
    collect = (lambda pg, so: _ds_collect_records(ann, pg, ds_names)) if ds_names else None
    key = (label, mode, tuple(ds_names))
    return (_ent.record_heads(name, ann, lambda: _records_pages(ann), label, mode, collect=collect, key=key),
            label or ", ".join(ds_names), ann)


@app.get("/api/entities/groups")
def api_entity_groups(authority: Optional[str] = Query(None)):
    """The authority files. Without `authority`: every file with what it
    holds (entities, edges, slices) and the projects linked to it (same
    `record_authority`) with their source year. Nothing is counted, so the
    list answers at once however large the linked projects are; authorities
    with no linked project are listed too. With `authority=<file>`: that
    one group, each linked project with how many records it has and how
    many are resolved / open (`counted`: true). This reads every page of
    those projects, so it is asked for one authority at a time, when the
    user opens it."""
    from app import entities as _ent
    if authority is not None and not (AUTHORITIES_DIR / authority).is_file():
        raise HTTPException(status_code=404, detail=f"Authority file not found: {authority}")
    linked: dict = {}                           # every project's settings are read once, not once per file
    for pr in list_projects():
        if pr.get("record_authority"):
            linked.setdefault(pr["record_authority"], []).append(
                {"name": pr["name"], "source_year": pr.get("source_year"), "pages": pr.get("pages")})
    groups = []
    for p in sorted(AUTHORITIES_DIR.glob("*.authority.json")):
        if authority is not None and p.name != authority:
            continue
        try:
            meta = _authority_meta(p.name)
        except Exception as e:
            groups.append({"file": p.name, "error": str(e), "projects": []}); continue
        projs = linked.get(p.name) or []
        if authority is not None:
            counted = []
            for lp in projs:
                try:
                    heads, label, ann = _project_heads(lp["name"])
                    n_res = sum(1 for h in heads.values() if (h.get("mark") or {}).get("id"))
                    counted.append({**lp, "record_label": label, "n_records": len(heads),
                                    "n_resolved": n_res, "n_open": len(heads) - n_res})
                except HTTPException as e:
                    counted.append({**lp, "error": e.detail, "n_records": 0, "n_resolved": 0, "n_open": 0})
            projs = counted
        groups.append({"file": p.name, "authority": meta.get("authority"),
                       "entity_types": meta.get("entity_types"),
                       "n_entities": meta.get("n_entities"),
                       "n_edges": meta.get("n_edges"), "slices_present": meta.get("slices_present"),
                       "counted": authority is not None,
                       "projects": _ent.columns_for(projs)})
    return {"groups": groups}


@app.get("/api/entities/table")
def api_entity_table(authority: str = Query(...), q: Optional[str] = Query(None),
                     filter: Optional[str] = Query(None), offset: int = Query(0, ge=0),
                     limit: int = Query(200, ge=1, le=2000)):
    """The cross-source table of one authority: columns = linked projects by
    year, rows = entities with a cell per project they have a record in
    (page stem + head index to open the editor), edges, and the open
    (unresolved) records of each project. `q` filters by name / alias / id;
    `filter` = missing | chain | dup | single."""
    from app import entities as _ent
    path = AUTHORITIES_DIR / authority
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Authority file not found: {authority}")
    data = json.loads(path.read_text(encoding="utf-8"))
    index = _load_authority(authority)
    linked = _ent.columns_for(_linked_projects(authority))
    heads_by_project, unresolved, columns = {}, {}, []
    for lp in linked:
        try:
            heads, label, ann = _project_heads(lp["name"])
        except HTTPException as e:
            columns.append({**lp, "error": e.detail, "folder": None}); continue
        heads_by_project[lp["name"]] = heads
        unresolved[lp["name"]] = _ent.unresolved_for(heads)
        columns.append({**lp, "record_label": label, "folder": str(ann),
                        "n_records": len(heads), "n_open": len(unresolved[lp["name"]])})
    rows = _ent.entity_rows(data.get("entities") or [], data.get("edges") or [],
                            heads_by_project, index.get("canonical") or {},
                            {c["name"]: c.get("source_year") for c in columns})
    total_all = len([e for e in data.get("entities") or [] if e.get("id")])   # entities, not grouped rows
    rows = _ent.filter_rows(rows, q, filter, len(heads_by_project))
    return {"authority": data.get("authority"), "file": authority, "columns": columns,
            "n_entities": total_all, "n_rows": len(rows), "offset": offset, "limit": limit,
            "rows": rows[offset:offset + limit], "unresolved": unresolved,
            "editor": "/static/index.html"}


def _record_job_projects() -> list:
    """Every project a record job can run on: it has a record label (its
    records are the chains of that label's boxes; a project whose records
    are the rows of dataset declarations holds no record JSON). Light: one
    settings file per project, no page is read. By year, then name."""
    from app import records as _records
    out = []
    if PROJECTS_ROOT.exists():
        for pdir in sorted(PROJECTS_ROOT.iterdir()):
            if not pdir.is_dir() or pdir.name.startswith(".") or pdir.name == "_trash":
                continue
            try:
                cfg = load_config(pdir.name)
            except Exception:
                continue
            label = _records.record_label_for(cfg)
            if not label or label not in (cfg.get("labels") or []) or _record_datasets_for(cfg):
                continue
            out.append({"name": pdir.name, "source_year": cfg.get("source_year"),
                        "record_authority": cfg.get("record_authority") or None, "record_label": label})
    out.sort(key=lambda p: (not isinstance(p["source_year"], int), p["source_year"] if isinstance(p["source_year"], int) else 0,
                            p["name"]))
    return out


@app.get("/api/records/job-projects")
def api_record_job_projects():
    """The projects a record job can be run on, for the job screen's picker
    (07 P9 item 12): every project with a record label that the caller may
    view, with its source year, the authority its records resolve against
    (none: the project stands alone) and whether the caller may run jobs
    there (`may_manage`). `authorities` names the authority files met.
    Nothing is counted, so the list answers at once; `hidden` counts the
    projects the caller may not view."""
    u = _identity.current()
    projects, hidden, auths = [], 0, {}
    for p in _record_job_projects():
        if not (u.get("admin") or _identity.may(u, p["name"], "view")):
            hidden += 1
            continue
        p["may_manage"] = bool(u.get("admin") or _identity.may(u, p["name"], "manage"))
        projects.append(p)
        f = p["record_authority"]
        if f and f not in auths:
            try:
                meta = _authority_meta(f) if (AUTHORITIES_DIR / f).is_file() else None
            except Exception:
                meta = None
            auths[f] = {"authority": (meta or {}).get("authority") or f, "n_entities": (meta or {}).get("n_entities"),
                        "missing": meta is None}
    return {"projects": projects, "authorities": auths, "hidden": hidden}


@app.get("/api/entities/extract-jobs")
def api_entity_extract_jobs(authority: Optional[str] = Query(None), refresh: bool = Query(False)):
    """The overnight record jobs started over several projects (07 P9 items
    10 and 12): one entry per job, one part per project job that carries
    its tag (`authority_job`), newest first. Without `authority`: every
    such job. With `authority`: the jobs with at least one part in a project
    linked to that authority. Either way a job comes with ALL its parts,
    whatever authority their projects have (a job can run over projects
    picked freely). A part is an ordinary overnight job of its project:
    it is applied, cancelled and removed there. `refresh` re-checks the
    statuses with the provider. Projects the caller may not view are left
    out and counted in `hidden_projects`.

    `project_jobs`: the record jobs that carry no tag (started inside a
    project) and are not applied yet, one entry per job, by year. Their
    records count as waiting in a run of the same schema
    (`_records_waiting_in_jobs`), so the job screen has to be able to show
    them. With `authority`: only those of the projects linked to it."""
    from app import entities as _ent
    if authority is not None and not (AUTHORITIES_DIR / authority).is_file():
        raise HTTPException(status_code=404, detail=f"Authority file not found: {authority}")
    u = _identity.current()
    groups, hidden = {}, 0
    # every project that can hold a tagged job: the projects a record job can
    # run on, and with `authority` the ones linked to it (whatever their records are)
    cands = {p["name"]: p for p in _record_job_projects()}
    if authority is not None:
        for p in _linked_projects(authority):
            cands.setdefault(p["name"], p)
    # first what is stored: which jobs there are and which authorities their
    # parts have. Only then the provider is asked, and only for the projects
    # that hold a part of a job that is listed.
    stored, auths = [], {}
    linked = {p["name"] for p in _linked_projects(authority)} if authority is not None else None
    for p in _ent.columns_for(list(cands.values())):
        ann = project_dir(p["name"]) / "annotations"
        jf = PROJECTS_ROOT / p["name"] / "intermediate" / "llm_batch_jobs.json"    # read in place: nothing is made
        try:
            recs = [j for j in (json.loads(jf.read_text(encoding="utf-8")).get("jobs", []) if jf.exists() else [])
                    if j.get("kind") == "records"]
        except Exception:
            recs = []
        tagged = [j for j in recs if j.get("authority_job")]
        # no tag and not applied: the jobs `_records_waiting_in_jobs` makes a run wait for
        loose = [j for j in recs if not j.get("authority_job")
                 and j.get("status") not in ("applied", "failed", "cancelled", "expired")
                 and (linked is None or p["name"] in linked)]
        if tagged or loose:
            stored.append((p, ann, tagged, loose))
            for j in tagged:
                auths.setdefault(j["authority_job"], set()).add(j.get("authority"))
    wanted = {t for t, a in auths.items() if authority is None or authority in a}   # the whole job, not one authority's parts
    project_jobs = []
    for lp, ann, tagged, loose in stored:
        if not loose and not any(j["authority_job"] in wanted for j in tagged):
            continue
        if not (u.get("admin") or _identity.may(u, lp["name"], "view")):
            hidden += 1
            continue
        try:
            jobs = (api_llm_batch_jobs(str(ann), True)["jobs"] if refresh
                    else [_llm_job_public(j) for j in tagged + loose])
        except Exception:
            continue
        loose_ids = {j.get("id") for j in loose}      # one that just failed at the provider is still shown, this once
        for j in jobs:
            if j.get("kind") != "records":
                continue
            tag = j.get("authority_job")
            part = {"project": lp["name"], "source_year": lp.get("source_year"), "folder": str(ann),
                    "may_manage": bool(u.get("admin") or _identity.may(u, lp["name"], "manage")),
                    "job": j.get("id"),
                    **{k: j.get(k) for k in ("status", "status_note", "counts", "n_cells", "applied_cells",
                                             "failed_requests", "submitted", "applied_ts", "on_clash")}}
            if not tag:
                if j.get("id") in loose_ids:
                    project_jobs.append({**part, "schema_name": j.get("schema_name"), "model": j.get("model")})
                continue
            if tag not in wanted:
                continue
            g = groups.setdefault(tag, {"id": tag, "schema_name": j.get("schema_name"), "model": j.get("model"),
                                        "submitted": j.get("submitted"), "parts": []})
            g["submitted"] = min(g["submitted"] or j.get("submitted") or "", j.get("submitted") or "") or g["submitted"]
            g["parts"].append(part)
    out = sorted(groups.values(), key=lambda g: g.get("submitted") or "", reverse=True)
    return {"authority": authority, "jobs": out, "project_jobs": project_jobs, "hidden_projects": hidden}


# ---------------------------------------------------------------------------
# Routes — the model judge for open records (app/record_judge.py, 13 §2.3)
# ---------------------------------------------------------------------------

class JudgeRecordsRequest(BaseModel):
    record_ids:     Optional[list[int]] = None
    pattern:        Optional[str] = None
    stage1:         bool = True              # decision model on facts
    stage2:         bool = True              # vision model on crops for what stage 1 left unsure
    threshold:      float = 0.85             # stage-1 confidence that makes a suggestion
    vision_model:   str = "gpt-4.1-mini"
    max_candidates: int = 3
    overwrite:      bool = False             # re-judge records that already carry a suggestion
    dry_run:        bool = False


def _candidate_crop_b64(cand: dict) -> Optional[str]:
    """The crop of the record a candidate entity was last seen in (its last
    slice's provenance), via that project's record heads."""
    from app import record_extract as _rx
    prov = (cand.get("last_slice") or {}).get("provenance") or {}
    proj, gid = prov.get("project"), prov.get("group_id")
    if not proj:
        return None
    try:
        heads, label, ann = _project_heads(proj)
    except Exception:
        return None
    # the live mark first (records get renumbered by resweeps), the slice's number second
    h = next((x for x in heads.values() if (x.get("mark") or {}).get("id") == cand.get("id")), None) \
        or (heads.get(gid) if gid is not None else None)
    if not h:
        return None
    try:
        data = json.loads((ann / f"{h['stem']}.json").read_text(encoding="utf-8"))
        sh = data["shapes"][h["idx"]]
        from app import crops as _crops
        bb = _rx._box(sh)
        return _rx.fragment_image_b64(_crops.find_image(ann, data, h["stem"]), bb) if bb else None
    except Exception:
        return None


@app.post("/api/project/{name}/judge-records")
def api_judge_records(name: str, body: JudgeRecordsRequest):
    """Suggest a verdict for open records (13 §2.3): stage 1 asks the
    decision model (facts only); what it leaves unsure goes to stage 2, a
    vision model that sees the record's and the candidates' crops. The
    suggestion is stored on the head fragment as `authority_suggestion`;
    nothing is written to the authority file. Meant to be called in chunks
    (`record_ids`) by the batch op. Dry run lists the open records and the
    candidates each would be judged against."""
    from app import record_resolve as _rr
    from app import record_judge as _rj
    from app import record_extract as _rx
    cfg, label, mode, ann, fname, sy = _records_resolve_ctx(name)
    try:
        rx = re.compile(body.pattern) if body.pattern else None
    except re.error as e:
        raise HTTPException(status_code=400, detail=f"Bad pattern: {e}")
    coll, by_stem = _collect_for(name, label, mode)
    wanted = set(body.record_ids) if body.record_ids is not None else None
    dcfg = _rj.decision_config()
    if body.stage1 and not body.dry_run and not dcfg["endpoint"]:
        raise HTTPException(status_code=400, detail=(
            "Stage 1 needs the decision model: set DEDUST_DECISION_ENDPOINT (and DEDUST_DECISION_KEY "
            "or a managed identity with the Cognitive Services User role) on the server."))
    vision_client = None
    items, counts = [], {"suggested": 0, "unsure": 0, "kept": 0, "skipped": 0, "error": 0}
    tokens_in = tokens_out = 0
    for gid in sorted(coll["records"]):
        rec = coll["records"][gid]
        head = rec["fragments"][0]
        if wanted is not None and gid not in wanted:
            continue
        if rx and not rx.search(head["stem"]):
            continue
        shapes = (by_stem.get(head["stem"]) or {}).get("shapes") or []
        hs = shapes[head["idx"]] if 0 <= head["idx"] < len(shapes) else {}
        if (hs.get("authority") or {}).get("id"):
            counts["skipped"] += 1; continue                     # resolved: nothing to judge
        if hs.get("authority_suggestion") and not body.overwrite:
            counts["kept"] += 1; continue
        rec["gid"] = gid
        # no crop locations: stage 2 fetches its own crops, and looking one up per candidate
        # made the listing of a few hundred open records outlast a proxy's time limit
        c = _record_candidates(name, rec, by_stem, fname, max(1, body.max_candidates), crops=False)
        cands = c["candidates"][:max(1, body.max_candidates)]
        ident = c["identity"]
        item = {"id": gid, "name": rec.get("name") or _rr.display_name("", ident),
                "n_candidates": len(cands), "candidates": [{"id": x["id"], "name": x.get("name"), "score": x["score"]} for x in cands]}
        if body.dry_run:
            items.append(item); continue
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        verdict, stage, model_used = None, None, None
        try:
            if not cands:
                verdict, stage, model_used = _rj.no_candidate_verdict(), "rules", "none"
            if verdict is None and body.stage1:
                state, questions = _rj.decision_request(ident, rec.get("name") or "", cands, sy)
                ans = _rj.systemone(dcfg, state, questions)
                v1 = _rj.stage1_verdict(ans, body.threshold)
                item["stage1"] = {k: v1.get(k) for k in ("verdict", "entity_id", "confidence", "reason")}
                if v1["verdict"] != "unsure":
                    verdict, stage, model_used = v1, "decision", dcfg["model"]
            if verdict is None and body.stage2:
                inputs = _rx.record_inputs(rec, by_stem, ann, label, max_fragments=2, with_images=True, with_text=False)
                rec_imgs = [it["image_b64"] for it in inputs if it.get("image_b64")]
                cand_imgs = {x["id"]: _candidate_crop_b64(x) for x in cands}
                msgs = _rj.vision_messages(rec_imgs, rec.get("name") or "", ident, cands, cand_imgs, sy)
                if vision_client is None:
                    vision_client = _make_llm_client(body.vision_model)
                resp = _llm_complete_json(vision_client, body.vision_model, msgs, 1024, _rj.VERDICT_SCHEMA, "verdict", use_cache=True)
                u = getattr(resp, "usage", None)
                tokens_in += getattr(u, "prompt_tokens", 0) or 0
                tokens_out += getattr(u, "completion_tokens", 0) or 0
                parsed = json.loads((resp.choices[0].message.content or "").strip())
                v2 = _rj.stage2_verdict(parsed, cands)
                item["stage2"] = v2
                verdict, stage, model_used = v2, "vision", body.vision_model
            if verdict is None:
                verdict, stage, model_used = (item.get("stage1") or {"verdict": "unsure", "entity_id": None, "confidence": 0, "reason": "no stage ran"}), "decision", dcfg["model"]
            ename = next((x.get("name") for x in cands if x["id"] == verdict.get("entity_id")), None)
            sug = _rj.suggestion(verdict, stage, model_used, ts, ename)
            if not _merge_shape_fields(ann / f"{head['stem']}.json", head["idx"], {"authority_suggestion": sug}):
                raise RuntimeError("could not write the head fragment")
            item["suggestion"] = sug
            counts["suggested" if sug["verdict"] != "unsure" else "unsure"] += 1
        except Exception as e:
            item["error"] = str(e)[:300]; counts["error"] += 1
        items.append(item)
    return {"authority_file": fname, "source_year": sy, "dry_run": body.dry_run, "threshold": body.threshold,
            "counts": counts, "tokens_in": tokens_in, "tokens_out": tokens_out, "items": items}


class AcceptSuggestionsRequest(BaseModel):
    record_ids:     Optional[list[int]] = None   # default: every record with a suggestion
    min_confidence: float = 0.0
    verdicts:       Optional[list[str]] = None   # default: same, successor, new (never unsure)
    dismiss:        bool = False                 # drop the suggestions instead of applying them
    dry_run:        bool = False


@app.post("/api/project/{name}/records/accept-suggestions")
def api_accept_suggestions(name: str, body: AcceptSuggestionsRequest):
    """Turn model suggestions into decisions (source human, with the
    suggestion kept under `judge` for provenance) — same / successor / new
    at or above `min_confidence` — or dismiss them. Records already resolved
    are left alone.

    A long run is the caller's loop, not one call: the dry run lists the
    records it would touch (`items`), and the screen then sends them back
    a few `record_ids` at a time — each call is short (a proxy cuts a call
    at 100 s), every answer says what was written for which record, and
    the authority file is free between calls."""
    from app import record_resolve as _rr
    cfg, label, mode, ann, fname, sy = _records_resolve_ctx(name)
    if not body.dry_run and not body.dismiss:
        _require_source_year(name, sy)
    coll, by_stem = _collect_for(name, label, mode)
    wanted = set(body.record_ids) if body.record_ids is not None else None
    allowed = set(body.verdicts or ["same", "successor", "new"]) - {"unsure"}
    items, counts = [], {"accepted": 0, "dismissed": 0, "below": 0, "skipped": 0, "error": 0}
    for gid in sorted(coll["records"]):
        rec = coll["records"][gid]
        head = rec["fragments"][0]
        if wanted is not None and gid not in wanted:
            continue
        jf = ann / f"{head['stem']}.json"
        shapes = (by_stem.get(head["stem"]) or {}).get("shapes") or []
        hs = shapes[head["idx"]] if 0 <= head["idx"] < len(shapes) else {}
        sug = hs.get("authority_suggestion")
        if not sug:
            continue
        if (hs.get("authority") or {}).get("id"):
            counts["skipped"] += 1; continue
        if body.dismiss:
            if not body.dry_run:
                with _SHAPE_MERGE_LOCK:
                    data = json.loads(jf.read_text(encoding="utf-8"))
                    data["shapes"][head["idx"]].pop("authority_suggestion", None)
                    _write_json(jf, data)
            counts["dismissed"] += 1
            items.append({"id": gid, "name": _rr.display_name(rec.get("name") or "", rec.get("identity") or _rr.identity_of(hs.get("structured"))),
                          "action": "dismissed", "verdict": sug.get("verdict")}); continue
        if sug.get("verdict") not in allowed or (sug.get("confidence") or 0) < body.min_confidence:
            counts["below"] += 1; continue
        # `suggested_*` = the entity the suggestion names (same: the entity;
        # successor: the predecessor); `entity_*` = what the record points at
        # once written (a new / successor record: the entity minted for it)
        item = {"id": gid, "name": _rr.display_name(rec.get("name") or "", rec.get("identity") or _rr.identity_of(hs.get("structured"))),
                "action": "accept", "verdict": sug["verdict"], "confidence": sug.get("confidence"),
                "entity_id": sug.get("entity_id"), "entity_name": sug.get("entity_name"),
                "suggested_id": sug.get("entity_id"), "suggested_name": sug.get("entity_name"),
                "edge_type": sug.get("edge_type")}
        if not body.dry_run:
            try:
                res = _apply_resolution(name, rec, by_stem, ann, fname, sy, gid, sug["verdict"], sug.get("entity_id"),
                                        sug.get("edge_type") or ("successor" if sug["verdict"] == "successor" else None),
                                        sug.get("reason"), "human", sug.get("confidence"))
                with _SHAPE_MERGE_LOCK:
                    data = json.loads(jf.read_text(encoding="utf-8"))
                    sh = data["shapes"][head["idx"]]
                    sh.pop("authority_suggestion", None)
                    if isinstance(sh.get("authority"), dict):
                        sh["authority"]["judge"] = {k: sug.get(k) for k in ("verdict", "confidence", "stage", "model", "reason")}
                    _write_json(jf, data)
                by_stem[head["stem"]] = json.loads(jf.read_text(encoding="utf-8"))
                item["entity_id"], item["entity_name"] = res["entity"]["id"], res["entity"].get("name")
                item["edge_type"] = (res.get("edge") or {}).get("type")
            except HTTPException as e:
                item["action"], item["error"] = "error", e.detail; counts["error"] += 1; items.append(item); continue
            except Exception as e:                  # one record's fault must not lose the others' answers
                item["action"], item["error"] = "error", str(e)[:300]; counts["error"] += 1; items.append(item); continue
        counts["accepted"] += 1; items.append(item)
    return {"dry_run": body.dry_run, "counts": counts, "items": items}


class ExtractRecordsRequest(BaseModel):
    schema_name:   str                            # <project>/schemas/<name>.json
    model:         str = "gpt-4o-mini"
    prompt:        Optional[str] = None           # default: record_extract.DEFAULT_PROMPT
    record_ids:    Optional[list[int]] = None     # default: every record (after `pattern`)
    pattern:       Optional[str] = None           # regex on the HEAD fragment's stem
    overwrite:     bool = False                   # "Replace": run again on records that already have
                                                  # this schema (off: they are left out)
    on_clash:      str = "stop"                   # a record that already holds one of the schema's
                                                  # fields from elsewhere: "stop" = the run does not
                                                  # start; "skip" = that record is left out and named
    max_fragments: int = 8                        # images per call; later fragments text-only
    with_text:     bool = True                    # attach the pages' text per fragment
    cached:        bool = True                    # reuse identical past answers
    dry_run:       bool = False                   # plan only: no LLM call, no write
    # ── a job over every project of an authority (07 P9 item 10) ──
    resolved_only: bool = False                   # only records linked to an entity (a mark on the head)
    schema_from:   Optional[str] = None           # the project the schema is taken from; a project
                                                  # that lacks it gets a copy when the run writes
    authority_job: Optional[str] = None           # tag on overnight jobs: the parts of one job over
                                                  # several projects (of one authority or picked freely)


def _schema_for_extraction(name: str, body: "ExtractRecordsRequest"):
    """(schema, state) for a record extraction in project `name`. state:
    "own" = the project's schema file; with `schema_from` (another project
    holds the schema of a job over many projects) "same" = this project has
    the identical schema, "copy" = it has none and gets a copy when the run
    writes. A different schema under the same name is refused (409): one
    job, one schema — never two meanings of a field in one job."""
    fn = _safe_schema_name(body.schema_name)
    sp = project_dir(name) / "schemas" / f"{fn}.json"

    def _load(p: Path, where: str):
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Schema {fn!r} of {where} is not valid JSON: {e}")

    src = None
    sf = (body.schema_from or "").strip()
    if sf and sf != name:
        if any(ch in sf for ch in "/\\") or sf.startswith(".") or sf == "_trash":
            raise HTTPException(status_code=400, detail="schema_from must be a project name")
        _require(sf, "view")
        srcp = PROJECTS_ROOT / sf / "schemas" / f"{fn}.json"
        if not srcp.exists():
            raise HTTPException(status_code=404, detail=f"No schema {body.schema_name!r} in project {sf!r}")
        src = _load(srcp, f"project {sf!r}")
    if sp.exists():
        local = _load(sp, f"project {name!r}")
        if src is not None and local != src:
            raise HTTPException(status_code=409, detail=(
                f'This project has a different schema named "{fn}" than project "{sf}". '
                f"Make the two the same (or give one another name) and run again."))
        return local, ("same" if src is not None else "own")
    if src is None:
        raise HTTPException(status_code=404, detail=f"Schema not found: {body.schema_name} "
                                                   f"(expected {sp})")
    return src, "copy"


def _keep_schema_copy(name: str, body: "ExtractRecordsRequest", schema: dict, state: str) -> None:
    """A project that ran with another project's schema keeps a copy, so
    the editor can check the fields there (never overwrites)."""
    if state != "copy":
        return
    sdir = project_dir(name) / "schemas"
    sdir.mkdir(parents=True, exist_ok=True)
    dst = sdir / f"{_safe_schema_name(body.schema_name)}.json"
    if not dst.exists():
        dst.write_text(json.dumps(schema, indent=2, ensure_ascii=False), encoding="utf-8")


def _records_waiting_in_jobs(ann: Path, schema_name) -> dict:
    """{(stem, idx) of a record's head: job id} for records that sit in an
    overnight job of this schema whose answers are not applied yet — asking
    them again would pay twice."""
    out = {}
    for j in _llm_jobs_load(str(ann)):
        if j.get("kind") != "records" or j.get("schema_name") != schema_name:
            continue
        if j.get("status") in ("applied", "failed", "cancelled", "expired"):
            continue
        for m in (j.get("meta") or {}).values():
            if isinstance(m, dict) and m.get("stem") is not None:
                out[(m["stem"], m.get("idx"))] = j["id"]
    return out


def _plan_record_extraction(name: str, body: "ExtractRecordsRequest"):
    """What the live run and the batch submit share: schema, pages, the
    records to send (after `record_ids` / `pattern` / existing-schema skip),
    and the records that already hold one of the schema's fields from
    elsewhere (`clashed`; under on_clash "skip" they are in `skipped` too)."""
    from app import records as _records
    from app import structured as _st
    if body.on_clash not in ("stop", "skip"):
        raise HTTPException(status_code=400, detail='on_clash must be "stop" or "skip"')
    try:
        cfg = load_config(name)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    label, mode = _records_settings(cfg)
    ann = project_dir(name) / "annotations"
    schema, schema_state = _schema_for_extraction(name, body)
    try:
        rx = re.compile(body.pattern) if body.pattern else None
    except re.error as e:
        raise HTTPException(status_code=400, detail=f"Bad pattern: {e}")
    pages = _records_pages(ann)
    by_stem = dict(pages)
    stem_order = {s: i for i, (s, _) in enumerate(pages)}
    coll = _records.collect_records(pages, label, mode, stem_order)
    wanted = set(body.record_ids) if body.record_ids is not None else None
    fields = _st.schema_fields(schema)
    waiting = _records_waiting_in_jobs(ann, body.schema_name)
    info = {"schema_state": schema_state, "n_not_linked": 0, "n_waiting": 0, "n_in_scope": 0}
    plan, skipped, clashed = [], [], []
    for gid in sorted(coll["records"]):
        r = coll["records"][gid]
        head = r["fragments"][0]
        if wanted is not None and gid not in wanted:
            continue
        if rx and not rx.search(head["stem"]):
            continue
        head_shapes = (by_stem.get(head["stem"]) or {}).get("shapes") or []
        head_shape = head_shapes[head["idx"]] if 0 <= head["idx"] < len(head_shapes) else {}
        if body.resolved_only and not (head_shape.get("authority") or {}).get("id"):
            info["n_not_linked"] += 1               # not linked to an entity: not this job's business
            continue
        info["n_in_scope"] += 1
        prev = head_shape.get("structured")
        if (head["stem"], head["idx"]) in waiting:
            info["n_waiting"] += 1
            skipped.append({"id": gid, "reason": f'waiting in overnight job {waiting[(head["stem"], head["idx"])]}'})
            continue
        if prev and not body.overwrite and _st.has_schema(prev, body.schema_name):
            skipped.append({"id": gid, "reason": "has this schema"})
            continue
        cl = _st.clashes(prev, body.schema_name, fields)
        if cl:
            clashed.append({"id": gid, "name": r["name"], "clashes": cl})
            if body.on_clash == "skip":
                skipped.append({"id": gid, "reason": _st.clash_text(cl)})
            continue
        plan.append((gid, r, head, prev))
    return label, ann, by_stem, schema, coll, plan, skipped, clashed, info


@app.post("/api/project/{name}/extract-records/submit")
def api_extract_records_submit(name: str, body: ExtractRecordsRequest):
    """The record lane of the provider's batch service (half price, usually
    minutes, at most 24 h): the same requests as the live extract-records
    call — one per record, all fragments' crops + attached text — packaged
    into a job of this project's overnight list (⚙ Batch → 🌙 LLM — overnight
    batch → jobs), applied from there onto the records' head fragments.
    Streams the same SSE progress as the cell lane."""
    from app import record_extract as _rx
    if not _llm_batch_supported(body.model):
        raise HTTPException(status_code=400,
            detail="Batch jobs need an OpenAI-hosted (or Azure) model — "
                   "TK/local models have no batch service.")
    label, ann, by_stem, schema, coll, plan, skipped, clashed, info = _plan_record_extraction(name, body)
    if clashed and body.on_clash == "stop":
        raise HTTPException(status_code=409, detail=_clash_detail(clashed))
    if not plan:
        raise HTTPException(status_code=400, detail="No records to send"
                            + (f" ({len(skipped)} left out: they have this schema already, wait in "
                               f"an overnight job, or hold one of its fields from elsewhere)" if skipped else ""))
    client = _make_llm_client(body.model)
    provider = _batch_provider(body.model)
    rf = _json_schema_response_format(schema, body.schema_name or "record", True)
    _keep_schema_copy(name, body, schema, info["schema_state"])
    job_base = {"kind": "records", "model": body.model, "mode": "records",
                "prompt": body.prompt or _rx.DEFAULT_PROMPT, "json": True,
                "schema_name": body.schema_name, "record_label": label, "project": name,
                "on_clash": body.on_clash}
    if body.authority_job:
        # a part of one job over several projects: the job screen lists the parts together
        job_base["authority_job"] = re.sub(r"[^A-Za-z0-9_.:\-]", "", body.authority_job)[:60]
        job_base["authority"] = load_config(name).get("record_authority")

    def lines():
        for gid, r, head, prev in plan:
            inputs = _rx.record_inputs(r, by_stem, ann, label, max_fragments=max(1, body.max_fragments),
                                       with_images=True, with_text=body.with_text)
            msgs = _rx.build_messages(body.prompt, inputs)
            meta = {"stem": head["stem"], "idx": head["idx"],
                    "fragments": [{"stem": f["stem"], "idx": f["idx"]} for f in r["fragments"]]}
            yield _llm_batch_line(f"rec|{gid}", body.model, msgs, 4096, 0, rf), str(gid), meta

    return _sse_from_gen(_batch_submit_stream(client, provider, str(ann), job_base, lines(), "records"))


@app.post("/api/project/{name}/extract-records")
def api_extract_records(name: str, body: ExtractRecordsRequest):
    """Record-level structured extraction (13 §1b): for every selected record
    (group_id), send ALL its fragments in reading order — crop image + the
    text the pages hold for it — in ONE schema-constrained LLM call and
    store the object on the record's head fragment as `structured` (with a
    `record` key naming the fragments). A record keeps ONE object: the
    answer is folded into what is there (app/structured.py) — fields of
    other schemas stay, fields edited by hand stay. Records already carrying
    this schema are left out unless `overwrite` ("Replace"), which replaces
    what this schema wrote before. A record that already holds one of the
    schema's fields from elsewhere is a clash: under on_clash "stop" (the
    default) nothing runs — a dry run lists them (`clashes`), a real call
    answers 409 before the first model call; under "skip" those records are
    left out and named in `skipped`. A dry run returns the plan (records,
    fragments, text yes/no) without calling the model. Meant to be called
    in chunks (`record_ids`) by the batch op, which shows progress."""
    from app import record_extract as _rx
    from app import structured as _st
    label, ann, by_stem, schema, coll, plan, skipped, clashed, info = _plan_record_extraction(name, body)
    blocked = bool(clashed) and body.on_clash == "stop"
    if blocked and not body.dry_run:
        raise HTTPException(status_code=409, detail=_clash_detail(clashed))
    if not body.dry_run and plan:
        _keep_schema_copy(name, body, schema, info["schema_state"])

    items, failures = [], []
    tokens_in = tokens_out = 0
    n_cached = 0
    client = None
    for gid, r, head, prev in plan:
        inputs = _rx.record_inputs(r, by_stem, ann, label,
                                   max_fragments=max(1, body.max_fragments),
                                   with_images=not body.dry_run, with_text=body.with_text)
        item = {"id": gid, "name": r["name"], "stem": head["stem"], "idx": head["idx"],
                "n_fragments": len(inputs),
                "n_images": sum(1 for it in inputs if it["image_b64"] or (body.dry_run and not it["truncated"])),
                "has_text": any(it["text"] for it in inputs)}
        if body.dry_run:
            items.append({**item, "ok": None}); continue
        try:
            if client is None:
                client = _make_llm_client(body.model)
            msgs = _rx.build_messages(body.prompt, inputs)
            resp = _llm_complete_json(client, body.model, msgs, 4096, schema,
                                      body.schema_name, use_cache=body.cached)
            raw = (resp.choices[0].message.content or "").strip()
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("the model returned a non-object")
            u = getattr(resp, "usage", None)
            tokens_in += getattr(u, "prompt_tokens", 0) or 0
            tokens_out += getattr(u, "completion_tokens", 0) or 0
            n_cached += 1 if getattr(resp, "cached", False) else 0
            ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            payload = _fold_structured(ann / f"{head['stem']}.json", head["idx"], parsed,
                                       body.schema_name, body.model, ts,
                                       {"record": _rx.record_note(r, gid)})
            if payload is None:
                raise RuntimeError("could not write the head fragment")
            items.append({**item, "ok": True, "data": {k: payload["data"].get(k) for k in parsed}})
        except _st.FieldClash as e:
            # the field arrived between the plan and the write
            if body.on_clash == "stop":
                raise HTTPException(status_code=409, detail=_clash_detail(
                    [{"id": gid, "clashes": e.clashes}]))
            skipped.append({"id": gid, "reason": str(e)})
            clashed.append({"id": gid, "name": r["name"], "clashes": e.clashes})
        except Exception as e:
            failures.append({"id": gid, "error": str(e)[:300]})
            items.append({**item, "ok": False, "error": str(e)[:300]})
    return {"record_label": label, "schema_name": body.schema_name, "model": body.model,
            "dry_run": body.dry_run, "n_records": len(coll["records"]),
            "n_planned": len(plan), "n_done": sum(1 for i in items if i.get("ok")),
            "n_failed": len(failures), "n_skipped": len(skipped), "skipped": skipped,
            "n_has_schema": sum(1 for s in skipped if s["reason"] == "has this schema"),
            "schema_state": info["schema_state"], "n_in_scope": info["n_in_scope"],
            "n_not_linked": info["n_not_linked"], "n_waiting": info["n_waiting"],
            "n_clash": len(clashed), "clashes": clashed, "blocked": blocked,
            "clash_text": _clash_detail(clashed, lead="") if clashed else None,
            "fields": _st.schema_fields(schema),
            "failures": failures, "tokens_in": tokens_in, "tokens_out": tokens_out,
            "n_cached": n_cached, "items": items}


# ---------------------------------------------------------------------------
# Routes — crop round trip: crops as pages + write-back (app/crops.py,
# §H8 "crops as pages" in knowledge_base/09_hierarchical_layout_compass.md)
# ---------------------------------------------------------------------------

_PROJECT_NAME_RX = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._\- ]*$")


class DeriveCropsRequest(BaseModel):
    label:          str                          # the parent label whose boxes become pages
    target:         str                          # crop project (created when missing)
    target_labels:  Optional[list[str]] = None   # label set for a NEW target (default: source labels)
    statuses:       Optional[list[str]] = None   # source pages to cut (default corrected + verified)
    pattern:        Optional[str] = None         # regex on the source stem
    margin:         float = 12.0                 # px around the box
    policy:         str = "keep"                 # keep | replace | force (stale crops)
    with_children:  bool = False                 # carry shapes inside the box as initial shapes
    layout_columns: Optional[str] = None         # k order: auto | 1 | 2 (default: source config)
    dry_run:        bool = False


@app.post("/api/project/{name}/derive-crops")
def api_derive_crops(name: str, body: DeriveCropsRequest):
    """Cut every `label` box of the selected pages of project `name` into
    image pages of the target project (`<stem>__crop<k>`, k = reading-order
    index), each with `flags.crop_source` provenance (source project, stem,
    shape index, bbox, crop rect, label, margin, source status, record id,
    continuation). Idempotent: unchanged boxes leave their crops alone
    (record fields in the provenance refreshed), moved / vanished boxes are
    reported as stale and replaced only under `policy` replace (never a crop
    page with human shapes or a non-predicted status) or force. Nothing is
    ever deleted. The target is created when missing (same type as the
    source; `target_labels` or the source's labels)."""
    from app import crops as _crops
    from app import records as _records
    from app.pipeline import create_project
    try:
        cfg = load_config(name)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    label = (body.label or "").strip()
    if label not in (cfg.get("labels") or []):
        raise HTTPException(status_code=400,
                            detail=f"label {label!r} is not a label of project '{name}' "
                                   f"(labels: {cfg.get('labels')})")
    target = (body.target or "").strip()
    if not _PROJECT_NAME_RX.match(target) or target == "_trash" or target == name:
        raise HTTPException(status_code=400, detail=f"Invalid target project name {target!r}")
    if body.policy not in _crops.POLICIES:
        raise HTTPException(status_code=400,
                            detail=f"policy must be one of {list(_crops.POLICIES)}")
    if body.pattern:
        try:
            re.compile(body.pattern)
        except re.error as e:
            raise HTTPException(status_code=400, detail=f"Bad page pattern: {e}")
    try:
        layout = (_records.normalize_layout(body.layout_columns)
                  if body.layout_columns is not None else _records.layout_columns_for(cfg))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    tdir = project_dir(target)
    created = False
    if not tdir.exists():
        if not body.dry_run:
            labels = [l for l in (body.target_labels or cfg.get("labels") or []) if l]
            try:
                create_project(target, cfg.get("type") or "A", labels)
            except (FileExistsError, ValueError) as e:
                raise HTTPException(status_code=400, detail=str(e))
        created = True
    stats = _crops.derive_crops(
        project_dir(name) / "annotations", name, tdir / "annotations", target, label,
        _write_json, statuses=body.statuses, pattern=body.pattern, margin=body.margin,
        policy=body.policy, with_children=body.with_children, layout=layout,
        dry_run=body.dry_run)
    stats["target_created"] = created
    stats["target_folder"] = str(tdir / "annotations")
    return {"ok": True, **stats}


class WriteBackRequest(BaseModel):
    statuses: Optional[list[str]] = None   # crop pages to write back (default: verified)
    pattern:  Optional[str] = None         # regex on the crop stem
    dry_run:  bool = False


@app.post("/api/project/{name}/write-back")
def api_write_back(name: str, body: WriteBackRequest = WriteBackRequest()):
    """Write the content of project `name`'s crop pages (those carrying
    `flags.crop_source`) back onto their source pages: every shape is
    translated to page coordinates (box + internal row bands) with all its
    content intact, stamped `crop_origin = {project, stem}` and given the
    provenance's record id; shapes of the same origin written earlier are
    replaced, everything else on the page (the parent box included) is left
    alone; lattice table ids are renumbered on collision. Stale provenance
    (source box moved / vanished) is skipped and reported. A source page is
    written only when its shapes actually change; `dry_run` only reports."""
    from app import crops as _crops
    try:
        load_config(name)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    if body.pattern:
        try:
            re.compile(body.pattern)
        except re.error as e:
            raise HTTPException(status_code=400, detail=f"Bad page pattern: {e}")
    stats = _crops.write_back(project_dir(name) / "annotations", name, PROJECTS_ROOT,
                              _write_json, statuses=body.statuses, pattern=body.pattern,
                              dry_run=body.dry_run)
    return {"ok": True, **stats}


# ---------------------------------------------------------------------------
# Routes — perspective correction
# ---------------------------------------------------------------------------

class PerspectiveRequest(BaseModel):
    folder: str
    stem:   str
    points: list = []  # [[x,y]×4] for manual; empty [] triggers auto-detection
    save:   bool = False
    margin: float = 0  # px: push each corner outward so exact corner clicks
                       # don't shave content off; may reach outside the image
                       # (those pixels come out black)


def _auto_detect_page_quad(img_np):
    """
    Automatically find the four corners of a document page.
    Returns a list of four [x, y] points (any order) or None.

    Strategy 1 — Canny edges → largest quad-shaped contour.
      Works well when the page has a visible border against the scanner bed.
    Strategy 2 — HoughLinesP intersections.
      Works when the page fills the frame but has prominent table/text lines.
    """
    import cv2
    import numpy as np

    H, W = img_np.shape[:2]
    gray = cv2.cvtColor(img_np, cv2.COLOR_RGB2GRAY)
    blur = cv2.GaussianBlur(gray, (5, 5), 0)

    # ── Strategy 1: largest quad contour ──────────────────────────────────────
    for lo, hi in [(30, 100), (50, 150), (10, 50)]:
        edges = cv2.Canny(blur, lo, hi)
        edges = cv2.dilate(edges, np.ones((3, 3), np.uint8))
        cnts, _ = cv2.findContours(edges, cv2.RETR_LIST,
                                   cv2.CHAIN_APPROX_SIMPLE)
        if not cnts:
            continue
        for c in sorted(cnts, key=cv2.contourArea, reverse=True)[:10]:
            if cv2.contourArea(c) < 0.15 * H * W:
                break  # sorted, so no point continuing
            peri = cv2.arcLength(c, True)
            for eps in [0.01, 0.02, 0.03, 0.05]:
                approx = cv2.approxPolyDP(c, eps * peri, True)
                if len(approx) == 4:
                    return [p[0].tolist() for p in approx]

    # ── Strategy 2: Hough line intersections ──────────────────────────────────
    edges = cv2.Canny(blur, 50, 150)
    lines = cv2.HoughLinesP(edges, 1, np.pi / 180,
                            threshold=max(50, min(W, H) // 8),
                            minLineLength=min(W, H) // 5,
                            maxLineGap=40)
    if lines is None:
        return None

    segs = lines.reshape(-1, 4).tolist()
    h_segs, v_segs = [], []
    for x1, y1, x2, y2 in segs:
        ang = np.degrees(np.arctan2(abs(y2 - y1), abs(x2 - x1) + 1e-9))
        (h_segs if ang < 20 else v_segs if ang > 70 else []).append(
            (x1, y1, x2, y2))

    if len(h_segs) < 2 or len(v_segs) < 2:
        return None

    h_segs.sort(key=lambda s: (s[1] + s[3]) / 2)
    v_segs.sort(key=lambda s: (s[0] + s[2]) / 2)

    def _avg(segs):
        return (float(np.mean([s[0] for s in segs])),
                float(np.mean([s[1] for s in segs])),
                float(np.mean([s[2] for s in segs])),
                float(np.mean([s[3] for s in segs])))

    def _isect(a, b):
        x1, y1, x2, y2 = a
        x3, y3, x4, y4 = b
        d = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
        if abs(d) < 1e-8:
            return None
        t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / d
        return [x1 + t * (x2 - x1), y1 + t * (y2 - y1)]

    n_h = max(1, len(h_segs) // 5)
    n_v = max(1, len(v_segs) // 5)
    top_l  = _avg(h_segs[:n_h])
    bot_l  = _avg(h_segs[-n_h:])
    left_l = _avg(v_segs[:n_v])
    rgt_l  = _avg(v_segs[-n_v:])

    corners = [
        _isect(top_l, left_l), _isect(top_l, rgt_l),
        _isect(bot_l, rgt_l),  _isect(bot_l, left_l),
    ]
    if any(c is None for c in corners):
        return None
    # Sanity: all corners within ±30 % of the image bounds
    m = 0.3
    if not all(-W * m <= c[0] <= W * (1 + m) and
               -H * m <= c[1] <= H * (1 + m) for c in corners):
        return None

    return corners   # [TL, TR, BR, BL]


@app.post("/api/page/perspective")
def api_perspective(body: PerspectiveRequest):
    """
    Perspective (trapezoid→rectangle) correction. The four points — in ANY
    order — become the corners of the corrected image (output = exactly the
    quad; no canvas expansion).

    points=[]   → auto-detect page corners, return preview + detected_points.
    points=[×4] → use the supplied corners (manual tokens or adjusted detect).
    save=False  → downscaled base64 JPEG preview + output dimensions.
    save=True   → overwrite the image file, remap all shape points through the
                  same homography, update JSON dimensions.
    """
    import base64, io, math
    import cv2
    import numpy as np
    from PIL import Image

    d        = _resolve_folder(body.folder)
    img_path = _find_image(d, body.stem)
    jf       = d / f"{body.stem}.json"

    if img_path is None:
        raise HTTPException(status_code=404, detail="Image not found")
    if not jf.exists():
        raise HTTPException(status_code=404, detail="JSON not found")
    if body.points and len(body.points) != 4:
        raise HTTPException(status_code=400, detail="Supply 0 or exactly 4 points")

    try:
        img = Image.open(str(img_path)).convert("RGB")
    except Exception:
        import traceback
        raise HTTPException(status_code=500, detail=traceback.format_exc())

    img_np = np.array(img)
    H_img, W_img = img_np.shape[:2]

    # ── Determine the four source corners ─────────────────────────────────────
    if not body.points:
        raw = _auto_detect_page_quad(img_np)
        if raw is None:
            raise HTTPException(
                status_code=422,
                detail="Could not automatically detect the page boundary. "
                       "Try again or mark the four corners manually.")
        detected_points = [[float(v) for v in p] for p in raw]
    else:
        detected_points = [[float(v) for v in p] for p in body.points]

    # Sort into TL, TR, BR, BL regardless of supplied order. The sum/diff
    # method is robust to mild rotation (a y-sort mis-pairs corners when two
    # corners on the same side land at nearly equal heights).
    pts = [tuple(p) for p in detected_points]
    tl = min(pts, key=lambda p: p[0] + p[1])
    br = max(pts, key=lambda p: p[0] + p[1])
    tr = max(pts, key=lambda p: p[0] - p[1])
    bl = min(pts, key=lambda p: p[0] - p[1])
    if len({tl, tr, br, bl}) != 4:
        raise HTTPException(status_code=400,
                            detail="Corner ordering failed — the four points "
                                   "do not form a usable quadrilateral")

    # Optional safety margin: push each corner radially away from the quad's
    # centroid, so clicking the exact table corners keeps a little surrounding
    # area instead of shaving the corners off.
    if body.margin and body.margin > 0:
        m  = float(body.margin)
        cx = sum(p[0] for p in (tl, tr, br, bl)) / 4.0
        cy = sum(p[1] for p in (tl, tr, br, bl)) / 4.0

        def _push(p):
            dx, dy = p[0] - cx, p[1] - cy
            dist = math.hypot(dx, dy) or 1.0
            return (p[0] + m * dx / dist, p[1] + m * dy / dist)

        tl, tr, br, bl = _push(tl), _push(tr), _push(br), _push(bl)

    w_top  = math.dist(tl, tr);  w_bot   = math.dist(bl, br)
    h_left = math.dist(tl, bl);  h_right = math.dist(tr, br)
    dst_w  = int(round(max(w_top, w_bot)))
    dst_h  = int(round(max(h_left, h_right)))

    if dst_w < 2 or dst_h < 2:
        raise HTTPException(status_code=400, detail="Degenerate quadrilateral")

    # ── Warp: the four points BECOME the image corners ─────────────────────────
    # (The old version expanded the canvas to contain the whole warped image,
    # so the result was the corrected quad floating in stretched margins —
    # never what the user asked for. The output is exactly the quad.)
    src_arr = np.float32([tl, tr, br, bl])
    dst_arr = np.float32([(0, 0), (dst_w, 0), (dst_w, dst_h), (0, dst_h)])
    H_mat   = cv2.getPerspectiveTransform(src_arr, dst_arr)
    out_w, out_h = dst_w, dst_h

    try:
        out_np = cv2.warpPerspective(img_np, H_mat, (out_w, out_h),
                                     flags=cv2.INTER_CUBIC)
        out = Image.fromarray(out_np)
    except Exception:
        import traceback
        raise HTTPException(status_code=500, detail=traceback.format_exc())

    # ── Save or preview ────────────────────────────────────────────────────────
    if body.save:
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=500,
                                detail=f"Annotation JSON corrupt: {exc}")
        fmt = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG",
               "tif": "TIFF", "tiff": "TIFF"}.get(
            img_path.suffix.lstrip(".").lower(), "JPEG")
        save_kw = {"quality": 92} if fmt == "JPEG" else {}
        out.save(str(img_path), format=fmt, **save_kw)
        # Transform existing shapes through the same homography instead of
        # clearing them (each point is mapped exactly; rectangles stay
        # axis-aligned only approximately — re-run lattice if precision
        # matters). Shapes fully outside the kept quad land off-canvas.
        moved = 0
        for sh in data.get("shapes", []):
            pts_arr = sh.get("points") or []
            if not pts_arr:
                continue
            src = np.float32(pts_arr).reshape(-1, 1, 2)
            warped = cv2.perspectiveTransform(src, H_mat).reshape(-1, 2)
            sh["points"] = [[round(float(x), 1), round(float(y), 1)]
                            for x, y in warped]
            moved += 1
        data["imageWidth"]  = out_w
        data["imageHeight"] = out_h
        _write_json(jf, data)
        return {"ok": True, "width": out_w, "height": out_h,
                "shapes_transformed": moved}
    else:
        # Preview at reduced size — the modal only needs a visual check.
        prev = out
        long_side = max(out_w, out_h)
        if long_side > 1400:
            scale = 1400 / long_side
            prev = out.resize((max(1, int(out_w * scale)),
                               max(1, int(out_h * scale))))
        buf = io.BytesIO()
        prev.save(buf, format="JPEG", quality=88)
        buf.seek(0)
        b64 = base64.b64encode(buf.read()).decode()
        return {"ok": True, "preview": b64,
                "width": out_w, "height": out_h,
                "detected_points": detected_points}


# ---------------------------------------------------------------------------
# Routes — Quality Audit
# ---------------------------------------------------------------------------

@app.get("/api/audit/random")
def api_audit_random(folder: str = Query(...), mode: str = Query("both")):
    """Return a randomly chosen shape that has OCR/LLM output but no human correction."""
    import random, base64, io
    from PIL import Image

    d = _resolve_folder(folder)
    json_files = list(d.glob("*.json"))
    if not json_files:
        raise HTTPException(status_code=404, detail="No pages found")
    random.shuffle(json_files)

    def _scan_page(jf):
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            return []
        hits = []
        for idx, shape in enumerate(data.get("shapes", [])):
            has_ocr   = bool(
                shape.get("easyocr_output", {}).get("ocr_text") or
                shape.get("tesseract_output", {}).get("ocr_text")
            )
            has_llm   = bool(shape.get("openai_output", {}).get("response"))
            has_human = bool(shape.get("human_output", {}).get("human_corrected_text"))
            if has_human:
                continue
            if mode == "ocr" and not has_ocr:
                continue
            if mode == "llm" and not has_llm:
                continue
            if mode == "both" and not (has_ocr and has_llm):
                continue
            hits.append((jf.stem, idx))
        return hits

    # Fast path: try random pages one by one; stop as soon as we have candidates
    candidates = []
    for jf in json_files:
        candidates = _scan_page(jf)
        if candidates:
            break

    if not candidates:
        raise HTTPException(status_code=404, detail="No qualifying shapes found")

    stem, idx = random.choice(candidates)
    jf   = d / f"{stem}.json"
    data = json.loads(jf.read_text(encoding="utf-8"))
    shape = data["shapes"][idx]

    ocr_text = (
        shape.get("easyocr_output", {}).get("ocr_text") or
        shape.get("tesseract_output", {}).get("ocr_text") or ""
    )
    llm_text = shape.get("openai_output", {}).get("response") or ""
    label    = shape.get("label", "")

    # Crop cell image and detect row boundaries
    image_b64 = None
    line_rows  = []          # [[top, bottom], ...] in crop-pixel space
    img_path  = _find_image(d, stem)
    if img_path is not None:
        try:
            pts = shape.get("points", [])
            if pts:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                pad  = 4
                x1   = max(0, int(min(xs)) - pad)
                y1   = max(0, int(min(ys)) - pad)
                x2   = int(max(xs)) + pad
                y2   = int(max(ys)) + pad
                img  = Image.open(str(img_path)).convert("RGB")
                crop = img.crop((x1, y1, x2, y2))
                buf  = io.BytesIO()
                crop.save(buf, format="JPEG", quality=90)
                buf.seek(0)
                image_b64 = base64.b64encode(buf.read()).decode()
                # Detect row boundaries using the shadow page (same as OCR line-by-line)
                try:
                    shadow = _get_shadow_page(folder, stem, img_path)
                    shadow_crop = shadow.crop((x1, y1, x2, y2))
                    rows = _detect_text_rows(shadow_crop, cell_height=26)
                    line_rows = [list(r) for r in rows]
                except Exception:
                    line_rows = []
        except Exception:
            image_b64 = None

    return {
        "stem":       stem,
        "idx":        idx,
        "label":      label,
        "ocr_text":   ocr_text,
        "llm_text":   llm_text,
        "image_b64":  image_b64,
        "line_rows":  line_rows,
    }


_AUDIT_STATS_DEFAULT = {
    "ocr": {"msd_sum": 0, "msd_count": 0, "cer_sum": 0, "cer_count": 0},
    "llm": {"msd_sum": 0, "msd_count": 0, "cer_sum": 0, "cer_count": 0},
}


@app.get("/api/audit/stats")
def api_audit_get_stats(folder: str = Query(...)):
    """Return accumulated audit stats for the project."""
    stats_file = _resolve_folder(folder).parent / "audit_stats.json"
    if not stats_file.exists():
        return _AUDIT_STATS_DEFAULT.copy()
    try:
        return json.loads(stats_file.read_text(encoding="utf-8"))
    except Exception:
        return _AUDIT_STATS_DEFAULT.copy()


@app.post("/api/audit/stats")
async def api_audit_update_stats(folder: str = Query(...), request: Request = None):
    """Save audit stats for the project."""
    body = await request.json()
    stats_file = _resolve_folder(folder).parent / "audit_stats.json"
    _write_json(stats_file, body)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Excel export
# ---------------------------------------------------------------------------

@app.get("/api/export/excel")
def api_export_excel(
    folder:      str  = Query(...),
    scope:       str  = Query("page"),      # "page" | "document"
    stem:        str  = Query(None),        # required when scope="page"
    dual:        bool = Query(False),       # legacy: equivalent to pattern="1,1"
    pattern:     str  = Query(""),          # 1/0 page pattern, e.g. "1,1,0,0"; empty = all pages vertically
    layer:       str  = Query("best_llm"), # "ocr"|"llm"|"human"|"best_ocr"|"best_llm"
    types:       str  = Query(""),         # comma-sep label types; empty = all
    col_headers: str  = Query(""),         # comma-sep column header labels; empty = no header row
    stems:       str  = Query(""),         # comma-sep stems to include; empty = all (document scope)
    col_filter:  str  = Query(""),         # comma-sep 1-indexed column numbers; empty = all columns
    page_from:   int  = Query(None),       # 1-indexed first page of range (inclusive); alternative to stems
    page_to:     int  = Query(None),       # 1-indexed last  page of range (inclusive)
    rows_only:   bool = Query(False),      # export only cells that have an internal row structure
    clip_col:    bool = Query(False),      # add a "Clip" meta column with each row's clip id(s)
    clips_only:  bool = Query(False),      # export only rows that carry a clip
    auth_cols:   bool = Query(True),       # insert resolved-authority name+ID columns next to each resolved column
):
    """
    Generate an .xlsx preserving spatial layout.
    Each text line inside a lattice cell becomes its own Excel row.
    When cells in the same lattice row have different line counts, the
    shorter ones are padded with blank cells coloured light-red.
    """
    try:
        import openpyxl
        from openpyxl.styles import Alignment, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:
        raise HTTPException(status_code=500,
            detail="openpyxl not installed — run: pip install openpyxl")

    import io as _io, re
    from collections import defaultdict

    d = _resolve_folder(folder)
    selected_types = {t.strip() for t in types.split(",") if t.strip()} if types else set()

    # Number of meta columns before the data: Row# always, + Clip when asked.
    # Data columns live at col_idx + 1 + META_COLS (+ group col_offset).
    META_COLS = 2 if clip_col else 1

    # ── Styles ───────────────────────────────────────────────────────────────
    from openpyxl.styles import Font
    _align      = Alignment(wrap_text=True, vertical="top", horizontal="left")
    _red_fill   = PatternFill(start_color="FFCCCC", end_color="FFCCCC", fill_type="solid")
    _blue_fill  = PatternFill(start_color="CCE5FF", end_color="CCE5FF", fill_type="solid")
    _src_fill   = PatternFill(start_color="D0D0D0", end_color="D0D0D0", fill_type="solid")
    _src_font   = Font(italic=True, bold=True, color="444444")

    def natural_key(p):
        return [int(c) if c.isdigit() else c.lower()
                for c in re.split(r'(\d+)', str(p))]

    def get_text(shape):
        human = (shape.get("human_output") or {}).get("human_corrected_text") or ""
        # structural blank → missing (empty), unless a human explicitly overrode it
        if shape.get("blank"):
            return human.strip()
        ocr   = ((shape.get("tesseract_output") or {}).get("ocr_text") or
                 (shape.get("easyocr_output")   or {}).get("ocr_text") or "")
        llm   = (shape.get("openai_output") or {}).get("response") or ""
        pdf   = shape.get("pdf_text") or ""
        if layer == "human":    return human.strip()
        if layer == "ocr":      return ocr.strip()
        if layer == "llm":      return llm.strip()
        if layer == "pdf":      return pdf.strip()
        if layer == "best_ocr": return (human or ocr or llm).strip()
        if layer == "best_pdf": return (human or llm or ocr or pdf).strip()
        return (human or llm or ocr).strip()   # best_llm (default)

    def text_to_lines(text):
        """Split text into lines, stripping trailing blank lines."""
        lines = text.split("\n")
        while lines and not lines[-1].strip():
            lines.pop()
        return lines or [""]

    def get_row_lines(shape):
        """Per-internal-row layer pick from row_struct, mirroring get_text's
        layer logic at row level.  None when the shape has no usable rows —
        the caller then falls back to the flat-text logic."""
        rows = (shape.get("row_struct") or {}).get("rows") or []
        if not rows:
            return None

        def pick(r):
            h = (r.get("human") or "").strip()
            if r.get("blank"):      # structural blank → missing (human wins)
                return h
            o = (r.get("ocr")   or "").strip()
            l = (r.get("llm")   or "").strip()
            p = (r.get("pdf")   or "").strip()
            if layer == "human":    return h
            if layer == "ocr":      return o
            if layer == "llm":      return l
            if layer == "pdf":      return p
            if layer == "best_ocr": return h or o or l
            if layer == "best_pdf": return h or l or o or p
            return h or l or o      # best_llm (default)

        lines = [pick(r) for r in rows]
        return lines if any(lines) else None

    def _spatial_cluster_rows(items, tol):
        """Group items by Y proximity. Returns row_idx on each item."""
        items.sort(key=lambda c: c["top_y"])
        row_groups: list = []
        for c in items:
            placed = False
            for grp in row_groups:
                avg_top = sum(r["top_y"] for r in grp) / len(grp)
                avg_bot = sum(r["bot_y"] for r in grp) / len(grp)
                if avg_top - tol <= c["cy"] <= avg_bot + tol:
                    grp.append(c); placed = True; break
            if not placed:
                row_groups.append([c])
        for ri, grp in enumerate(row_groups):
            for c in grp:
                c["row_idx"] = ri

    def _spatial_cluster_cols(items):
        """Assign col_idx by clustering cx values."""
        if not items:
            return
        med_w    = sorted(c["w"] for c in items)[len(items) // 2]
        thresh_x = max(3, med_w * 0.5)
        all_cx   = sorted({c["cx"] for c in items})
        col_centers: list = []
        grp = [all_cx[0]]
        for cx in all_cx[1:]:
            if cx - grp[-1] <= thresh_x:
                grp.append(cx)
            else:
                col_centers.append(sum(grp) / len(grp)); grp = [cx]
        col_centers.append(sum(grp) / len(grp))
        for c in items:
            c["col_idx"] = min(range(len(col_centers)),
                               key=lambda i: abs(col_centers[i] - c["cx"]))

    def _auth_pair(c, lines):
        """Per-line resolved (names, ids) for one cell, padded/truncated to
        len(lines); (None, None) when nothing is resolved. Internal-row
        authority wins (index-aligned with the row lines); a whole-cell
        authority goes on the first line."""
        ra = c.get("rows_auth") or []
        if c.get("row_lines") and any(ra):
            names = [((a or {}).get("name") or "") for a in ra]
            ids   = [((a or {}).get("id")   or "") for a in ra]
        elif c.get("auth"):
            names = [(c["auth"].get("name") or "")]
            ids   = [(c["auth"].get("id")   or "")]
        else:
            return None, None
        n = len(lines)
        return (names + [""] * n)[:n], (ids + [""] * n)[:n]

    def shapes_to_cells(shapes):
        """
        Return list of dicts: {row_idx, col_idx, lines[], w_px}.

        Lattice path (preferred): shapes with super_row/super_column use those
        directly (1-indexed → 0-indexed).  Text is expanded line-by-line so the
        lattice row structure is preserved in Excel.

        Spatial path (no lattice): each annotation = ONE Excel cell regardless
        of how many text lines it contains.  Row/col are assigned by spatial
        clustering of bounding-box positions.  This prevents multi-line cells
        from bleeding over adjacent annotations.
        """
        raw = []
        for sh in shapes:
            if selected_types and sh.get("label", "") not in selected_types:
                continue
            if rows_only and not ((sh.get("row_struct") or {}).get("rows")):
                continue
            row_lines = get_row_lines(sh)   # internal row structure wins
            text      = get_text(sh)
            if not text and not row_lines:
                continue
            pts = sh.get("points", [])
            if not pts:
                continue
            xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
            x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
            raw.append(dict(text=text, row_lines=row_lines,
                            cx=(x1+x2)/2, cy=(y1+y2)/2,
                            top_y=y1, bot_y=y2,
                            h=max(1, y2-y1), w=max(1, x2-x1),
                            label=sh.get("label", "?"),
                            clip=sh.get("clip"),
                            table=sh.get("table") or 0,
                            super_row=sh.get("super_row"),
                            super_col=sh.get("super_column"),
                            auth=sh.get("authority"),
                            rows_auth=[r.get("authority") for r in
                                       (sh.get("row_struct") or {}).get("rows") or []]))
        print(f"[EXCEL] shapes_to_cells: {len(shapes)} shapes in, {len(raw)} with text", flush=True)
        if not raw:
            return []

        have_coords = [c for c in raw if c["super_row"] is not None and c["super_col"] is not None]

        # ── Spatial path: no lattice on this page ────────────────────────────
        if not have_coords:
            med_h   = sorted(c["h"] for c in raw)[len(raw) // 2]
            row_tol = max(5, med_h * 0.4)
            _spatial_cluster_rows(raw, row_tol)
            _spatial_cluster_cols(raw)
            # Each shape → one cell; text kept as a single value (no line expansion)
            winner: dict = {}
            for c in raw:
                k = (c["row_idx"], c["col_idx"])
                if k not in winner or c["h"] > winner[k]["h"]:
                    winner[k] = c
            if winner:
                min_row = min(c["row_idx"] for c in winner.values())
                if min_row != 0:
                    for c in winner.values(): c["row_idx"] -= min_row
            out = []
            for c in winner.values():
                # one cell, no line expansion
                lines = [c["text"] or "\n".join(c["row_lines"] or [])]
                names, ids = _auth_pair(dict(c, row_lines=None), lines)
                out.append(dict(row_idx=c["row_idx"], col_idx=c["col_idx"],
                                lines=lines, w_px=c["w"], clip=c.get("clip"),
                                auth_names=names, auth_ids=ids))
            return out

        # ── Lattice path: use stored super_row / super_column ────────────────
        no_coords = [c for c in raw if c["super_row"] is None or c["super_col"] is None]

        for c in have_coords:
            c["row_idx"] = int(c["super_row"]) - 1
            c["col_idx"] = int(c["super_col"]) - 1

        tables = sorted({c["table"] for c in have_coords})

        if len(tables) <= 1:
            # ── single lattice: keep the grid from the lattice cells only ──
            winner = {}
            for c in have_coords:
                k = (c["row_idx"], c["col_idx"])
                if k not in winner or c["h"] > winner[k]["h"]:
                    winner[k] = c
            if winner:
                min_row = min(c["row_idx"] for c in winner.values())
                if min_row != 0:
                    for c in winner.values(): c["row_idx"] -= min_row
            cells = list(winner.values())
        else:
            # ── multiple lattices on the page: stack tables top-to-bottom ──
            def _table_top(t): return min(c["top_y"] for c in have_coords if c["table"] == t)
            cells, row_offset = [], 0
            for t in sorted(tables, key=_table_top):
                winner = {}
                for c in (x for x in have_coords if x["table"] == t):
                    k = (c["row_idx"], c["col_idx"])
                    if k not in winner or c["h"] > winner[k]["h"]:
                        winner[k] = c
                ws = list(winner.values())
                if not ws:
                    continue
                min_row = min(c["row_idx"] for c in ws)
                top = 0
                for c in ws:
                    c["row_idx"] = c["row_idx"] - min_row + row_offset
                    top = max(top, c["row_idx"])
                cells.extend(ws)
                row_offset = top + 2          # one blank row between stacked tables

        # ── Interleave non-lattice annotations (titles / headers / free text) by
        # vertical position so they aren't dropped on lattice pages. Each becomes
        # its own row at column 0, inserted between the lattice rows it sits among.
        # (Skipped when there are none → lattice-only pages are unchanged.)
        if no_coords:
            row_y = {}
            for c in cells:
                row_y.setdefault(c["row_idx"], []).append(c["top_y"])
            row_y = {r: min(v) for r, v in row_y.items()}
            for c in cells:
                c["_pos"] = float(c["row_idx"])
            for j, c in enumerate(sorted(no_coords, key=lambda x: x["top_y"])):
                c["col_idx"] = 0
                rank = sum(1 for y in row_y.values() if y <= c["top_y"])
                c["_pos"] = (rank - 0.5) + j * 1e-6      # between lattice rows, unique & y-ordered
            all_cells = cells + no_coords
            order = sorted({c["_pos"] for c in all_cells})
            remap = {p: i for i, p in enumerate(order)}
            for c in all_cells:
                c["row_idx"] = remap[c["_pos"]]
            cells = all_cells

        _n_free = sum(1 for c in cells if c["super_row"] is None or c["super_col"] is None)
        print(f"[EXCEL] shapes_to_cells returning {len(cells)} cells "
              f"({len(cells) - _n_free} lattice + {_n_free} non-lattice interleaved)", flush=True)
        out = []
        for c in cells:
            # Internal row structure is authoritative when present
            lines = c["row_lines"] if c["row_lines"] else text_to_lines(c["text"])
            names, ids = _auth_pair(c, lines)
            out.append(dict(row_idx=c["row_idx"], col_idx=c["col_idx"],
                            lines=lines, w_px=c["w"], clip=c.get("clip"),
                            # free = interleaved non-lattice annotation (title/footer/…);
                            # exempt from the column filter — it has no real column.
                            free=(c["super_row"] is None or c["super_col"] is None),
                            auth_names=names, auth_ids=ids))
        return out

    # ── Helpers for stacking / horizontal page groups ────────────────────────

    def row_rank_list(cells):
        """Ordered list of (row_idx, height) for the lattice rows that are
        actually printed (rows with no surviving cells simply don't appear)."""
        rmap: dict = defaultdict(list)
        for c in cells:
            rmap[c["row_idx"]].append(c)
        return [(ridx, max(len(c["lines"]) for c in rmap[ridx]))
                for ridx in sorted(rmap)]

    def write_cells(ws, cells, col_offset=0, base_row=1, align_pad=0, row_heights=None):
        """
        Write cells to ws starting at base_row.
        align_pad blank rows (light-blue) are prepended before content — used to
        align the lattice with a paired page in dual-page mode.
        row_heights forces minimum heights per lattice row so paired pages stay
        line-for-line aligned in dual mode.
        Within each lattice row, cells shorter than max_lines are padded with
        blank light-red cells to flag line-count mismatches.
        """
        if not cells:
            return

        # ── Alignment padding (blue) ─────────────────────────────────────
        # Data columns are now shifted +1 to make room for the meta (row#) column.
        if align_pad > 0:
            min_ci = min(c["col_idx"] for c in cells)
            max_ci = max(c["col_idx"] for c in cells)
            for pad_r in range(base_row, base_row + align_pad):
                for ci in range(min_ci, max_ci + 1):
                    ws.cell(row=pad_r,
                            column=ci + 1 + META_COLS + col_offset).fill = _blue_fill

        # ── Cell content ─────────────────────────────────────────────────
        rmap: dict = defaultdict(list)
        for c in cells:
            rmap[c["row_idx"]].append(c)

        excel_row = base_row + align_pad
        for row_idx in sorted(rmap):
            row_cells = rmap[row_idx]
            max_lines = max(len(c["lines"]) for c in row_cells)
            if row_heights:
                max_lines = max(max_lines, row_heights.get(row_idx, 0))
            # This lattice row's clip id(s): distinct clips among its cells
            row_clip = ";".join(sorted({str(c["clip"]) for c in row_cells
                                        if c.get("clip") is not None}))
            for line_i in range(max_lines):
                # Write lattice row number in meta column on every sub-row
                meta_c = ws.cell(row=excel_row + line_i, column=col_offset + 1)
                meta_c.value     = row_idx + 1   # 1-based
                meta_c.alignment = _align
                if clip_col:
                    clip_c = ws.cell(row=excel_row + line_i, column=col_offset + 2)
                    clip_c.value     = row_clip
                    clip_c.alignment = _align
                for c in row_cells:
                    col  = c["col_idx"] + 1 + META_COLS + col_offset   # after meta col(s)
                    xcel = ws.cell(row=excel_row + line_i, column=col)
                    xcel.alignment = _align
                    if line_i < len(c["lines"]):
                        xcel.value = c["lines"][line_i]
                    else:
                        xcel.value = ""
                        xcel.fill  = _red_fill
            excel_row += max_lines

        # ── Column widths based on maximum content length ────────────────
        # Meta column: fit the largest row number
        meta_letter = get_column_letter(col_offset + 1)
        max_row_num = (max(rmap.keys()) + 1) if rmap else 1
        meta_w = max(4.0, float(len(str(max_row_num)) + 1))
        if ws.column_dimensions[meta_letter].width < meta_w:
            ws.column_dimensions[meta_letter].width = meta_w
        # Data columns: max character length of any line in that column
        col_max_len: dict = defaultdict(int)
        for c in cells:
            for line in c["lines"]:
                col_max_len[c["col_idx"]] = max(col_max_len[c["col_idx"]], len(str(line)))
        for col_idx, max_len in col_max_len.items():
            width  = max(4.0, min(60.0, float(max_len + 2)))
            letter = get_column_letter(col_idx + 1 + META_COLS + col_offset)
            if ws.column_dimensions[letter].width < width:
                ws.column_dimensions[letter].width = width

    def write_source_row(ws, row, entries):
        """Write source file names in the meta columns before data rows.
        entries: list of (col_offset, name) — one per page in the group."""
        for col_offset, name in entries:
            c = ws.cell(row=row, column=col_offset + 1)
            c.value     = name
            c.fill      = _src_fill
            c.font      = _src_font
            c.alignment = _align

    def max_col_of(cells):
        return max((c["col_idx"] for c in cells), default=-1)

    # ── Column-header support ────────────────────────────────────────────────
    hdr_list = [h.strip() for h in col_headers.split(",") if h.strip()] \
               if col_headers.strip() else []
    _hdr_font = Font(bold=True)
    _hdr_fill = PatternFill(start_color="1F497D", end_color="1F497D", fill_type="solid")
    _hdr_font_white = Font(bold=True, color="FFFFFF")

    def write_header_row(ws, col_offset=0):
        """Write 'Row' (+ 'Clip') meta header + hdr_list data headers at row 1."""
        def _hdr(col, text):
            cell = ws.cell(row=1, column=col)
            cell.value     = text
            cell.font      = _hdr_font_white
            cell.fill      = _hdr_fill
            cell.alignment = _align
        _hdr(col_offset + 1, "Row")
        if clip_col:
            _hdr(col_offset + 2, "Clip")
        # User-specified data column headers (after the meta column(s)),
        # shifted around any inserted authority columns
        for i, label in enumerate(hdr_list):
            _hdr(_newcol(i) + 1 + META_COLS + col_offset, label)
        # Authority column headers (always labeled — they're synthetic)
        for a in _acols:
            src = hdr_list[a] if a < len(hdr_list) else f"col {a + 1}"
            _hdr(_newcol(a) + 2 + META_COLS + col_offset, f"{src} → name")
            _hdr(_newcol(a) + 3 + META_COLS + col_offset, f"{src} → id")

    data_start = 2   # row 1 is always the header row (meta col "Row" + optional data headers)

    # ── Column filter ────────────────────────────────────────────────────────
    # col_filter is a comma-sep list of 1-indexed column numbers from the client.
    # We parse them to a 0-indexed set, then strip and re-index after shapes_to_cells.
    # col_filter: comma-sep 1-indexed column numbers/ranges; empty = all columns.
    # Supports open-ended ranges: "4-" means col 4 to infinity; "-3" means 1-3.
    _col_filter_ranges: list | None = None   # list of (lo, hi) 0-indexed, hi=None=∞
    if col_filter.strip():
        _col_filter_ranges = []
        for part in col_filter.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                if "-" in part:
                    lo_s, _, hi_s = part.partition("-")
                    lo = (int(lo_s) - 1) if lo_s.strip() else 0
                    hi = (int(hi_s) - 1) if hi_s.strip() else None   # None = ∞
                    _col_filter_ranges.append((lo, hi))
                else:
                    v = int(part) - 1
                    _col_filter_ranges.append((v, v))
            except ValueError:
                pass

    def _col_matches(col_idx):
        return any(lo <= col_idx <= (hi if hi is not None else col_idx)
                   for lo, hi in _col_filter_ranges)

    def apply_col_filter(cells):
        """Keep only columns matching _col_filter_ranges and re-index col_idx.

        Non-lattice annotations interleaved on lattice pages (free=True) are
        kept no matter what — they sit at column 0 only because they have no
        real column, so the filter must not drop them."""
        if _col_filter_ranges is None:
            return cells
        kept = [c for c in cells if not c.get("free") and _col_matches(c["col_idx"])]
        # Re-index: sort the kept col indices, map old → new
        old_cols = sorted({c["col_idx"] for c in kept})
        remap = {old: new for new, old in enumerate(old_cols)}
        out = [{**c, "col_idx": remap[c["col_idx"]]} for c in kept]
        out.extend({**c, "col_idx": 0} for c in cells if c.get("free"))
        return out

    def apply_clips_only(cells):
        """Keep only rows that carry a clip on at least one of their cells."""
        if not clips_only:
            return cells
        rows_with_clip = {c["row_idx"] for c in cells if c.get("clip") is not None}
        return [c for c in cells if c["row_idx"] in rows_with_clip]

    # ── Authority columns: resolved name + ID inserted next to each source
    # column that carries any resolution (per internal row when present,
    # whole-cell otherwise). The set of authority-bearing columns is computed
    # GLOBALLY over all exported pages so pattern groups stay column-aligned
    # even when early pages are still unresolved. Opt out with auth_cols=false.
    _acols: list = []          # post-filter data col indices carrying authority

    def _newcol(col):
        return col + 2 * sum(1 for a in _acols if a < col)

    def compute_auth_cols(cells_lists):
        if not auth_cols:
            return
        seen = set()
        for cells in cells_lists:
            for c in cells:
                if not c.get("free") and c.get("auth_names"):
                    seen.add(c["col_idx"])
        _acols.extend(sorted(seen))

    def inject_auth_cells(cells):
        """Shift data columns to make room and add the name/ID cells."""
        if not _acols:
            return cells
        out = []
        for c in cells:
            nc = dict(c)
            if not nc.get("free"):
                nc["col_idx"] = _newcol(c["col_idx"])
            out.append(nc)
            if c.get("free") or not c.get("auth_names"):
                continue
            base = _newcol(c["col_idx"])
            out.append(dict(row_idx=c["row_idx"], col_idx=base + 1,
                            lines=c["auth_names"], w_px=1, clip=None, free=False))
            out.append(dict(row_idx=c["row_idx"], col_idx=base + 2,
                            lines=c["auth_ids"], w_px=1, clip=None, free=False))
        return out

    def load_shapes(jf):
        try:
            return json.loads(jf.read_text(encoding="utf-8")).get("shapes", [])
        except Exception:
            return []

    # ── Collect page files ────────────────────────────────────────────────────
    if scope == "page":
        if not stem:
            raise HTTPException(status_code=400, detail="stem required for scope=page")
        jfiles = [d / f"{stem}.json"]
    else:
        jfiles = sorted(d.glob("*.json"), key=lambda f: natural_key(f.stem))
        if stems.strip():
            # Client sent an explicit ordered list of stems — filter and preserve that order
            stem_list  = [s.strip() for s in stems.split(",") if s.strip()]
            stem_index = {s: i for i, s in enumerate(stem_list)}
            jfiles = sorted(
                (jf for jf in jfiles if jf.stem in stem_index),
                key=lambda jf: stem_index[jf.stem],
            )
        elif page_from is not None or page_to is not None:
            # Numeric range against the full sorted JSON list (no image required)
            lo = max(0, (page_from or 1) - 1)
            hi = (page_to or len(jfiles)) - 1
            jfiles = jfiles[lo : hi + 1]

    wb  = openpyxl.Workbook()
    wb.remove(wb.active)

    if scope == "page":
        # ── Single page: one sheet (no source row needed) ─────────────────
        print(f"[EXCEL] processing page {jfiles[0].name}", flush=True)
        ws = wb.create_sheet(title=stem[:31])
        page_cells = apply_clips_only(apply_col_filter(shapes_to_cells(load_shapes(jfiles[0]))))
        compute_auth_cols([page_cells])
        write_header_row(ws)
        write_cells(ws, inject_auth_cells(page_cells), base_row=data_start)

    else:
        # ── Whole document: 1/0 page pattern over the selected sequence ───
        # Each cycle of the pattern consumes len(pattern) pages; the 1-pages
        # of a cycle are printed side by side horizontally, the 0-pages are
        # skipped, then the next cycle continues below.  Empty pattern = "1"
        # (every page, stacked vertically).  Legacy dual=true maps to "1,1".
        bits = [1 if p.strip() == "1" else 0
                for p in pattern.split(",") if p.strip() != ""] if pattern.strip() else []
        if not bits:
            bits = [1, 1] if dual else [1]

        # Pre-compute every printed page's cells once so the authority-bearing
        # column set can be established globally BEFORE any group is written
        # (pattern groups must agree on column positions across pages).
        cells_by_jf = {}
        for k, jf in enumerate(jfiles):
            if bits[k % len(bits)] == 1:
                print(f"[EXCEL] processing {jf.name}", flush=True)
                cells_by_jf[jf] = apply_clips_only(apply_col_filter(
                    shapes_to_cells(load_shapes(jf))))
        compute_auth_cols(cells_by_jf.values())
        cells_by_jf = {jf: inject_auth_cells(c) for jf, c in cells_by_jf.items()}

        # Horizontal slot offsets must be IDENTICAL down the sheet: each
        # slot's width is the widest page EVER printed in that slot, over the
        # whole export. Per-group offsets (the old behavior) let one narrow
        # left page shift its group's right page a column west — same-slot
        # columns stopped lining up vertically and looked like lost cells.
        n_slots = sum(bits)
        slot_w  = [0] * n_slots
        i = 0
        while i < len(jfiles):
            printed = [jf for jf, b in zip(jfiles[i : i + len(bits)], bits) if b == 1]
            i += len(bits)
            for k, jf in enumerate(printed):
                slot_w[k] = max(slot_w[k],
                                max_col_of(cells_by_jf[jf]) + META_COLS + 2)

        ws      = wb.create_sheet(title="Export")
        cur_row = data_start
        headers_written = False
        i = 0
        while i < len(jfiles):
            chunk = jfiles[i : i + len(bits)]
            i += len(bits)
            printed = [jf for jf, b in zip(chunk, bits) if b == 1]
            if not printed:
                continue
            cells_list = [cells_by_jf[jf] for jf in printed]
            if not any(cells_list):
                continue

            # Column offset of each page = sum of the widths of the slots
            # before it (constant across cycles)
            offsets = [sum(slot_w[:k]) for k in range(len(printed))]

            if not headers_written:
                for o in offsets:
                    write_header_row(ws, col_offset=o)
                headers_written = True

            # Source banner BEFORE the group data
            write_source_row(ws, cur_row,
                             [(o, jf.stem) for o, jf in zip(offsets, printed)])

            # Rank-based row sync: the k-th PRINTED lattice row of every page
            # in the group starts on the same Excel row; the next rank starts
            # after the tallest k-th row (shorter rows get red-padded blanks)
            ranks   = [row_rank_list(cells) for cells in cells_list]
            n_ranks = max((len(r) for r in ranks), default=0)
            heights = [max((r[k][1] for r in ranks if k < len(r)), default=1)
                       for k in range(n_ranks)]
            hmaps   = [{ridx: heights[k] for k, (ridx, _h) in enumerate(r)}
                       for r in ranks]

            for cells, o, hmap in zip(cells_list, offsets, hmaps):
                write_cells(ws, cells, col_offset=o,
                            base_row=cur_row + 1, row_heights=hmap)

            cur_row += 1 + sum(heights)   # 1 source row + data rows

    # ── Companion sheet: resolved authority entities ──────────────────────────
    # One row per resolved unit (whole cell, or each internal row), keeping the
    # ORIGINAL text alongside the resolved name + ID so nothing is lost.
    def _row_layer_text(r):
        h = (r.get("human") or "").strip(); o = (r.get("ocr") or "").strip()
        l = (r.get("llm") or "").strip();   p = (r.get("pdf") or "").strip()
        if layer == "human":    return h
        if layer == "ocr":      return o
        if layer == "llm":      return l
        if layer == "pdf":      return p
        if layer == "best_ocr": return h or o or l
        if layer == "best_pdf": return h or l or o or p
        return h or l or o

    resolved_recs = []
    for jf in jfiles:
        for sh in load_shapes(jf):
            if selected_types and sh.get("label", "") not in selected_types:
                continue
            tbl = sh.get("table") or 0
            sr, sc = sh.get("super_row"), sh.get("super_column")
            rows = (sh.get("row_struct") or {}).get("rows") or []
            if rows:
                for r in rows:
                    a = r.get("authority")
                    if not a:
                        continue
                    resolved_recs.append((jf.stem, tbl, sr, sc, r.get("n"),
                                          _row_layer_text(r), a.get("name"), a.get("id"),
                                          a.get("type"), a.get("score"), a.get("source")))
            else:
                a = sh.get("authority")
                if not a:
                    continue
                resolved_recs.append((jf.stem, tbl, sr, sc, None,
                                      get_text(sh), a.get("name"), a.get("id"),
                                      a.get("type"), a.get("score"), a.get("source")))

    if resolved_recs:
        rs = wb.create_sheet(title="Resolved")
        hdr = ["page", "table", "row", "col", "internal_row", "original",
               "resolved_name", "resolved_id", "entity_type", "score", "source"]
        for ci, h in enumerate(hdr, 1):
            c = rs.cell(row=1, column=ci, value=h); c.font = _src_font; c.fill = _src_fill
        for ri, rec in enumerate(resolved_recs, 2):
            for ci, v in enumerate(rec, 1):
                rs.cell(row=ri, column=ci, value=v)

    # ── Companion sheet: structured (JSON) records, one row per annotation ────
    def _flatten(obj, prefix=""):
        """Flatten a nested dict to dotted keys; lists → JSON string."""
        flat = {}
        if isinstance(obj, dict):
            for k, v in obj.items():
                key = f"{prefix}{k}"
                if isinstance(v, dict):
                    flat.update(_flatten(v, key + "."))
                elif isinstance(v, list):
                    flat[key] = json.dumps(v, ensure_ascii=False)
                else:
                    flat[key] = v
        return flat

    struct_recs, struct_keys = [], []
    for jf in jfiles:
        for sh in load_shapes(jf):
            if selected_types and sh.get("label", "") not in selected_types:
                continue
            st = sh.get("structured") or {}
            rec = st.get("data") if st.get("data") is not None else st.get("llm")
            if not isinstance(rec, dict):
                continue
            flat = _flatten(rec)
            for k in flat:
                if k not in struct_keys:
                    struct_keys.append(k)
            struct_recs.append({"page": jf.stem, "table": sh.get("table") or 0,
                                "row": sh.get("super_row"), "col": sh.get("super_column"),
                                "schema": st.get("schema_name"), **flat})
    if struct_recs:
        ss = wb.create_sheet(title="Structured")
        hdr = ["page", "table", "row", "col", "schema"] + struct_keys
        for ci, h in enumerate(hdr, 1):
            c = ss.cell(row=1, column=ci, value=h); c.font = _src_font; c.fill = _src_fill
        for ri, rec in enumerate(struct_recs, 2):
            for ci, h in enumerate(hdr, 1):
                v = rec.get(h)
                ss.cell(row=ri, column=ci, value=v if (v is None or isinstance(v, (str, int, float, bool))) else str(v))

    if not wb.worksheets:
        wb.create_sheet("Empty")

    buf = _io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    fname = f"{stem}.xlsx" if (scope == "page" and stem) else "export.xlsx"
    import datetime as _dt
    headers = {
        "Content-Disposition": f'attachment; filename="{fname}"',
        "X-EconAI-Version": "taller-wins-probe",
        "X-EconAI-Time": _dt.datetime.utcnow().isoformat(),
    }
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )


# ---------------------------------------------------------------------------
# Structured export — gather per-annotation JSON records across pages, with
# "propagate forward" for title-type labels (country headers etc.).
# ---------------------------------------------------------------------------

class JsonExportRequest(BaseModel):
    stems:       List[str] = []          # ordered pages to export from
    label_modes: dict = {}               # label -> "export" | "ignore" | "propagate"
    mode:        str = "single"          # "single" (one file) | "per_annotation" (zip)


def _best_shape_text(sh: dict) -> str:
    h = ((sh.get("human_output") or {}).get("human_corrected_text") or "").strip()
    l = ((sh.get("openai_output") or {}).get("response") or "").strip()
    o = ((sh.get("tesseract_output") or {}).get("ocr_text")
         or (sh.get("easyocr_output") or {}).get("ocr_text") or "").strip()
    p = (sh.get("pdf_text") or "").strip()
    return h or l or o or p


def _shape_topleft(sh: dict):
    pts = sh.get("points") or []
    if not pts:
        return (0.0, 0.0)
    ys = [pt[1] for pt in pts]; xs = [pt[0] for pt in pts]
    return (min(ys), min(xs))


class NewsflowMdRequest(BaseModel):
    stems: List[str] = []      # ordered pages to export
    roles: dict = {}           # label -> text|title|breaker|furniture|ignore
                               # (the client's saved newsflow role mapping)


@app.post("/api/export/newsflow-md")
def api_export_newsflow_md(folder: str = Query(...), body: NewsflowMdRequest = ...):
    """Export the reconstructed newspaper flow of the selected pages as ONE
    Markdown file. Elements are taken in flow_order (stamped by the 📰 Flow
    reconstruction): titles become headings (level from the column span the
    label encodes: 3sav '#', 2sav '##', otherwise '###'), text elements become
    paragraphs (best layer: human > llm > ocr > pdf), other breakers become
    *[label]* placeholders. Pages appear in the given order behind
    '<!-- ===== page <stem> ===== -->' markers; every article change emits an
    '<!-- article <stem>:<n> -->' comment (article 0 = carryover text before
    the page's first title) so downstream mining can segment."""
    d = _resolve_folder(folder)
    roles = body.roles or {}

    def role_of(label: str) -> str:
        if label in roles:
            return roles[label]
        low = (label or "").lower()
        if "szoveg" in low or "text" in low or "cikk" in low:
            return "text"
        if low.startswith("cim") or "title" in low:
            return "title"
        return "breaker"

    def heading(label: str) -> str:
        low = (label or "").lower()
        if "3sav" in low:
            return "#"
        if "2sav" in low:
            return "##"
        return "###"

    out: list = []
    pages_done = pages_missing = articles = 0
    for stem in body.stems:
        jf = d / f"{stem}.json"
        if not jf.exists():
            continue
        try:
            shapes = json.loads(jf.read_text(encoding="utf-8")).get("shapes", [])
        except Exception:
            continue
        out.append(f"\n<!-- ===== page {stem} ===== -->\n")
        flow = [s for s in shapes if s.get("flow_order") is not None]
        if not flow:
            out.append("\n<!-- no flow reconstruction on this page -->\n")
            pages_missing += 1
            continue
        pages_done += 1
        flow.sort(key=lambda s: s["flow_order"])
        last_gid = object()
        for s in flow:
            gid = s.get("group_id") or 0
            if gid != last_gid:
                out.append(f"\n<!-- article {stem}:{gid}"
                           + (" carryover" if gid == 0 else "") + " -->\n")
                if gid != 0:
                    articles += 1
                last_gid = gid
            label = s.get("label") or ""
            role = role_of(label)
            txt = _best_shape_text(s)
            if role == "title":
                out.append(f"\n{heading(label)} {txt or '(üres cím)'}\n")
            elif role == "text":
                out.append(f"\n{txt}\n" if txt else "\n<!-- empty text element -->\n")
            elif role in ("breaker",):
                out.append(f"\n*[{label}]*" + (f" {txt}" if txt else "") + "\n")
            # furniture / ignore never carry flow_order, but be safe: skip
    from fastapi.responses import Response
    md = "".join(out).lstrip("\n")
    return Response(
        content=md.encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="newsflow_export.md"',
            "X-EconAI-Pages": str(pages_done),
            "X-EconAI-Missing": str(pages_missing),
            "X-EconAI-Articles": str(articles),
        },
    )


@app.post("/api/export/json")
def api_export_json(folder: str = Query(...), body: JsonExportRequest = ...):
    """Export structured (JSON) records across the selected pages.

    Per label, `label_modes` says: export (emit the shape's structured record if
    it has one), ignore (skip), or propagate (a non-structured title annotation
    whose text is carried into every later record under a key named after the
    label, until the next annotation of that label resets it). Records are taken
    in READING order within each page: flow_order when the page carries a
    newsflow reconstruction (columns are read column-by-column, so a propagated
    title never leaks across columns), else top→bottom by position. Pages in
    the given order; the carry persists across pages (a street section
    continuing on the next page keeps its street until the next title).
    Returns one JSON file (mode=single) or a zip of one file per record
    (mode=per_annotation)."""
    import io as _io
    d = _resolve_folder(folder)
    modes = body.label_modes or {}
    stems = [s for s in (body.stems or []) if s] or \
            [jf.stem for jf in sorted(d.glob("*.json"), key=lambda p: _page_sort_key(p.stem))]

    carry: dict = {}                 # label -> propagated value (string)
    records = []                     # list of {data, stem, idx}
    for stem in stems:
        jf = d / f"{stem}.json"
        if not jf.exists():
            continue
        try:
            shapes = json.loads(jf.read_text(encoding="utf-8")).get("shapes", [])
        except Exception:
            continue
        if any(s.get("flow_order") is not None for s in shapes):
            # newsflow page: the stamped reading order IS the truth — a raw
            # top-to-bottom sort would zig-zag between columns and assign
            # propagated titles to the wrong column's records
            order = sorted(range(len(shapes)), key=lambda i:
                           (0, shapes[i]["flow_order"])
                           if shapes[i].get("flow_order") is not None
                           else (1,) + _shape_topleft(shapes[i]))
        else:
            order = sorted(range(len(shapes)), key=lambda i: _shape_topleft(shapes[i]))
        for i in order:
            sh = shapes[i]
            mode = modes.get(sh.get("label", ""))
            if mode == "propagate":
                txt = _best_shape_text(sh)
                if txt:
                    carry[sh.get("label", "")] = txt
                else:
                    carry.pop(sh.get("label", ""), None)
            elif mode == "export":
                st = sh.get("structured") or {}
                rec = st.get("data") if st.get("data") is not None else st.get("llm")
                if rec is None:
                    continue                       # "export if exists" — none here
                merged = {**carry, **rec} if isinstance(rec, dict) else {**carry, "value": rec}
                records.append({"data": merged, "stem": stem, "idx": i})
            # else "ignore" / unset → skip

    import datetime as _dt
    if body.mode == "per_annotation":
        import zipfile
        buf = _io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for r in records:
                zf.writestr(f"{r['stem']}__{r['idx']}.json",
                            json.dumps(r["data"], ensure_ascii=False, indent=2))
        buf.seek(0)
        return StreamingResponse(buf, media_type="application/zip", headers={
            "Content-Disposition": 'attachment; filename="structured_export.zip"',
            "X-EconAI-Records": str(len(records)),
        })

    payload = json.dumps([r["data"] for r in records], ensure_ascii=False, indent=2)
    return StreamingResponse(_io.BytesIO(payload.encode("utf-8")),
        media_type="application/json", headers={
            "Content-Disposition": 'attachment; filename="structured_export.json"',
            "X-EconAI-Records": str(len(records)),
        })


# ---------------------------------------------------------------------------
# Dataset layer — declarations, builder, diagnostics
# (knowledge_base/10_dataset_layer.md). The page JSONs stay the single source
# of truth; a dataset is a VIEW assembled on demand from a human-authored
# declaration at <project>/datasets/<name>.dataset.json.
# ---------------------------------------------------------------------------

class DatasetParseConv(BaseModel):
    missing:   List[str] = ["-", "—", "·", ""]
    thousands: List[str] = [" ", "."]
    decimal:   str = ","


class DatasetScope(BaseModel):
    labels:  List[str] = []            # shape labels admitted; empty = any lattice cell
    pattern: str = "1"                 # cyclic 1/0 page pattern; k-th "1" = slot k
    pages:   Optional[str] = None      # optional 1-indexed page-range restriction
    tables:  List[int] = [0]           # lattice (table) ids on the page
    # Table type by header (2026-11-13): {column: regex}, each tested against
    # the folded, de-spaced text of that column's header cell (the cells
    # labelled `header_labels` on the table's lowest header row). When set,
    # the tables in scope on a page are those whose header matches EVERY
    # pattern — a table id is a position on the page, not a type — and
    # `tables` is ignored. A page's first table without any header cell
    # inherits the previous page's last verdict when `header_carry` is on
    # (a table continued over the page break), reported as a finding.
    header: Optional[dict] = None
    header_labels: List[str] = ["table_header"]
    header_carry: bool = True
    # A plain pattern (no regex metacharacters) also matches fuzzily: the
    # header print is OCR'd ("biétokoa" for "birtokosa"), so a partial
    # similarity of at least `header_fuzzy` (0 = exact regex only) counts.
    header_fuzzy: int = 75


class DatasetKey(BaseModel):
    slot:      int = 1
    column:    int                     # super_column, 1-indexed
    dtype:     str = "entity"
    authority: Optional[str] = None    # e.g. "places_hu"
    columns:   Optional[dict] = None   # keyed join: where the identifier column
                                       # sits on the OTHER slots ({"2": 5});
                                       # a slot not listed defaults to `column`


class DatasetRecordSpec(BaseModel):
    unit: str = "internal_row"         # "internal_row" | "lattice_row"
    # Cross-slot row matching is a property of the declaration, not the
    # engine: "positional" (default) = same (cycle, lattice_row, row_n) is the
    # same record; "keyed" = match by the key column's value (books where
    # every slot repeats the identifier column). Single-slot datasets never
    # consult it. Any join mismatch is a loud structure finding.
    join: Optional[str] = "positional"
    # Printed structure rows inside the data bands — "Összesen" totals,
    # district/county header lines — are rows but not records. A row whose
    # KEY text matches any of these regexes (tested case-insensitively
    # against the raw text AND its accent-stripped lowercase form) is
    # excluded from the records; it still occupies its position in the
    # join sequence.
    exclude_keys: List[str] = []
    # Records from lattice rows (13 §6): when the project lists this
    # declaration in `record_datasets`, every row is a record whose identity
    # object (record_resolve.IDENT_KEYS: name_hu, name_de, seat, founded, …)
    # is read from these variables: {"name_hu": "name", "seat": "seat"}.
    # lattice_row only (one cell per record and column; the key cell holds
    # the resolution mark).
    identity: Optional[dict] = None
    # Ledger fields parsed from the row without a model (app/ledger.py,
    # 13 §6b): {"event_date": {"from": "order", "parser": "date_hu"},
    # "issue_ref": {"from": "note", "parser": "issue_ref"}, …}; the record
    # bridge folds the results into the identity object.
    derive: Optional[dict] = None
    key:  DatasetKey


class DatasetVariable(BaseModel):
    name:   str
    slot:   int = 1
    column: int
    dtype:  str = "text"               # "number" | "int" | "text" | "entity"
    label:  Optional[str] = None       # printed column header, documentation only
    min:    Optional[float] = None     # hard bounds → diagnostics rung 3
    max:    Optional[float] = None
    parse:  Optional[DatasetParseConv] = None   # per-variable override
    # Phase 2 diagnostics (app/diagnostics.py)
    stats:  bool = True                # False = no distribution / trailing-1 tests
                                       # (serial numbers, codes)
    scale:  Optional[str] = None       # "log" | "raw"; default log when all ≥ 0
    esd:    bool = False               # run Generalized ESD on this variable
    # "ditto": a blank cell or a ditto mark („ » ") takes the value of the
    # record above in reading order (a court printed only when it changes)
    inherit: Optional[str] = None
    # The reading instruction for this column's cells (the LLM batch's
    # "prompts from the declarations"): the declaration's `prompt` is put
    # in front of it. Columns without one are not sent.
    prompt: Optional[str] = None


class DatasetIdentity(BaseModel):
    total: str                         # variable that must equal …
    parts: List[str]                   # … the sum of these (dash = 0)
    label: Optional[str] = None


class DatasetTotals(BaseModel):
    # key text of a printed total row ("Összesen"); matched against the raw
    # text and its accent-stripped lowercase form. Such rows must ALSO match
    # record.exclude_keys (they are not records).
    row_pattern: str
    min_match:   Optional[float] = None


class DatasetRatio(BaseModel):
    """num/den must fall in [min, max] per record. An operand is a variable
    name, or a reference into another dataset ("dataset:var") or project
    ("project/dataset:var") — resolved by joining on the entity key id, which
    is what makes tractors-vs-acreage checks across books possible. Records
    where either side is missing/unparsed/unjoined are untestable (those
    states have their own findings)."""
    num:     str
    den:     str
    min:     Optional[float] = None
    max:     Optional[float] = None
    min_den: float = 0.0               # skip tiny denominators (ratio explodes)
    label:   Optional[str] = None


class DatasetDecl(BaseModel):
    name:      str
    version:   int = 1
    scope:     DatasetScope
    record:    DatasetRecordSpec
    variables: List[DatasetVariable]
    parse:     DatasetParseConv = DatasetParseConv()
    identities:  List[DatasetIdentity] = []
    totals:      Optional[DatasetTotals] = None
    ratios:      List[DatasetRatio] = []
    diagnostics: dict = {}             # overrides of diagnostics.DEFAULTS
    # what every cell of this table is (put before each variable's prompt):
    # "A cell of the sole-trader register of the Hungarian company gazette, 1876…"
    prompt:      Optional[str] = None


def _datasets_dir(folder: str) -> Path:
    """Dataset declarations live next to annotations/ at <project>/datasets/."""
    return _resolve_folder(folder).parent / "datasets"


def _ds_pattern_bits(decl: DatasetDecl) -> List[int]:
    bits = [1 if p.strip() == "1" else 0
            for p in (decl.scope.pattern or "").split(",") if p.strip() != ""]
    return bits or [1]


def _ds_decl_problems(decl: DatasetDecl) -> List[str]:
    """Human-readable declaration errors beyond what pydantic types enforce."""
    probs = []
    from app import ledger as _ledger
    vnames_all = {v.name for v in decl.variables}
    for v in decl.variables:
        if v.inherit not in (None, "ditto"):
            probs.append(f"variable {v.name}: inherit must be 'ditto'")
    for dn, spec in (decl.record.derive or {}).items():
        if not isinstance(spec, dict) or spec.get("parser") not in _ledger.PARSERS:
            probs.append(f"record.derive {dn}: parser must be one of {sorted(_ledger.PARSERS)}")
            continue
        src = spec.get("from")
        for sv in ([src] if isinstance(src, str) else (src or [])):
            if sv not in vnames_all:
                probs.append(f"record.derive {dn}: variable {sv!r} is not declared")
    if decl.scope.header is not None:
        if not isinstance(decl.scope.header, dict) or not decl.scope.header:
            probs.append("scope.header must be a non-empty {column: pattern} object")
        else:
            for c, pat in decl.scope.header.items():
                try:
                    int(c)
                except (TypeError, ValueError):
                    probs.append(f"scope.header: column {c!r} is not a number")
                try:
                    re.compile(str(pat))
                except re.error as e:
                    probs.append(f"scope.header: column {c}: bad pattern {pat!r} ({e})")
        if not decl.scope.header_labels:
            probs.append("scope.header_labels must name the header cells' label(s)")
    if decl.record.identity:
        from app import record_resolve as _rr
        if decl.record.unit != "lattice_row":
            probs.append("record.identity needs record.unit = lattice_row (one cell per record and column)")
        vnames = {v.name for v in decl.variables}
        for ik, vn in decl.record.identity.items():
            if ik not in _rr.IDENT_KEYS:
                probs.append(f"record.identity: {ik!r} is not an identity field {list(_rr.IDENT_KEYS)}")
            if vn not in vnames:
                probs.append(f"record.identity: {ik} → variable {vn!r} is not declared")
    bits = _ds_pattern_bits(decl)
    n_slots = sum(bits)
    if n_slots == 0:
        probs.append("scope.pattern has no '1' page — nothing is ever selected")
    if decl.record.unit not in ("internal_row", "lattice_row"):
        probs.append(f"record.unit '{decl.record.unit}' is not internal_row/lattice_row")
    if decl.record.join not in (None, "positional", "keyed"):
        probs.append(f"record.join '{decl.record.join}' is not positional/keyed")
    for pat in decl.record.exclude_keys:
        try:
            re.compile(pat, re.IGNORECASE)
        except re.error as e:
            probs.append(f"record.exclude_keys '{pat}': invalid regex ({e})")
    for sl, c in (decl.record.key.columns or {}).items():
        try:
            int(sl), int(c)
        except (TypeError, ValueError):
            probs.append(f"record.key.columns: '{sl}': '{c}' is not slot: column")
    var_names = {v.name for v in decl.variables}
    for ident in decl.identities:
        for vn in [ident.total] + list(ident.parts):
            if vn not in var_names:
                probs.append(f"identity '{ident.label or ident.total}': unknown variable '{vn}'")
    if decl.totals:
        try:
            re.compile(decl.totals.row_pattern, re.IGNORECASE)
        except re.error as e:
            probs.append(f"totals.row_pattern: invalid regex ({e})")
    for rt in decl.ratios:
        lbl = rt.label or f"{rt.num} / {rt.den}"
        if rt.min is None and rt.max is None:
            probs.append(f"ratio '{lbl}': needs min and/or max")
        for spec in (rt.num, rt.den):
            if ":" not in spec and spec not in var_names:
                probs.append(f"ratio '{lbl}': unknown variable '{spec}'")
    for v in decl.variables:
        if v.scale not in (None, "log", "raw"):
            probs.append(f"variable '{v.name}': scale must be 'log' or 'raw'")
        conv = v.parse or decl.parse
        if conv.decimal and conv.decimal in (conv.thousands or []):
            probs.append(f"variable '{v.name}': '{conv.decimal}' is both the decimal "
                         f"mark and a thousands separator")
            break
    seen = set()
    for v in decl.variables:
        if v.name in seen:
            probs.append(f"variable '{v.name}' is declared twice")
        seen.add(v.name)
        if v.dtype not in ("number", "int", "text", "entity"):
            probs.append(f"variable '{v.name}': unknown dtype '{v.dtype}'")
        if n_slots and not (1 <= v.slot <= n_slots):
            probs.append(f"variable '{v.name}': slot {v.slot} outside 1..{n_slots}")
    if n_slots and not (1 <= decl.record.key.slot <= n_slots):
        probs.append(f"record.key: slot {decl.record.key.slot} outside 1..{n_slots}")
    return probs


def _ds_load_decl(folder: str, name: str) -> DatasetDecl:
    f = _datasets_dir(folder) / f"{name}.dataset.json"
    if not f.exists():
        raise HTTPException(status_code=404, detail=f"Dataset declaration not found: {f.name}")
    try:
        decl = DatasetDecl(**json.loads(f.read_text(encoding="utf-8")))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid declaration {f.name}: {e}")
    probs = _ds_decl_problems(decl)
    if probs:
        raise HTTPException(status_code=400,
                            detail=f"Declaration {f.name}: " + "; ".join(probs))
    return decl


@app.get("/api/datasets")
def api_list_datasets(folder: str = Query(...)):
    """List the project's dataset declarations with a validity summary."""
    ddir = _datasets_dir(folder)
    out = []
    if ddir.exists():
        for f in sorted(ddir.glob("*.dataset.json")):
            name = f.name[:-len(".dataset.json")]
            entry = {"name": name, "file": f.name}
            try:
                decl = DatasetDecl(**json.loads(f.read_text(encoding="utf-8")))
                probs = _ds_decl_problems(decl)
                entry.update({"variables": len(decl.variables),
                              "pattern": decl.scope.pattern,
                              "unit": decl.record.unit})
                if probs:
                    entry["error"] = "; ".join(probs)
            except Exception as e:
                entry["error"] = str(e)
            out.append(entry)
    return {"datasets": out}


@app.get("/api/datasets/catalog")
def api_datasets_catalog():
    """Every project's dataset declarations (project, name, unit, pattern,
    header patterns, variable count), so the declarations written for one
    volume can be copied to the next from the Dataset window."""
    out = []
    if PROJECTS_ROOT.exists():
        for pdir in sorted(PROJECTS_ROOT.iterdir()):
            ddir = pdir / "datasets"
            if not pdir.is_dir() or not ddir.is_dir():
                continue
            for f in sorted(ddir.glob("*.dataset.json")):
                try:
                    d = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
                sc, rc = d.get("scope") or {}, d.get("record") or {}
                out.append({"project": pdir.name, "name": f.name[:-len(".dataset.json")],
                            "unit": rc.get("unit"), "pattern": sc.get("pattern"),
                            "header": sc.get("header"), "variables": len(d.get("variables") or [])})
    return {"datasets": out}


class DatasetCopy(BaseModel):
    from_project: str
    name:         str
    as_name:      Optional[str] = None


@app.post("/api/datasets/copy")
def api_datasets_copy(folder: str = Query(...), body: DatasetCopy = ...):
    """Copy another project's declaration into this project's datasets/
    folder (its `name` field renamed when `as_name` is given; never
    overwrites: 409 when the name is taken here)."""
    if not body.from_project or any(ch in body.from_project for ch in "/\\") or body.from_project.startswith("."):
        raise HTTPException(status_code=400, detail="from_project must be a project name")
    _require(body.from_project, "view")
    safe = re.sub(r"[^A-Za-z0-9_\-]+", "", body.name or "")
    src = PROJECTS_ROOT / body.from_project / "datasets" / f"{safe}.dataset.json"
    if not safe or not src.exists():
        raise HTTPException(status_code=404, detail=f"No declaration {body.name!r} in project {body.from_project!r}")
    new_name = re.sub(r"[^A-Za-z0-9_\-]+", "_", (body.as_name or body.name).strip()) or safe
    ddir = _datasets_dir(folder)
    ddir.mkdir(parents=True, exist_ok=True)
    dst = ddir / f"{new_name}.dataset.json"
    if dst.exists():
        raise HTTPException(status_code=409, detail=f"This project already has a declaration named {new_name!r}")
    d = json.loads(src.read_text(encoding="utf-8"))
    d["name"] = new_name
    dst.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "name": new_name, "from_project": body.from_project}


@app.get("/api/datasets/prompts")
def api_datasets_prompts(folder: str = Query(...), stems: Optional[str] = Query(None), summary: bool = Query(False)):
    """The reading prompt of every lattice cell the declarations give one
    to: {"prompts": {key: text}, "cells": {stem: {idx: key}}}. A cell's
    prompt is its declaration's `prompt` (what the table is) followed by its
    variable's `prompt` (what the column is); tables are found by header,
    as the builder finds them, and a column whose variable has no prompt is
    left out. `stems` (comma-separated) restricts the pages; `summary`
    skips the pages and answers with the declarations and their variables
    only (`variables`: {decl: [{name, prompt: bool}]}, the picker's data)."""
    d = _resolve_folder(folder)
    ddir = _datasets_dir(folder)
    decls = []
    for f in (sorted(ddir.glob("*.dataset.json")) if ddir.exists() else []):
        try:
            dc = DatasetDecl(**json.loads(f.read_text(encoding="utf-8")))
        except Exception:
            continue
        if any(v.prompt for v in dc.variables):
            decls.append(dc)
    want = {x.strip() for x in stems.split(",") if x.strip()} if stems else None
    prompts: dict = {}
    for dc in decls:
        for v in dc.variables:
            if v.prompt:
                prompts[f"{dc.name}.{v.name}"] = ((dc.prompt.strip() + "\n\n") if dc.prompt else "") + v.prompt.strip()
    variables = {dc.name: [{"name": v.name, "prompt": bool(v.prompt)} for v in dc.variables] for dc in decls}
    decl_prompts = {dc.name: (dc.prompt or "") for dc in decls}
    if summary:
        return {"prompts": prompts, "declarations": [dc.name for dc in decls],
                "variables": variables, "decl_prompts": decl_prompts}
    cells: dict = {}
    carry = {dc.name: False for dc in decls}
    n = 0
    for jf in sorted(d.glob("*.json"), key=lambda p: _page_sort_key(p.stem)):
        if want is not None and jf.stem not in want:
            continue
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        if (data.get("flags") or {}).get("status") == "skip":
            continue
        page: dict = {}
        for dc in decls:
            tabs, info = _ds_tables_in_scope(data, dc, carry[dc.name])
            present = sorted(info) if info else []
            carry[dc.name] = bool(present) and present[-1] in tabs
            if not tabs:
                continue
            struct, _dups = _ds_page_struct(data, dc, tabs)
            by_col = {v.column: f"{dc.name}.{v.name}" for v in dc.variables if v.prompt}
            for tb in tabs:
                for _sr, cols in struct.get(tb, {}).get("rows", []):
                    for col, (idx, _sh) in cols.items():
                        key = by_col.get(col)
                        if key and idx not in page:
                            page[idx] = key
        if page:
            cells[jf.stem] = page
            n += len(page)
    return {"prompts": prompts, "cells": cells, "n_cells": n,
            "declarations": [dc.name for dc in decls],
            "variables": variables, "decl_prompts": decl_prompts}


@app.get("/api/datasets/coverage")
def api_datasets_coverage(folder: str = Query(...), limit: int = Query(300, ge=1, le=5000)):
    """Which declaration covers which lattice table: for every page and
    table, the declarations whose scope takes it (by header or by table
    id; `name*` = taken by header inheritance). The lists to act on are
    the tables no declaration covers and the tables two cover; each entry
    carries the table's column and row counts and its header text."""
    d = _resolve_folder(folder)
    ddir = _datasets_dir(folder)
    decls = []
    for f in (sorted(ddir.glob("*.dataset.json")) if ddir.exists() else []):
        try:
            decls.append(DatasetDecl(**json.loads(f.read_text(encoding="utf-8"))))
        except Exception:
            continue
    carry = {dc.name: False for dc in decls}
    per_decl = {dc.name: 0 for dc in decls}
    hdr_labels = sorted({l for dc in decls for l in (dc.scope.header_labels or [])}) or ["table_header"]
    unmatched, multi, n_tables, n_pages = [], [], 0, 0
    for jf in sorted(d.glob("*.json"), key=lambda p: _page_sort_key(p.stem)):
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        if (data.get("flags") or {}).get("status") == "skip":
            continue
        n_pages += 1
        shapes = data.get("shapes") or []
        present = sorted({sh.get("table") or 0 for sh in shapes if sh.get("super_row") is not None})
        if not present:
            carry = {k: False for k in carry}
            continue
        heads = _ds_table_headers(data, hdr_labels)
        cover = {tb: [] for tb in present}
        for dc in decls:
            tabs, info = _ds_tables_in_scope(data, dc, carry[dc.name])
            for tb in tabs:
                cover[tb].append(dc.name + ("*" if info.get(tb) == "inherited" else ""))
            carry[dc.name] = present[-1] in tabs
            per_decl[dc.name] += len(tabs)
        for tb in present:
            n_tables += 1
            cells = [sh for sh in shapes if sh.get("super_row") is not None and (sh.get("table") or 0) == tb]
            entry = {"stem": jf.stem, "table": tb,
                     "columns": len({sh.get("super_column") for sh in cells}),
                     "rows": len({sh.get("super_row") for sh in cells}),
                     "header": {c: t[:40] for c, t in sorted((heads.get(tb) or {}).items())},
                     "declarations": cover[tb]}
            if not cover[tb]:
                unmatched.append(entry)
            elif len(cover[tb]) > 1:
                multi.append(entry)
    return {"pages": n_pages, "tables": n_tables, "declarations": [dc.name for dc in decls],
            "per_declaration": per_decl, "n_unmatched": len(unmatched), "n_multi": len(multi),
            "unmatched": unmatched[:limit], "multi": multi[:limit]}


# ── Value parsing (Hungarian print conventions) ────────────────────────────

def _ds_parse_value(text: str, dtype: str, conv: DatasetParseConv):
    """Parse one cell/row text by dtype. → (status, value) where status is
    'missing' | 'ok' | 'error'. Thousands separators are stripped only
    between digits; the declared decimal mark becomes '.'."""
    t = (text or "").strip()
    if not t or t in conv.missing:
        return "missing", None
    if dtype in ("text", "entity"):
        return "ok", t
    s = t
    for sep in conv.thousands:
        if sep:
            s = re.sub(r"(?<=\d)" + re.escape(sep) + r"(?=\d)", "", s)
    if conv.decimal and conv.decimal != ".":
        s = s.replace(conv.decimal, ".")
    if not re.fullmatch(r"[+-]?\d+(\.\d+)?", s):
        return "error", None
    v = float(s)
    if dtype == "int":
        if v != int(v):
            return "error", None
        return "ok", int(v)
    return "ok", v


# ── Unit extraction (best layer Human > LLM > OCR > PDF) ───────────────────

def _ds_cell_layers(sh: dict) -> dict:
    return {"human": (sh.get("human_output") or {}).get("human_corrected_text") or "",
            "llm":   (sh.get("openai_output") or {}).get("response") or "",
            "ocr":   ((sh.get("tesseract_output") or {}).get("ocr_text")
                      or (sh.get("easyocr_output") or {}).get("ocr_text") or ""),
            "pdf":   sh.get("pdf_text") or ""}


def _ds_best(layers: dict):
    for k in ("human", "llm", "ocr", "pdf"):
        if (layers.get(k) or "").strip():
            return k, layers[k].strip()
    return None, ""


def _ds_cell_units(idx: int, sh: dict, flat_only: bool) -> List[dict]:
    """One unit per internal row (or one flat unit). Each carries the four
    layers, geometry for the crop, and any per-unit authority."""
    rows = (sh.get("row_struct") or {}).get("rows") or []
    if rows and not flat_only:
        return [{"idx": idx, "row_i": ri, "row_n": r.get("n") or ri + 1,
                 "y0": r.get("y0"), "y1": r.get("y1"),
                 "blank": bool(r.get("blank")),
                 "authority": r.get("authority"),
                 "layers": {"human": r.get("human") or "", "llm": r.get("llm") or "",
                            "ocr": r.get("ocr") or "", "pdf": r.get("pdf") or ""}}
                for ri, r in enumerate(rows)]
    return [{"idx": idx, "row_i": None, "row_n": None, "y0": None, "y1": None,
             "blank": bool(sh.get("blank")), "authority": sh.get("authority"),
             "layers": _ds_cell_layers(sh)}]


def _ds_col_shift(data: dict) -> dict:
    """{table: shift} so that every table's columns count from 1: detection
    numbers columns from 1, but tables split off in the editor before
    2026-11-13 count from 0 — their declaration columns would be off by one."""
    mins: dict = {}
    for sh in data.get("shapes") or []:
        if sh.get("super_row") is None or sh.get("super_column") is None:
            continue
        tb = sh.get("table") or 0
        c = int(sh["super_column"])
        mins[tb] = c if tb not in mins else min(mins[tb], c)
    return {tb: (1 - m if m < 1 else 0) for tb, m in mins.items()}


def _ds_table_headers(data: dict, header_labels) -> dict:
    """{table: {column: folded header text}} for every lattice table on the
    page that has header-labelled cells: its header row is the lowest row
    holding such a cell, and EVERY cell of that row counts (a header cell
    the annotator left labelled as a data cell is still the header).
    Letter-spaced print is collapsed; columns count from 1."""
    from app import record_resolve as _rr
    hl = set(header_labels or ["table_header"])
    shift = _ds_col_shift(data)
    hdr_rows: dict = {}
    for sh in data.get("shapes") or []:
        if sh.get("super_row") is None or sh.get("super_column") is None or sh.get("label") not in hl:
            continue
        tb = sh.get("table") or 0
        hdr_rows[tb] = min(hdr_rows.get(tb, 10**9), int(sh["super_row"]))
    out: dict = {tb: {} for tb in hdr_rows}
    for sh in data.get("shapes") or []:
        if sh.get("super_row") is None or sh.get("super_column") is None:
            continue
        tb = sh.get("table") or 0
        if tb in hdr_rows and int(sh["super_row"]) == hdr_rows[tb]:
            # every layer's reading, not only the best one: a header OCR'd as
            # "a" must not hide the PDF layer's "A czég birtokosa"
            texts = list(dict.fromkeys(t.strip() for t in _ds_cell_layers(sh).values() if t and t.strip()))
            out[tb][int(sh["super_column"]) + shift.get(tb, 0)] = \
                _auth_fold(_rr.unspace(" ".join(texts)))
    return out


_RX_META = set(".^$*+?{}[]\\|()")


def _ds_header_patterns(decl: DatasetDecl) -> dict:
    """{column: (compiled regex, plain folded text or None)} from
    scope.header. Patterns are matched case-insensitively against folded
    text, so they are written without accents ("birtokos", "jogviszony",
    "csod"); a plain pattern also matches fuzzily (scope.header_fuzzy)."""
    out = {}
    for c, pat in (decl.scope.header or {}).items():
        try:
            pat_f = _unidecode(str(pat)) if _unidecode is not None else str(pat)
            plain = pat_f.lower() if not (_RX_META & set(pat_f)) and len(pat_f) >= 5 else None
            out[int(c)] = (re.compile(pat_f, re.IGNORECASE), plain)
        except (TypeError, ValueError, re.error):
            continue                                  # reported by decl validation
    return out


def _ds_header_hit(text: str, rx, plain, fuzzy: int) -> bool:
    if rx.search(text or ""):
        return True
    if plain and fuzzy > 0 and text:
        try:
            from rapidfuzz import fuzz
            return fuzz.partial_ratio(plain, text) >= fuzzy
        except ImportError:
            return False
    return False


def _ds_tables_in_scope(data: dict, decl: DatasetDecl, carry_prev: bool = False):
    """(tables, info) — the lattice tables of a page this declaration covers:
    by header when scope.header is set (every pattern must match its
    column's header text), else scope.tables. info = {table: "matched" |
    "inherited" | "unmatched" | "no_header"} for every table present;
    `carry_prev` says whether the previous page's last table was in scope
    (a page's first table without header cells then inherits it)."""
    present = sorted({sh.get("table") or 0 for sh in data.get("shapes") or [] if sh.get("super_row") is not None})
    pats = _ds_header_patterns(decl)
    if not pats:
        want = list(decl.scope.tables or [0])
        return want, {tb: ("matched" if tb in want else "unmatched") for tb in present}
    heads = _ds_table_headers(data, decl.scope.header_labels)
    tables, info = [], {}
    for tb in present:
        h = heads.get(tb)
        if not h:
            if decl.scope.header_carry and carry_prev and tb == present[0]:
                tables.append(tb); info[tb] = "inherited"
            else:
                info[tb] = "no_header"
            continue
        ok = all(_ds_header_hit(h.get(c) or "", rx, plain, decl.scope.header_fuzzy)
                 for c, (rx, plain) in pats.items())
        if ok:
            tables.append(tb)
        info[tb] = "matched" if ok else "unmatched"
    return tables, info


def _ds_page_struct(data: dict, decl: DatasetDecl, tables=None):
    """Per table: ordered lattice rows, each a {super_column: (idx, shape)} map.
    → ({table: {"rows": [(super_row, {col: (idx, sh)})...], "cols": set}}, dups)
    where dups lists duplicate (table, row, col) cells (annotation errors).
    `tables` overrides scope.tables (the header matcher's choice for the page)."""
    labels = set(decl.scope.labels or [])
    tables = set(tables if tables is not None else (decl.scope.tables or [0]))
    shift = _ds_col_shift(data)
    grid: dict = {}
    dups = []
    for i, sh in enumerate(data.get("shapes") or []):
        sr, sc = sh.get("super_row"), sh.get("super_column")
        if sr is None or sc is None:
            continue                                   # lattice cells only
        tb = sh.get("table") or 0
        if tb not in tables:
            continue
        if labels and sh.get("label") not in labels:
            continue
        t = grid.setdefault(tb, {})
        key = (int(sr), int(sc) + shift.get(tb, 0))
        if key in t:
            dups.append({"table": tb, "super_row": int(sr), "super_col": int(sc),
                         "idx": i})
            continue                                   # keep the first cell
        t[key] = (i, sh)
    out = {}
    for tb, cells in grid.items():
        rows_map: dict = {}
        cols = set()
        for (sr, sc), v in cells.items():
            rows_map.setdefault(sr, {})[sc] = v
            cols.add(sc)
        out[tb] = {"rows": [(sr, rows_map[sr]) for sr in sorted(rows_map)],
                   "cols": cols}
    return out, dups


# ── The builder ─────────────────────────────────────────────────────────────

def _ds_build(d: Path, decl: DatasetDecl, extra_pages: Optional[str] = None,
              keep_excluded: bool = False):
    """Assemble records from the page JSONs per the declaration.

    Returns (records, findings, stats). Each record's values carry full
    provenance + the four layer texts (the diagnose report needs them);
    the build endpoint strips the layers before responding.

    keep_excluded: rows matching record.exclude_keys (printed totals, header
    lines) are returned too, in reading order, marked rec["excluded"] = True
    — the printed-totals check needs them. Callers must filter them out of
    anything that treats records as data.

    findings: flat list of {check, variable?, stem, idx?, row_i?, row_n?,
    y0?, y1?, layers?, detail} — the structure rung is emitted here, the
    parse/constraint rungs are derived from the records by the caller."""
    jfiles = sorted(d.glob("*.json"), key=lambda p: _page_sort_key(p.stem))
    bits = _ds_pattern_bits(decl)
    slot_of_pos = {}                                  # position in cycle → slot no.
    s = 0
    for pos, b in enumerate(bits):
        if b:
            s += 1
            slot_of_pos[pos] = s
    n_slots = s

    def _range_pred(spec):
        ranges = _parse_col_ranges(spec)              # same "1-10,12" syntax, 1-indexed
        if ranges is None:
            return lambda i: True
        return lambda i: any(lo <= i + 1 <= (hi if hi is not None else i + 1)
                             for lo, hi in ranges)
    in_decl_range = _range_pred(decl.scope.pages)
    in_extra_range = _range_pred(extra_pages)

    findings: List[dict] = []
    key = decl.record.key
    keyed = decl.record.join == "keyed"
    flat_only = decl.record.unit == "lattice_row"
    key_col_of = {}
    for _sl, _c in (key.columns or {}).items():
        try:
            key_col_of[int(_sl)] = int(_c)
        except (TypeError, ValueError):
            pass                                    # reported by decl validation

    def _slot_key_col(sl):
        return key_col_of.get(sl, key.column) if sl != key.slot else key.column

    declared_cols = {sl: set() for sl in range(1, n_slots + 1)}
    for v in decl.variables:
        declared_cols[v.slot].add(v.column)
        if keyed:
            declared_cols[v.slot].add(_slot_key_col(v.slot))
    declared_cols.setdefault(key.slot, set()).add(key.column)

    # ── Sweep the book: cycle → slot → page struct ──────────────────────────
    cycles: dict = {}                                 # cycle → {slot: pagemeta}
    n_pages_used = 0
    carry_prev = False                                # header inheritance across pages
    for i, jf in enumerate(jfiles):
        pos = i % len(bits)
        if pos not in slot_of_pos or not (in_decl_range(i) and in_extra_range(i)):
            continue
        slot, cycle = slot_of_pos[pos], i // len(bits)
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except Exception as e:
            findings.append({"check": "structure", "stem": jf.stem,
                             "detail": f"page JSON unreadable: {e}"})
            continue
        if ((data.get("flags") or {}).get("status")) == "skip":
            if n_slots > 1:                 # a single-slot book loses nothing on a skip page
                findings.append({"check": "structure", "stem": jf.stem,
                                 "detail": f"slot-{slot} page is marked clutter (skip) — "
                                           "the cycle loses this slot's variables"})
            continue
        page_tables, tinfo = _ds_tables_in_scope(data, decl, carry_prev)
        carry_prev = bool(tinfo) and max(tinfo) in page_tables
        for tb, st in tinfo.items():
            if st == "inherited":
                findings.append({"check": "structure", "stem": jf.stem,
                                 "detail": f"table {tb}: no header row — its type is inherited "
                                           "from the previous page's last table"})
        struct, dups = _ds_page_struct(data, decl, page_tables)
        for du in dups:
            idx = du["idx"]
            findings.append({"check": "structure", "stem": jf.stem, "idx": idx,
                             "detail": f"duplicate lattice cell at table {du['table']} "
                                       f"r{du['super_row']}c{du['super_col']}"})
        # column presence vs the declaration (per page, per table in scope)
        for tb in page_tables:
            cols = struct.get(tb, {}).get("cols", set())
            if not cols:
                findings.append({"check": "structure", "stem": jf.stem,
                                 "detail": f"declared table {tb} has no lattice cells "
                                           f"on this slot-{slot} page"})
                continue
            missing = sorted(declared_cols.get(slot, set()) - cols)
            extra = sorted(cols - declared_cols.get(slot, set()))
            if missing:
                findings.append({"check": "structure", "stem": jf.stem,
                                 "detail": f"slot {slot} table {tb}: declared column(s) "
                                           f"{missing} missing on this page"})
            if extra:
                findings.append({"check": "structure", "stem": jf.stem,
                                 "detail": f"slot {slot} table {tb}: undeclared column(s) "
                                           f"{extra} present (layout drift?)"})
        cycles.setdefault(cycle, {})[slot] = {"stem": jf.stem, "struct": struct, "tables": page_tables}
        n_pages_used += 1

    # ── Records: join per column SEQUENCE, not per lattice band ─────────────
    # Reality check (foldbirtok1935, 2026-08-24): the printed lattice bands
    # (county blocks) are segmented differently on the two pages of a pair —
    # 6 bands on the slot-1 page vs 3 on the slot-2 page — while the internal
    # rows run continuously down both. The join unit is therefore the
    # page-level sequence of internal rows per column (reading order across
    # bands); the lattice band is provenance only. A column whose sequence
    # length disagrees with the key column's is NOT joined — loud finding.
    records: List[dict] = []
    n_separators = [0]                    # flat cells skipped as separators
    n_excluded = [0]                      # rows skipped via record.exclude_keys
    exclude_res = [re.compile(p, re.IGNORECASE) for p in decl.record.exclude_keys]

    def _key_excluded(text: str) -> bool:
        t = (text or "").strip()
        if not t or not exclude_res:
            return False
        tf = (_unidecode(t) if _unidecode is not None else t).lower()
        return any(rx.search(t) or rx.search(tf) for rx in exclude_res)

    vars_by_slot: dict = {}
    for v in decl.variables:
        vars_by_slot.setdefault(v.slot, []).append(v)

    def _col_seq(pm, tb, col):
        """A column's internal-row units concatenated across the page's
        lattice bands in reading order, each unit tagged with its band.

        In internal_row mode, records ARE internal rows: a flat
        (never row-converted) cell is a separator band — county headers,
        'Összesen' totals, header carryovers — not a record, and is skipped.
        The slots of a pair carry different separator bands, so keeping them
        would misalign every positional join. A *data* column left flat still
        surfaces loudly: its sequence shortens and the length-mismatch
        finding fires (an all-flat key column raises 'key column has no
        rows'). lattice_row mode keeps flat cells — there they are the
        records."""
        seq = []
        for sr, cols in pm["struct"].get(tb, {}).get("rows", []):
            cell = cols.get(col)
            if cell is None:
                continue                    # band gap → length mismatch below
            if not flat_only and not ((cell[1].get("row_struct") or {}).get("rows")):
                n_separators[0] += 1
                continue
            for u in _ds_cell_units(cell[0], cell[1], flat_only):
                seq.append(dict(u, lattice_row=sr))
        return seq

    for cycle in sorted(cycles):
        slots = cycles[cycle]
        key_page = slots.get(key.slot)
        if key_page is None:
            some = next(iter(slots.values()))
            findings.append({"check": "structure", "stem": some["stem"],
                             "detail": f"cycle {cycle}: the key page (slot {key.slot}) "
                                       "is missing — no records from this cycle"})
            continue
        for tb in key_page.get("tables", decl.scope.tables):
            key_seq = _col_seq(key_page, tb, key.column)
            n = len(key_seq)
            if not n:
                if key_page["struct"].get(tb):
                    findings.append({"check": "structure", "stem": key_page["stem"],
                                     "detail": f"table {tb}: the key column "
                                               f"({key.column}) has no rows on this page"})
                continue

            # positional join: every needed column's sequence, validated
            # against the key sequence's length. Under a keyed join only the
            # key slot's own columns join positionally (same physical rows).
            col_seqs: dict = {}                       # (sl, column) → seq | None
            for sl, vs in vars_by_slot.items():
                if keyed and sl != key.slot:
                    continue
                pm = slots.get(sl)
                for c in {v.column for v in vs}:
                    if sl == key.slot and c == key.column:
                        col_seqs[(sl, c)] = key_seq
                        continue
                    if pm is None:
                        col_seqs[(sl, c)] = None  # slot page gone — reported
                        continue
                    seq = _col_seq(pm, tb, c)
                    if not seq:
                        col_seqs[(sl, c)] = None
                        # column absent → already reported by the presence
                        # check; present but all-flat → report here
                        if c in pm["struct"].get(tb, {}).get("cols", set()):
                            findings.append({"check": "structure", "stem": pm["stem"],
                                             "detail": f"column {c}: only flat (unconverted) "
                                                       f"cells — no internal rows to join"})
                    elif len(seq) != n:
                        col_seqs[(sl, c)] = None
                        findings.append({"check": "structure", "stem": pm["stem"],
                                         "idx": seq[0]["idx"],
                                         "detail": f"column {c}: {len(seq)} internal row(s) "
                                                   f"vs {n} in the key column — rows do "
                                                   f"not join"})
                    else:
                        col_seqs[(sl, c)] = seq

            # keyed join: index every non-key slot by the identifier column's
            # folded text. Duplicates make the join ambiguous — loud finding,
            # never a silent wrong join.
            slot_lookup: dict = {}                    # sl → fold → entry | "AMBIG"
            slot_used: dict = {}                      # sl → set of folds matched
            if keyed:
                for sl, pm in slots.items():
                    if sl == key.slot:
                        continue
                    kcol = _slot_key_col(sl)
                    id_seq = _col_seq(pm, tb, kcol)
                    if not id_seq:
                        findings.append({"check": "structure", "stem": pm["stem"],
                                         "detail": f"keyed join: the identifier column "
                                                   f"({kcol}) has no rows on this slot-{sl} page"})
                        slot_lookup[sl] = {}
                        slot_used[sl] = set()
                        continue
                    m = len(id_seq)
                    cols_here = {v.column for v in vars_by_slot.get(sl, [])}
                    col_here_seqs = {}
                    for c in cols_here:
                        seq = _col_seq(pm, tb, c)
                        if seq and len(seq) == m:
                            col_here_seqs[c] = seq
                        elif not seq and c in pm["struct"].get(tb, {}).get("cols", set()):
                            findings.append({"check": "structure", "stem": pm["stem"],
                                             "detail": f"column {c}: only flat (unconverted) "
                                                       f"cells — no internal rows to join"})
                        elif seq:
                            findings.append({"check": "structure", "stem": pm["stem"],
                                             "idx": seq[0]["idx"],
                                             "detail": f"column {c}: {len(seq)} internal row(s) "
                                                       f"vs {m} in the identifier column — rows "
                                                       f"do not join"})
                    idx_map: dict = {}
                    for u_j, ku2 in enumerate(id_seq):
                        _kl, kt2 = _ds_best(ku2["layers"])
                        f2 = _auth_fold(kt2) if kt2.strip() else ""
                        if (not f2 or ku2["blank"] or kt2 in decl.parse.missing
                                or _key_excluded(kt2)):
                            continue
                        if f2 in idx_map:
                            idx_map[f2] = "AMBIG"
                            findings.append({"check": "structure", "stem": pm["stem"],
                                             "idx": ku2["idx"], "row_i": ku2["row_i"],
                                             "row_n": ku2["row_n"],
                                             "detail": f"key '{kt2}' appears more than once on "
                                                       f"this slot-{sl} page — keyed join is ambiguous"})
                            continue
                        idx_map[f2] = {"cols": {c: seq[u_j] for c, seq in col_here_seqs.items()},
                                       "text": kt2, "stem": pm["stem"], "idx": ku2["idx"],
                                       "row_i": ku2["row_i"], "row_n": ku2["row_n"],
                                       "y0": ku2["y0"], "y1": ku2["y1"],
                                       "layers": ku2["layers"]}
                    slot_lookup[sl] = idx_map
                    slot_used[sl] = set()
            nokey_reported = set()                    # (sl, fold) reported once

            for u_i, ku in enumerate(key_seq):
                layer, ktext = _ds_best(ku["layers"])
                is_excluded = _key_excluded(ktext)
                if is_excluded:
                    n_excluded[0] += 1    # printed total/header row — not a record
                    if not keep_excluded:
                        continue
                rec = {"cycle": cycle, "table": tb,
                       "lattice_row": ku.get("lattice_row"), "unit_i": u_i,
                       "key": {"text": ktext, "layer": layer,
                               "blank": ku["blank"],
                               "id": (ku.get("authority") or {}).get("id"),
                               "name": (ku.get("authority") or {}).get("name"),
                               "stem": key_page["stem"], "idx": ku["idx"],
                               "row_i": ku["row_i"], "row_n": ku["row_n"],
                               "y0": ku["y0"], "y1": ku["y1"],
                               "layers": ku["layers"]},
                       "values": {}}
                if is_excluded:
                    rec["excluded"] = True
                kfold = _auth_fold(ktext) if ktext.strip() else ""
                for sl, vs in vars_by_slot.items():
                    pm = slots.get(sl)
                    keyed_entry = None                # keyed join: this slot's row
                    if keyed and sl != key.slot:
                        keyed_entry = slot_lookup.get(sl, {}).get(kfold) if kfold else None
                        if keyed_entry is not None:
                            slot_used.get(sl, set()).add(kfold)
                        elif (pm is not None and kfold
                              and (sl, kfold) not in nokey_reported):
                            nokey_reported.add((sl, kfold))
                            findings.append({"check": "structure", "stem": pm["stem"],
                                             "detail": f"keyed join: no row with key "
                                                       f"'{ktext}' on the slot-{sl} page"})
                    for var in vs:
                        val = {"status": "missing", "value": None, "text": "",
                               "layer": None, "stem": pm["stem"] if pm else None,
                               "idx": None, "row_i": None, "row_n": None,
                               "y0": None, "y1": None, "layers": None}
                        rec["values"][var.name] = val
                        u = None
                        if keyed and sl != key.slot:
                            if keyed_entry is None or keyed_entry == "AMBIG":
                                val["status"] = "absent"   # reported above
                                continue
                            u = keyed_entry["cols"].get(var.column)
                            if u is None:
                                val["status"] = "absent"   # column missing / misjoin
                                continue
                        else:
                            seq = col_seqs.get((sl, var.column))
                            if seq is None:
                                val["status"] = "absent"   # reported above
                                continue
                            u = seq[u_i]
                        layer2, text2 = _ds_best(u["layers"])
                        conv = var.parse or decl.parse
                        status, parsed = ("missing", None) if u["blank"] \
                            else _ds_parse_value(text2, var.dtype, conv)
                        val.update({"status": status, "value": parsed,
                                    "text": text2, "layer": layer2,
                                    "idx": u["idx"], "row_i": u["row_i"],
                                    "row_n": u["row_n"], "y0": u["y0"],
                                    "y1": u["y1"], "layers": u["layers"],
                                    "authority": u.get("authority")})
                records.append(rec)
            # keyed join: slot rows whose key matches NO key-page record
            for sl, idx_map in slot_lookup.items():
                for f2, entry in idx_map.items():
                    if entry == "AMBIG" or f2 in slot_used.get(sl, set()):
                        continue
                    findings.append({"check": "structure", "stem": entry["stem"],
                                     "idx": entry["idx"], "row_i": entry["row_i"],
                                     "row_n": entry["row_n"],
                                     "detail": f"keyed join: slot-{sl} row '{entry['text']}' "
                                               f"matches no row on the key page"})

    # inherit: "ditto" — a blank or ditto-mark cell takes the value above, in
    # reading order; crossing a table or page is reported (once per table)
    for var in decl.variables:
        if var.inherit != "ditto":
            continue
        carry, origin = None, None
        for rec in records:
            if rec.get("excluded"):
                continue
            val = rec["values"].get(var.name)
            if val is None:
                continue
            t = (val.get("text") or "").strip()
            here = (rec["key"]["stem"], rec.get("table"))
            # blank, a ditto mark, or print with no word in it ("3>", "í", a
            # footnote digit beside the mark): the value above continues
            if not t or _auth_is_ditto(t) or not re.search(r"[A-Za-zÀ-ž]{3}", t):
                if carry is None:
                    continue
                val.update({"text": carry, "value": carry, "status": "ok", "inherited": True})
                if origin != here:
                    findings.append({"check": "structure", "stem": rec["key"]["stem"], "idx": val.get("idx"),
                                     "detail": f"{var.name}: a ditto / blank at the top of a table inherits "
                                               f"'{carry}' from the previous table or page"})
                    origin = here
            else:
                carry, origin = t, here
    if decl.record.derive:
        from app import ledger as _ledger
        spec_all = decl.record.derive
        for rec in records:
            if rec.get("excluded"):
                continue
            best = {k: (v.get("text") or "") for k, v in rec["values"].items()}
            derived = _ledger.derive(best, spec_all)
            # a field the best layer does not yield is tried on the other
            # layers of its source cells (OCR reads names best, the PDF layer
            # reads a folio "32/2" that OCR turned into "ÉLRE"): layer order
            for dk, dv in list(derived.items()):
                if dv is not None:
                    continue
                spec = spec_all.get(dk) or {}
                src = spec.get("from")
                srcs = [src] if isinstance(src, str) else list(src or [])
                for layer in ("human", "llm", "ocr", "pdf"):
                    alt, changed = dict(best), False
                    for sv in srcs:
                        lt = (((rec["values"].get(sv) or {}).get("layers") or {}).get(layer) or "").strip()
                        if lt and lt != (best.get(sv) or "").strip():
                            alt[sv] = lt; changed = True
                    if not changed:
                        continue
                    got = _ledger.derive(alt, {dk: spec}).get(dk)
                    if got is not None:
                        derived[dk] = got
                        break
            rec["derived"] = derived

    stats = {"pages": n_pages_used, "cycles": len(cycles),
             "records": sum(1 for r in records if not r.get("excluded")),
             "slots": n_slots, "separator_cells": n_separators[0],
             "excluded_records": n_excluded[0]}
    return records, findings, stats


def _ds_prov(v: dict) -> dict:
    return {k: v.get(k) for k in ("stem", "idx", "row_i", "row_n", "layer")}


@app.get("/api/dataset/{name}/build")
def api_dataset_build(name: str, folder: str = Query(...),
                      offset: int = Query(0, ge=0),
                      limit: int = Query(1000, ge=1, le=100000)):
    """Assemble the declared dataset from the page JSONs (a view — nothing is
    written). Values carry provenance; layer texts are stripped for size."""
    d = _resolve_folder(folder)
    decl = _ds_load_decl(folder, name)
    records, findings, stats = _ds_build(d, decl)
    out = []
    for rec in records[offset:offset + limit]:
        r = {"cycle": rec["cycle"], "table": rec["table"],
             "lattice_row": rec["lattice_row"], "unit_i": rec["unit_i"],
             "key": {k: rec["key"].get(k) for k in
                     ("text", "id", "name", "layer", "stem", "idx", "row_i", "row_n")},
             "values": {vn: {"value": v["value"], "text": v["text"],
                             "status": v["status"], **_ds_prov(v)}
                        for vn, v in rec["values"].items()}}
        out.append(r)
    return {"dataset": name, "pages": stats["pages"], "cycles": stats["cycles"],
            "slots": stats["slots"], "n_records": stats["records"],
            "separator_cells": stats["separator_cells"],
            "excluded_records": stats["excluded_records"],
            "offset": offset, "returned": len(out),
            "structure_findings": len(findings), "records": out}


class DatasetDiagnoseBody(BaseModel):
    pages:          Optional[str] = None   # extra 1-indexed page-range restriction
    phase2:         bool = True            # totals / identities / statistics
    record_history: bool = True            # update the adjudication history
                                           # (ignored for page-restricted runs)


_DS_MAX_ITEMS = 6000                   # payload cap, like the duplicate report

# report order: exact errors first, then statistics, then bookkeeping
_DS_CHECK_ORDER = {"structure": 0, "parse": 1, "range": 2, "identity": 3,
                   "totals": 4, "ratio": 5, "trailing1_cell": 6, "outlier": 7,
                   "digits": 8, "trailing1": 9, "unresolved": 10, "key": 11,
                   "duplicate_key": 12, "totals_unanchored": 13}
# checks a reviewer may mark "confirmed genuine" (statistical / arithmetic
# flags — a parse error or a structure mismatch is never "genuine")
_DS_CONFIRMABLE = {"outlier", "digits", "trailing1", "trailing1_cell",
                   "identity", "totals", "totals_unanchored", "range", "ratio"}


def _ds_side_path(folder: str, name: str, kind: str) -> Path:
    """Per-dataset side files next to the declaration:
    <name>.confirmed.json (genuine-value confirmations) and
    <name>.diag_history.json (adjudication across runs)."""
    return _datasets_dir(folder) / f"{name}.{kind}.json"


def _ds_side_load(folder: str, name: str, kind: str) -> dict:
    p = _ds_side_path(folder, name, kind)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _ds_side_save(folder: str, name: str, kind: str, data: dict):
    p = _ds_side_path(folder, name, kind)
    p.parent.mkdir(parents=True, exist_ok=True)
    _write_json(p, data)


def _ds_ratio_lookup(d: Path):
    """Operand resolver for diagnostics.check_ratios. A plain variable name
    reads the record itself; "dataset:var" / "project/dataset:var" builds
    that dataset once (full scope — its pages don't correspond to this run's
    page range) and joins on the resolved entity key id. → (value-dict |
    None, anchor_is_local): a cross-PROJECT operand's cell can't be cropped
    or jumped to from here, so the finding anchors at the local side."""
    cache: dict = {}

    def lookup(rec, spec):
        left, sep, var = spec.rpartition(":")
        if not sep:
            return (rec["values"] or {}).get(spec), True
        proj, _slash, dsname = left.rpartition("/")
        ck = (proj or None, dsname)
        if ck not in cache:
            base = d if not proj else d.parent.parent / proj / "annotations"
            if not base.exists():
                raise HTTPException(status_code=400,
                                    detail=f"ratio '{spec}': annotations folder for "
                                           f"project '{proj}' not found ({base})")
            decl2 = _ds_load_decl(str(base), dsname)
            rows2, _f2, _s2 = _ds_build(base, decl2)
            idx = {}
            for r2 in rows2:
                kid = r2["key"].get("id")
                if kid and kid not in idx:    # dups are that dataset's findings
                    idx[kid] = r2
            cache[ck] = (idx, {v.name for v in decl2.variables})
        idx, names2 = cache[ck]
        if var not in names2:
            raise HTTPException(status_code=400,
                                detail=f"ratio '{spec}': dataset '{dsname}' has no "
                                       f"variable '{var}'")
        kid = rec["key"].get("id")
        other = idx.get(kid) if kid else None
        if other is None:
            return None, not proj
        return other["values"].get(var), not proj

    return lookup


def _ds_run_diagnostics(folder: str, name: str, pages: Optional[str] = None,
                        phase2: bool = True, record_history: bool = True) -> dict:
    """The whole check ladder (Phase 1 + Phase 2) for one dataset.
    Returns the report payload: groups (report chassis items), counts, the
    per-variable quality stats, the trailing-1 heat map, identity/total
    stats, the adjudication table and the run history."""
    from app import diagnostics as dg
    d = _resolve_folder(folder)
    decl = _ds_load_decl(folder, name)
    rows, findings, stats = _ds_build(d, decl, extra_pages=pages, keep_excluded=True)
    records = [r for r in rows if not r.get("excluded")]
    for r in rows:                     # accent-folded key for pattern tests
        t = r["key"].get("text") or ""
        r["key"]["fold"] = (_unidecode(t) if _unidecode is not None else t).lower()
    key = decl.record.key
    P = dg.params(decl.diagnostics)

    raw: List[dict] = []               # uniform finding dicts (see diagnostics.py)

    # 1 — structure (from the builder)
    for f in findings:
        raw.append({"check": "structure", "variable": f.get("variable"),
                    "severity": "error",
                    "ref": {"stem": f["stem"], "idx": f.get("idx"),
                            "row_i": f.get("row_i"), "row_n": f.get("row_n")},
                    "detail": f["detail"],
                    "group_title": "Pages / cells that disagree with the declaration"})

    # 2 & 3 — per-value checks over the assembled records
    key_has_var = any(v.slot == key.slot and v.column == key.column
                      and v.dtype == "entity" for v in decl.variables)

    def _num(x):
        return int(x) if isinstance(x, float) and x == int(x) else x

    key_seen: dict = {}
    for rec in records:
        k = rec["key"]
        ktext = (k.get("text") or "").strip()
        conv = decl.parse
        if not ktext and not k.get("blank"):
            raw.append({"check": "key", "severity": "error", "ref": k,
                        "detail": "key text is empty",
                        "group_title": "Records with an empty key cell"})
        elif ktext and ktext not in conv.missing:
            ident = k.get("id") or ("~" + _auth_fold(ktext))
            key_seen.setdefault(ident, []).append(rec)
            if key.dtype == "entity" and not k.get("id") and not key_has_var:
                raw.append({"check": "unresolved", "severity": "mild", "ref": k,
                            "detail": f"'{ktext}' unresolved",
                            "group_title": "Key cells with no resolved entity"})
        for var in decl.variables:
            v = rec["values"][var.name]
            if v["status"] == "error":
                raw.append({"check": "parse", "variable": var.name, "severity": "error",
                            "ref": v, "detail": f"'{v['text']}' is not a {var.dtype}",
                            "group_title": f"{var.name}: values that fail dtype {var.dtype}"})
            elif v["status"] == "ok":
                if var.dtype in ("number", "int"):
                    if var.min is not None and v["value"] < var.min:
                        raw.append({"check": "range", "variable": var.name,
                                    "severity": "error", "ref": v,
                                    "detail": f"{_num(v['value'])} < {_num(var.min)}",
                                    "group_title": f"{var.name}: below min {_num(var.min)}"})
                    elif var.max is not None and v["value"] > var.max:
                        raw.append({"check": "range", "variable": var.name,
                                    "severity": "error", "ref": v,
                                    "detail": f"{_num(v['value'])} > {_num(var.max)}",
                                    "group_title": f"{var.name}: above max {_num(var.max)}"})
                elif var.dtype == "entity" and not (v.get("authority") or {}).get("id"):
                    raw.append({"check": "unresolved", "variable": var.name,
                                "severity": "mild", "ref": v,
                                "detail": f"'{v['text']}' unresolved",
                                "group_title": f"{var.name}: cells with no resolved entity"})
    for ident, recs in key_seen.items():
        if len(recs) > 1:
            for rec in recs:
                raw.append({"check": "duplicate_key", "severity": "mild",
                            "ref": rec["key"],
                            "detail": f"'{rec['key'].get('name') or rec['key'].get('text')}' "
                                      f"× {len(recs)}",
                            "group_title": "The same key appears in more than one record"})

    # Phase 2 — arithmetic + statistics
    quality: dict = {"params": P}
    if phase2:
        f_id, id_stats = dg.check_identities(records, [i.model_dump() for i in decl.identities], P)
        raw += f_id
        f_tot, tot_stats = dg.check_totals(
            rows, decl.totals.model_dump() if decl.totals else None, decl.variables, P)
        raw += f_tot
        f_rat, rat_stats = dg.check_ratios(
            records, [r.model_dump() for r in decl.ratios],
            _ds_ratio_lookup(d), P)
        raw += f_rat
        quality["ratios"] = rat_stats
        f_dist, var_stats = dg.check_distributions(records, decl.variables, P)
        raw += f_dist
        f_t1, heat = dg.check_trailing_one(records, decl.variables, var_stats, P)
        raw += f_t1
        quality.update({"identities": id_stats, "totals": tot_stats,
                        "variables": var_stats, "trailing_heat": heat})

    # confirmations ("genuine") + adjudication history
    confirmed = _ds_side_load(folder, name, "confirmed")
    confirmable = [f for f in raw if f["check"] in _DS_CONFIRMABLE]
    others = [f for f in raw if f["check"] not in _DS_CONFIRMABLE]
    open_c, conf = dg.apply_confirmations(confirmable, confirmed)
    open_all = others + open_c
    counts: dict = {}
    for f in open_all:
        counts[f["check"]] = counts.get(f["check"], 0) + 1
    history = _ds_side_load(folder, name, "diag_history")
    full_run = not pages
    if record_history and full_run:
        ts = time.strftime("%Y-%m-%dT%H:%M:%S")
        history = dg.update_history(history, open_all, conf, ts,
                                    {"records": len(records), "open": len(open_all),
                                     "confirmed": len(conf), "counts": counts,
                                     "phase2": phase2})
        _ds_side_save(folder, name, "diag_history", history)
    quality["adjudication"] = dg.adjudication(history, open_all, conf)
    quality["runs"] = (history.get("runs") or [])[-20:]
    quality["confirmed_n"] = len(conf)

    # → report chassis items, grouped check → variable
    def to_item(f):
        r = f.get("ref") or {}
        L = r.get("layers") or {}
        it = {"stem": r.get("stem"), "idx": r.get("idx"), "row_i": r.get("row_i"),
              "row_n": r.get("row_n"), "y0": r.get("y0"), "y1": r.get("y1"),
              "pdf": (L.get("pdf") or "")[:300], "ocr": (L.get("ocr") or "")[:300],
              "llm": (L.get("llm") or "")[:300], "human": L.get("human") or "",
              "detail": f.get("detail"), "check": f["check"],
              "severity": f.get("severity"), "method": f.get("method"),
              "params": f.get("params"), "flag_id": dg.flag_id(f),
              "value_text": dg.value_text_of(f),
              "confirmable": f["check"] in _DS_CONFIRMABLE,
              "key": ((f.get("rec") or {}).get("key") or {}).get("text")}
        fix = f.get("culprit")
        if not fix and f.get("suggest"):
            fix = {"stem": r.get("stem"), "idx": r.get("idx"), "row_i": r.get("row_i"),
                   "value": f["suggest"]["value"], "variable": f.get("variable")}
        if fix and fix.get("idx") is not None:
            it["fix"] = {k: fix.get(k) for k in ("stem", "idx", "row_i", "value",
                                                 "variable", "who")}
        return it

    groups: dict = {}
    for f in open_all:
        g = groups.setdefault((f["check"], f.get("variable") or ""), {
            "check": f["check"], "variable": f.get("variable"),
            "title": f.get("group_title") or f["check"], "items": [], "_raw": []})
        g["_raw"].append(f)
    sev_rank = {"error": 0, "extreme": 1, "mild": 2, "info": 3}
    out = []
    for g in sorted(groups.values(),
                    key=lambda g: (_DS_CHECK_ORDER.get(g["check"], 99), g["variable"] or "")):
        fs = sorted(g.pop("_raw"), key=lambda f: sev_rank.get(f.get("severity"), 9))
        g["items"] = [to_item(f) for f in fs]
        out.append(g)
    total = sum(len(g["items"]) for g in out)
    truncated = False
    kept, n_items = [], 0
    for g in out:
        g["count"] = len(g["items"])
        if n_items + g["count"] > _DS_MAX_ITEMS:
            g["items"] = g["items"][:max(0, _DS_MAX_ITEMS - n_items)]
            truncated = True
        n_items += len(g["items"])
        kept.append(g)
    return {"dataset": name, **stats, "findings_total": total,
            "truncated": truncated, "groups": kept, "counts": counts,
            "full_run": full_run, "quality": quality,
            "variables_meta": [{"name": v.name, "label": v.label, "dtype": v.dtype,
                                "stats": v.stats} for v in decl.variables]}


@app.post("/api/dataset/{name}/diagnose")
def api_dataset_diagnose(name: str, folder: str = Query(...),
                         body: DatasetDiagnoseBody = ...):
    """Run the check ladder over the declared dataset (knowledge_base/
    10_dataset_layer.md):
    Phase 1 — structure, parse, range, unresolved entities, keys;
    Phase 2 — row identities, printed total rows, IQR/MAD outliers (log
    scale), digit length, trailing-'1' column-rule artifacts, optional
    Generalized ESD.
    Findings are grouped check → variable in the duplicate-report item shape
    (the editor's report chassis); `quality` feeds the data-quality page."""
    return _ds_run_diagnostics(folder, name, pages=body.pages, phase2=body.phase2,
                               record_history=body.record_history)


class DatasetConfirmBody(BaseModel):
    flag_id:    str
    value_text: str = ""
    note:       Optional[str] = None
    undo:       bool = False


@app.post("/api/dataset/{name}/confirm")
def api_dataset_confirm(name: str, folder: str = Query(...),
                        body: DatasetConfirmBody = ...):
    """Mark a flag 'confirmed genuine' (the value matches the scan — Budapest
    is big; the book's own arithmetic is wrong), or undo that. The
    confirmation holds only while the cell text stays `value_text`."""
    _ds_load_decl(folder, name)                      # 404 for unknown datasets
    check = body.flag_id.split("|", 1)[0]
    if check not in _DS_CONFIRMABLE:
        raise HTTPException(status_code=400,
                            detail=f"'{check}' findings cannot be confirmed as genuine — fix them")
    with _SHAPE_MERGE_LOCK:
        conf = _ds_side_load(folder, name, "confirmed")
        if body.undo:
            conf.pop(body.flag_id, None)
        else:
            conf[body.flag_id] = {"value_text": body.value_text,
                                  "note": body.note,
                                  "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
        _ds_side_save(folder, name, "confirmed", conf)
    return {"ok": True, "confirmed": len(conf)}


# ── Declaration editing (the editor's 📋 Dataset window) ─────────────────────

_DS_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,80}$")


def _ds_check_name(name: str):
    if not _DS_NAME_RE.match(name or ""):
        raise HTTPException(status_code=400,
                            detail="Dataset name: letters, digits, _ and - only")


def _ds_decl_from_body(raw: dict) -> "DatasetDecl":
    """Parse a declaration posted by the editor → (decl, problems). Pydantic
    errors become a readable 400; semantic problems are returned, not raised
    (the Test button shows them next to the build results)."""
    try:
        return DatasetDecl(**raw)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid declaration: {e}")


class DatasetDeclBody(BaseModel):
    declaration: dict


@app.get("/api/dataset/{name}/declaration")
def api_dataset_decl_get(name: str, folder: str = Query(...)):
    _ds_check_name(name)
    f = _datasets_dir(folder) / f"{name}.dataset.json"
    if not f.exists():
        raise HTTPException(status_code=404, detail=f"No declaration '{name}'")
    return {"name": name, "declaration": json.loads(f.read_text(encoding="utf-8"))}


@app.put("/api/dataset/{name}/declaration")
def api_dataset_decl_put(name: str, folder: str = Query(...),
                         body: DatasetDeclBody = ...):
    """Save a declaration (create or replace). Refuses invalid ones; the
    previous version is kept as <name>.dataset.json.prev (one generation —
    an accidental save is one rename away from undone)."""
    _ds_check_name(name)
    raw = dict(body.declaration)
    raw["name"] = name
    decl = _ds_decl_from_body(raw)
    probs = _ds_decl_problems(decl)
    if probs:
        raise HTTPException(status_code=400, detail="; ".join(probs))
    ddir = _datasets_dir(folder)
    ddir.mkdir(parents=True, exist_ok=True)
    f = ddir / f"{name}.dataset.json"
    with _SHAPE_MERGE_LOCK:
        if f.exists():
            (ddir / f"{name}.dataset.json.prev").write_bytes(f.read_bytes())
        f.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {"ok": True, "name": name, "file": f.name}


@app.delete("/api/dataset/{name}/declaration")
def api_dataset_decl_delete(name: str, folder: str = Query(...)):
    """Soft delete: renamed to <name>.dataset.json.deleted-<timestamp> (no
    longer listed; the review history / confirmations stay untouched)."""
    _ds_check_name(name)
    ddir = _datasets_dir(folder)
    f = ddir / f"{name}.dataset.json"
    if not f.exists():
        raise HTTPException(status_code=404, detail=f"No declaration '{name}'")
    dst = ddir / f"{name}.dataset.json.deleted-{time.strftime('%Y%m%d_%H%M%S')}"
    f.rename(dst)
    return {"ok": True, "moved_to": dst.name}


class DatasetPageMapBody(BaseModel):
    pattern: str = "1"
    pages:   Optional[str] = None


@app.post("/api/dataset/page-map")
def api_dataset_page_map(folder: str = Query(...), body: DatasetPageMapBody = ...):
    """Which page plays which slot under a pattern — in the builder's own page
    order, so the editor's preview can never disagree with the build."""
    d = _resolve_folder(folder)
    stems = [p.stem for p in sorted(d.glob("*.json"), key=lambda p: _page_sort_key(p.stem))]
    bits = [1 if p.strip() == "1" else 0
            for p in (body.pattern or "").split(",") if p.strip() != ""] or [1]
    ranges = _parse_col_ranges(body.pages) if body.pages else None
    slots = []
    for i, s in enumerate(stems):
        pos = i % len(bits)
        in_range = ranges is None or any(lo <= i + 1 <= (hi if hi is not None else i + 1)
                                         for lo, hi in ranges)
        slot = sum(bits[:pos + 1]) if bits[pos] and in_range else None
        slots.append(slot)
    return {"stems": stems, "slots": slots, "n_slots": sum(bits)}


@app.post("/api/dataset/preview")
def api_dataset_preview(folder: str = Query(...), body: DatasetDeclBody = ...):
    """The window's Test button: build the declared dataset WITHOUT saving and
    report what it would produce — records, structure problems, per-variable
    parse results with samples, identity hold rates, printed-total anchoring."""
    from app import diagnostics as dg
    raw = dict(body.declaration)
    raw.setdefault("name", "preview")
    decl = _ds_decl_from_body(raw)
    probs = _ds_decl_problems(decl)
    out = {"problems": probs}
    if probs:
        return out
    d = _resolve_folder(folder)
    rows, findings, stats = _ds_build(d, decl, keep_excluded=True)
    records = [r for r in rows if not r.get("excluded")]
    for r in rows:
        t = r["key"].get("text") or ""
        r["key"]["fold"] = (_unidecode(t) if _unidecode is not None else t).lower()
    out.update(stats)
    out["structure_n"] = len(findings)
    out["structure_sample"] = [{"stem": f["stem"], "detail": f["detail"]} for f in findings[:12]]
    out["excluded_sample"] = sorted({(r["key"].get("text") or "").strip()
                                     for r in rows if r.get("excluded")})[:25]
    var_out = []
    for v in decl.variables:
        c = {"ok": 0, "missing": 0, "error": 0, "absent": 0}
        samples, errors = [], []
        for rec in records:
            val = rec["values"][v.name]
            c[val["status"]] = c.get(val["status"], 0) + 1
            if val["status"] == "ok" and len(samples) < 4:
                samples.append(val["text"])
            elif val["status"] == "error" and len(errors) < 3:
                errors.append(val["text"])
        var_out.append({"name": v.name, **c, "samples": samples, "errors": errors})
    out["variables"] = var_out
    P = dg.params(decl.diagnostics)
    _, out["identities"] = dg.check_identities(
        records, [i.model_dump() for i in decl.identities], P)
    _, out["totals"] = dg.check_totals(
        rows, decl.totals.model_dump() if decl.totals else None, decl.variables, P)
    return out


@app.post("/api/dataset/suggest-identities")
def api_dataset_suggest_identities(folder: str = Query(...),
                                   body: DatasetDeclBody = ...):
    """Find the sums the book guarantees, from the data: for every numeric
    variable T, every run of consecutive variables OF THE SAME TYPE as T
    (declaration order, T excluded — so an int row number sitting between
    two pages' area columns does not break the area run) is tested as
    T = sum(run) over the records where all are readable (a dash counts as
    0). Proposed when it holds in ≥ 80% of at least max(20, 2% of records)
    testable rows — the remaining mismatches are then mostly transcription
    errors, which is what the check is for. ≥ 95% is reported as "strong",
    80–95% as "likely" (true identities in badly transcribed columns land
    there — foldbirtok area_total: 82%). Runs of length 1 are equalities
    (e.g. a row number printed on both pages of a spread)."""
    import numpy as np
    raw = dict(body.declaration)
    raw.setdefault("name", "preview")
    decl = _ds_decl_from_body(raw)
    probs = _ds_decl_problems(decl)
    if probs:
        raise HTTPException(status_code=400, detail="; ".join(probs))
    d = _resolve_folder(folder)
    records, _, _ = _ds_build(d, decl)
    nv = [v for v in decl.variables if v.dtype in ("int", "number")]
    if len(nv) < 2 or not records:
        return {"suggestions": [], "records": len(records)}
    R, V = len(records), len(nv)
    vals = np.zeros((R, V))
    bad = np.zeros((R, V), dtype=np.int32)       # unreadable / structurally absent
    ok = np.zeros((R, V), dtype=bool)            # a real printed number (for T)
    for i, rec in enumerate(records):
        for j, v in enumerate(nv):
            x = rec["values"][v.name]
            if x["status"] == "ok" and isinstance(x["value"], (int, float)):
                vals[i, j] = x["value"]
                ok[i, j] = True
            elif x["status"] != "missing":
                bad[i, j] = 1
    min_test = max(20, int(0.02 * R))
    existing = {(i.total, tuple(i.parts)) for i in decl.identities}
    best: dict = {}
    for dtype in ("int", "number"):
        g = [j for j, v in enumerate(nv) if v.dtype == dtype]
        G = len(g)
        if G < 2:
            continue
        gv, gb, gok = vals[:, g], bad[:, g], ok[:, g]
        P = np.concatenate([np.zeros((R, 1)), np.cumsum(gv, axis=1)], axis=1)
        Q = np.concatenate([np.zeros((R, 1), dtype=np.int32), np.cumsum(gb, axis=1)], axis=1)

        def _hold(t, a, b):
            s = P[:, b + 1] - P[:, a]
            testable = gok[:, t] & ((Q[:, b + 1] - Q[:, a]) == 0)
            n = int(testable.sum())
            h = int((np.abs(s[testable] - gv[testable, t]) <= 0.51).sum()) if n else 0
            return h, n, testable

        for t in range(G):
            for a in range(G):
                for b in range(a, min(G, a + 12)):
                    if a <= t <= b:
                        continue
                    h, n, testable = _hold(t, a, b)
                    if n < min_test:
                        continue
                    # a run that is all zeros matches a zero total trivially
                    if int((testable & (gv[:, t] != 0)).sum()) < min_test // 2:
                        continue
                    rate = h / n
                    if rate < 0.8:
                        continue
                    # an end column that is (almost) always a dash adds nothing:
                    # if the run without it holds about as often, it is not part
                    # of the sum (foldbirtok: area_cult_total = n_above3000 +
                    # area_total was the equality area_cult_total = area_total
                    # plus a column that is '-' in 90% of rows)
                    if b > a and (_hold(t, a + 1, b)[0] >= 0.98 * h
                                  or _hold(t, a, b - 1)[0] >= 0.98 * h):
                        continue
                    tname = nv[g[t]].name
                    best.setdefault(tname, []).append(
                        {"total": tname, "parts": [nv[g[k]].name for k in range(a, b + 1)],
                         "hold": h, "testable": n, "rate": round(rate, 4)})
    # per total: the best run, plus a second one over DISJOINT columns (books
    # often print the same total broken down two ways — by size class and by
    # cultivation branch); an equality is listed in one direction only
    chosen = []
    seen_pairs = set()
    for tname, cands in best.items():
        cands.sort(key=lambda c: (c["rate"], c["testable"], len(c["parts"])), reverse=True)
        picked = []
        for c in cands:
            if picked and set(c["parts"]) & set(picked[0]["parts"]):
                continue
            if len(c["parts"]) == 1:
                pair = frozenset((tname, c["parts"][0]))
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
            picked.append(c)
            if len(picked) == 2:
                break
        chosen += picked
    out = []
    for c in sorted(chosen, key=lambda c: (-c["testable"], -c["rate"])):
        c["already_declared"] = (c["total"], tuple(c["parts"])) in existing
        c["kind"] = "equality" if len(c["parts"]) == 1 else "sum"
        c["strength"] = "strong" if c["rate"] >= 0.95 else "likely"
        out.append(c)
    return {"suggestions": out, "records": R}


# ---------------------------------------------------------------------------
# Root — redirect to dashboard
# ---------------------------------------------------------------------------

@app.get("/")
def root():
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/static/dashboard.html")
