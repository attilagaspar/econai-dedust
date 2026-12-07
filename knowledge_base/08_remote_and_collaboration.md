# Remote access & multi-user collaboration — plan

**STATUS (2026-12-06): Phase B (multi-user) — step 1 (sign-in, the people
list, adding people from the People window) is live on the Azure instance;
steps 2–4 (activity log, roles, page warning) and project assignment are
live there since 2026-12-05 (17:59 UTC); the editor's view-only lock is
live there since 2026-12-06 (10:19 UTC); see the Phase B section.
Phase C is live on Azure.**

**STATUS (2026-07-08): Phase A + A′ app-side work is IMPLEMENTED** (token guard
middleware + `/api/login` + login page, `_resolve_folder` caging via the
`_REMOTE_REQ` contextvar, `POST /api/review/accept` as the single review-decision
endpoint with the desktop strip migrated to it, `app/static/review.html` mobile
PWA + manifest + service worker + icons, `serve --host` with a refusal to bind
non-locally without `ECONAI_TOKEN`). Tests: `tests/test_remote_guard.py`,
`tests/test_review_accept.py`. The guard is inert without the env var — local
workflow unchanged. The network layer (Cloudflare Tunnel + Access on the user's
domain) is the user's setup step; instructions were handed over. The user chose
the **domain + Cloudflare** variant (RAs can't be asked to install Tailscale).

Two user goals (2026-07-08): (1) a real multi-user server where several people
process the same data; (2) reach the home server from anywhere via the user's
own domain — including a phone-friendly review mode for commutes. They are
phases of one road, not separate projects. **No rewrite is needed**: the
single-process FastAPI + JSON-files architecture already has per-page write
serialization, merge-safe LLM writes, atomic saves, and page status/assignee
flags — the missing pieces are auth, identity, and page-level locking.

## Critical prerequisite (before ANY exposure)

The API accepts arbitrary absolute paths in the `folder` query parameter
(`_resolve_folder`). An internet-exposed instance without hardening =
read/write access to the host filesystem. Phase A must include:
1. restrict `folder` resolution to the `projects/` root (reject absolute /
   traversal paths; keep a legacy escape hatch behind a localhost check),
2. an app-level shared token (header or cookie) as a second layer behind the
   edge auth.

## Phase A (Tailscale variant — NOT chosen; kept as the fallback)

Originally considered when no domain was in play. Public-IP port-forwarding was rejected (plain
HTTP, dynamic IP, port scanners). Instead:
- **Tailscale** on PC + phone + laptop (free tier): stable private 100.x IP /
  MagicDNS name reachable from anywhere, WireGuard-encrypted, no router
  changes, nothing publicly exposed.
- `tailscale serve 8000` → `https://<pc>.tailXXXX.ts.net` with an automatic
  real certificate — required for the PWA (service workers need HTTPS).
- App hardening is IDENTICAL to the domain variant (folder caging, ECONAI_TOKEN
  + login cookie, --host 0.0.0.0, CORS, non-local warning) and ships first.
- Mobile accept goes through a NEW endpoint `POST /api/review/accept`
  ({stem, idx, row, value}: Human write + empty→blank rule server-side, later
  verified_by) so accept semantics live in one place; desktop strip migrates
  to it too. Mobile UI: `app/static/review.html`, card loop (zoomable band
  snippet, inputmode=decimal, ✓/↓/↩/∅ thumb buttons), PWA manifest + minimal
  service worker; v1 online-only.
- If a domain appears later, swap the network layer for Cloudflare Tunnel +
  Access with zero app changes.

## Phase A (domain variant — CHOSEN 2026-07-08) — expose via Cloudflare Tunnel

- `cloudflared` tunnel from the home PC to the user's domain: free, no port
  forwarding, automatic TLS, survives IP changes.
- **Cloudflare Access** (Zero Trust, free ≤50 users) in front: Google/e-mail
  SSO before any request reaches the app — auth without app changes.
- App hardening as above. CORS tightened from `*` to the domain.
- Operational rules: home PC stays on; ONE source of truth — when the home
  machine serves a project, nobody edits that project via Dropbox-synced
  copies elsewhere (the old per-RA-local-server mode and the hosted mode must
  not be mixed for the same project).
- WAN performance is fine: images are served as JPEGs; OCR/LLM run server-side.

## Phase A′ — mobile review PWA (~1–2 sessions, rides on A)

- `app/static/review.html`: phone-shaped page reusing the existing endpoints
  (`POST /api/review/queue`, `/api/cell` band crops, saveRowStruct/patchShape
  paths). Big snippet image, numeric-friendly input, thumb-sized Accept /
  Skip / Undo, same empty→blank semantics as the desktop strip.
- PWA manifest + service worker → installable icon, full screen. v1 is
  online-only; offline batch (download N items, sync later) is a possible v2.
- No native app / app store needed.

## Phase B — multi-user on the same server

**STATUS (2026-12-05): plan agreed with Attila; step 1 BUILT app-side
(`app/identity.py`, `app/access_list.py`, guard, `/api/me`, `/api/people`,
dashboard People window, `tests/test_identity.py`) and deployed 2026-12-04
without the invite part. Inert until `DEDUST_ACCESS_TEAM` and
`DEDUST_ACCESS_AUD` are set; the Cloudflare Access setup in front of the
tunnel is the user's step. Rollout he chose: the sign-in is tried on a new
hostname of the instance while the old hostname stays open with the shared
token, and the old one is closed only when he says so. Step 1 and 1b went
live on the Azure instance 2026-12-05. Step 2 BUILT 2026-12-05
(`app/activity.py`, `app/access_policy.py`, `tests/test_activity.py`) and
step 3 BUILT 2026-12-05 (roles: `app/identity.py`, the guard,
`app/static/js/roles.js`, `tests/test_roles.py`) and step 4 BUILT
2026-12-05 (page warning: `api_page_presence`, `static/js/presence.js`,
`tests/test_presence.py`); project assignment BUILT 2026-12-05
(`api_project_assign`, `tests/test_assignment.py`). Steps 2–4 and the
assignment are deployed since 2026-12-05, the editor's view-only lock
since 2026-12-06.**

Wanted: colleagues and RAs get personal access, the instance knows who may
do what, and it records who did what and when (who started the GPU server).
About ten people at first, with Gmail or university Microsoft accounts.
Nobody works on local copies any more; a local server stays as it is, with
one caller, "local". A second instance (for bought, proprietary data) will
use the same sign-in and keep its own people list.

**Design rule: identity is shared, authorization is local.** A sign-in
service in front of the instance says who the person is; each instance
keeps its own list of what that person may do. People and roles are
instance data (files on the data volume), never code, and nothing is framed
around one project.

Decisions (Attila, 2026-12-04):
- **Sign-in: Cloudflare Access** in front of the tunnel (free plan, up to 50
  users; he accepts the signup that asks for a card). First method: the
  one-time code by e-mail, which needs no setup and works for any address;
  a Google button can be added later.
- **Roles: three per project plus one for the instance.** *view*; *edit* =
  work on one page or one record at a time (boxes, text, page status,
  review queue, a record decision by hand, notes, a model call on one cell
  or page); *manage* = whole-project operations, settings and anything that
  costs money (labels, schemas, declarations, adding and deleting pages,
  batch runs, resolve run and its undo, training and inference, starting
  the GPU server, assigning the project to people); *admin* (instance) = people, GPU server
  profiles, deleting a project, clearing storage.
- A manager of a project may merge entities and undo a resolve run. (An
  authority file belongs to no single project: a merge is open to whoever
  manages at least one project that uses the file. Exports need only
  *view*. Both are defaults put to him, not yet confirmed.)
- A project a person cannot open is listed but closed; by default every
  signed-in person has *view* on every project.
- The activity log is read by admins only.
- Names go into the data files (verified by, decided by).
- Two people on one page: the second is warned, not blocked.

### Step 1 — sign-in and the people list (BUILT 2026-12-04, app side)

- `app/identity.py`: Access attaches a signed token to every request it
  lets through (`Cf-Access-Jwt-Assertion` header, `CF_Authorization`
  cookie). The guard verifies it (RS256 with the team's public key named in
  the token header, issuer = the team domain, audience = the application's
  AUD tag, expiry required; key set cached, fetched again on an unknown key
  id) and the request then has a caller, `identity.current()`:
  `{id: e-mail, name, admin, via: access}`. An e-mail header alone is never
  trusted.
- The shared `ECONAI_TOKEN` keeps working as the **shared key**
  (`via: token`, admin): scripts on the host and emergency access. A local
  request, or any request on an instance with nothing configured, is
  `local`. A person's token wins over the shared token sent along with it.
- **People list** (`DEDUST_PEOPLE_PATH`, `/data/people.json` in Docker): a
  person is listed at their first visit or when an admin adds them; name,
  admin, blocked, first / last seen. Access decides who gets in at all;
  `blocked` here refuses a person even with a valid token. The first admin
  is named in `DEDUST_ADMINS` and cannot be changed from the UI; nobody can
  block themself or drop their own admin right.
- `GET /api/me`; `GET /api/people`, `PUT` / `DELETE /api/people/{email}`
  (admins). Dashboard: the caller's name in the header, a People window for
  admins, Sign out (`/cdn-cgi/access/logout`).
- Settings: `DEDUST_ACCESS_TEAM` (team name or domain), `DEDUST_ACCESS_AUD`
  (one or more AUD tags), `DEDUST_ADMINS`. Both hostnames of an instance
  must sit behind Access, or the uncovered one is a way around it.
- The people file is on the Docker volume; the VM's nightly backup copies
  the volume's small state files since 2026-12-04.

### Step 1b — inviting from the People window (BUILT 2026-12-05, app side)

Keeping the allow list by hand in the proxy's dashboard was the one chore
left, so the instance keeps it itself (`app/access_list.py`).

- Access admits the members of one **rule group**; the instance owns that
  group and rewrites it from the people list at every change: one "this
  e-mail address" rule per person who is listed and not blocked, plus the
  admins of `DEDUST_ADMINS`. Inviting = adding a person in the People
  window; blocking or removing takes them off the sign-in side as well.
  Nothing is e-mailed: the admin tells the person the address.
- The change is saved in the people list first; then the group is sent
  (`GET` by name, `POST` to create, `PUT` to replace; nothing is sent when
  nobody's access changed). A failure leaves the change in place and shows
  in the People window with **Try again** (`POST /api/people/sync`, which
  also creates the group the first time). `GET /api/people` carries `door`:
  `{configured, group, ok, at, error, count}`.
- The group belongs to the instance: a rule put into it by hand is
  overwritten. Rules for anyone else go into the Access policy next to it.
- Settings: `DEDUST_ACCESS_ACCOUNT` (account id), `DEDUST_ACCESS_API_TOKEN`
  (an API token that may edit the account's Access rule groups; a secret
  that can open the door, so scoped to that and nothing else),
  `DEDUST_ACCESS_GROUP` (the group's name, default "Dedust people"; a second
  instance on the same account sets its own). Unset = the proxy's list is
  kept by hand, as in step 1.
- On the proxy side, once: the application's Allow policy includes the rule
  group (selector *Access rule groups*) instead of a list of addresses.

### Step 2 — activity log, names in the data (BUILT 2026-12-05)

A log of operations, not a history of every edit.

- **One table says what every route is** (`app/access_policy.py`): for each
  route handler its role class (used by step 3), what the log keeps, and
  the operation in plain words. A test fails when a route has no row.
- **The guard hands every finished request to the log**
  (`server._served` → `activity.record`): caller, project, operation,
  outcome (HTTP status), duration. The project comes from the path
  (`/api/project/{name}/…`) or from the folder the handler resolves
  (`server._folder_gate`, which every folder passes; the data-check routes
  of `app/validator.py` now go through it too, so they are caged to
  `projects/` for remote callers like the rest).
- **What is kept**: an operation (`op`: a batch run, training, a GPU start,
  a deletion, an export, a change of settings or people) is one line each,
  refused and failed ones included. The small steps of page work (`edits`:
  a box, a cell, a status, a record decision, a model call on one cell)
  are counted in memory and written as one line per person and project
  for a stretch of work ("page edits ×151 on 12 pages", written after ten
  quiet minutes, before the same person's next operation, when the log is
  read, and at a clean stop). Reading is not logged.
- **Where**: `DEDUST_ACTIVITY_DIR`, one JSON-lines file per month
  (`activity-YYYY-MM.jsonl`; `/data` in Docker, which the VM's nightly
  backup copies). Unset = no log (a local single-user instance).
- **Reading it**: `GET /api/activity` (admins; newest first, filter by
  person or project) and the **Activity log** window, opened from the
  People window.
- **Names in the data**: a page's status change writes `flags.status_by` /
  `status_at`, and `verified_by` / `verified_at` when the page becomes
  verified (those stay when the status moves on); a record decision made
  by a person and a cell's authority set by hand carry `by` in the
  `authority` mark. The value is the caller's id (e-mail, or `shared-key`);
  nothing is written for the local caller of a single-user instance.
- A caller who comes in with the shared token is "shared key" in the log:
  while a hostname is still open to the token, the log cannot name those
  people.

### Step 3 — roles enforced (BUILT 2026-12-05)

- **The roles.** Per project a person is `none < view < edit < manage`:
  their own entry (`roles: {project: role}` on the person in the people
  file) or, where they have none, the instance's `default_role` (top level
  of the people file; *view* until an admin changes it). Admins, the
  shared key and the local caller may do everything, so a local instance
  and the still-open token hostname behave as before.
- **What each role allows** is the route's class in `app/access_policy.py`
  (step 2's table): `view` reads and exports; `edit` works on one page or
  record, including a model call on one cell; `manage` runs whole-project
  operations, settings, imports, training. Instance-wide things:
  `any_edit` (notes, an entity made by hand) for whoever edits somewhere,
  `any_manage` (new project, GPU server start/stop, entity merges, OCR and
  container settings) for whoever manages somewhere, `admin` for people,
  GPU profiles, deleting a project, purging the trash. A handler with no
  row is admin-only.
- **Where the check sits** (`app/server.py`): `_served` asks `_role_check`
  before the handler runs — the project is the `{name}` of
  `/api/project/{name}/…` or the first folder under `projects/` of a
  `folder` query parameter. A route that names its folder only in the
  body is checked by `_folder_gate` (every folder passes it) or by
  `_require(project, need)` in the handler. A response from a
  project-class route that reached no check is replaced by a refusal, so
  nothing is handed out unchecked; `tests/test_roles.py` calls every such
  route as a person with no role and keeps the list of body-only routes.
  A refusal is a 403 with the reason in words ("You have view access to
  project 'x'; this needs edit access…") and is logged like any other
  outcome.
- **Second projects.** Copying a schema or a dataset declaration from
  another project, and inference / fine-tuning from another project's
  model, need `view` there. The
  trash and `projects/` itself are admin-only as folders.
- **Who makes a project manages it** (new, clone, inbox import with
  create); a rename moves everybody's role along.
- **Screen.** The People window is the list of people only (add,
  remove, sync with the sign-in side, the default role, and one line on
  what each person may do). Clicking a person opens **that person's
  window** (2026-12-07, Attila: the invitation window and the
  permission window must not be one): name, the admin and blocked
  ticks, and every project with what the person may do there; tick any
  number (select all / deselect all) and press view, edit, manage or no
  access. One `PUT /api/people/{email}` carries all ticked projects;
  the activity log gets one short line. A person who is not an admin
  sees their own rights in the People window. `/api/projects` carries the caller's `role`; a
  project with `none` is listed with a lock and does not open. `/api/me`
  carries `default_role`, `roles`, `any_edit`, `any_manage`.
  `static/js/roles.js` (loaded by every page) shows the reason of any 403
  in a bar, sets `<body data-role data-admin>`, hides controls tagged
  `data-needs="edit|manage|admin"`, and shows "View only" on a page about
  one project. Tagged so far: the project view's settings, import,
  training and GPU cards and its Rename / Delete buttons; everything else
  is refused by the server with the reason shown.
- **The editor is locked for a person who may only view** (built
  2026-12-05, after the first deploy showed that such a person could type
  corrections and draw boxes that were then refused on save and lost). A
  label that stays, "👁 View only: you cannot change this project", sits
  in the editor's top bar (`<span data-view-banner>`; other pages show it
  bottom left). `roles.js` has a lock a page switches on
  (`DedustRoles.lock({zones, allow, keys})`): inside the zones a view-only
  person cannot type, paste, change a list, tick box or slider, or press a
  button; only the listed keys reach the page; the label flashes when
  something they tried did nothing. The editor's zones are the cell
  inspector, the page status and the review strip; its keys are the ones
  that move around (N / M, arrows, A, Ctrl+K). The editing buttons of the
  editor's toolbars and the deciding / renumbering buttons of the record
  browser are tagged `data-needs="edit"`; the inspector's buttons are
  hidden by `css/editor.css`; Edit mode cannot be entered, so boxes cannot
  be drawn, moved or deleted. Looking stays: paging, search, zoom, OCR
  view, grids, Batch reports, record browser, dataset view, Excel export.
  Should a change still reach the server and be refused, `roles.js` calls
  `DedustRoles.onRefused` and the editor shows the stored page again.
  Other pages keep the refusal bar only.
- **Not covered:** scoring a model on its held-out projects reads those
  projects' pages with only `manage` on the model's own project.

### Step 4 — page warning (BUILT 2026-12-05)

A warning, never a block. The editor tells the server which page a window
has open (`GET /api/page/presence?folder&stem&tab`, a heartbeat every
25 s while the window is visible, `leave=1` when it closes); the answer
lists who else has the page open, and the editor shows "⚠ Also open: X"
in its top bar. An entry that is quiet for 75 s is dropped.

- Kept **in memory** (`_PRESENCE` in `app/server.py`), not as
  `flags.lock` in the page file as first planned: a heartbeat would
  otherwise rewrite the page file every few seconds (backup churn, races
  with real edits). A restart forgets the table until the next heartbeats.
  This relies on one process serving everybody: keep uvicorn workers=1
  (the per-page write queue assumes the same).
- A window is on one page: moving on takes it off the previous one. A
  caller who may only view is told who is there but is not listed
  themself. The same person in a second window counts ("you, in another
  window"); so do two windows on the shared key or on a local instance,
  where people cannot be told apart.
- Only the page editor does this; the data-check and review pages do not.
- No real-time co-editing.

### Project assignment (BUILT 2026-12-05)

Whose work a project is. Asked for by Attila in place of the page-level
"Assigned to X" chip first built in step 4 (that chip and the `manage`
check on `flags.assignee` are gone; the old page field is unused).

- **Stored** in the project's `config.json` as `assigned_to`: the e-mails
  of people on the instance's list, any number. A rename keeps it (it is in
  the folder); a clone keeps it too.
- **Set** by a manager of the project or an admin, under the project's
  title in the dashboard: `GET /api/project/{name}/assigned` (view; a
  manager also gets `people`, everyone who can be assigned) and
  `PUT /api/project/{name}/assigned` `{people: [e-mails]}` (manage; the
  whole list is replaced; logged as "assignment changed"). Only people on
  the list, and nobody who is blocked.
- **Gives edit.** A newly assigned person with less than edit in the
  project gets `edit` there (his decision, 2026-12-05). Taking the
  assignment away leaves the role as it is. A clone gives the assigned
  edit in the copy.
- **Shown** as a tag "👤 Name" on the project's row in the project list
  (`/api/projects` carries `assigned`: names, not addresses); clicking it
  filters the list to that person's projects, like any tag. A person taken
  off the people list is no longer shown.
- An instance with no people list (a local one) shows nothing of this.

## Phase C — move off the home PC (optional, ~1–2 sessions)

- Dockerize the webapp (separate from the existing GPU-training Dockerfile);
  run on an always-on box (TK server or small VPS; EasyOCR/torch wants ~4 GB
  RAM; Tesseract is a small binary; GPU training stays remote via SSH exactly
  as today).
- Project files live on the server disk = single source of truth; git and/or
  scheduled backup replaces Dropbox as the sync mechanism (this REMOVES the
  current Dropbox-conflict failure mode between user and RAs).
- Cloudflare tunnel simply moves to that machine; nothing else changes.

### Phase C on Azure (planned 2026-07-09 — user's university has large Azure credits)

Architecture maps 1:1; the tunnel + token guard + URL are unchanged, they just
move. The webapp is stateful (JSON files on disk, single process) → a plain
Linux VM, NOT App Service / Container Apps.

- **C1 — dockerize webapp — DONE 2026-07-09**: `Dockerfile.web` + `docker-compose.yml`
  (webapp + cloudflared sibling containers via `--profile tunnel`; `projects/`
  + `authorities/` bind mounts, LLM cache + EasyOCR weights in named volumes,
  `~/.ssh` ro for GPU ops). Image verified: guard 401/login/Bearer, tesseract
  5.5 (hun/deu/eng), easyocr + cv2 4.10 + numpy 1.26 (matches the dev env; the
  old `opencv-python~=4.12` pin was broken for fresh installs — fixed).
  Inside Docker all requests look remote → token always required (compose
  fails fast without ECONAI_TOKEN). Local dev remains bare `econai.py serve`.
- **C2 — Azure VM — DONE 2026-07-10** (infra; project migration still pending):
  subscription "Gabors Data AI Lab_Attila_Gaspar" (user is Owner), resource
  group `dedust-rg`, VM `dedust-vm` = Ubuntu 24.04 D4as_v5 (4 vCPU/16 GB,
  128 GB StandardSSD) in **westeurope** at 20.71.94.231, SSH user `dedust`
  with a NEW key az generated at `~/.ssh/id_rsa` (the GPU key
  `Documents\korenwork_gaspar_private.pem` is separate/untouched).
  Repo cloned at `~/dedust`, image built, `docker compose --profile tunnel up -d`
  running webapp + cloudflared (restart: unless-stopped → reboot-safe).
  **Tunnel**: locally-managed `dedust-azure` (fb8d31f5-…) created FROM THE PC
  (user refused Zero Trust dashboard signup — it demands a credit card; the
  cert-based `cloudflared tunnel create` route needs none). Credentials +
  config.yml under `~/dedust/cloudflared/` (chmod 644 — the container runs
  nonroot uid 65532 and can't read 600), wired via `docker-compose.override.yml`
  (config-file mode replaces the token mode). Gotcha: `tunnel route dns` bound
  the hostname to the OLD tunnel first — fixed with `--overwrite-dns <uuid>`.
  Live at **https://azure.gasparattila.hu** (login 200 / API 401 / Bearer OK).
  VM's ECONAI_TOKEN differs from the PC's; stored in `~/dedust/.env` on the VM
  and `%USERPROFILE%\.dedust-azure-token.txt` locally.
  NEXT: migrate first project (rsync annotations + config), nightly Blob
  backup, flip dedust.gasparattila.hu when ready. T4 quota (8 vCPU, westeurope)
  requested, pending.
- **C3 — GPU** (optional, later): day one keep gpu.koren.work over SSH (zero code
  changes — the webapp doesn't care where the GPU box is). Upgrade: Azure
  NCas_T4_v3 (T4, ~$0.53/hr) started/deallocated around jobs (`az vm start` step
  in train/infer flows); a 25-min fine-tune ≈ $0.25. Deallocated = disk cost only.

  **GPU quota saga (2026-07-11): BLOCKED on the subscription.** T4 quota
  auto-rejected in West Europe, Sweden Central, North Europe (limits 8 AND 4);
  A10 (NVadsA10v5, 12 vCPU) also rejected → the offer type is excluded from
  GPU auto-approval, not a capacity issue. Support API requires a PAID plan
  (free-tier tickets are portal-only, and the portal quota panel had a dead
  Save-and-Continue button). Remaining doors: portal ticket from another
  browser, or the CEU enrollment admin (email draft was provided). Koren
  carries all GPU work meanwhile. User also wants to try a GPU server at his
  OTHER WORKPLACE → GPU profiles built (see below).

  **GPU server profiles — DONE 2026-07-11**: named backends in per-instance
  `app/gpu_servers.json` (git-ignored; may hold a stored key passphrase).
  Dashboard GPU card: Profile dropdown + ＋/🗑, "remember in profile" checkbox
  for the passphrase; project config stores only `server_profile: <name>`;
  `_server_cfg` resolves it (clear 400 if the profile isn't defined on the
  executing instance); legacy inline `server:` block = "(custom)", untouched.
  Stored passphrase is the fallback wherever a request's passphrase is empty.
  Switching profiles does NOT move trained models (UI warns); a
  "copy model to other server" op is the planned follow-up.
  Test-suite note: conftest now strips ECONAI_TOKEN (a setx'd token on the dev
  machine armed the guard and 401'd the whole suite).

  Detailed C3 plan (2026-07-10). KEY: the GPU server is a PER-PROJECT setting
  (config.json `server:` block, now preferably a named profile) — so "cloud
  projects on Azure GPU, local projects on Koren's GPU" needs NO new
  architecture; both coexist by config.
  - **C3a — DONE 2026-07-23.** `dedust-gpu` = NC4as_T4_v3, westeurope, static
    IP 4.180.196.43, user dedust, Standard security (NOT Trusted Launch — its
    Secure Boot can block the NVIDIA kernel module), 128 GB StandardSSD,
    auto-shutdown 01:00, NVIDIA driver via extension. Scaffolding came from
    THIS REPO's `gpu_scaffold/` (vendored public scripts) — NOTHING copied
    from Koren (user boundary); models there train from scratch (public
    backbone auto-download). Verified end-to-end through the app: containers
    built, 20-iter smoke training on the T4, model written, train container
    self-stopped. Profile `azure-gpu` on the user's PC instance. Operating
    habit: portal Start before GPU jobs, Stop after (~$0.66/hr running,
    ~$10/mo parked). Gotcha: the size picker pins zone 1 where no T4s live —
    choose "No infrastructure redundancy required".
  - **C3b** (no code): GPU VM lives DEALLOCATED (~$5/mo disk); portal Start
    before a job (~90 s), Stop after; nightly auto-shutdown as backstop.
  - **C3c — the switch is BUILT (2026-11-22)**: the dashboard's Models view
    starts / deallocates the VM named on the GPU *profile* (`azure_vm:
    {subscription_id, resource_group, name}`, not the project) through the
    instance's identity (`azure-mgmt-compute`, DefaultAzureCredential);
    the Dedust VM's managed identity needs the Virtual Machine Contributor
    role on the GPU VM. Still manual: starting before a job and stopping
    after (the automatic wake-run-deallocate around train/infer is not
    built).
- **Total ≈ $90–160/mo**, dominated by the always-on webapp VM; GPU negligible.
- **Caveats to check early**: (1) university subscriptions often have NC-family
  GPU quota = 0 → file quota request if Azure GPU wanted; (2) confirm credits
  are general Azure (they pay for Azure OpenAI deployments, so almost surely).

## Sequencing & interactions

A → A′ → B → C; each phase is independently useful and none blocks P2 (tidy
export) or P4 (audit) — B's `verified_by` actually feeds P4. Suggested: do
Phase A + A′ when commute-review is wanted; B when a second simultaneous
user actually appears; C when "PC must stay on" hurts.
