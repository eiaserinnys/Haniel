"""Copy retained Haniel change records to the Soulstream audit log."""

import asyncio
import json
import logging
from datetime import UTC, datetime
from ipaddress import ip_address
from urllib.parse import urlsplit

import httpx

from .event_store import EventStore

logger = logging.getLogger(__name__)
BATCH_SIZE = 500
POLL_SECONDS = 10
MAX_RETRY_SECONDS = 300


def _entry(row):
    outcome = row["outcome"]
    entry_type = "change"
    if outcome == "refused":
        entry_type = "refused"
    elif row["action"] == "sign_in":
        entry_type = "sign_in"

    # The ingest API uses a shared result vocabulary across audit sources.
    result = {"refused": "refused", "failed": "failed", "skipped": "failed"}.get(
        outcome, "allowed"
    )
    actor = {"kind": row["actor_kind"], "name": row["actor_name"]}
    if row["source"] != "machine" and row["actor_id"] is not None:
        actor["user_id"] = row["actor_id"]
    entry = {
        "entry_id": row["entry_id"],
        "occurred_at": row["at"],
        "entry_type": entry_type,
        "action": row["action"],
        "result": result,
        "actor": actor,
        "target": row["target"],
    }
    if row["reported_by"]:
        entry["reported_by"] = json.loads(row["reported_by"])
    if row["node_id"] is not None:
        entry["node_id"] = row["node_id"]
    detail = row["detail"]
    if outcome in {"enabled", "disabled", "issued", "removed", "superseded"}:
        detail = f"outcome={outcome}: {detail}" if detail else f"outcome={outcome}"
    if detail is not None:
        entry["detail"] = detail[:512]
    return entry


class AuditCopyStore:
    def __init__(self, store: EventStore):
        self._store = store

    async def audit_copy_batch(self, limit):
        db = self._store._db
        async with self._store._mutation_lock:
            async with db.execute(
                """SELECT rowid,* FROM change_records
                WHERE rowid > COALESCE((SELECT watermark FROM audit_copy_checkpoint), 0)
                ORDER BY rowid LIMIT ?""",
                (limit,),
            ) as cursor:
                names = [col[0] for col in cursor.description]
                rows = [dict(zip(names, row)) for row in await cursor.fetchall()]
            if rows:
                # Reserve the batch's rowids before sending. Retention may delete
                # these rows while the request is in flight, and SQLite can reuse them.
                try:
                    await db.execute(
                        """INSERT INTO audit_copy_checkpoint VALUES (1, 0, ?, NULL)
                        ON CONFLICT(singleton) DO UPDATE SET
                          reserved_rowid = MAX(reserved_rowid, excluded.reserved_rowid)""",
                        (rows[-1]["rowid"],),
                    )
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
        return rows

    async def acknowledge_audit_copy(self, watermark):
        db = self._store._db
        async with self._store._mutation_lock:
            try:
                await db.execute(
                    """UPDATE audit_copy_checkpoint SET watermark=?, last_success_at=?
                    WHERE singleton=1""",
                    (watermark, datetime.now(UTC).isoformat()),
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    async def audit_copy_status(self):
        [(pending, last_success_at)] = await self._store._db.execute_fetchall(
            """SELECT COUNT(*), (SELECT last_success_at FROM audit_copy_checkpoint)
            FROM change_records
            WHERE rowid > COALESCE((SELECT watermark FROM audit_copy_checkpoint), 0)"""
        )
        return {"pending": pending, "last_success_at": last_success_at}


class AuditCopySender:
    def __init__(self, store: AuditCopyStore, url: str, client_id: str, secret: str):
        self._store = store
        url, client_id, secret = url.strip(), client_id.strip(), secret.strip()
        self.configured = bool(url and client_id and secret)
        if not self.configured and (url or client_id or secret):
            logger.warning("Audit copy is disabled because its configuration is incomplete")
        if self.configured and url.lower().startswith("http://"):
            try:
                host = urlsplit(url).hostname
                loopback = host == "localhost" or ip_address(host).is_loopback
            except ValueError:
                loopback = False
            if not loopback:
                logger.warning("Audit copy uses HTTP for a non-loopback destination")
        self._url = f"{url.rstrip('/')}/api/audit/ingest"
        self._auth = httpx.BasicAuth(client_id, secret)
        self._task: asyncio.Task | None = None

    def start(self):
        if self.configured and self._task is None:
            self._task = asyncio.create_task(self._run(), name="audit-copy-sender")

    async def stop(self):
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self):
        retry_delay = POLL_SECONDS
        async with httpx.AsyncClient(timeout=10) as client:
            while True:
                try:
                    sent = await self.send_batch(client)
                except Exception as exc:
                    # Avoid logging URLs, credentials or arbitrary response bodies.
                    logger.warning("Audit copy failed (%s); retrying", type(exc).__name__)
                    sent = None

                if sent is None:
                    await asyncio.sleep(retry_delay)
                    retry_delay = min(retry_delay * 2, MAX_RETRY_SECONDS)
                else:
                    retry_delay = POLL_SECONDS
                    if sent < BATCH_SIZE:
                        await asyncio.sleep(POLL_SECONDS)

    async def send_batch(self, client: httpx.AsyncClient) -> int | None:
        """Return the acknowledged row count, or None for a retryable response."""
        if not self.configured:
            return 0
        rows = await self._store.audit_copy_batch(BATCH_SIZE)
        if not rows:
            return 0
        response = await client.post(
            self._url, auth=self._auth, json={"entries": [_entry(row) for row in rows]},
            follow_redirects=False,
        )
        if response.status_code != 200:
            logger.warning("Audit copy returned HTTP %d; retrying", response.status_code)
            return None
        rejected = response.json()["rejected"]
        if not isinstance(rejected, list):
            raise ValueError("Invalid audit ingest response")
        for row in rejected:
            logger.warning(
                "Soulstream rejected audit entry %r: %r",
                row.get("entry_id"), row.get("reason"),
            )
        await self._store.acknowledge_audit_copy(rows[-1]["rowid"])
        return len(rows)
