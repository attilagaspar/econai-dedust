# Dedust — what it can do (capabilities reference)

*The complete feature inventory, kept current: **every commit that adds,
changes or removes a capability must update this file** (and append to
[12_version_history.md](12_version_history.md)) in the same commit.
Last full audit: 2026-10-09, at commit `dfa77e6`; capability list
current as of 2026-10-18.*

Dedust (repo `econai-dedust`) is a browser-based, human-in-the-loop pipeline
for digitizing historical economic documents — Hungarian statistical
yearbooks, censuses, land registers, company registers, newspapers,
exhibition catalogs (~1890–1949). It turns scanned pages into structured,
entity-ID-linked datasets. Success metric: **human hours per thousand clean
data rows**. One FastAPI backend (`app/server.py`), static-HTML frontends,
one LabelMe-style JSON per page as the single source of truth.

---

## 1. Projects & dashboard (`dashboard.html`)

- **Project lifecycle**: create (type A tables / B structured text, custom
  labels), clone, rename, soft-delete; active project remembered.
- **Notes view** (added 2026-11-13; `app/notes.py`, `/api/notes`): the
  sidebar's third tab, **Projects | Entities | Notes**. Topics on the left
  (+ Topic; rename by clicking the title; delete with a two-click button),
  a Keep-style board of post-its on the right: a "take a note" box
  (Ctrl+Enter adds), cards newest first with the timestamp (created /
  edited), URLs as links, click to edit, two-click delete. One JSON file
  shared by the instance (`DEDUST_NOTES_PATH`, else beside the GPU
  profiles file on the data volume, else `notes.json` in the repo root).
  First use: candidate data sources with their URLs and comments. The
  + New / Inbox / trash buttons show in the Projects view only.
- **Notes card** (first card of the project detail): one free-text field
  per project, `config.notes`, autosaved ~800 ms after the last keystroke
  ("saving… / saved ✓" indicator; a pending edit is flushed on project
  switch and page unload). Nothing else reads it.
- **Tags** (`config.tags`, list of short strings — trimmed, de-duplicated
  by the config PATCH): the Tags card replaces the former Pipeline card
  (chips with ✕, an add box whose datalist suggests the tags every other
  project uses); the project list shows them as chips in the row, and
  clicking a chip filters the list to that tag (click again / "all"
  clears). `GET /api/projects` returns `tags` per project. **Auto-tags**
  (added 2026-11-23, `app/auto_tags.py`): two computed chips, outlined in
  their own colours, before the user's tags and filtering like them —
  `all-verified` (green: every page verified or skipped, at least one
  verified) and `has-model` (blue: a finished training-ledger run, the model
  seen in the last Models-view listing of the project's GPU server, or a
  clone using another project's model; the tooltip says which).
  `GET /api/projects` returns `auto_tags` [{tag, title, model_of?}] and
  `auto_tags_pending` while a folder's first page scan (background) runs;
  page statuses are read from the head of each annotation JSON and cached
  per file. The pipeline
  *stage* is vestigial: nothing in the UI shows or changes it any more
  (the Advance Stage button is gone; `pipeline.json` stays on disk, its
  `updated` timestamp still shown in the row; the CLI `advance` /
  `set-stage` commands remain, marked deprecated).
- **Collapsed project groups** in the list — display only: a trailing
  `_<digits>` is stripped from the name and two or more projects sharing
  the remaining prefix (a project named exactly like the prefix included)
  fold under one row showing the bare prefix with a ▸ toggle; the members
  appear beneath as ordinary rows. Open/closed remembered per group in
  localStorage; the group holding the active project is always open; an
  active tag filter shows matching rows ungrouped.
- **Import**: PDF/image upload split into page JPEGs; source filenames
  preserved (`xyz.pdf → xyz_1.jpg…`); **Inbox bulk import** (server-side
  staging folder → project, can copy the label set from an existing project).
  **Render scale** is a project setting (`config.render_scale`: number,
  default 2.0 ≈ 144 dpi, or `native` = the resolution of the page's embedded
  scan; `config.render_longest_px` = longest page side in px, wins when set)
  honoured by every PDF import path (upload, server path, inbox); each page
  records its `pdf_scale`.
- **Re-render pages** (`app/rerender.py`, `POST /api/project/{name}/rerender`,
  dashboard 🔍 in the Import card): re-rasterize the PDF-imported pages of a
  project at another scale / longest side / native and multiply every
  coordinate in their JSONs by the exact per-axis factor — shape points,
  absolute row bands, `raw` / `mask`, `derived_from.bbox`,
  `predictions/<stem>.json`, `intermediate/records.json` fragments —
  dimensions and `pdf_scale` updated, stems unchanged, provenance note
  `rerender`. Dry run first (counts, factor, sample dims, refused pages);
  apply runs as a background job (status endpoint, progress), zips the old
  images + JSONs under `<project>/backups/rerender_<ts>.zip`. Refuses pages
  without a PDF source (image pages, crop pages), with a missing PDF, and
  pages whose dimensions no longer match a render at their recorded scale
  (perspective-corrected). A re-run at the same target is a no-op.
- **Label palette**: add/rename/delete project labels from dashboard or
  editor.
- **Scoreboard**: per-project review progress by page status
  (predicted / corrected / verified / problem / skip), % verified computed
  against working (non-clutter) pages.
- **Model Quality card** (P10): frozen test set management, training ledger,
  score-predictions-on-test-set, learning-curve view, corrections telemetry.
- **📈 Data quality card** (P11): opens `quality.html` per dataset (see §10).
- **🗑 Trash page**: one view over soft-deleted projects and pages; restore
  (refuses live-stem collisions) or purge.
- **GPU cards**: server profiles, Docker build/status, training parameters
  (persisted), live log modal. See §12.

## 2. Annotation editor (`index.html` + `app/static/js/*.js`)

- **Viewer**: OpenSeadragon deep-zoom + SVG overlay; resizable right-side
  Cell inspector; toasts; per-page undo stack; `Ctrl+K` command palette;
  `?` shortcut cheatsheet.
- **Box editing**: draw, move, resize, copy-paste, drag-to-copy, Ctrl+arrow
  clone, clone-to-page (N/P), rubber-band + Ctrl-click multi-select, bulk
  ops, stamping (M/O/P), autofill, score display, delete-below-score batch.
- **Perspective correction**: 4 corner tokens → full-image warp (zoomable
  stage, safety margin, auto corner detection).
- **Modes**: edit (`E`) / review; mode survives page navigation.
- **Page status**: dropdown + hotkeys (`V` verify-and-next, `S` mark skip;
  `L` opens the 🔲 Lattice modal);
  `skip` = clutter — excluded from review totals, never receives applied
  predictions, never trains. Page-selector entries colored by status.
- **Page deletion**: soft-delete page (image + JSON) to the project trash;
  also as a batch op.
- **Search bar**: folder-wide full-text search with type/layer filters;
  results jump-and-zoom (`_searchJump`); the editor accepts `?stem=&idx=`
  deep links.
- **Diagnostic highlight dropdown**: presence/agreement coloring, rule
  violations, row-count mismatches; amber disagreement borders (OCR≠LLM,
  no human); authority corner dots (green resolved / amber partial).
- The record operations' explanations sit behind an ⓘ hover tip in each
  panel (2026-11-11), not as running text.
- Every batch operation writes its progress, results and verbose log to a
  **Messages panel beside the modal** (2026-11-11), never over the buttons.
- **Record chaining** (⛓, §H5 of
  [09_hierarchical_layout_compass.md](09_hierarchical_layout_compass.md)
  applied to one parent label): per-project `record_label` (+
  `layout_columns: auto|1|2`, dashboard selectors); on a selected box of
  that label `C` / the inspector button toggles `continuation` ("this box
  continues the previous one in reading order" — an entry split by a
  column or page break); continuation = dashed gold top edge + ⛓ glyph;
  once swept, record-label boxes are tinted by record id (cycling
  palette) with an `r<id>` badge (🔒 = hand-locked id). Batch ops
  **⛓ Records: sweep** (`POST /api/project/{name}/sweep-records`, dry run
  option, forward resweep from a page, batch-undo snapshot) and
  **⛓ Records: browser** (report chassis: one block per record with name =
  best text of the first fragment, fragment count, page span, flags
  *orphan* / *long span* > N pages, unswept boxes; click-to-jump; ⛓ toggle
  per fragment (stores the mark AND renumbers from that page, 2026-11-12)
  and ⟳▶ resweep-forward; dry run / resweep all; page-order
  sanity check in the header; **📖 strip view** = every fragment as a
  full-width crop one under the other in record order, for reading a
  volume continuously; list view with enlargeable thumbnails kept). The sweep reads boxes per page column by
  column (auto = gutter from the box positions; a box wider than 70 % of
  the page resets the column flow), numbers records through the volume
  into `group_id`, joins continuations to the previous record across
  pages, keeps `group_locked` ids and continues from them; idempotent
  given the same marks. Derived registry `intermediate/records.json`
  (never the source of truth).
- **Derive record fragments from start / stop / ignore roles**
  (`app/fragments.py`, batch op **⛓ Records: derive fragments**,
  `POST /api/project/{name}/derive-fragments`): the detector learns
  small, consistent objects — where a record *starts* (a name line) and
  what *stops* it (a section heading, an advertisement) — and the engine
  builds the record-label boxes from them. Per-project
  `record_roles = {label: start | stop | ignore}` (dashboard row under
  "Records from label", batch-panel role table, `PATCH …/config`; the
  record label itself carries no role). Per page and column (the sweep's
  geometry: `layout_columns`, gutter, full-width rule — a wide start is a
  full-width fragment, a wide stop closes the record): [column top →
  first start/stop) is a ⛓ continuation fragment while a record is open,
  [start → next start or stop) and [last start → column bottom] are
  fragments, a stop ends the record and starts none, ignore boxes are
  skipped and masked out of the ink. Every fragment is trimmed to the
  page image's ink (cheap row / column projection, grey < threshold,
  configurable margin) and dropped when empty. The open / closed state
  flows from page to page through every non-skip page, so a page with no
  starts and no stops yields one continuation per column while a record
  is open (a record running over several pages needs no marks on its
  continuation pages) and nothing otherwise. Output shapes carry
  `continuation` and a `derived_from = {kind: "record_roles", bbox,
  continuation, start_label, start_idx, column}` marker (⚙ in the badge).
  **Replacement rule** on re-runs: a shape is replaced only when it still
  carries the marker, sits where the derivation put it, keeps the derived
  continuation mark, is not 🔒 locked and holds no content (no text
  layers, rows, authority, structured, clip, blank); identical fragments
  are kept in place (ids survive); hand-drawn and edited boxes are kept
  and a new fragment overlapping one by ≥ 50 % of the smaller area is
  suppressed. Page filter (statuses, batch page range as a pattern), dry
  run with per-page counts and the list of pages with zero starts and
  zero stops (candidate continuation pages), optional chained sweep,
  batch-undo snapshot; writes through the atomic writer. The sweep, the
  crop round trip and the write-back run on the result unchanged.
- **Crop round trip — crops as pages** (`app/crops.py`, §H8 "crops as
  pages" of [09_hierarchical_layout_compass.md](09_hierarchical_layout_compass.md)):
  batch op **✂ Cut boxes of a label into a crop project**
  (`POST /api/project/{name}/derive-crops`): every box of a chosen label
  on the selected pages (statuses, default corrected + verified; the batch
  page range) becomes an image page `<stem>__crop<k>` of another project
  (created when missing, label set copied or given; k = reading order,
  columns then top-down; page order of the crop project = source order
  then k), with provenance in the crop page's `flags.crop_source`
  (source project, stem, shape index, bbox, crop rect, label, margin,
  source status, **record id `group_id` and `continuation` mark**, ts).
  Idempotent: an unchanged box leaves its crop alone (only the record
  fields / index of the provenance are refreshed), a moved, re-framed or
  vanished box makes the crop **stale** — reported, replaced only under
  policy `replace` (never a crop page with human shapes or a non-predicted
  status) or `force`; nothing is ever deleted. Optional *carry child
  shapes* (centre inside the box, translated + clipped, all content kept;
  the source copies are stamped `crop_origin` so the first write-back
  replaces rather than duplicates them). Dry run. In the crop project the
  ordinary tools apply (annotate, OCR, LLM, lattice, authority, models);
  the topbar shows an **origin pill** (deep link to the source page with
  the box selected, record id, ⛓). Batch op **⤴ Write crop pages back to
  their source pages** (`POST /api/project/{name}/write-back`, crop pages
  by status, default verified; dry run): every shape is translated to page
  coordinates (box + absolute `row_struct` bands) with all its content
  intact (text layers, lattice fields, authority, structured, blank,
  clips …), stamped **`crop_origin = {project, stem}`** and given the
  provenance's record id; a repeat replaces exactly the shapes written
  from that crop earlier (same origin), the parent box and every other
  shape on the page (no origin, or another origin) stay untouched;
  lattice `table` ids are renumbered on collision; stale provenance
  (source box moved / vanished) is skipped and reported; a page is written
  only when its shape multiset changes (atomic writer; batch-undo snapshot
  of the affected source pages taken by the UI). Written-back shapes carry
  a ⤴ badge with a tooltip naming the crop. The page stays the source of
  truth; the crop is a working surface tied to it by provenance.

## 3. Lattice (printed-grid superstructure) — `lattice.js`

- **Detect** from box geometry; **completion** fills grid holes; multi-pass
  hole fix; overlap removal; snap-to-grid; trim overlaps.
- **⊞ Merge overlaps** (editor toolbar, any page): overlapping boxes of the
  *same* label become one box covering them all, repeated until none
  overlap (chains merge), several groups per page; different labels never
  merge, lattice cells are left alone; the kept box is the group's
  highest-scoring one, its OCR/LLM text is dropped (the box changed);
  merged boxes are selected; Ctrl+Z undoes it.
- **▯ VTrim** (editor toolbar, hotkey `T`): every box on the page — or
  the selection, when two or more boxes are selected — takes the median
  left and the median right edge of the set: one width, one column;
  heights untouched; Ctrl+Z undoes it.
- **Multi-table pages**: independent lattices per page (`table` id), carve /
  ✂ split / ✕ delete per table; **multi-lattice segmentation** option
  (stacked tables split at coverage gaps or divider annotations) on both the
  workspace button and the batch ops, with selectable split rules and fill
  inheritance direction.
- **Separator tools**: add/delete column & row separators, double-click
  deletes an internal separator, drag boundaries to resize whole rows/columns,
  row/col fill buttons.
- **Edge pick** (edit mode): the margin left / right of a row selects every
  cell of that row, the margin above / below a column every cell of that
  column (Ctrl adds); Del on such a selection removes the row / column and
  closes the gap in the numbering (only the gaps the deletion made).

## 4. Content layers & text extraction

Four layers per cell, fixed priority **Human > LLM > OCR > PDF**; Human is
only ever written by a person.

- **PDF text layer**: per-cell clipping from the source PDF (stored under
  `sources/`, portable path resolution).
- **OCR**: Tesseract + EasyOCR (GPU-warmed), whole-cell or line-by-line;
  shadow-page preprocessing (line-erased full page, tunable), digit
  whitelist, output-stage preprocessing (blur/binarize/opening); batch OCR
  as a **server-side background job** (survives browser close). Whole-cell
  tesseract runs **one process per core over the page's cells** (a list
  file + TSV, `OMP_THREAD_LIMIT=1`; `_tess_batch_data`) instead of one
  process per cell — on the 2-vCPU VM 0.26 s → 0.03 s per cell (hun+deu);
  cell-by-cell remains the fallback and the rows / EasyOCR path.
- **Internal row structure** (`row_struct`): per-cell row bands shared by
  all layers. Structure and content are separate: **⊞ Build internal row
  structure** (free, local) detects bands from the image or a layer's line
  count, or **anchor-projects** a reference column's bands across the row
  (cyclic per-page anchor pattern); OCR/LLM then read into the bands
  (Scope = internal rows). Per-row table in the inspector: copy-to-Human,
  majority vote, per-column refresh, crop thumbnails, divider editing,
  flat↔rows redistribution (`⟳`); `_sync_flat_from_rows` never destroys
  flat human text.
- **Structural blanks**: free ink scan marks blank cells/rows (`blank`),
  manual `∅`/B toggle incl. multi-select; batches and review skip them;
  export as missing.

## 5. LLM integration

- **Backends**: OpenAI, two Azure OpenAI resources (`azure:`, `azure-us:`),
  local Qwen via ollama, "TK GPU" server; GPT-5/o-series reasoning-aware
  calls (incl. JSON reasoning headroom); temperature 0.
- **Per-cell panel**: Send (image / OCR / both) × Scope (whole cell /
  internal rows keep / re-detect); anchored single-cell mode; prompt
  palette (save/load named prompts); prompt transparency (full prompt
  shown/logged).
- **Batch LLM**: parallel requests (configurable, default 6) + local sqlite
  response cache; conditions (PDF-content filters, rows-without-LLM, …);
  **🌙 overnight tick** on the same op (OpenAI/Azure Batch API at half
  price: JSONL packaging, auto-split at size limits, job tracking per
  project, apply / cancel / remove, failure reasons surfaced); **prompts
  from the dataset declarations** (a prompt per variable + one per table
  in the Dataset window; the tick opens a picker of the declarations and
  their columns, the declaration's box ticks all of its columns; each
  ticked column's cells go out with their prompt, live or overnight; §10).
- **JSON / structured mode**: schema-constrained extraction (see §8).
- **LLM consistency test modal**; **magic wand** (experimental whole-page
  vision layout detection); vision benchmark harness (whole-page vision LLM
  vs the pipeline on gold pages, strip-wise reading).

## 6. Rules, clips, review

- **Row rules** (`⚖`): arithmetic constraints between lattice columns
  (`1+2=4`), per-rule zero characters and page pattern, evaluated per
  internal row on the best layer; violations shade the exact line red;
  "all rules" union view.
- **🛠 Rule fix**: violating lines with per-line crop snippets → LLM
  proposals in configurable chunks, diff display, satisfies-rule check,
  per-line checkboxes; apply writes the LLM layer flagged `llm_fixed`;
  edited proposals route to Human; H badge marks human rows; writes
  serialized and gated on success.
- **Clips** (`🚩`): numbered colored flags linking annotations across pages
  into one data unit; tray of dangling flags; export column / filter.
- **⚡ Review queue** (P1): server-scored suspect units (layer disagreement,
  numeric outliers, unverified) with page/column scope → docked review strip:
  Enter=accept best guess into Human, type to correct, ↓ skip, U undo;
  auto-navigation, band-crop snippet, optional 🎯 pinpoint arrow; accepting
  an empty value marks the unit blank; accepts serialized. Single decision
  endpoint `POST /api/review/accept`.
- **Mobile review PWA** (`review.html`): phone card loop over the same
  queue (zoomable snippet, thumb buttons, column/page filters), installable,
  online-only.

## 7. Authority / gazetteer (entity resolution) — `authority.js`

- **Authority files** (`authorities/*.authority.json`, git-tracked):
  `places_hu` (GIStA 1910 spine: 64 counties / 439 districts / 12,542
  settlements / ~19k aliases + the rescraped 1930 census layer, 3,555
  settlements, orthography-twin duplicates healed), `industries_hu`
  (1900 census, 159 industries). Temporal facts live in per-source-year
  `slices` on stable IDs.
- **Matcher**: mtime-cached index, exact normalized hit O(1) else rapidfuzz
  over accent-folded names+aliases; parent context is a soft boost, accept
  floor 70; authority-defined `query_strip` suffixes; ditto marks (`"`,
  `do.`, dashes…) inherit from the row above, never across cells.
- **UI**: 🏛 inspector group (source picker, type, per-table county/district
  context), per-row Auth column with live-search dropdown (double-click =
  inherit), per-column authority override, resolve cell / column.
- **Batch resolve** (`POST /api/authority/batch`): page pattern, column
  filter, overwrite policy (human picks kept), context toggle.
- **📋 Unresolved worklist**: distinct unresolved strings by frequency with
  crops + candidates; Apply resolves all occurrences; 🤖 LLM disambiguation
  per string.
- **➕ Alias learning**: human-confirmed unknown strings promoted into the
  authority file as `econai_confirmed` aliases.
- **Write primitives** (plan 13, E1): `mint` (new entity with an opaque
  sequential id from the file's `id_scheme`, aliases with `lang`, first
  slice with provenance), `slice` (attach a source-year slice, idempotent),
  `edge` (typed entity→entity link: rename / merger / split / legal_form /
  successor / duplicate_of; duplicates collapse to the survivor in the
  resolver, ids are never rewritten). Authority-declared
  `normalize.strip_tokens` phrases (legal forms) are dropped wherever they
  occur. `firms_hu` authority exists, empty, minted from the sources.
- **Record-level resolution** (plan 13 §2, E3, built 2026-11-10;
  `app/record_resolve.py`): a project names the authority its records
  resolve against (`record_authority`) and the year its source describes
  (`source_year`). **The year is required** (2026-12-15): the project
  config refuses an authority with no year (set the year first; it can be
  changed, not cleared, while an authority is picked; in the batch window
  the year box comes before the authority list), and every write into the
  authority (one decision, the batch run, accepting suggestions) is
  refused for a project with no year (`_require_source_year`); looking,
  dry runs and taking a mark off still work. `GET …/records/candidates?gid=` ranks entities for one
  record from its identity object (name_hu / name_de / other names as
  queries; seat, founding year, county, legal form as soft boosts) or its
  first line of text, with each candidate's facts, nearest listing and the
  crop of the record it came from. Candidates are searched over **every
  spelling of every entity** with the rarity-weighted whole-name score
  (`_authority_match_names`, exact, through a token map), joined with the
  rough character search; an entity's facts are those of its listing
  **nearest in time** to the source, and seat / founding year agree when
  **any** of its listings agrees ("seat as in 1877"), whatever order the
  source years were processed in (plan 13 §4c). `POST …/records/resolve` writes one decision:
  **same** (slice + printed-name alias on the entity), **new** (mint),
  **successor** (mint + typed edge from the predecessor), clear; the mark
  sits on the record's head fragment as `authority` with `outcome` and
  `source` human|auto. Batch op **🏛 Records: resolve to entities**
  (`POST …/resolve-records`): unambiguous matches at/above a floor → same
  (auto); **mint unmatched** makes new entities of the records with no
  plausible candidate and leaves open those whose candidate was held back
  as unsure (never a duplicate by default; also when a candidate with a
  close name stands behind one ranked first on its facts); **↩ Undo automatic resolution**
  (`POST …/resolve-records/undo`, dry run by default) takes a project's
  automatic run back out of the pages and the authority file (marks,
  slices, added aliases, minted entities; the earlier state is zipped into
  `intermediate/`; removed ids are not reused); human decisions
  never overwritten; dry run. Record browser: 🏛 chip per record, resolve
  panel with candidates' crops and same / successor / new / clear buttons,
  a **search box** (`…/records/candidates?gid=&q=`: a name, alias, seat or
  entity id lists matching entities with the same buttons — for the firm
  the ranking missed), "unresolved only" filter, resolved count in the
  header; after any decision, chain mark or resweep the browser reloads
  positioned on the **next** record, not at the top; **150 records per
  page** with a pager and a **filter box** (name, cell text, entity,
  `p12`), so a ledger volume of tens of thousands of rows opens at once.
- **Entity view** (plan 13 §2.4 / P12 item 2, built 2026-11-11;
  `app/entities.py`, `app/static/entities.html`): the dashboard sidebar has
  a **Projects | Entities** toggle; Entities lists every authority file
  (entities, edges, slices, number of linked projects) with an **Open
  browser** link, at once and without reading any project's pages. A
  click on an authority opens it: the projects linked to it (same
  `record_authority`) with their source year, and their resolved / open
  counts, counted only then (`GET /api/entities/groups?authority=…`;
  a seconds counter runs while a large project is counted).
  The browser (`GET /api/entities/table`) is one row per entity, one
  column per linked project ordered by year; a cell is the record of that
  year (name as printed, coloured same / new / successor, dashed when
  decided automatically) and opens the editor on that page with the head
  fragment selected; rows show aliases, facts and typed edges (click =
  jump to the other entity); search by name / alias / id; filters missing
  in a year, seen once, with a chain, merged; the open records of
  each linked project are listed under the table with the same
  click-through. Derived from the authority's slices and the live marks;
  nothing stored.
- **Records from lattice rows** (plan 13 §6, built 2026-11-13): a project
  whose pages are a printed table (one row per entry: the Gazette's registry
  extracts, any ledger) sets `record_datasets: ["egyeni", "tarsas"]`
  (dashboard → Records from datasets, or `PATCH …/config`) and its records
  are the rows of those dataset declarations instead of the label sweep.
  A declaration used this way is `record.unit: lattice_row` with
  `record.identity: {"name_hu": "name", "seat": "seat", …}` mapping the
  resolver's identity fields to variables; the key column's cell is the
  record's head (the `authority` mark lives there), the other variables'
  cells are its fragments, `values` carries the row's best-layer text and
  letter-spaced PDF print is collapsed (`record_resolve.unspace`). The
  record browser (values under each record, no chain / resweep buttons),
  candidates, decisions, the batch, the judge and the entity view work on
  these records unchanged; the sweep answers 400.
- **Ledger sources** (plan 13 §6b, built 2026-11-13; `app/ledger.py`): a
  project of kind `ledger` (dashboard → Records → kind) treats its rows
  as events of a volume — several per firm. Declarations get `inherit:
  ditto` (a column printed only when it changes) and `record.derive`
  (parsers: `date_hu`, `issue_ref`, `folio`, `event_type`); the page's
  issue comes from the mastheads. A decision writes a dated, typed slice
  with the issue and the registry position in its provenance; candidates:
  no same-source exclusion, the entities printed in a cited issue boosted
  (same volume, or another volume by year / ordinal via the authority's
  `first_volume_year`), the entity holding the row's **registry key**
  (court + folio) is the match whatever its name, the same court boosted,
  a different court blocks; the batch mints registrations only and leaves
  change events without a match open. **Batch runs as a server job**
  (`background: true`; `GET …/resolve-records/status`, `POST …/stop`):
  the batch panel shows pass, done / total, counts and elapsed time every
  2 s with a ■ Stop button, resumes watching when reopened; a write run
  holds the authority in an **authority session** (in memory, new
  entities and slices join the index at once, the file written every
  60 s and at the end) — the 1876 bootstrap's second pass went from one
  file rewrite per decision to none.
- **Entity merge** (plan 13 §5.3, built 2026-11-12): two entities that are
  one firm are joined by a `duplicate_of` edge from the higher id to the
  lower (`POST /api/authority/merge {ids:[a,b]}`; ids are never rewritten,
  both keep resolving; `POST /api/authority/unmerge {id}` drops the edge).
  The entity browser shows **one row per firm**: the merged entity's name
  becomes an alias, its cells join the survivor's (tagged with the id they
  came through), a "= F000123 ✕" chip names it and unmerges it, and a
  **⚠ both listed in <year>** flag marks a year in which both halves had a
  record (evidence of two firms, or of a year listing the firm twice —
  shown, never blocking). The row's **⊕ merge** box searches by id or name
  and merges on a click; the record browser's candidates panel has
  **⊕ merge** next to each candidate when the record already has an
  entity. The candidate matcher sees the merged group: one candidate with
  the slices, aliases and facts of both halves, and the same-source
  exclusion applies to the whole group.
- **Model judge for open records** (plan 13 §2.3, built 2026-11-11;
  `app/record_judge.py`): suggestions, never decisions. Stage 1 asks a
  **decision model** (System One protocol, e.g. Microsoft-Decision-1 in
  Foundry; `DEDUST_DECISION_ENDPOINT` / `_MODEL` / `_KEY`, or the VM's
  managed identity) one bounded question on the extracted facts: which
  candidate, or none, plus same / successor and a certainty score;
  probabilities at or above a threshold make a suggestion. What it leaves
  unsure goes to stage 2, a **vision model** (chat completions, JSON
  schema) that sees the record's crop and each candidate's crop. The
  suggestion sits on the head fragment as `authority_suggestion` (verdict,
  entity, edge type, confidence, reason, stage, model). Two batch
  operations: **🤖 Records: judge open records** (stages, threshold,
  vision model, re-judge; while it runs the Messages box shows a clock,
  the record being asked, the time left, and one log line per judged
  record with the suggestion, the stage and the seconds it took; the Run
  button is ■ Stop) and **✓ Records: accept / dismiss suggestions**
  (accept ≥ p — they become human decisions with the suggestion kept
  under `judge` — or dismiss; the dry run lists every record with what
  would be written; the run sends the records to the server five at a
  time (dismissals 25), so no call is long and the authority file is free
  in between; the Messages box shows a clock, the portion being written,
  the same / new / successor counts, the time left, and one log line per
  record with the entity it now points at; the Run button is ■ Stop),
  both driven by the modal's Run button with
  dry run; record browser chip with ✓ / ✕ per record;
  entity browser shows suggestions on open records. The question text
  states the user's convention (a changed name is a successor).
- **Cross-page reports** (report chassis, minimizable pill, click-to-jump,
  editable Human + authority per row): **duplicate** (same entity resolved
  in 2+ places), **unresolved** (grouped by folded text), **lookup** (by
  ID/name list); bulk clear via checkboxes.

## 8. Structured (JSON) extraction — Type B

- Per-project JSON Schemas (`projects/<p>/schemas/`, CRUD API),
  strict-mode-friendly; LLM JSON mode per cell and in batch
  (strict → non-strict → json_object fallback for local backends).
  **Copy from another project** (added 2026-11-13): both schema pickers
  (LLM panel, 🧩 Records: extract) end with "⇩ copy from another
  project…", an inline chooser over `GET /api/schemas/catalog` (every
  project's schemas); `POST /api/schemas/copy` brings one over under the
  same or a new name, never overwriting.
- Result in `shape.structured`; live-validated editor (JSON validity +
  schema conformance + tree view).
- **One JSON per box / record, extended schema by schema** (built
  2026-12-08; `app/structured.py`): a run with another schema adds its
  fields to the object that is there and touches nothing else, so one
  round can extract identity, a later round officers, a later one the
  figures. Inside the object a note per schema says which fields it
  wrote, with which model and when (`parts`); the editor shows that line
  and checks every part against its own schema. **Hand edits are marked
  per field**: a later run of the field's schema leaves it alone.
  **Replace**: the same schema again is left out by default (a second run
  only fills the gaps); with "replace existing" ticked it replaces what
  it wrote before, hand-edited fields excepted. **Two schemas cannot
  write the same field**: when a box or record already holds one of the
  schema's fields from elsewhere, the run does not start (the dry run and
  the run name the field, the schema that owns it and the records; 409
  before the first model call), a field that turns up mid-run stops it,
  and ⬇ Apply of an overnight job applies nothing. `on_clash: "skip"`
  (API; for jobs over many projects) leaves such records out and names
  them instead. Saving a schema says which of its fields another schema
  of the project also names.
- **Express mode for open records** (built 2026-12-09;
  `app/static/js/records_express.js`, red **⚡ Express mode** button in
  the record browser). A full-screen window that walks the open records
  the browser lists (its text filter applies), one at a time. Left: the
  record's first crop (the other fragments on a click), its identity
  facts, the model's suggestion if any, and three buttons: **＋ new**
  (mint), **pass ▶** (stays open; remembered in this browser per project
  and head box, left out of later express sessions until "bring them
  back"), **↶ undo last** (any number of steps back). Right, scrollable:
  the first crop of the top five candidates at full width, with score,
  entity link, nearest listing and facts; moving the mouse over one shows
  **= same** and **→ successor** on its crop, and, on the left under the
  record's crop, the **surnames the two share** (2026-12-11): one row per
  shared surname, the full names with their roles on both sides ("Stern
  Jakab Igazgató" | "Stern János Vezérigazgató"), or a line saying there
  is none, or that one side has no names extracted. Names come from the
  records' JSON: any list of people a schema extracted (a record job
  fills them in for whole volumes); the candidate's side is the listing
  its crop shows. Surnames match with accents and case folded; a
  hyphenated surname also matches on each part; spelling variants (Weisz
  / Weiss) do not match (`app/record_people.py`; `candidates-many`
  returns `n_people` and, per candidate, `shared_surnames`). A record may follow
  several entities (a merger), so **→ successor** does not store: it marks
  that candidate as an origin firm (magenta frame, "origin firm" tag) and
  the record stays; a second click on it takes the mark off. While any is
  marked, red text beside "undo last" says to finish marking and click
  pass, **pass ▶** stores the record as ONE new entity with a plain
  `successor` edge from every marked entity
  (`POST …/records/resolve` with `entity_ids`; the mark keeps them under
  `edges`) and goes on, and new / same / undo last wait; with no mark left
  the record is back where it started. **A record with no name**
  (2026-12-15): an entity cannot be made from it, so new (or the finishing
  pass) on such a record first opens a box over the candidates, with the
  record's crop still readable: type the name as printed, Enter stores,
  Esc cancels. The name becomes one more item of the record's
  `other_names` (`{"name", "lang": null}`, marked as a hand edit; a record
  with no JSON yet gets one, owned by the project schema that declares
  `other_names`) and the entity is made from it in the same call
  (`typed_name` on `POST …/records/resolve`; `candidates-many` says per
  record whether it is `mintable`). A click on new, same or the
  finishing pass shows the next record at
  once: the writes go out one after the other in the background ("saving
  N…" in the header; a click that could not be stored is named in red and
  the record stays open), the candidates of the next records are fetched
  ahead in one call per few records (`GET …/records/candidates-many?gids=`,
  the pages are read once per call; the five are the top of a ranking
  over 30, and the entity a model suggested for the record is always
  listed, first, marked 🤖), and the record browser reloads once,
  on Exit (which waits for the writes still under way). A second click
  within 350 ms is ignored (a double click would land on the next
  record). **Undo is real**: `POST …/records/undo-decision`
  (`record_resolve.undo_one`) removes the mark and what the decision
  wrote in the authority file: the slice and the added name (same), the
  minted entity (new), the entity and its edge or edges (successor); removed ids
  are not reused; refused with nothing changed (409) when the minted
  entity has since been linked or holds another record's listing, and
  while a batch runs on the authority. (`clear` in the candidates panel
  still only drops the mark.)
- **Record job over any number of projects** (07 P9 items 10 and 12,
  built 2026-12-08, project picker 2026-12-10;
  `app/static/authority_job.html`): one extraction with a schema over the
  records of **every ticked project**, in one run. Three ways in:
  **🧩 Record job ↗** in a slim row at the top of the dashboard's project
  list (nothing ticked), the same link next to an authority in the Entities
  tab and in the entity browser (that authority's projects ticked,
  "linked records only" on), and `?projects=a,b`. The page lists every
  project that has a record label (`GET /api/records/job-projects`; no
  page is read, so it answers at once), grouped by the authority its
  records resolve against, with a tick per project, a tick per group, a
  filter box, and a last group "Projects without an authority"; a
  project where the caller lacks *manage* is listed with its tick
  greyed. So names, officers or any other schema can be extracted from a
  volume **before** its records are linked. Pick one schema (any a listed
  project holds; identical copies are one choice, and the label says how
  many of the ticked projects hold it), one model, live or 🌙
  overnight; "linked records only" asks only records that
  are linked to an entity. A dry run counts per project: records, to
  send, already have it, field already there, waiting in an overnight
  job, not linked. The run goes project after project with live progress
  (counts, time left, what is being asked now, a line per record, ■
  Stop); a project where the caller lacks *manage*, or that holds a
  different schema under the same name, is named in the table and left
  out. A project without the schema gets a copy when the run writes.
  **Made to be run again**: a record that already has the schema, holds
  one of its fields from another schema, or waits in an overnight job of
  this schema is counted and left out, and the job goes on, so after
  gaps are filled the same job only asks what is missing ("replace
  existing" asks again). Overnight: one job per project under a common
  tag; the page lists every such job as ONE job with all its parts,
  whichever way the page was opened and whatever authority the parts'
  projects have (`GET /api/entities/extract-jobs`; with `authority` only
  the jobs that have a part in that authority's projects, still with all
  their parts), ⟳ refreshes them, **⬇ Apply all
  completed** writes every finished part. Under them, **Started inside
  a project**: the record jobs of the ticked projects that were started
  in a project's own batch window and are not applied yet (any schema;
  `project_jobs` of the same call). These are the jobs a dry run counts
  as "waiting", so they can be seen here, and a completed one has its
  own **⬇ Apply**; once applied it leaves the list. Jobs of projects
  that are not ticked are only counted. Answers stay where they always
  are: in each record's JSON in its own project. Server side this is the
  per-project extraction with `resolved_only`, `schema_from`,
  `on_clash: "skip"` and `authority_job`.
- **Record-level extraction** (plan 13 §1b, built 2026-11-10;
  `app/record_extract.py`, batch op **🧩 Records: extract with a schema**,
  `POST /api/project/{name}/extract-records`): one schema-constrained call
  per **record** (`group_id`) — every fragment's crop image plus the text
  the pages hold for it (own layers + shapes inside the fragment), in
  reading order, continuations marked — stored on the head fragment as
  `structured` with a `record` key, folded into the record's one JSON
  (above); records already carrying the schema are left out unless
  "replace existing"; image
  cap per call (later fragments text-only); dry run plans without calling;
  chunked client-side with progress; or **🌙 as a batch job**: the same
  requests go to the provider's batch service (half price, OpenAI / Azure
  models; `POST …/extract-records/submit`, SSE progress, chunked under the
  file cap) into the project's overnight job list, where ⬇ Apply writes
  the answers onto the records' head fragments (`batch_job` noted). The
  record browser shows a 🧩 chip per record (click = the object); Excel
  "Structured" sheet and JSON export pick the objects up unchanged.
- **JSON export** batch op: reading-order records; per-label modes
  export / ignore / **propagate forward** (e.g. country headers become a
  field on subsequent records); on newsflow pages propagation follows
  `flow_order`; single file or zip.

## 9. Newspaper flow reconstruction (`newsflow.js`)

- Rebuilds a newspaper page's reading structure from noisy region
  detections: column skeleton, horizontal bands (page-wide separators +
  whitespace cuts + fold detection), merge same-type text boxes per
  band×column, split at breakers; reading order (band → column → y);
  consecutive elements between titles share a `group_id` (= one article).
- Per-label **roles** (text / title / breaker / furniture / ignore,
  remembered); horror-vacui gap filling; column extension; furniture
  widened to column extent. Replaces the source boxes (undoable);
  run before OCR.
- **Flow grid**: lattice-style view/edit grid over the reconstruction,
  adjustable outer grid, panning preserved; editable flow fields in the
  Cell inspector + output label option.
- **Markdown export** of the reconstructed flow with page/article markers
  (batch op).

## 10. The dataset layer (declarations, diagnostics, quality)

The bridge from "pages of cells" to a declared dataset. Page JSONs stay the
single source of truth; a dataset is a **view** built on demand. Full design:
[10_dataset_layer.md](10_dataset_layer.md).

- **Declarations** (`projects/<p>/datasets/<name>.dataset.json`): scope
  (labels + cyclic page pattern → slots + page range + tables — lattice
  cells only by construction; several datasets per project coexist; or
  **by header**: `scope.header` `{column: pattern}` picks, on every page,
  the tables whose header row matches, for books with several table types
  per page; a header-less first table inherits the previous page's type;
  `GET /api/datasets/coverage` lists uncovered / doubly covered tables —
  the 📋 Dataset window's **🗂 Coverage** button shows them with a page
  jump and the header texts; the window **minimizes to a pill** (▁, or by
  itself when a page is clicked in a list) and keeps its state; its
  dataset picker ends with **"⇩ copy from another project…"** —
  `GET /api/datasets/catalog`, `POST /api/datasets/copy`, never
  overwriting — so the next volume of a book starts from the previous
  volume's declarations), record
  spec (internal_row / lattice_row; **join**: positional by page-level
  column sequence, or keyed by the identifier column; `exclude_keys` regexes
  for printed total/header rows), position → named **variables**
  (dtype int/number/text/entity, min/max, per-variable parse/stats/scale),
  Hungarian print conventions (dash = missing, space/dot thousands, comma
  decimal), declared **identities**, printed-**totals** pattern, **ratios**
  (see below), diagnostics parameter overrides.
- **📋 Dataset window** in the editor: declaration authoring UI — slot map
  from the page order, "read columns from this page", hover-highlighting,
  exclude-pattern defaults, "find sums in the data" (identity discovery),
  import from ⚖ Rules, ▶ Test preview (records, problems, per-variable
  read ✓/✗, identity hold rates), save with `.prev` backup, delete.
- **Builder** (`GET /api/dataset/<name>/build`): best-layer records joined
  across slots with full per-value provenance (stem, shape idx, row_i,
  layer); flat cells are separator bands in internal_row mode; every join
  mismatch is a loud structure finding, never a silent shift.
- **Diagnostics** (`POST /api/dataset/<name>/diagnose`,
  `app/diagnostics.py`) — the check ladder: structure (columns vs
  declaration, join), parse (dtype), hard min/max, unresolved entities,
  duplicate/missing keys; then Phase 2: **identities** (total = Σ parts,
  with single-OCR-slip culprit suggestion → one-key ✓ fix), **printed total
  rows** (best-suffix anchoring), **ratio rules** (num/den bounds where an
  operand may live in another dataset `dataset:var` or project
  `project/dataset:var`, joined on the entity key ID — tractors vs
  acreage), **IQR fences** (mild/extreme, log scale), **MAD robust z**,
  **digit-length excess**, **trailing-"1" excess** per physical page column
  (column rules OCR'd as a digit; binomial, Bonferroni, effect sizes) with
  cell-level candidates, optional **Generalized ESD**. Log scale by default,
  zero-inflation fallback, every flag carries method + parameters.
- **Confirmations & adjudication**: per-flag persistent "confirmed genuine"
  / "book is wrong" state (invalidated when the cell text changes); run
  history; flagged/corrected/confirmed/open bookkeeping — the paper-appendix
  table.
- **Findings report** in the editor (📊 batch op, report chassis: grouped
  findings, severity badges, crops, editable Human, ✓ fix for proven
  culprits, click-to-jump) and the **data-quality dashboard**
  (`quality.html`): summary tiles, run trend, adjudication table + CSV
  export, exact-check tables, per-variable log-histograms with fences,
  top/bottom-10 with crops, trailing-1 page strips, findings browser.

## 11. Exports

- **Excel**: spatial layout sheet (one Excel row per internal row; 1/0 page
  pattern tiling with cycle-aligned slots; column filter; free annotations
  interleaved and exempt from the column filter; row_struct authoritative;
  per-row layer picks; authority name+ID inline columns), companion
  **Resolved** and **Structured** sheets.
- **JSON records** (structured annotations, propagate-forward; §8).
- **Newsflow Markdown** (§9).
- **Tidy dataset export (CSV/.dta from the declaration): NOT BUILT YET** —
  dataset-layer Phase 3, the next unbuilt roadmap item.

## 12. GPU training & model management

- **Models view** (dashboard, 4th sidebar tab, added 2026-11-22): the GPU
  server profiles of this instance on the left; a server's panel shows
  its GPU (name, memory, load), the Dedust containers, the free disk, the
  projects that point at it, and a table of every trained model in its
  workspace (`outputs/<name>/…/model_final.pth`): the project (missing or
  pointing elsewhere is flagged), the trained classes, the date, the
  weights and folder size, the model's own AP / AP50 from `metrics.json`,
  the last training-ledger row; output folders without final weights are
  listed apart. One SSH call per server (`app/model_registry.py`,
  `GET /api/models/servers/<profile>/models`). **Storage on the server**
  (added 2026-11-24): the same listing reports every project's footprint
  on the host — images, predictions, parents, eval runs, model folder with
  configs / scripts, sizes and file counts — as a table under the models,
  with a checkbox per cell, per column (one kind for every project), per
  row (everything of a project) and a select-all; projects no longer on
  the instance are flagged. A sticky bar sums the selection and confirms
  inline once; `POST /api/models/servers/<profile>/remove` then removes it
  all in one SSH call and reports each path (removed / missing / failed).
  The 🗑 on a model row feeds the same selection. Nothing on a server is
  ever removed otherwise (deleting a project is local). **Azure GPU VM
  switch**: a
  profile may name the Azure VM behind it (subscription, resource group,
  VM name — "Set up start / stop…"); the panel then shows the power state
  with ▶ Start / ■ Stop (deallocate), through the instance's own identity
  (managed identity on the Dedust VM, `az login` on a PC), which needs the
  Virtual Machine Contributor role on the VM. **⟳ Keep trying** (the
  server-side twin of `gpu_scaffold/wait_for_vm.ps1`): when Azure has no
  machine of the size free (`AllocationFailed`), a background job starts the
  VM again every 5 minutes until it runs, a non-capacity error, 12 hours, or
  the button pressed again; the panel shows attempts and the next try, the
  outcome arrives as a toast, a browser notification and, with an ntfy topic
  in the Azure settings, a push to the ntfy app on a phone
  (`POST/GET/DELETE …/vm/keep_trying`). Under the switch a **history
  box** lists when the VM was started and stopped recently as Dedust saw
  it (its own Start/Stop requests, each with the name of the person who
  pressed the button where people sign in, and every state change a poll noticed,
  dated by Azure's provisioning time), with the length of each running
  span (`app/vm_events.py`, `gpu_vm_events.jsonl` next to the profile
  store). The server's **project list** is vertical: each project with the
  number of pages its current model was trained on and the projects pooled
  into that training (from `train_summary.json`; a project prepared before
  that summary existed is counted from its COCO export, and a clone whose
  scripts point at another project's output folder says "uses the model
  of" that project). A **☁ badge next to
  "Dedust"** in the dashboard header shows while any GPU server is alive
  (`GET /api/models/alive`, every minute: an Azure VM by its power state,
  any other host by a knock on port 22); it opens the Models view.

- **Pipeline**: LabelMe→COCO prepare (always re-run before train), train /
  infer Detectron2 in Docker over SSH (paramiko), detached (nohup) with live
  SSE logs, re-attachable, containers self-stop after jobs, per-workspace
  container names (multi-user GPU hosts), self-healing rebuild, root-owned
  leftover files survived via force uploads.
- **Model reuse**: **infer-from** (cross-project inference, threshold
  configurable; the source model's labels need only be a **subset** of the
  target's — a one-label parent detector runs onto a richer project, the
  SSE log names the labels it predicts and the target labels it leaves
  alone), **fine-tune-from** (warm-start from another project's model — the
  per-decade chaining strategy; deliberately requires the *same* class
  list, in order, because the class head is copied — compared against the
  classes the source model was *trained* with, not its current palette;
  infer-from likewise reads the trained list), **self-fine-tune** (source = target,
  bootstrap weights copied aside), apply-to-empty-pages (never touches skip
  pages), and **merge-apply by label set** (`apply-predictions-merge` with
  `labels`: on already-populated pages, earlier *predicted* shapes of those
  labels are replaced, other labels and unscored shapes untouched,
  idempotent; dashboard **⤵ Merge model labels** in any page-scope project — own model or infer-from — with a label picker and a page-status filter — by default only `predicted` pages are written, corrected / verified pages are a person's work and are skipped — so e.g. `table` can be merged into untouched crop pages that already carry scored start boxes).
- **Learning diagnostics (P10)**: frozen test set per project (training
  always excludes it), status-filtered training export (only corrected +
  verified; verified-empty pages train as negatives), **training ledger**
  (one row per run with config + scores; stale-row reconciliation),
  auto-evaluation with the human-cost metric (added/deleted/moved boxes per
  page), nested train-fraction subsets for learning curves, correction
  telemetry (predicted→corrected diffs logged on status change), transfer
  check (score any model on any project's frozen set).
- **Model classes (P13)**: per-project `train_labels` picks which palette
  labels the model learns (dashboard checklist in Prepare Training Data,
  palette order = class ids); other labels' boxes are ignored, a verified
  page holding only non-classes trains as a negative. Fine-tune's class
  check, own inference and the infer-from gate use the chosen / trained
  classes, and test-set scoring counts only the model's classes.
- **Several training projects (P13)**: per-project `training_sources`
  (other projects whose pages train with this one's; a "model project"
  with no pages of its own holds a pooled model) — each source filtered
  like the own pages with its own frozen test set, refused unless it holds
  every model class; COCO names `<project>/images/<file>` read from
  `/workspace`, each source's images uploaded once into its own folder
  (only missing files); Train and Fine-tune; per-project counts in the
  summary and the ledger. Whole-page scope only.
  Dashboard: "Training data → Choose projects…" in Prepare Training Data
  (usable projects with corrected + verified and test-page counts; train /
  held-out checkboxes; projects lacking a model class listed apart).
- **Per-project scoring (P13)**: `eval_projects` (held out: scored, never
  trained); "📏 Score per project" (`POST /api/project/<p>/score-projects`)
  runs the model on the frozen test pages of the project, its sources and
  its held-out projects (images symlinked under `/workspace/<p>/eval/`, no
  copies), pulls and scores each project separately (corrections per page,
  model classes only) onto the latest ledger row (`score_by_project`,
  shown under the history row). Other projects are only read.
- **Detection scope — nested detection** (§H8 of
  [09_hierarchical_layout_compass.md](09_hierarchical_layout_compass.md)):
  per-project `detection_scope` = `page` (default) or `within:<label>`.
  Under a within-scope the model's classes are the labels minus the parent,
  Prepare expands every selected page into one crop per parent shape
  (`intermediate/crops/`; children translated + clipped, childless parents
  = negatives, crops inherit the page's train/test side), train / fine-tune
  read crops, inference runs `infer_layout.py --parents` on crops of the
  current parent shapes (exported as slim `intermediate/parents/` files)
  and maps boxes back to page coordinates, and **⤵ Merge into parents**
  (`apply-predictions-merge`) replaces earlier *predicted* children inside
  the parents while never touching unscored (human) shapes. Parent–child
  containment is geometric (centre inside the parent), computed on the fly,
  no stored field. Dashboard selector on the Train & Infer card; the scope
  rides in train / infer / infer-from / fine-tune requests and the ledger.
  Any label can be a parent (firm areas → parts, table regions → cells).
  The full cascade needs **no cloned label sets**: a one-label parent
  project is inferred-from onto the richer target (label subset rule), its
  boxes merged onto populated pages by label set, then the `within:` model
  merged inside those parents. Not yet exercised on a real GPU run. For
  record-shaped sources the **crop round trip** (§2: crops as pages +
  write-back) is the recommended route — the crop project is an ordinary
  project, so any model is trained and run on crops the normal way and
  the results land on the source pages at page coordinates; within-scope
  training is the alternative when page-coordinate inference is wanted
  directly.
- **GPU server profiles** (`app/gpu_servers.json`, per instance): named
  backends with optional stored passphrase; per-project `server_profile`;
  password-auth SSH supported; `gpu_scaffold/` bootstraps any fresh GPU
  server from the repo alone.

## 13. Remote access & multi-user

- **Token guard** (`ECONAI_TOKEN` + `/api/login`): inert locally, armed for
  remote requests; `folder` resolution caged to `projects/` for remote
  sessions; `serve --host` refuses non-local bind without a token.
- **Deployments**: home PC behind Cloudflare Tunnel
  (dedust.gasparattila.hu); Azure VM (`Dockerfile.web` +
  `docker-compose.yml`, webapp + cloudflared, azure.gasparattila.hu);
  Azure T4 GPU VM (start/stop around jobs; `gpu_scaffold/wait_for_vm.ps1` retries a start until Azure has capacity) coexists with Koren's GPU by
  per-project profile.
- **Project sync**: `econai.py push-project` / `pull-project` (SFTP, live
  progress, additive pull with `--overwrite`); datasets/ (declarations +
  confirmations + run history) travels along. **Rule: a project the RA
  edits in the cloud is never push-projected over — single source of
  truth per project.**
- **Personal sign-in (Phase B step 1)**: behind an identity-aware proxy
  (Cloudflare Access) the guard verifies the proxy's signed token and every
  request has a caller (`app/identity.py`; `GET /api/me`); the shared token
  stays as the shared key for scripts and emergencies. **People list** per
  instance (first visit or added by an admin; name, admin, blocked) with a
  People window in the dashboard for admins. Off until `DEDUST_ACCESS_TEAM`
  and `DEDUST_ACCESS_AUD` are set. **Inviting from the People window**: with
  `DEDUST_ACCESS_ACCOUNT` and `DEDUST_ACCESS_API_TOKEN` set the instance
  keeps the proxy's allow list itself (one Access rule group, rewritten
  from the people list at every change; `app/access_list.py`), so adding,
  blocking and removing a person there is all it takes.
- **Activity log (Phase B step 2)**: who did what, in which project, when
  and how it ended — one line per operation (batch runs, training, GPU
  start and stop, deletions, exports, settings, people), page work counted
  into one line per person and project per stretch; a file per month in
  `DEDUST_ACTIVITY_DIR`; an **Activity log** window for admins (from the
  People window), `GET /api/activity`. **Names in the data**: a status
  change stamps `flags.status_by` / `verified_by`, a record decision by
  hand stamps `by`. What every route is lives in one table,
  `app/access_policy.py`.
- **Roles (Phase B step 3)**: per project a signed-in person may do
  nothing, view, edit or manage (their own role, or the instance's default
  role, *view* unless changed); admins, the shared key and a local
  instance may do everything. The server checks every request against the
  route's class in `app/access_policy.py` and refuses with the reason in
  words. The People window lists the people (add, remove, the default
  role); clicking a person opens that person's window: admin and blocked
  ticks, and the list of projects to tick (select / deselect all) and
  set to view, edit, manage or no access in one go.
  A closed project is listed with a lock; whoever makes a project manages
  it. Screens hide the main controls a person may not use
  (`static/js/roles.js`, `data-needs`). In the editor a person who may
  only view cannot change anything on screen either: a label that stays
  says "View only", the cell inspector and the page status take no input,
  the editing buttons and Edit mode are gone, only the keys that move
  around work, and a change the server refused brings the stored page back.
- **Page warning (Phase B step 4)**: the editor shows "⚠ Also open: X"
  when another person or another window has the same page open. A warning only;
  who-has-what-open is kept in the server's memory by a heartbeat
  (`GET /api/page/presence`, `static/js/presence.js`), nothing is written
  into the page file. Plan and details: [08](08_remote_and_collaboration.md).
- **Project assignment**: a manager of a project assigns it to people on
  the instance's list (under the project's title in the dashboard;
  `assigned_to` in the project's config). Each shows as a tag "👤 Name" in
  the project list; clicking the tag shows only that person's projects.
  Assigning a person who has less than edit in the project gives them edit.

## 14. CLI (`econai.py`)

`serve` (kills the port's old process, `--no-browser`, `--no-reload`,
`--host`), `new-project`, `list`, `status`, `advance` / `set-stage`
(vestigial stages), `push-project`, `pull-project`.

## 15. Known not-built / planned (pointers)

- **Tidy dataset export** (Phase 3) — next on the dataset layer.
- **P12 entity index** — the cross-project entity view exists (§7, Entities
  tab + browser); the cross-project tidy export (item 3) and the
  Hidiroglou–Berthelot year-to-year checks (item 5) do not.
- **Phase H grouping** (Compass records): region layer foundation (H1),
  the nested detection scope (H8) with the crop round trip (crops as
  pages + write-back) and the record-chaining sweep + browser (H5, one
  parent label) exist; the clip-to-regions post filter and the records
  export (H6) do not.
- **Cross-source entity linkage** (plan, 2026-11-10) — records resolve to a
  shared authority at annotation time (same / new / successor), succession
  edges, sequence prior, entity view, entity × source-year export; first
  instance: firms across Compass volumes. Plan:
  [13_entity_linkage.md](13_entity_linkage.md).
- **Temporal authority layer** — general infrastructure (slices for
  attribute change + succession edges for entity transformations, e.g.
  future firm mergers/renames); first instance is the 1933/1935 place
  overlay (helysegnevtar_1933 feeds it).
- Full roadmap: [07_improvement_roadmap.md](07_improvement_roadmap.md);
  honest weaknesses: [06_critique.md](06_critique.md).
