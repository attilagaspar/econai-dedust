"""One JSON per shape, extended schema by schema (07 P9 item 9).

`shape["structured"]` holds ONE object (`data`). A model call with a schema
writes only the fields that schema names; a call with another schema is
folded into the same object. Who wrote what is kept inside:

    {"schema_name": "identity",              # the first schema (old readers)
     "schemas": ["identity", "officers"],    # every schema, in order of arrival
     "parts": {"identity": {"fields": [...], "model": ..., "ts": ...},
               "officers": {"fields": [...], "model": ..., "ts": ...}},
     "llm":  {...},                          # the model's answers, all fields
     "data": {...},                          # the same with the hand edits
     "edited": true, "edited_fields": ["seat"],
     "model": ..., "ts": ...,                # the last run
     "record": {...}}                        # record-level objects only

Rules:
  * a field belongs to the schema that wrote it;
  * a field that is already there and belongs to something else is a CLASH:
    never a silent merge, the caller decides (stop / leave the record out);
  * running the SAME schema again replaces its own fields, except the ones
    edited by hand;
  * objects written before this module (no `parts`) read as one part owned
    by their `schema_name`.

Pure functions, no I/O. Generic: nothing here knows what the fields mean.
"""
from __future__ import annotations

UNNAMED = "(unnamed)"
_MISSING = object()


class FieldClash(Exception):
    """A schema names a field the object already holds from elsewhere."""

    def __init__(self, clashes: list):
        self.clashes = clashes
        super().__init__(clash_text(clashes))


def _nm(schema_name) -> str:
    return (schema_name or "").strip() or UNNAMED


def clash_text(clashes: list) -> str:
    return "; ".join(
        f'field "{c["field"]}" is already there '
        + (f'(from schema "{c["owner"]}")' if c.get("owner") else "(added by hand)")
        for c in clashes)


def data_of(st):
    """The object itself: the hand-edited copy over the model's."""
    if not isinstance(st, dict):
        return None
    obj = st.get("data") if st.get("data") is not None else st.get("llm")
    return obj if isinstance(obj, dict) else None


def schema_fields(schema) -> list:
    """The fields a schema names: its top-level properties."""
    if not isinstance(schema, dict):
        return []
    return list((schema.get("properties") or {}).keys())


def parts_of(st) -> dict:
    """{schema: {"fields": [...], "model", "ts", ...}} — a copy. An object
    from before `parts` is one part owned by its `schema_name`."""
    if not isinstance(st, dict):
        return {}
    parts = st.get("parts")
    if isinstance(parts, dict):
        return {str(k): {**v, "fields": list(v.get("fields") or [])}
                for k, v in parts.items() if isinstance(v, dict)}
    src = st.get("llm") if isinstance(st.get("llm"), dict) and st.get("llm") else st.get("data")
    if not isinstance(src, dict):
        return {}
    part = {"fields": list(src.keys())}
    for k in ("model", "ts", "batch_job"):
        if st.get(k) is not None:
            part[k] = st[k]
    return {_nm(st.get("schema_name")): part}


def schemas_of(st) -> list:
    return list(parts_of(st).keys())


def has_schema(st, schema_name) -> bool:
    return _nm(schema_name) in parts_of(st)


def edited_fields_of(st) -> list:
    """Fields changed by hand. An object from before per-field marks
    (`edited` on the whole) counts every field that differs from the
    model's copy."""
    if not isinstance(st, dict):
        return []
    ef = st.get("edited_fields")
    if isinstance(ef, list):
        return [str(f) for f in ef]
    if not st.get("edited"):
        return []
    data = st.get("data") if isinstance(st.get("data"), dict) else {}
    llm = st.get("llm") if isinstance(st.get("llm"), dict) else {}
    return [k for k in list(data) + [k for k in llm if k not in data]
            if data.get(k, _MISSING) != llm.get(k, _MISSING)]


def clashes(st, schema_name, fields) -> list:
    """[{"field", "owner"}] for every field of `fields` that the object
    already holds and that `schema_name` did not write. `owner` is the
    schema that wrote it, or None (typed in by hand)."""
    data = data_of(st) or {}
    if not data:
        return []
    parts = parts_of(st)
    own = set((parts.get(_nm(schema_name)) or {}).get("fields") or [])
    owner_of = {}
    for pname, p in parts.items():
        for f in p["fields"]:
            owner_of.setdefault(f, None if pname == UNNAMED else pname)
    return [{"field": f, "owner": owner_of.get(f)}
            for f in fields if f in data and f not in own]


def fold(prev, parsed: dict, schema_name, model, ts, extra: dict | None = None) -> dict:
    """The stored object after a model answer `parsed` for `schema_name`.
    Raises FieldClash when the answer names a field the object holds from
    elsewhere. `extra` (e.g. {"record": ..., "batch_job": ...}) is set on
    the object; `batch_job` is also noted on the schema's part."""
    if not isinstance(parsed, dict):
        raise ValueError("the model returned a non-object")
    prev = prev if isinstance(prev, dict) else {}
    name = _nm(schema_name)
    cl = clashes(prev, schema_name, list(parsed))
    if cl:
        raise FieldClash(cl)
    parts = parts_of(prev)
    own = set((parts.get(name) or {}).get("fields") or [])
    old_data = data_of(prev) or {}
    old_llm = prev.get("llm") if isinstance(prev.get("llm"), dict) else {}
    edited = edited_fields_of(prev)
    eset = set(edited)

    data = {}
    for k, v in old_data.items():              # keep the order of what is there
        if k in own and k not in eset:
            if k in parsed:
                data[k] = parsed[k]            # its own field, refreshed
            # else: the schema no longer answers it — gone
        else:
            data[k] = v
    for k, v in parsed.items():
        if k in data:
            continue
        if k in eset and k in own:
            continue                           # removed by hand: stays removed
        data[k] = v
        if k in eset:                          # a mark left by another schema's field
            edited = [f for f in edited if f != k]
    llm = {k: v for k, v in old_llm.items() if k not in own}
    llm.update(parsed)

    new_fields = list(parsed.keys())
    for pname, p in parts.items():             # one owner per field
        if pname != name:
            p["fields"] = [f for f in p["fields"] if f not in parsed]
    part = {"fields": new_fields, "model": model, "ts": ts}
    extra = dict(extra or {})
    if extra.get("batch_job") is not None:
        part["batch_job"] = extra["batch_job"]
    parts[name] = part

    out = {k: v for k, v in prev.items()
           if k not in ("schema_name", "schemas", "parts", "llm", "data", "edited",
                        "edited_fields", "model", "ts", "batch_job")}
    named = [p for p in parts if p != UNNAMED]
    out.update({
        "schema_name": named[0] if named else None,
        "schemas": named,
        "parts": parts,
        "llm": llm,
        "data": data,
        "edited": bool(edited),
        "edited_fields": edited,
        "model": model, "ts": ts,
    })
    out.update(extra)
    return out


def apply_edit(prev, data: dict, schema_name=None, ts=None) -> dict:
    """The stored object after a hand edit: `data` replaces the object, and
    every top-level field whose value changed is marked as edited by hand
    (so a later run of its schema leaves it alone)."""
    prev = dict(prev) if isinstance(prev, dict) else {}
    old = data_of(prev)
    edited = edited_fields_of(prev)
    base = old if old is not None else {}
    for k in list(data) + [k for k in base if k not in data]:
        if data.get(k, _MISSING) != base.get(k, _MISSING) and k not in edited:
            edited.append(k)
    had_parts = isinstance(prev.get("parts"), dict)
    out = dict(prev)
    out["data"] = data
    out["edited"] = True
    out["edited_fields"] = edited
    if not had_parts and schema_name is not None:
        out["schema_name"] = schema_name       # an object typed in by hand
    if ts:
        out["ts_edited"] = ts
    return out


def summary(st) -> dict | None:
    """What the lists show: schemas, when, by what, edited, the data."""
    if not isinstance(st, dict):
        return None
    parts = parts_of(st)
    named = [p for p in parts if p != UNNAMED]
    return {"schema_name": st.get("schema_name") or (named[0] if named else None),
            "schemas": named,
            "parts": {k: {"fields": v["fields"], "model": v.get("model"), "ts": v.get("ts")}
                      for k, v in parts.items()},
            "ts": st.get("ts"), "model": st.get("model"),
            "edited": bool(st.get("edited")),
            "edited_fields": edited_fields_of(st),
            "record": bool(st.get("record")),
            "data": st.get("data") if st.get("data") is not None else st.get("llm")}
