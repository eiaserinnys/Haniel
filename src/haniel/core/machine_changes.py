"""Machine history for docs/design/multi-admin.md. One serial writer per client."""

import asyncio
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

logger = logging.getLogger(__name__)
LIMIT = 5000


def record(
    runner,
    source,
    action,
    target,
    outcome="ok",
    user=None,
    *,
    reason=None,
    before_exit=False,
):
    try:
        changes = getattr(
            getattr(runner, "__dict__", {}).get("_orch_client"), "changes", None
        )
        if changes is None:
            return
        slack = source == "Slack"
        user = user or {}
        row = dict(
            entry_id=str(uuid4()),
            at=datetime.now(UTC).isoformat(),
            actor_kind="slack" if slack else "local",
            actor_name=(
                user.get("name") or user.get("username") or user.get("id") or "Unknown"
            )
            if slack
            else "Local page",
            actor_id=user.get("id") if slack else None,
            action=action,
            target=target if isinstance(target, str) else "",
            outcome=outcome,
            detail=f"{source} {reason}" if reason else source,
        )
        write = changes.append(row)
        if before_exit:
            try:
                write.result(timeout=0.2)
            except TimeoutError:
                logger.warning("Machine history write still pending at shutdown")
    except Exception:
        logger.warning("Could not queue machine history", exc_info=True)


class MachineChanges:
    def __init__(self, directory):
        self.path = directory / ".local" / "machine-changes.json"
        self.worker = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="machine-history"
        )
        self.notify = None
        self.state = None

    def _load(self):
        if self.state is not None:
            return self.state
        try:
            state = json.loads(self.path.read_text(encoding="utf8"))
            if not isinstance(state["records"], list) or not isinstance(
                state["refused"], dict
            ):
                raise ValueError
            for row in state["records"]:
                if not isinstance(row, dict) or set(row) != {
                    "at",
                    "actor_kind",
                    "actor_name",
                    "actor_id",
                    "entry_id",
                    "action",
                    "target",
                    "outcome",
                    "detail",
                }:
                    raise ValueError
                if not datetime.fromisoformat(row["at"]).tzinfo or not row["entry_id"]:
                    raise ValueError
                for key in (
                    "entry_id",
                    "actor_kind",
                    "actor_name",
                    "action",
                    "target",
                    "outcome",
                ):
                    if not isinstance(row[key], str):
                        raise ValueError
                for key in ("actor_id", "detail"):
                    if row[key] is not None and not isinstance(row[key], str):
                        raise ValueError
            for stamp in state["refused"].values():
                if not isinstance(stamp, (float, int)):
                    raise ValueError
            self.state = state
            return state
        except FileNotFoundError:
            pass
        except (ValueError, TypeError, KeyError):
            logger.warning("Setting aside damaged machine history")
            self.path.rename(self.path.with_suffix(f".{uuid4()}.bad"))
        self.state = {"records": [], "refused": {}}
        return self.state

    def _update(self, row=None, ids=()):
        try:
            state = self._load()
            rows = state["records"]
            now = time.time()
            refused = {k: v for k, v in state["refused"].items() if v > now - 3600}
            if row:
                if row["outcome"] == "refused":
                    key = json.dumps(
                        [row[k] for k in ("actor_id", "action", "target", "detail")],
                        ensure_ascii=False,
                    )
                    if key in refused:
                        return
                    refused[key] = now
                rows = [*rows, row]
                if len(rows) > LIMIT:
                    logger.warning("Dropping oldest machine history record")
                    rows = rows[-LIMIT:]
            else:
                rows = [r for r in rows if r["entry_id"] not in ids]
            new = {"records": rows, "refused": refused}
            self.path.parent.mkdir(exist_ok=True, parents=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(new, ensure_ascii=False), encoding="utf8")
            tmp.replace(self.path)
            self.state = new
            if row and self.notify:
                self.notify([row])
        except Exception:
            logger.warning("Machine history update failed", exc_info=True)

    def append(self, row):
        return self.worker.submit(self._update, row)

    def ack(self, ids):
        self.worker.submit(self._update, None, set(ids))

    def pending(self):
        return self.worker.submit(lambda: self._load()["records"])

    async def deliver(self, ws, node_id):
        queue = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def subscribe():
            self.notify = lambda rows: loop.call_soon_threadsafe(queue.put_nowait, rows)
            try:
                self.notify(self._load()["records"])
            except Exception:
                logger.warning("Machine history read failed", exc_info=True)

        self.worker.submit(subscribe)
        try:
            while True:
                rows = await queue.get()
                for i in range(0, len(rows), 100):
                    try:
                        await ws.send(
                            json.dumps(
                                dict(
                                    type="change_records",
                                    node_id=node_id,
                                    records=rows[i : i + 100],
                                ),
                                ensure_ascii=False,
                            )
                        )
                    except Exception:
                        logger.warning("Machine history send failed", exc_info=True)
        finally:
            self.worker.submit(setattr, self, "notify", None)


@dataclass
class LocalChange:
    runner: object
    source: str
    action: str
    target: str
    user: dict | None
    reason: str | None = None
    submitted: bool = False

    def finish(self, *, before_exit=False):
        if not self.submitted:
            self.submitted = True
            record(
                self.runner,
                self.source,
                self.action,
                self.target,
                "failed" if self.reason else "ok",
                self.user,
                reason=self.reason,
                before_exit=before_exit,
            )


# asyncio.to_thread carries the originating request into synchronous runner calls.
_current: ContextVar[LocalChange | None] = ContextVar("local_change", default=None)


def save_before_exit(runner):
    change = _current.get()
    if change is not None and change.runner is runner:
        change.finish(before_exit=True)


@contextmanager
def track(runner, source, action, target, user=None):
    change = LocalChange(runner, source, action, target, user)
    token = _current.set(change)
    try:
        yield change
    except Exception as exc:
        change.reason = type(exc).__name__
        raise
    finally:
        _current.reset(token)
        change.finish()


def page_change(runner, action):
    from functools import wraps

    def decorate(handler):
        @wraps(handler)
        async def call(request):
            target = request.path_params.get("name", "haniel")
            with track(runner, "/api", action, target) as change:
                response = await handler(request)
                if action in ("post_service", "post_repo", "register_service"):
                    try:
                        change.target = (await request.json()).get("name") or "haniel"
                    except (ValueError, AttributeError, RuntimeError):
                        pass
                if response.status_code >= 400:
                    change.reason = f"HTTP {response.status_code}"
                elif json.loads(response.body).get("ok") is False:
                    change.reason = "service did not start"
                return response

        return call

    return decorate
