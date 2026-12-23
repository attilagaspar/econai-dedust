"""A record job over an authority (07 P9 item 10): one extraction with a
schema over the records of every project linked to an authority. The job is
the per-project extraction called project after project with four things
added: only linked records, one schema for all projects (copied where it is
missing, refused where a different one has the name), records that wait in
an overnight job left out, and a tag that makes the overnight parts one
job. The same job runs over any projects ticked on the job screen (item 12):
with an authority, with another one, or with none. Model and provider
stubbed; throwaway `_smoke_` projects."""
import json
import shutil
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from app import server as srv
from app import entities as ent
from app.pipeline import create_project, PROJECTS_ROOT

AUTH = "_smoke_job.authority.json"
OFFICERS = {"type": "object", "additionalProperties": False, "required": ["officers"],
            "properties": {"officers": {"type": "array", "items": {"type": "string"}}}}


def _sh(x1, y1, x2, y2, **e):
    d = {"label": "firm", "points": [[x1, y1], [x2, y2]], "group_id": None, "shape_type": "rectangle", "flags": {},
         "tesseract_output": {"ocr_text": "text"}}
    d.update(e); return d


def _mark(eid):
    return {"id": eid, "name": "n", "type": "firm", "source": "human", "outcome": "same", "record": {"group_id": 0}}


def _page(ann, stem, shapes):
    ann.mkdir(parents=True, exist_ok=True)
    (ann / f"{stem}.json").write_text(json.dumps({"version": "5.0.1", "flags": {"status": "verified"}, "shapes": shapes,
                                                  "imagePath": f"{stem}.jpg", "imageWidth": 1000, "imageHeight": 800}), encoding="utf-8")
    Image.new("RGB", (1000, 800), "white").save(ann / f"{stem}.jpg")


def _rm(path):
    for _ in range(5):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            break
        time.sleep(0.3)


@pytest.fixture()
def linked(tmp_path, monkeypatch):
    d = tmp_path / "authorities"; d.mkdir()
    tag = uuid.uuid4().hex[:6]
    p77, p82 = f"_smoke_job77_{tag}", f"_smoke_job82_{tag}"
    (d / AUTH).write_text(json.dumps({
        "authority": "_smoke_job", "version": "0.3", "entity_types": ["firm"], "id_scheme": {"prefix": "F", "width": 6},
        "slices_present": [1877, 1882], "counts": {}, "edges": [],
        "entities": [{"id": f"F00000{i}", "name": f"Firm {i}", "type": "firm", "aliases": [], "xref": {}, "attrs": {}, "slices": []}
                     for i in (1, 2, 3)]}), encoding="utf-8")
    monkeypatch.setattr(srv, "AUTHORITIES_DIR", d)
    srv._AUTH_CACHE.clear(); srv._AUTH_META_CACHE.clear(); ent._CACHE.clear(); srv._LINKED_CACHE.clear()
    for name, year in ((p77, 1877), (p82, 1882)):
        create_project(name, "A", ["firm"])
        pd = PROJECTS_ROOT / name
        cfg = json.loads((pd / "config.json").read_text(encoding="utf-8"))
        cfg.update({"record_label": "firm", "layout_columns": "1", "record_authority": AUTH, "source_year": year})
        (pd / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    # the schema lives in the 1877 project only
    (PROJECTS_ROOT / p77 / "schemas").mkdir(exist_ok=True)
    (PROJECTS_ROOT / p77 / "schemas" / "officers.json").write_text(json.dumps(OFFICERS), encoding="utf-8")
    _page(PROJECTS_ROOT / p77 / "annotations", "a", [
        _sh(100, 100, 900, 300, group_id=1, authority=_mark("F000001")),
        _sh(100, 350, 900, 500, group_id=2, authority=_mark("F000002")),
    ])
    _page(PROJECTS_ROOT / p82 / "annotations", "b", [
        _sh(100, 100, 900, 300, group_id=1, authority=_mark("F000001"),
            structured={"schema_name": "identity", "llm": {"name_hu": "Firm 1"}, "data": {"name_hu": "Firm 1"},
                        "edited": False, "model": "m", "ts": "t"}),
        _sh(100, 350, 900, 500, group_id=2, authority=_mark("F000003")),
        _sh(100, 550, 900, 700, group_id=3),                                   # open: not linked to any entity
    ])
    try:
        yield p77, p82
    finally:
        for n in (p77, p82):
            _rm(PROJECTS_ROOT / n)


@pytest.fixture()
def fake_llm(monkeypatch):
    calls = []

    def complete(client, model, messages, max_out, schema, name, use_cache=False):
        calls.append(name)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({"officers": [f"Officer {len(calls)}"]})))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5), cached=False)
    monkeypatch.setattr(srv, "_llm_complete_json", complete)
    monkeypatch.setattr(srv, "_make_llm_client", lambda model: object())
    return calls


def _job(p77, **extra):
    """What the job screen sends to every project."""
    return {"schema_name": "officers", "schema_from": p77, "resolved_only": True, "on_clash": "skip", **extra}


def _run(client, project, **body):
    r = client.post(f"/api/project/{project}/extract-records", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _head(project, stem, idx):
    doc = json.loads((PROJECTS_ROOT / project / "annotations" / f"{stem}.json").read_text(encoding="utf-8"))
    return doc["shapes"][idx].get("structured")


def test_the_job_asks_only_linked_records_and_brings_its_schema_along(client, linked, fake_llm):
    p77, p82 = linked
    # the dry run: counts per project, nothing called, nothing written
    d77 = _run(client, p77, **_job(p77, dry_run=True))
    d82 = _run(client, p82, **_job(p77, dry_run=True))
    assert (d77["n_planned"], d77["n_in_scope"], d77["n_not_linked"], d77["schema_state"]) == (2, 2, 0, "own")
    assert (d82["n_planned"], d82["n_in_scope"], d82["n_not_linked"], d82["schema_state"]) == (2, 2, 1, "copy")
    assert d82["fields"] == ["officers"] and fake_llm == []
    assert not (PROJECTS_ROOT / p82 / "schemas" / "officers.json").exists()        # a dry run leaves no copy
    # without "linked records only" the open record is part of it
    assert _run(client, p82, **_job(p77, dry_run=True, resolved_only=False))["n_planned"] == 3
    # the run: the 1882 project gets a copy of the schema, the answers land in each record's JSON
    r = _run(client, p82, **_job(p77))
    assert r["n_done"] == 2 and r["n_failed"] == 0
    assert json.loads((PROJECTS_ROOT / p82 / "schemas" / "officers.json").read_text(encoding="utf-8")) == OFFICERS
    st = _head(p82, "b", 0)
    assert st["data"]["name_hu"] == "Firm 1" and st["data"]["officers"] and st["schemas"] == ["identity", "officers"]
    assert _head(p82, "b", 2) is None                                             # the open record was not asked
    # run again (gaps were filled meanwhile): nothing is asked twice
    n = len(fake_llm)
    again = _run(client, p82, **_job(p77))
    assert again["n_planned"] == 0 and again["n_has_schema"] == 2 and len(fake_llm) == n
    assert _run(client, p82, **_job(p77, dry_run=True))["schema_state"] == "same"


def test_a_project_with_a_different_schema_of_that_name_is_refused(client, linked, fake_llm):
    p77, p82 = linked
    (PROJECTS_ROOT / p82 / "schemas").mkdir(exist_ok=True)
    (PROJECTS_ROOT / p82 / "schemas" / "officers.json").write_text(
        json.dumps({"type": "object", "properties": {"officers": {"type": "string"}}}), encoding="utf-8")
    r = client.post(f"/api/project/{p82}/extract-records", json=_job(p77, dry_run=True))
    assert r.status_code == 409 and "different schema" in r.json()["detail"]
    r = client.post(f"/api/project/{p82}/extract-records", json=_job(p77))
    assert r.status_code == 409 and fake_llm == []
    # a source project that does not hold the schema, or is not a project name
    assert client.post(f"/api/project/{p77}/extract-records",
                       json={"schema_name": "officers", "schema_from": p82 + "x", "dry_run": True}).status_code == 404
    assert client.post(f"/api/project/{p82}/extract-records",
                       json={"schema_name": "nope", "schema_from": p77, "dry_run": True}).status_code == 404
    assert client.post(f"/api/project/{p82}/extract-records",
                       json={"schema_name": "officers", "schema_from": "../x", "dry_run": True}).status_code == 400


class _FakeProvider:
    def __init__(self):
        self.status = "in_progress"; self.output_lines = []; self.n = 0
        outer = self

        class _Files:
            def create(self, file, purpose):
                return SimpleNamespace(id="file-in")
            def content(self, fid):
                return SimpleNamespace(text="\n".join(outer.output_lines))

        class _Batches:
            def create(self, input_file_id, endpoint, completion_window):
                outer.n += 1
                return SimpleNamespace(id=f"remote-{outer.n}", status="validating")
            def retrieve(self, rid):
                return SimpleNamespace(id=rid, status=outer.status,
                                       output_file_id="file-out" if outer.status == "completed" else None,
                                       request_counts=SimpleNamespace(completed=2, failed=0, total=2))
        self.files = _Files(); self.batches = _Batches()


def _answer(cid, obj):
    return json.dumps({"custom_id": cid, "error": None,
                       "response": {"status_code": 200, "body": {"choices": [{"message": {"content": json.dumps(obj)}}]}}})


def test_overnight_parts_are_one_job_and_waiting_records_are_not_sent_twice(client, linked, monkeypatch):
    p77, p82 = linked
    prov = _FakeProvider()
    monkeypatch.setattr(srv, "_make_llm_client", lambda model: prov)
    tag = "aj-20261208-120000"
    for p in (p77, p82):
        r = client.post(f"/api/project/{p}/extract-records/submit",
                        json=_job(p77, model="gpt-4o-mini", authority_job=tag))
        assert r.status_code == 200, r.text
    assert (PROJECTS_ROOT / p82 / "schemas" / "officers.json").exists()            # the copy is kept at submit
    # one job with two parts, by year; nothing asked of the provider without refresh
    d = client.get("/api/entities/extract-jobs", params={"authority": AUTH}).json()
    assert [j["id"] for j in d["jobs"]] == [tag] and d["hidden_projects"] == 0
    job = d["jobs"][0]
    assert job["schema_name"] == "officers" and job["model"] == "gpt-4o-mini"
    assert [(x["project"], x["source_year"], x["n_cells"], x["on_clash"], x["may_manage"]) for x in job["parts"]] == \
           [(p77, 1877, 2, "skip", True), (p82, 1882, 2, "skip", True)]
    assert all(x["status"] == "validating" and x["folder"].endswith("annotations") for x in job["parts"])
    assert client.get("/api/entities/extract-jobs", params={"authority": "nope.authority.json"}).status_code == 404
    # while the parts wait, the same records are not sent again: live or overnight
    w = _run(client, p82, **_job(p77, dry_run=True))
    assert w["n_planned"] == 0 and w["n_waiting"] == 2
    assert {s["reason"] for s in w["skipped"]} == {f"waiting in overnight job {job['parts'][1]['job']}"}
    r = client.post(f"/api/project/{p82}/extract-records/submit", json=_job(p77, model="gpt-4o-mini", authority_job="aj-2"))
    assert r.status_code == 400 and "No records to send" in r.text
    # the provider finishes: refresh shows it, each part is applied like any overnight job of its project
    prov.status = "completed"
    job = client.get("/api/entities/extract-jobs", params={"authority": AUTH, "refresh": "true"}).json()["jobs"][0]
    assert [x["status"] for x in job["parts"]] == ["completed", "completed"]
    prov.output_lines = [_answer("rec|1", {"officers": ["A"]}), _answer("rec|2", {"officers": ["B"]})]
    for part in job["parts"]:
        r = client.post("/api/llm_batch/apply", params={"folder": part["folder"], "job": part["job"]})
        assert r.status_code == 200 and r.json()["applied_cells"] == 2, r.text
    assert _head(p77, "a", 1)["data"]["officers"] == ["B"]
    st = _head(p82, "b", 0)
    assert st["data"] == {"name_hu": "Firm 1", "officers": ["A"]} and st["parts"]["officers"]["batch_job"] == job["parts"][1]["job"]
    job = client.get("/api/entities/extract-jobs", params={"authority": AUTH}).json()["jobs"][0]
    assert [(x["status"], x["applied_cells"]) for x in job["parts"]] == [("applied", 2), ("applied", 2)]
    # applied: the records have the schema, so the next run of the job leaves them out
    assert _run(client, p82, **_job(p77, dry_run=True))["n_has_schema"] == 2


@pytest.fixture()
def alone(linked):
    """Two more projects: one with records and no authority, one without a
    record label (nothing a record job could run on)."""
    tag = uuid.uuid4().hex[:6]
    solo, bare = f"_smoke_jobsolo_{tag}", f"_smoke_jobbare_{tag}"
    for name in (solo, bare):
        create_project(name, "A", ["firm"])
    pd = PROJECTS_ROOT / solo
    cfg = json.loads((pd / "config.json").read_text(encoding="utf-8"))
    cfg.update({"record_label": "firm", "layout_columns": "1", "source_year": 1890})
    (pd / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    _page(pd / "annotations", "s", [_sh(100, 100, 900, 300, group_id=1), _sh(100, 350, 900, 500, group_id=2)])
    try:
        yield solo, bare
    finally:
        for n in (solo, bare):
            _rm(PROJECTS_ROOT / n)


def test_the_picker_lists_every_project_that_has_records(client, linked, alone):
    p77, p82 = linked
    solo, bare = alone
    r = client.get("/api/records/job-projects")
    assert r.status_code == 200, r.text
    d = r.json()
    mine = {p["name"]: p for p in d["projects"] if p["name"] in (p77, p82, solo, bare)}
    assert set(mine) == {p77, p82, solo}                                         # no record label: not listed
    assert (mine[p77]["record_authority"], mine[p77]["source_year"], mine[p77]["may_manage"]) == (AUTH, 1877, True)
    assert mine[solo]["record_authority"] is None and mine[solo]["record_label"] == "firm"
    assert d["authorities"][AUTH]["authority"] == "_smoke_job" and d["authorities"][AUTH]["missing"] is False
    names = [p["name"] for p in d["projects"]]
    assert names.index(p77) < names.index(p82) < names.index(solo)               # by year
    assert d["hidden"] == 0


def test_a_job_runs_over_projects_picked_freely(client, linked, alone, fake_llm, monkeypatch):
    p77, p82 = linked
    solo, _bare = alone
    # a project without an authority takes the schema of another project and runs on all its records
    d = _run(client, solo, **_job(p77, resolved_only=False, dry_run=True))
    assert (d["n_planned"], d["n_not_linked"], d["schema_state"]) == (2, 0, "copy")
    assert _run(client, solo, **_job(p77, dry_run=True))["n_not_linked"] == 2     # "linked records only": it has none
    r = _run(client, solo, **_job(p77, resolved_only=False, record_ids=[1]))
    assert r["n_done"] == 1 and _head(solo, "s", 0)["data"]["officers"]
    assert (PROJECTS_ROOT / solo / "schemas" / "officers.json").exists()
    # overnight: the parts of one job, whatever authority their projects have
    prov = _FakeProvider()
    monkeypatch.setattr(srv, "_make_llm_client", lambda model: prov)
    tag = "aj-20261210-200000"
    for p in (p77, solo):
        r = client.post(f"/api/project/{p}/extract-records/submit",
                        json=_job(p77, resolved_only=False, model="gpt-4o-mini", authority_job=tag))
        assert r.status_code == 200, r.text
    jobs = [j for j in client.get("/api/entities/extract-jobs").json()["jobs"] if j["id"] == tag]
    assert len(jobs) == 1
    assert [(x["project"], x["source_year"], x["n_cells"]) for x in jobs[0]["parts"]] == [(p77, 1877, 2), (solo, 1890, 1)]
    # the list of one authority shows the whole job: also the part in a project with no authority
    job = client.get("/api/entities/extract-jobs", params={"authority": AUTH}).json()["jobs"][0]
    assert job["id"] == tag and [x["project"] for x in job["parts"]] == [p77, solo]
    # a job with no part in that authority's projects is not in its list, and is in the full list
    solo_tag = "aj-20261210-210000"
    r = client.post(f"/api/project/{solo}/extract-records/submit",
                    json=_job(p77, resolved_only=False, overwrite=True, record_ids=[1], model="gpt-4o-mini",
                              authority_job=solo_tag))
    assert r.status_code == 200, r.text
    assert solo_tag not in [j["id"] for j in client.get("/api/entities/extract-jobs", params={"authority": AUTH}).json()["jobs"]]
    assert solo_tag in [j["id"] for j in client.get("/api/entities/extract-jobs").json()["jobs"]]


def test_jobs_started_inside_a_project_are_listed_until_they_are_applied(client, linked, alone, monkeypatch):
    p77, _p82 = linked
    solo, _bare = alone
    prov = _FakeProvider()
    monkeypatch.setattr(srv, "_make_llm_client", lambda model: prov)
    mine = lambda d: [x for x in d["project_jobs"] if x["project"] in (p77, solo)]
    assert mine(client.get("/api/entities/extract-jobs").json()) == []
    # the same submit as the editor's batch window makes: no tag
    for p in (p77, solo):
        r = client.post(f"/api/project/{p}/extract-records/submit",
                        json=_job(p77, resolved_only=False, model="gpt-4o-mini"))
        assert r.status_code == 200, r.text
    d = client.get("/api/entities/extract-jobs").json()
    assert [(x["project"], x["source_year"], x["schema_name"], x["n_cells"], x["status"], x["may_manage"]) for x in mine(d)] == \
           [(p77, 1877, "officers", 2, "validating", True), (solo, 1890, "officers", 2, "validating", True)]
    assert not [j for j in d["jobs"] if any(x["project"] in (p77, solo) for x in j["parts"])]   # no tag: not a job of the page
    # these are the jobs a run waits for
    assert _run(client, solo, **_job(p77, resolved_only=False, dry_run=True))["n_waiting"] == 2
    # the list of one authority: its own projects only
    assert [x["project"] for x in mine(client.get("/api/entities/extract-jobs", params={"authority": AUTH}).json())] == [p77]
    # the provider is done: refresh shows it, and once applied the job leaves the list
    prov.status = "completed"
    part = [x for x in mine(client.get("/api/entities/extract-jobs", params={"authority": AUTH, "refresh": "true"}).json())][0]
    assert part["status"] == "completed" and part["folder"].endswith("annotations")
    prov.output_lines = [_answer("rec|1", {"officers": ["A"]}), _answer("rec|2", {"officers": ["B"]})]
    r = client.post("/api/llm_batch/apply", params={"folder": part["folder"], "job": part["job"]})
    assert r.status_code == 200 and r.json()["applied_cells"] == 2, r.text
    assert [x["project"] for x in mine(client.get("/api/entities/extract-jobs").json())] == [solo]


def test_the_job_screen_is_linked_and_speaks_the_right_calls():
    static = Path(srv.__file__).parent / "static"
    page = (static / "authority_job.html").read_text(encoding="utf-8")
    for word in ("on_clash: 'skip'", "resolved_only", "schema_from", "authority_job: tag", "/api/entities/extract-jobs",
                 "/extract-records/submit", "/api/llm_batch/apply", "confirmInline", "stopping after this portion",
                 "replace existing", "linked records only"):
        assert word in page, word
    assert "confirm(" not in page.replace("confirmInline(", "")                   # no browser popups
    # the job list is never cut down to one authority: a job over projects without one must show
    assert "extract-jobs?authority" not in page and "extract-jobs?refresh=" in page
    # jobs started inside a project: listed for the ticked projects, each with its own Apply
    for word in ("d.project_jobs", "ticked.has(x.p.project)", "applyOne(", "Started inside a project"):
        assert word in page, word
    assert "authority_job.html?authority=" in (static / "dashboard.html").read_text(encoding="utf-8")
    assert "authority_job.html?authority=" in (static / "entities.html").read_text(encoding="utf-8")
    # the picker: any projects, grouped by authority; a way in from the Projects tab
    for word in ("/api/records/job-projects", "tickGroup(", "Projects without an authority", "Tick the projects"):
        assert word in page, word
    assert 'href="/static/authority_job.html"' in (static / "dashboard.html").read_text(encoding="utf-8")
