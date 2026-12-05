"""A project is assigned to people on the instance's list: set by a manager
of the project, kept in the project's config (`assigned_to`), shown in the
project list. Assigning a person who has less than edit gives them edit.
"""
import json
import shutil
import time

from app import identity
from app.server import PROJECTS_ROOT
from test_activity import _hdr
from test_identity import TOKEN, _signed, keys, signin       # noqa: F401  (fixtures)
from test_roles import ANNA, proj                            # noqa: F401  (fixture)

BELA, BOSS = "bela@example.org", "boss@example.org"


def _listed(c, hdr, name):
    return next(p for p in c.get("/api/projects", headers=hdr).json()["projects"] if p["name"] == name)


def _config(name):
    return json.loads((PROJECTS_ROOT / name / "config.json").read_text(encoding="utf-8"))


def test_a_manager_assigns_and_the_assigned_may_edit(signin, keys, proj):
    name, ann = proj
    anna, bela, boss = _hdr(keys, ANNA), _hdr(keys, BELA), _hdr(keys, BOSS)
    for h in (anna, bela):                                    # a first visit puts them on the list
        assert signin.get("/api/me", headers=h).status_code == 200
    identity.set_person(BELA, name="Béla")
    url = f"/api/project/{name}/assigned"

    # anyone who may view the project sees who has it; only a manager gets the list to pick from
    assert signin.get(url, headers=anna).json() == {"assigned": []}
    assert signin.put(url, headers=anna, json={"people": [BELA]}).status_code == 403
    identity.set_role(ANNA, name, "manage")
    d = signin.get(url, headers=anna).json()
    assert [p["id"] for p in d["people"]] == [ANNA, "boss@example.org", BELA]      # by shown name: anna, boss, Béla

    # Béla (view by default) is assigned: he gets edit in this project
    r = signin.put(url, headers=anna, json={"people": [BELA.upper(), BELA]}).json()
    assert r["assigned"] == [{"id": BELA, "name": "Béla"}] and r["gave_edit"] == ["Béla"]
    assert _config(name)["assigned_to"] == [BELA]
    assert identity.role_of_email(BELA, name) == "edit"
    assert signin.patch("/api/page/flags", params={"folder": ann, "stem": "p1"}, headers=bela,
                        json={"flags": {"note": "x"}}).status_code == 200
    assert _listed(signin, bela, name)["assigned"] == ["Béla"]
    assert "assigned_to" not in _listed(signin, bela, name)   # names in the list, not addresses

    # a second person who already manages: nothing to give
    r = signin.put(url, headers=anna, json={"people": [BELA, ANNA]}).json()
    assert [p["id"] for p in r["assigned"]] == [BELA, ANNA] and r["gave_edit"] == []
    assert identity.role_of_email(ANNA, name) == "manage"

    # taking the assignment away leaves the role as it is
    r = signin.put(url, headers=boss, json={"people": []}).json()
    assert r["assigned"] == [] and "assigned_to" not in _config(name)
    assert identity.role_of_email(BELA, name) == "edit"
    assert _listed(signin, bela, name)["assigned"] == []


def test_who_can_be_assigned(signin, keys, proj):
    name, _ = proj
    boss = _hdr(keys, BOSS)
    signin.get("/api/me", headers=_hdr(keys, ANNA))
    url = f"/api/project/{name}/assigned"
    r = signin.put(url, headers=boss, json={"people": ["nobody@example.org"]})
    assert r.status_code == 400 and "not on this instance's people list" in r.json()["detail"]
    identity.set_person(ANNA, blocked=True)
    r = signin.put(url, headers=boss, json={"people": [ANNA]})
    assert r.status_code == 400 and "blocked" in r.json()["detail"]
    assert [p["id"] for p in signin.get(url, headers=boss).json()["people"]] == [BOSS]
    assert signin.put("/api/project/_smoke_no_such_project/assigned", headers=boss, json={"people": []}).status_code == 404
    # an admin is assigned like anyone else (and needs no role)
    assert signin.put(url, headers=boss, json={"people": [BOSS]}).json()["gave_edit"] == []
    # a person taken off the list is no longer shown
    identity.set_person(ANNA, blocked=False)
    signin.put(url, headers=boss, json={"people": [BOSS, ANNA]})
    identity.remove_person(ANNA)
    assert [p["id"] for p in signin.get(url, headers=boss).json()["assigned"]] == [BOSS]


def test_rename_and_clone_keep_the_assignment(signin, keys, proj):
    name, _ = proj
    boss = _hdr(keys, BOSS)
    signin.get("/api/me", headers=_hdr(keys, ANNA))
    renamed, copy = name + "_renamed", name + "_copy"
    try:
        assert signin.put(f"/api/project/{name}/assigned", headers=boss, json={"people": [ANNA]}).status_code == 200
        for _ in range(40):          # Windows: a scan or the file sync may hold the new folder for a moment
            r = signin.post(f"/api/project/{name}/rename", headers=boss, json={"new_name": renamed})
            if r.status_code != 409:
                break
            time.sleep(0.25)
        assert r.status_code == 200, r.text
        assert _listed(signin, boss, renamed)["assigned"] == ["anna"]
        assert identity.role_of_email(ANNA, renamed) == "edit"
        assert signin.post(f"/api/project/{renamed}/clone", headers=boss, json={"new_name": copy}).status_code == 200
        assert _listed(signin, boss, copy)["assigned"] == ["anna"]
        assert identity.role_of_email(ANNA, copy) == "edit"
    finally:
        for n in (renamed, copy):
            shutil.rmtree(PROJECTS_ROOT / n, ignore_errors=True)


def test_a_local_instance_has_nobody_to_assign(client, proj):
    name, _ = proj
    assert client.get(f"/api/project/{name}/assigned").json() == {"assigned": [], "people": []}
    assert next(p for p in client.get("/api/projects").json()["projects"] if p["name"] == name)["assigned"] == []
