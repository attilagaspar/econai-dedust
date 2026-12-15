"""Record-level entity resolution (knowledge_base/13 §2, E3): candidates
for a record from its identity object, the three outcomes (same / new /
successor) written to the authority file and the head fragment, and the
batch with the bootstrap (mint unmatched). Throwaway `_smoke_` project and
a throwaway authority directory; nothing git-tracked is touched.
"""
import json
import shutil
import time
import uuid

import pytest
from PIL import Image

from app import server as srv
from app import record_resolve as rr
from app.pipeline import create_project, PROJECTS_ROOT

AUTH = "_smoke_firms.authority.json"


def _sh(label, x1, y1, x2, y2, **extra):
    d = {"label": label, "points": [[x1, y1], [x2, y2]], "group_id": None,
         "shape_type": "rectangle", "flags": {}}
    d.update(extra)
    return d


def _structured(**ident):
    return {"schema_name": "identity", "llm": ident, "data": ident, "edited": False, "model": "m", "ts": "t",
            "record": {"group_id": 0, "fragments": [], "n_fragments": 1}}


def _page(ann, stem, shapes, status="verified"):
    ann.mkdir(parents=True, exist_ok=True)
    (ann / f"{stem}.json").write_text(json.dumps({"version": "5.0.1", "flags": {"status": status}, "shapes": shapes,
                                                  "imagePath": f"{stem}.jpg", "imageWidth": 1000, "imageHeight": 800}),
                                      encoding="utf-8")
    Image.new("RGB", (1000, 800), "white").save(ann / f"{stem}.jpg")


def _rm(path):
    for _ in range(5):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            break
        time.sleep(0.3)


@pytest.fixture()
def auth_dir(tmp_path, monkeypatch):
    d = tmp_path / "authorities"; d.mkdir()
    (d / AUTH).write_text(json.dumps({
        "authority": "_smoke_firms", "version": "0.3", "entity_types": ["firm"],
        "id_scheme": {"prefix": "F", "width": 6},
        "normalize": {"strip_tokens": ["részvénytársaság", "r.-t.", "Actiengesellschaft"]},
        "slices_present": [], "counts": {}, "edges": [], "entities": [
            {"id": "F000001", "name": "Galántai takarékpénztár", "type": "firm",
             "aliases": [{"name": "Galántaer Sparcassa", "lang": "de", "source": "compass_1877"}],
             "xref": {}, "attrs": {"seat": "Galánta", "founded": 1873},
             "slices": [{"as_of": 1877, "source": "compass_1877", "type": "firm", "parent": None,
                         "name": "Galántai takarékpénztár", "attrs": {"seat": "Galánta", "founded": 1873},
                         "provenance": {"project": "compass_1877", "stem": "x1", "group_id": 71}, "seq": 71}]},
            {"id": "F000002", "name": "Galántai népbank", "type": "firm", "aliases": [], "xref": {},
             "attrs": {"seat": "Galánta", "founded": 1869}, "slices": []},
            {"id": "F000003", "name": "Pesti Hengermalom Részvénytársaság", "type": "firm", "aliases": [], "xref": {},
             "attrs": {"seat": "Budapest", "founded": 1839}, "slices": []},
        ]}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(srv, "AUTHORITIES_DIR", d)
    srv._AUTH_CACHE.clear(); srv._AUTH_META_CACHE.clear()
    return d


@pytest.fixture()
def project(auth_dir):
    name = f"_smoke_recr_{uuid.uuid4().hex[:6]}"
    create_project(name, "A", ["firm"])
    pd = PROJECTS_ROOT / name
    cfg = json.loads((pd / "config.json").read_text(encoding="utf-8"))
    cfg.update({"record_label": "firm", "layout_columns": "1", "record_authority": AUTH, "source_year": 1882})
    (pd / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    ann = pd / "annotations"
    _page(ann, "p1", [
        # record 1: the Galánta savings bank again, German name first, with seat + founding year
        _sh("firm", 100, 100, 900, 300, group_id=1, tesseract_output={"ocr_text": "71. Galantaer Sparcassa"},
            structured=_structured(serial_no=71, name_hu="Galántai takarékpénztár r.-t.", name_de="Galántaer Sparcassa",
                                   seat="Galánta", founded=1873, legal_form="részvénytársaság", capital_nominal=50000, currency="frt")),
        # record 2: no identity object, only text; nothing like it in the authority
        _sh("firm", 100, 350, 900, 500, group_id=2, tesseract_output={"ocr_text": "Promontori önsegélyző-egylet"}),
        # record 3: renamed mill — the human will declare it a successor of F000003
        _sh("firm", 100, 550, 900, 700, group_id=3,
            structured=_structured(name_hu="Budapesti Hengermalom Részvénytársaság", seat="Budapest", founded=1839)),
    ])
    try:
        yield name
    finally:
        _rm(pd)


def _auth(auth_dir):
    return json.loads((auth_dir / AUTH).read_text(encoding="utf-8"))


def _head(project, idx=0):
    return json.loads((PROJECTS_ROOT / project / "annotations" / "p1.json").read_text(encoding="utf-8"))["shapes"][idx]


def test_candidates_use_the_identity_object_and_boost_on_facts(client, project):
    r = client.get(f"/api/project/{project}/records/candidates", params={"gid": 1})
    assert r.status_code == 200, r.text
    d = r.json()
    assert [q[0] for q in d["queries"]] == ["Galántai takarékpénztár r.-t.", "Galántaer Sparcassa"]
    assert d["identity"]["seat"] == "Galánta" and d["source_year"] == 1882
    top = d["candidates"][0]
    assert top["id"] == "F000001" and top["score"] >= 90
    assert set(top["boost_why"]) == {"seat", "founded"} and top["boost"] == rr.BOOST_SEAT + rr.BOOST_FOUNDED
    assert top["facts"] == {"seat": "Galánta", "founded": 1873}
    assert top["last_slice"]["as_of"] == 1877 and top["crop"]["stem"] == "x1"
    # the other Galánta bank is there too, lower, with only the seat boost
    other = next(c for c in d["candidates"] if c["id"] == "F000002")
    assert other["boost_why"] == ["seat"] and other["ranked"] < top["ranked"]
    # a record without an identity object matches on its text
    d2 = client.get(f"/api/project/{project}/records/candidates", params={"gid": 2}).json()
    assert d2["identity"] == {} and d2["queries"] == [["Promontori önsegélyző-egylet", None]]


def test_a_keyword_searches_the_authority_instead_of_the_records_names(client, project):
    # record 2 has nothing to do with Galánta; the panel's search box still
    # lists the Galánta banks for it, with the same facts and crops
    d = client.get(f"/api/project/{project}/records/candidates", params={"gid": 2, "q": "Galánta"}).json()
    assert d["search"] == "Galánta" and d["queries"] == [["Galánta", "search"]]
    assert d["auto"] is None                       # no batch verdict against a keyword
    ids = [c["id"] for c in d["candidates"]]
    assert "F000001" in ids and "F000002" in ids
    top = next(c for c in d["candidates"] if c["id"] == "F000001")
    assert top["facts"]["seat"] == "Galánta" and top["crop"]["stem"] == "x1"
    # an entity id typed verbatim is found too
    d = client.get(f"/api/project/{project}/records/candidates", params={"gid": 2, "q": "F000002"}).json()
    assert [c["id"] for c in d["candidates"]][:1] == ["F000002"]
    # a blank keyword is the ordinary panel
    d = client.get(f"/api/project/{project}/records/candidates", params={"gid": 2, "q": "  "}).json()
    assert d["search"] is None and d["auto"] is not None


def test_same_writes_a_slice_and_the_printed_alias(client, project, auth_dir):
    r = client.post(f"/api/project/{project}/records/resolve",
                    json={"gid": 1, "outcome": "same", "entity_id": "F000001", "source": "human", "score": 95})
    assert r.status_code == 200, r.text
    assert r.json()["entity"] == {"id": "F000001", "name": "Galántai takarékpénztár"}
    e = next(x for x in _auth(auth_dir)["entities"] if x["id"] == "F000001")
    assert len(e["slices"]) == 2
    sl = e["slices"][1]
    assert sl["as_of"] == 1882 and sl["source"] == project and sl["seq"] == 71
    assert sl["provenance"] == {"project": project, "stem": "p1", "group_id": 1}
    assert sl["attrs"]["capital_nominal"] == 50000 and sl["attrs"]["legal_form"] == "részvénytársaság"
    assert {a["name"] for a in e["aliases"]} == {"Galántaer Sparcassa", "Galántai takarékpénztár r.-t."}
    assert _auth(auth_dir)["slices_present"] == [1877, 1882]
    a = _head(project)["authority"]
    assert a["id"] == "F000001" and a["outcome"] == "same" and a["source"] == "human" and a["record"] == {"group_id": 1}
    # re-running replaces the slice, never stacks it
    client.post(f"/api/project/{project}/records/resolve", json={"gid": 1, "outcome": "same", "entity_id": "F000001"})
    assert len(next(x for x in _auth(auth_dir)["entities"] if x["id"] == "F000001")["slices"]) == 2
    # the browser shows it
    rec = next(x for x in client.get(f"/api/project/{project}/records").json()["records"] if x["id"] == 1)
    assert rec["authority"]["id"] == "F000001" and rec["authority"]["outcome"] == "same"


def test_new_mints_from_the_record_and_successor_adds_an_edge(client, project, auth_dir):
    r = client.post(f"/api/project/{project}/records/resolve", json={"gid": 2, "outcome": "new"})
    assert r.status_code == 200, r.text
    assert r.json()["entity"]["id"] == "F000004" and r.json()["entity"]["name"] == "Promontori önsegélyző-egylet"
    e = next(x for x in _auth(auth_dir)["entities"] if x["id"] == "F000004")
    assert e["type"] == "firm" and e["slices"][0]["provenance"]["group_id"] == 2 and e["slices"][0]["seq"] == 2
    r = client.post(f"/api/project/{project}/records/resolve",
                    json={"gid": 3, "outcome": "successor", "entity_id": "F000003", "edge_type": "rename", "note": "moved seat"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["entity"]["id"] == "F000005" and d["edge"]["from"] == "F000003" and d["edge"]["type"] == "rename"
    auth = _auth(auth_dir)
    assert auth["edges"][0]["to"] == "F000005" and auth["edges"][0]["as_of"] == 1882 and auth["counts"]["edges"] == 1
    e5 = next(x for x in auth["entities"] if x["id"] == "F000005")
    assert e5["name"] == "Budapesti Hengermalom Részvénytársaság" and e5["attrs"] == {"founded": 1839, "seat": "Budapest"}
    a = _head(project, 2)["authority"]
    assert a["outcome"] == "successor" and a["edge"] == {"from": "F000003", "to": "F000005", "type": "rename"}
    # bad inputs
    assert client.post(f"/api/project/{project}/records/resolve",
                       json={"gid": 3, "outcome": "successor", "entity_id": "F000003", "edge_type": "duplicate_of"}).status_code == 400
    assert client.post(f"/api/project/{project}/records/resolve",
                       json={"gid": 3, "outcome": "same", "entity_id": "F999999"}).status_code == 400
    assert client.post(f"/api/project/{project}/records/resolve", json={"gid": 99, "outcome": "new"}).status_code == 404
    # clear drops the mark, keeps the file
    r = client.post(f"/api/project/{project}/records/resolve", json={"gid": 3, "outcome": "clear"})
    assert r.status_code == 200 and "authority" not in _head(project, 2)
    assert len(_auth(auth_dir)["entities"]) == 5


def test_batch_accepts_unambiguous_matches_and_bootstraps_the_rest(client, project, auth_dir):
    dry = client.post(f"/api/project/{project}/resolve-records", json={"dry_run": True, "accept_floor": 95}).json()
    assert dry["counts"] == {"same": 1, "new": 0, "unresolved": 2, "kept": 0}
    by = {i["id"]: i for i in dry["items"]}
    assert by[1]["decision"] == "same" and by[1]["best"]["id"] == "F000001"
    assert by[2]["decision"] == "unresolved"
    # "Budapesti Hengermalom" vs "Pesti Hengermalom", same seat and year: a strong
    # candidate, but the name itself changed — exactly the case the floor must
    # leave to a human (13 §5.4: a name change is a successor edge, never auto-same)
    assert by[3]["decision"] == "unresolved" and by[3]["best"]["id"] == "F000003"
    assert by[3]["best"]["score"] < 95          # whole-name score: a different name, not a near-miss
    assert len(_auth(auth_dir)["entities"]) == 3                                     # dry run wrote nothing
    # a human decision first: record 3 is a successor; the batch must keep it
    client.post(f"/api/project/{project}/records/resolve",
                json={"gid": 3, "outcome": "successor", "entity_id": "F000003", "edge_type": "rename"})
    d = client.post(f"/api/project/{project}/resolve-records",
                    json={"accept_floor": 95, "mint_unmatched": True}).json()
    assert d["counts"] == {"same": 1, "new": 1, "unresolved": 0, "kept": 1}
    auth = _auth(auth_dir)
    assert len(auth["entities"]) == 5
    assert _head(project, 0)["authority"]["source"] == "auto" and _head(project, 0)["authority"]["id"] == "F000001"
    assert _head(project, 1)["authority"]["outcome"] == "new"
    assert _head(project, 2)["authority"]["source"] == "human"
    # second run: everything kept; with overwrite, auto marks are re-decided, the human one still kept
    d2 = client.post(f"/api/project/{project}/resolve-records", json={"accept_floor": 95, "mint_unmatched": True}).json()
    assert d2["counts"]["kept"] == 3
    d3 = client.post(f"/api/project/{project}/resolve-records",
                     json={"accept_floor": 95, "overwrite": True, "dry_run": True}).json()
    assert d3["counts"]["kept"] == 1 and d3["counts"]["same"] == 2       # record 2 now matches its own entity


def test_project_without_a_record_authority_is_refused(client, project):
    client.patch(f"/api/project/{project}/config", json={"record_authority": ""})
    r = client.get(f"/api/project/{project}/records/candidates", params={"gid": 1})
    assert r.status_code == 400 and "record_authority" in r.text
    r = client.patch(f"/api/project/{project}/config", json={"record_authority": "nope.authority.json"})
    assert r.status_code == 400
    r = client.patch(f"/api/project/{project}/config", json={"record_authority": AUTH, "source_year": "1887"})
    assert r.status_code == 200
    ctx = client.get("/api/records/context", params={"folder": str(PROJECTS_ROOT / project / "annotations")}).json()
    assert ctx["record_authority"] == AUTH and ctx["source_year"] == 1887


def test_module_helpers():
    ident = {"name_hu": "A r.-t.", "name_de": "A A.-G.", "other_names": [{"name": "A Ltd", "lang": "en"}, "A & Co"]}
    assert rr.queries_for("ignored", ident) == [("A r.-t.", "hu"), ("A A.-G.", "de"), ("A Ltd", "en"), ("A & Co", None)]
    assert rr.queries_for("Fallback text", {}) == [("Fallback text", None)]
    assert rr.identity_of({"data": {"seat": "X", "founded": None, "other_names": []}}) == {"seat": "X"}
    assert rr.identity_of(None) == {}
    ent = {"attrs": {"seat": "Old"}, "slices": [{"attrs": {"seat": "New", "founded": "1873"}}]}
    assert rr.entity_facts(ent) == {"seat": "New", "founded": "1873"}
    b, why = rr.boost_for(ent, {"seat": "new", "founded": 1873})
    assert b == rr.BOOST_SEAT + rr.BOOST_FOUNDED and why == ["seat", "founded"]
    assert rr.boost_for(ent, {}) == (0.0, [])
    assert rr.display_name("txt", {"name_de": "D"}) == "D" and rr.display_name("txt", {}) == "txt"
    # a firm printed only in a third language (the 1877 "Aurora" in Naszód, Romanian)
    assert rr.display_name("", {"name_hu": None, "name_de": None,
                                "other_names": [{"name": "„Aurora“ societa de imprumutul", "lang": "ro"}]}) == "„Aurora“ societa de imprumutul"
    assert rr.display_name("", {"other_names": ["plain"]}) == "plain"


def test_facts_do_not_depend_on_the_order_the_sources_were_processed_in():
    """A firm observed in 1882 (Arad, founded 1868) and 1887 (Temesvar, founded
    1880 = the re-foundation). The 1884 volume is filled in afterwards: its
    slice is ADDED last. What is shown and what agrees must be the same
    whichever order the three slices sit in."""
    s82 = {"as_of": 1882, "source": "v1882", "attrs": {"seat": "Arad", "founded": "1868", "legal_form": "szov."}}
    s87 = {"as_of": 1887, "source": "v1887", "attrs": {"seat": "Temesvar", "founded": "1880", "legal_form": "r.-t."}}
    s84 = {"as_of": 1884, "source": "v1884", "attrs": {"seat": "Arad"}}
    in_order = {"attrs": {}, "slices": [s82, s84, s87]}
    filled_in = {"attrs": {}, "slices": [s82, s87, s84]}
    for ent in (in_order, filled_in):
        # the value shown is the one nearest in time to the volume being resolved
        assert rr.entity_facts(ent, 1892)["seat"] == "Temesvar"
        assert rr.entity_facts(ent, 1892)["founded"] == "1880"
        assert rr.entity_facts(ent, 1879)["seat"] == "Arad"
        assert rr.entity_facts(ent)["seat"] == "Temesvar"                     # no year given: the latest
        assert rr.slices_by_relevance(ent, 1892)[-1]["as_of"] == 1887
        assert rr.slices_by_relevance(ent, 1883)[-1]["as_of"] == 1882         # 1882 and 1884 are equally near: the earlier
        # a fact agrees when ANY observation agrees; the year is named when it is not the one shown
        assert rr.fact_agrees(rr.seats_agree, "Temesvar", ent, "seat", 1892) == (True, None)
        assert rr.fact_agrees(rr.seats_agree, "Arad", ent, "seat", 1892) == (True, 1884)
        assert rr.fact_agrees(rr.years_agree, 1868, ent, "founded", 1892) == (True, 1882)
        assert rr.fact_agrees(rr.seats_agree, "Pozsony", ent, "seat", 1892) == (False, None)
        assert rr.fact_agrees(rr.seats_agree, None, ent, "seat", 1892) == (None, None)
        assert rr.fact_agrees(rr.years_agree, 1868, {"attrs": {}, "slices": [s84]}, "founded", 1892) == (None, None)
        b, why = rr.boost_for(ent, {"seat": "Arad", "founded": 1880, "legal_form": "szov."}, 1892)
        assert b == rr.BOOST_SEAT + rr.BOOST_FOUNDED + rr.BOOST_FORM
        assert why == ["seat (as in 1884)", "founded", "legal_form (as in 1882)"]
    # the candidate list says the same for both orders
    for ent in (in_order, filled_in):
        e = {"id": "F1", "name": "Aradi bank", **ent}
        c = rr.merge_candidates([("Aradi bank", "hu", [{"id": "F1", "score": 100.0, "matched": "Aradi bank"}])],
                                {"F1": e}, {"seat": "Arad", "founded": 1868}, as_of=1892)[0]
        assert c["facts"]["seat"] == "Temesvar" and c["last_slice"]["as_of"] == 1887
        assert c["seat_agree"] is True and c["seat_agree_as_of"] == 1884
        assert c["year_agree"] is True and c["year_agree_as_of"] == 1882
        assert rr.decide3([c])[0] == "same"


def test_bootstrap_never_matches_records_of_the_same_source(client, project, auth_dir):
    """A directory lists a firm once: within one source every record is a new
    entity, however similar the names — and the dry run says the same."""
    # start from an empty authority, like a first volume
    data = _auth(auth_dir); data["entities"] = []; data["slices_present"] = []
    (auth_dir / AUTH).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    srv._AUTH_CACHE.clear()
    ann = PROJECTS_ROOT / project / "annotations"
    _page(ann, "p2", [   # two near-identical generic names on one more page
        _sh("firm", 100, 100, 900, 300, group_id=4, structured=_structured(name_hu="Pesti magyar kereskedelmi bank", seat="Budapest")),
        _sh("firm", 100, 350, 900, 600, group_id=5, structured=_structured(name_hu="Pesti magyar kereskedelmi bank", seat="Budapest")),
    ])
    dry = client.post(f"/api/project/{project}/resolve-records", json={"dry_run": True, "mint_unmatched": True, "accept_floor": 85}).json()
    assert dry["counts"] == {"same": 0, "new": 5, "unresolved": 0, "kept": 0}
    real = client.post(f"/api/project/{project}/resolve-records", json={"mint_unmatched": True, "accept_floor": 85}).json()
    assert real["counts"] == dry["counts"]
    assert len(_auth(auth_dir)["entities"]) == 5
    # re-running with overwrite keeps every record on its own entity (its own slice is not "another record")
    again = client.post(f"/api/project/{project}/resolve-records", json={"dry_run": True, "overwrite": True, "accept_floor": 85}).json()
    assert again["counts"]["same"] == 5 and again["counts"]["new"] == 0
    by = {i["id"]: i for i in again["items"]}
    assert by[4]["best"]["id"] != by[5]["best"]["id"]


def test_sharing_a_generic_word_is_not_a_match(client, project, auth_dir):
    ann = PROJECTS_ROOT / project / "annotations"
    _page(ann, "p2", [_sh("firm", 100, 100, 900, 300, group_id=4,
                          structured=_structured(name_hu="Első magyar iparbank", name_de="Erste ungarische Gewerbebank"))])
    data = _auth(auth_dir)
    data["entities"].append({"id": "F000009", "name": "Pesti magyar kereskedelmi bank", "type": "firm",
                             "aliases": [{"name": "Pester ungarische Commercial-Bank", "lang": "de"}], "xref": {}, "attrs": {}, "slices": []})
    (auth_dir / AUTH).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8"); srv._AUTH_CACHE.clear()
    d = client.get(f"/api/project/{project}/records/candidates", params={"gid": 4}).json()
    bank = next((c for c in d["candidates"] if c["id"] == "F000009"), None)
    assert bank is None or bank["score"] < 70, bank
    assert srv._auth_whole_name_score("Galántai takarékpénztár r.-t.", "Galántai takarékpénztár", srv._load_authority(AUTH)) == 100.0


# ── the rarity-weighted name score and the decision tiers (E4) ──────────────

def _idx_with(names):
    """A throwaway index whose idf comes from `names` (as the real index does)."""
    import math
    df = {}
    keys = [srv._auth_fold(n) for n in names]
    for k in keys:
        for t in set(k.split()):
            df[t] = df.get(t, 0) + 1
    n = len(keys)
    return {"strip": set(), "fold_phrases": (("reszvenytarsasag",), ("r", "t")),
            "idf": {t: math.log((n + 1) / (d + 1)) + 1.0 for t, d in df.items()},
            "idf_unknown": math.log(n + 1) + 1.0}


def test_weighted_name_score_on_the_real_failure_pairs():
    # 40 savings banks named "<town>i takarékpénztár": the generic word is worth little
    towns = ["Adonyi", "Baáni", "Paksi", "Krassói", "Sárvári", "Győri", "Gyergyói", "Deési", "Bártfai",
             "Esztergomi", "Érsekujvári"] + [f"T{i}i" for i in range(30)]
    idx = _idx_with([f"{t} takarékpénztár" for t in towns] + ["Esztergomi takarék- és hitelintézet",
                                                               "Érsekujvári takarék- és hitelintézet"])
    sc = lambda a, b: srv._auth_whole_name_score(a, b, idx)
    assert sc("Adonyi takarékpénztár részvénytársaság", "Baáni takarékpénztár részvénytársaság") < 40
    assert sc("Krassói takarékpénztár", "Paksi takarékpénztár") < 40
    assert sc("Gyergyói első takarékpénztár", "Győri első takarékpénztár") < 60
    # the two towns differ, the three other words are common in the real
    # authority; in this small synthetic index they are rarer, so the score
    # only has to fall below the GOOD tier — the seat then decides (Budapest
    # vs Érsekujvár → open)
    assert sc("Esztergomi takarék- és hitelintézet", "Érsekujvári takarék- és hitelintézet") < 85
    # spelling / accent variants of the same town stay near-certain
    assert sc("Bartfai takarékpénztár", "Bártfai takarékpénztár") == 100
    assert sc("Déési takarékpénztár", "Deési takarékpénztár") == 100
    assert sc("Cscaczai takarékpénztár", "Csaczai takarékpénztár") >= 85
    assert sc("Adonyi takarékpénztár r.-t.", "Adonyi takarékpénztár") == 100
    # compounds written together or apart
    assert sc("Marmarosszigeti takarékpénztár", "Marmaros-Szigeti takarékpénztár") >= 95
    assert sc("Krasznamegyei takarékpénztár", "Kraszna megyei takarékpénztár") >= 95


def test_whole_name_search_scores_every_spelling_of_every_entity(auth_dir):
    # many firms share the generic word; one is known under two spellings
    towns = ["Adonyi", "Baáni", "Paksi", "Krassói", "Sárvári", "Győri", "Gyergyói", "Deési", "Bártfai",
             "Esztergomi", "Érsekujvári", "Dárdai", "Csepregi", "Ráckevei", "Orosházi"] + [f"T{i}falvi" for i in range(150)]
    data = json.loads((auth_dir / AUTH).read_text(encoding="utf-8"))
    ents = [{"id": f"F{100 + i:06d}", "name": f"{t} takarékpénztár", "type": "firm", "aliases": [], "xref": {},
             "attrs": {}, "slices": []} for i, t in enumerate(towns)]
    ents += [{"id": "F000900", "name": "Orosházi központi takarékpénztár", "type": "firm", "aliases": [], "xref": {}, "attrs": {}, "slices": []},
             {"id": "F000901", "name": "Csepregi takarékpénztár részvénytársaság", "type": "firm", "xref": {}, "attrs": {}, "slices": [],
              "aliases": [{"name": "Répce vidéki takarékpénztár", "lang": "hu", "source": "compass_1882"}]},
             {"id": "F000902", "name": "Ráckezvei népbank-szövetkezet", "type": "firm", "aliases": [], "xref": {}, "attrs": {}, "slices": []},
             # merged into F000901: its names count for the survivor
             {"id": "F000903", "name": "Répczevidéki takarékpénztár Csepreg", "type": "firm", "aliases": [], "xref": {}, "attrs": {}, "slices": []}]
    data["entities"] += ents
    data["edges"].append({"from": "F000903", "to": "F000901", "type": "duplicate_of"})
    (auth_dir / AUTH).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8"); srv._AUTH_CACHE.clear()
    index = srv._load_authority(AUTH)
    canon = index["canonical"]

    def every_key(q, k):
        best = {}
        for c in index["pool_all"]:
            s = srv._auth_whole_name_score(q, c["raw"], index)
            cid = canon.get(c["id"], c["id"])
            if s >= srv._AUTH_NAMES_MIN and s > best.get(cid, -1.0):
                best[cid] = s
        return sorted(best.items(), key=lambda kv: -kv[1])[:k]

    queries = ["Répczvidéki takarékpénztár Csepregen", "Ráczkevei népbank mint szövetkezet", "Orosházi takarékpénztár",
               "Takarékpénztár", "Marmarosszigeti takarékpénztár", "Galántaer Sparcassa", "T7falvi takarék pénztár",
               "Pesti Henger-Malom", "Krasso i takarékpénztár r.-t.", "Csepregi", "xyz", ""]
    for q in queries:
        got = srv._authority_match_names(q, 500, AUTH)
        assert sorted((c["id"], c["score"]) for c in got) == sorted(every_key(q, 500)), q
        assert [c["score"] for c in got] == sorted((c["score"] for c in got), reverse=True)
    top = srv._authority_match_names("Répczvidéki takarékpénztár Csepregen", 3, AUTH)[0]
    assert top["id"] == "F000901" and top["score"] >= 70, top      # found through the merged spelling, as the survivor
    top = srv._authority_match_names("Répce-vidéki takarékpénztár", 3, AUTH)[0]
    assert (top["id"], top["score"], top["matched"]) == ("F000901", 100.0, "Répce vidéki takarékpénztár")   # an alias counts
    assert srv._authority_match_names("Ráczkevei népbank mint szövetkezet", 3, AUTH)[0]["id"] == "F000902"
    assert len(srv._authority_match_names("Takarékpénztár", 5, AUTH)) == 5
    # a name added to the pool while a batch runs is found at once
    e = {"id": "F000950", "name": "Nagy-Szent-Miklósi népbank", "type": "firm", "aliases": [], "xref": {}, "attrs": {}, "slices": []}
    srv._auth_index_add_entity(index, data, e)
    assert srv._authority_match_names("Nagyszentmiklósi népbank", 3, AUTH)[0]["id"] == "F000950"
    for q in queries + ["Nagyszentmiklósi népbank"]:
        got = srv._authority_match_names(q, 500, AUTH)
        assert sorted((c["id"], c["score"]) for c in got) == sorted(every_key(q, 500)), q


def test_a_record_finds_its_entity_by_a_spelling_the_rough_search_passes_over(client, project, auth_dir):
    ann = PROJECTS_ROOT / project / "annotations"
    _page(ann, "p2", [_sh("firm", 100, 100, 900, 300, group_id=4,
                          structured=_structured(name_hu="Répczvidéki takarékpénztár Csepregen", seat="Csepreg", founded=1872))])
    data = _auth(auth_dir)
    data["entities"] += [{"id": f"F{100 + i:06d}", "name": f"T{i}falvi takarékpénztár", "type": "firm", "aliases": [],
                          "xref": {}, "attrs": {}, "slices": []} for i in range(150)]
    data["entities"].append({"id": "F000901", "name": "Répce vidéki takarékpénztár", "type": "firm", "aliases": [], "xref": {},
                             "attrs": {"seat": "Csepreg", "founded": 1872}, "slices": []})
    (auth_dir / AUTH).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8"); srv._AUTH_CACHE.clear()
    d = client.get(f"/api/project/{project}/records/candidates", params={"gid": 4}).json()
    assert d["candidates"][0]["id"] == "F000901" and d["candidates"][0]["score"] >= 70, d["candidates"][:2]


def test_seat_and_year_agreement_are_lenient_but_not_blind():
    assert rr.seats_agree("Bártfa", "Bartfa") is True
    assert rr.seats_agree("B.-Csaba", "Békés-Csaba") is True
    assert rr.seats_agree("Gyergyó-Szent-Miklós", "Gyergyó") is True
    assert rr.seats_agree("Budapest", "Érsekujvár") is False
    assert rr.seats_agree("Győr", "Gyergyó-Szent-Miklós") is False
    assert rr.seats_agree(None, "Győr") is None
    assert rr.years_agree(1873, "1873") is True and rr.years_agree(1873, 1874) is False and rr.years_agree(None, 1) is None


def test_decision_tiers():
    def c(score, seat, year, ranked=None):
        return {"id": "F1", "score": score, "ranked": ranked if ranked is not None else score,
                "seat_agree": seat, "year_agree": year}
    assert rr.decide([])[0] == "open"
    assert rr.decide([c(100, False, False)])[0] == "open"          # sure name, both facts contradict
    assert rr.decide([c(100, False, None)])[0] == "same"           # sure name, one fact unknown
    assert rr.decide([c(88, True, True)])[0] == "same"             # good name, nothing contradicts
    assert rr.decide([c(88, False, True)])[0] == "open"            # good name, seat contradicts
    assert rr.decide([c(78, True, True)])[0] == "same"             # weak name corroborated
    assert rr.decide([c(78, True, None)])[0] == "open"             # weak name, year unknown
    assert rr.decide([c(60, True, True)])[0] == "open"             # too different
    assert rr.decide([c(40, False, False), {"id": "F2", "score": 39, "ranked": 39}])[1] == "name too different"  # not "ambiguous"
    assert rr.decide([c(90, True, True, ranked=112), {"id": "F2", "score": 89, "ranked": 110}])[0] == "open"   # ambiguous
    # a clear name is not clouded by a boosted runner-up (Székesfehérvár: 100 vs 84 on the name)
    assert rr.decide([c(100, False, False, ranked=107), {"id": "F2", "score": 84, "ranked": 103}])[0] == "open"  # both facts contradict
    assert rr.decide([c(100, True, None, ranked=112), {"id": "F2", "score": 84, "ranked": 109}])[0] == "same"
    # held back = open, but the best candidate may still be the same entity
    assert rr.decide3([]) == ("open", "no candidate", False)
    assert rr.decide3([c(60, True, True)])[2] is False               # too different: a new entity
    assert rr.decide3([c(100, False, False)])[2] is True             # sure name, facts contradict
    assert rr.decide3([c(88, False, True)])[2] is True               # good name, seat contradicts
    assert rr.decide3([c(78, True, None)])[2] is True                # weak name, not corroborated
    assert rr.decide3([c(90, True, True, ranked=112), {"id": "F2", "score": 89, "ranked": 110}])[2] is True   # ambiguous
    assert rr.decide3([c(88, True, True)]) == ("same", "good name, no fact contradicts", False)
    assert rr.decide3([dict(c(100, True, True), court_agree=False)])[2] is False   # another court: another entry
    # ranked first on its facts with too different a name, before one with a close name: a question, not a new entity
    assert rr.decide3([c(58, True, True, ranked=80), {"id": "F2", "score": 73, "ranked": 73}]) == (
        "open", "name too different, but another candidate has a close name", True)
    assert rr.decide3([c(58, True, True, ranked=80), {"id": "F2", "score": 66, "ranked": 66}])[2] is False
    assert rr.decide3([c(58, True, True, ranked=80), {"id": "F2", "score": 73, "ranked": 73, "court_agree": False}])[2] is False


def test_mint_unmatched_leaves_a_held_back_candidate_open(client, project, auth_dir):
    """Mint unmatched makes new entities of records with no plausible
    candidate only. A record whose candidate was held back (here: the same
    name, but seat and founding year both contradict) stays unresolved, in the dry run and in
    the real run alike, and nothing is minted for it."""
    ann = PROJECTS_ROOT / project / "annotations"
    _page(ann, "p2", [_sh("firm", 100, 100, 900, 300, group_id=4,
                          structured=_structured(name_hu="Galántai népbank", seat="Pozsony", founded=1880))])
    body = {"mint_unmatched": True, "accept_floor": 85, "record_ids": [2, 4]}
    dry = client.post(f"/api/project/{project}/resolve-records", json={**body, "dry_run": True}).json()
    assert dry["counts"] == {"same": 0, "new": 1, "unresolved": 1, "kept": 0}
    real = client.post(f"/api/project/{project}/resolve-records", json=body).json()
    assert real["counts"] == dry["counts"]
    by = {i["id"]: i for i in real["items"]}
    assert by[2]["decision"] == "new"                                   # nothing like it: minted
    assert by[4]["decision"] == "unresolved" and by[4]["entity"] is None
    assert by[4]["best"]["id"] == "F000002" and "possible match, not minted" in by[4]["reason"]
    assert len(_auth(auth_dir)["entities"]) == 4                        # one mint, not two
    p2 = json.loads((ann / "p2.json").read_text(encoding="utf-8"))
    assert "authority" not in p2["shapes"][0]                           # still open in the browser


def test_undo_takes_back_the_automatic_run_and_keeps_human_decisions(client, project, auth_dir):
    """The undo removes what the automatic run wrote (marks, slices, the
    aliases it added, the entities it minted) and nothing else: the
    authority's entities and edges are again what they were before the
    run, the human decision stays, and a removed id is not given out again."""
    ann = PROJECTS_ROOT / project / "annotations"
    client.post(f"/api/project/{project}/records/resolve",
                json={"gid": 3, "outcome": "successor", "entity_id": "F000003", "edge_type": "rename"})
    before = _auth(auth_dir)                                            # human work done, no automatic run yet
    d = client.post(f"/api/project/{project}/resolve-records", json={"accept_floor": 95, "mint_unmatched": True}).json()
    assert d["counts"] == {"same": 1, "new": 1, "unresolved": 0, "kept": 1}
    after = _auth(auth_dir)
    n_alias = (sum(1 for e in after["entities"] for a in e["aliases"] if a.get("source") == project)
               - sum(1 for e in before["entities"] for a in e["aliases"] if a.get("source") == project))
    assert n_alias >= 1 and len(after["entities"]) == 5
    want = {"marks": 2, "slices": 2, "aliases": n_alias, "entities": 1, "human_marks": 1,
            "kept_linked": 0, "entities_kept_in_use": 0, "slices_missing": 0, "orphan_slices": 0}
    dry = client.post(f"/api/project/{project}/resolve-records/undo", json={}).json()       # dry run is the default
    assert dry["dry_run"] is True and dry["counts"] == want and dry["pages"] == 1
    assert _auth(auth_dir) == after and "authority" in _head(project, 0)                    # nothing written
    assert not list((PROJECTS_ROOT / project / "intermediate").glob("resolve_undo_*.zip"))
    r = client.post(f"/api/project/{project}/resolve-records/undo", json={"dry_run": False})
    assert r.status_code == 200, r.text
    real = r.json()
    assert real["counts"] == want
    now = _auth(auth_dir)
    assert now["entities"] == before["entities"] and now["edges"] == before["edges"]
    assert now["counts"]["entities"] == 4 and now["id_scheme"]["last"] == 5
    assert "authority" not in _head(project, 0) and "authority" not in _head(project, 1)
    assert _head(project, 2)["authority"]["source"] == "human"                              # the person's decision stays
    import zipfile
    with zipfile.ZipFile(PROJECTS_ROOT / project / real["snapshot"]) as z:                  # the earlier state is kept
        assert sorted(z.namelist()) == ["annotations/p1.json", f"authorities/{AUTH}"]
        assert json.loads(z.read(f"authorities/{AUTH}"))["entities"] == after["entities"]
        assert "authority" in json.loads(z.read("annotations/p1.json"))["shapes"][0]
    # a second undo finds nothing; the run can be made again and mints a fresh id
    again = client.post(f"/api/project/{project}/resolve-records/undo", json={"dry_run": False}).json()
    assert again["counts"]["marks"] == 0 and again["counts"]["entities"] == 0 and "snapshot" not in again
    d2 = client.post(f"/api/project/{project}/resolve-records", json={"accept_floor": 95, "mint_unmatched": True}).json()
    assert d2["counts"] == d["counts"]
    assert json.loads((ann / "p1.json").read_text(encoding="utf-8"))["shapes"][1]["authority"]["id"] == "F000006"


def test_undo_leaves_what_a_person_or_another_source_built_on():
    def sl(project, stem, gid):
        return {"as_of": 1887, "source": project, "provenance": {"project": project, "stem": stem, "group_id": gid}}
    data = {"id_scheme": {"prefix": "F", "width": 6}, "edges": [{"from": "F000003", "to": "F000001", "type": "duplicate_of"}],
            "entities": [
                {"id": "F000001", "name": "old", "aliases": [{"name": "o", "source": "y1"}, {"name": "o2", "source": "y2"}],
                 "slices": [sl("y1", "a", 1), sl("y2", "p1", 1), sl("y2", "p9", 4)]},      # p9/4: no mark points at it
                {"id": "F000002", "name": "minted, then matched by a later source", "aliases": [{"name": "m", "source": "y2"}],
                 "slices": [sl("y2", "p1", 2), sl("y3", "q", 7)]},
                {"id": "F000003", "name": "minted, then merged by a person", "aliases": [], "slices": [sl("y2", "p1", 3)]},
                {"id": "F000004", "name": "minted, untouched", "aliases": [{"name": "u", "source": "y2"}], "slices": [sl("y2", "p2", 1)]},
            ]}
    auto = [{"stem": "p1", "idx": 0, "id": "F000001", "outcome": "same", "group_id": 1},
            {"stem": "p1", "idx": 1, "id": "F000002", "outcome": "new", "group_id": 2},
            {"stem": "p1", "idx": 2, "id": "F000003", "outcome": "new", "group_id": 3},
            {"stem": "p2", "idx": 0, "id": "F000004", "outcome": "new", "group_id": 1}]
    res = rr.undo_auto(data, "y2", auto, [])
    assert res["counts"] == {"marks": 3, "slices": 3, "aliases": 2, "entities": 1, "human_marks": 0, "kept_linked": 1,
                             "entities_kept_in_use": 1, "slices_missing": 0, "orphan_slices": 1}
    assert [m["id"] for m in res["kept_linked"]] == ["F000003"] and len(res["undone"]) == 3
    by = {e["id"]: e for e in data["entities"]}
    assert sorted(by) == ["F000001", "F000002", "F000003"] and data["id_scheme"]["last"] == 4
    assert [s["source"] for s in by["F000001"]["slices"]] == ["y1", "y2"]      # the unmarked y2 slice stays, so its aliases stay
    assert len(by["F000001"]["aliases"]) == 2
    assert [s["source"] for s in by["F000002"]["slices"]] == ["y3"] and by["F000002"]["aliases"] == []
    assert len(by["F000003"]["slices"]) == 1                                    # merged by a person: left whole
    # nothing changes on a second pass
    res2 = rr.undo_auto(data, "y2", [m for m in auto if m["id"] == "F000003"], [])
    assert res2["counts"]["slices"] == 0 and res2["counts"]["entities"] == 0 and res2["counts"]["kept_linked"] == 1


def test_a_merged_group_is_one_candidate_with_the_slices_of_both(client, project, auth_dir):
    """duplicate_of (13 §5.3): the survivor is offered once with the merged
    entity's slices, names and facts folded in; and a slice from this
    source on EITHER half excludes the survivor (a directory lists a firm
    once), so a record cannot be matched to the other half of a merge."""
    auth = _auth(auth_dir)
    auth["entities"].append({"id": "F000004", "name": "Galánta és vidéke takarékpénztár", "type": "firm",
                             "aliases": [{"name": "Galanthaer Sparkasse", "lang": "de"}], "xref": {},
                             "attrs": {"seat": "Galánta", "legal_form": "részvénytársaság"},
                             "slices": [{"as_of": 1880, "source": "compass_1880", "type": "firm", "name": "Galánta és vidéke takarékpénztár",
                                         "provenance": {"project": "compass_1880", "stem": "y", "group_id": 5}}]})
    auth["edges"].append({"from": "F000004", "to": "F000001", "type": "duplicate_of", "as_of": None, "source": "human"})
    (auth_dir / AUTH).write_text(json.dumps(auth, ensure_ascii=False), encoding="utf-8")
    srv._AUTH_CACHE.clear()
    d = client.get(f"/api/project/{project}/records/candidates", params={"gid": 1}).json()
    ids = [c["id"] for c in d["candidates"]]
    assert "F000001" in ids and "F000004" not in ids                      # once, as the survivor
    top = next(c for c in d["candidates"] if c["id"] == "F000001")
    assert top["merged_from"] == ["F000004"] and top["n_slices"] == 2
    assert top["last_slice"]["as_of"] == 1880 and top["first_seen"] == 1877
    assert "Galánta és vidéke takarékpénztár" in top["aliases"] and "Galanthaer Sparkasse" in top["aliases"]
    assert top["facts"].get("legal_form") == "részvénytársaság"            # filled from the merged half
    assert rr.merged_entity({"a": {"id": "a", "name": "A", "slices": []}}, {}, "a") == {"id": "a", "name": "A", "slices": []}
    # the merged half holds a slice from THIS source: the survivor is excluded for another record
    auth = _auth(auth_dir)
    auth["entities"][3]["slices"].append({"as_of": 1882, "source": project, "type": "firm", "name": "x",
                                          "provenance": {"project": project, "stem": "p1", "group_id": 99}})
    (auth_dir / AUTH).write_text(json.dumps(auth, ensure_ascii=False), encoding="utf-8")
    srv._AUTH_CACHE.clear()
    d = client.get(f"/api/project/{project}/records/candidates", params={"gid": 1}).json()
    assert "F000001" not in [c["id"] for c in d["candidates"]]
    d = client.get(f"/api/project/{project}/records/candidates", params={"gid": 1, "q": "Galánta"}).json()
    assert [c["id"] for c in d["candidates"]] == ["F000002"]
    # a record marked with the merged id reports the survivor as its canonical entity
    client.post(f"/api/project/{project}/records/resolve", json={"gid": 2, "outcome": "same", "entity_id": "F000004", "source": "human"})
    assert _head(project, 1)["authority"]["id"] == "F000001"               # same resolves to the survivor on write
    d = client.get(f"/api/project/{project}/records/candidates", params={"gid": 2}).json()
    assert d["current"]["id"] == "F000001" and d["current"]["canonical_id"] == "F000001"


def test_founded_after_the_candidate_was_seen_is_flagged_not_vetoed(client, project, auth_dir):
    """A founding year later than the candidate's first listing is shown
    (re-foundation or legal-form change) but is evidence, not a veto: with
    the name unchanged the tiers may still say same (13 §5.4)."""
    ann = PROJECTS_ROOT / project / "annotations"
    _page(ann, "p2", [_sh("firm", 100, 100, 900, 300, group_id=4,
                          structured=_structured(name_hu="Galántai takarékpénztár", seat="Galánta", founded=1879))])
    d = client.get(f"/api/project/{project}/records/candidates", params={"gid": 4}).json()
    top = d["candidates"][0]
    assert top["id"] == "F000001" and top["score"] >= 95            # the name is a perfect match
    assert top["first_seen"] == 1877 and top["founded_after_seen"] is True
    assert top["year_agree"] is False and top["seat_agree"] is True
    assert d["auto"]["verdict"] == "same"                             # sure name, one fact contradicts: still same
    b = client.post(f"/api/project/{project}/resolve-records", json={"record_ids": [4], "dry_run": True}).json()
    assert b["items"][0]["decision"] == "same"
    assert rr.founded_after_seen({"founded": 1879}, {"slices": [{"as_of": 1877}, {"as_of": 1882}]}) is True
    assert rr.founded_after_seen({"founded": 1870}, {"slices": [{"as_of": 1877}]}) is False
    assert rr.founded_after_seen({}, {"slices": [{"as_of": 1877}]}) is None


def test_a_decision_by_hand_carries_who_made_it(project, auth_dir, monkeypatch):
    """Phase B step 2: behind the guard a record decision made by a person
    is stamped with the caller (here the shared key); an automatic one is not."""
    from fastapi.testclient import TestClient
    monkeypatch.setenv("ECONAI_TOKEN", "tok")
    c = TestClient(srv.app)
    h = {"Authorization": "Bearer tok"}
    r = c.post(f"/api/project/{project}/records/resolve", headers=h, json={"gid": 2, "outcome": "new"})
    assert r.status_code == 200 and r.json()["mark"]["by"] == "shared-key"
    r = c.post(f"/api/project/{project}/records/resolve", headers=h,
               json={"gid": 1, "outcome": "same", "entity_id": "F000001", "source": "auto"})
    assert r.status_code == 200 and "by" not in r.json()["mark"]


# ── express mode: undo of one decision, candidates for several records ─────

def _undo(client, project, gid):
    return client.post(f"/api/project/{project}/records/undo-decision", json={"gid": gid})


def test_undo_of_one_decision_removes_what_it_wrote(client, project, auth_dir):
    before = _auth(auth_dir)
    # same: the slice and the printed name go, the mark goes
    client.post(f"/api/project/{project}/records/resolve", json={"gid": 1, "outcome": "same", "entity_id": "F000001"})
    r = _undo(client, project, 1)
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "same" and r.json()["counts"]["slices"] == 1
    e = next(x for x in _auth(auth_dir)["entities"] if x["id"] == "F000001")
    assert e["slices"] == before["entities"][0]["slices"] and e["aliases"] == before["entities"][0]["aliases"]
    assert "authority" not in _head(project)
    assert _undo(client, project, 1).status_code == 409            # nothing left to take back
    # new: the entity it made goes, and its id is not given out again
    assert client.post(f"/api/project/{project}/records/resolve", json={"gid": 2, "outcome": "new"}).json()["entity"]["id"] == "F000004"
    assert _undo(client, project, 2).status_code == 200
    assert [x["id"] for x in _auth(auth_dir)["entities"]] == ["F000001", "F000002", "F000003"]
    assert "authority" not in _head(project, 1)
    assert client.post(f"/api/project/{project}/records/resolve", json={"gid": 2, "outcome": "new"}).json()["entity"]["id"] == "F000005"
    # successor: the entity and the edge go
    d = client.post(f"/api/project/{project}/records/resolve",
                    json={"gid": 3, "outcome": "successor", "entity_id": "F000003", "edge_type": "successor"}).json()
    assert d["entity"]["id"] == "F000006" and len(_auth(auth_dir)["edges"]) == 1
    r = _undo(client, project, 3)
    assert r.status_code == 200 and r.json()["edge"]["from"] == "F000003"
    auth = _auth(auth_dir)
    assert auth["edges"] == [] and auth["counts"]["edges"] == 0 and "F000006" not in [x["id"] for x in auth["entities"]]
    assert "authority" not in _head(project, 2)
    assert _undo(client, project, 99).status_code == 404


def test_undo_of_one_decision_is_refused_when_something_rests_on_it(client, project, auth_dir):
    # record 2 becomes a new entity, record 3 its successor: the first can no longer be taken back
    client.post(f"/api/project/{project}/records/resolve", json={"gid": 2, "outcome": "new"})
    client.post(f"/api/project/{project}/records/resolve",
                json={"gid": 3, "outcome": "successor", "entity_id": "F000004", "edge_type": "rename"})
    snap = _auth(auth_dir)
    r = _undo(client, project, 2)
    assert r.status_code == 409 and "linked" in r.json()["detail"]
    assert _auth(auth_dir) == snap and _head(project, 1)["authority"]["id"] == "F000004"
    # in the order they were made, backwards, both go
    assert _undo(client, project, 3).status_code == 200
    assert _undo(client, project, 2).status_code == 200
    auth = _auth(auth_dir)
    assert auth["edges"] == [] and len(auth["entities"]) == 3


def test_undo_one_leaves_an_entity_that_holds_another_records_listing():
    data = {"entities": [{"id": "F000004", "name": "X", "aliases": [], "slices": [
        {"as_of": 1882, "source": "p82", "provenance": {"project": "p82", "stem": "p1", "group_id": 2}},
        {"as_of": 1887, "source": "p87", "provenance": {"project": "p87", "stem": "p9", "group_id": 5}}]}], "edges": []}
    snap = json.loads(json.dumps(data))
    res = rr.undo_one(data, "p82", {"stem": "p1", "idx": 0, "id": "F000004", "outcome": "new", "group_id": 2})
    assert res["refused"] and "p87" in res["refused"] and data == snap
    # the later record's own decision (same) can be taken back: only its listing goes
    res = rr.undo_one(data, "p87", {"stem": "p9", "idx": 0, "id": "F000004", "outcome": "same", "group_id": 5})
    assert res["refused"] is None and [s["source"] for s in data["entities"][0]["slices"]] == ["p82"]


def test_a_successor_of_several_entities_is_one_entity_with_an_edge_from_each(client, project, auth_dir):
    url = f"/api/project/{project}/records/resolve"
    # entity_ids belongs to successor only, and every id must exist
    assert client.post(url, json={"gid": 3, "outcome": "new", "entity_ids": ["F000001"]}).status_code == 400
    assert client.post(url, json={"gid": 3, "outcome": "successor", "entity_ids": [], "edge_type": "successor"}).status_code == 400
    r = client.post(url, json={"gid": 3, "outcome": "successor", "entity_ids": ["F000001", "F00XXXX"], "edge_type": "successor"})
    assert r.status_code == 400 and "F00XXXX" in r.json()["detail"]
    assert len(_auth(auth_dir)["entities"]) == 3 and _auth(auth_dir)["edges"] == []
    # two origin firms (one named twice): one new entity, two edges, both on the mark
    r = client.post(url, json={"gid": 3, "outcome": "successor", "entity_id": "F000001",
                               "entity_ids": ["F000001", "F000003", "F000001"], "edge_type": "successor"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["entity"]["id"] == "F000004" and [e["from"] for e in d["edges"]] == ["F000001", "F000003"]
    auth = _auth(auth_dir)
    assert [(e["from"], e["to"], e["type"]) for e in auth["edges"]] == [("F000001", "F000004", "successor"),
                                                                       ("F000003", "F000004", "successor")]
    m = _head(project, 2)["authority"]
    assert m["outcome"] == "successor" and m["edge"]["from"] == "F000001"
    assert [e["from"] for e in m["edges"]] == ["F000001", "F000003"]
    # taken back as one decision: the entity and both edges go
    r = _undo(client, project, 3)
    assert r.status_code == 200 and [e["from"] for e in r.json()["edges"]] == ["F000001", "F000003"]
    auth = _auth(auth_dir)
    assert auth["edges"] == [] and [x["id"] for x in auth["entities"]] == ["F000001", "F000002", "F000003"]
    assert "authority" not in _head(project, 2)
    # one origin firm given as a list behaves as before: no `edges` on the mark
    client.post(url, json={"gid": 3, "outcome": "successor", "entity_ids": ["F000002"], "edge_type": "successor"})
    m = _head(project, 2)["authority"]
    assert m["edge"]["from"] == "F000002" and "edges" not in m and len(_auth(auth_dir)["edges"]) == 1


def test_undo_one_of_a_several_origin_successor_is_refused_when_another_link_rests_on_it():
    def ed(a, b, src="p82"):
        return {"from": a, "to": b, "type": "successor", "source": src}
    data = {"entities": [{"id": i, "name": i, "aliases": [], "slices": []} for i in ("F1", "F2", "F3")] +
                        [{"id": "F4", "name": "X", "aliases": [], "slices": [
                            {"as_of": 1882, "source": "p82", "provenance": {"project": "p82", "stem": "p1", "group_id": 3}}]}],
            "edges": [ed("F1", "F4"), ed("F2", "F4"), ed("F4", "F3", "p87")]}
    mark = {"stem": "p1", "idx": 0, "id": "F4", "outcome": "successor", "group_id": 3,
            "edge": {"from": "F1", "to": "F4", "type": "successor"},
            "edges": [{"from": "F1", "to": "F4", "type": "successor"}, {"from": "F2", "to": "F4", "type": "successor"}]}
    snap = json.loads(json.dumps(data))
    res = rr.undo_one(data, "p82", mark)
    assert res["refused"] and "linked" in res["refused"] and data == snap
    data["edges"].pop()                                            # the later link is gone: now it can be taken back
    res = rr.undo_one(data, "p82", mark)
    assert res["refused"] is None and data["edges"] == [] and len(res["edges"]) == 2
    assert [e["id"] for e in data["entities"]] == ["F1", "F2", "F3"]


def test_an_authority_needs_a_source_year_and_nothing_is_written_without_one(client, project, auth_dir):
    cfgurl = f"/api/project/{project}/config"
    # the year can be changed, not cleared, while the project resolves against an authority
    r = client.patch(cfgurl, json={"source_year": ""})
    assert r.status_code == 400 and "not cleared" in r.json()["detail"]
    assert client.patch(cfgurl, json={"source_year": 1883}).status_code == 200
    # without an authority the year is free; the authority cannot come back without a year
    assert client.patch(cfgurl, json={"record_authority": ""}).status_code == 200
    assert client.patch(cfgurl, json={"source_year": ""}).status_code == 200
    r = client.patch(cfgurl, json={"record_authority": AUTH})
    assert r.status_code == 400 and "source year first" in r.json()["detail"]
    assert client.patch(cfgurl, json={"record_authority": AUTH, "source_year": 1882}).status_code == 200
    # a config from before this rule (authority, no year): no write reaches the authority
    cf = PROJECTS_ROOT / project / "config.json"
    cfg = json.loads(cf.read_text(encoding="utf-8"))
    cfg.pop("source_year")
    cf.write_text(json.dumps(cfg), encoding="utf-8")
    before = _auth(auth_dir)
    url = f"/api/project/{project}/records/resolve"
    for body in ({"gid": 2, "outcome": "new"}, {"gid": 1, "outcome": "same", "entity_id": "F000001"},
                 {"gid": 3, "outcome": "successor", "entity_id": "F000003", "edge_type": "rename"}):
        r = client.post(url, json=body)
        assert r.status_code == 400 and "source year" in r.json()["detail"], r.text
    r = client.post(f"/api/project/{project}/resolve-records", json={"mint_unmatched": True})
    assert r.status_code == 400 and "source year" in r.json()["detail"]
    r = client.post(f"/api/project/{project}/resolve-records", json={"mint_unmatched": True, "background": True})
    assert r.status_code == 400
    assert client.post(f"/api/project/{project}/records/accept-suggestions", json={}).status_code == 400
    assert _auth(auth_dir) == before and all("authority" not in _head(project, i) for i in range(3))
    # looking is still allowed: candidates, a dry run, taking a mark off; and other settings can be saved
    assert client.get(f"/api/project/{project}/records/candidates?gid=1&k=3").status_code == 200
    assert client.post(f"/api/project/{project}/resolve-records", json={"dry_run": True}).status_code == 200
    assert client.post(url, json={"gid": 1, "outcome": "clear"}).status_code == 200
    assert client.patch(cfgurl, json={"notes": "a note"}).status_code == 200
    static = srv.Path(srv.__file__).parent / "static"
    assert "Continue anyway" not in (static / "js" / "records.js").read_text(encoding="utf-8")
    assert "Type the source year first" in (static / "js" / "batch.js").read_text(encoding="utf-8")


def test_candidates_for_several_records_in_one_call(client, project):
    r = client.get(f"/api/project/{project}/records/candidates-many?gids=1,2,99&k=5")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["authority_file"] == AUTH and d["source_year"] == 1882 and set(d["items"]) == {"1", "2", "99"}
    one = client.get(f"/api/project/{project}/records/candidates?gid=1&k=5").json()
    assert [c["id"] for c in d["items"]["1"]["candidates"]] == [c["id"] for c in one["candidates"]]
    assert d["items"]["1"]["candidates"][0]["id"] == "F000001" and d["items"]["1"]["auto"] == one["auto"]
    assert "error" in d["items"]["99"]
    assert client.get(f"/api/project/{project}/records/candidates-many?gids=a,b").status_code == 400
    assert client.get(f"/api/project/{project}/records/candidates-many?gids=" + ",".join(str(i) for i in range(21))).status_code == 400


def test_express_mode_is_wired_into_the_record_browser():
    static = srv.Path(srv.__file__).parent / "static"
    js = (static / "js" / "records_express.js").read_text(encoding="utf-8")
    assert "function openRecordExpress" in js and "/records/undo-decision" in js and "/records/candidates-many" in js
    assert "confirm(" not in js                                    # no blocking popups
    # successor marks origin firms; "pass" stores the record with all of them
    assert "entity_ids:" in js and "finish marking all origin firms then click pass" in js
    # the surnames the record shares with the candidate under the mouse, under the record's crop
    assert 'onmouseenter="_rxpPeople(' in js and 'id="rxp-people"' in js and "shared_surnames" in js
    assert "in_source_gid" in js                                   # a candidate that already holds a record of the volume says so
    # "new" on a record with no name asks for the name and sends it along
    assert "mintable === false" in js and "typed_name:" in js and "el.id = 'rxp-name'" in js and "prompt(" not in js
    assert 'onclick="openRecordExpress()"' in (static / "js" / "records.js").read_text(encoding="utf-8")
    assert '<script src="js/records_express.js"></script>' in (static / "index.html").read_text(encoding="utf-8")


def test_the_suggested_entity_is_always_listed_first(client, project):
    # record 2 has no candidate of its own; a model suggested F000003 for it
    jf = PROJECTS_ROOT / project / "annotations" / "p1.json"
    data = json.loads(jf.read_text(encoding="utf-8"))
    data["shapes"][1]["authority_suggestion"] = {"verdict": "successor", "entity_id": "F000003", "confidence": 0.8}
    data["shapes"][0]["authority_suggestion"] = {"verdict": "same", "entity_id": "F000002", "confidence": 0.6}
    jf.write_text(json.dumps(data), encoding="utf-8")
    d = client.get(f"/api/project/{project}/records/candidates-many?gids=1,2,3&k=5").json()["items"]
    c2 = d["2"]["candidates"]
    assert c2[0]["id"] == "F000003" and c2[0]["suggested"] is True
    assert c2[0]["name"] == "Pesti Hengermalom Részvénytársaság"
    assert len([c for c in c2 if c["id"] == "F000003"]) == 1
    # a suggested entity that is among the candidates anyway moves to the top, with its own score
    c1 = d["1"]["candidates"]
    assert c1[0]["id"] == "F000002" and c1[0]["suggested"] is True and c1[0]["score"] is not None
    assert "F000001" in [c["id"] for c in c1] and len({c["id"] for c in c1}) == len(c1)
    assert not any(c.get("suggested") for c in d["3"]["candidates"])


def test_the_suggested_entity_is_listed_even_when_it_holds_another_record_of_the_volume(client, project):
    # record 3 is decided as F000003; a model had named F000003 for record 2 as well
    r = client.post(f"/api/project/{project}/records/resolve", json={"gid": 3, "outcome": "same", "entity_id": "F000003"})
    assert r.status_code == 200, r.text
    jf = PROJECTS_ROOT / project / "annotations" / "p1.json"
    data = json.loads(jf.read_text(encoding="utf-8"))
    data["shapes"][1]["authority_suggestion"] = {"verdict": "successor", "entity_id": "F000003", "confidence": 0.8}
    jf.write_text(json.dumps(data), encoding="utf-8")
    c2 = client.get(f"/api/project/{project}/records/candidates-many?gids=2&k=5").json()["items"]["2"]["candidates"]
    assert c2[0]["id"] == "F000003" and c2[0]["suggested"] is True
    assert c2[0]["in_source_gid"] == 3                              # and it says which record it already holds
    # the rule itself stands: without a suggestion the entity is no candidate for another record of the volume
    one = client.get(f"/api/project/{project}/records/candidates?gid=2&k=5&q=F000003").json()["candidates"]
    assert "F000003" not in [c["id"] for c in one]
    # an entity looked up by its id comes first, whatever the record's own facts favour
    one = client.get(f"/api/project/{project}/records/candidates?gid=1&k=3&q=F000002").json()["candidates"]
    assert one[0]["id"] == "F000002" and one[0]["via"] == "id" and one[0]["in_source_gid"] is None


def test_a_record_with_no_name_is_minted_from_a_name_typed_by_hand(client, project, auth_dir):
    pd = PROJECTS_ROOT / project
    (pd / "schemas").mkdir(exist_ok=True)
    (pd / "schemas" / "identity.json").write_text(json.dumps({"type": "object", "properties": {
        "name_hu": {"type": ["string", "null"]}, "other_names": {"type": "array"}, "seat": {"type": ["string", "null"]}}}),
        encoding="utf-8")
    jf = pd / "annotations" / "p1.json"
    data = json.loads(jf.read_text(encoding="utf-8"))
    data["shapes"] += [
        _sh("firm", 100, 710, 500, 750, group_id=4),                                       # record 4: nothing read at all
        _sh("firm", 100, 760, 500, 790, group_id=5, structured=_structured(seat="Kassa", founded=1881))]   # 5: facts, no name
    jf.write_text(json.dumps(data), encoding="utf-8")
    url = f"/api/project/{project}/records/resolve"
    d = client.get(f"/api/project/{project}/records/candidates-many?gids=1,4,5&k=5").json()["items"]
    assert d["1"]["mintable"] is True and d["4"]["mintable"] is False and d["5"]["mintable"] is False
    r = client.post(url, json={"gid": 4, "outcome": "new"})
    assert r.status_code == 400 and "no name" in r.json()["detail"] and "authority" not in _head(project, 3)
    # the name is for making an entity only, and it cannot be empty
    assert client.post(url, json={"gid": 4, "outcome": "same", "entity_id": "F000002", "typed_name": "X"}).status_code == 400
    assert client.post(url, json={"gid": 4, "outcome": "new", "typed_name": "   "}).status_code == 400
    assert "structured" not in _head(project, 3)
    r = client.post(url, json={"gid": 4, "outcome": "new", "typed_name": "  Kassai   gőzmalom "})
    assert r.status_code == 200, r.text
    assert r.json()["entity"]["name"] == "Kassai gőzmalom"
    st = _head(project, 3)["structured"]
    assert st["data"] == {"other_names": [{"name": "Kassai gőzmalom", "lang": None}]}
    assert st["edited"] is True and st["edited_fields"] == ["other_names"] and st["schema_name"] == "identity"
    ent = next(e for e in _auth(auth_dir)["entities"] if e["id"] == r.json()["entity"]["id"])
    assert ent["name"] == "Kassai gőzmalom" and ent["slices"][0]["name"] == "Kassai gőzmalom"
    # a record that has facts keeps them; a successor takes a typed name too
    r = client.post(url, json={"gid": 5, "outcome": "successor", "entity_id": "F000003", "edge_type": "successor",
                               "typed_name": "Kassai műmalom"})
    assert r.status_code == 200, r.text
    st = _head(project, 4)["structured"]
    assert st["data"] == {"seat": "Kassa", "founded": 1881, "other_names": [{"name": "Kassai műmalom", "lang": None}]}
    assert st["edited_fields"] == ["other_names"] and st["schema_name"] == "identity" and st["llm"] == {"seat": "Kassa", "founded": 1881}
    assert r.json()["entity"]["name"] == "Kassai műmalom" and r.json()["edge"]["from"] == "F000003"
    # the record holds the name now: taken back and decided again, nothing has to be typed
    assert client.post(f"/api/project/{project}/records/undo-decision", json={"gid": 4}).status_code == 200
    assert client.get(f"/api/project/{project}/records/candidates-many?gids=4&k=5").json()["items"]["4"]["mintable"] is True
    assert client.post(url, json={"gid": 4, "outcome": "new"}).status_code == 200


def _persons(*rows):
    return [{"role_original": role, "role_en": "", "name_as_printed": printed,
             "name_parts": {"given_names": [], "family_names": fam, "noble_predicates": [], "honorifics": []}}
            for role, printed, fam in rows]


def test_people_are_read_from_any_list_of_named_persons_and_matched_on_surname():
    from app import record_people as rp
    here = rp.people_of({"data": {
        "name_hu": "X", "other_names": [{"name": "Y", "lang": "de"}],              # a list of objects, not of people
        "persons": _persons(("Igazgató", "Stern Jakab", ["Stern"]), ("Elnök", "Stern Jakab", ["Stern"]),
                            ("Elnök", "vitéz nagybányai Horthy Miklós", ["Horthy"]),
                            ("tag", "Kovács-Sebestyén Endre", ["Kovács-Sebestyén"]), ("tag", "N. N.", ["N."]))}})
    assert [(p["name"], p["role"], p["keys"]) for p in here] == [
        ("Stern Jakab", "Igazgató", ["stern"]), ("Stern Jakab", "Elnök", ["stern"]),
        ("vitéz nagybányai Horthy Miklós", "Elnök", ["horthy"]),
        ("Kovács-Sebestyén Endre", "tag", ["kovacssebestyen", "kovacs", "sebestyen"])]   # an initial is no surname
    # another schema's wording of the same thing: flat keys
    there = rp.people_of({"llm": {"officers": [{"full_name": "STERN János", "surname": "STERN", "title": "Vezérigazgató"},
                                               {"name": "Kovacs Pál", "last_name": "Kovacs", "position": "pénztárnok"},
                                               {"name": "Weisz Mór", "surname": "Weisz"}]}})
    shared = rp.shared_surnames(here, there)
    assert [(e["surname"], e["a"], e["b"]) for e in shared] == [
        ("Kovács-Sebestyén", [{"name": "Kovács-Sebestyén Endre", "roles": ["tag"]}], [{"name": "Kovacs Pál", "roles": ["pénztárnok"]}]),
        ("Stern", [{"name": "Stern Jakab", "roles": ["Igazgató", "Elnök"]}], [{"name": "STERN János", "roles": ["Vezérigazgató"]}])]
    assert rp.people_of(None) == [] and rp.people_of({"data": {"name_hu": "X"}}) == []
    assert rp.shared_surnames(here, []) == [] and rp.shared_surnames([], there) == []


def test_candidates_carry_the_surnames_they_share_with_the_record(client, project, auth_dir):
    # F000001's nearest listing lives in another project, with its people extracted; F000002 has no listing
    other = f"_smoke_recp_{uuid.uuid4().hex[:6]}"
    create_project(other, "A", ["firm"])
    try:
        _page(PROJECTS_ROOT / other / "annotations", "x1", [
            _sh("firm", 100, 100, 900, 300, group_id=71,
                structured={"schema_name": "persons_roles", "model": "m", "ts": "t",
                            "data": {"persons": _persons(("Vezérigazgató", "Stern János", ["Stern"]), ("Igazgatók", "Klein Albert", ["Klein"]))}})])
        a = _auth(auth_dir)
        a["entities"][0]["slices"][0]["provenance"] = {"project": other, "stem": "x1", "idx": 0, "group_id": 71}
        (auth_dir / AUTH).write_text(json.dumps(a, ensure_ascii=False), encoding="utf-8")
        srv._AUTH_CACHE.clear(); srv._AUTH_META_CACHE.clear()
        jf = PROJECTS_ROOT / project / "annotations" / "p1.json"
        page = json.loads(jf.read_text(encoding="utf-8"))
        page["shapes"][0]["structured"]["data"]["persons"] = _persons(
            ("Igazgató", "Stern Jakab", ["Stern"]), ("Elnök", "Stern Jakab", ["Stern"]), ("Pénztárnok", "Nagy Pál", ["Nagy"]))
        jf.write_text(json.dumps(page), encoding="utf-8")
        d = client.get(f"/api/project/{project}/records/candidates-many?gids=1,2&k=5").json()["items"]
        assert d["1"]["n_people"] == 2 and d["2"]["n_people"] == 0                # one person under two roles is one
        by = {c["id"]: c for c in d["1"]["candidates"]}
        assert by["F000001"]["n_people"] == 2
        assert by["F000001"]["shared_surnames"] == [{"key": "stern", "surname": "Stern",
                                                     "a": [{"name": "Stern Jakab", "roles": ["Igazgató", "Elnök"]}],
                                                     "b": [{"name": "Stern János", "roles": ["Vezérigazgató"]}]}]
        assert by["F000002"]["n_people"] is None and by["F000002"]["shared_surnames"] == []   # no listing to read
    finally:
        _rm(PROJECTS_ROOT / other)


def test_a_candidates_volume_is_read_once_not_once_per_candidate(client, project, auth_dir, monkeypatch):
    # every entity's nearest listing lives in one other project: its pages are read for the first
    # candidate only, and again only after the volume changed
    from app import entities as ent
    other = f"_smoke_recp_{uuid.uuid4().hex[:6]}"
    create_project(other, "A", ["firm"])
    try:
        pd = PROJECTS_ROOT / other
        cfg = json.loads((pd / "config.json").read_text(encoding="utf-8"))
        cfg.update({"record_label": "firm", "layout_columns": "1", "record_authority": AUTH, "source_year": 1877})
        (pd / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        _page(pd / "annotations", "x1", [
            _sh("firm", 100, 100 + 200 * i, 900, 250 + 200 * i, group_id=i + 1, authority={"id": f"F00000{i + 1}", "outcome": "new"})
            for i in range(3)])
        a = _auth(auth_dir)
        for i, e in enumerate(a["entities"]):
            e["slices"] = [{"as_of": 1877, "source": other, "type": "firm", "parent": None, "name": e["name"], "attrs": e["attrs"],
                            "provenance": {"project": other, "stem": "x1", "group_id": i + 1}, "seq": i + 1}]
        (auth_dir / AUTH).write_text(json.dumps(a, ensure_ascii=False), encoding="utf-8")
        srv._AUTH_CACHE.clear(); srv._AUTH_META_CACHE.clear(); ent._CACHE.clear()
        read = []
        real = srv._records_pages
        monkeypatch.setattr(srv, "_records_pages", lambda ann, *a, **k: (read.append(ann.parent.name), real(ann, *a, **k))[1])
        url = f"/api/project/{project}/records/candidates-many?gids=1,2,3&k=5"
        d = client.get(url).json()["items"]
        crops = {c["id"]: (c["crop"]["stem"], c["crop"]["idx"]) for it in d.values() for c in it["candidates"]}
        assert len(crops) >= 2 and all(crops[i] == ("x1", int(i[-1]) - 1) for i in crops)   # each found by its mark
        assert read.count(other) == 1
        client.get(url)
        assert read.count(other) == 1                                             # remembered
        # the volume changes: read again, once, and the new state is what comes back
        jf = pd / "annotations" / "x1.json"
        page = json.loads(jf.read_text(encoding="utf-8"))
        page["shapes"].insert(0, _sh("firm", 100, 20, 900, 80, group_id=9))
        jf.write_text(json.dumps(page), encoding="utf-8")
        import os
        os.utime(jf, (time.time() + 5, time.time() + 5))
        d = client.get(url).json()["items"]
        crops = {c["id"]: (c["crop"]["stem"], c["crop"]["idx"]) for it in d.values() for c in it["candidates"]}
        assert read.count(other) == 2 and all(crops[i] == ("x1", int(i[-1])) for i in crops)
    finally:
        _rm(PROJECTS_ROOT / other)
