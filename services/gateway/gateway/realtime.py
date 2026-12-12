"""Live updates: Postgres `LISTEN sherlock_changes` -> in-process broker -> Server-Sent Events.

One async connection per process listens for the tiny notifications the database triggers send
(`{table, type, id, case_id}`). The broker fans them out to subscribers (one per open `/events`
stream) through bounded queues that drop their oldest entry when a client is too slow. The row
itself is loaded from the store when an event is sent, never taken from the notification.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import psycopg
from sherlock_core.store import Store

log = logging.getLogger("sherlock.gateway.realtime")

CHANNEL = "sherlock_changes"
TABLES = ("cases", "raw_findings", "correlations", "jobs", "entities")
LIST_TABLES = frozenset({"cases", "jobs", "correlations"})
QUEUE_SIZE = 256
PING_S = 25.0
BACKOFF_MIN_S = 1.0
BACKOFF_MAX_S = 30.0
OWNER_TTL_S = 60.0
OWNER_CACHE_MAX = 5000

Row = dict[str, Any]


@dataclass(frozen=True)
class Change:
    table: str
    type: str          # INSERT | UPDATE | DELETE
    id: str
    case_id: str | None


def parse_change(payload: str) -> Change | None:
    try:
        d = json.loads(payload)
        table, typ, id_ = d["table"], d["type"], d["id"]
    except (ValueError, KeyError, TypeError):
        return None
    if table not in TABLES or typ not in ("INSERT", "UPDATE", "DELETE") or not id_:
        return None
    case_id = d.get("case_id")
    return Change(table, typ, str(id_), str(case_id) if case_id else None)


@dataclass(eq=False)
class Subscription:
    """What one stream may see: one case (`case_id`), or the caller's case list (`case_id` None)."""
    user_id: str
    case_id: str | None = None
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=QUEUE_SIZE))
    dropped: int = 0

    def put(self, item: Any) -> None:
        """Never blocks: when the queue is full the oldest entry makes room."""
        while True:
            try:
                self.queue.put_nowait(item)
                return
            except asyncio.QueueFull:
                with contextlib.suppress(asyncio.QueueEmpty):
                    self.queue.get_nowait()
                    self.dropped += 1


class Broker:
    def __init__(self, load_row: Callable[[Change], Awaitable[Row | None]],
                 case_owner: Callable[[str], Awaitable[str | None]]):
        self._load_row = load_row
        self._case_owner = case_owner
        self._subs: set[Subscription] = set()
        self._owners: dict[str, tuple[float, str | None]] = {}
        self.closed = False

    def subscribe(self, user_id: str, case_id: str | None = None) -> Subscription:
        sub = Subscription(user_id=user_id, case_id=case_id)
        if self.closed:
            sub.put(None)
        self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        self._subs.discard(sub)

    @property
    def subscribers(self) -> int:
        return len(self._subs)

    def close(self) -> None:
        """Tell every stream to finish (server shutdown)."""
        self.closed = True
        for sub in list(self._subs):
            sub.put(None)

    async def _owner(self, case_id: str, change: Change) -> str | None:
        now = time.monotonic()
        hit = self._owners.get(case_id)
        if hit and (hit[0] > now or (change.table == "cases" and change.type == "DELETE")):
            return hit[1]
        if change.table == "cases" and change.type == "DELETE":
            return None                          # the row is gone and the owner was never cached
        owner = await self._case_owner(case_id)
        if len(self._owners) >= OWNER_CACHE_MAX:
            self._owners.clear()
        self._owners[case_id] = (now + OWNER_TTL_S, owner)
        return owner

    async def publish(self, change: Change) -> None:
        """Deliver one change to every subscriber that may see it."""
        case_id = change.case_id
        if not case_id or not self._subs:
            return
        case_subs = [s for s in self._subs if s.case_id == case_id]
        list_subs: list[Subscription] = []
        if change.table in LIST_TABLES:
            wanted = [s for s in self._subs if s.case_id is None]
            if wanted:
                owner = await self._owner(case_id, change)
                list_subs = [s for s in wanted if owner is not None and s.user_id == owner]
        if not case_subs and not list_subs:
            return
        row: Row | None = None
        if change.type != "DELETE" and case_subs:
            row = await self._load_row(change)
            if row is None:         # deleted again before we got to it: its DELETE event follows
                case_subs = []
        base = {"table": change.table, "type": change.type, "id": change.id}
        for s in case_subs:
            s.put(json.dumps({**base, "row": row}, default=str))
        for s in list_subs:
            s.put(json.dumps({**base, "row": None}))     # the list view only refetches


def make_broker(get_store: Callable[[], Store]) -> Broker:
    """A broker that reads rows and case owners from the store (in a thread: the store is sync)."""
    def load_row_sync(c: Change) -> Row | None:
        store = get_store()
        if c.table == "cases":
            return store.get_case(c.id)
        if c.table == "raw_findings":
            return store.get_finding(c.id)
        if c.table == "correlations":
            return store.get_correlation(c.id)
        if c.table == "jobs":
            return store.get_job(c.id)
        if c.table == "entities" and c.case_id:
            return next((e for e in store.list_entities(c.case_id) if str(e.get("id")) == c.id), None)
        return None

    def owner_sync(case_id: str) -> str | None:
        case = get_store().get_case(case_id)
        return str(case["owner_id"]) if case and case.get("owner_id") else None

    async def load_row(c: Change) -> Row | None:
        return await asyncio.to_thread(load_row_sync, c)

    async def owner(case_id: str) -> str | None:
        return await asyncio.to_thread(owner_sync, case_id)

    return Broker(load_row, owner)


async def listen(dsn: str, broker: Broker, stop: asyncio.Event) -> None:
    """Keep one LISTEN connection alive until `stop` is set; reconnects with backoff."""
    delay = BACKOFF_MIN_S
    while not stop.is_set():
        try:
            async with await psycopg.AsyncConnection.connect(
                    dsn, autocommit=True, keepalives=1, keepalives_idle=30) as conn:
                await conn.execute(f"LISTEN {CHANNEL}")
                log.info("listening for database changes")
                delay = BACKOFF_MIN_S
                while not stop.is_set():
                    # the generator ends after 1 s without a notification, so `stop` is re-checked
                    async for note in conn.notifies(timeout=1.0):
                        change = parse_change(note.payload)
                        if change is not None:
                            try:
                                await broker.publish(change)
                            except Exception:
                                log.exception("could not publish a change")
                        if stop.is_set():
                            break
            if stop.is_set():
                return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if stop.is_set():
                return
            log.warning("change listener lost its connection (%s); retrying in %.0fs", type(e).__name__, delay)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=delay)
        delay = min(delay * 2, BACKOFF_MAX_S)


class Listener:
    """Owns the LISTEN task for the lifespan."""

    def __init__(self, dsn: str, broker: Broker):
        self.dsn, self.broker = dsn, broker
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(listen(self.dsn, self.broker, self._stop), name="pg-listen")

    async def stop(self) -> None:
        self._stop.set()
        self.broker.close()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task


async def sse_stream(broker: Broker, sub: Subscription, is_disconnected: Callable[[], Awaitable[bool]],
                     *, ping_s: float = PING_S) -> AsyncIterator[str]:
    """The body of `GET /events`: events as they come, a `: ping` comment while idle."""
    try:
        yield ": connected\n\n"
        while True:
            try:
                item = await asyncio.wait_for(sub.queue.get(), timeout=ping_s)
            except TimeoutError:
                if await is_disconnected():
                    return
                yield ": ping\n\n"
                continue
            if item is None:
                return
            yield f"data: {item}\n\n"
    finally:
        broker.unsubscribe(sub)
