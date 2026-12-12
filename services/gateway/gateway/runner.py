"""In-process queue drainers: one `Drainer` per queue in `config.QUEUES`, owned by the server.

Jobs live in Postgres, so a restart loses nothing: the stale-heartbeat requeue hands a killed
job to the next claim. A drainer runs a small pool (WORKER_CONCURRENCY jobs at once, at most one
memory-heavy module among them) until its queue is empty, then goes idle. It is kicked after jobs
are enqueued, once at startup, and every PERIODIC_KICK_S to pick up retries and stale jobs.
"""
from __future__ import annotations

import asyncio
import logging
import os
import socket
from collections.abc import Iterable
from contextlib import suppress

from sherlock_core import config
from sherlock_core.jobs import drain
from sherlock_core.store import get_store

log = logging.getLogger("sherlock.gateway.runner")

# How long a drain keeps polling for retries that are waiting out their backoff.
LINGER_S = 90.0
# On shutdown, give the in-flight jobs this long to finish before cancelling them (each is handed back).
SHUTDOWN_GRACE_S = 10.0
PERIODIC_KICK_S = 30.0


class Drainer:
    """Owns the single drain loop (a pool of up to WORKER_CONCURRENCY jobs) of one queue."""

    def __init__(self, queue: str) -> None:
        self.queue = queue
        self.worker_id = f"{queue}-{socket.gethostname()}-{os.getpid()}"
        self.task: asyncio.Task | None = None
        self.stopping = False
        self._again = False

    @property
    def busy(self) -> bool:
        return self.task is not None and not self.task.done()

    def kick(self) -> bool:
        """Start the drain loop unless one is running. True when a new loop was started."""
        if self.stopping:
            return False
        if self.busy:
            self._again = True  # a job may have been queued after the loop's last claim
            return False
        self.task = asyncio.create_task(self._run(), name=f"drain-{self.queue}")
        return True

    async def _run(self) -> None:
        try:
            store = get_store()
            while not self.stopping:
                self._again = False
                n = await drain(self.queue, store, self.worker_id,
                                should_stop=lambda: self.stopping, linger_s=LINGER_S)
                log.info("drain finished", extra={"queue": self.queue, "jobs": n})
                if not self._again:
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("drain loop crashed")

    async def stop(self) -> None:
        self.stopping = True  # stop claiming
        if not self.busy:
            return
        assert self.task is not None
        _, pending = await asyncio.wait({self.task}, timeout=SHUTDOWN_GRACE_S)
        if pending:
            self.task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self.task


class Runner:
    """All drainers of this process plus the periodic kick."""

    def __init__(self, queues: Iterable[str] | None = None, *, periodic_s: float = PERIODIC_KICK_S) -> None:
        names = [config.QUEUE_PREFIX + q for q in (config.QUEUES if queues is None else queues)]
        self.drainers = {q: Drainer(q) for q in names}
        self.periodic_s = periodic_s
        self._ticker: asyncio.Task | None = None

    def start(self) -> None:
        """Drain what is already waiting, then keep kicking every `periodic_s`."""
        self.kick()
        self._ticker = asyncio.create_task(self._tick(), name="drain-ticker")

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(self.periodic_s)
            self.kick()

    def kick(self, queues: Iterable[str] | None = None) -> list[str]:
        """Kick the named queues (all when None; unknown names are ignored). Returns those started."""
        wanted = set(self.drainers) if queues is None else set(queues) & set(self.drainers)
        return sorted(q for q in wanted if self.drainers[q].kick())

    def status(self) -> dict[str, bool]:
        """Queue name (without the prefix) -> busy."""
        return {q.removeprefix(config.QUEUE_PREFIX): d.busy for q, d in self.drainers.items()}

    async def stop(self) -> None:
        if self._ticker is not None:
            self._ticker.cancel()
            with suppress(asyncio.CancelledError):
                await self._ticker
            self._ticker = None
        await asyncio.gather(*(d.stop() for d in self.drainers.values()))
