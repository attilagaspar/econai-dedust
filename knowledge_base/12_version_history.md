# Version history

*Maintenance rule (set by Attila, 2026-10-09): **every commit appends one
line to the current period's section below**, in the same commit — a date, a
short plain-language description, and the commit's subject if it differs.
When a commit changes what Dedust can do, update
[00_capabilities.md](00_capabilities.md) too. New months get a new heading
with a one-line theme. The pre-2026-10-09 history below was reconstructed
from all 451 commits and the knowledge-base status notes.*

---

## 2026-04 — Birth: the unified pipeline app (Apr 28–30)

The initial commit establishes the shape that still holds: FastAPI backend +
static HTML, projects with LabelMe-style page JSONs, a project dashboard with
GPU-server SSH integration, and the annotation editor. Within three days:
page import (PDF→JPEGs, source filenames preserved), COCO conversion,
train/infer with live SSE logs, and a fast box-editing vocabulary —
copy-paste, drag-to-copy, Ctrl+arrow clone, clone-to-page, multi-select,
rubber-band, stamping, autofill. The parallel-write corruption bug was found
and fixed in week one. Also: table drawer with equal split, perspective
correction v1.

## 2026-05 — OCR, LLM, lattice, Excel export, Data Lab

- **Lattice** (May 1–7): detect, completion (predict missing cells), resize
  by dragging boundaries, row/col fill, snap-to-grid, separator add/delete
  tools, overlap handling.
- **OCR** (May 2–4): per-cell Tesseract, then EasyOCR (GPU warm-up),
  line-by-line modes with comb-filter row detection, shadow-page line
  removal with tunable preprocessing, OCR input preview.
- **LLM** (May 2–6): OpenAI cleaner panel, line-by-line mode, batch over
  same-label shapes, local Qwen via ollama, consistency test modal,
  temperature 0, prompt transparency, empty-cell guard (later removed).
- **Batch modal** born (May 4) replacing "Clear pages": OCR, LLM, score
  threshold delete, conditions; diagnostic highlight dropdown.
- **Excel export** (May 12–13): spatial layout preservation, one Excel row
  per text line, dual-page alignment, collision rescue.
- **Data Lab / validator** (May 12–28): standalone batch-cleaning view —
  constraint rules, crawl (row-shift) detection through several algorithm
  iterations, per-row violation solver with digit-level edit model,
  hierarchy levels, inequality constraints, history tab with revert, batch
  clean. (Still exists as `validator.html`; superseded in spirit by the
  in-editor rules + dataset layer.)
- **Cross-project inference** ("infer-from", May 22) after a week of Docker
  path/mount debugging; detached training that survives webapp restarts.
- Perspective correction rebuilt on cv2.warpPerspective with auto corner
  detection.

## 2026-06 — Internal rows, rules & rule fix, clips, authority resolver

- **PDF text layer** extraction (May 29) matured; anchored OCR/LLM modes
  (Jun 8–9): project a reference column's structure across the row.
- **Internal row structure** (`row_struct`, Jun 12) — the month's big one:
  per-cell row bands shared by all layers, rows table with copy-to-Human /
  majority vote / per-column refresh / crop thumbnails, atomic JSON writes
  (temp + `os.replace` + Dropbox-lock backoff), band projection as
  authoritative anchor source, Excel export made row_struct-authoritative
  with the 1/0 page-pattern tiling and rank-based row sync.
- **Row rules + rule fix** (Jun 12–23): per-internal-row arithmetic rules,
  red shading, LLM-assisted fix modal with crops, diffs, chunking, per-line
  checkboxes, `llm_fixed` flag, edits routing to Human, H badges.
- **Clips** (Jun 14): cross-page data-unit flags.
- **Authority resolver Phase 1** (Jun 19–26): places_hu + industries_hu
  files git-tracked, rapidfuzz matcher, per-row resolution column,
  per-column mapping, Resolve-column, Excel Resolved sheet, ditto-mark
  inheritance, batch resolution with soft context, authority-defined
  query_strip. The "~15% lost saves" rule-fix bug fixed by `_serializeWrite`.
- **Structured JSON extraction** (Jun 28–30): schema-constrained LLM mode +
  JSON export with propagate-forward. GPT-5/o-series support; Azure OpenAI +
  TK GPU backends (Jul 1).

## 2026-07 — Hardening, split, remote access, reports; the knowledge base

The most intense month (≈100 commits).

- **Jul 5 — the hardening day**: knowledge_base docs created; no-cache
  static serving (ends the stale-cache ritual); per-page mutation lock;
  pinned deps; first pytest suite; `index.html` split into 9 ordered JS
  modules + CSS; authority worklist + alias promotion + LLM disambiguation +
  resolved badges.
- **Jul 6 — P5/P8**: parallel batch LLM + sqlite response cache; overnight
  Batch-API lane (half price); vision benchmark harness; batch recipes,
  preview, one-step batch undo, Ctrl+K palette, disagreement borders.
- **Jul 7 — P1+P3**: review queue + review strip + page-status scoreboard;
  structural blanks (free ink scan).
- **Jul 8 — remote Phase A**: token guard, folder caging, login, mobile
  review PWA; "Dedust" rebrand; structure/content separation (⊞ Build
  internal row structure replaces anchored batch ops); unified batch OCR op.
- **Jul 9–14 — deployment**: per-workspace Docker names, self-healing
  containers, fine-tune-from (active learning), webapp dockerized (C1),
  Azure VM live at azure.gasparattila.hu (C2), push-project / pull-project,
  GPU server profiles, SSH password auth.
- **Jul 15–23**: Phase H region-layer foundation (inert); folder-wide
  search; batch 1/0 page pattern; **authority duplicate / unresolved /
  lookup reports** (the report chassis); project rename/soft-delete; 1930
  authority layer v2 (full census rescrape); rows-rebuild pulling flat
  layers back in + repair script; gpu_scaffold (bootstrap any GPU server
  from the repo); dedust-gpu T4 VM live (C3a); inbox bulk import; editable
  label palette.
- **Jul 24**: page skip/clutter status + batch set-status. *(Jul 23: the
  slot-alignment export incident that motivated the dataset layer.)*

## 2026-08 — The dataset layer, Phase 1 (Aug 24)

Plan written (declared schema, project-wise diagnostics, tidy export;
join mode as a declaration property), then built in one day-long session:
declaration files, the builder, the diagnostics ladder
(structure/parse/range/keys), the 📊 findings report in the report chassis —
plus two reality-forced engine decisions from the first run on foldbirtok1935:
the join unit is the **page-level column sequence** (not the lattice band),
and **flat cells are separator bands**, with `exclude_keys` declaring printed
totals/headers as non-records. Scoreboard counts clutter correctly.

## 2026-09 — Lattice upgrades, newsflow, learning-diagnostics plan

- Multi-lattice batch correction (stacked tables), lattice-completion hole
  fixes, selectable split rules (Sep 10–11).
- P10 learning-diagnostics explainer + roadmap (Sep 11), page soft-delete +
  status-colored page selector (Sep 12).
- **Newsflow** (Sep 15–17): newspaper flow reconstruction — columns, bands,
  fold detection, horror vacui, reading order, article group_ids; Markdown
  export of the reconstructed flow.
- Perspective correction rebuilt again (token stage, zoomable); batch OCR
  became a server-side background job (Sep 19).
- Dataset Phase 1 marked shipped in the plan doc.

## 2026-10 — Learning diagnostics built; dataset Phase 2 + quality dashboard; declaration UI

- **Oct 1 — P10 built**: frozen test set, status-filtered training export
  (verified-empty negatives), training ledger, auto-evaluation with the
  corrections-per-page metric, nested learning-curve subsets, correction
  telemetry; P9.6 trash page; S-key skip; inbox label-set copy.
- **Oct 5–7 — newsflow round 2**: editable flow fields, flow_order-aware
  JSON propagation, the flow grid (view + edit).
- **Oct 7–8 — dataset Phase 2 + P11, one push**: `app/diagnostics.py`
  (identities with one-OCR-slip culprit suggestion, printed totals with
  best-suffix anchoring, log-scale IQR/MAD, digit excess, trailing-"1" per
  page column, optional ESD; confirmations + adjudication + run history),
  the `quality.html` data-quality dashboard, badges + ✓ fix / ✓ genuine in
  the editor report. Then the **dataset declaration API + 📋 editor window**
  (test build, page map, sum discovery — rebuilt foldbirtok_main from
  scratch, 33 variables / 3,413 records). Training-ledger robustness; GPU
  push survives root-owned leftovers; self-fine-tune exposed in the
  dashboard.
- **Oct 9 — ratio rules (A3)** (`dfa77e6`): declared num/den bounds whose
  operands may come from another dataset (`dataset:var`) or project
  (`project/dataset:var`), joined on the resolved entity key ID — the
  tractors-per-acre class of checks; findings anchor at the local cell and
  are confirmable. *Incident note: an out-of-date session first committed a
  duplicate "Phase 2" over the real one (`c03ccee`) and reverted it minutes
  later (`4210835`); nothing was lost, production never ran the bad code —
  the lesson (pull + read status lines before building) is now codified in
  CLAUDE.md, along with this file's maintenance rule.*
- Oct 9: capabilities reference (00) + this version history (12) added;
  documentation upkeep becomes part of every commit.
- Oct 9: docs — temporal authority reframed as general infrastructure
  (slices for attribute change + succession edges for entity
  transformations; firms are the motivating future case), per Attila; not
  a Techxtremism-specific unblocker.
- Oct 9: design principle made explicit (Attila): **Dedust is software, not
  a per-project tool** — the engine stays generic, projects are instances
  via data/config files; no feature is designed around one research project.
  Stated in 01_project_overview, README conventions, CLAUDE.md.
- **Oct 18 — detection scope (nested detection, §H8)**: `app/scope.py`
  + `prepare_training_data(scope=)` crop export (per-parent crops under
  `intermediate/crops/`, translated + clipped children, childless parents
  as negatives, split inheritance), `infer_layout.py --parents` crop
  inference with page-coordinate mapping (pure geometry shared by export
  and inference; module now imports without detectron2),
  `POST …/apply-predictions-merge`, `detection_scope` in project config +
  dashboard selector and ⤵ Merge button, scope on every train / infer /
  infer-from / fine-tune request and ledger row. 20 tests, no GPU; design
  in 09 §H8. Config PATCH now uses the atomic writer.
- **Oct 18 — §H8 second slice: cascade without cloned label sets**:
  infer-from accepts a source whose labels are a *subset* of the target's
  (`scope.missing_labels`; source order = class ids; gate runs before the
  GPU-server gate; SSE log names predicted vs untouched labels),
  fine-tune-from stays strict (class head is copied — documented),
  `apply-predictions-merge` gains a page-scope mode keyed by `labels`
  (`scope.merge_labels` / `merge_apply_labels`: scored shapes of the set
  replaced in place, other labels + unscored shapes + skip pages untouched,
  multiset change detection → strictly idempotent), dashboard remembers the
  last whole-page infer-from per project and offers **⤵ Merge model labels**
  with the label set in the confirm. 8 tests on `_smoke_` fixtures incl. the
  full parent → merge → within-scope cascade; suite 255 green.
- **Oct 18 — record chaining (§H5 for one parent label)**: `app/records.py`
  (reading order with band/column logic, sweep with `continuation` /
  `group_id` / `group_locked`, forward-resweep seed, registry, page-order
  check), config `record_label` + `layout_columns`, shape PATCH for the
  marks, `POST …/sweep-records` (dry run, from_stem) + `GET …/records` +
  `GET /api/records/context`; editor `records.js` (C hotkey, inspector
  button, tint + ⛓ glyph + `r<id>` badge in drawOverlay, batch ops
  ⛓ sweep / browser on the report chassis), dashboard selectors. 18 tests
  on `_smoke_` fixtures (column ordering, cross-page chaining, locked ids,
  idempotence, orphans, forward resweep, rows-PATCH survival); suite 273
  green; verified in a browser on :8001. Live server not restarted.
- **Oct 18 — crop round trip (crops as pages + write-back, §H8)**:
  `app/crops.py` (`derive_crops`: every box of a label → image page
  `<stem>__crop<k>` of a target project with `flags.crop_source`
  provenance incl. `group_id` / `continuation`; idempotent, provenance
  refresh, stale detection with policies keep / replace / force, human /
  reviewed crop pages protected, vanished boxes reported, optional carried
  children stamped `crop_origin` on the source; `write_back`: shapes
  translated to page coordinates incl. absolute row bands with all content
  kept, `crop_origin` stamp + record id, same-origin replacement only,
  table-id renumbering on collision, stale skipped, multiset change
  detection, dry run), endpoints `POST …/derive-crops` (creates the target
  project when missing) and `POST …/write-back`, `/api/records/context`
  now returns `projects_root`; editor `crops.js` (batch ops ✂ cut / ⤴ write
  back with dry-run previews and source-page undo snapshots, origin pill
  with source deep link, ⤴ badge on written-back shapes). 15 tests on
  `_smoke_` fixtures; docs 00 / 03 / 09. Live server not restarted.
- **Oct 18 — derive record fragments from start / stop / ignore roles
  (§H5/§H8: the detector learns starts and stops, fragments are
  derived)**: `app/fragments.py` (pure: `normalize_roles`, `InkMap` row /
  column ink projections with ignore boxes masked out, `derive_page` —
  bands at wide boxes, columns from the sweep's gutter logic, leading
  continuation while a record is open, start → next start/stop, last
  start → column bottom, stop closes, ink trim + margin, empty dropped,
  `carry_open` threaded page to page; `is_replaceable` replacement rule,
  `merge_fragments` keeping identical fragments / protecting hand and
  edited boxes / suppressing overlaps, `derive_project`), config
  `record_roles` (`PATCH …/config`, validated against the label set, the
  record label carries no role; `/api/records/context` returns it),
  `POST /api/project/{name}/derive-fragments` (statuses, pattern, margin,
  threshold, dry run, chained sweep, per-page counts + `empty_pages`),
  editor batch op **⛓ Records: derive fragments** (role table that PATCHes
  the config, statuses, margin, ink threshold, then-sweep, dry-run preview
  with per-page rows and the zero-starts-zero-stops list, confirm, undo
  snapshot), ⚙ in the record badge for derived shapes, dashboard roles row.
  13 tests on `_smoke_` fixtures with synthetic page images; docs 00 / 03 /
  09. Live server not restarted, not pushed.
- **Oct 19 — fragment derivation: no banding in a single column** (bug
  found by the first real dry run on compass_1877: every full-width firm
  heading became a band, so one start yielded heading + continuation
  instead of one fragment). `fragments._bands`: `layout_columns: 1` → one
  band; `auto` → bands only when the narrow role boxes reveal a gutter;
  `2` unchanged. Regression test; the wide-start test now states both
  behaviours; doc 09 §H5. Pushed and redeployed to Azure.
- **Oct 19 — record browser: readable crops**: fragment thumbnails 150 px
  high (were 60) and click-to-enlarge overlay (`_recShowCrop`, Esc/click
  closes) — a whole firm entry was unjudgeable at thumbnail size.
- **Oct 19 — record browser strip view**: 📖 toggle (remembered) renders
  every fragment as a full-width crop one under the other in record order
  (record head / ⛓ continuation edge colour, jump / toggle / resweep per
  fragment), so a volume's records can be read continuously; list view
  kept.
- **Oct 19 — fragment ink trim: scan edges + furniture lines** (second
  real-run bug, compass_1877 p70: the dark scanner edge pinned the leading
  continuation to the page top and the page number outside the running
  head's ignore box kept the head inside the crop). `InkMap.from_image`
  clears a 2 % frame (`clear_edges`); an ignore box in the top/bottom 20 %
  of the page masks its whole line. Regression test; doc 09.
- **Oct 19 — render scale + re-render pages** (`app/rerender.py`): the
  PDF import scale is a project setting (`config.render_scale`: number or
  `native` = embedded-scan resolution; `render_longest_px`) used by upload /
  path / inbox imports (dashboard select in the Import card, config PATCH
  validation). `POST /api/project/{name}/rerender` re-rasterizes the
  PDF-imported pages at a new scale and multiplies every coordinate (shape
  points, absolute row bands, `raw` / `mask`, `derived_from.bbox`,
  predictions, records registry) by the exact factor; dims + `pdf_scale` +
  a `rerender` provenance note updated, stems unchanged; dry run (counts,
  factor, refused pages: no source, PDF missing, image missing, altered
  since import); apply = background job with status polling and a zip
  backup under `backups/`; same-scale re-run is a no-op. Dashboard modal
  🔍 Re-render pages… (dry run → confirm → progress). 10 tests on a
  `_smoke_` project built from a generated PDF; docs 00 / 03 (the row-band
  unit in 03 was wrong: bands are absolute page pixels). Live server not
  restarted, not pushed.
- **Oct 20 — fragment ink trim: text bands, not first ink** (third
  real-run bug, compass_1877 p38 after the native re-render: a stain just
  below the edge frame started the leading fragment, so the running head
  sat inside it). `InkMap.text_bands`: a run of inked rows is text only
  when its ink spans ≥ 6 % of the slot width; `_trim` uses the first/last
  band. Regression test extended (stain, short last line kept, blot
  ignored); doc 09.
- **Oct 21 — fragment width: one text extent per column slot** (user
  report: a speck in the margin pulled single fragments out to the page
  edge). `InkMap.slot_text_extent`: the page-level per-column ink profile
  (full-width bands and stop boxes left out), kept at ≥ 5 % of its peak in
  runs ≥ 1 % of the slot wide; `_slot_extent` falls back to the median
  edges of the role boxes, then to the rows' own extent. Every fragment of
  a slot shares that x extent. Test; doc 09.
- **Oct 21 — text bands: density and height conditions** (p82 scattered
  dust spread wide but held ~2 px per row; p446 a 4-row scanner-edge line
  at the frame's edge — both passed the width-only band test). A band's
  rows must hold ≥ 1 % of the slot width in ink on average, and a band
  must be ≥ 40 % of the page's median band height (when ≥ 3 bands). These
  are properties of print, not of the two pages; regression test extended.
- **Oct 21 — batch confirmations in the panel, not browser dialogs**: the
  derive-fragments, resweep-all, cut and write-back ops asked `confirm()`;
  a browser set to suppress a page's dialogs answers "no" invisibly, so a
  real run silently ended after its preview (two such runs on
  compass_1877). `_batchConfirmInline` (batch.js) renders Apply / Cancel
  inside the batch progress area instead.
- **Oct 21 — ⤵ Merge model labels for a project's own model + label
  picker**: the page-scope merge-apply was only offered after an
  infer-from; it now shows in page scope always, with an in-panel label
  picker (preset = the last infer-from source's labels, else all project
  labels) and no `confirm()`. Needed in a crop project whose pages already
  carry the parent's start boxes: merge `table` alone, leave the carried
  (still scored) start boxes untouched.
- **Oct 21 — merge-apply skips corrected / verified pages by default**
  (incident: a page-scope merge wrote over verified firm images — a box a
  person moved or checked still carries its detector score, so "scored =
  predicted" is not a safe guard on a human-touched page). Both merge
  modes take `statuses` (default `["predicted"]`, status-less pages count
  as predicted; `skip` refused); the dashboard picker has page-status
  checkboxes with corrected and verified off. Test.
- **Oct 21 — model reuse checks read the trained class list, not the
  palette** (compass_1877's palette gained `firm` after its start/stop/
  ignore model was trained, so fine-tuning 1882 from it was refused).
  `_trained_labels(project)` = train_summary.json `model_labels` (else the
  exported COCO categories); fine-tune-from compares the target's classes
  with it in order (same set / other order → reorder hint), infer-from
  takes it as the model's label set; the project detail exposes
  `trained_labels`; ledger rows record `model_labels`. Test.
- **Oct 21 — dashboard: notes, tags instead of the pipeline stage,
  collapsed project groups.** Notes card on top of the project detail
  (`config.notes`, autosaved, debounced); the Pipeline card and Advance
  Stage button are gone, a Tags card (`config.tags`: chips, add box with
  cross-project datalist suggestions) takes its place and the list rows
  show tags as chips that filter the list; the config PATCH accepts
  `notes` (string) and `tags` (list of unique non-empty strings, trimmed,
  400 on anything else), `GET /api/projects` returns `tags`; the project
  list folds `<prefix>_<digits>` siblings under one bare-prefix row with a
  ▸ toggle (state in localStorage, active project's group always open).
  `pipeline.json` untouched; CLI `advance` / `set-stage` marked deprecated.
  Test (`tests/test_dashboard_config.py`).
- **Oct 21 — source-PDF fallback works across operating systems**
  (foldbirtok1935 on Azure: page JSONs carry the Windows path baked in at
  import; on Linux `Path(...).name` left it whole, so the sources/ basename
  fallback never matched and "PDF refresh" / text-layer clipping failed).
  `_resolve_pdf_source` splits the basename on both separators. Test.
- **Nov 2 — `gpu_scaffold/wait_for_vm.ps1`**: retries starting the Azure GPU VM
  every 5 minutes while Azure reports no capacity (`AllocationFailed`), notifies
  on start, stops on any other error, gives up after 12 hours.
- **Nov 2 — ignore boxes are hard cuts in fragment derivation** (user:
  running heads flagged `ignore` still ended up inside the leading
  continuation when anything band-like sat above them). `_carve` splits
  every fragment's y-range at the ignore boxes overlapping it and trims
  the pieces separately; later pieces are ⛓ continuations. A fragment can
  no longer overlap an ignore box. Test.
- **Nov 6 — model classes as a subset of the palette (roadmap P13, phase 1)**:
  `train_labels` in the config (dashboard checklist), used by Prepare /
  Train / Fine-tune; negatives counted after the class filter; own
  inference and the infer-from gate read the trained classes; test-set
  scoring counts only the model's classes (it counted every label, so
  derived record boxes inflated corrections-per-page). Plan: roadmap P13,
  doc 11 "Pooling". Tests.
- **Nov 6 — training on several projects (P13, phase 2)**: `training_sources`
  / `eval_projects` in the config (validated: existing, not itself, not
  both); Prepare / Fine-tune export every source's pages with its own test
  set (400 when a source lacks a model class), multi-project COCO names
  under `/workspace`, source images uploaded only where missing, per-source
  counts in the summary + ledger. Single-project exports unchanged. Tests.
- **Nov 6 — training data panel + per-project scoring (P13, phase 3)**:
  "Training data → Choose projects…" in the dashboard (train / held-out per
  usable project, counts, label gaps; `GET training-candidates`);
  "📏 Score per project" (`POST score-projects`: model on each project's
  frozen test pages, scored separately, saved as `score_by_project` on the
  ledger row and shown in the history). Smoke-tested locally; the GPU path
  is untested on a real run. Tests.
- **Nov 6 — editor ⊞ Merge overlaps**: merges overlapping boxes of the same
  label into their union box (chains and several groups per page; never
  across labels; lattice cells untouched; best score kept, stale text
  dropped; undoable) — for verifying model predictions that stack several
  boxes on one object. Checked in the browser on a smoke page.
- **Nov 10 — plan: cross-source entity linkage** (`13_entity_linkage.md`).
  Records resolve to a shared authority at annotation time with three
  outcomes (same / new / successor), succession edges beside slices,
  authority-declared normalisation + blocking boosts + a sequence prior,
  entity view (P12 item 2), coverage flag, entity × source-year export.
  First instance: firms across Compass volumes. Docs only, nothing built.
- **Nov 10 — entity linkage: the four open questions decided** (opaque IDs,
  overrides on the record, duplicates via `duplicate_of` edge, same-vs-
  successor rule by printed name). `13_entity_linkage.md` §5.
- **Nov 10 — authority write primitives (entity linkage E1)**: `POST
  /api/authority/mint | slice | edge`, `GET /api/authority/edges`; schema
  additions `id_scheme`, `normalize.strip_tokens` (phrases stripped anywhere,
  both sides of the match), alias `lang`, `edges[]` with `duplicate_of`
  collapsing to the survivor in the resolver; `firms_hu.authority.json`
  (empty). 9 tests on a throwaway authority dir. Not deployed.
- **Nov 10 — record-level structured extraction (entity linkage E1b)**:
  `app/record_extract.py`, `POST /api/project/{name}/extract-records`, batch
  op 🧩 Records: extract with a schema (schema / model / prompt / overwrite /
  attach text / max images; dry run; chunked with progress); one call per
  record with all fragments' crops + attached text in reading order; object
  on the head fragment as `structured` + `record`; record browser 🧩 chip +
  JSON popup; `/records` returns the summary. 6 tests, LLM stubbed. Not
  deployed.
- **Nov 10 — sample identity schema** for directory records
  (`samples/schemas/directory_record_identity.json`), drafted from Compass
  1877/1882 crops: 14 nullable fields, strict-mode friendly. 13 §1b points to it.
- **Nov 10 — record-level entity resolution (entity linkage E3)**:
  `app/record_resolve.py`; config `record_authority` + `source_year`;
  `GET …/records/candidates` (identity-object queries, seat / founded /
  county / legal-form boosts, candidates' facts + last slice + crop),
  `POST …/records/resolve` (same / new / successor / clear → authority file
  + head-fragment mark), `POST …/resolve-records` (floor + margin auto-same,
  mint-unmatched bootstrap, human marks kept); batch op 🏛 Records: resolve
  to entities; record browser 🏛 chip, resolve panel, unresolved filter. 6
  tests on a throwaway authority + `_smoke_` project. Not deployed.
- **Nov 10 — record extraction through the batch service (E1c)**: `POST
  …/extract-records/submit` (🌙 checkbox in the extract panel) packages one
  request per record into the provider's batch service; the overnight job
  list shows it as a 🧩 records job and ⬇ Apply writes the answers onto the
  head fragments. The chunk / upload / manifest generator is now shared by
  the cell and record lanes (`_batch_submit_stream`); the overnight apply
  confirm is in-panel. 2 tests with a fake provider.
- **Nov 10 — batch jobs listed in the extract panel**: the 🧩 Records: extract
  panel shows the project's batch jobs with ⟳ / ⬇ Apply / cancel, so a record
  job is applied where it was submitted; the renderer fills both lists.
- **Nov 10 — batch UI fixes**: the in-panel confirm bar floats above the modal
  (it was drawn under the pinned footer buttons, unclickable); applying a
  finished batch job no longer asks for confirmation.
- **Nov 10 — record resolution: same-source exclusion + whole-name score**
  (after the real 1877 bootstrap merged 298 records into just-minted
  entities). A record never matches an entity holding a slice from its own
  source; candidates are re-scored on the whole folded, legal-form-stripped
  name (token-sort ratio). Dry run now equals the real run. 2 tests.
- **Nov 11 — record resolution: a record named only in a third language**
  (other_names, e.g. Romanian) can be minted; its first other name is the
  display name. Found on the real 1877 bootstrap (1 of 805).
- **Nov 11 — record resolution: rarity-weighted name score + decision tiers**
  (the real 1882 run accepted 'Adonyi' ~ 'Baáni takarékpénztár' at 88). Index
  idf per token; `_auth_whole_name_score` matches tokens fuzzily and weights
  them; `decide()` tiers sure / good / weak against lenient seat and year
  agreement; batch items and the resolve panel show the reason and seat≠ /
  year≠ flags. Tokens may match an adjacent pair joined (Marmarosszigeti /
  Marmaros-Szigeti), each side scored in its own weights; ambiguity only
  when the runner-up is close on the name AND after boosts, and only for a
  match the tiers would accept. Simulated on a local copy of 1882: 599 of
  825 auto-same with sound reasons. 3 tests on the real failure pairs.
- **Nov 11 — entity view (entity linkage E5 / P12 item 2)**: dashboard
  sidebar Projects | Entities toggle (authorities with their linked projects,
  years, resolved / open counts, Open browser); `app/static/entities.html` +
  `GET /api/entities/groups|table` (`app/entities.py`): one row per entity,
  one column per linked project by year, cells open the editor on the head
  fragment (`?folder=&stem=&idx=`), edges, facts, aliases, search, filters,
  open records per project; record heads cached on the folder signature.
  Project summaries carry `record_authority` + `source_year`. 4 tests;
  checked in the browser on smoke projects. Not deployed.
- **Nov 11 — model judge for open records (13 §2.3)**: `app/record_judge.py`;
  stage 1 decision model (System One / Microsoft-Decision-1; env
  `DEDUST_DECISION_*`), stage 2 vision model on crops; `POST …/judge-records`,
  `POST …/records/accept-suggestions` (accept ≥ p / dismiss);
  `authority_suggestion` on the head fragment; batch panel 🤖 Judge / ✓ Accept /
  ✕ Dismiss, record browser chip with ✓ ✕, suggestions in the entity browser.
  compose passes the three env vars. 3 tests with both models stubbed.
- **Nov 11 — batch panel tidy-up** (user: too much text, too many buttons): the
  record panels' explanations are ⓘ hover tips; the judge is two operations
  in the list (🤖 judge open records, ✓ accept / dismiss suggestions) run by
  the modal's Run button, no inline buttons; the resolve-only settings row
  shows only for the resolve operation; the vision model defaults to an
  Azure one; the authority picker fills after the context loads.
- **Nov 11 — batch messages panel + judge fix**: every batch operation's
  progress, results and verbose log live in a Messages panel beside the
  modal (shows itself when written, ✕ clears; the card shifts left), never
  over the buttons. Judge: a record with no candidate is suggested `new`
  (stage rules, 0.7) without a call — the decision model needs two options
  (7 of 229 errored on the real 1882 run); its error text is the message
  only. Test.
- **Nov 11 — entity links from the record browser**: the entity in a
  suggestion line, a resolved chip or the candidate table opens the entity
  browser in a new tab filtered to that id (`entities.html?authority=&q=`).
- **Nov 11 — founded-after-seen rule + new from a suggestion**: a record
  founded after the candidate's first listing is never auto-same (resolver,
  candidate row flag, judge convention); the suggestion line in the record
  browser gains ＋ new beside ✓ and ✕. Test.
- **Nov 11 — founded-after-seen is evidence, not a veto** (user: a credit
  union re-listed "mint részvénytársaság" with the conversion year as its
  founding is the same firm). The flag stays on the candidate row and in the
  judge's text as a likely re-foundation / legal-form change; the tiers decide.
- **Nov 12 — chain button resweeps; joins via head marks** (user: a fragment
  marked as continuation stayed a separate unresolved record). The ⛓ toggle
  in the record browser renumbers from its page right away; the entity table
  and the candidate crops locate a record through the head fragment's
  `authority` mark instead of the (renumbered) group id; stale slices are
  flagged. Test: cells survive a renumbering.
- **Nov 12 — ⛓ Records toolbar button** in the editor opens the record browser
  directly (shown when the project has a record label); the batch op stays.
- **Nov 12 — Record browser: keyword search in the resolve panel** (`q` on
  `…/records/candidates`: name / alias / seat / entity id, same table and
  buttons, no batch verdict against a keyword) and the browser reloads
  positioned on the next record after a decision, suggestion, chain mark or
  resweep (previously it jumped back to the top). Test: keyword candidates.
- **Nov 12 — Roadmap P14: early-stopping training monitor** added to
  `07_improvement_roadmap.md` (periodic test-AP evaluation, surviving
  checkpoints, automatic/manual stop, dashboard curve). Plan only.
- **Nov 12 — Entity merge (plan 13 §5.3)**: `POST /api/authority/merge`
  (duplicate_of edge, lower id survives, returns the same-year conflicts)
  and `/unmerge`; the entity table groups rows by survivor
  (`entities.group_by_survivor`: merged names as aliases, cells tagged with
  the entity they came through, `merged_from`, `conflicts`); the candidate
  matcher folds a merged group into one candidate (`merged_entity`) and
  excludes the whole group on a same-source slice; ⊕ merge in the entity
  browser (search box) and in the record browser's candidates panel; ✕
  unmerge on the chip. Tests: merge/unmerge/conflicts, merged candidates.
- **Nov 13 — Records from lattice rows (plan 13 §6)**: `record_datasets`
  in the project config makes the rows of the named dataset declarations
  the project's records (`_ds_collect_records`: head = key cell, fragments
  = the variables' cells, `values`, `identity` from the declaration's new
  `record.identity` map; `record_resolve.unspace` collapses letter-spaced
  print); `_collect_for`, the record list, `_project_heads` and the browser
  context dispatch on it; the sweep refuses such projects; dashboard
  "Records from datasets" input; browser hides chain / resweep for them.
  Tests: `tests/test_records_from_datasets.py`.
- **Nov 13 — `L` hotkey** opens the 🔲 Lattice modal (same guard as the
  other letter keys: not inside a text field, only when the button is
  enabled); listed in the `?` cheatsheet.
- **Nov 13 — Table type by header** (`scope.header`, `header_labels`,
  `header_carry` on dataset declarations): `_ds_tables_in_scope` picks a
  page's tables by matching folded header text per column instead of by
  table id; inheritance over page breaks with a finding; the builder's two
  table loops follow it; `GET /api/datasets/coverage` (per table: columns,
  rows, header text, covering declarations; uncovered / multi lists);
  header field in the 📋 Dataset window. Survey of gazette_1876 behind it:
  1123 tables, 7-col registers + 4-col bankruptcies, 7 unsplit 8-col
  tables, 11 header-less continuations. Tests:
  `tests/test_dataset_header_scope.py`.
- **Nov 13 — Header scope hardened on the real gazette_1876** (1123
  tables): the header row takes every cell of the row (a header cell left
  labelled `table_cell` no longer hides the type); plain patterns match
  fuzzily (`header_fuzzy`); split-off tables that count columns from 0
  are shifted to 1 (`_ds_col_shift`) and the editor's ✂ Split now
  numbers from 1 like detection; `record_resolve.unspace` joins only runs
  of single-character tokens ("Wessely S a l a m o n"); the skip-page
  finding is dropped for single-slot books. Coverage after: 1112 of 1123
  tables (egyéni 716, társas 368, csőd 28); 11 left for the editor (3
  ghost-column tables, 3 header prints beyond fuzzy reach, 5 header-less
  stubs). Three declarations written to gazette_1876 on Azure.
- **Nov 13 — Record browser opens for dataset-sourced projects**: the
  editor's project guard accepted only a record label ("No record label
  set…" on gazette_1876); it now accepts `record_datasets` too, and only
  the sweep and fragment derivation still demand a label.
- **Nov 13 — Record browser paging + 🗂 Coverage**: the browser renders
  150 records per page (pager, page number box, filter on name / cell
  values / entity / `pNN`; the focused record picks the page) — gazette_1876's
  18,736 rows made the tab crawl when rendered at once; dataset-sourced
  projects hide the sweep buttons. The 📋 Dataset window gets **🗂
  Coverage**: per-declaration counts, the tables no declaration covers and
  those two cover, with header texts and a click-to-page.
- **Nov 13 — Lattice edge pick**: in edit mode the grid's outer margins are
  pick zones — click beside row r / above column c to select all its cells
  (Ctrl adds); deleting a whole row or column renumbers the table so the
  numbering stays gap-free (`_latticeCompactAfterDelete`, only the gaps the
  deletion made).
- **Nov 13 — 📋 Dataset window minimizes**: ▁ shrinks it to a pill
  (bottom right, above the record browser's pill) with the name and the
  uncovered-table count; clicking a page in the test results or the
  coverage list minimizes by itself; restore brings the same window back.
- **Nov 13 — Ledger layer (plan 13 §6b)**: `app/ledger.py` parsers
  (`date_hu`, `issue_ref`, `folio`, `event_type`, `issue_of_pages`);
  declarations: `inherit: ditto` on variables, `record.derive`; identity
  keys `court` / `event_date` / `event_type` / `issue` / `issue_ref` /
  `registry_no`; `record_source_kind` (census | ledger) in the config,
  dashboard select; slices carry `date`, `event`, `provenance.issue`,
  attrs `court`; the authority index maps (source, issue) → entities;
  candidates: `courts_agree` + `BOOST_COURT`, cited-issue lane +
  `BOOST_ISSUE`, no same-source exclusion for ledgers; `decide` blocks on
  a different court; the batch mints registrations only. Tests:
  `tests/test_ledger.py`.
- **Nov 13 — Ledger batch in two passes + registry authority**: for a
  ledger with minting, pass 1 mints the registrations together
  (`_bulk_mint`: one authority update, one write per page, sequential ids),
  pass 2 resolves the other rows one by one against the index that now
  holds the year's registrations (per-row minting was O(n²) on 18.7k rows).
  `authorities/firms_registry_hu.authority.json` (empty, prefix R) created
  and installed on Azure; gazette_1876 set to kind ledger with this
  authority, its declarations gained `inherit: ditto` on the court,
  `record.derive` and the court identity field. Not yet run.
- **Nov 13 — Resolve batch as a job + authority sessions**: `background`
  on `POST …/resolve-records` runs the batch in a server thread with live
  status (`…/resolve-records/status`: state, pass, done / total, counts,
  current record; `…/stop`); the batch panel polls it and shows a progress
  line with ■ Stop, and resumes on reopen. `_AUTH_SESSIONS`: a write run
  holds the authority in memory — `_load_authority` serves the session's
  index, `_auth_file_update` applies updates in memory and adds new
  entities (and, for same decisions, slices and aliases) to the index
  incrementally; flushed every 60 s and at the end, index rebuilt once.
  Measured need: the local 1876 run's pass 2 rewrote 15 MB per decision.
- **Nov 13 — Schema copy between projects**: `GET /api/schemas/catalog`,
  `POST /api/schemas/copy {from_project, name, as_name}` (409 when the
  name exists here); "⇩ copy from another project…" in the LLM panel's and
  the batch panel's schema pickers (`schemaCopyChooser`). The Compass
  identity schema no longer has to be re-created per volume. Test:
  `tests/test_schema_copy.py`.
- **Nov 13 — Batch resolver skips crop lookups** (`_record_candidates(…,
  crops=False)`): locating a candidate's crop walks its project's record
  heads, whose cache every written mark invalidates — in the 1876 run that
  rebuilt 18.7k rows per candidate. The batch never shows crops; the
  browser and the judge still get them.
- **Nov 13 — Ledger bootstrap tuning from the local 1876 run** (1.5 min
  for 18,736 rows): `inherit: ditto` also treats wordless print ("3>",
  "í") as a ditto — such cells had become carries and emptied the court
  of 2,942 rows; `mint_changes` on the batch (checkbox "also mint change
  events (first volume)") mints change / deletion events that match no
  entity, for a ledger's first volume.
- **Nov 13 — Batch panel hint for dataset-sourced projects**: instead of
  "Pick the record label first" the records row says which declarations
  the records come from.
- **Nov 13 — Batch OCR speed**: whole-cell tesseract in the batch job runs
  one tesseract process per core over all cells of a page (list file, TSV
  output parsed by `_tess_parse_tsv`, `OMP_THREAD_LIMIT=1`) instead of
  one process per cell; measured on the Azure VM (2 vCPU, hun+deu) 0.26 s
  → 0.03 s per cell, so a 133k-cell volume takes about an hour, not a day.
  Falls back to cell-by-cell when the batch call fails. Tests:
  `tests/test_ocr_batch_tess.py`.
- **Nov 13 — Notes view** (dashboard sidebar tab Projects | Entities |
  Notes): topics of timestamped notes on a post-it board, `app/notes.py`
  (one JSON file, `DEDUST_NOTES_PATH` / data volume / repo root) and
  `/api/notes` (topics CRUD, notes add / edit / delete). The sidebar's
  + New, Inbox and trash buttons belong to the Projects view and hide
  elsewhere; + New becomes + Topic in Notes. Tests: `tests/test_notes.py`.
- **Nov 14 — Declaration copy between projects**: `GET /api/datasets/catalog`
  (every project's declarations with unit, pattern, header patterns,
  variable count), `POST /api/datasets/copy {from_project, name, as_name}`
  (renames the `name` field, 409 when taken); "⇩ copy from another
  project…" in the Dataset window's picker (`_ddCopyChooser`). Test:
  `tests/test_dataset_copy.py`.
- **Nov 14 — Registry key and cross-volume citation lanes** (13 §6b): the
  authority index maps (court key, folio) → entities (`by_key`, kept
  current in sessions); a row whose order column prints `folio/sub` finds
  the entry holding that position (`BOOST_KEY`, `decide` → "registry key"
  even under a new name, never across courts); citations of another volume
  ("Lásd az I. évfolyam 14. számát") map ordinal → year via the authority
  file's `first_volume_year` → the linked project of that year → its issue
  map; letter-spaced and line-broken notes are parsed (`unspace`,
  dehyphenation in `ledger._fold`). `firms_registry_hu` gets
  `first_volume_year: 1876`. Measured on 1877: 4,594 of 5,121 rows carry a
  folio, 651 cite 1876. Tests in `tests/test_ledger.py`.
- **Nov 14 — Citations as printed**: `parse_issue_ref` reads only after
  "Lásd", accepts "97. sz.", `»Közp. Ért.«`, and "az előbbi bejegyzést"
  (`previous`); a citation without a volume is looked up in this volume
  and the previous one; the entry-above lane (`pointed`, the collector's
  `prev_head`) decides "same"; a ledger row at an unknown registry key is
  minted whatever its verb ("new registry position"). First 1877
  rehearsal before this: 576 same (370 name, 110 key, 96 name + facts),
  510 open; 0 citations parsed of 973 — the format differed from 1876's.
- **Nov 14 — `firms_registry_hu.authority.json` untracked**: the file is
  instance data the server writes (18.8k entities on Azure); tracking it
  made every `git pull` on the VM refuse to merge. It stays in the working
  tree, ignored by git; a new instance starts it from the empty header
  (see 13 §6b).
- **Nov 14 — Batch speed for ledgers**: the panel's dry run is a server job
  with the progress line too (it is the same work as the write run; a
  synchronous request stalled the tab and the tunnel); a ledger row whose
  registry sub-number is 1 is a first entry by definition and skips the
  candidate search (about four fifths of a volume's rows).
- **Nov 14 — Folio conflict blocks a match** (`folio_agrees`, `decide` →
  "registry position differs"): a candidate holding another folio at the
  row's court is another registry entry; the 1877 run on Azure (585 same,
  4,486 new, 78 open, 5 nameless; 5,071 events, 4,605 with a folio) had
  13 such attachments. The batch panel's dry-run summary says that a dry
  run cannot attach later events to the firms the run itself would create.
- **Nov 14 — OCR edge cleanup** (`_ocr_strip_edges` in `_tess_group_lines`):
  grid-line debris at the ends of a Tesseract line (bars, brackets, stray
  quotes) is stripped, a line with no letter or digit left is dropped; a
  trailing dot stays ("Jós."). Applies to the single-cell and the batch
  path. The PDF layer is no longer the plan for new Gazette volumes: batch
  OCR (an hour per volume) wins in the best-layer rule.
- **Nov 15 — OCR layer made usable for the Gazette** (after the first
  OCR-based rebuild lost 450 rows and 80 cross-year links): OCR crops get
  12 px of padding (`_OCR_PAD`; the cell's top edge cut the ascenders and
  Tesseract dropped the first line — "Aradi" above "törvényszék"); a
  one-character line beside real lines is dropped as grid debris; the
  header matcher reads every text layer of a header cell (an OCR "a" no
  longer hides the PDF layer's "A czég birtokosa": 31 tables of 1876 had
  vanished); a court reading without a town falls back to another layer
  of the cell, then to the record above (`_ds_collect_records`). The
  existing OCR layer predates the padding; a re-OCR improves it further.
- **Nov 16 — Derived fields fall back across layers**: when a parser gets
  nothing from the best layer, `_ds_build` retries it on the other layers
  of the source cells (human, llm, ocr, pdf). Measured on 1877: the PDF
  layer parses the folio on 1,115 more order cells and the citation on 407
  more notes than the OCR layer, which is why the clean OCR rebuild
  (23,336 firms; 1877: 433 same, 66 by key, 146 open) linked fewer rows
  across the years than the PDF run (585 same, 144 by key).
- **Nov 16 — Column prompts live in the dataset declarations**: a `prompt`
  per variable and one per declaration (the table preamble), edited in the
  Dataset window; `GET /api/datasets/prompts` maps every cell of the tables
  a declaration covers (by header) to its column's prompt; the batch LLM
  op's checkbox *prompts from the dataset declarations* sends each cell
  with its own prompt, live and overnight (`LlmBatchSubmit` targets carry
  `prompt`; `_gen_batch_requests` prefers it over the job's prompt). Cells
  without a declared prompt are skipped. Tests: dataset header scope,
  OCR batch tess (413 passing).
- **Nov 16 — Example prompts for the gazette declarations; ISO dates
  parse**: the 1876/1877 `egyeni` / `tarsas` / `csod` declarations on the
  Azure instance carry a table prompt (edges are borders, every repetition
  mark → „, empty → nothing) and one line per column (ISO date + folio on
  two lines, verbatim name and note); plan 13 §6b keeps the set as the
  example for later volumes. `parse_date_hu` accepts `1877-01-30` /
  `1877-03` as is, so the LLM's ISO output feeds `event_date`.
- **Nov 16 — One LLM op with an overnight tick; declaration / column
  picker**: the "🌙 LLM — overnight batch" op is gone, the LLM op has an
  *overnight* tick instead (`_batchOp()` maps it to the overnight lane;
  nothing else changed underneath). Ticking *prompts from the dataset
  declarations* opens a picker (`/api/datasets/prompts?summary=1`): every
  declaration with prompts, its columns in a row beside it, the
  declaration's box ticking all of them; only the ticked columns are sent
  ("column not ticked" in the preview tally).
- **Nov 16 — Ink scan in chunks**: "Mark structural blanks" sends 20 pages
  per request and shows progress (Stop works); a whole volume in one
  request outlived the Cloudflare tunnel's 100 s limit and the panel got an
  HTML error page ("Unexpected token '<'") although the server finished the
  scan (1876: 15,342 blank cells marked). A non-JSON answer is now reported
  as a proxy time-out with the page count reached.
- **Nov 21 — Inbox accepts any listed folder name**: `valid_folder` only
  allowed `[A-Za-z0-9._ -]`, so a blob folder like
  `mihok_1924_II_(22-24)` was listed but refused at import ("Invalid folder
  name"). The name is only a blob prefix, so now only path separators,
  control characters and dot-only names are refused.
- **Nov 22 — VTrim**: editor button "▯ VTrim" (hotkey `T`): every box on
  the page — or the selection, when two or more boxes are selected — takes
  the median left and the median right edge of the set, so all boxes get
  one width in one column; heights untouched; Ctrl+Z undoes it
  (`verticalTrim` in core.js).
- **Nov 22 — Models view**: dashboard tab "Models": GPU server profiles on
  the left; per server one SSH listing (`app/model_registry.py`) of the
  trained models in its workspace with project, classes, date, size, own
  AP / AP50, last ledger row, plus GPU / containers / disk and the output
  folders without final weights; 🗑 removes a model's folder. A profile
  may name the Azure VM behind it (`azure_vm` field); the view shows its
  power state with Start / Stop (deallocate) via `azure-mgmt-compute`
  (new in requirements) and the instance's own identity. Endpoints under
  `/api/models/…`; tests `tests/test_models_view.py`.
- **Nov 22 — upstream errors answer 503, not 502**: an unreachable GPU host,
  an Azure call or an LLM provider error is reported with status 503 and the
  reason in `detail`. Cloudflare (the tunnel in front of the Azure instance)
  replaces an origin's 502/504 with its own HTML page, so the dashboard only
  saw "HTTP 502" with no explanation.
- **Nov 22 — Models view, round two**: the server's project list is
  vertical, each line with the pages the project's model was trained on and
  the projects pooled into it (`project_info` in `GET /api/models/servers`,
  from `train_summary.json`); a history box under the Azure switch shows
  when the VM was started / stopped recently (`app/vm_events.py` logs the
  dashboard's requests and every observed state change to
  `gpu_vm_events.jsonl` beside the profile store; `GET
  …/vm/history`); a ☁ badge next to "Dedust" in the header while any GPU
  server is alive (`GET /api/models/alive`: Azure power state, else a port-22
  knock), polled every minute.
- **Nov 22 — Models view: training facts without a summary**: a project
  prepared before Dedust wrote `train_summary.json` gets its page count from
  the COCO export (`from: "coco"`, with the export's date), and a clone whose
  train / infer scripts point at another project's output folder is shown
  as "uses the model of <that project>" (`model_of`).
- **Nov 23 — Azure switch: a failed start is named**: when Azure's instance
  view carries no power state but a failed provisioning (a start it could
  not fulfil, typically `AllocationFailed`: no machine of that size free in
  the region), the panel shows "start failed" with Azure's reason and a
  hint instead of "unknown", Start stays enabled for a retry, and the
  history box logs the failure (`power_state` / `provisioning_message` in
  `model_registry.py`).
- **Nov 23 — Keep trying**: the Azure switch gets "⟳ Keep trying", the
  server-side twin of `gpu_scaffold/wait_for_vm.ps1`: a background thread
  per profile retries `start` every 5 min on capacity errors only
  (`AllocationFailed` & co.), stops on any other error, after 12 h, or on
  "■ Stop trying"; the state answer carries the job's status (attempts, last
  error, next try), the dashboard polls it every 30 s and announces the
  outcome (toast + browser notification); an optional **ntfy topic** in the
  Azure settings pushes the outcome to a phone. Events in the history box.

- **Nov 23 — Auto-tags and the late-answer panel fix**: the project list
  shows two computed chips next to the user's tags, outlined in their own
  colours and filtering like them: **all-verified** (green; every page
  verified or skipped, at least one verified) and **has-model** (blue; a
  trained model is known — a finished training-ledger run, the model seen in
  the last Models-view listing of the project's GPU server, kept in
  `models_seen.json` beside the profile store, or a clone's scripts using
  another project's model). `app/auto_tags.py`: page statuses from the head
  of each annotation JSON, cached per file on size + mtime; a folder's first
  scan in a process runs on a background thread (`auto_tags_pending`, the
  dashboard refetches the list a few seconds later). Fix: a sidebar view's
  slow fetch (the Models view's SSH listing above all) no longer paints over
  the view the user switched to meanwhile.
- **Nov 23 — Azure settings survive a profile save**: saving a GPU server
  profile from a project's GPU Server card (`POST /api/gpu-profiles`)
  replaced the whole profile and so dropped the `azure_vm` block set in the
  Models view (the switch then said "Not an Azure VM Dedust can switch").
  The endpoint now keeps the stored `azure_vm` when the payload has none,
  as it already did for the passphrase.
- Nov 24 — **Storage on the server, with bulk removal** (Models view).
  Nothing Dedust put on a GPU server was ever removed: deleting a project is
  local, every push re-uploads the images and every inference adds
  predictions, so the host filled up. The server listing now also reports
  every project's footprint on the host (`@@WS` rows: images, predictions,
  parents, eval runs, data folder, model folder, configs / scripts) and the
  panel shows it as a "Storage on the server" table with a checkbox per
  cell, per column (one kind for every project) and per row (everything of
  a project), plus a select-all. A sticky bar sums the selection and asks
  once, inline, before `POST /api/models/servers/<profile>/remove` removes
  it all in one SSH call (`model_registry.remove_script`; the four data
  parts together become the whole data folder; `model` also takes the
  project's configs and scripts; each path is reported removed / missing /
  failed; removed models lose their has-model tag). Projects no longer on
  the instance are flagged "no project here". The models table's 🗑 now
  feeds the same selection. 3 tests.
- Dec 1 — **Atomic JSON writers leave 0644 files.** `tempfile.mkstemp`
  creates the temp file 0600; inside the Docker container that is root-only,
  so every config and annotation JSON Dedust had written was unreadable to
  the host user running the nightly azcopy backup — 57,948 files (1.1 GB,
  all the hand corrections) had never reached the blob while the images had
  (found while checking the Népszava projects' backup before freeing the
  VM's disk). `server._write_json` and `rerender._write_json` now chmod the
  temp file to 0644 before the rename. Existing files on the VM need a one-off
  chmod (or the backup must run as root). 2 tests.
- Dec 1 — **Record browser: page links open a new tab.** Clicking "p279 · #3"
  on a record used to navigate the current editor tab, which closed the
  browser (reopening meant batch → browser → find the record again). The
  link now opens the fragment in a new editor tab through the existing
  `?folder=&stem=&idx=` deep link; the browser stays where it was.
- Dec 2 — **Resolve records: mint unmatched no longer mints unsure records.**
  With *mint unmatched* on, every record that was not a confident match
  became a new entity, including those whose best candidate was held back
  (good name but a fact contradicts, weak name not corroborated, runner-up
  too close). In a later volume of a source family these are often the same
  entity, so the run made duplicates. `record_resolve.decide3` now also
  says whether an open record's candidate was held back; the batch leaves
  such records `unresolved` (reason "…; possible match, not minted") for the
  record browser and mints only records with no plausible candidate. A
  ledger row at a new registry position is still minted. 1 test + tier
  assertions.
- Dec 4 — **Resolve records: undo of a project's automatic resolution.** A resolve
  run could not be taken back: *clear* drops one mark and leaves the entity
  and the slice in the authority file, and no backup held the authority
  files. `POST …/resolve-records/undo` (`record_resolve.undo_auto`; batch
  panel button **↩ Undo automatic resolution…**) removes the project's auto
  marks, the slices they wrote, the aliases the project added and the
  entities the run minted. Human marks stay; an entity the run minted that
  has since been linked, or that another source resolved to, stays. Dry run
  by default (counts only); a real run first saves the authority file and
  the touched pages to `intermediate/resolve_undo_<time>.zip`. Ids of removed
  entities are not reused (`id_scheme.last`). 2 tests. Operations, same day:
  the VM's nightly backup now also copies `authorities/`.
- Dec 4 — **Personal sign-in and the people list (Phase B step 1).** Until
  now whoever held the one shared token could do everything and no request
  had a name. Behind Cloudflare Access the guard now verifies the proxy's
  signed token (signature, team, application, expiry) and the request has a
  caller: a person by e-mail, the shared key (the old token: scripts,
  emergencies) or local (`app/identity.py`, `GET /api/me`). Each instance
  keeps a people list (seen at first visit or added by an admin: name,
  admin, blocked), edited in a People window of the dashboard; a blocked
  person is refused even with a valid token. Nothing changes until
  `DEDUST_ACCESS_TEAM` and `DEDUST_ACCESS_AUD` are set. The agreed plan for
  the further steps (activity log, roles, page warning) is in 08. 11 tests.
- Dec 5 — **Inviting from the People window (Phase B step 1b).** Who gets
  through the sign-in page was a list kept by hand in the proxy's dashboard.
  The instance now keeps it: the Access policy admits one rule group, and
  `app/access_list.py` rewrites that group from the people list at every
  change (listed and not blocked, plus `DEDUST_ADMINS`). Add a person in
  the People window and they can sign in; block or remove them and they
  cannot. A failed update leaves the change in place and is shown with Try
  again (`POST /api/people/sync`). Off until `DEDUST_ACCESS_ACCOUNT` and
  `DEDUST_ACCESS_API_TOKEN` are set. 4 tests.
- Dec 5 — People window wording: the state of the sign-in side's allow list
  reads "Synced with the sign-in page" / "Not synced" (button **Sync now**)
  instead of "sent", which the first admin to use it did not understand.
  The button that adds a person reads **+ Add**, not "Invite": nothing is
  mailed to the person, and the message after adding says so.
  Personal sign-in and inviting went live on the Azure instance the same
  day, on a second hostname; the old hostname stays open with the shared
  token until the owner closes it.
- Dec 5 — **Activity log and names in the data (Phase B step 2).** The
  instance now records who did what: the guard hands every finished
  request to `app/activity.py`, which keeps one line per operation (caller,
  project, operation in plain words, outcome) and counts the small steps of
  page work into one line per person and project per stretch. A file per
  month in `DEDUST_ACTIVITY_DIR`; an Activity log window for admins.
  `app/access_policy.py` is the one table of what every route is (role
  class for the coming step 3, what the log keeps, the label); a test fails
  for a route without a row. A status change stamps `status_by` /
  `verified_by` on the page, a record decision by hand stamps `by`. The
  data-check (validator) routes now pass the same folder gate as the rest:
  a remote caller could name any absolute path there before. 7 tests.
- Dec 5 — **Roles (Phase B step 3).** Per project a signed-in person is
  none / view / edit / manage: their own entry in the people file or the
  instance's default role (*view*); admins, the shared key and the local
  caller may do everything. The guard checks every request against the
  route's class in `app/access_policy.py` before the handler runs (project
  from `/api/project/{name}` or the `folder` parameter; `_folder_gate` and
  `_require` for routes that name it only in the body; a project route that
  reaches no check answers with a refusal). Reading from a second project
  needs view there, setting an assignee needs manage, whoever makes a
  project manages it, a rename moves the roles. People window: default role
  and per-person project roles (`PUT /api/people/{email}` `roles`,
  `PUT /api/people-default-role`). `/api/projects` carries the caller's
  role (a closed project is listed with a lock), `/api/me` the caller's
  roles. New `static/js/roles.js` on every page: the reason of any 403 in a
  bar, `data-needs` controls hidden, "View only" on a project page. 8 tests
  (`tests/test_roles.py`), one of which calls every project route as a
  person with no role.
- Dec 5 — **Page warning (Phase B step 4).** The editor sends a heartbeat
  for the page a window has open (`GET /api/page/presence`, every 25 s,
  new `static/js/presence.js`) and shows "⚠ Also open: X" when another
  person or window is on the same page, "📌 Assigned to X" when the page's
  `assignee` is somebody else. Never a block. Who-has-what-open lives in
  the server's memory (dropped after 75 s of silence), not in the page file
  as first planned. A caller who may only view is not listed. 4 tests
  (`tests/test_presence.py`).
- Dec 5 — **Project assignment.** A project is assigned to people on the
  instance's list: `assigned_to` in its config, set by a manager under the
  project's title (`GET` / `PUT /api/project/{name}/assigned`), shown as a
  tag "👤 Name" in the project list that filters like any tag. A newly
  assigned person with less than edit in the project gets edit; a rename
  and a clone keep the assignment. This replaces the page-level
  "📌 Assigned to X" chip of step 4, which is removed together with the
  manage check on `flags.assignee`. 4 tests (`tests/test_assignment.py`).
- Dec 5 — **Steps 2–4 and project assignment deployed** to the Azure
  instance (17:59 UTC, after the person working there had stopped).
- Dec 5 — **The editor is locked for a person who may only view.** Until
  now such a person could type corrections and draw boxes; the server
  refused every save and the work was lost at the next page. Now a label
  that stays says "👁 View only: you cannot change this project", the cell
  inspector, the page status and the review strip take no input, the
  editing buttons (toolbars, inspector, record browser decisions) are
  hidden, Edit mode cannot be entered, and only the keys that move around
  reach the editor. A change that is refused anyway makes the editor show
  the stored page again. The lock is a general part of
  `static/js/roles.js` (`DedustRoles.lock`, `onRefused`) that the editor
  switches on in `js/main.js`. 1 test more in `tests/test_roles.py`.
- Dec 6 — **The editor's view-only lock deployed** to the Azure
  instance (10:19 UTC; nobody had worked there for an hour, GPU server
  off). People with an open editor tab reload once to get it.
- Dec 6 — **Record resolution: every listing and every spelling of an
  entity counts** (plan 13 §4c). Facts: a candidate's seat, founding year,
  county and legal form are those of its slice nearest in time to the
  source being resolved, and seat / founding year agree when any listing
  agrees (`slices_by_relevance`, `entity_facts(entity, as_of)`,
  `fact_agrees` in `app/record_resolve.py`; the browser's column is
  "nearest listing" and says "seat as in 1877"); the result no longer
  depends on the order the source years were processed in. Names:
  `_authority_match_names` in `app/server.py` scores every name and alias
  of every entity with the whole-name score, exactly, through a token map
  with an upper bound; `_record_candidates` joins it with the rough
  search. Decision: `decide3` holds a record back when the candidate
  ranked first has too different a name but another has a close one; the
  batch reads 8 candidates per record. 3 tests more in
  `tests/test_record_resolve.py`.
- Dec 7 — **People: one window per person for what they may do** (plan 08
  Phase B step 3, screen). The People window now only lists people
  (add, remove, default role, one line on each person's rights); a click
  on a person opens their own window with the admin and blocked ticks
  and the project list: tick projects (select / deselect all), then
  view / edit / manage / no access sets all ticked ones in one call.
  The log line for a role change is one short text. 2 tests more in
  `tests/test_roles.py`.
- Dec 7 — **GPU server history names who pressed Start / Stop.** A start,
  stop or keep-trying request is stored with the caller's id
  (`app/vm_events.py`, `by`); the history box in the Models view shows
  "by <name>" to everyone who can open it (the name, not the address;
  "shared key" for the shared key; nothing on a local instance). Requests
  made before this change have no name. 1 test more in
  `tests/test_models_view.py`.
- Dec 7 — **Judge open records: the listing step no longer times out.**
  It looked up a crop location for every candidate of every open record
  (about 0.2 s each; 676 open records took about 140 s, and the sign-in
  proxy cuts a call at 100 s: "HTTP 524"). The judge never used those
  locations (stage 2 fetches its own crops), so it no longer asks for
  them: about 14 s for the same list.
- Dec 7 — **Judge open records: live progress.** One record per call,
  so each answer shows as it arrives. The Messages box counts the
  seconds of the listing step, then shows "Judging k of n", the running
  time, the time left and the record being asked (with how long ago),
  and logs one line per record: suggestion, entity, confidence, stage
  and model, seconds. The Run button stops the run after the current
  record; three failed calls in a row end it. (`static/js/records.js`.)
- Dec 7 — **Judge: a busy decision model is asked again.** A 429, a 5xx
  or no answer in time is retried, four tries in all with waits of 2, 5
  and 10 s (the service's own Retry-After when it names one), within
  75 s for one record; the error then names the tries. Any other refusal
  is final at once. (The vision call already retried twice through its
  client library.) `app/record_judge.py`, 1 test more.
- Dec 7 — **Entities tab: the list first, counts on a click.** The tab
  counted the records of every project linked to every authority before
  it showed anything (it reads every page; two large projects alone took
  26 s on the live instance, more with cold files). Now
  `GET /api/entities/groups` lists the authority files and their linked
  projects without reading a page (project settings read once, not once
  per file), and `?authority=<file>` counts one authority's projects when
  the user opens it. Test updated in `tests/test_entities.py`.
- **Dec 7 — Build list: three entity-linkage items** (docs only): `07_improvement_roadmap.md` P9 items 7–9, none built: link two existing entities from the entity browser (second predecessor of a merger, absorption); a continuation mark stays undoable under "unresolved only"; a second schema extends the record's one JSON instead of replacing it, and a field named by two schemas stops the run before it starts.
- Dec 7 — **Accept suggestions: in portions, with live progress.** One call for a whole volume ran for five minutes on the live server: the proxy cut it at 100 s (the screen showed nothing, the server finished anyway), and every page that reads the authority file waited until it ended. `runAcceptSuggestions` (`records.js`) now takes the list from the dry run and sends it back five records per call (dismissals 25): a clock, the portion being written, same / new / successor counts, time left, a log line per record (`_recAcceptLine`), Run is ■ Stop, three failed calls in a row end the run. `POST …/records/accept-suggestions` answers per record with the name, the confidence, the suggested entity and the entity written; one record's fault no longer loses the others' answers. Tests in `tests/test_record_judge.py`.
- Dec 8 — **One JSON per record, extended schema by schema** (07 P9 item 9). A record or box keeps ONE `structured` object; a run with another schema adds its fields and leaves the rest (before: the second schema replaced the first, and with it the identity the resolver reads). New `app/structured.py` (`fold`, `clashes`, `apply_edit`, `parts_of`); all four writers use it (single-box call, cell batch apply, record run, record batch apply), the live ones through `_fold_structured` under the merge lock. Per schema a note of its fields, model and date (`parts`); hand edits marked per field (`edited_fields`) and kept when the field's schema runs again. "replace existing" (was "overwrite existing"): off = records that have the schema are left out, on = the schema's own fields are replaced. A field that is already there from another schema: the run does not start (dry run `blocked`, 409 before the first model call), a mid-run case stops it, Apply of an overnight job applies nothing; `on_clash: "skip"` leaves such records out and names them (for the job over an authority, item 10). `PUT /api/schemas` returns the fields another schema also names; the editor checks each part against its own schema and shows who wrote what; the record browser's chip names every schema. Old objects are read as one part of their schema and rewritten on the next write. Tests: `tests/test_structured.py` (new), `tests/test_record_extract.py` (+7).
- Dec 8 — **Record job over an authority** (07 P9 item 10). New page `app/static/authority_job.html` (🧩 Record job ↗ in the Entities tab and the entity browser): one schema, one model, live or overnight, over the records of every project linked to an authority. Dry run with counts per project; live run project after project with progress, time left, a line per record and Stop; overnight parts under one tag, listed as one job (`GET /api/entities/extract-jobs`) with one "Apply all completed". Made to be run again as gaps are filled: records that have the schema, hold one of its fields from another schema, or wait in an unapplied overnight job are counted and left out. Server: `ExtractRecordsRequest` gains `resolved_only`, `schema_from` (the schema travels with the job; a different schema of the same name is refused), `authority_job`; records waiting in an overnight job of the same schema are no longer sent twice (per-project runs too). Tests: `tests/test_authority_job.py` (new).
- Dec 9 — **Express mode for open records.** Deciding the records the automatic run left open took too long in the record browser: every decision reloaded the whole list and each candidate lookup read the project's pages again. New full-screen window (`app/static/js/records_express.js`, red ⚡ Express mode button in the record browser): the record's first crop on the left with new / pass / undo last, the first crops of the top five candidates on the right with same / successor shown on hover. The next record appears at once; writes are sent one after the other in the background; candidates are fetched ahead with the new `GET …/records/candidates-many` (one read of the pages per few records); the browser reloads once on Exit. Passed records stay open and are remembered per project in the browser. New `POST …/records/undo-decision` (`record_resolve.undo_one`): a real undo of one decision (mark, slice and added name, minted entity, succession edge; ids not reused; refused when something rests on the minted entity). Tests in `tests/test_record_resolve.py` (+5).
- Dec 9 — Prompt box wording (`index.html` Records: extract, `authority_job.html`): the placeholder said the text is added to the built-in prompt; it is used INSTEAD of it (`record_extract.build_messages`), so the box now says the prompt must be complete.
- Dec 9 — **Express mode: the suggested entity was missing from the candidates.** A list of five was ranked from the 24 names a rough search finds first; an entity that ranks third once its facts are counted (seat, founding year) could be outside those 24 (compass_1897 record 91: 3 of 61 suggested entities were not in the top five). `…/records/candidates-many` now ranks 30 and cuts to the number asked for, and always lists the entity of the record's `authority_suggestion` first (`suggested: true`), looked up by id when it is not even among the 30. The candidates panel of the record browser and the automatic run are unchanged (same narrow pool).
- Dec 10 — **Express mode: a successor of several entities.** A record can follow two or more firms (a merger); one click on successor stored the pair and moved on, so only one origin could be given. Now → successor marks the candidate as an origin firm (a second click unmarks it) and the record stays; while any is marked, red text beside undo last says "finish marking all origin firms then click pass", pass ▶ stores the record as one new entity with a `successor` edge from each marked entity, and new / same / undo last wait. `POST …/records/resolve` takes `entity_ids` (successor only; every id checked before anything is written); the head mark keeps all edges under `edges` (`edge` stays the first); `record_resolve.undo_one` and `…/records/undo-decision` take all of them back as one decision. The record browser's decision tooltip names every origin. Tests: 2 new in `tests/test_record_resolve.py`.
- Dec 10 — **Record job over projects picked freely.** A record job could only be started from an authority, so names could not be extracted from a volume before its records were linked. The job screen (`authority_job.html`) now has a project picker: every project with a record label (`GET /api/records/job-projects`), grouped by authority with a tick per project and per group, a filter box, and a group for projects without an authority; projects the caller may not manage are greyed. New way in: 🧩 Record job ↗ in a slim row at the top of the dashboard's project list (the header itself is full); the link on an authority opens the same page with that authority's projects ticked and "linked records only" on (as before). The schema list shows the schemas of all listed projects and how many of the ticked ones hold each. `GET /api/entities/extract-jobs` takes `authority` as optional (without it: every tagged overnight job). Roadmap: P9 item 12 built; item 11 added (accepting model suggestions costs about 1.5 s per record: the authority file is rewritten and its index rebuilt for each). Tests: 2 new in `tests/test_authority_job.py`.
- Dec 11 — **Express mode: shared surnames on hover.** Comparing a record with its candidates by eye mostly means looking for the same people. With the mouse over a candidate, the left pane now lists, under the record's crop, the surnames the record shares with that candidate: per surname, the full names and roles on both sides; otherwise "no shared surname" with the counts, or which side has no names extracted. New `app/record_people.py` (`people_of`: any list of people in a record's JSON, by key convention and not by schema name; `shared_surnames`: accents and case folded, parts of a hyphenated surname too, spelling variants not merged). `GET …/records/candidates-many` returns `n_people` per record and `n_people` + `shared_surnames` per candidate, read from the listing the candidate's crop shows. It is a reading aid only: scores and automatic decisions are unchanged. Tests: 2 new in `tests/test_record_resolve.py`.
- Dec 11 — **Candidate lookup: a candidate's volume is no longer read once per candidate.** Listing candidates took about 2 s per record on the live volumes (10 s for the five records express mode fetches ahead). Cause: for each candidate `_project_heads` read and parsed every page of the candidate's project, and only then asked `entities.record_heads`, which already remembered the answer. `record_heads` now takes the pages as a function and calls it only when the annotations folder changed (its signature is taken before the read) or the record settings did (`key`). Measured on the server in a throwaway process: five records 7–12 s → 1.2 s (3.2 s on the first call after a volume changed), same candidates and crops. The entity browser's group counts and listings use the same function. Test: 1 new in `tests/test_record_resolve.py`.
- Dec 11 — **Express mode: the suggested entity is listed even when it already holds another record of the volume.** An entity that already carries a slice from the source being resolved is never a candidate (a directory lists a firm once), and that rule also dropped the entity a model had named for the record: the left side said "the model suggests: successor F…" and the right side did not show it. `merge_candidates` takes `keep` (ids exempt from the rule; `candidates-many` passes the suggested id) and every candidate carries `in_source_gid`, the other record of this source it already holds; the express window shows "already in this volume: record N" on it. The rule itself is unchanged for everything else, the keyword search included. Also: an entity looked up by its id keeps its score of 100 instead of being re-scored as a name (it could fall out of a short list). Test: 1 new in `tests/test_record_resolve.py`.
- Dec 15 — **Express mode: a record with no name asks for one.** "New" on a record with nothing to make an entity from (no name_hu, name_de, other name or text) used to move on, fail in the background with a short toast, and leave the record open. Now `candidates-many` says per record whether it is `mintable`; when it is not, new (and the pass that finishes a successor) opens a box over the candidates to type the name (Enter stores, Esc cancels; if the lookup is still on its way the click waits for it). `POST …/records/resolve` takes `typed_name` (new and successor only): `_record_add_name` appends `{"name", "lang": null}` to the record's `other_names` as a hand edit (`structured.apply_edit`; a record with no structured object gets one, owned by the project schema that declares `other_names`), then the decision is stored from it. Undo removes the entity and keeps the typed name in the record. The record browser's own "new" is unchanged. Test: 1 new in `tests/test_record_resolve.py`.
- Dec 15 — **A project that resolves against an authority must have a source year.** A project could be tied to an authority with no year (it then showed as a "?" column in the entity view), and a write run without a year was allowed after a "Continue anyway?" bar, giving slices with no year. Now `PATCH …/config` refuses `record_authority` without `source_year` and refuses clearing the year while an authority is set; `_require_source_year` refuses `POST …/records/resolve` (same, new, successor), the real `POST …/resolve-records` run and the real `POST …/records/accept-suggestions` for a project with no year (a config from before this rule). Candidates, dry runs and `clear` are untouched. UI: in the batch window the year box comes before the authority list, picking an authority with no year puts the cursor in the year box with a message, a refused setting snaps back to what is stored, the "Continue anyway?" bar is gone, express mode does not open without a year. No slice in any authority lacked a year when this was built. Test: 1 new in `tests/test_record_resolve.py`.
- Dec 23 — **Record job page: the job list shows every job with all its parts.** Opened from an authority (`?authority=`), the page listed only the parts in projects linked to that authority, so a job run over projects with no authority (allowed since the free project picker) looked as if it had never been submitted, although its parts were saved and the dry run counted their records as waiting. Now the page asks `GET /api/entities/extract-jobs` without `authority` and lists every tagged job; the endpoint with `authority` returns the jobs that have at least one part in a project linked to it, each with ALL its parts. Nothing stored changes. Test: `tests/test_authority_job.py` (the authority's list holds the part of a project with no authority; a job with no part there is only in the full list; the page no longer sends `authority`).
- Dec 23 — **Record job page: jobs started inside a project are listed until they are applied.** A dry run counts the records of any unapplied overnight job of the same schema as "waiting", also when the job was started in a project's batch window, but the page listed only its own (tagged) jobs: the waiting records could be neither seen nor sent again from there. `GET /api/entities/extract-jobs` now also returns `project_jobs`: the record jobs with no tag whose status is not applied, failed, cancelled or expired (with `authority`: of the projects linked to it); the provider is asked only on `refresh`, and only for projects that hold a listed job. The page shows them under "Started inside a project" for the ticked projects (schema, records, state), a completed one with its own ⬇ Apply (the ordinary `/api/llm_batch/apply`); jobs of unticked projects are counted in one line. "Apply all completed" still covers the page's own jobs only. Test: 1 new in `tests/test_authority_job.py`.
