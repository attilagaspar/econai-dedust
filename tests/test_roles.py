"""Phase B step 3: roles. A signed-in person is none / view / edit / manage
in each project (their own entry, or the instance's default role); the
guard checks every request against the route's class in
app/access_policy.py. Admins, the shared key and the local caller may do
everything.
"""
import json
import shutil
import typing
import uuid

import pytest
from PIL import Image
from pydantic import BaseModel

from app import access_policy, identity
from app.server import app, PROJECTS_ROOT
from test_activity import _hdr
from test_identity import TOKEN, _signed, keys, signin       # noqa: F401  (fixtures)

ANNA = "anna@example.org"


@pytest.fixture()
def proj():
    """A whole project (settings and two pages), made the way the app makes one."""
    from app.pipeline import create_project
    name = f"_smoke_role_{uuid.uuid4().hex[:6]}"
    ann = create_project(name, "A", ["cell"]) / "annotations"
    for stem in ("p1", "p2"):
        (ann / f"{stem}.json").write_text(json.dumps(
            {"version": "5.0.1", "flags": {}, "shapes": [], "imagePath": f"{stem}.jpg",
             "imageHeight": 40, "imageWidth": 60}), encoding="utf-8")
        Image.new("RGB", (60, 40), "white").save(ann / f"{stem}.jpg")
    yield name, str(ann)
    shutil.rmtree(PROJECTS_ROOT / name, ignore_errors=True)


def _role(signin, keys, project, role, email=ANNA):
    r = signin.put(f"/api/people/{email}", headers=_hdr(keys, "boss@example.org"), json={"roles": {project: role}})
    assert r.status_code == 200, r.text
    return r.json()


def test_what_each_role_may_do(signin, keys, proj):
    name, ann = proj
    anna = _hdr(keys, ANNA)
    q = {"folder": ann, "stem": "p1"}

    def read():    return signin.get("/api/pages", params={"folder": ann}, headers=anna)
    def edit():    return signin.patch("/api/page/flags", params=q, headers=anna, json={"flags": {"note": "x"}})
    def assign():  return signin.put(f"/api/project/{name}/assigned", headers=anna, json={"people": []})
    def bulk():    return signin.post("/api/pages/status", params={"folder": ann}, headers=anna,
                                      json={"stems": ["p1"], "status": "corrected"})
    def settings(): return signin.get(f"/api/project/{name}", headers=anna)

    # nobody said anything about Anna: the default role, view
    assert [f().status_code for f in (read, settings, edit, bulk)] == [200, 200, 403, 403]
    d = edit().json()["detail"]
    assert "view access" in d and "needs edit" in d and name in d

    assert _role(signin, keys, name, "edit")["person"]["roles"] == {name: "edit"}
    assert [f().status_code for f in (read, edit, assign, bulk)] == [200, 200, 403, 403]

    _role(signin, keys, name, "manage")
    assert [f().status_code for f in (read, edit, assign, bulk)] == [200, 200, 200, 200]

    _role(signin, keys, name, "none")
    assert [f().status_code for f in (read, settings, edit, bulk)] == [403, 403, 403, 403]
    mine = {p["name"]: p["role"] for p in signin.get("/api/projects", headers=anna).json()["projects"]}
    assert mine[name] == "none"                               # listed, but closed

    _role(signin, keys, name, None)                           # the entry goes: the default again
    assert read().status_code == 200 and edit().status_code == 403

    # an admin and the shared key are held back by nothing
    for h in (_hdr(keys, "boss@example.org"), {"Authorization": f"Bearer {TOKEN}"}):
        assert signin.post("/api/pages/status", params={"folder": ann}, headers=h,
                           json={"stems": ["p1"], "status": "corrected"}).status_code == 200
    # a role that does not exist
    r = signin.put(f"/api/people/{ANNA}", headers=_hdr(keys, "boss@example.org"), json={"roles": {name: "owner"}})
    assert r.status_code == 400


def test_the_default_role_and_what_a_person_is_told_about_themself(signin, keys, proj):
    name, ann = proj
    anna, boss = _hdr(keys, ANNA), _hdr(keys, "boss@example.org")
    me = signin.get("/api/me", headers=anna).json()
    assert (me["default_role"], me["roles"], me["any_edit"], me["any_manage"]) == ("view", {}, False, False)
    assert signin.put("/api/people-default-role", headers=anna, json={"role": "manage"}).status_code == 403
    assert signin.put("/api/people-default-role", headers=boss, json={"role": "owner"}).status_code == 400
    assert signin.put("/api/people-default-role", headers=boss, json={"role": "edit"}).json()["default_role"] == "edit"
    assert signin.patch("/api/page/flags", params={"folder": ann, "stem": "p1"}, headers=anna,
                        json={"flags": {"note": "x"}}).status_code == 200
    _role(signin, keys, name, "view")                         # a person's own entry wins over the default
    assert signin.patch("/api/page/flags", params={"folder": ann, "stem": "p1"}, headers=anna,
                        json={"flags": {"note": "x"}}).status_code == 403
    me = signin.get("/api/me", headers=anna).json()
    assert (me["default_role"], me["roles"], me["any_edit"]) == ("edit", {name: "view"}, True)
    d = signin.get("/api/people", headers=boss).json()
    assert d["default_role"] == "edit" and name in d["projects"] and d["roles"] == ["none", "view", "edit", "manage"]
    boss_me = signin.get("/api/me", headers=boss).json()
    assert boss_me["default_role"] == "manage" and boss_me["any_manage"] is True


def test_instance_wide_things_and_who_makes_a_project_manages_it(signin, keys, proj):
    name, ann = proj
    anna = _hdr(keys, ANNA)
    new, renamed = name + "_new", name + "_renamed"
    body = {"name": new, "type": "A", "labels": ["cell"]}
    try:
        assert signin.post("/api/notes", headers=anna, json={"title": "t"}).status_code == 403   # any_edit
        assert signin.post("/api/project/new", headers=anna, json=body).status_code == 403              # any_manage
        assert signin.get("/api/people", headers=anna).status_code == 403                               # admin
        assert signin.delete(f"/api/project/{name}", headers=anna).status_code == 403                   # admin

        _role(signin, keys, name, "manage")
        r = signin.post("/api/project/new", headers=anna, json=body)
        assert r.status_code == 200, r.text
        assert identity.role_of({"id": ANNA}, new) == "manage"
        # the default could be "none": the maker still manages what they made
        identity.set_default_role("none")
        assert signin.get(f"/api/project/{new}", headers=anna).status_code == 200
        # a rename takes everybody's role along
        r = signin.post(f"/api/project/{new}/rename", headers=anna, json={"new_name": renamed})
        assert r.status_code == 200, r.text
        assert signin.get("/api/me", headers=anna).json()["roles"] == {name: "manage", renamed: "manage"}
        # managing one project is no key to deleting it, or to another project
        assert signin.delete(f"/api/project/{renamed}", headers=anna).status_code == 403
    finally:
        for n in (new, renamed):
            shutil.rmtree(PROJECTS_ROOT / n, ignore_errors=True)


def test_a_second_project_a_request_reads_from_needs_view_there(signin, keys, proj):
    name, ann = proj
    other = name + "_src"
    (PROJECTS_ROOT / other / "schemas").mkdir(parents=True)
    (PROJECTS_ROOT / other / "schemas" / "s.json").write_text("{}", encoding="utf-8")
    try:
        _role(signin, keys, name, "manage")
        _role(signin, keys, other, "none")
        r = signin.post("/api/schemas/copy", params={"folder": ann}, headers=_hdr(keys, ANNA),
                        json={"from_project": other, "name": "s"})
        assert r.status_code == 403 and other in r.json()["detail"]
    finally:
        shutil.rmtree(PROJECTS_ROOT / other, ignore_errors=True)


# ── every route about a project is checked ──────────────────────────────────

def _project_routes():
    for r in app.router.routes:
        ep = getattr(r, "endpoint", None)
        if ep is not None and access_policy.of(ep.__name__)[0] in ("view", "edit", "manage"):
            yield r, ep


def _dummy(name, ann, annotation):
    """A value that passes validation for a required body field."""
    origin = typing.get_origin(annotation)
    if origin is typing.Union:
        annotation = [a for a in typing.get_args(annotation) if a is not type(None)][0]
        origin = typing.get_origin(annotation)
    if annotation is bool: return False
    if annotation is int: return 1
    if annotation is float: return 1.0
    if annotation is str: return "x"
    if origin in (list, typing.List) or annotation is list: return []
    if origin in (dict, typing.Dict) or annotation is dict: return {}
    if isinstance(annotation, type) and issubclass(annotation, BaseModel): return _body(annotation, name, ann)
    return "x"


def _body(model, name, ann):
    out = {}
    for k, f in model.model_fields.items():
        if k == "folder":
            out[k] = ann
        elif k == "project":
            out[k] = name
        elif f.is_required():
            out[k] = _dummy(name, ann, f.annotation)
    return out


# Routes whose address says neither the project nor a folder: the handler
# itself has to pass `_folder_gate` or `_require`. A new one must be added
# here, which is the moment to make sure it does.
BODY_ONLY = {"api_cell_edit", "api_fix_cell", "api_rows_reorder", "api_col_edit", "api_config_import",
             "api_constraint_add", "api_fix_batch", "api_import", "api_meta_set",
             "api_perspective", "api_labels_edit", "api_inbox_ingest"}


def test_every_route_about_a_project_refuses_a_person_with_no_role_in_it(signin, keys, proj, monkeypatch):
    name, ann = proj
    identity.set_default_role("none")
    anna = _hdr(keys, ANNA)
    from app import inbox
    monkeypatch.setattr(inbox, "configured", lambda: True)
    monkeypatch.setattr(inbox, "valid_folder", lambda f: True)
    monkeypatch.setattr(inbox, "active_job", lambda **k: None)
    body_only, bad = set(), []
    for r, ep in _project_routes():
        hints = typing.get_type_hints(ep)
        params = set(hints) | set(ep.__code__.co_varnames[:ep.__code__.co_argcount])
        by_address = r.path.startswith("/api/project/{name}") or "folder" in params
        path = r.path
        for k in r.param_convertors:
            path = path.replace("{%s}" % k, name if k == "name" and r.path.startswith("/api/project/") else "1")
        model = next((t for t in hints.values() if isinstance(t, type) and issubclass(t, BaseModel)), None)
        if not by_address:
            body_only.add(ep.__name__)
        for method in sorted(r.methods - {"HEAD", "OPTIONS"}):
            resp = signin.request(method, path, headers=anna, params={"folder": ann} if "folder" in params else None,
                                  json=_body(model, name, ann) if (model and not by_address) else None)
            detail = str(resp.json().get("detail")) if resp.status_code == 403 else ""
            if resp.status_code != 403 or "no access to" not in detail:
                bad.append((method, r.path, ep.__name__, resp.status_code, resp.text[:120]))
    assert not bad, bad
    assert body_only == BODY_ONLY


def test_a_route_that_names_no_project_hands_nothing_out(signin, keys, monkeypatch):
    """The net under the rule above: a route of a project class that reaches
    no check is answered with a refusal, not with its data."""
    monkeypatch.setitem(access_policy.TABLE, "api_list_projects", ("view", None, ""))
    r = signin.get("/api/projects", headers=_hdr(keys, ANNA))
    assert r.status_code == 403 and "not checked" in r.json()["detail"]
    assert signin.get("/api/projects", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200


def test_the_trash_and_the_projects_folder_itself_are_for_admins(signin, keys):
    anna = _hdr(keys, ANNA)
    identity.set_default_role("manage")
    for folder in (str(PROJECTS_ROOT), str(PROJECTS_ROOT / "_trash" / "x" / "annotations")):
        assert signin.get("/api/pages", params={"folder": folder}, headers=anna).status_code == 403


def test_one_call_sets_a_person_in_many_projects_and_the_log_line_stays_short(signin, keys, proj, monkeypatch, tmp_path):
    """The person window: tick projects, press a role. One call carries
    them all; projects not named keep what they had; the log gets one
    short line however many projects there were."""
    from app import activity
    monkeypatch.setenv("DEDUST_ACTIVITY_DIR", str(tmp_path / "log"))
    name, ann = proj
    boss = _hdr(keys, "boss@example.org")
    _role(signin, keys, "kept", "manage")
    many = {f"p{i}": "edit" for i in range(8)}
    r = signin.put(f"/api/people/{ANNA}", headers=boss, json={"roles": {name: "edit", **many}})
    assert r.status_code == 200 and r.json()["person"]["roles"] == {"kept": "manage", name: "edit", **many}
    r = signin.put(f"/api/people/{ANNA}", headers=boss, json={"roles": {name: "none", "p0": "view"}})
    roles = r.json()["person"]["roles"]
    assert (roles[name], roles["p0"], roles["p1"], roles["kept"]) == ("none", "view", "edit", "manage")
    assert signin.get("/api/pages", params={"folder": ann}, headers=_hdr(keys, ANNA)).status_code == 403
    lines = [x["detail"]["roles"] for x in signin.get("/api/activity", headers=boss).json()["rows"]
             if (x.get("detail") or {}).get("roles")]
    assert lines[0] == f"none: {name}; view: p0"
    assert lines[1] == f"edit: {name}, p0, p1, p2, p3 and 4 more"
    activity._EDITS.clear()


def test_the_person_window_is_where_rights_are_set():
    """Screen: the people list only lists (click a person); one person's
    window holds admin, blocked, and the projects to tick and set."""
    from pathlib import Path
    import app.server as server
    html = (Path(server.__file__).parent / "static" / "dashboard.html").read_text(encoding="utf-8")
    assert 'id="person-modal"' in html and "openPersonModal(this.dataset.em)" in html
    for word in ("_pnAll(true)", "_pnAll(false)", "btn('view', 'view')", "btn('edit', 'edit')", "btn('manage', 'manage')",
                 "tick('admin'", "tick('blocked'"):
        assert word in html, word
    listing = html[html.index("async function _ppRender"):html.index("function _ppAfter")]
    assert "checkbox" not in listing                # no admin / blocked ticks in the list any more


def test_the_editor_is_locked_on_screen_for_a_person_who_may_only_view():
    """The screen side of view-only: the editor's editing buttons are tagged
    (js/roles.js hides them from a person below edit), the editor switches
    the lock on, and it shows the stored page again after a refused change."""
    import re
    from pathlib import Path
    import app.server as server
    static = Path(server.__file__).parent / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    for bid in ("mode-btn", "delete-page-btn", "table-btn", "persp-btn", "lattice-btn", "newsflow-btn",
                "autofill-btn", "review-btn", "clip-btn", "smart-correct-btn", "trim-overlaps-btn"):
        tag = re.search(r'<button\b[^>]*\bid="%s"[^>]*>' % bid, html)
        assert tag and 'data-needs="edit"' in tag.group(0), bid
    for bid in ("prev-btn", "next-btn", "clear-ann-btn", "ocr-view-btn", "records-btn"):   # looking stays
        tag = re.search(r'<button\b[^>]*\bid="%s"[^>]*>' % bid, html)
        assert tag and "data-needs" not in tag.group(0), bid
    assert "data-view-banner" in html
    main = (static / "js" / "main.js").read_text(encoding="utf-8")
    assert "DedustRoles.lock(" in main and "DedustRoles.onRefused" in main and "'#panel-fields'" in main
    roles = (static / "js" / "roles.js").read_text(encoding="utf-8")
    assert "viewOnly()" in roles and "beforeinput" in roles
    rec = (static / "js" / "records.js").read_text(encoding="utf-8")
    for fn in ("_recDecide", "_recAcceptOne", "_recMerge", "_recResweepAll", "_recResweepFrom", "_recToggleFrag"):
        tags = re.findall(r'<button[^>]*onclick="%s\(' % fn, rec)
        assert tags and all('data-needs="edit"' in t for t in tags), fn
