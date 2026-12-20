"""Tests for `woodglue.operations.OperationStore`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from woodglue.operations import OperationConflict, OperationState, OperationStore


class Clock:
    def __init__(self) -> None:
        self.now: datetime = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(clock: Clock) -> OperationStore:
    return OperationStore(":memory:", ttl=timedelta(hours=1), clock=clock)


def test_create_and_finish(store: OperationStore, clock: Clock) -> None:
    op, created = store.create("op1", "ns.m", {"a": 1}, "u1")
    assert created and op.state == OperationState.running and op.expires_at is None
    clock.now += timedelta(minutes=5)
    assert store.finish("op1", OperationState.succeeded, result={"x": [1, 2]})
    done = store.get("op1")
    assert done is not None
    assert done.state == OperationState.succeeded
    assert done.result == {"x": [1, 2]}
    assert done.result_bytes == len('{"x": [1, 2]}')
    assert done.finished_at == clock.now
    assert done.expires_at == clock.now + timedelta(hours=1)


def test_first_finish_wins(store: OperationStore) -> None:
    _ = store.create("op1", "ns.m", {}, "u1")
    assert store.finish("op1", OperationState.cancelled)
    assert not store.finish("op1", OperationState.succeeded, result=1)
    op = store.get("op1")
    assert op is not None and op.state == OperationState.cancelled and op.result is None


def test_resubmit_same_call_returns_existing(store: OperationStore) -> None:
    _ = store.create("op1", "ns.m", {"a": 1, "b": 2}, "u1")
    op, created = store.create("op1", "ns.m", {"b": 2, "a": 1}, "u1")
    assert not created and op.id == "op1"


@pytest.mark.parametrize(
    ("method", "params", "owner"),
    [("ns.other", {"a": 1}, "u1"), ("ns.m", {"a": 2}, "u1"), ("ns.m", {"a": 1}, "u2")],
)
def test_resubmit_conflict_hides_owner(
    store: OperationStore, method: str, params: dict[str, int], owner: str
) -> None:
    _ = store.create("op1", "ns.m", {"a": 1}, "u1")
    with pytest.raises(OperationConflict) as info:
        _ = store.create("op1", method, params, owner)
    assert "u1" not in str(info.value)


def test_expiry_and_id_reuse(store: OperationStore, clock: Clock) -> None:
    _ = store.create("op1", "ns.m", {}, "u1")
    clock.now += timedelta(days=3)
    assert store.get("op1") is not None, "running Operations never expire"
    _ = store.finish("op1", OperationState.succeeded, result=1)
    clock.now += timedelta(hours=1)
    assert store.get("op1") is None
    assert store.list_operations() == []
    op, created = store.create("op1", "ns.other", {}, "u2")
    assert created and op.owner == "u2"


def test_delete_expired(store: OperationStore, clock: Clock) -> None:
    for i in range(3):
        _ = store.create(f"op{i}", "ns.m", {}, "u1")
    _ = store.finish("op0", OperationState.succeeded, result=None)
    _ = store.finish("op1", OperationState.failed, error={"code": -32603, "message": "x"})
    clock.now += timedelta(hours=2)
    assert store.delete_expired() == 2
    assert [o.id for o in store.list_operations()] == ["op2"]


def test_list_filters_and_omits_results(store: OperationStore, clock: Clock) -> None:
    _ = store.create("a", "ns.m", {}, "u1")
    clock.now += timedelta(seconds=1)
    _ = store.create("b", "ns.m", {}, "u2")
    clock.now += timedelta(seconds=1)
    _ = store.create("c", "ns.m", {}, "u1")
    _ = store.finish("a", OperationState.succeeded, result="big")
    assert [o.id for o in store.list_operations()] == ["c", "b", "a"]
    assert [o.id for o in store.list_operations(owner="u1")] == ["c", "a"]
    listed = store.list_operations(state=OperationState.succeeded)
    assert [o.id for o in listed] == ["a"]
    assert listed[0].result is None and listed[0].result_bytes == 5


def test_fail_running_and_purge(store: OperationStore, clock: Clock) -> None:
    _ = store.create("a", "ns.m", {}, "u1")
    _ = store.create("b", "ns.m", {}, "u1")
    _ = store.finish("a", OperationState.succeeded, result=1)
    error = {"code": -32603, "message": "Interrupted by restart"}
    assert store.fail_running(error) == 1
    b = store.get("b")
    assert b is not None and b.state == OperationState.failed and b.error == error
    _ = store.create("c", "ns.m", {}, "u1")
    clock.now += timedelta(minutes=10)
    assert store.purge(timedelta(minutes=20)) == 0
    assert store.purge(timedelta(minutes=5)) == 2
    assert [o.id for o in store.list_operations()] == ["c"]


def test_delete(store: OperationStore) -> None:
    _ = store.create("a", "ns.m", {}, "u1")
    assert store.delete("a")
    assert not store.delete("a")
