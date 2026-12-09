"""Record-level structured extraction (knowledge_base/13 §1b, E1b):
POST /api/project/{name}/extract-records sends every fragment of a record
(crop image + attached page text, reading order) in ONE schema-constrained
call and stores the object on the head fragment as `structured` with a
`record` key. LLM stubbed; throwaway `_smoke_` project, deleted afterwards.
"""
import json
import shutil
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from app import server as srv
from app.pipeline import create_project, PROJECTS_ROOT
from app import record_extract as rx

LABELS = ["firm", "name", "text"]
SCHEMA = {"type": "object", "additionalProperties": False,
          "required": ["name", "seat", "founded"],
          "properties": {"name": {"type": "string"},
                         "seat": {"type": ["string", "null"]},
                         "founded": {"type": ["integer", "null"]}}}
# a second schema with fields of its own, and one that reuses a field of the first
OFFICERS = {"type": "object", "additionalProperties": False, "required": ["officers"],
            "properties": {"officers": {"type": "array", "items": {
                "type": "object", "properties": {"name": {"type": "string"}, "role": {"type": "string"}}}}}}
REUSES_SEAT = {"type": "object", "additionalProperties": False, "required": ["seat", "capital"],
               "properties": {"seat": {"type": ["string", "null"]}, "capital": {"type": ["integer", "null"]}}}


def _sh(label, x1, y1, x2, y2, text=None, **extra):
    d = {"label": label, "points": [[x1, y1], [x2, y2]], "group_id": None,
         "shape_type": "rectangle", "flags": {}}
    if text is not None:
        d["tesseract_output"] = {"ocr_text": text}
    d.update(extra)
    return d


def _page(ann, stem, shapes, status="verified", w=1000, h=800):
    doc = {"version": "5.0.1", "flags": {"status": status}, "shapes": shapes,
           "imagePath": f"{stem}.jpg", "imageWidth": w, "imageHeight": h}
    ann.mkdir(parents=True, exist_ok=True)
    (ann / f"{stem}.json").write_text(json.dumps(doc), encoding="utf-8")
    Image.new("RGB", (w, h), "white").save(ann / f"{stem}.jpg")


def _rm(path):
    for _ in range(5):
        shutil.rmtree(path, ignore_errors=True)
        if not path.exists():
            break
        time.sleep(0.3)


@pytest.fixture()
def project():
    name = f"_smoke_recx_{uuid.uuid4().hex[:6]}"
    create_project(name, "A", LABELS)
    pd = PROJECTS_ROOT / name
    cfg = json.loads((pd / "config.json").read_text(encoding="utf-8"))
    cfg["record_label"] = "firm"; cfg["layout_columns"] = "1"
    (pd / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    (pd / "schemas").mkdir(exist_ok=True)
    (pd / "schemas" / "identity.json").write_text(json.dumps(SCHEMA), encoding="utf-8")
    (pd / "schemas" / "officers.json").write_text(json.dumps(OFFICERS), encoding="utf-8")
    (pd / "schemas" / "reuses_seat.json").write_text(json.dumps(REUSES_SEAT), encoding="utf-8")
    ann = pd / "annotations"
    # record 1: head on p1 (with a name child inside), continuation on p2
    # record 2: p2, single fragment, already carries the schema (edited)
    _page(ann, "p1", [
        _sh("firm", 100, 100, 900, 500, group_id=1, text="Pesti Hengermalom Rt.\nBudapest"),
        _sh("name", 110, 110, 890, 140, text="PESTI HENGERMALOM"),
    ])
    _page(ann, "p2", [
        _sh("firm", 100, 50, 900, 200, group_id=1, continuation=True, text="alapítva 1866"),
        _sh("firm", 100, 300, 900, 600, group_id=2,
            structured={"schema_name": "identity", "llm": {"name": "old"}, "data": {"name": "Hand"},
                        "edited": True, "model": "x", "ts": "t"}),
    ])
    _page(ann, "p3", [_sh("firm", 100, 50, 900, 200, group_id=3)], status="skip")
    try:
        yield name
    finally:
        _rm(pd)


class _FakeLLM:
    """Records every call; answers with an object derived from the prompt."""
    def __init__(self):
        self.calls = []

    def __call__(self, client, model, messages, max_out, schema, name, use_cache=False):
        self.calls.append({"model": model, "messages": messages, "schema": schema, "name": name})
        content = messages[0]["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        texts = [c["text"] for c in content if c["type"] == "text"]
        images = [c for c in content if c["type"] == "image_url"]
        props = (schema or {}).get("properties") or {}
        if "officers" in props:
            obj = {"officers": [{"name": f"Officer {len(self.calls)}", "role": "igazgató"}]}
        elif "capital" in props:
            obj = {"seat": "Wien", "capital": 100}
        else:
            obj = {"name": f"R{len(self.calls)}", "seat": "Budapest" if any("Budapest" in t for t in texts) else None,
                   "founded": 1866 if any("1866" in t for t in texts) else None,
                   "_n_images": len(images)}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(obj)))],
                               usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5), cached=False)


@pytest.fixture()
def fake_llm(monkeypatch):
    f = _FakeLLM()
    monkeypatch.setattr(srv, "_llm_complete_json", f)
    monkeypatch.setattr(srv, "_make_llm_client", lambda model: object())
    return f


def _post(client, name, **body):
    r = client.post(f"/api/project/{name}/extract-records", json={"schema_name": "identity", **body})
    assert r.status_code == 200, r.text
    return r.json()


def _head(project, stem, idx):
    doc = json.loads((PROJECTS_ROOT / project / "annotations" / f"{stem}.json").read_text(encoding="utf-8"))
    return doc["shapes"][idx].get("structured")


def test_dry_run_plans_records_and_skips_those_with_the_schema(client, project, fake_llm):
    d = _post(client, project, dry_run=True)
    assert d["n_records"] == 2 and d["n_planned"] == 1 and d["n_skipped"] == 1
    assert d["skipped"] == [{"id": 2, "reason": "has this schema"}]
    it = d["items"][0]
    assert it["id"] == 1 and it["n_fragments"] == 2 and it["n_images"] == 2 and it["has_text"] is True
    assert fake_llm.calls == []            # a dry run never calls the model


def test_extraction_sends_all_fragments_in_order_and_stores_on_the_head(client, project, fake_llm):
    d = _post(client, project, model="gpt-4o-mini")
    assert d["n_done"] == 1 and d["n_failed"] == 0 and d["tokens_in"] == 10
    call = fake_llm.calls[0]
    assert call["schema"] == SCHEMA and call["name"] == "identity"
    content = call["messages"][0]["content"]
    texts = [c["text"] for c in content if c["type"] == "text"]
    assert texts[0].startswith("You are given one record")        # default prompt
    assert any(t.startswith("--- fragment 1 of 2 (record head)") for t in texts)
    assert any(t.startswith("--- fragment 2 of 2 (continuation)") for t in texts)
    # attached text: the fragment's own OCR, then the child name shape inside it
    att = [t for t in texts if t.startswith("attached text:")]
    assert "Pesti Hengermalom Rt." in att[0] and "[name] PESTI HENGERMALOM" in att[0]
    assert "alapítva 1866" in att[1]
    assert sum(1 for c in content if c["type"] == "image_url") == 2
    # stored on the HEAD fragment (p1 #0), with the record key
    doc = json.loads((PROJECTS_ROOT / project / "annotations" / "p1.json").read_text(encoding="utf-8"))
    st = doc["shapes"][0]["structured"]
    assert st["schema_name"] == "identity" and st["data"]["seat"] == "Budapest" and st["data"]["founded"] == 1866
    assert st["record"] == {"group_id": 1, "fragments": [{"stem": "p1", "idx": 0}, {"stem": "p2", "idx": 0}],
                            "n_fragments": 2}
    assert st["edited"] is False
    # the continuation fragment carries nothing
    doc2 = json.loads((PROJECTS_ROOT / project / "annotations" / "p2.json").read_text(encoding="utf-8"))
    assert "structured" not in doc2["shapes"][0]
    # the record browser shows it
    r = client.get(f"/api/project/{project}/records").json()
    rec = next(x for x in r["records"] if x["id"] == 1)
    assert rec["structured"]["schema_name"] == "identity" and rec["structured"]["record"] is True
    assert rec["structured"]["data"]["founded"] == 1866


def test_overwrite_keeps_a_human_edited_object(client, project, fake_llm):
    d = _post(client, project, overwrite=True, record_ids=[2])
    assert d["n_planned"] == 1 and d["n_done"] == 1
    doc = json.loads((PROJECTS_ROOT / project / "annotations" / "p2.json").read_text(encoding="utf-8"))
    st = doc["shapes"][1]["structured"]
    # the field edited by hand survives; the fields nobody touched are filled in
    assert st["data"]["name"] == "Hand" and st["edited"] is True and st["edited_fields"] == ["name"]
    assert "seat" in st["data"] and "founded" in st["data"]
    assert st["llm"]["name"] == "R1" and st["record"]["group_id"] == 2  # model copy refreshed


# ── one JSON per record, extended schema by schema (07 P9 item 9) ───────────

def test_a_second_schema_is_folded_into_the_records_one_json(client, project, fake_llm):
    _post(client, project)                                    # identity on record 1 (record 2 has it)
    d = _post(client, project, schema_name="officers", dry_run=True)
    assert d["n_planned"] == 2 and d["blocked"] is False and d["fields"] == ["officers"]
    d = _post(client, project, schema_name="officers")
    assert d["n_done"] == 2 and d["n_failed"] == 0
    st = _head(project, "p1", 0)
    # the identity fields are still there, the officers came on top
    assert st["data"]["seat"] == "Budapest" and st["data"]["founded"] == 1866
    assert st["data"]["officers"][0]["role"] == "igazgató"
    assert st["schema_name"] == "identity" and st["schemas"] == ["identity", "officers"]
    assert st["parts"]["officers"]["fields"] == ["officers"] and "seat" in st["parts"]["identity"]["fields"]
    assert st["record"]["group_id"] == 1 and st["edited"] is False
    # the record that held a hand-edited object from before keeps its name
    st2 = _head(project, "p2", 1)
    assert st2["data"]["name"] == "Hand" and st2["data"]["officers"] and st2["edited_fields"] == ["name"]
    # the record browser names both schemas
    rec = next(x for x in client.get(f"/api/project/{project}/records").json()["records"] if x["id"] == 1)
    assert rec["structured"]["schemas"] == ["identity", "officers"]
    assert rec["structured"]["parts"]["officers"]["fields"] == ["officers"]


def test_same_schema_again_is_left_out_unless_replace_is_ticked(client, project, fake_llm):
    _post(client, project)
    _post(client, project, schema_name="officers")
    n = len(fake_llm.calls)
    # Replace off: every record has the schema — nothing is asked again
    d = _post(client, project, schema_name="officers")
    assert d["n_planned"] == 0 and d["n_has_schema"] == 2 and len(fake_llm.calls) == n
    # Replace on: its own fields are replaced, the other schema's stay
    d = _post(client, project, schema_name="officers", overwrite=True, record_ids=[1])
    assert d["n_done"] == 1
    st = _head(project, "p1", 0)
    assert st["data"]["officers"][0]["name"] == f"Officer {len(fake_llm.calls)}"
    assert st["data"]["seat"] == "Budapest" and st["schemas"] == ["identity", "officers"]


def test_a_field_of_another_schema_stops_the_run_before_the_first_call(client, project, fake_llm):
    _post(client, project)                                    # record 1 now has `seat` from identity
    n = len(fake_llm.calls)
    d = _post(client, project, schema_name="reuses_seat", dry_run=True)
    assert d["blocked"] is True and d["n_clash"] == 1 and d["n_planned"] == 1
    assert d["clashes"][0]["id"] == 1 and d["clashes"][0]["clashes"] == [{"field": "seat", "owner": "identity"}]
    assert d["clash_text"].startswith('Field "seat" is already there (from schema "identity") in 1 record(s): 1.')
    r = client.post(f"/api/project/{project}/extract-records", json={"schema_name": "reuses_seat"})
    assert r.status_code == 409 and 'field "seat"' in r.json()["detail"] and "Nothing was written" in r.text
    assert len(fake_llm.calls) == n                           # not one model call
    assert "capital" not in _head(project, "p1", 0)["data"]
    # the overnight lane refuses the same way
    r = client.post(f"/api/project/{project}/extract-records/submit",
                    json={"schema_name": "reuses_seat", "model": "gpt-4o-mini"})
    assert r.status_code == 409
    # on_clash "skip" (a job over many projects): the record is named and left out, the rest runs
    d = _post(client, project, schema_name="reuses_seat", on_clash="skip")
    assert d["blocked"] is False and d["n_done"] == 1 and d["n_clash"] == 1
    assert {"id": 1, "reason": 'field "seat" is already there (from schema "identity")'} in d["skipped"]
    assert _head(project, "p1", 0)["data"]["seat"] == "Budapest"          # untouched
    assert _head(project, "p2", 1)["data"]["capital"] == 100              # record 2 had no `seat`
    r = client.post(f"/api/project/{project}/extract-records", json={"schema_name": "identity", "on_clash": "x"})
    assert r.status_code == 400


def test_a_hand_edit_marks_the_field_and_a_replace_run_leaves_it(client, project, fake_llm):
    _post(client, project)
    ann = str(PROJECTS_ROOT / project / "annotations")
    data = dict(_head(project, "p1", 0)["data"])
    data["seat"] = "Pest"
    r = client.patch("/api/page/shape/structured", params={"folder": ann, "stem": "p1", "idx": 0},
                     json={"data": data, "schema_name": "identity"})
    assert r.status_code == 200
    st = r.json()["structured"]
    assert st["edited"] is True and st["edited_fields"] == ["seat"] and st["schemas"] == ["identity"]
    _post(client, project, overwrite=True, record_ids=[1])
    st = _head(project, "p1", 0)
    assert st["data"]["seat"] == "Pest" and st["llm"]["seat"] == "Budapest"   # the hand's field stays
    assert st["data"]["name"] == f"R{len(fake_llm.calls)}"                    # the others are replaced
    assert st["edited_fields"] == ["seat"]


def test_saving_a_schema_names_the_fields_another_schema_already_has(client, project):
    ann = str(PROJECTS_ROOT / project / "annotations")
    r = client.put("/api/schemas", params={"folder": ann, "name": "extra"},
                   json={"type": "object", "properties": {"founded": {"type": "integer"}, "note": {"type": "string"}}})
    assert r.status_code == 200
    assert r.json()["shared_fields"] == [{"field": "founded", "schema": "identity"}]
    r = client.put("/api/schemas", params={"folder": ann, "name": "alone"},
                   json={"type": "object", "properties": {"note2": {"type": "string"}}})
    assert r.json()["shared_fields"] == []


def test_the_single_box_json_call_folds_in_and_refuses_a_clash(client, project, fake_llm):
    ann = str(PROJECTS_ROOT / project / "annotations")
    def call(schema, name):
        return client.post("/api/page/shape/llm",
                           params={"folder": ann, "stem": "p1", "idx": 1, "model": "gpt-4o-mini", "mode": "ocr"},
                           json={"prompt": "extract", "json_schema": schema, "schema_name": name})
    r = call(SCHEMA, "identity")
    assert r.status_code == 200, r.text
    assert r.json()["stored"]["schemas"] == ["identity"]
    r = call(OFFICERS, "officers")
    assert r.status_code == 200, r.text
    st = _head(project, "p1", 1)
    assert st["schemas"] == ["identity", "officers"] and "name" in st["data"] and st["data"]["officers"]
    n = len(fake_llm.calls)
    r = call(REUSES_SEAT, "reuses_seat")
    assert r.status_code == 409 and 'field "seat"' in r.json()["detail"] and len(fake_llm.calls) == n
    r = call(SCHEMA, "identity")                               # the same schema again replaces its own part
    assert r.status_code == 200 and _head(project, "p1", 1)["data"]["officers"]


def test_the_screens_know_about_the_one_json():
    js = Path(srv.__file__).parent / "static" / "js"
    rec = (js / "records.js").read_text(encoding="utf-8")
    assert "plan.blocked" in rec and "The run cannot start" in rec and "replace existing" in rec
    ls = (js / "llm_structured.js").read_text(encoding="utf-8")
    for word in ("function _structParts", "function _structHasSchema", "function _structChecks",
                 "shared_fields", "data.stored"):
        assert word in ls, word
    assert "_structHasSchema(sh.structured, s.schemaName)" in (js / "batch.js").read_text(encoding="utf-8")
    html = (js.parent / "index.html").read_text(encoding="utf-8")
    assert "replace existing" in html and "overwrite existing" not in html


def test_pattern_narrows_by_head_stem_and_max_fragments_caps_images(client, project, fake_llm):
    assert _post(client, project, pattern="^p2", dry_run=True)["n_planned"] == 0   # record 1's head is on p1
    assert _post(client, project, pattern="^p1", dry_run=True)["n_planned"] == 1
    d = _post(client, project, max_fragments=1)
    assert d["n_done"] == 1
    content = fake_llm.calls[0]["messages"][0]["content"]
    assert sum(1 for c in content if c["type"] == "image_url") == 1
    assert any("image omitted, text only" in c["text"] for c in content if c["type"] == "text")


def test_bad_schema_name_and_model_failure_are_reported(client, project, fake_llm, monkeypatch):
    r = client.post(f"/api/project/{project}/extract-records", json={"schema_name": "nope"})
    assert r.status_code == 404
    def boom(*a, **k):
        raise RuntimeError("quota")
    monkeypatch.setattr(srv, "_llm_complete_json", boom)
    d = _post(client, project)
    assert d["n_done"] == 0 and d["n_failed"] == 1 and "quota" in d["failures"][0]["error"]
    doc = json.loads((PROJECTS_ROOT / project / "annotations" / "p1.json").read_text(encoding="utf-8"))
    assert "structured" not in doc["shapes"][0]


def test_module_helpers():
    sh = {"row_struct": {"rows": [{"ocr": "a"}, {"human": "b", "ocr": "x"}]},
          "tesseract_output": {"ocr_text": "whole"}}
    assert rx._text_of(sh) == "a\nb"
    assert rx._text_of({"pdf_text": " p "}) == "p"
    msgs = rx.build_messages(None, [{"stem": "s", "idx": 0, "continuation": False, "text": "", "image_b64": None, "truncated": False}])
    assert msgs[0]["content"][0]["text"] == rx.DEFAULT_PROMPT.strip()
    assert rx.summary(None) is None
    assert rx.summary({"schema_name": "x", "llm": {"a": 1}})["data"] == {"a": 1}


# ── the batch-service lane for records (E1c) ────────────────────────────────

class _FakeProvider:
    """The OpenAI SDK surface the batch lane uses (files / batches)."""
    def __init__(self):
        self.uploaded = None; self.status = "in_progress"; self.output_lines = []
        outer = self

        class _Files:
            def create(self, file, purpose):
                outer.uploaded = file[1].decode("utf-8"); return SimpleNamespace(id="file-in")
            def content(self, fid):
                return SimpleNamespace(text="\n".join(outer.output_lines))

        class _Batches:
            def create(self, input_file_id, endpoint, completion_window):
                return SimpleNamespace(id="batch-remote-1", status="validating")
            def retrieve(self, rid):
                return SimpleNamespace(id=rid, status=outer.status,
                                       output_file_id="file-out" if outer.status == "completed" else None,
                                       request_counts=SimpleNamespace(completed=1, failed=0, total=1))
        self.files = _Files(); self.batches = _Batches()


def _answer(cid, obj):
    return json.dumps({"custom_id": cid, "error": None,
                       "response": {"status_code": 200, "body": {"choices": [{"message": {"content": json.dumps(obj)}}]}}})


def test_batch_lane_submits_one_request_per_record_and_applies_onto_heads(client, project, monkeypatch):
    prov = _FakeProvider()
    monkeypatch.setattr(srv, "_make_llm_client", lambda model: prov)
    r = client.post(f"/api/project/{project}/extract-records/submit",
                    json={"schema_name": "identity", "model": "gpt-4o-mini", "max_fragments": 1})
    assert r.status_code == 200, r.text
    evs = [json.loads(c[6:]) for c in r.text.split("\n\n") if c.startswith("data: ")]
    done = next(e for e in evs if e["type"] == "done")
    assert done["requests"] == 1 and done["cells"] == 1 and done["unit"] == "records"   # record 2 already has the schema
    lines = [json.loads(l) for l in prov.uploaded.splitlines()]
    assert lines[0]["custom_id"] == "rec|1"
    body = lines[0]["body"]
    assert body["response_format"]["json_schema"]["schema"] == SCHEMA and body["max_tokens"] == 4096
    content = body["messages"][0]["content"]
    assert sum(1 for c in content if c["type"] == "image_url") == 1              # max_fragments 1
    assert any("image omitted, text only" in c["text"] for c in content if c["type"] == "text")
    assert any("[name] PESTI HENGERMALOM" in c["text"] for c in content if c["type"] == "text")
    # the job sits in the project's overnight list, marked as a record job
    ann = str(PROJECTS_ROOT / project / "annotations")
    jobs = client.get("/api/llm_batch/jobs", params={"folder": ann, "refresh": "false"}).json()["jobs"]
    assert jobs[-1]["kind"] == "records" and jobs[-1]["schema_name"] == "identity" and jobs[-1]["n_cells"] == 1
    assert "meta" not in jobs[-1]
    # nothing to send → 400, not an empty job
    r = client.post(f"/api/project/{project}/extract-records/submit",
                    json={"schema_name": "identity", "model": "gpt-4o-mini", "record_ids": [2]})
    assert r.status_code == 400 and "left out" in r.text
    # the provider finishes; apply writes the head fragment like the live path
    prov.status = "completed"
    prov.output_lines = [_answer("rec|1", {"name": "Pesti Hengermalom", "seat": "Budapest", "founded": 1866})]
    r = client.post("/api/llm_batch/apply", params={"folder": ann, "job": jobs[-1]["id"]})
    assert r.status_code == 200, r.text
    assert r.json()["applied_cells"] == 1 and r.json()["unit"] == "records" and r.json()["bad_json"] == 0
    doc = json.loads((PROJECTS_ROOT / project / "annotations" / "p1.json").read_text(encoding="utf-8"))
    st = doc["shapes"][0]["structured"]
    assert st["data"]["founded"] == 1866 and st["batch_job"] == jobs[-1]["id"] and st["schema_name"] == "identity"
    assert st["record"]["group_id"] == 1 and [f["stem"] for f in st["record"]["fragments"]] == ["p1", "p2"]
    jobs = client.get("/api/llm_batch/jobs", params={"folder": ann, "refresh": "false"}).json()["jobs"]
    assert jobs[-1]["status"] == "applied" and jobs[-1]["applied_cells"] == 1


def test_batch_apply_folds_in_and_stops_on_a_field_that_arrived_meanwhile(client, project, monkeypatch):
    prov = _FakeProvider()
    monkeypatch.setattr(srv, "_make_llm_client", lambda model: prov)
    ann = str(PROJECTS_ROOT / project / "annotations")

    def submit(**extra):
        r = client.post(f"/api/project/{project}/extract-records/submit",
                        json={"schema_name": "reuses_seat", "model": "gpt-4o-mini", **extra})
        assert r.status_code == 200, r.text
        return client.get("/api/llm_batch/jobs", params={"folder": ann, "refresh": "false"}).json()["jobs"][-1]["id"]

    job_stop = submit()                       # records 1 and 2: neither holds `seat` or `capital` yet
    # the same records cannot be sent twice while they wait, so the second
    # job (told to leave clashing records out) is a copy of the first
    jobs = srv._llm_jobs_load(ann)
    jobs.append({**jobs[-1], "id": "job-skip", "on_clash": "skip"})
    srv._llm_jobs_save(ann, jobs)
    job_skip = "job-skip"
    # meanwhile another schema writes `seat` onto record 1
    assert srv._fold_structured(Path(ann) / "p1.json", 0, {"name": "A", "seat": "Budapest", "founded": None},
                                "identity", "m", "t") is not None
    prov.status = "completed"
    prov.output_lines = [_answer("rec|1", {"seat": "Wien", "capital": 5}),
                         _answer("rec|2", {"seat": "Wien", "capital": 7})]
    # the default: nothing is applied, the field and its schema are named
    r = client.post("/api/llm_batch/apply", params={"folder": ann, "job": job_stop})
    assert r.status_code == 409 and 'field "seat"' in r.json()["detail"] and '"identity"' in r.json()["detail"]
    assert "capital" not in _head(project, "p2", 1)["data"] and _head(project, "p1", 0)["data"]["seat"] == "Budapest"
    # the job that was told to leave such records out applies the rest and names them
    r = client.post("/api/llm_batch/apply", params={"folder": ann, "job": job_skip})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["applied_cells"] == 1 and d["n_clash"] == 1 and d["clashes"][0]["id"] == 1
    assert d["clash_text"].startswith("Left out: ")
    st2 = _head(project, "p2", 1)
    assert st2["data"]["capital"] == 7 and st2["data"]["name"] == "Hand"      # folded into the old object
    assert st2["schemas"] == ["identity", "reuses_seat"] and st2["parts"]["reuses_seat"]["batch_job"] == job_skip
    assert _head(project, "p1", 0)["data"]["seat"] == "Budapest" and "capital" not in _head(project, "p1", 0)["data"]


def test_batch_lane_refuses_local_models(client, project, monkeypatch):
    monkeypatch.setattr(srv, "_make_llm_client", lambda model: object())
    r = client.post(f"/api/project/{project}/extract-records/submit",
                    json={"schema_name": "identity", "model": "tk:vllm/some-model"})
    assert r.status_code == 400 and "batch service" in r.text
