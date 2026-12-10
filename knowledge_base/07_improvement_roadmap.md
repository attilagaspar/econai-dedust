# Improvement roadmap

Goal metric: **human minutes per 1,000 verified data cells**, and **days from raw PDF to analysis-ready dataset**. Plans are ordered by expected return on that metric. Each is scoped to be buildable incrementally inside the current architecture (no rewrite required unless stated).

---

## STATUS: P1 + P3 built 2026-07-07

Review queue and page-status scoreboard shipped together. Editor: **⚡ Review** button → setup modal (signals: OCR≠LLM disagreement, numeric column outliers, unverified; page/column scope; skip-verified) → `POST /api/review/queue` returns a severity-ranked flat list of suspect units → a docked **review strip** walks them (Enter=accept best guess into Human, type to correct, ↓ skip, U undo, Esc quit; canvas navigates + highlights each item; row-band crop snippet). Page status in `flags.status` (predicted/corrected/verified/problem) via the status dropdown in the nav bar and the **V** hotkey (verify + jump to next unverified). Dashboard shows a per-project **Review progress** bar from `GET /api/project/status`. Structural-blank cells are excluded from the queue. Signals are JSON-only (no API). Known gaps: rule-violation and unresolved-authority signals not yet wired in; multi-line whole cells (no row_struct) flatten awkwardly in the single-line strip input (skip them). Tests in test_review.py.

---

## P1. Review Queue — triage-driven human attention *(highest leverage)*

**Problem** (critique A1, B3, B5): humans spend most time finding suspect cells, not fixing them.

**Plan**
1. Server endpoint `GET /api/review/queue?folder=&filters…` that scores every cell/internal row across pages and returns a ranked worklist. Suspicion signals (all already in the data or cheap to add):
   - layer disagreement (OCR vs LLM vs PDF normalized mismatch),
   - rule violations (already computed),
   - authority score < floor or unresolved in a resolved column,
   - empty Human on a page marked "needs verification",
   - numeric outliers within a column (z-score on parsed values).
2. Editor "Review mode 2.0": a queue panel; **Enter = accept best guess into Human, Esc/↓ = skip, typing = correct**; auto-advances and auto-navigates pages; shows the cell crop + neighbors for context. Target: 1–2 seconds per confirmed cell.
3. Queue filters: by signal type, column, page range — so a session can be "verify all name-column cells with authority score < 85".
4. Log accept/fix/skip events (per session) → this becomes the QA + progress data for P3/P4.

**Effort**: ~2–4 sessions. **Payoff**: order-of-magnitude on verification throughput.

## P2. Dataset spec + tidy export — define the *product*, not the layout

**Problem** (A3): export mimics the page; analysis needs a tidy table; the export dialog's option jungle keeps growing.

**Plan**
1. Per-project `dataset.json` spec: for each (table, column) → variable name, type (int/str/entity), authority, unit; row-identity column(s); propagate-labels; page range.
2. One-click **Build dataset**: emits long-format CSV/Parquet — one row per (source_page, table, row_entity_id, variable) with `value`, `layer` (which layer supplied it), `authority_id/score`, `clip_id` — plus a wide pivot for convenience and an auto-generated codebook (variable ↔ column header crop image!).
3. Excel export stays for eyeballing; the tidy build becomes the deliverable Stata reads. Column-mapping UI can be seeded from header-row OCR via one LLM call ("map these headers to variables").
4. Re-running the build is idempotent → the dataset becomes reproducible from annotations at any time (version the spec in git).

**Effort**: ~3–5 sessions. **Payoff**: removes the whole Excel→Stata re-parsing stage; makes exports self-documenting.

## P3. Page status & progress board

**Problem** (A2): no per-page state, no project progress, no RA coordination.

**Plan**
1. Page flag `status`: `predicted → corrected → verified` (+ `problem` with a note), set manually (hotkey) or automatically (all queue items on the page cleared → verified).
2. Dashboard per project: progress bars by status, per-batch; click → jump to next unfinished page. Editor hotkey "next page needing work".
3. Optional `assignee` flag for RA division of labor (works even over Dropbox since it's per-page).
4. Export refuses (or warns) when unverified pages are included — an explicit quality gate.

**Effort**: ~1–2 sessions. Do together with P1 (shared signals).

## P4. Measured quality — sampled audit + agreement stats

**Problem** (A2, D3): no residual-error estimate; referees will ask.

**Plan**
1. "Audit sample" mode: random sample of already-verified cells re-presented blind (crop only, no layers); compare to stored Human → estimated error rate with CI, per column/project.
2. Layer-agreement dashboard: % cells where OCR==LLM, where Human overrode LLM, per column — identifies columns where automation is trustworthy enough to skip review entirely (huge time saver: *stop reviewing what's already accurate*).
3. Store per-cell provenance of who verified (RA initials from a local setting) for D3-style double-entry on designated critical columns.

**Effort**: ~2 sessions, mostly reuses P1 UI.

## P5. Faster automation: batch/parallel LLM + whole-page vision benchmark

**Problem** (A6): serial, uncached, full-price LLM usage; multi-stage pipeline never benchmarked against one-shot vision extraction.

**Plan**
1. ~~Concurrency + response cache~~ — **DONE 2026-07-06**: ⚙ Batch LLM runs N requests in flight ("Parallel requests" knob, default 6); identical requests answered from a local sqlite cache (`.llm_cache.sqlite`); LLM endpoints use per-shape merge writes so same-page parallelism is safe.
2. ~~Batch API overnight lane~~ — **DONE 2026-07-06**: op "🌙 LLM — overnight batch (half price)" in the ⚙ modal: server packages requests (incl. line-by-line row slicing) into a JSONL, submits via OpenAI/Azure Batch API, tracks jobs per project (`intermediate/llm_batch_jobs.json`), Apply writes results like the live path, Cancel supported. Azure needs a Global Batch deployment of the model.
3. Benchmark harness: for N gold pages, compare (a) current pipeline, (b) vision model whole-page → structured JSON (Type B) or → per-cell values keyed by lattice coordinates (Type A), on accuracy and cost. If (b) is close, use it to *pre-fill* layers and let P1's queue absorb the errors. **(Remaining.)**
4. Promote the "magic wand" from experimental using the benchmark results — possibly replacing GPU layout training for new projects with few pages (where annotating 30 pages + training costs more than vision-LLM inference on 300). **(Remaining.)**

**Effort**: 1 session for concurrency+cache; 2–3 for benchmark. **Payoff**: cost ↓, wall-clock ↓, and possibly deleting a whole pipeline stage for small projects.

## P6. Authority: unresolved worklist + alias learning

**Problem** (D1): silent skips; same fix repeated; authority files never learn.

**Plan** (items 1–3 **DONE 2026-07-05** — see 05_subsystems.md for the endpoints/UI)
1. ~~"Unresolved" report~~: worklist modal in the ⚙ Batch resolve panel — distinct unresolved strings by frequency with crops + candidates; Apply resolves all occurrences.
2. ~~Alias promotion~~: alias-suggestions modal → `econai_confirmed` aliases appended to the git-tracked authority file.
3. ~~LLM disambiguation + canvas tint~~: 🤖 per-string LLM pick (crop + candidates); green/amber corner dots on resolved/partially-resolved cells.
4. Build the **1933/1935 place slice** (`helysegnevtar_1933` project feeds it) and the **HS-heading authority** for product codes — both unblock the actual research datasets. **(Remaining — mostly data work.)**

## P7. Engineering hardening (enables everything above)

**Problem** (C1–C4, B4): monoliths, no tests, stale cache, unsafe writes, secrets/clutter.

**Plan — deliberately minimal, no rewrite:**
1. **Cache-busting now**: serve `index.html` with `Cache-Control: no-cache` and/or hashed static URLs; delete the build-marker ritual. (30 minutes; has burned hours.)
2. **Atomic saves**: write temp file + `os.replace`, add a server-side per-file lock; removes the Dropbox corruption window and second-tab races.
3. **Committed test suite**: pytest over the export/matcher/rows-whitelist logic using fixture pages (they already exist ad hoc); a smoke test booting the app. Run pre-commit.
4. Split `index.html` into `index.html` + a handful of JS modules (editor core, panel, batch, authority, structured) — mechanical, no framework; do it *before* P1 adds more code.
5. Housekeeping: `.gitignore` for `server*.log`, `*.pth`, stray images; move secrets to a git-ignored `secrets.json` or env vars; pin `requirements.txt`.

**Effort**: ~2–3 sessions spread out; items 1, 2, 5 immediately.

## P8. UX polish backlog — **DONE 2026-07-06** (except panel-group pinning)

- ~~Ctrl+K command palette~~: searchable list of every visible button; `?` opens a shortcut cheatsheet; `H` focuses the Human field (flat textarea or first rows-table cell).
- ~~Batch presets~~: 💾 recipes in the ⚙ modal (all settings incl. label checkboxes, per project, localStorage).
- ~~Batch dry-run + undo~~: 👁 Preview counts affected cells without writing; every writing batch first snapshots the selected pages to a zip (`intermediate/batch_undo.zip`, one generation); ↩ Undo last batch restores them.
- ~~Agreement borders~~: amber border when OCR and LLM disagree and no human has looked (legend updated); presence colors otherwise unchanged.
- Remaining (minor): pin frequently-used panel groups to the top.

---

## P9. Minor build list (small items, grab one on a build day)

**HIGH PRIORITY (added 2026-09-10):**

0. ~~**Multi-lattice-per-page option in batch lattice correction.**~~ ✅ Built
   2026-09-10: `_latticeSegmentStacked` + `_latticeDetectMulti` in
   `lattice.js`, checkbox `batch-multi-lattice` in the shared
   `batch-ol-opts` panel (covers both batch modes), persisted in
   localStorage. Stacked tables only; splits at coverage gaps ≥
   max(3×median cell height, 60px) or at a non-selected annotation
   lying mostly inside a gap and x-overlapping the tables.
   Original spec: Both batch
   modes (`overlaps_lattice` and `overlaps_lattice_snap_trim` in `batch.js`)
   run `_latticeDetect(selectedLabels)` over ALL selected annotation types on
   the page — so when a page holds two (or more) tables, e.g. text_cell +
   numerical_cell + cell header from both, they are merged into one monster
   lattice. In reality separate tables are almost always divided by something:
   an annotation of a *different* (non-selected) type, or a significant band
   of empty space. Add a checkbox to each batch lattice-correction mode which,
   when checked, pre-segments the selected shapes into groups by those
   dividers — a non-selected annotation type lying between them, or a large
   gap — and runs lattice detection per group, producing two or more separate
   lattices. Implementation hook: `_latticeDetect` in `lattice.js` already
   accepts `opts.subset` + `opts.table` and shapes carry a `table` id, so the
   segmentation pass just needs to partition shapes and call it once per
   partition with distinct table ids.

*Training-loop items added 2026-09-08 from the compass_1874 fine-tuning session:*

1. ~~**Include empty pages in training data (checkbox + flag).**~~ ✅ Built
   2026-10-01 as part of P10.2: a VERIFIED page with zero shapes trains as a
   negative (dashboard checkbox, `FILTER_EMPTY_ANNOTATIONS False` baked into
   the script when negatives are present); predicted empties stay out; skip
   never trains. Original spec: Today empties are
   dropped twice: `cocosplit --having-annotations` in BOTH generated train
   scripts (Train and finetune-from), and Detectron2's
   `DATALOADER.FILTER_EMPTY_ANNOTATIONS` default (True). The naive fix is
   removing both, but that would turn every *not-yet-annotated* page into a
   poison negative ("this page contains nothing"). Safe design: empty pages
   enter the COCO export only when explicitly marked — either
   `flags.status == "verified"` with zero shapes, or a dedicated
   `empty_verified` flag — plus a dashboard checkbox to enable inclusion.
   "An empty page is an annotation, not an absence."
   *Update 2026-09-11: the inference half is covered by the EXISTING `skip`
   status — apply-predictions never populates skip pages (now
   regression-tested; UI relabeled "no annotations" so it's discoverable).
   Note for the training-export build: skip conflates "deliberately
   unannotated" with genuine clutter, and a skipped TABLE page must not
   train as a negative — so the verified-empty negative marker introduced
   here must be distinct from `skip`.*
2. ~~**Self-fine-tune: allow source == target in finetune-from.**~~ ✅ Built
   2026-10-01: weights copied aside as `bootstrap_weights.pth` before the
   checkpoint cleanup; checkpoint rm narrowed to `model_*.pth`; dashboard
   guard became a confirm. Original spec: The dashboard
   guard (`Source and target project must be different`) exists because the
   training script wipes `outputs/<target>/*.pth` before training — with
   source == target it would delete the weights it is about to warm-start
   from. Fix: copy the source weights aside (e.g. `bootstrap_weights.pth`)
   before the checkpoint cleanup, point `MODEL.WEIGHTS` at the copy, then
   lift the JS guard. Until then the workaround is a full Train.
3. **Training export honors page status (contamination guard).** The COCO
   export takes every shape on every page — uncorrected predictions train as
   ground truth, indistinguishable from human work. P3 status flags already
   exist (`predicted / corrected / verified`): filter the training export to
   corrected+verified pages (with an override checkbox), and the
   active-learning loop can no longer poison itself when an unreviewed batch
   sits in the project at train time. Composes with item 1: a *verified*
   empty page is a negative example; a *predicted* empty page is nothing.
   *→ promoted to P10.2 (2026-09-11).*
4. **Persistent train/test split.** `cocosplit` re-rolls the 80/20 split every
   run, so eval metrics are not comparable across training cycles. Seed it
   per project (or store `test.json` once and reuse) so the loop's progress
   is measurable run over run. *→ promoted to P10.1 (2026-09-11).*
5. *(carried from P8)* Pin frequently-used panel groups to the top.
6. ~~**Trash page in the dashboard (added 2026-09-12).**~~ ✅ Built 2026-10-01:
   `app/trash.py` + `/api/trash` list/restore/purge endpoints (restore refuses
   live-stem/live-name collisions), 🗑 button + modal in the dashboard
   sidebar; tests in test_trash.py. Original spec: One view over both
   trash locations — whole projects in `projects/_trash`, per-project pages
   in `<project>/_trash_pages` — showing stem/file count/size/mtime, with
   Restore (move back; REFUSE if a live page with the same stem exists —
   never clobber live work) and Delete-forever (confirm states the bytes
   freed; per item + "empty this project's trash"). Kills the last reason
   to SSH for file management (root-owned container files made `rm` painful).
   Endpoints: list / restore / purge + collision-rule tests.

*Entity-linkage items added 2026-12-07 (from resolving a third source year;
none built):*

7. **Link two existing entities from the entity browser.** A typed line
   (rename / merger / split / successor, with a year) can today be written
   only from a record: *→ successor* in the record browser mints a new
   entity and draws one line from the chosen candidate. Two cases have no
   button: the second predecessor of a merger (A + B become C: only A → C
   is written), and an absorption (A goes into B, B keeps its name: B's
   record is *same*, and no record belongs to A that year). The endpoint
   exists (`POST /api/authority/edge`); missing is a "link to another
   entity" control next to *⊕ merge* (pick the other entity, the type, the
   year), and a way to remove a line. *⊕ merge* (`duplicate_of`) is not a
   substitute: it says the two ids are one entity.
8. **Record browser: a continuation mark stays undoable under "unresolved
   only".** Marking an open record's box as ⛓ continuation joins it to the
   record above; when that record is resolved, the filter hides it, and the
   only button that undoes the mark goes out of sight with it. Keep the
   record that just received a box visible until the list is reloaded,
   whatever the filter says (or put an Undo in the toast).
9. **A second schema extends the record's JSON instead of replacing it.**
   **BUILT 2026-12-08** (`app/structured.py`; 00 §8, 03, 05). Two changes
   to the design below, the user's, 2026-12-08: (1) the same schema again
   replaces what it wrote only when "replace existing" is ticked; without
   the tick such records are left out, so a second run fills the gaps
   without asking again; (2) in a job over a whole authority (item 10) a
   record that already holds the field is not a reason to stop: it is
   named and left out, and the job moves on (`on_clash: "skip"`, in the
   API since this build; the per-project run keeps "stop"). Not built: a
   control that removes one schema's part from a record.
   The head fragment
   holds one `structured` object. Extracting with a second schema replaces
   the first (same schema + overwrite off is skipped; a different schema is
   never skipped). Two faults of today's behaviour: (a) the resolver and
   the judge read the record's identity from that one object
   (`identity_of(head.structured)`), so a content schema run over records
   that are still open takes their identity away unless the new schema
   carries the same name fields; (b) a hand-edited `data`
   survives the re-run but is then labelled with the new schema's name.
   Design (the user's, 2026-12-07): the record keeps ONE JSON; a query
   with another schema is folded into it. Each schema owns the fields it
   names: a run writes only those, every other field stays. Inside the
   object a small note per schema says which fields it produced, with
   which model and when (so "skip records that already have this schema"
   and a re-run of one schema keep working, and the model's raw answer is
   kept per schema). The hand-edited mark moves from the whole object to
   the field. The editor checks each part against its own schema. Two
   schemas naming the same field is an error, never a silent merge (the
   user's decision, 2026-12-07): the run checks this before the first
   model call and does not start, naming the field and the schema that
   already owns it; a record met mid-run with such a field stops the run.
   Saving a schema warns when it reuses a field of another schema of the
   project. Re-running the SAME schema is not a clash: it replaces its own
   fields, hand-edited ones excepted.
10. **Record jobs over an authority: every linked project in one run**
   **BUILT 2026-12-08** (`authority_job.html`; 00 §8, 05). How the points
   below were settled: (a) the schema is picked from a linked project and
   copied to the others when the run writes; a project with a different
   schema of that name is left out and named; (b) the per-project routes
   check the rights, a refused project is named in the table; (c) the dry
   run counts per project; (d) overnight parts are ordinary project jobs
   with a common tag, listed as one job with one Apply; a failed part
   applied nothing, so running the job again sends that project anew;
   (e) item 9. Not built: the entity × source-year export; a cache of the
   pages between the calls of a long live run.
   (the user's idea, 2026-12-07; item 9 is built since
   2026-12-08). The user's rule for it (2026-12-08): the job is run again
   and again as gaps are filled, so a record that already has the schema
   (or already holds one of its fields) is noted and left out, never a
   reason to stop the whole job; "replace existing" is the only way to ask
   such a record again. Record
   extraction with a schema exists per project (🧩 Records: extract with a
   schema, live or 🌙 overnight). When the question is about the entities
   rather than about one source ("the officers of every firm in every
   year"), running it project by project is repeated hand work. From an
   authority in the Entities tab: pick ONE schema, one model, live or
   overnight, "resolved records only" on by default; the job runs the
   existing extraction over every project linked to that authority, as one
   job with one part per project, one progress view, one Apply. Answers
   are written where they are today, on each record's head fragment in its
   own project, so nothing new is stored at the authority. Points to
   settle when building: (a) schemas live per project today
   (`<project>/schemas/`): the job takes one schema text for all parts and
   leaves a copy in each project, so the editor can check the fields
   there; (b) rights: a job needs *manage* in every project it touches;
   projects where the caller lacks it are named and left out, never
   silently; (c) a dry run first, with the number of records and calls per
   project; (d) the overnight job list is per project today: an authority
   job needs one entry that knows its parts, and a part that failed can be
   submitted again alone; (e) without item 9 a second schema would replace
   every record's identity JSON across all years, so item 9 is a hard
   prerequisite. The natural follow-up is the entity × source-year export
   (13 §4 step E6), which turns the result into one panel.

11. **Accepting model suggestions is slow: about 1.5 s per record**
   (added 2026-12-10, measured on a 954-record run: 5 records per 7 s,
   20+ minutes). No model is called; the time is file handling. Each
   accepted suggestion goes through `_apply_resolution` on its own: the
   whole authority file (8.6 MB) is read, changed and written back
   (~0.6 s), and the next record rebuilds the search index because the
   file changed (~1.2 s, `_load_authority`). The automatic run avoids
   both with an authority session (file and index in memory, new entities
   added to the index, written every 60 s). Build: `…/records/accept-suggestions`
   opens a session for the length of one call, and the screen sends larger
   portions (`_REC_ACCEPT_PORTION` is 5 today because each record was
   slow). Expected: about a minute for a thousand records. Express mode
   and single decisions in the record browser pay the same per-record
   price, one at a time, which is why they need the background write
   queue; a session cannot span separate clicks, so for those the fix is
   an index that takes one changed entity instead of a rebuild.

12. **Record jobs over projects picked freely** **BUILT 2026-12-10**
   (`authority_job.html`; 00 §8). Item 10 could only start from an
   authority, so a volume could not get its names extracted before its
   records were linked, which is exactly when a person comparing
   candidates by eye needs them. The job screen now lists every project
   with a record label, grouped by authority, with ticks; the dashboard's
   Projects tab has the way in. Nothing new on the extraction side: the
   per-project calls of item 10, over the ticked projects.

---

## P10. Learning diagnostics (added 2026-09-11) — **BUILT 2026-10-01 (items 1–6 + 8; 7 partial)**

*Build notes (2026-10-01): items 1–4 shipped as designed (modules
`app/training_meta.py` + `app/eval_diff.py`, endpoints `/test-set`,
`/training-log`, `/test-eval`, `/corrections-log`, dashboard "Model Quality"
card; tests in test_training_meta.py). Item 5 = `train_fraction` field with
hash-ranked NESTED subsets. Item 6 logs predicted→corrected diffs against the
stored prediction file on every status change. Item 7: the numeric half
exists (per-label + worst-first per-page tables in the test-eval result);
the in-editor visual overlay diff remains. Item 8 needs no new code — run
infer-from with the chosen model into the target project, Pull predictions,
then "Score predictions on test set" against the target's frozen set.*

*Background and the reasoning in plain language:
[11_learning_diagnostics.md](11_learning_diagnostics.md). Motivation: several
sources with tens of thousands of pages are coming; the "does more annotation
still help?" question must be a measurement, not a feeling. Items 1–2 absorb
P9 items 4 and 3 — they are the prerequisites for everything below.*

1. **Frozen test set (absorbs P9.4).** Per project: a hand-picked (or
   stratified-random) list of verified pages stored as
   `intermediate/test_stems.json`; the training export always EXCLUDES them
   from training data and always evaluates on exactly them. Dashboard UI:
   create/inspect the set ("freeze N verified pages"), warn when a frozen
   page's annotations change afterwards. Without this, no two training runs
   are comparable.
2. **Status-filtered training export (absorbs P9.3).** Only corrected +
   verified pages enter the training COCO (override checkbox). Also the
   verified-empty negative marker from P9.1 — distinct from `skip`, which
   must never train as a negative. This removes the most likely artificial
   ceiling (the model training on its own uncorrected output).
3. **Training ledger.** Every Train / finetune-from appends one row to a
   project-level `training_log.json`: timestamp, mode, training-page counts
   by status, config essentials (iterations, base weights), and — once item 4
   exists — the evaluation scores. Dashboard table, newest first. Turns every
   training into a data point instead of an anecdote.
4. **Auto-evaluation after training (corrections-per-page).** After training,
   run inference on the frozen test set and score it TWO ways: standard AP,
   and the human-cost metric — match predicted boxes to verified boxes (same
   label + IoU threshold), then count ADDED (missed by model), DELETED
   (invented), MOVED (matched but edges off beyond tolerance), per page and
   per label. Store in the ledger row. The added/deleted/moved split is the
   error-audit input (see the explainer's residue table).
5. **Learning-curve run.** A "train on subset" option (fraction + fixed seed,
   nested so 50% ⊂ 100%) so 2–3 runs produce the score-vs-quantity curve from
   ledger rows alone; the dashboard renders the curve when a project has
   ledger entries at multiple training sizes. GPU is exclusive-use, so this
   stays a deliberate sequence of runs, not a parallel batch.
6. **Correction telemetry (the real curve, for free).** When a page
   transitions predicted → corrected, snapshot-diff its shapes (the batch-undo
   zip machinery already snapshots pages) and log actual human
   corrections-per-page over time. This measures the true objective
   continuously on real work, without dedicating GPU time — the learning
   curve's cheap everyday complement.
7. **Error audit view.** Per-page visual diff of predicted vs corrected/
   verified (added = green, deleted = red, moved = amber) plus per-label and
   per-page aggregates. Turns "considerable manual post-processing" into
   numbers that point at one of: post-processing work, data cleaning, or
   targeted annotation.
8. **Transfer check.** Evaluate a chosen model on the frozen test set of a
   DIFFERENT project (new year / volume / source) with the same
   corrections-per-page report — the "annotate at scale or fine-tune first?"
   decision for every new source, measured on 10–20 pages before committing
   to thousands.

*Sequencing within P10: 1 + 2 first (small, and every later number is
meaningless without them); 3 + 4 next (the ledger makes each future training
a free data point); 5–8 as the sources arrive.*

---

## P11. Data-evaluation dashboard (added 2026-10-01) — **BUILT 2026-10-07**

*Built in ONE push together with dataset-layer Phase 2 (the diagnostics):
`app/static/quality.html`, opened from the project dashboard's 📈 Data
quality card. Items 1, 3, 4, 5 built as specified; item 2 (trend) is the run
history sparkline + per-check adjudication counts. Details and the
calibration decisions: 10_dataset_layer.md, "Phase 2 as built".*

One place that answers "how clean is my processed data?" without opening a
single page. Aggregates what the dataset layer already (or soon) produces:

1. Per project / per dataset summary card: record count, findings by severity
   (structure, parse, distribution), outlier counts per variable, share of
   records with unresolved authority, last-build timestamp.
2. Trend since previous build (findings resolved vs introduced) — the build
   report becomes a progress instrument, not a snapshot.
3. Click-through: every number drills down to the existing findings review
   table (report chassis from dataset Phase 1), which already deep-links to
   page/row.
4. *(added 2026-10-07, from the RA's test proposal)* Per-variable panel:
   top/bottom-N list, log-scale histogram with flagged values marked, mild
   vs extreme (1.5× / 3× IQR) counts, zero share, and the trailing-1 excess
   per physical column (effect size, not just p).
5. **Adjudication table = the paper appendix.** Per check: flagged /
   corrected (was a transcription error) / confirmed genuine / still open,
   with method + parameters stated. Exportable. "Every flagged value was
   checked against the source scan" is the defensible appendix claim; this
   table is its evidence.

**Depends on**: dataset layer Phase 2 — fully specified 2026-10-07 in
10_dataset_layer.md ("Phase 2 specification": printed-totals check, log-scale
IQR/MAD, digit length, trailing-1 with geometry cross-check, optional
Generalized ESD, persistent "confirmed genuine" state). Build Phase 2 first,
then this is mostly an aggregation endpoint + one dashboard card/page.

---

## P12. Authority-bound cross-project linkage — the entity index (added 2026-10-01)

Goal: when a row in any dataset resolves to an authority element (e.g. a
settlement), that element immediately exposes every OTHER record across all
projects that resolved to it — machinery row ↔ census record ↔ land-use
record. The authority becomes the spine of a growing linked historical
database, which is the actual research product.

**Design stance (debated 2026-10-01): no new materialized store.** Records
stay in their projects; the authority ID that resolved rows already carry IS
the join key. What gets built is an **entity index** — computed, rebuildable,
never hand-edited:

1. **Index builder**: scan all projects' built datasets for authority-resolved
   records → `authorities/<authority>/entity_index.json` (or sqlite if it
   grows): authority ID → list of (project, dataset, record ref). Rebuild is
   idempotent; staleness is shown, never silently wrong.
2. **Entity view** — **BUILT 2026-11-11** as the dashboard Entities tab + `entities.html` (13 §2.4): look up an authority element → everything known about it,
   grouped by project/dataset, each record with full provenance (project,
   page, row — paper-grade citeability is non-negotiable).
3. **Cross-project tidy export**: pick N datasets + an authority → one wide
   or long table keyed by authority ID (the "merge on telep_id in Stata"
   step, done where the provenance lives).
4. **Temporal identity is a prerequisite, not a nice-to-have — and it is
   general authority infrastructure, not a Techxtremism feature** (Attila,
   2026-10-09): every cross-time link the research program needs runs through
   it — settlements across renames/merges (1895 machinery row ↔ 1930 census
   record), and later **firm transformations** (mergers, splits, renames,
   legal-form changes, successions). Design it once, generically. Two
   mechanisms, both on stable IDs: *slices* (the existing per-source-year
   attribute layers — enough when the entity persists and only its
   attributes/parents change) and *succession edges* (entity→entity links
   typed merger/split/rename/successor — needed when the entity itself
   transforms; rare for settlements, the NORM for firms). Until built, the
   index links within one authority vintage and says so.

5. **First consumers: linked diagnostics** *(added 2026-10-07)*. Once the
   index exists, two checks from the RA's proposal become possible:
   - **Year-to-year change outliers (Hidiroglou–Berthelot)** — the
     official-statistics standard for period-to-period ratio editing, run on
     the same settlement across volumes/years (needs item 4).
   - **Ratio outliers against another source** — e.g. machines or land per
     capita using a census population variable from a different project;
     IQR on the (log) ratio, plus histogram in the P11 dashboard.
   k-NN / isolation-forest longitudinal methods are deliberately held back
   (less explainable to referees, slower to review against a crop); revisit
   only if HB demonstrably misses error classes.

**Firm instance planned 2026-11-10**: the record-level resolve (same / new /
successor), mint + succession-edge primitives, sequence prior, entity view
and entity × source-year export are phased in
[13_entity_linkage.md](13_entity_linkage.md) (E1–E6); items 2–4 here are
its E5/E6/E1.

**Depends on**: dataset layer Phase 1 (shipped — records + keys exist),
authority resolution (exists), temporal authority (planned, gates item 4).
Absorbs the old dataset-layer "Later: cross-project joins by entity id" note.

---

## P13. Training on several projects + choosing the model's classes (added 2026-11-06)

*Status: phases 1–3 BUILT 2026-11-06 on branch `multi-source-training` (not
yet merged or deployed). Verified by tests and a local smoke run of the
dashboard + Prepare; the GPU side (multi-root training, per-project
scoring run) is not yet exercised on a real GPU run.*

Motivation: a series of volumes of one source (four Compass years with
~1,700 verified pages) wants ONE pooled model for the years in between, and
the projects' palettes have grown labels the model must not learn (record
fragments derived from start/stop/ignore). Both are general: any project
may train on other projects' verified pages, and any training picks its
classes from the palette.

**Facts found while planning** (code as of 803f63b):
- Prepare, Train and Fine-tune all take the class list from the project's
  full palette (`cfg["labels"]`); a label added later (e.g. by fragment
  derivation) silently becomes a class, and Fine-tune-from then refuses
  ("Label mismatch") because the source model has fewer classes.
- A project's own inference script passes the palette, not the class list
  the weights were trained with — wrong class names as soon as the two
  differ in anything but a trailing extra label.
- Test-set scoring (`eval_diff`) counts every ground-truth label, so boxes
  of labels the model never predicts all count as "missed" and inflate
  corrections-per-page.

**Config** (project `config.json`, all optional):
- `train_labels` — the model's classes, a subset of `labels`, always in
  palette order (class ids follow it). Absent = whole palette (today's
  behaviour). Under a nested scope the parent label is never a class.
- `training_sources` — other projects whose pages train with this one's.
  A "model project" is simply a project with no pages of its own and a
  list of sources; its output folder, history and infer-from all work as
  for any project.
- `eval_projects` — projects whose frozen test sets are scored but never
  trained on (held-out volumes for the leave-one-out check).

**Rules**:
- Every source and eval project must exist on this instance and hold
  every train label in its palette (a source without label X would teach
  "no X here" on all its pages) — refused with a 400 naming the gap.
- Sources use the same page filters as the own project (status filter,
  skip pages, verified-empty negatives, train fraction); each source's
  frozen test pages go to the test side, never to training.
- First version: whole-page scope only when sources are set.
- Negatives are counted after the class filter (a verified page whose boxes
  are all non-classes is a negative).
- Single-project exports stay byte-for-byte as today; only with sources do
  COCO file names become `<project>/images/<file>` under `/workspace`.
- Images: each source's images live once on the GPU server under
  `/workspace/<source>/images`; the push uploads only files missing there.

**Scoring**: `eval_diff` and test-eval count only the model's classes. After
a multi-project training, "📏 Score per project" runs the model on each
source's and eval project's frozen test pages and reports
corrections-per-page per project (same metric as the history's `corr/page`
column of each single-volume model), stored on the ledger row with the
per-project page counts.

**Phases**:
1. **Class subset** — `train_labels` (config + Prepare / Train / Fine-tune),
   negatives after filtering, own inference and infer-from gate on the
   trained class list, scoring restricted to model classes; dashboard
   checklist.
2. **Several sources** — `training_sources` in the export, per-source image
   upload, multi-root training/fine-tune scripts, ledger fields.
3. **Panel + held-out scoring** — dashboard "Training data" section (sources
   with verified / test counts and label compatibility; held-out checkbox),
   `eval_projects`, "📏 Score per project".

## P14. Early-stopping training monitor (added 2026-11-12)

*Status: NOT BUILT — on the build list.*

Motivation: every run sets `MAX_ITER` blind (rule of thumb 12–15 iterations
per training page) and keeps only the final weights; the loss curves of the
runs so far flatten at roughly 60–70 % of the iterations set, so about a
third of each run's GPU time buys nothing, and nobody can tell whether a
longer run would have helped.

**Facts found while planning** (code as of 935f122):
- The GPU side runs layout-parser's `train_net.py` with the generated
  config (`app/coco_convert.py` writes `train.sh`; the fine-tune script in
  `app/server.py` is a sibling). `SOLVER.CHECKPOINT_PERIOD` is 10000 and
  `TEST.EVAL_PERIOD` is 0: no intermediate checkpoints, no periodic
  evaluation, so a stopped run leaves nothing.
- detectron2 writes `metrics.json` every 20 iterations (loss, lr, eta);
  `_reconcile_running_ledger_rows` already reads that file over SSH, and
  the train log is streamed live to the dashboard.
- A detached job is probed by pid file + cmdline (`_job_running_cmd`); the
  train container self-stops on a sentinel file.
- Training loss is the wrong stopping signal (it keeps falling while the
  model memorises); the honest one is the score on the frozen test pages.

**Design**:
1. **Checkpoints that survive a stop** — `CHECKPOINT_PERIOD` a few hundred
   iterations, old checkpoints pruned (330 MB each), `model_final.pth`
   always the best or the last one.
2. **Periodic evaluation** — `TEST.EVAL_PERIOD` 500–1000 (≈30 s per
   evaluation on 40 test pages); per-evaluation AP rows land in
   `metrics.json`, the ledger row keeps the curve (`eval_curve`).
3. **Automatic stop** — a detectron2 hook: stop when test AP has not
   improved for N evaluations (patience, default 2), keep the best
   checkpoint, run the final evaluation on it so the ledger row closes as
   today. `MAX_ITER` becomes a ceiling, not the plan.
4. **Dashboard** — a small loss + test-AP curve polled from `metrics.json`
   every minute next to the streamed log, with a **Stop** button (manual
   early stop = the same hook's exit path). Ledger shows "stopped at
   iteration k of n (best at j)".
5. Generic: applies to Train and Fine-tune of any project, page or
   within-scope, single or several sources.

---

## Suggested sequencing

1. **P7.1/2/5** (cache, atomic writes, hygiene) — one short session, removes recurring pain.
2. **P1 Review Queue** + **P3 status flags** — the throughput transformation.
3. **P2 Dataset spec/tidy export** — the product transformation; retires export-dialog growth.
4. **P5 LLM speed/cost** and **P6 authority worklist** — in parallel with data entry actually happening.
5. **P4 audit** before the first paper-grade export; **P8** continuously in slack time.
