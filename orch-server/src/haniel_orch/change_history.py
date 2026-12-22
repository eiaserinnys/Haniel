"""Append-only change records. The only removal is age-based retention."""

import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

logger = logging.getLogger(__name__)

_REFUSAL_DEDUP_WINDOW = timedelta(hours=1)
_REFUSAL_CACHE_LIMIT = 256

SCHEMA = """
CREATE TABLE IF NOT EXISTS change_records (
    entry_id TEXT NOT NULL, at TEXT NOT NULL, node_id TEXT, source TEXT NOT NULL,
    actor_kind TEXT NOT NULL, actor_name TEXT NOT NULL, actor_id TEXT,
    reported_approved_by TEXT, reported_by TEXT,
    action TEXT NOT NULL, target TEXT NOT NULL, outcome TEXT NOT NULL, detail TEXT,
    UNIQUE(source, node_id, entry_id)
);
CREATE INDEX IF NOT EXISTS change_records_time ON change_records(at);
CREATE TABLE IF NOT EXISTS audit_copy_checkpoint (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    watermark INTEGER NOT NULL,
    reserved_rowid INTEGER NOT NULL,
    last_success_at TEXT
);
"""


@dataclass(frozen=True)
class Actor:
    kind: str
    name: str
    user_id: str | None = None


AUTOMATIC = Actor("automatic", "Automatic update")
KEYLESS = Actor("keyless", "No key")
APPROVE = Actor("approve_key", "Approval key")
READ = Actor("read_key", "Read key")
UNKNOWN = Actor("unknown", "Unknown")


def actor_for(request):
    return getattr(request.state, "actor", KEYLESS)


class ChangeHistory:
    def __init__(self, store, days=365, secrets=()):
        self._store = store
        self._days = days
        self._secrets = tuple(s for s in secrets if s)
        self._recent_refusals: dict[
            tuple[str | None, str, str, str, str | None], datetime
        ] = {}

    def _is_recent_refusal(self, key, now):
        seen_at = self._recent_refusals.get(key)
        return seen_at is not None and timedelta(0) <= (now - seen_at) < _REFUSAL_DEDUP_WINDOW

    def _remember_refusal(self, key, seen_at, now):
        self._recent_refusals[key] = seen_at
        if len(self._recent_refusals) > _REFUSAL_CACHE_LIMIT:
            cutoff = now - _REFUSAL_DEDUP_WINDOW
            self._recent_refusals = {
                k: ts for k, ts in self._recent_refusals.items() if ts > cutoff
            }
            while len(self._recent_refusals) > _REFUSAL_CACHE_LIMIT:
                self._recent_refusals.pop(next(iter(self._recent_refusals)))

    def _clean(self, value, limit=256, extra=None, *, identifier=False):
        if not isinstance(value, str):
            return None
        for key in (*self._secrets, extra):
            if key and (value == key or len(key) >= 8):
                value = value.replace(key, "[redacted]")
        # Machine keys are generated with secrets.token_urlsafe(32). The hub
        # retains only their digests after issuance.
        if not identifier:
            value = re.sub(r"(?<![\w-])[A-Za-z0-9_-]{43}(?![\w-])", "[redacted]", value)
        return value[:limit]

    async def append(
        self,
        actor,
        action,
        target,
        outcome,
        *,
        node_id=None,
        body=None,
        detail=None,
        entry_id=None,
        at=None,
        machine_key=None,
    ):
        """Return success for committed rows and replays, never ACK a failed write."""
        try:
            now = datetime.now(UTC)
            source = "machine" if at is not None else "hub"
            when = (at or now).astimezone(UTC).isoformat(timespec="microseconds")
            body = body if isinstance(body, dict) else {}
            report = body.get("reported_by")
            reported = {
                k: self._clean(report[k])
                for k in ("agent", "session", "person")
                if isinstance(report, dict) and isinstance(report.get(k), str)
            }
            node_id = self._clean(node_id, 512, machine_key, identifier=True)
            target = self._clean(target, 512, machine_key)
            if source == "machine":
                action = self._clean(action, 128, machine_key)
                outcome = self._clean(outcome, 128, machine_key)
                actor = Actor(
                    self._clean(actor.kind, 64, machine_key),
                    self._clean(actor.name, 320, machine_key),
                    self._clean(actor.user_id, 320, machine_key),
                )
            detail = self._clean(detail, 512, machine_key)
            refusal_key = (
                (node_id, action, target, actor.kind, detail)
                if source == "hub" and outcome == "refused"
                else None
            )
            if refusal_key is not None and self._is_recent_refusal(refusal_key, now):
                return True
            db = self._store._db
            async with self._store._mutation_lock:
                if refusal_key is not None:
                    if self._is_recent_refusal(refusal_key, now):
                        return True
                    recent = await db.execute_fetchall(
                        """SELECT at FROM change_records WHERE source='hub'
                        AND node_id IS ? AND action=? AND target=? AND actor_kind=?
                        AND detail IS ? AND outcome='refused' AND at>?
                        ORDER BY at DESC LIMIT 1""",
                        (
                            node_id,
                            action,
                            target,
                            actor.kind,
                            detail,
                            (now - _REFUSAL_DEDUP_WINDOW).isoformat(
                                timespec="microseconds"
                            ),
                        ),
                    )
                    if recent:
                        self._remember_refusal(
                            refusal_key, datetime.fromisoformat(recent[0][0]), now
                        )
                        return True
                try:
                    await db.execute(
                        """INSERT INTO change_records
                        (rowid,entry_id,at,node_id,source,actor_kind,actor_name,actor_id,
                         reported_approved_by,reported_by,action,target,outcome,detail)
                        VALUES (
                            (SELECT MAX(COALESCE(MAX(rowid), 0), COALESCE(
                                (SELECT reserved_rowid FROM audit_copy_checkpoint), 0
                            )) + 1 FROM change_records),
                            ?,?,?,?,?,?,?,?,?,?,?,?,?
                        )
                        ON CONFLICT(source,node_id,entry_id) DO NOTHING""",
                        (
                            self._clean(entry_id, 512, machine_key, identifier=True)
                            or uuid4().hex,
                            when,
                            node_id,
                            source,
                            actor.kind,
                            actor.name,
                            actor.user_id,
                            self._clean(body.get("approved_by")),
                            json.dumps(reported, ensure_ascii=False)
                            if reported
                            else None,
                            action,
                            target,
                            outcome,
                            detail,
                        ),
                    )
                    await db.commit()
                    if refusal_key is not None:
                        self._remember_refusal(refusal_key, now, now)
                except Exception:
                    await db.rollback()
                    raise
            return True
        except Exception:
            logger.exception("Could not append change record")
            return False

    async def sweep(self):
        try:
            cutoff = datetime.now(UTC) - timedelta(days=self._days)
            async with self._store._mutation_lock:
                db = self._store._db
                try:
                    await db.execute(
                        "DELETE FROM change_records WHERE at < ?",
                        (cutoff.isoformat(timespec="microseconds"),),
                    )
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
        except Exception:
            logger.exception("Could not expire change records")

    async def read(self, limit=50, before=None, node_id=None):
        clauses, args = [], []
        if node_id is not None:
            clauses.append("node_id=?")
            args.append(node_id)
        if before:
            timestamp, sep, position = before.partition("|")
            timestamp = datetime.fromisoformat(timestamp)
            if timestamp.tzinfo is None:
                raise ValueError("before requires a timezone")
            timestamp = timestamp.astimezone(UTC)
            clauses.append("(at,rowid)<(?,?)")
            args.extend(
                [
                    timestamp.isoformat(timespec="microseconds"),
                    int(position) if sep else 0,
                ]
            )
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        async with self._store._db.execute(
            "SELECT rowid,* FROM change_records"
            + where
            + " ORDER BY at DESC,rowid DESC LIMIT ?",
            (*args, limit),
        ) as cursor:
            names = [col[0] for col in cursor.description]
            rows = [dict(zip(names, row)) for row in await cursor.fetchall()]
        for row in rows:
            row["cursor"] = f"{row['at']}|{row.pop('rowid')}"
            if row["reported_by"]:
                row["reported_by"] = json.loads(row["reported_by"])
        return rows
