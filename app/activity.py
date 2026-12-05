"""The activity log: who did what, in which project, and when
(knowledge_base/08, Phase B step 2).

A log of operations, not a history of every edit. The guard hands every
finished request to `record`; what is kept depends on the route's row in
app/access_policy.py:

  * "op"    — one line: time, caller, project, operation, outcome.
  * "edits" — the small steps of working on a page (a box moved, a cell
              typed, a status set, a model called on one cell). These are
              counted in memory and written as ONE line per person and
              project for a stretch of work: "page edits ×N on M pages".
  * None    — nothing.

One JSON line per entry, a file per month (`activity-YYYY-MM.jsonl`) in
DEDUST_ACTIVITY_DIR. Unset = no log is kept (a local, single-user instance
has one caller and nothing to tell apart).

The module also carries the per-request scratchpad (`begin` / `note_project`
/ `note`): the guard opens it, and the code that learns which project a
request is about (a folder being resolved) writes it down there.
"""
from __future__ import annotations

import atexit
import contextvars
import json
import os
import threading
import time
from pathlib import Path
from typing import Optional

_REQ = contextvars.ContextVar("dedust_request_info", default=None)

_LOCK = threading.Lock()
_EDITS: dict = {}                 # (who, project) -> {count, pages, from, at, via, t0}
EDITS_MAX_AGE = 600               # a stretch of edits is written after this many seconds


# ── the request's scratchpad ────────────────────────────────────────────────

def begin(info: dict):
    return _REQ.set(info)


def end(tok) -> None:
    _REQ.reset(tok)


def info() -> Optional[dict]:
    return _REQ.get()


def note_project(name: Optional[str]) -> None:
    """The project this request is about (the first one named wins)."""
    i = _REQ.get()
    if i is not None and name and not i.get("project"):
        i["project"] = name


def note(**detail) -> None:
    """Something worth keeping with this request's log line."""
    i = _REQ.get()
    if i is not None:
        i.setdefault("detail", {}).update({k: v for k, v in detail.items() if v is not None})


# ── the log ─────────────────────────────────────────────────────────────────

def log_dir() -> Optional[Path]:
    v = (os.environ.get("DEDUST_ACTIVITY_DIR") or "").strip()
    return Path(v) if v else None


def enabled() -> bool:
    return log_dir() is not None


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _append(row: dict) -> None:
    d = log_dir()
    if d is None:
        return
    d.mkdir(parents=True, exist_ok=True)
    with (d / f"activity-{row['at'][:7]}.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _flush_locked(who: Optional[str] = None, everything: bool = False) -> None:
    now = time.time()
    for key in [k for k, b in _EDITS.items()
                if everything or k[0] == who or now - b["t0"] > EDITS_MAX_AGE]:
        b = _EDITS.pop(key)
        _append({"at": b["at"], "from": b["from"], "who": key[0], "via": b["via"], "project": key[1],
                 "op": "page edits", "count": b["count"], "pages": len(b["pages"]), "status": 200})


def flush() -> None:
    """Write every stretch of edits still held in memory (before the log
    is read, and when the server stops)."""
    with _LOCK:
        _flush_locked(everything=True)


atexit.register(flush)            # a clean stop writes the stretches still in memory


def record(user: dict, kind: Optional[str], label: str, project: Optional[str], status: int,
           ms: Optional[int] = None, page: Optional[str] = None, detail: Optional[dict] = None) -> None:
    """Keep one finished request, as its route's `kind` says."""
    if kind is None or not enabled():
        return
    who, via, at = user.get("id") or "?", user.get("via"), _now()
    with _LOCK:
        if kind == "edits":
            if status >= 400:
                return
            _flush_locked()                                   # stretches that have gone quiet
            b = _EDITS.get((who, project))
            if b is None:
                b = _EDITS[(who, project)] = {"count": 0, "pages": set(), "from": at, "via": via, "t0": time.time()}
            b["count"] += 1
            b["at"] = at
            if page:
                b["pages"].add(page)
            return
        _flush_locked(who=who)                                # keep this person's lines in order
        row = {"at": at, "who": who, "via": via, "project": project, "op": label, "status": status}
        if ms is not None:
            row["ms"] = ms
        if detail:
            row["detail"] = detail
        _append(row)


def read(limit: int = 200, who: Optional[str] = None, project: Optional[str] = None) -> list:
    """The newest entries first, optionally only one person's or one project's."""
    flush()
    d = log_dir()
    if d is None or not d.exists():
        return []
    out: list = []
    for f in sorted(d.glob("activity-*.jsonl"), reverse=True):
        rows = []
        for line in f.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if (who and r.get("who") != who) or (project and r.get("project") != project):
                continue
            rows.append(r)
        out.extend(reversed(rows))
        if len(out) >= limit:
            break
    return out[:limit]
