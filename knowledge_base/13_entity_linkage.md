# 13. Cross-source entity linkage — the firm authority as first instance

**Status (2026-12-06): E1, E1b, E1c, E3, E4 (scorer + tiers), E5 BUILT; facts compared with every listing of an entity and names searched over every spelling of every entity (§4c).** Live on the Compass instance: 805 entities minted from 1877, 1882 resolved against them. The model judge (§2.3) is built: decision model (Microsoft-Decision-1 via System One) on facts, vision model on crops for the hedged rest, suggestions confirmed in the record browser. Next: the sequence prior, E6 export. The gold set (E2) accrues from the user's decisions in the browser. Discussed and agreed with
Attila on 2026-11-10. Builds on the authority system (05 §authority), the
temporal authority schema (03: slices), the P12 entity index (07) and the
Phase H records (09 §H5). First instance: firms across the Compass volumes.
Nothing in the design is Compass-specific; "firm" is one entity type of one
authority file, like "settlement" in `places_hu`.

## 1. Goal

A record in one source resolves to a stable entity ID **at annotation
time**, against the entities already known from earlier sources — or mints a
new entity, or is declared the successor of an old one. Once records are
resolved, one entity can be browsed across every source and year it appears
in, with provenance down to the page and the fragment, and exported as one
row per entity × source-year.

The research instance: Compass firm directories, volumes five years apart
(1877, 1882, 1887, 1892, …). Year one's verified records seed the list; each
later volume's records are matched to it as they are extracted, before any
field extraction or export. Later: officers, founding year, profits attach
to the entity-year; balance sheets are a separate step that attaches to the
same entity-year.

## 1b. From boxes to objects (agreed 2026-11-10)

The JSON comes from the existing schema-constrained extraction (05 §2), run
at the **record** level (all fragments of one group id, images + OCR text in
reading order) — the one missing piece of glue. Two schema layers, both
hand-written per volume family and stored in the project's `schemas/`:

- **identity schema**, thin and stable: name as printed, other-language
  names, legal form, seat, founding year. Drafted from real 1877/1882
  records: `samples/schemas/directory_record_identity.json` (serial no,
  name_hu / name_de / other_names, legal form, seat, county, address,
  founded, charter_until, capital nominal / paid-in, currency, notes) —
  copy into a project's `schemas/` to use it. Filled from the name box + first
  text box. It is what resolution (§2) consumes — five structured fields,
  not the OCR of a name line — so it is built **before E3**.
- **content schema**, rich and versioned per volume: officers (role, name),
  capital, profit, dividends, branches…; every field nullable plus a free
  text spill. Tables stay tables (lattice, attached by group id; H6).

Sequence per volume: derive → sweep → cut → detect name/table/text (exists);
OCR (exists); record-level extraction with the identity schema (to build);
resolve records (E3); same batch with the content schema; lattice on tables;
export one row per entity × year (E6).

## 2. Design

### 2.1 The authority is the spine, the record is the unit

- **One authority file** per entity family in `authorities/` (e.g.
  `firms_hu.authority.json`), shared across projects and sources the way
  `places_hu` is. Same schema as every other authority (03): `{id, name,
  aliases[], xref, attrs, slices[]}`; `entity_types: ["firm"]`.
- **The unit of resolution is the record**, not the cell: for Phase-H
  projects, the record (group of fragments behind one start box, see 09 §H5)
  gets the entity; the key string is the start box's best text, available
  right after detection + OCR. For table projects it stays the cell/row, as
  today. Storage: `records.json` entries gain `authority` in the same shape
  shapes carry it (`{id, name, type, source, ts}`); the start shape mirrors
  it so the editor shows the badge.
- **Aliases carry a language tag** (`{name, source, lang}`): a Compass entry
  often prints the German and the Hungarian name; both become aliases of one
  entity. The display name is the first-seen name; the ID never changes.
- **Attributes that help matching** live on the entity, as xrefs where an
  authority exists: seat (`xref.place → places_hu id`), founding year, legal
  form, industry (`xref.industry → industries_hu id`). Per-year facts
  (name as printed, seat, capital) go into **slices** keyed by source and
  year, so an entity's history is readable without opening the pages.
- **Provenance is mandatory**: every slice records `{project, stem,
  group_id}` (or `{project, stem, shape idx, row}` for tables). The entity
  view opens the fragment in the editor from it.

### 2.2 Three outcomes per record

Decided up front so the data model never needs a rework:

| outcome | what is written |
|---|---|
| **same** | record → existing entity; a new alias if the printed name differs; a slice for this source-year |
| **new** | a new entity minted from the record (ID from the authority's id scheme, name = printed name, slice as above) |
| **successor** | a new entity **plus a typed succession edge** `{from, to, type: rename\|merger\|split\|legal_form\|successor, as_of, source, note}` |

Succession edges are the second temporal mechanism named in 07 §P12 item 4
(slices for attribute change, edges for identity change). They live in the
authority file (`edges: []`) and are rare for places, the norm for firms.
"Ceased" is not an outcome: absence is recorded by the **coverage** flag
(§2.5), not by an edge.

Two missing primitives against today's resolver: **mint** (create an
entity from a record) and **edge** (link two entities). Everything else is
the existing matcher + accept/reject flow.

### 2.3 Matching: more than the name

- The resolver stays the generic one (`_authority_match`: exact-normalised
  priority, fuzzy ratio, context boost, accept floor). Additions are
  authority-declared, never hard-coded:
  - **`query_strip` generalised to normalisation rules** declared in the
    authority file: legal-form tokens (`részvénytársaság`, `r.-t.`,
    `Actiengesellschaft`, `A.-G.` …), punctuation, language-pair folding.
  - **Blocking keys as soft boosts**, like the place parent today: seat
    (resolved against `places_hu`), founding year, legal form. A name match
    with the same seat and founding year beats a better name match with a
    different seat.
  - **Sequence prior** (new, generic): sources list entities in a stable
    order (Compass: by section, then roughly alphabetically). When record n
    resolved to entity E, candidates near E in the *previous source-year's
    sequence* are boosted for record n+1. This is ditto inheritance lifted
    to the level of sources; it resolves the boring majority without a
    lookup. Needs per-slice `seq` (the record's position in its source),
    which the sweep already provides as `group_id`.
- **LLM disambiguation** for near-ties exists in the unresolved worklist
  (05); it gets the candidate's slices as context (seat, year, previous
  names) instead of just the strings.
- **Gold set first**: hand-link ~100 firms between two verified volumes
  before tuning the matcher, so matching quality is measured (precision,
  recall, mint-when-should-match, match-when-should-mint), not felt.

### 2.4 UX

- **Record browser** (09 §H5) gains an entity column: badge (resolved /
  unresolved / new / successor), click → candidate list with each
  candidate's last known slice (name, seat, year, the source it came from)
  and its crop from that source; buttons *same* / *new* / *successor of…*.
- **Batch resolve records** as a ⚙ Batch operation (like `resolve_authority`
  for cells): pages pattern, authority, use sequence prior y/n, auto-accept
  above the floor, everything else to the worklist.
- **Unresolved worklist** (exists for cells) lists records too, grouped by
  folded name, with the crop; *new entity* is one click there.
- **Entity view** (= P12 entity index, item 2): one entity → its slices in
  source-year order, each with the crop strip of the record and a link into
  the editor; succession edges drawn as a small chain (A → renamed → B).
  Read-only; corrections happen on the record.
- **Bootstrap**: a batch operation "mint entities from all verified
  records" for the first source of a family, so year one does not need
  clicking through.

### 2.5 Coverage

Per project: `coverage: complete | partial` (config), set when the whole
source was processed. The entity view and the export say "absent in 1887"
only for complete sources; partial sources yield "not digitised".

### 2.6 Export

One row per **entity × source-year** (long) with: entity id, display name,
name as printed, lang, seat id + name, founding year, legal form, the
structured fields extracted for that record (09 §H6 / 05 structured), and
provenance (project, stem, group_id). A companion **edges** sheet. This is
the H6 records export with the ID attached, and the P12 cross-project tidy
export specialised to one authority.

## 3. What exists, what is missing

| piece | state |
|---|---|
| authority files, resolver, worklist, batch resolve for cells | built (05) |
| temporal slices in the authority schema | built (03; places 1910 + 1930 slices) |
| records with group_id, fragments, crops, record browser | built (09 §H5, §H8) |
| structured extraction per annotation | built (05) |
| **mint entity** from a record / worklist | built (E1 + E3: ＋ new entity in the record browser, bootstrap batch) |
| **succession edges** in the schema + resolver + view | schema, endpoint, resolver collapse, → successor in the browser (E1 + E3); entity view missing (E5) |
| **record-level extraction** (identity / content schema over a record's fragments) | built (E1b): batch op 🧩 Records: extract with a schema |
| record-level `authority` (head fragment mark, shown by `/records`) | built (E3) |
| normalisation rules + blocking boosts + sequence prior | `normalize.strip_tokens` (E1) + seat / founded / county / legal-form boosts (E3) built; sequence prior missing (E4) |
| entity view across projects (P12 item 2) | built (E5) |
| coverage flag | missing |
| entity × source-year export | missing (H6 not built either) |

## 4. Phasing

| step | what | effort |
|---|---|---|
| E1 | authority schema additions (`lang` on aliases, `edges[]`, normalisation rules, id scheme); mint + slice + edge endpoints; `firms_hu` file created empty | **built 2026-11-10** |
| E1b | record-level extraction: one batch op runs the identity (or content) schema over each record's fragments in reading order, stores the object on the record's head fragment | **built 2026-11-10** |
| E1c | the same extraction through the provider's batch service (half price): submit from the extract panel, apply from the overnight job list | **built 2026-11-10** |
| E2 | gold set: hand-link ~100 records 1877 ↔ 1882 in a throwaway sheet; matcher scorer script | user ½ day + ½ session |
| E3 | record-level resolve: head-fragment `authority`, record browser chip + candidate panel with *same/new/successor*, batch op with bootstrap, "unresolved only" filter | **built 2026-11-10** |
| E4 | matcher additions: sequence prior (seat/year/legal-form boosts landed with E3); measured against E2 | ½ session |
| E5 | entity view (P12 item 2): dashboard Entities tab (projects grouped by shared authority) + entity browser (rows = entities, columns = linked years, cells open the editor; edges, filters, open records) | **built 2026-11-11** |
| E6 | coverage flag + entity × source-year export + edges sheet | 1 session |

Order of use on the research side: bootstrap from the first verified volume
(E3), resolve the second volume with the sequence prior (E4), check against
the gold set (E2), then extend officers/profits via structured extraction on
the resolved records — the identity layer does not change when fields are
added.

## 2.7 The model judge (built 2026-11-11)

Open records get a *suggestion*, never a decision. Stage 1: a decision model (bounded answers with probabilities; Microsoft-Decision-1 in the user's Foundry, System One protocol, text only — it rejects images) is asked which candidate the record is, or none, and whether same or successor; at or above a threshold that is the suggestion. Stage 2: a vision model sees the record's and the candidates' crops and answers the same question with a reason — only for what stage 1 left hedged, and the only stage that sees through a wrong extraction. The user accepts suggestions one by one in the record browser or all above a confidence; accepted ones are human decisions with the suggestion kept as provenance, so every accept and override scores the stages later. The question text carries the §5.4 convention. Probed on real pairs before building: clear facts → confident, murky pairs → hedged.

## 2.9 Record numbers vs marks (2026-11-12)

Found while merging a missed continuation in the browser: the chain button
only stored the mark, the merge happened at the next resweep, and a resweep
renumbers every later record. Now the chain button resweeps from its page,
and nothing joins on the record number: the live join is the `authority`
mark on the head fragment (entity table cells, candidate crops); the slice's
provenance number is history.

## 2.8 Hard rules (added 2026-11-11)

A founding year later than a candidate's first listing looked like a veto
(Kisbirtokosok országos földhitelintézete, 1879, against the 1877 institute)
and was briefly one — wrongly: the Cservenka credit union of 1877 reappears
in 1882 "mint részvénytársaság" with the conversion year printed as its
founding, same seat, same people, the same firm under §5.4. So the fact is
shown on the candidate row and told to the judge as a likely re-foundation
or legal-form change, and weighs like any other year disagreement; the
Kisbirtokosok case stays open because its name changed.

## 4b. Lessons from the first real bootstrap (2026-11-10)

The 1877 bootstrap merged 298 of 805 records into entities minted moments
earlier in the same run: the dry run could not show it (nothing is minted
in a dry run) and the cell matcher's WRatio rated 'Első magyar iparbank' vs
'Pesti magyar kereskedelmi bank' above the floor. Two general rules now hold:
a record never resolves to an entity with a slice from the same source (one
entry per firm per directory), and records are scored on the whole name.
The faulty run was reset (authority restored, marks dropped) and redone.

The first 1882 run then showed the second flaw: a plain whole-name ratio still rated 'Adonyi takarékpénztár' against 'Baáni takarékpénztár' at 88, since the shared generic word dominates the characters. Names are now scored with tokens weighted by rarity across the authority, and the decision is tiered: sure / good / weak name against seat and founding-year agreement (the corroboration rule of §2.3). The 1882 run was undone and redone.

## 4c. Lessons from the third source year (2026-12-06)

Once an entity holds listings from two source years, three assumptions of
the first build stopped holding. All three fixes are general.

**Facts: every listing counts, the nearest in time is shown.** An entity's
seat, founding year, county and legal form were those of the slice added
last, so they depended on the order the sources were processed in, and a
record was compared with one listing only. Two listings of one entity
often disagree (a misreading, a move, a re-foundation). Now the facts
shown for a candidate are those of the slice nearest in time to the source
being resolved (`entity_facts(entity, as_of)`, `slices_by_relevance`; at
the same distance the earlier year), and seat and founding year agree when
ANY listing agrees (`fact_agrees`); the candidate says which year agreed
when it is not the one shown (`seat_agree_as_of`, `year_agree_as_of`, in
the browser "seat as in 1877"). A source year processed out of order (a
year in between, filled in later) now gives the same facts as in order.

**Names: every spelling of every entity is scored on the whole name.** The
candidate search was the cell matcher (`_authority_match`): a character
ratio over all keys that keeps a limited number of keys and one spelling
per entity; the whole-name score (§4b) then saw only that spelling. A name
whose distinguishing word is misspelled or written apart could fall out of
that list while names sharing a generic word stayed in, and the record was
minted as a new entity although the entity existed. `_authority_match_names`
now finds candidates with the whole-name score itself over all names and
aliases, and its list is joined with the rough one. It is exact (the same
result as scoring every key) without scoring every key: keys are reached
through a map from tokens and joined adjacent pairs to the spellings
holding them, an upper bound of the score is computed from the tokens that
can match, and only keys whose bound reaches 40 are scored. The map is
built on first use and follows the pool while a batch adds names.

**Decision: no new entity while any candidate has a close name.** The
decision looked only at the candidate ranked first by name + facts. With
more candidates found, one with agreeing facts and too different a name
can stand before one whose name is in the WEAK tier; the record is then
held back ("name too different, but another candidate has a close name"),
not minted. The batch reads 8 candidates per record for this, not 3.

Measured on a source year of 1,376 records against 1,004 entities (dry
runs on a copy): 48 records decided differently, none from "held back" to
"new"; 2 would-be duplicates matched, 1 held-back record accepted, 45
records held back for a human instead of minted; same run time.

## 5. Decisions (taken 2026-11-10)

1. **ID scheme**: opaque sequential IDs (`F000123`); the first slice's
   provenance is printed next to the ID everywhere, so a citation is one
   glance away without reading meaning into the ID.
2. **Human overrides live on the record** (`authority.source = human`, as
   cells do today). The authority file only ever receives entities, aliases
   and edges — never per-page decisions — so it stays shareable.
3. **Duplicates are fixed by a recorded edge, never by rewriting IDs**: a
   `duplicate_of` edge from the losing entity to the surviving one; the
   entity view, index and export follow it; both IDs keep resolving; old
   exports stay interpretable; the merge is a dated, attributable fact.
   *Built 2026-11-12*: merge / unmerge endpoints, the lower id survives,
   the entity browser shows one row per firm with a same-year conflict
   flag, the matcher treats the group as one candidate (00_capabilities
   "Entity merge"). The export (E6) is still to follow it.
4. **Same vs successor**: same entity with a new slice when the printed name
   is unchanged apart from the legal-form suffix; a successor edge whenever
   the name itself changes (rename, merger, split), even if the people are
   the same. An edge can be collapsed later; a missed split cannot be
   recovered. The rule goes into the authority file's README.

## 6. Records from lattice rows (built 2026-11-13)

**Status: BUILT (the bridge); ledger kind, key lane, back-reference lane
NOT BUILT.** The second source of records: a project whose pages are a
printed table (one lattice row per entry — the Gazette's registry extracts,
any ledger) declares `record_datasets: ["egyeni", "tarsas"]` in its config,
and its records are the rows of those dataset declarations (10_dataset_layer)
instead of the start/stop/continuation sweep. Nothing downstream changes:

- A record = one lattice row of a declaration with `record.unit:
  lattice_row`. Its **head fragment is the key column's cell** (the mark
  `authority` lives there, as on a swept record's head); the other
  variables' cells are its fragments, in declaration order; `gid` is
  derived from (dataset, page order, table, row) and is a session handle
  like a swept id — the mark on the cell is the fact.
- The **identity object comes from the declaration**, not from a structured
  extraction: `record.identity: {"name_hu": "name", "seat": "seat", …}`
  maps identity fields (the `IDENT_KEYS` of `record_resolve`) to variables;
  cell text is read from the best layer (Human > LLM > OCR > PDF) and
  letter-spaced print ("Z i n n e r  M ó r i t z") is collapsed.
- Candidates, decisions, the judge, the batch, the entity view and the
  record browser work on these records unchanged; the sweep, chain marks
  and resweep do not apply (400 / hidden). A declaration used as a record
  source must be `lattice_row` and its key column should be `text`
  (a key of dtype `entity` would share the cell's `authority` field).

Why a second source rather than converting rows into boxes: the lattice is
already the human-verified structure of these books (gazette_1876: 1109
verified pages); the declaration already names the columns; and a dataset
record carries every column as a variable, which the ledger design (keys,
back-references, event dates) needs as named fields, not as free text.


## 6b. Ledger sources (built 2026-11-13)

**Status: BUILT — ditto inheritance, parsed event fields, the `ledger`
source kind, court and cited-issue lanes (same volume and, since
2026-11-14, across volumes: "Lásd az I. évfolyam 14. számát" → the year of
volume I from the authority's `first_volume_year`, the project of that year
among the linked ones, its issue map), the registry-key lane (court +
folio from the order column's `32/2`; the key IS the identity, so a renamed
firm on the same folio is the same entry; the same folio at another court
is not), the batch's minting rule. NOT BUILT: the year-end index
validator, the lifecycle export.**

A *census* lists a firm once per volume (the Compass); a *ledger* prints
every registry act (the Gazette), so one firm has many rows in a volume
and the rows are events. A project declares `record_source_kind: ledger`
(dashboard → Records → kind). What changes:

- **Rows carry parsed fields.** The declaration says which text to parse
  with which parser (`record.derive`, parsers in `app/ledger.py`: `date_hu`,
  `issue_ref`, `folio`, `event_type`), and which column inherits down the
  page (`inherit: ditto` — the court is printed only when it changes; the
  OCR's `>` for „ counts). The record bridge folds the results into the
  identity object: `court`, `event_date`, `event_type`, `issue_ref`, the
  page's own `issue` (from the mastheads, `issue_of_pages`).
- **A decision writes an event.** The slice keeps `as_of` = the volume's
  year and adds `date`, `event` and `provenance.issue`; the entity's attrs
  gain `court`. The lifecycle is the entity's slices by date.
- **Lanes.** No same-source exclusion. A row citing an earlier issue of
  the same volume gets the entities printed there as candidates, boosted
  (`BOOST_ISSUE`); the same court boosts (`BOOST_COURT`); a *different*
  court blocks a match at every tier — another court is another registry
  entry, and a transfer cites the old position, which becomes a successor
  edge later.
- **Minting.** The batch mints only rows whose event is a registration
  (no verb of change). A deletion or change that matches nothing stays
  open: a gap to look at, never a new firm — except in the FIRST volume
  of a ledger, where such firms were registered before the volume began:
  `mint_changes` (batch panel: "also mint change events") mints them and
  the lifecycle starts with that event. The local 1876 dry run showed
  why: of 722 later rows only 66 found their registration in the volume;
  the rest are pre-1876 firms.

First target: gazette_1876, the year the register was set up — 18.7k rows,
nearly all first registrations, 241 rows citing an earlier issue of the
year; run on Azure 2026-11-13: 18,762 entities, 80 later events attached.
1877 already prints the folio on 4,594 of its 5,121 rows and cites 1876
issues on 651, so from 1877 on the key and the citation carry the linkage;
the name is the fallback. The key lane learns an entry's folio the first
time a volume prints it (1876 entities get theirs from their 1877 event).
Text layers (2026-11-15): new volumes are batch-OCR'd (Tesseract, hun)
rather than PDF-filled — Tesseract reads the spaced bold names as words
and glues a quarter as many — and the engine takes the best layer per
cell with the PDF reading as the fallback where OCR is empty; the header
matcher reads every layer; a court without a town takes another layer's
reading, then the record above. How the gazette actually cites (measured
on 1877's 973 "Lásd" notes): by
issue number alone, "(Lásd az eredeti bejegyzést »Közp. Ért.« 97. sz.)",
so without a volume the lookup covers this volume and the one before and
the name decides; "(Lásd az előbbi bejegyzést.)" points at the entry
printed above (its entity, via the record collector's `prev_head`). Decree
numbers before "Lásd" ("14333. számú végzés") are not citations. A change
or deletion at a registry position nobody holds is minted as a new entry
whatever its verb — the key proves a distinct entry whose registration
predates the series — so `mint_changes` is only for the first volume. The
key also blocks: a candidate that already holds a *different* folio at the
row's court is another entry whatever the name ("registry position
differs"); the 1877 run on Azure, before this rule, attached 13 rows of 585
that way.

LLM reading through the declarations (2026-11-16): the per-column prompts
live on the three declarations (doc 10, `prompt`), so the batch LLM op
reads a volume's key columns with the checkbox *prompts from the dataset
declarations*, live or overnight. The example set written for the
1876/1877 gazette, kept short to keep it cheap — the table prompt, shared
by every column:

> One cell of a ruled table in the Hungarian company-registry gazette
> (Központi Értesítő, 1877): the register of sole traders (egyéni czégek).
> Transcribe the printed text exactly, original Hungarian spelling, normal
> letter spacing. Rules: the ruled lines and strokes at the cell edges are
> table borders, not characters (never read them as | l I 1 _ - ). A cell
> holding only a repetition mark („ » " ,, dto. ua.) → output exactly „ .
> An empty cell → output nothing. Output the text only, no commentary.

and per column: *court* "The royal court (kir. törvényszék) that ordered
the entry, as printed. Repetition mark → „"; *order* "Line 1: the date of
the order in ISO form YYYY-MM-DD (1877. jan. 30. → 1877-01-30). Line 2:
the registry folio and sub-number exactly as printed, e.g. 32/2 (omit this
line if none is printed)."; *name* "The firm's name verbatim (a czég
szószerinti szövege), one line, normal spacing even if printed
letter-spaced."; *note* "The note verbatim, including every citation such
as (Lásd … sz.) and decree numbers."; seat / owner / signatories / legal
"…, as printed."; the bankruptcy list's *deadline* "as an ISO date
YYYY-MM-DD; keep any time or place printed after it." The rules the
pipeline relies on: a lone „ is what the ditto inheritance recognises
(`_auth_is_ditto`), so every repetition mark comes back as that one
token; `parse_date_hu` accepts the ISO form; `parse_folio` reads the
second line; the citation parser reads the verbatim note.
