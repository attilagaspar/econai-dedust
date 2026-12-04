"""Phase B step 1: who is asking. A sign-in proxy in front of the instance
vouches for a person with a signed token; the guard checks the token and
the request then has a caller (identity.current). The shared token stays
as the "shared key"; an instance with nothing configured has one caller,
"local". The proxy's key pair is generated here and its key set is served
from memory — no network.
"""
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app import identity
from app.server import app

TEAM = "https://smoketeam.cloudflareaccess.com"
AUD = "aud-of-this-instance"
TOKEN = "test-secret-token"


def _keypair(kid):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid=kid, alg="RS256", use="sig")
    return key, jwk


@pytest.fixture(scope="module")
def keys():
    return {"current": _keypair("k-current"), "other": _keypair("k-other")}


def _signed(key, kid="k-current", **claims):
    body = {"iss": TEAM, "aud": [AUD], "exp": int(time.time()) + 600, "iat": int(time.time()),
            "email": "Anna@Example.org", "type": "app"}
    body.update(claims)
    return jwt.encode({k: v for k, v in body.items() if v is not None}, key, algorithm="RS256", headers={"kid": kid})


@pytest.fixture()
def signin(monkeypatch, tmp_path, keys):
    """An instance behind the sign-in proxy: team + audience set, the shared
    token set, the proxy's key set served from memory."""
    monkeypatch.setenv("ECONAI_TOKEN", TOKEN)
    monkeypatch.setenv("DEDUST_ACCESS_TEAM", "smoketeam")
    monkeypatch.setenv("DEDUST_ACCESS_AUD", AUD)
    monkeypatch.setenv("DEDUST_ADMINS", "boss@example.org")
    monkeypatch.setenv("DEDUST_PEOPLE_PATH", str(tmp_path / "people.json"))
    served = {"n": 0}

    def fetch(team):
        served["n"] += 1
        assert team == TEAM
        return {keys["current"][1]["kid"]: jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(keys["current"][1]))}
    monkeypatch.setattr(identity, "_fetch_keys", fetch)
    identity._KEYS.update(at=0.0, by_kid={}, team=None)
    c = TestClient(app)
    c.served = served
    return c


def _me(c, token=None, **headers):
    h = dict(headers)
    if token:
        h["Cf-Access-Jwt-Assertion"] = token
    return c.get("/api/me", headers=h)


def test_nothing_configured_means_one_local_caller(monkeypatch, client):
    for k in ("DEDUST_ACCESS_TEAM", "DEDUST_ACCESS_AUD", "ECONAI_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    d = client.get("/api/me").json()
    assert d == {"id": "local", "name": "local", "admin": True, "via": "local", "signin": False}


def test_a_signed_token_lets_the_person_in_by_name(signin, keys):
    r = _me(signin, _signed(keys["current"][0]))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["id"] == "anna@example.org" and d["via"] == "access" and d["admin"] is False
    assert d["signin"] is True and d["logout"] == "/cdn-cgi/access/logout"
    # the browser cookie carries the same token
    c2 = TestClient(app, cookies={"CF_Authorization": _signed(keys["current"][0], email="b@example.org")})
    assert c2.get("/api/me").json()["id"] == "b@example.org"
    # the key set was fetched once, not per request
    _me(signin, _signed(keys["current"][0]))
    assert signin.served["n"] == 1


def test_a_token_that_is_not_ours_is_refused(signin, keys):
    cur, other = keys["current"][0], keys["other"][0]
    bad = {
        "signed by someone else":   _signed(other),                               # right key id, wrong key
        "unknown key id":           _signed(other, kid="k-other"),
        "another application":      _signed(cur, aud=["some-other-app"]),
        "another team":             _signed(cur, iss="https://evil.cloudflareaccess.com"),
        "expired":                  _signed(cur, exp=int(time.time()) - 10),
        "no expiry":                _signed(cur, exp=None),
        "not a token":              "abc.def.ghi",
    }
    for why, tok in bad.items():
        assert _me(signin, tok).status_code == 401, why
    # an e-mail header alone proves nothing
    assert _me(signin, **{"Cf-Access-Authenticated-User-Email": "boss@example.org"}).status_code == 401
    # "none" algorithm
    unsigned = jwt.encode({"iss": TEAM, "aud": [AUD], "exp": int(time.time()) + 600, "email": "boss@example.org"},
                          None, algorithm="none", headers={"kid": "k-current"})
    assert _me(signin, unsigned).status_code == 401


def test_the_shared_token_still_works_as_the_shared_key(signin, keys):
    d = signin.get("/api/me", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    assert d["id"] == "shared-key" and d["via"] == "token" and d["admin"] is True and "logout" not in d
    # a person's token wins over the shared token sent along with it
    d2 = signin.get("/api/me", headers={"Authorization": f"Bearer {TOKEN}",
                                        "Cf-Access-Jwt-Assertion": _signed(keys["current"][0])}).json()
    assert d2["id"] == "anna@example.org"
    # without the proxy configured a proxy token means nothing: the token wall is as before
    assert signin.get("/api/me").status_code == 401


def test_without_signin_configured_a_proxy_token_is_ignored(monkeypatch, keys):
    monkeypatch.setenv("ECONAI_TOKEN", TOKEN)
    monkeypatch.delenv("DEDUST_ACCESS_TEAM", raising=False)
    monkeypatch.delenv("DEDUST_ACCESS_AUD", raising=False)
    c = TestClient(app)
    assert _me(c, _signed(keys["current"][0])).status_code == 401
    assert c.get("/api/me", headers={"Authorization": f"Bearer {TOKEN}"}).json()["signin"] is False


def test_a_rotated_key_is_picked_up(signin, keys, monkeypatch):
    assert _me(signin, _signed(keys["current"][0])).status_code == 200
    new_key, new_jwk = _keypair("k-next")
    monkeypatch.setattr(identity, "_fetch_keys",
                        lambda team: {"k-next": jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(new_jwk))})
    tok = _signed(new_key, kid="k-next")
    assert _me(signin, tok).status_code == 401          # unknown id, and the set was fetched a moment ago
    identity._KEYS["at"] = time.time() - 120            # a minute later the set is fetched again
    assert _me(signin, tok).status_code == 200


def test_people_list_is_for_admins_and_records_visitors(signin, keys):
    anna = {"Cf-Access-Jwt-Assertion": _signed(keys["current"][0])}
    boss = {"Cf-Access-Jwt-Assertion": _signed(keys["current"][0], email="boss@example.org")}
    assert signin.get("/api/me", headers=anna).status_code == 200            # Anna's first visit
    assert signin.get("/api/people", headers=anna).status_code == 403        # not an admin
    r = signin.get("/api/people", headers=boss)
    assert r.status_code == 200
    by = {p["email"]: p for p in r.json()["people"]}
    assert set(by) == {"anna@example.org", "boss@example.org"}
    assert by["boss@example.org"]["admin"] and by["boss@example.org"]["admin_fixed"]
    assert by["anna@example.org"]["admin"] is False and by["anna@example.org"]["first_seen"]
    # name and admin right
    r = signin.put("/api/people/anna@example.org", headers=boss, json={"name": "Anna K.", "admin": True})
    assert r.status_code == 200 and r.json()["person"]["name"] == "Anna K."
    d = signin.get("/api/me", headers=anna).json()
    assert d["name"] == "Anna K." and d["admin"] is True
    assert signin.get("/api/people", headers=anna).status_code == 200
    # add someone before they ever sign in; bad addresses are refused
    assert signin.put("/api/people/New.Person@Example.org", headers=boss, json={}).json()["person"]["email"] == "new.person@example.org"
    assert signin.put("/api/people/not-an-address", headers=boss, json={}).status_code == 400
    # nobody can lock themself out, and the configured admin is not editable here
    assert signin.put("/api/people/boss@example.org", headers=boss, json={"admin": False}).status_code == 400
    assert signin.put("/api/people/anna@example.org", headers=anna, json={"blocked": True}).status_code == 400
    assert signin.put("/api/people/boss@example.org", headers=anna, json={"blocked": True}).status_code == 400
    assert signin.delete("/api/people/boss@example.org", headers=boss).status_code == 400


def test_a_blocked_person_is_refused_even_with_a_valid_token(signin, keys):
    anna = {"Cf-Access-Jwt-Assertion": _signed(keys["current"][0])}
    boss = {"Cf-Access-Jwt-Assertion": _signed(keys["current"][0], email="boss@example.org")}
    assert signin.get("/api/projects", headers=anna).status_code == 200
    assert signin.put("/api/people/anna@example.org", headers=boss, json={"blocked": True, "admin": True}).status_code == 200
    r = signin.get("/api/projects", headers=anna)
    assert r.status_code == 403 and "closed" in r.json()["detail"]
    signin.put("/api/people/anna@example.org", headers=boss, json={"blocked": False})
    assert signin.get("/api/projects", headers=anna).status_code == 200
    # removing only forgets: the proxy still admits her, so she is listed again
    assert signin.delete("/api/people/anna@example.org", headers=boss).json()["ok"] is True
    assert signin.get("/api/me", headers=anna).json()["admin"] is False
    assert "anna@example.org" in {p["email"] for p in signin.get("/api/people", headers=boss).json()["people"]}


def test_a_signed_in_person_is_caged_to_the_projects_folder(signin, keys, page_folder):
    anna = {"Cf-Access-Jwt-Assertion": _signed(keys["current"][0])}
    assert signin.get("/api/pages", params={"folder": str(page_folder)}, headers=anna).status_code == 403


def test_a_service_token_of_the_proxy_is_a_caller_without_admin(signin, keys):
    tok = _signed(keys["current"][0], email=None, common_name="abc123.access")
    d = _me(signin, tok).json()
    assert d["id"] == "service:abc123.access" and d["admin"] is False


def test_team_setting_accepts_a_name_or_a_domain(monkeypatch):
    monkeypatch.setenv("DEDUST_ACCESS_AUD", "x, y")
    for v in ("smoketeam", "https://smoketeam.cloudflareaccess.com", "smoketeam.cloudflareaccess.com/"):
        monkeypatch.setenv("DEDUST_ACCESS_TEAM", v)
        assert identity.team_domain() == TEAM
    assert identity.audiences() == ["x", "y"] and identity.enabled()
    monkeypatch.delenv("DEDUST_ACCESS_AUD")
    assert not identity.enabled()
