"""Phase B step 4: the page warning. The editor tells the server which page
a window has open (a heartbeat); the answer says who else has it open.
Nothing is blocked and nothing is written into the page file.
"""
import pytest

from app import identity, server
from test_activity import _hdr
from test_identity import TOKEN, _signed, keys, signin       # noqa: F401  (fixtures)
from test_roles import proj                                    # noqa: F401  (fixture)


@pytest.fixture(autouse=True)
def clean():
    server._PRESENCE.clear(); server._PRESENCE_TAB.clear()
    yield
    server._PRESENCE.clear(); server._PRESENCE_TAB.clear()


def _open(c, h, ann, stem, tab, **extra):
    r = c.get("/api/page/presence", params={"folder": ann, "stem": stem, "tab": tab, **extra}, headers=h)
    assert r.status_code == 200, r.text
    return [(o["id"], o["same_person"]) for o in r.json()["others"]]


def test_two_people_on_one_page_are_told_about_each_other(signin, keys, proj, monkeypatch):
    name, ann = proj
    identity.set_default_role("edit")
    anna, bela = _hdr(keys, "anna@example.org"), _hdr(keys, "bela@example.org")
    assert _open(signin, anna, ann, "p1", "a1") == []
    assert _open(signin, bela, ann, "p1", "b1") == [("anna@example.org", False)]
    assert _open(signin, anna, ann, "p1", "a1") == [("bela@example.org", False)]          # at her next heartbeat
    assert _open(signin, bela, ann, "p2", "b1") == []                                      # his window moved on…
    assert _open(signin, anna, ann, "p1", "a1") == []                                      # …so p1 is hers alone
    # the same person in a second window is worth a warning too
    assert _open(signin, anna, ann, "p1", "a2") == [("anna@example.org", True)]
    assert _open(signin, anna, ann, "p1", "a2", leave=1) == [("anna@example.org", True)]   # closing the window
    assert _open(signin, bela, ann, "p1", "b1") == [("anna@example.org", False)]           # only a1 is left
    # a window that goes quiet is forgotten
    monkeypatch.setattr(server, "PRESENCE_TTL", -1)
    assert _open(signin, bela, ann, "p1", "b1") == []
    # nothing of this is in the page file
    assert "lock" not in (server.PROJECTS_ROOT / name / "annotations" / "p1.json").read_text(encoding="utf-8")


def test_who_may_only_view_is_told_but_not_counted(signin, keys, proj):
    name, ann = proj                                           # the default role: view
    anna, boss = _hdr(keys, "anna@example.org"), _hdr(keys, "boss@example.org")
    assert _open(signin, anna, ann, "p1", "a1") == []
    assert _open(signin, boss, ann, "p1", "x1") == []          # Anna cannot change the page: no warning
    assert _open(signin, anna, ann, "p1", "a1") == [("boss@example.org", False)]
    identity.set_role("anna@example.org", name, "none")
    r = signin.get("/api/page/presence", params={"folder": ann, "stem": "p1", "tab": "a1"}, headers=anna)
    assert r.status_code == 403


def test_two_windows_with_the_shared_key(signin, proj):
    name, ann = proj
    key = {"Authorization": f"Bearer {TOKEN}"}
    assert _open(signin, key, ann, "p1", "k1") == []
    assert _open(signin, key, ann, "p1", "k2") == [("shared-key", True)]


def test_two_windows_on_a_plain_local_instance(client, page_folder):
    assert _open(client, {}, str(page_folder), "p1", "w1") == []
    assert _open(client, {}, str(page_folder), "p1", "w2") == [("local", True)]
