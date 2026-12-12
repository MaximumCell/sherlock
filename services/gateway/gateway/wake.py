"""Kick the in-process queue drainers after jobs were enqueued.

The runner (see runner.py) is started by the app's lifespan and registered here. Kicking is
best effort and never raises: a drainer that is already busy simply loops once more, and the
periodic kick catches anything missed.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable

from gateway.runner import Runner

log = logging.getLogger("sherlock.gateway.wake")

Waker = Callable[[Iterable[str]], Awaitable[None]]

_runner: Runner | None = None


def set_runner(runner: Runner | None) -> None:
    global _runner
    _runner = runner


def get_runner() -> Runner | None:
    return _runner


async def kick_workers(queues: Iterable[str]) -> None:
    """Kick the drainers of these queues. Never raises."""
    runner = _runner
    if runner is None:
        return
    try:
        started = runner.kick(queues)
        if started:
            log.info("drainers started", extra={"queues": started})
    except Exception:
        log.warning("could not kick the drainers", exc_info=True)


def get_waker() -> Waker:
    """Dependency so tests can record kicks instead of running jobs."""
    return kick_workers
