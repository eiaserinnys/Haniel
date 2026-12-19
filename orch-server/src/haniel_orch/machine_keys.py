"""Machine credentials and the reversible shared-token migration."""

import hashlib
import hmac
import secrets

from .event_store_rows import now_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS machine_keys (
    machine TEXT PRIMARY KEY, digest BLOB, created TEXT, first_used TEXT,
    last_auth TEXT
);
INSERT OR IGNORE INTO machine_keys(machine,last_auth) SELECT node_id,'shared' FROM nodes;
CREATE TABLE IF NOT EXISTS machine_policy (id INTEGER PRIMARY KEY, enabled INTEGER);
INSERT OR IGNORE INTO machine_policy VALUES (1,1);
"""


def digest(token):
    return hashlib.sha256(token.encode()).digest()


class MachineKeys:
    def __init__(self, db, lock):
        self.db = db
        self.lock = lock

    async def enabled(self):
        return bool(
            (
                await self.db.execute_fetchall(
                    "SELECT enabled FROM machine_policy WHERE id=1"
                )
            )[0][0]
        )

    async def authenticate(self, name, token, shared):
        async with self.lock:
            rows = await self.db.execute_fetchall(
                "SELECT digest,last_auth FROM machine_keys WHERE machine=?", (name,)
            )
            saved, last = rows[0] if rows else (None, None)
            if saved and hmac.compare_digest(saved, digest(token)):
                await self.db.execute(
                    """UPDATE machine_keys SET last_auth='own',
                       first_used=coalesce(first_used,?) WHERE machine=?""",
                    (now_iso(), name),
                )
            elif (
                last != "own"
                and hmac.compare_digest(digest(token), digest(shared))
                and await self.enabled()
            ):
                await self.db.execute(
                    """INSERT INTO machine_keys(machine,last_auth) VALUES (?,'shared')
                       ON CONFLICT(machine) DO UPDATE SET last_auth='shared'""",
                    (name,),
                )
            else:
                return False
            await self.db.commit()
            return True

    async def change(self, name, remove):
        key = None if remove else secrets.token_urlsafe(32)
        async with self.lock:
            used = await self.db.execute_fetchall(
                "SELECT 1 FROM machine_keys WHERE machine=? AND first_used IS NOT NULL",
                (name,),
            )
            await self.db.execute(
                """INSERT INTO machine_keys(machine,digest,created) VALUES (?,?,?)
                   ON CONFLICT(machine) DO UPDATE SET digest=excluded.digest,
                   created=excluded.created,first_used=NULL""",
                (name, digest(key) if key else None, now_iso() if key else None),
            )
            await self.db.execute(
                "DELETE FROM machine_keys WHERE digest IS NULL AND last_auth IS NULL"
            )
            await self.db.commit()
            return key, bool(used)

    async def switch(self, enabled):
        async with self.lock:
            await self.db.execute(
                "UPDATE machine_policy SET enabled=? WHERE id=1", (enabled,)
            )
            await self.db.commit()

    async def is_known(self, name):
        rows = await self.db.execute_fetchall(
            "SELECT 1 FROM machine_keys WHERE machine=? LIMIT 1", (name,)
        )
        return bool(rows)

    async def machines(self):
        rows = await self.db.execute_fetchall(
            "SELECT machine,last_auth,created,first_used FROM machine_keys ORDER BY machine"
        )
        return [
            dict(machine=name, last_auth=auth, created=created, first_used=first)
            for name, auth, created, first in rows
        ]
