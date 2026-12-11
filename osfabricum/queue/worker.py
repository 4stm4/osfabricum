"""Worker poll loop built on pyjobkit's SQLBackend (M4/M5).

``WorkerLoop`` is a synchronous wrapper that:
1. Accepts callable handlers (sync functions) registered per job kind.
2. Runs an *async* poll loop inside a freshly-created event loop so the
   underlying pyjobkit ``SQLBackend`` can be used without any sync/async
   bridging issues.
3. Handles M5 capability routing: jobs whose required tags are not a
   subset of the worker's tags are skipped automatically.

Usage::

    loop = WorkerLoop(backend, "my-worker", ["source.fetch"],
                      worker_tags=["arch:aarch64"])
    loop.register("source.fetch", my_handler_fn)
    loop.run(stop_event)  # blocks until stop_event is set
"""

from __future__ import annotations

import asyncio
import platform
import threading
from collections.abc import Callable

from sqlalchemy.exc import OperationalError

from osfabricum.logging import get_logger
from osfabricum.queue.backend import JobBackend, JobView

log = get_logger(__name__)

HandlerFn = Callable[[JobView], None]


def default_worker_tags() -> list[str]:
    machine = platform.machine().lower()
    arch = {"arm64": "aarch64", "amd64": "x86_64"}.get(machine, machine)
    return [f"arch:{arch}"] if arch else []


class WorkerLoop:
    """Run one job at a time and renew its lease while the handler executes.

    Each handler is a plain synchronous callable that receives a
    :class:`~osfabricum.queue.backend.JobView` and may raise an exception
    to signal failure.

    The loop is **not** re-entrant: call :meth:`run` exactly once per
    ``WorkerLoop`` instance.
    """

    def __init__(
        self,
        backend: JobBackend,
        worker_hostname: str,
        kinds: list[str],
        *,
        worker_tags: list[str] | None = None,
        poll_interval_s: float = 1.0,
        lease_ttl_s: int = 60,
    ) -> None:
        self._backend = backend
        self._worker_hostname = worker_hostname
        self._kinds = kinds
        self._worker_tags: list[str] = worker_tags or []
        self._poll_interval_s = poll_interval_s
        self._lease_ttl_s = lease_ttl_s
        self._handlers: dict[str, HandlerFn] = {}

    def register(self, kind: str, fn: HandlerFn) -> None:
        """Register a handler for *kind*.  Replaces any previous handler."""
        self._handlers[kind] = fn

    def run(self, stop: threading.Event | None = None) -> None:
        """Poll until *stop* is set.

        Creates a dedicated ``asyncio`` event loop for this invocation so
        the underlying pyjobkit async engine can operate without
        cross-loop interference.
        """
        asyncio.run(self._async_run(stop or threading.Event()))

    async def _async_run(self, stop: threading.Event) -> None:
        """Internal async poll loop."""
        kinds = list(self._handlers) if "*" in self._kinds else self._kinds
        tags = set(self._worker_tags)
        while not stop.is_set():
            await self._backend._async_expire_leases()
            job = await self._backend._async_claim_next(
                kinds, self._worker_hostname, tags, self._lease_ttl_s
            )
            if job is None:
                await asyncio.sleep(self._poll_interval_s)
                continue

            handler = self._handlers.get(job.kind)
            if handler is None:
                await self._backend._async_finish(
                    job.id, f"no handler registered for kind {job.kind!r}", claim=job
                )
                continue

            error = await self._run_handler(handler, job)
            await self._backend._async_finish(job.id, error, claim=job)

    async def _run_handler(self, handler: HandlerFn, job: JobView) -> str | None:
        task = asyncio.create_task(asyncio.to_thread(handler, job))
        # Renew early enough for another attempt if a short database lock occurs.
        interval = max(0.01, job.lease_ttl_s / 3)
        while not task.done():
            completed, _ = await asyncio.wait({task}, timeout=interval)
            if completed:
                break
            try:
                if not await self._backend._async_renew_lease(job):
                    job.lease_lost.set()
                    break
            except OperationalError as exc:
                log.warning("could not renew the lease for job %s: %s", job.id, exc)

        try:
            await task
        except Exception as exc:
            return repr(exc)
        return None
