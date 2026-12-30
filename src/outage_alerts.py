"""
Mail the owner when something people use has stopped working (2026-12-30).

Why: Vesper answered nobody from 2026-11-15 to 2026-12-25, and Seedance 2.5
failed for the first customer who paid to use it. Both left rows saying so
the same day. Nobody was told.

This reads two logs that already exist and mails through src/owner_mail.py:

- A RENDER that reached the provider and failed (`generations.notes`,
  "failed: ..."; see generative.record_failure). One is enough. A content
  filter's no is not an outage and is never mailed.
- A MODEL STAGE that keeps failing (`llm_calls.ok = 0`): its newest calls
  are failures, at least STAGE_FAILURES of them, with no success since. A
  fallback that worked is a success, so a stumble is not mailed.

One problem is one mail a day (COOLDOWN), and only again if it has failed
AGAIN since. `outage_alerts` remembers that across deploys. A mail that did
not go out is not remembered, so the next pass tries again.

The mail names the model, the provider's own reason and the workspace
numbers. NEVER the prompt: a provider echoes it back in its error, so the
reason is picked out of the text (`reason`), not pasted.

src/publish_worker.py calls `check` every CHECK_SECONDS. Off with
PHANTRA_OUTAGE_ALERTS=0, and idle until owner_mail is configured.
What it cannot see: a failure nobody ran into, and a refusal before the
provider was called (a missing key), which leaves no row.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from . import db, owner_mail

CHECK_SECONDS = 300
COOLDOWN = timedelta(hours=24)
RENDER_LOOKBACK = timedelta(hours=24)
STAGE_LOOKBACK = timedelta(days=7)
STAGE_FAILURES = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS outage_alerts (
    key          TEXT PRIMARY KEY,
    sent_at      TEXT   NOT NULL,
    last_row_id  BIGINT NOT NULL
);
"""

# What a person would call the stage. Anything else is named as it is.
STAGE_NAMES = {"creative_guide": "Vesper (the chat)",
               "render_qc": "The check on finished clips",
               "location": "Reading a place's photos"}

_FILTERED = re.compile(r"content_policy|content checker|content polic|moderat|"
                       r"flagged|sensitive|nsfw", re.I)
_SAID = re.compile(r'"(?:title|msg|message|detail|error)"\s*:\s*"([^"]{3,160})')

_ready: set[str] = set()


def enabled() -> bool:
    return os.environ.get("PHANTRA_OUTAGE_ALERTS", "1") != "0" and owner_mail.configured()


def init(dsn: Optional[str] = None) -> None:
    with db.connect(dsn) as conn:
        conn.execute(SCHEMA)


def ensure(dsn: Optional[str] = None) -> None:
    url = db.resolve_dsn(dsn)
    if url not in _ready:
        db.run_init(lambda: init(dsn), dsn=dsn)
        _ready.add(url)


def reason(notes: str) -> str:
    """The provider's own words, without the request it echoes back."""
    text = " ".join(str(notes or "").split()).removeprefix("failed: ")
    head, _, body = text.partition(" -- ")
    said = _SAID.search(body)
    head = head.split("{", 1)[0].strip()[:120] or "failed"
    return f"{head} ({said.group(1)})" if said else head


def _since(now: datetime, back: timedelta) -> str:
    return (now - back).strftime("%Y-%m-%dT%H:%M:%S")


def failed_renders(now: datetime, dsn: Optional[str] = None) -> list[dict]:
    with db.connect(dsn) as conn:
        rows = conn.execute(
            "SELECT g.id, g.tool, g.notes, g.account_id, a.plan FROM generations g "
            "LEFT JOIN accounts a ON a.id = g.account_id "
            "WHERE g.notes LIKE 'failed: %%' AND left(g.created_at, 19) >= %s "
            "ORDER BY g.id", (_since(now, RENDER_LOOKBACK),)).fetchall()
    found: dict[str, dict] = {}
    for r in rows:
        if _FILTERED.search(r["notes"]):
            continue
        why = reason(r["notes"])
        # numbers out, so a ray id or a timing does not make a new problem
        key = f"render:{r['tool']}:{re.sub(r'[0-9]+', '#', why)[:120]}"
        hit = found.setdefault(key, {"key": key, "what": f"Renders on {r['tool']}", "why": why,
                                     "count": 0, "accounts": {}, "last": 0})
        hit["count"] += 1
        hit["last"] = max(hit["last"], int(r["id"]))
        if r["account_id"] is not None:
            hit["accounts"][int(r["account_id"])] = bool(r["plan"])
    return list(found.values())


def failing_stages(now: datetime, dsn: Optional[str] = None) -> list[dict]:
    with db.connect(dsn) as conn:
        rows = conn.execute(
            "SELECT l.id, l.stage, l.model_asked, l.account_id, a.plan FROM llm_calls l "
            "LEFT JOIN accounts a ON a.id = l.account_id "
            "WHERE l.ok = 0 AND left(l.created_at, 19) >= %s AND l.id > COALESCE("
            "  (SELECT max(k.id) FROM llm_calls k WHERE k.stage = l.stage AND k.ok = 1), 0) "
            "ORDER BY l.id", (_since(now, STAGE_LOOKBACK),)).fetchall()
    found: dict[str, dict] = {}
    for r in rows:
        hit = found.setdefault(r["stage"], {
            "key": f"stage:{r['stage']}", "what": STAGE_NAMES.get(r["stage"], r["stage"]),
            "why": f"no successful answer from {r['model_asked']} since",
            "count": 0, "accounts": {}, "last": 0})
        hit["count"] += 1
        hit["last"] = max(hit["last"], int(r["id"]))
        if r["account_id"] is not None:
            hit["accounts"][int(r["account_id"])] = bool(r["plan"])
    return [h for h in found.values() if h["count"] >= STAGE_FAILURES]


def _due(hit: dict, now: datetime, dsn: Optional[str]) -> bool:
    with db.connect(dsn) as conn:
        row = conn.execute("SELECT sent_at, last_row_id FROM outage_alerts WHERE key = %s",
                           (hit["key"],)).fetchone()
    if row is None:
        return True
    return (hit["last"] > int(row["last_row_id"])
            and now - datetime.fromisoformat(row["sent_at"]) >= COOLDOWN)


def mail(hit: dict) -> tuple[str, str]:
    paying = sum(hit["accounts"].values())
    who = ", ".join(f"#{a}{' (on a plan)' if plan else ''}"
                    for a, plan in sorted(hit["accounts"].items())) or "none recorded"
    subject = f"Phantra: {hit['what']} failing" + (" for a paying customer" if paying else "")
    text = (f"{hit['what']}: {hit['count']} failed.\n\n"
            f"Reason: {hit['why']}\n"
            f"Workspaces: {who}\n\n"
            "You will get one mail a day about this while it keeps failing.\n")
    return subject, text


def check(dsn: Optional[str] = None, *, now: Optional[datetime] = None) -> int:
    """One pass. How many mails went out."""
    if not enabled():
        return 0
    now = now or datetime.now(timezone.utc)
    ensure(dsn)
    sent = 0
    for hit in failed_renders(now, dsn) + failing_stages(now, dsn):
        if not _due(hit, now, dsn) or not owner_mail.send(*mail(hit)):
            continue
        with db.connect(dsn) as conn:
            conn.execute(
                "INSERT INTO outage_alerts (key, sent_at, last_row_id) VALUES (%s, %s, %s) "
                "ON CONFLICT (key) DO UPDATE SET sent_at = EXCLUDED.sent_at, "
                "last_row_id = EXCLUDED.last_row_id", (hit["key"], now.isoformat(), hit["last"]))
        sent += 1
    return sent
