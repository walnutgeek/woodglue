"""
Operations: method calls submitted to run in the background, and their store.

An Operation is one call made through `system.submit` (see
`woodglue.apps.operation_runner` for how it runs and
`docs/adr/0006-operations-are-a-separate-short-lived-store.md` for why it is
kept apart from DAG runs). Its `state` is `running` until it finishes as
`succeeded` (with `result`), `failed` (with `error`, the JSON-RPC error object
a direct call would have returned) or `cancelled`.

`OperationStore` keeps Operations in `operations.db`. A finished Operation
expires `ttl` after finishing; a running one never does. An expired Operation
reads as absent until `delete_expired` removes it, and its id may be reused.
Reading never deletes. The store is not thread-safe: the server uses it from
its event loop only.

`Operation` and `OperationState` import no server dependencies, so clients use
them too.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel

DEFAULT_TTL = timedelta(hours=24)

MAX_WAIT_SECONDS = 15.0
"""Longest long-poll of `system.get_operation`, under the client's 20 s request timeout."""


class OperationState(StrEnum):
    running = "running"
    succeeded = "succeeded"
    failed = "failed"
    cancelled = "cancelled"


class Operation(BaseModel):
    """
    A submitted call and, once finished, its outcome. `result` is the JSON a
    direct `call` would have returned and `error` its error object; listings
    leave `result` out (see `result_bytes` for its size).
    """

    id: str
    method: str
    owner: str
    """User id of the submitter, `anonymous` when auth is disabled."""
    state: OperationState
    created_at: datetime
    finished_at: datetime | None = None
    expires_at: datetime | None = None
    result_bytes: int = 0
    """Size of the stored `result` as JSON, in bytes."""
    result: Any = None
    error: dict[str, Any] | None = None

    @property
    def finished(self) -> bool:
        return self.state != OperationState.running


class OperationConflict(Exception):
    """An `operation_id` is in use by a different call or another owner."""


def new_operation_id() -> str:
    """A random id for an Operation submitted without one."""
    return f"op_{secrets.token_hex(8)}"


def canonical_params(params: dict[str, Any]) -> str:
    """
    JSON text of `params` used to tell whether a resubmit is the same call.

    >>> canonical_params({"b": 1, "a": [2]})
    '{"a":[2],"b":1}'
    """
    return json.dumps(params, sort_keys=True, separators=(",", ":"))


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value else None


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


_COLUMNS = (
    "id, method, params, owner, state, created_at, finished_at, expires_at, "
    + "result_bytes, error"
)


class OperationStore:
    """
    Access to `operations.db`. `db_path` may be `":memory:"`, since one
    connection is kept open for the store's life.
    """

    db_path: Path | str
    ttl: timedelta
    clock: Callable[[], datetime]

    def __init__(
        self,
        db_path: Path | str,
        *,
        ttl: timedelta = DEFAULT_TTL,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self.db_path = db_path
        self.ttl = ttl
        self.clock = clock
        self._conn: sqlite3.Connection = sqlite3.connect(db_path, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS operations (
                id TEXT PRIMARY KEY,
                method TEXT NOT NULL,
                params TEXT NOT NULL,
                owner TEXT NOT NULL,
                state TEXT NOT NULL,
                created_at TEXT NOT NULL,
                finished_at TEXT,
                expires_at TEXT,
                result TEXT,
                result_bytes INTEGER NOT NULL DEFAULT 0,
                error TEXT
            );
            CREATE INDEX IF NOT EXISTS operations_owner ON operations (owner);
            CREATE INDEX IF NOT EXISTS operations_expires_at ON operations (expires_at);
            """
        )

    def close(self) -> None:
        self._conn.close()

    def _row_to_operation(self, row: sqlite3.Row) -> Operation:
        error = row["error"]
        result_text = row["result"] if "result" in row.keys() else None
        created_at = _parse(row["created_at"])
        assert created_at is not None
        return Operation(
            id=row["id"],
            method=row["method"],
            owner=row["owner"],
            state=OperationState(row["state"]),
            created_at=created_at,
            finished_at=_parse(row["finished_at"]),
            expires_at=_parse(row["expires_at"]),
            result_bytes=row["result_bytes"],
            result=json.loads(result_text) if result_text else None,
            error=json.loads(error) if error else None,
        )

    def _live_row(self, operation_id: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self._conn.execute(
            "SELECT * FROM operations WHERE id = ?", (operation_id,)
        ).fetchone()
        if row is None or (row["expires_at"] and row["expires_at"] <= _iso(self.clock())):
            return None
        return row

    def create(
        self, operation_id: str, method: str, params: dict[str, Any], owner: str
    ) -> tuple[Operation, bool]:
        """
        Record a new running Operation, or return the existing one with this id
        if it is the same call by the same owner. Returns `(operation, created)`.
        Raises `OperationConflict` if the id is in use otherwise; the message
        does not reveal the owner.
        """
        params_text = canonical_params(params)
        existing = self._live_row(operation_id)
        if existing is not None:
            same_call = (
                existing["owner"] == owner
                and existing["method"] == method
                and existing["params"] == params_text
            )
            if not same_call:
                raise OperationConflict(f"Operation id {operation_id!r} is already in use")
            return self._row_to_operation(existing), False
        # An expired row with this id may still be present until the next sweep.
        self._conn.execute("DELETE FROM operations WHERE id = ?", (operation_id,))
        self._conn.execute(
            "INSERT INTO operations (id, method, params, owner, state, created_at) "
            + "VALUES (?, ?, ?, ?, ?, ?)",
            (operation_id, method, params_text, owner, OperationState.running, _iso(self.clock())),
        )
        created = self.get(operation_id)
        assert created is not None
        return created, True

    def get(self, operation_id: str) -> Operation | None:
        """The Operation with its result, or `None` if absent or expired."""
        row = self._live_row(operation_id)
        return self._row_to_operation(row) if row else None

    def list_operations(
        self, owner: str | None = None, state: OperationState | None = None
    ) -> list[Operation]:
        """Unexpired Operations, newest first, without results. `owner=None` lists all."""
        now = _iso(self.clock())
        query = f"SELECT {_COLUMNS} FROM operations WHERE (expires_at IS NULL OR expires_at > ?)"
        args: list[Any] = [now]
        if owner is not None:
            query += " AND owner = ?"
            args.append(owner)
        if state is not None:
            query += " AND state = ?"
            args.append(str(state))
        query += " ORDER BY created_at DESC, id"
        return [self._row_to_operation(r) for r in self._conn.execute(query, args)]

    def finish(
        self,
        operation_id: str,
        state: OperationState,
        *,
        result: Any = None,
        error: dict[str, Any] | None = None,
    ) -> bool:
        """
        Record the outcome of a running Operation. `result` must be JSON-ready.
        Returns `False`, changing nothing, if it is not running, so the first
        of a cancel and a completion wins.
        """
        now = self.clock()
        result_text = json.dumps(result) if state == OperationState.succeeded else None
        cursor = self._conn.execute(
            "UPDATE operations SET state = ?, finished_at = ?, expires_at = ?, result = ?, "
            + "result_bytes = ?, error = ? WHERE id = ? AND state = ?",
            (
                str(state),
                _iso(now),
                _iso(now + self.ttl),
                result_text,
                len(result_text.encode()) if result_text else 0,
                json.dumps(error) if error is not None else None,
                operation_id,
                OperationState.running,
            ),
        )
        return cursor.rowcount > 0

    def fail_running(self, error: dict[str, Any]) -> int:
        """Mark every running Operation failed with `error`. Returns how many."""
        now = self.clock()
        cursor = self._conn.execute(
            "UPDATE operations SET state = ?, finished_at = ?, expires_at = ?, error = ? "
            + "WHERE state = ?",
            (
                OperationState.failed,
                _iso(now),
                _iso(now + self.ttl),
                json.dumps(error),
                OperationState.running,
            ),
        )
        return cursor.rowcount

    def delete(self, operation_id: str) -> bool:
        """Delete an Operation whatever its state. Returns whether it existed."""
        cursor = self._conn.execute("DELETE FROM operations WHERE id = ?", (operation_id,))
        return cursor.rowcount > 0

    def delete_expired(self) -> int:
        """Delete Operations past `expires_at`. Returns how many."""
        cursor = self._conn.execute(
            "DELETE FROM operations WHERE expires_at <= ?", (_iso(self.clock()),)
        )
        return cursor.rowcount

    def purge(self, older_than: timedelta) -> int:
        """Delete finished Operations that finished at least `older_than` ago."""
        cursor = self._conn.execute(
            "DELETE FROM operations WHERE state != ? AND finished_at <= ?",
            (OperationState.running, _iso(self.clock() - older_than)),
        )
        return cursor.rowcount
