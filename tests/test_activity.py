"""Phase B step 2: the activity log and the names in the data. Every
request the guard lets through is handed to the log when it is done; what
is kept depends on the route's row in app/access_policy.py — one line per
operation, the small steps of page work counted into one line per stretch,
nothing for reading. A page's status change and a record decision carry
the name of who made them.
"""
import json
import shutil
import uuid

import pytest
from PIL import Image

from app import activity, access_policy, identity
from app.server import app, PROJECTS_ROOT
from test_identity import TOKEN, _signed, keys, signin   # noqa: F401  (fixtures)


@pytest.fixture()
def log(monkeypatch, tmp_path):
    d = tmp_path / "log"
    monkeypatch.setenv("DEDUST_ACTIVITY_DIR", str(d))
    activity._EDITS.clear()
    yield d
    activity._EDITS.clear()


@pytest.fixture()
def proj():
    name = f"_smoke_act_{uuid.uuid4().hex[:6]}"
    ann = PROJECTS_ROOT / name / "annotations"
    ann.mkdir(parents=True)
    for stem in ("p1", "p2"):
        (ann / f"{stem}.json").write_text(json.dumps(
            {"version": "5.0.1", "flags": {}, "shapes": [], "imagePath": f"{stem}.jpg",
             "imageHeight": 40, "imageWidth": 60}), encoding="utf-8")
        Image.new("RGB", (60, 40), "white").save(ann / f"{stem}.jpg")
    yield name, str(ann)
    shutil.rmtree(PROJECTS_ROOT / name, ignore_errors=True)


def _hdr(keys, email):
    return {"Cf-Access-Jwt-Assertion": _signed(keys["current"][0], email=email)}


def test_operations_get_a_line_and_page_work_is_counted(signin, keys, log, proj):
    name, ann = proj
    identity.set_default_role("manage")                      # roles are tests/test_roles.py's subject
    anna, boss = _hdr(keys, "anna@example.org"), _hdr(keys, "boss@example.org")
    assert signin.get("/api/pages", params={"folder": ann}, headers=anna).status_code == 200      # reading
    for stem in ("p1", "p1", "p2"):                                                               # page work
        assert signin.patch("/api/page/flags", params={"folder": ann, "stem": stem}, headers=anna,
                            json={"flags": {"note": "x"}}).status_code == 200
    assert not list(log.glob("*.jsonl"))                     # counted in memory, nothing written yet
    r = signin.post("/api/pages/status", params={"folder": ann}, headers=anna,
                    json={"stems": ["p1", "p2"], "status": "verified"})
    assert r.status_code == 200 and r.json()["changed"] == 2

    assert signin.get("/api/activity", headers=anna).status_code == 403                           # admins only
    d = signin.get("/api/activity", headers=boss).json()
    assert d["enabled"] is True
    op, edits = d["rows"][0], d["rows"][1]
    assert (op["who"], op["via"], op["project"], op["op"], op["status"]) == \
        ("anna@example.org", "access", name, "page status set in bulk", 200)
    assert (edits["who"], edits["project"], edits["op"], edits["count"], edits["pages"]) == \
        ("anna@example.org", name, "page edits", 3, 2)
    assert len(d["rows"]) == 2                               # the read left no line

    # filters, and a refused operation is a line too
    r = signin.post("/api/pages/status", params={"folder": ann}, headers={"Authorization": f"Bearer {TOKEN}"},
                    json={"stems": ["p1"], "status": "no-such-status"})
    assert r.status_code == 400
    rows = signin.get("/api/activity", params={"who": "shared-key"}, headers=boss).json()["rows"]
    assert [(x["who"], x["via"], x["status"]) for x in rows] == [("shared-key", "token", 400)]
    assert signin.get("/api/activity", params={"project": "no-such"}, headers=boss).json()["rows"] == []
    assert len(list(log.glob("activity-*.jsonl"))) == 1


def test_a_status_change_carries_the_name_of_who_made_it(signin, keys, log, proj):
    name, ann = proj
    identity.set_default_role("manage")
    anna = _hdr(keys, "anna@example.org")
    signin.patch("/api/page/flags", params={"folder": ann, "stem": "p1"}, headers=anna,
                 json={"flags": {"status": "verified"}})
    f = json.loads((PROJECTS_ROOT / name / "annotations" / "p1.json").read_text(encoding="utf-8"))["flags"]
    assert f["status"] == "verified" and f["verified_by"] == f["status_by"] == "anna@example.org"
    assert f["verified_at"] == f["status_at"]
    # the status moves on: who verified it stays, who changed it last is the new person
    signin.patch("/api/page/flags", params={"folder": ann, "stem": "p1"}, headers=_hdr(keys, "bela@example.org"),
                 json={"flags": {"status": "problem", "status_by": "somebody-else"}})
    f = json.loads((PROJECTS_ROOT / name / "annotations" / "p1.json").read_text(encoding="utf-8"))["flags"]
    assert f["status_by"] == "bela@example.org" and f["verified_by"] == "anna@example.org"
    # a flag that is not the status is nobody's status change
    signin.patch("/api/page/flags", params={"folder": ann, "stem": "p2"}, headers=anna, json={"flags": {"note": "x"}})
    f = json.loads((PROJECTS_ROOT / name / "annotations" / "p2.json").read_text(encoding="utf-8"))["flags"]
    assert "status_by" not in f
    # in bulk
    signin.post("/api/pages/status", params={"folder": ann}, headers=anna, json={"stems": ["p2"], "status": "corrected"})
    f = json.loads((PROJECTS_ROOT / name / "annotations" / "p2.json").read_text(encoding="utf-8"))["flags"]
    assert f["status_by"] == "anna@example.org" and "verified_by" not in f


def test_no_log_and_no_names_on_a_plain_local_instance(client, page_folder, monkeypatch):
    monkeypatch.delenv("DEDUST_ACTIVITY_DIR", raising=False)
    r = client.patch("/api/page/flags", params={"folder": str(page_folder), "stem": "p1"},
                     json={"flags": {"status": "verified"}})
    assert r.status_code == 200 and "status_by" not in r.json()["flags"]
    d = client.get("/api/activity").json()
    assert d == {"enabled": False, "rows": []}


def test_a_quiet_stretch_of_edits_is_written_on_its_own(log, monkeypatch):
    anna = {"id": "anna@example.org", "via": "access"}
    activity.record(anna, "edits", "", "p", 200, page="s1")
    activity.record(anna, "edits", "", "p", 500, page="s2")          # a failed step is not work done
    activity.record(anna, None, "", "p", 200)
    assert not list(log.glob("*.jsonl"))
    monkeypatch.setattr(activity, "EDITS_MAX_AGE", -1)                # the stretch has gone quiet
    activity.record({"id": "bela@example.org", "via": "access"}, "edits", "", "q", 200)
    rows = [json.loads(x) for f in log.glob("*.jsonl") for x in f.read_text(encoding="utf-8").splitlines()]
    assert [(r["who"], r["project"], r["count"], r["pages"]) for r in rows] == [("anna@example.org", "p", 1, 1)]
    assert [r["who"] for r in activity.read()] == ["bela@example.org", "anna@example.org"]   # reading writes the rest


def test_the_data_check_routes_are_caged_like_the_rest(signin, page_folder):
    h = {"Authorization": f"Bearer {TOKEN}"}
    assert signin.get("/api/validate/table", params={"folder": str(page_folder.parent)}, headers=h).status_code == 403


def test_every_route_has_a_row_in_the_policy_table():
    handlers = {r.endpoint.__name__ for r in app.router.routes
                if getattr(r, "endpoint", None) is not None and str(getattr(r, "path", "")).startswith(("/api", "/"))
                and r.endpoint.__module__.startswith("app.")}
    missing = sorted(handlers - set(access_policy.TABLE))
    assert not missing, f"routes with no row in app/access_policy.py: {missing}"
    stale = sorted(set(access_policy.TABLE) - handlers)
    assert not stale, f"rows for handlers that no longer exist: {stale}"
    for name, (role, kind, label) in access_policy.TABLE.items():
        assert role in access_policy.CLASSES and kind in ("op", "edits", None), name
        assert (kind == "op") == bool(label), f"{name}: an operation needs a label, and only an operation"
