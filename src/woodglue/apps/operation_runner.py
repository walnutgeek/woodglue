"""
Runs submitted calls as Operations (see `woodglue.operations`).

`OperationRunner.submit` takes a call the `woodglue.apps.rpc.Dispatcher` has
already resolved, checked and validated, so a submit fails exactly where a
direct call would fail before running. The call then runs as an asyncio task:
an async method on the event loop, a sync one in a worker thread. It keeps the
submitter's Caller, mount and `initiated_by`. There is no concurrency cap.

A method's error is stored as the error object a direct call returns (see
`woodglue.apps.rpc.error_object`), logged the same way.

Cancelling stops an async method's task. A sync method cannot be stopped: its
result is discarded, but its thread runs to the end with any side effects.

Operations still `running` when the runner is created (left by a stopped
server) become `failed` with "Interrupted by restart". Nothing is resumed.
`start` runs a periodic sweep deleting expired Operations; `stop` ends it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from woodglue.apps.rpc import Dispatcher, PreparedCall, error_object, serialize_result
from woodglue.operations import Operation, OperationState, OperationStore
from woodglue.rpc_errors import INTERNAL_ERROR

logger = logging.getLogger(__name__)

MAX_WAIT_SECONDS = 15.0
"""Longest long-poll in `get_operation`, under the client's 20 s request timeout."""

SWEEP_INTERVAL_SECONDS = 600.0

INTERRUPTED_ERROR: dict[str, Any] = {"code": INTERNAL_ERROR, "message": "Interrupted by restart"}


class OperationRunner:
    """
    Starts, tracks, cancels and waits on Operations held in `store`.
    `dispatcher` is set by `woodglue.apps.server.create_app`.
    """

    store: OperationStore
    dispatcher: Dispatcher | None
    sweep_interval: float

    def __init__(
        self, store: OperationStore, *, sweep_interval: float = SWEEP_INTERVAL_SECONDS
    ) -> None:
        self.store = store
        self.dispatcher = None
        self.sweep_interval = sweep_interval
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._finished: dict[str, asyncio.Event] = {}
        self._sweeper: asyncio.Task[None] | None = None
        interrupted = store.fail_running(INTERRUPTED_ERROR)
        if interrupted:
            logger.warning("Marked %d Operations interrupted by restart as failed", interrupted)

    def submit(self, call: PreparedCall, owner: str, operation_id: str) -> Operation:
        """
        Start `call` as Operation `operation_id`, or return the existing
        Operation if this id is already the same call by `owner`. Raises
        `OperationConflict` otherwise. Must run on the event loop.
        """
        op, created = self.store.create(operation_id, call.method, call.params, owner)
        if created:
            self._finished[op.id] = asyncio.Event()
            self._tasks[op.id] = asyncio.create_task(self._run(op.id, call))
        return op

    async def _run(self, operation_id: str, call: PreparedCall) -> None:
        try:
            result = await call.run(sync_in_thread=True)
            _ = self.store.finish(
                operation_id, OperationState.succeeded, result=serialize_result(result)
            )
        except asyncio.CancelledError as exc:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            # Raised by the method itself, not a cancel of this task.
            _ = self.store.finish(
                operation_id, OperationState.failed, error=error_object(exc, call.method)
            )
        except Exception as exc:
            _ = self.store.finish(
                operation_id, OperationState.failed, error=error_object(exc, call.method)
            )
        finally:
            _ = self._tasks.pop(operation_id, None)
            event = self._finished.pop(operation_id, None)
            if event is not None:
                event.set()

    def cancel(self, operation_id: str) -> None:
        """Cancel a running Operation; no-op if it has finished."""
        if self.store.finish(operation_id, OperationState.cancelled):
            task = self._tasks.get(operation_id)
            if task is not None:
                _ = task.cancel()

    async def wait(self, operation_id: str, timeout: float) -> None:
        """Return when the Operation finishes or `timeout` seconds pass."""
        event = self._finished.get(operation_id)
        if event is None or timeout <= 0:
            return
        with contextlib.suppress(TimeoutError):
            _ = await asyncio.wait_for(event.wait(), timeout)

    def start(self) -> None:
        """Start the periodic sweep of expired Operations. Must run on the event loop."""
        if self._sweeper is None:
            self._sweeper = asyncio.create_task(self._sweep_loop())

    async def stop(self) -> None:
        """
        Stop the sweep. Running Operations are left alone: if the server then
        exits, the next runner marks them interrupted.
        """
        if self._sweeper is not None:
            _ = self._sweeper.cancel()
            _ = await asyncio.gather(self._sweeper, return_exceptions=True)
            self._sweeper = None

    async def _sweep_loop(self) -> None:
        while True:
            try:
                deleted = self.store.delete_expired()
                if deleted:
                    logger.info("Deleted %d expired Operations", deleted)
            except Exception:
                logger.exception("Operation sweep failed")
            await asyncio.sleep(self.sweep_interval)
