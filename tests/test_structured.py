"""app/structured.py — one JSON per shape, extended schema by schema
(07 P9 item 9). Pure functions: who wrote which field, the fold-in of a
model answer, the clash rule, the per-field hand-edit mark."""
import pytest

from app import structured as st


def test_an_object_from_before_parts_reads_as_one_part_of_its_schema():
    old = {"schema_name": "identity", "llm": {"name": "a", "seat": "b"}, "data": {"name": "a", "seat": "b"},
           "edited": False, "model": "m", "ts": "t"}
    assert st.parts_of(old) == {"identity": {"fields": ["name", "seat"], "model": "m", "ts": "t"}}
    assert st.has_schema(old, "identity") and not st.has_schema(old, "other")
    assert st.schemas_of(None) == [] and st.parts_of({"schema_name": "x"}) == {}
    # no model copy: the data's keys
    assert st.parts_of({"schema_name": "identity", "llm": {}, "data": {"name_hu": "A"}})["identity"]["fields"] == ["name_hu"]
    # edited on the whole object: the fields that differ from the model's copy
    assert st.edited_fields_of({"edited": True, "llm": {"name": "old", "seat": "b"},
                                "data": {"name": "Hand", "seat": "b"}}) == ["name"]
    assert st.edited_fields_of({"edited": False, "llm": {"a": 1}, "data": {"a": 2}}) == []
    assert st.schema_fields({"type": "object", "properties": {"a": {}, "b": {}}}) == ["a", "b"]
    assert st.schema_fields(None) == []


def test_fold_adds_a_second_schema_and_keeps_everything_else():
    one = st.fold(None, {"name": "A", "seat": "B"}, "identity", "m1", "t1", {"record": {"group_id": 7}})
    assert one["schema_name"] == "identity" and one["schemas"] == ["identity"] and one["record"] == {"group_id": 7}
    assert one["data"] == {"name": "A", "seat": "B"} and one["edited"] is False and one["edited_fields"] == []
    two = st.fold(one, {"officers": [1]}, "officers", "m2", "t2")
    assert two["data"] == {"name": "A", "seat": "B", "officers": [1]}
    assert two["llm"] == {"name": "A", "seat": "B", "officers": [1]}
    assert two["schema_name"] == "identity" and two["schemas"] == ["identity", "officers"]
    assert two["parts"]["identity"] == {"fields": ["name", "seat"], "model": "m1", "ts": "t1"}
    assert two["parts"]["officers"] == {"fields": ["officers"], "model": "m2", "ts": "t2"}
    assert two["model"] == "m2" and two["record"] == {"group_id": 7}          # the record note stays
    assert one["data"] == {"name": "A", "seat": "B"}                          # the input is not changed


def test_the_same_schema_again_replaces_its_own_fields_only():
    two = st.fold(st.fold(None, {"name": "A", "seat": "B"}, "identity", "m", "t"),
                  {"officers": [1]}, "officers", "m", "t")
    again = st.fold(two, {"name": "A2", "founded": 1866}, "identity", "m3", "t3")
    # `seat` is no longer answered by the schema: gone; the order of what stays is kept
    assert again["data"] == {"name": "A2", "officers": [1], "founded": 1866}
    assert again["parts"]["identity"]["fields"] == ["name", "founded"]
    assert again["parts"]["officers"]["fields"] == ["officers"]
    assert again["schemas"] == ["identity", "officers"]


def test_a_field_that_is_there_from_elsewhere_is_a_clash_never_a_merge():
    one = st.fold(None, {"name": "A", "seat": "B"}, "identity", "m", "t")
    assert st.clashes(one, "content", ["seat", "capital"]) == [{"field": "seat", "owner": "identity"}]
    assert st.clashes(one, "identity", ["seat", "name"]) == []                # its own fields
    assert st.clashes(None, "content", ["seat"]) == []
    with pytest.raises(st.FieldClash) as e:
        st.fold(one, {"seat": "X", "capital": 1}, "content", "m", "t")
    assert e.value.clashes == [{"field": "seat", "owner": "identity"}]
    assert str(e.value) == 'field "seat" is already there (from schema "identity")'
    # a field typed in by hand belongs to no schema
    hand = st.apply_edit(one, {"name": "A", "seat": "B", "note": "x"})
    assert st.clashes(hand, "content", ["note"]) == [{"field": "note", "owner": None}]
    assert st.clash_text([{"field": "note", "owner": None}]) == 'field "note" is already there (added by hand)'
    # an object typed in with no schema name: the same
    assert st.clashes({"data": {"a": 1}, "edited": True}, "content", ["a"]) == [{"field": "a", "owner": None}]
    with pytest.raises(ValueError):
        st.fold(one, ["not", "an", "object"], "identity", "m", "t")


def test_hand_edits_are_marked_per_field_and_survive_a_rerun():
    two = st.fold(st.fold(None, {"name": "A", "seat": "B"}, "identity", "m", "t"),
                  {"officers": [1]}, "officers", "m", "t")
    ed = st.apply_edit(two, {"name": "A", "seat": "Pest", "officers": [1]}, "identity", "now")
    assert ed["edited"] is True and ed["edited_fields"] == ["seat"] and ed["ts_edited"] == "now"
    assert ed["schema_name"] == "identity" and ed["llm"]["seat"] == "B"       # the model's copy is kept
    re = st.fold(ed, {"name": "A9", "seat": "Buda"}, "identity", "m", "t2")
    assert re["data"] == {"name": "A9", "seat": "Pest", "officers": [1]} and re["llm"]["seat"] == "Buda"
    assert re["edited_fields"] == ["seat"] and re["edited"] is True
    # a field removed by hand stays removed when its schema runs again
    cut = st.apply_edit(two, {"name": "A", "officers": [1]})
    assert cut["edited_fields"] == ["seat"]
    assert "seat" not in st.fold(cut, {"name": "A", "seat": "B"}, "identity", "m", "t")["data"]
    # …and no longer blocks another schema from writing it
    other = st.fold(cut, {"seat": "Wien"}, "content", "m", "t")
    assert other["data"]["seat"] == "Wien" and other["parts"]["content"]["fields"] == ["seat"]
    assert "seat" not in other["parts"]["identity"]["fields"] and other["edited_fields"] == []


def test_an_unnamed_schema_and_the_summary():
    a = st.fold(None, {"x": 1}, None, "m", "t")
    assert a["schema_name"] is None and a["schemas"] == [] and st.has_schema(a, None)
    b = st.fold(a, {"x": 2}, "", "m", "t2")                                   # unnamed again: replaced
    assert b["data"] == {"x": 2}
    s = st.summary(st.fold(st.fold(None, {"name": "A"}, "identity", "m", "t"), {"o": []}, "officers", "m2", "t2",
                           {"record": {"group_id": 1}}))
    assert s["schemas"] == ["identity", "officers"] and s["schema_name"] == "identity" and s["record"] is True
    assert s["parts"]["officers"] == {"fields": ["o"], "model": "m2", "ts": "t2"} and s["data"] == {"name": "A", "o": []}
    assert st.summary(None) is None
    assert st.summary({"schema_name": "x", "llm": {"a": 1}})["data"] == {"a": 1}
