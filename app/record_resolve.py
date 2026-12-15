"""Record-level entity resolution (knowledge_base/13 §2, step E3).

A record (the fragments behind one `group_id`) resolves to an entity of a
shared authority file with one of three outcomes (13 §2.2):

    same       → a slice on the existing entity (+ the printed name as alias)
    new        → a new entity minted from the record
    successor  → a new entity plus a typed edge from the predecessor

The decision is stored on the record's HEAD fragment as `shape["authority"]`
(the same field cells carry, so the editor shows it), with `record` and
`outcome` keys. The authority file receives entities, aliases, slices and
edges only — never per-page decisions (13 §5.2).

What this module knows: how to turn a record's identity object (the
structured extraction of 13 §1b, when present) or its name text into
queries, blocking boosts (seat, founding year, county, legal form — soft,
authority-agnostic: they compare slice attrs of the same names) and the
slice / aliases written back. It knows nothing about firms.
"""
from __future__ import annotations

import re

# Soft ranking boosts (on top of the string score; the accept floor is
# still judged on the raw similarity, like the parent boost for places).
BOOST_SEAT     = 12.0
BOOST_FOUNDED  = 10.0
BOOST_COUNTY   = 4.0
BOOST_FORM     = 3.0
BOOST_COURT    = 8.0    # ledger: the same registering court
BOOST_ISSUE    = 25.0   # ledger: the entity has an event in the issue this row cites
BOOST_KEY      = 40.0   # ledger: the entity holds this row's registry position (court + folio)

IDENT_KEYS = ("serial_no", "name_hu", "name_de", "other_names", "legal_form", "seat",
              "county", "address", "founded", "charter_until", "capital_nominal",
              "capital_paid_in", "currency", "notes",
              # ledger sources (13 §6b): the registering court, the event's date
              # and kind, the issue the row was printed in and the one it cites,
              # the registry position
              "court", "event_date", "event_type", "issue", "issue_ref", "registry_no")

OUTCOMES = ("same", "new", "successor")


def unspace(text: str) -> str:
    """Collapse letter-spaced print ("Z i n n e r  M ó r i t z", "Wessely
    S a l a m o n": the PDF text layer of a spaced-out name) into words: a
    run of three or more single-character tokens separated by single
    spaces is joined; two or more spaces (or a line break) separate words;
    everything else keeps its spacing (whitespace normalised)."""
    t = str(text or "").strip()
    if not t:
        return ""
    out = []
    for part in re.split(r"\s{2,}|\n", t):
        toks = [x for x in part.split(" ") if x != ""]
        merged, run = [], []

        def _flush():
            if len(run) >= 3:
                merged.append("".join(run))
            else:
                merged.extend(run)
            run.clear()
        for tok in toks:
            if len(tok) == 1:
                run.append(tok)
            else:
                _flush(); merged.append(tok)
        _flush()
        if merged:
            out.append(" ".join(merged))
    return " ".join(out)


def identity_of(structured) -> dict:
    """The identity fields from a record's structured object (data over
    llm), restricted to the known keys; {} when there is none."""
    if not isinstance(structured, dict):
        return {}
    obj = structured.get("data") if structured.get("data") is not None else structured.get("llm")
    if not isinstance(obj, dict):
        return {}
    return {k: obj.get(k) for k in IDENT_KEYS if obj.get(k) not in (None, "", [])}


def queries_for(record_name: str, ident: dict) -> list:
    """[(query, lang)] in priority order: Hungarian name, German name, other
    names, then the record's own text when nothing structured exists."""
    out = []
    if ident.get("name_hu"):
        out.append((str(ident["name_hu"]), "hu"))
    if ident.get("name_de"):
        out.append((str(ident["name_de"]), "de"))
    for o in ident.get("other_names") or []:
        if isinstance(o, dict) and o.get("name"):
            out.append((str(o["name"]), o.get("lang")))
        elif isinstance(o, str) and o.strip():
            out.append((o.strip(), None))
    if not out and (record_name or "").strip():
        out.append((record_name.strip(), None))
    return out


def _norm(s) -> str:
    s = str(s or "").strip().casefold()
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _year(v):
    try:
        return int(str(v).strip()[:4])
    except (TypeError, ValueError):
        return None


def _fold(s) -> str:
    try:
        from unidecode import unidecode
        s = unidecode(str(s or ""))
    except ImportError:
        s = str(s or "")
    return _norm(s)


def seats_agree(a, b):
    """True / False / None (unknown). Tolerates spelling and accents
    (Bártfa ~ Bartfa, Deés ~ Déés), an abbreviated first part (B.-Csaba ~
    Békés-Csaba), and one name containing the other (Gyergyó-Szent-Miklós
    ~ Gyergyó); different towns disagree."""
    if not a or not b:
        return None
    fa, fb = _fold(a), _fold(b)
    if not fa or not fb:
        return None
    if fa == fb or fa in fb or fb in fa:
        return True
    ta, tb = fa.split(), fb.split()
    if ta and tb and ta[-1] == tb[-1]:               # same last part: B.-Csaba / Békés-Csaba
        return True
    try:
        from rapidfuzz import fuzz
        return fuzz.ratio(fa, fb) >= 85
    except ImportError:
        import difflib
        return difflib.SequenceMatcher(None, fa, fb).ratio() * 100 >= 85


# words of a court's printed name that carry no identity ("kir. törvényszék",
# "k. és v. törv." = commercial and exchange court): the town adjective is the key
_COURT_NOISE = {"kiralyi", "kir", "k", "es", "v", "torvenyszek", "torvenyszeki", "torvenyszel", "torveny",
                "torv", "tvszk", "tszek", "tszk", "birosag", "a", "az", "kereskedelmi", "valto", "ker", "kerti"}


def court_key(s) -> str:
    """The town adjective(s) of a court name, folded: 'Budapesti k. és v.
    törv.' and 'Budapesti törvényszék' → 'budapesti'."""
    return " ".join(t for t in _fold(s).split() if t not in _COURT_NOISE and len(t) > 1)


def courts_agree(a, b):
    """True / False / None (unknown): the same registering court under its
    printed variants (abbreviations, 'Sz.-fehérvári' ~ 'Székesfehérvári')."""
    if not a or not b:
        return None
    ka, kb = court_key(a), court_key(b)
    if not ka or not kb:
        return None
    if ka == kb or ka in kb or kb in ka:
        return True
    la, lb = ka.split()[-1], kb.split()[-1]
    if min(len(la), len(lb)) >= 5 and (la.endswith(lb) or lb.endswith(la)):
        return True
    try:
        from rapidfuzz import fuzz
        return fuzz.ratio(ka, kb) >= 85
    except ImportError:
        return False


def years_agree(a, b):
    ya, yb = _year(a), _year(b)
    if ya is None or yb is None:
        return None
    return ya == yb


def entity_folios(entity: dict) -> dict:
    """{court key: {folios}} the entity's events were printed under — the
    registry positions it holds (a ledger entity has one per court)."""
    out: dict = {}
    ecourt = (entity.get("attrs") or {}).get("court")
    for sl in entity.get("slices") or []:
        rn = sl.get("registry_no") if isinstance(sl.get("registry_no"), dict) else None
        court = (sl.get("attrs") or {}).get("court") or ecourt
        if rn and rn.get("folio") is not None and court:
            ck = court_key(court)
            if ck:
                out.setdefault(ck, set()).add(int(rn["folio"]))
    return out


def folio_agrees(ident: dict, entity: dict):
    """True when the entity holds the row's registry position (court +
    folio), False when it holds a DIFFERENT folio at that court — another
    registry entry, whatever the name says — None when either side has no
    folio yet (1876 entities learn theirs from their first 1877 event)."""
    rn = ident.get("registry_no") if isinstance(ident.get("registry_no"), dict) else None
    if not rn or rn.get("folio") is None or not ident.get("court"):
        return None
    held = entity_folios(entity).get(court_key(ident["court"]))
    if not held:
        return None
    return int(rn["folio"]) in held


def slices_by_relevance(entity: dict, as_of=None) -> list:
    """The entity's slices from the least to the most relevant for a record
    of the year `as_of`: the slice nearest in time comes last (at the same
    distance the earlier year, then the one added later). Without `as_of`
    the latest year comes last. Slices without a year come first. The order
    the sources were PROCESSED in plays no part: filling in a year between
    two resolved ones changes nothing for the years around it."""
    ref = _year(as_of)

    def key(pair):
        i, sl = pair
        y = _year(sl.get("as_of"))
        if y is None:
            return (0, 0, 0, i)
        if ref is None:
            return (1, y, 0, i)
        return (1, -abs(y - ref), 1 if y <= ref else 0, i)
    return [sl for _i, sl in sorted(enumerate(entity.get("slices") or []), key=key)]


def entity_facts(entity: dict, as_of=None) -> dict:
    """seat / county / founded / legal_form / court of an entity as ONE
    value each: from the slice nearest in time to `as_of` that states it
    (see `slices_by_relevance`), falling back through the other slices and
    the top-level attrs. This is what is shown; whether a record's fact
    agrees is asked of every observation (`fact_agrees`)."""
    facts = {}
    layers = [entity.get("attrs") or {}] + [sl.get("attrs") or {} for sl in slices_by_relevance(entity, as_of)]
    for layer in layers:
        for k in ("seat", "county", "founded", "legal_form", "court"):
            if layer.get(k) not in (None, ""):
                facts[k] = layer[k]
    return facts


def fact_agrees(same, value, entity: dict, key: str, as_of=None) -> tuple:
    """(agrees, year) for a record's `value` of the fact `key` against EVERY
    observation of the entity (its slices and top-level attrs): a firm that
    moved, or whose founding year is printed as the re-foundation in one
    volume, is still itself. `same(a, b)` answers True / False / None.

    agrees: True when any observation agrees, False when the entity states
    the fact and none agrees, None when either side is silent. year: the
    year of the agreeing observation when it is NOT the value shown by
    `entity_facts` (so the reader can be told "as in 1877"), else None."""
    if value in (None, ""):
        return None, None
    shown = entity_facts(entity, as_of).get(key)
    verdict = None
    obs = [(sl.get("attrs") or {}, _year(sl.get("as_of"))) for sl in reversed(slices_by_relevance(entity, as_of))]
    obs.append((entity.get("attrs") or {}, None))
    for attrs, year in obs:                      # most relevant first
        v = attrs.get(key)
        if v in (None, ""):
            continue
        r = same(value, v)
        if r:
            return True, (None if same(value, shown) else year)
        if r is False:
            verdict = False
    return verdict, None


def _same_text(a, b):
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return None
    return na == nb


def boost_for(entity: dict, ident: dict, as_of=None) -> tuple:
    """(boost, reasons) comparing the record's identity with the entity's
    facts: seat, founding year, county and legal form against every
    observation (`fact_agrees`), the court against the one nearest in time."""
    if not ident or not entity:
        return 0.0, []
    b, why = 0.0, []
    for key, same, pts, label in (("seat", seats_agree, BOOST_SEAT, "seat"),
                                  ("founded", years_agree, BOOST_FOUNDED, "founded"),
                                  ("county", _same_text, BOOST_COUNTY, "county"),
                                  ("legal_form", _same_text, BOOST_FORM, "legal_form")):
        ok, year = fact_agrees(same, ident.get(key), entity, key, as_of)
        if ok:
            b += pts; why.append(f"{label} (as in {year})" if year else label)
    if courts_agree(ident.get("court"), entity_facts(entity, as_of).get("court")):
        b += BOOST_COURT; why.append("court")
    return b, why


def merged_entity(raw_by_id: dict, members: dict | None, cid: str) -> dict:
    """The entity as the duplicate_of edges make it (13 §5.3): the survivor's
    own record with the slices and aliases of the entities merged into it
    folded in (`members` = {survivor: [merged ids]}, from the authority
    index) and its missing facts filled from them. Derived, never stored:
    the ids stay, the edge is the only fact written."""
    ent = raw_by_id.get(cid) or {}
    losers = [raw_by_id.get(x) for x in (members or {}).get(cid) or []]
    losers = [x for x in losers if x]
    if not losers:
        return ent
    out = dict(ent)
    slices = list(ent.get("slices") or [])
    for l in losers:
        slices.extend(l.get("slices") or [])
    out["slices"] = sorted(slices, key=lambda sl: str(sl.get("as_of") if sl.get("as_of") is not None else ""))
    seen = {_norm(ent.get("name") or "")}
    aliases = []
    for a in ent.get("aliases") or []:
        if a.get("name") and _norm(a["name"]) not in seen:
            seen.add(_norm(a["name"])); aliases.append(a)
    for l in losers:
        for a in [{"name": l.get("name"), "source": "duplicate_of"}] + list(l.get("aliases") or []):
            if a.get("name") and _norm(a["name"]) not in seen:
                seen.add(_norm(a["name"])); aliases.append(a)
    out["aliases"] = aliases
    attrs = {}
    for l in losers:
        for k, v in (l.get("attrs") or {}).items():
            if v not in (None, ""):
                attrs.setdefault(k, v)
    attrs.update({k: v for k, v in (ent.get("attrs") or {}).items() if v not in (None, "")})
    out["attrs"] = attrs
    out["merged_from"] = [l.get("id") for l in losers]
    return out


def other_slice_from(entity: dict, source: str, except_gid=None):
    """The slice the entity already carries from `source` (another record of
    the same source), unless that slice is this very record's; else None."""
    for sl in entity.get("slices") or []:
        if sl.get("source") != source:
            continue
        prov = sl.get("provenance") or {}
        if except_gid is not None and prov.get("group_id") == except_gid:
            continue
        return sl
    return None


def has_slice_from(entity: dict, source: str, except_gid=None) -> bool:
    """True when the entity already carries a slice from `source` (another
    record of the same source), unless that slice is this very record's."""
    return other_slice_from(entity, source, except_gid) is not None


def first_seen(entity: dict):
    """The earliest source year an entity was observed in (its slices)."""
    years = [_year(sl.get("as_of")) for sl in (entity.get("slices") or [])]
    years = [y for y in years if y]
    return min(years) if years else None


def founded_after_seen(ident: dict, entity: dict):
    """True when the record's founding year is LATER than the earliest year
    the candidate entity was already observed in. Shown to the user and the
    judge, not a veto: the printed year is often the re-foundation or the
    change of legal form of the same firm (13 §5.4). None when unknown."""
    fy, seen = _year(ident.get("founded")), first_seen(entity)
    if fy is None or seen is None:
        return None
    return fy > seen


def merge_candidates(per_query: list, raw_by_id: dict, ident: dict, k: int = 8,
                     rescore=None, exclude_source: str | None = None, own_gid=None,
                     members: dict | None = None, cited: set | None = None,
                     keyed: set | None = None, pointed: set | None = None,
                     as_of=None, keep: set | None = None) -> list:
    """Union of the matcher's candidate lists (one per query), best score per
    entity, blocking boosts applied for ranking; `score` is the string
    similarity (re-scored by `rescore(query, matched)` when given — the
    record lane compares WHOLE names, so sharing a generic word is not a
    match) so callers can judge the accept floor on it.

    A directory lists a firm once: an entity that already holds a slice
    from `exclude_source` (another record of this same source) is never a
    candidate — so a bootstrap mints every record, and a dry run says what
    the real run does. Candidates are survivors (the matcher collapses
    duplicates), so the slices and facts looked at are the merged group's
    (`members`, see `merged_entity`). The ids in `keep` are listed all the
    same (an entity a model named for this record), each with
    `in_source_gid`: the other record of this source it already holds.

    An entity found by its id (`via` "id") keeps its score: an id has no
    name to compare.

    `as_of` is the year of the source being resolved: the facts shown and
    `last_slice` are those of the entity's slice nearest to it in time,
    whatever order the sources were processed in; seat and founding year
    agree when ANY observation of the entity agrees (`fact_agrees`), and
    `seat_agree_as_of` / `year_agree_as_of` name the year when that is not
    the one shown."""
    best: dict = {}
    for q, lang, cands in per_query:
        for c in cands:
            cid = c.get("id")
            if not cid:
                continue
            if (exclude_source and not (keep and cid in keep)
                    and has_slice_from(merged_entity(raw_by_id, members, cid), exclude_source, own_gid)):
                continue
            score = c.get("score", 0)
            if rescore is not None and c.get("via") != "id":
                score = rescore(q, c.get("matched") or "")
            cur = best.get(cid)
            if not cur or score > cur["score"]:
                best[cid] = {**c, "score": float(score), "query": q, "query_lang": lang}
    out = []
    for cid, c in best.items():
        ent = merged_entity(raw_by_id, members, cid)
        b, why = boost_for(ent, ident, as_of)
        if cited and cid in cited:            # the row cites the issue this entity was printed in
            b += BOOST_ISSUE; why.append("cited issue")
        is_keyed = bool(keyed and cid in keyed)
        if is_keyed:                          # the entity holds this row's registry position
            b += BOOST_KEY; why.append("registry key")
        is_pointed = bool(pointed and cid in pointed)
        if is_pointed:                        # "Lásd az előbbi bejegyzést": the entry printed above
            b += BOOST_KEY; why.append("cites the entry above")
        facts = entity_facts(ent, as_of)
        slices = slices_by_relevance(ent, as_of)
        last = slices[-1] if slices else {}
        seat_ok, seat_year = fact_agrees(seats_agree, ident.get("seat"), ent, "seat", as_of)
        year_ok, year_year = fact_agrees(years_agree, ident.get("founded"), ent, "founded", as_of)
        other = other_slice_from(ent, exclude_source, own_gid) if exclude_source else None
        out.append({**c, "boost": b, "boost_why": why, "ranked": c["score"] + b,
                    "in_source_gid": ((other.get("provenance") or {}).get("group_id") if other else None),
                    "keyed": is_keyed, "pointed": is_pointed,
                    "facts": facts, "n_slices": len(slices),
                    "seat_agree": seat_ok, "seat_agree_as_of": seat_year,
                    "year_agree": year_ok, "year_agree_as_of": year_year,
                    "court_agree": courts_agree(ident.get("court"), facts.get("court")),
                    "folio_agree": folio_agrees(ident, ent),
                    "first_seen": first_seen(ent),
                    "founded_after_seen": founded_after_seen(ident, ent),
                    "last_slice": {"as_of": last.get("as_of"), "source": last.get("source"),
                                   "name": last.get("name"), "provenance": last.get("provenance"),
                                   "seq": last.get("seq")},
                    "aliases": [a.get("name") for a in (ent.get("aliases") or []) if a.get("name")][:6],
                    "merged_from": ent.get("merged_from") or []})
    out.sort(key=lambda c: (-c["ranked"], c.get("id") or ""))
    return out[:k]


# Decision tiers (13 §2.3). `score` is the rarity-weighted whole-name
# similarity; facts are the record's identity vs the entity's.
SURE_NAME   = 95.0   # accept unless BOTH seat and year contradict
GOOD_NAME   = 85.0   # accept when no known fact contradicts
WEAK_NAME   = 70.0   # accept only when seat AND year agree (corroboration)


def decide3(cands: list, floor: float = GOOD_NAME, margin: float = 5.0) -> tuple:
    """(decision, reason, held_back) for the ranked candidates of one record:
    decision 'same' (cands[0]) or 'open'. `floor` is the GOOD tier; the
    SURE and WEAK tiers sit at fixed distances above / below it. A match
    the tiers would accept is still held back when the runner-up is close
    both on the name and after the boosts (a boosted wrong candidate must
    not cloud a clear name).

    `held_back` is True for an open record one of whose candidates may still
    be the same entity: the name is at least in the WEAK tier but a fact
    contradicts or is missing, or the runner-up is too close, or the
    top-ranked candidate (facts agree, name too different) stands before
    another whose name is in the WEAK tier. Such a record is a question
    for a human, not a new entity. It is False when there is no candidate,
    no candidate's name is close enough, or the court / registry position
    says it is another entry."""
    if not cands:
        return "open", "no candidate", False
    best = cands[0]
    sc = best.get("score", 0.0)
    sa, ya = best.get("seat_agree"), best.get("year_agree")
    if best.get("court_agree") is False:        # another court = another registry entry (13 §6b)
        return "open", "court differs", False
    if best.get("folio_agree") is False:        # it holds another folio at this court: another entry
        return "open", "registry position differs", False
    if best.get("keyed"):                       # the registry position IS the identity: a rename keeps it
        return "same", "registry key", False
    if best.get("pointed"):                     # an explicit pointer to the entry above
        return "same", "cites the entry above", False
    sure, weak = floor + (SURE_NAME - GOOD_NAME), floor - (GOOD_NAME - WEAK_NAME)
    if sc >= sure:
        if sa is False and ya is False:
            return "open", "sure name but seat and year both contradict", True
        verdict, reason = "same", "sure name"
    elif sc >= floor:
        if sa is False or ya is False:
            return "open", "good name but a fact contradicts", True
        verdict, reason = "same", "good name, no fact contradicts"
    elif sc >= weak:
        if not (sa and ya):
            return "open", "weak name, not corroborated", True
        verdict, reason = "same", "weak name corroborated by seat and year"
    else:
        # the candidate ranked first by name + facts has too different a name;
        # one ranked below it may carry the name: never a new entity then
        if any(c.get("score", 0.0) >= weak and c.get("court_agree") is not False
               and c.get("folio_agree") is not False for c in cands[1:]):
            return "open", "name too different, but another candidate has a close name", True
        return "open", "name too different", False
    if len(cands) > 1:
        gap_raw = sc - cands[1].get("score", 0.0)
        gap_ranked = best.get("ranked", sc) - cands[1].get("ranked", cands[1].get("score", 0.0))
        if gap_raw < margin and gap_ranked < margin:
            return "open", f"ambiguous: runner-up within {margin}", True
    return verdict, reason, False


def decide(cands: list, floor: float = GOOD_NAME, margin: float = 5.0) -> tuple:
    """(decision, reason): `decide3` without the held-back flag."""
    return decide3(cands, floor, margin)[:2]


def aliases_from(ident: dict, source: str) -> list:
    out = []
    if ident.get("name_hu"):
        out.append({"name": str(ident["name_hu"]), "lang": "hu", "source": source})
    if ident.get("name_de"):
        out.append({"name": str(ident["name_de"]), "lang": "de", "source": source})
    for o in ident.get("other_names") or []:
        if isinstance(o, dict) and o.get("name"):
            out.append({"name": str(o["name"]), "lang": o.get("lang"), "source": source})
    return out


def display_name(record_name: str, ident: dict) -> str:
    """Hungarian name, else German, else the first other-language name (a
    firm printed only in Romanian, Serbian, Italian…), else the record's
    own text."""
    for o in ([ident.get("name_hu"), ident.get("name_de")]
              + [(x.get("name") if isinstance(x, dict) else x) for x in (ident.get("other_names") or [])]
              + [record_name]):
        if isinstance(o, str) and o.strip():
            return o.strip()
    return ""


def slice_from(ident: dict, record_name: str, project: str, stem: str, gid, seq,
               source_year, etype) -> dict:
    """The source-year slice a resolution writes to the entity."""
    attrs = {k: ident[k] for k in ("seat", "county", "founded", "charter_until", "legal_form",
                                   "capital_nominal", "capital_paid_in", "currency", "address",
                                   "serial_no", "name_de", "notes", "court") if ident.get(k) not in (None, "")}
    sl = {"as_of": source_year, "source": project, "type": etype,
          "name": display_name(record_name, ident) or None,
          "attrs": attrs,
          "provenance": {"project": project, "stem": stem, "group_id": gid},
          "seq": seq if seq is not None else gid}
    # ledger sources (13 §6b): the slice is a dated, typed event of the volume
    if ident.get("event_date"):
        sl["date"] = ident["event_date"]
    if ident.get("event_type"):
        sl["event"] = ident["event_type"]
    if ident.get("issue") is not None:
        sl["provenance"]["issue"] = ident["issue"]
    if isinstance(ident.get("registry_no"), dict):
        sl["registry_no"] = ident["registry_no"]
        if ident["registry_no"].get("sub") is not None and seq is None:
            sl["seq"] = ident["registry_no"]["sub"]
    return sl


def entity_attrs(ident: dict) -> dict:
    """Timeless-ish facts worth keeping at entity level at mint time."""
    return {k: ident[k] for k in ("legal_form", "founded", "seat", "court") if ident.get(k) not in (None, "")}


def mark(entity: dict | None, outcome: str, source: str, score, file: str, gid, ts: str,
         edge: dict | None = None, edges: list | None = None) -> dict:
    """What the head fragment stores under `authority`. `edge` is the
    succession edge the decision wrote; a successor of several entities also
    keeps them all under `edges` (`edge` is then the first)."""
    m = {"id": (entity or {}).get("id"), "name": (entity or {}).get("name"),
         "type": (entity or {}).get("type"), "source": source,
         "score": score, "ts": ts, "file": file,
         "outcome": outcome, "record": {"group_id": gid}}
    if edge:
        m["edge"] = {k: edge.get(k) for k in ("from", "to", "type")}
    if edges and len(edges) > 1:
        m["edges"] = [{k: e.get(k) for k in ("from", "to", "type")} for e in edges]
    return m


def undo_auto(data: dict, project: str, auto: list, human: list = ()) -> dict:
    """Take back a project's automatic resolutions in an authority, in place.

    `auto` and `human` are the project's record marks as they sit on the
    head fragments: {stem, idx, id, outcome, group_id}. For every automatic
    mark the slice it wrote (this source, same page and record number) is
    removed from its entity; an entity left without a slice of this source
    loses the aliases this source added; an entity the run minted and that
    holds no other slice is removed. Nothing a person did is touched: human
    marks and their slices stay, and an entity the run minted that has
    since been linked to another one (merged, succession) is left whole,
    with its marks. Ids of removed entities are never given out again
    (`id_scheme.last`). Running it twice changes nothing the second time.

    Returns {"counts", "undone": marks to drop from the pages, "kept_linked"}."""
    ents = data.get("entities") or []
    by_id = {e.get("id"): e for e in ents if e.get("id")}
    linked = set()
    for ed in data.get("edges") or []:
        linked.update(x for x in (ed.get("from"), ed.get("to")) if x)

    def key(m):
        return (m.get("id"), m.get("stem"), m.get("group_id"))

    def slice_key(eid, sl):
        prov = sl.get("provenance") or {}
        return (eid, prov.get("stem"), prov.get("group_id"))
    minted = {m.get("id") for m in auto if m.get("outcome") in ("new", "successor")}
    frozen = minted & linked                       # a person has built on these: leave them whole
    kept = [m for m in auto if m.get("id") in frozen]
    undone = [m for m in auto if m.get("id") not in frozen]
    c = {"marks": len(undone), "slices": 0, "aliases": 0, "entities": 0, "human_marks": len(human),
         "kept_linked": len(kept), "entities_kept_in_use": 0, "slices_missing": 0, "orphan_slices": 0}
    human_keys = {key(m) for m in human}
    touched = []
    for m in undone:
        e = by_id.get(m.get("id"))
        if e is None:                              # already gone (an earlier, interrupted undo)
            continue
        slices = e.get("slices") or []
        rest = [sl for sl in slices
                if not (sl.get("source") == project and slice_key(e["id"], sl) == key(m)
                        and key(m) not in human_keys)]
        if len(rest) == len(slices):
            c["slices_missing"] += 1
        else:
            c["slices"] += len(slices) - len(rest)
            e["slices"] = rest
        if e["id"] not in touched:
            touched.append(e["id"])
    remove = set()
    for eid in touched:
        e = by_id[eid]
        if not any(sl.get("source") == project for sl in e.get("slices") or []):
            al = e.get("aliases") or []
            rest = [a for a in al if not (isinstance(a, dict) and a.get("source") == project)]
            if len(rest) != len(al):
                c["aliases"] += len(al) - len(rest)
                e["aliases"] = rest
        if eid in minted:
            if e.get("slices"):
                c["entities_kept_in_use"] += 1     # another source resolved to it meanwhile
            else:
                remove.add(eid)
    if remove:
        scheme = data.get("id_scheme")
        prefix = (scheme or {}).get("prefix")
        if isinstance(scheme, dict) and prefix:
            nums = [int(i[len(prefix):]) for i in by_id if str(i).startswith(prefix) and str(i)[len(prefix):].isdigit()]
            scheme["last"] = max([int(scheme.get("last") or 0)] + nums)
        ents[:] = [e for e in ents if e.get("id") not in remove]
        c["entities"] = len(remove)
    known = human_keys | {key(m) for m in kept}
    c["orphan_slices"] = sum(1 for e in ents for sl in e.get("slices") or []
                             if sl.get("source") == project and slice_key(e.get("id"), sl) not in known)
    return {"counts": c, "undone": undone, "kept_linked": kept}


def undo_one(data: dict, project: str, mark: dict) -> dict:
    """Take back ONE record's decision in an authority, in place. `mark` is
    the record's mark as it sits on the head fragment: {stem, idx, id,
    outcome, group_id, edge, edges}. What the decision wrote is removed: the
    slice (same), the entity it made (new, successor), the succession edge
    (successor; all of them when the record follows several entities, the
    mark's `edges`), and the names this source added to an entity that is left
    without a slice of this source. An entity the decision made is only
    removed while nothing else rests on it: when it has since been linked to
    another entity, or holds a slice of another record, NOTHING is changed
    and `refused` says why. Ids of removed entities are never given out
    again. Returns {"refused": str | None, "counts", "edge": the removed edge
    (the first), "edges": all the removed edges}."""
    eid = mark.get("id")
    minted = mark.get("outcome") in ("new", "successor")
    edges = data.get("edges") or []
    own = []
    if mark.get("outcome") == "successor":
        wrote = [e for e in (mark.get("edges") or [mark.get("edge")]) if isinstance(e, dict)]
        for ed in wrote:
            i = next((i for i, e in enumerate(edges)
                      if i not in own and e.get("to") == eid and e.get("from") == ed.get("from")
                      and e.get("type") == ed.get("type") and e.get("source") == project), None)
            if i is not None:
                own.append(i)
    if minted:
        if any(eid in (e.get("from"), e.get("to")) for i, e in enumerate(edges) if i not in own):
            return {"refused": f"{eid} has since been linked to another entity", "counts": {}, "edge": None, "edges": []}
        ent = next((e for e in data.get("entities") or [] if e.get("id") == eid), None)
        for sl in (ent or {}).get("slices") or []:
            prov = sl.get("provenance") or {}
            if not (sl.get("source") == project and prov.get("stem") == mark.get("stem")
                    and prov.get("group_id") == mark.get("group_id")):
                return {"refused": f"{eid} holds a listing of another record ({sl.get('source')} {sl.get('as_of')})",
                        "counts": {}, "edge": None, "edges": []}
    removed = [edges[i] for i in own]
    for i in sorted(own, reverse=True):
        edges.pop(i)
    res = undo_auto(data, project, [mark], ())
    return {"refused": None, "counts": res["counts"], "edge": removed[0] if removed else None, "edges": removed}


def summary(authority) -> dict | None:
    if not isinstance(authority, dict) or not authority.get("id"):
        return None
    return {k: authority.get(k) for k in ("id", "name", "source", "score", "ts", "file", "outcome", "edge")
            + (("edges",) if authority.get("edges") else ())}
