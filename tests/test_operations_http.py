"""Operations over `/rpc`: `system.submit` and the methods that read and manage them."""

from __future__ import annotations

import asyncio
import json
import tempfile
import threading
from pathlib import Path
from typing import Any

import tornado.testing
import tornado.web
from lythonic.compose.namespace import Namespace
from typing_extensions import override

from woodglue.access import current_caller, resolve_roles
from woodglue.apps.operation_runner import OperationRunner
from woodglue.apps.server import create_app
from woodglue.apps.system_api import build_system_namespace
from woodglue.auth_store import AuthStore
from woodglue.config import AuthConfig, NamespaceEntry, WoodglueConfig, WoodglueStorageConfig
from woodglue.mount import MountContext, current_mount
from woodglue.operations import OperationStore
from woodglue.rpc_errors import CONFLICT, FORBIDDEN, INTERNAL_ERROR, METHOD_NOT_FOUND, RpcError

ROLES = {"operator": ["call reports"], "other": ["call reports"]}

runs: list[str] = []
release_sync = threading.Event()


def add(a: int, b: int) -> int:
    runs.append("add")
    return a + b


async def slow_add(a: int, b: int) -> int:
    await asyncio.sleep(0.05)
    return a + b


async def forever() -> None:
    await asyncio.sleep(3600)


def blocked() -> str:
    _ = release_sync.wait(10)
    runs.append("blocked")
    return "done"


def context() -> dict[str, Any]:
    caller = current_caller.get()
    return {"user": caller.user_id if caller else None, "mount": current_mount.get().prefix}


def reject() -> None:
    raise RpcError(-32010, "rejected", data={"why": "test"})


def crash() -> None:
    raise ValueError("secret detail")


def _namespaces() -> dict[str, tuple[Namespace, NamespaceEntry]]:
    result: dict[str, tuple[Namespace, NamespaceEntry]] = {}
    for prefix in ("reports", "billing"):
        ns = Namespace()
        for fn in (add, slow_add, forever, blocked, context, reject, crash):
            ns.register(fn, nsref=fn.__name__, tags=["api"])
        result[prefix] = (ns, NamespaceEntry(gref="unused"))
    return result


class OperationsTestCase(tornado.testing.AsyncHTTPTestCase):
    _tmp: tempfile.TemporaryDirectory[str]  # pyright: ignore[reportUninitializedInstanceVariable]
    store: AuthStore  # pyright: ignore[reportUninitializedInstanceVariable]
    runner: OperationRunner  # pyright: ignore[reportUninitializedInstanceVariable]
    tokens: dict[str, str]  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        runs.clear()
        release_sync.clear()
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.store = AuthStore(tmp / "auth.db", resolve_roles(ROLES))
        self.store.ensure_admin_token()
        self.tokens = {"admin": self.store.admin_tokens()[0]}
        for role in ("operator", "other"):
            user = self.store.create_service_user(role)
            self.store.assign_role(user.id, role)
            self.tokens[role] = self.store.create_token(user.id, "t").secret
        self.runner = OperationRunner(OperationStore(tmp / "operations.db"))
        super().setUp()

    @override
    def tearDown(self) -> None:
        release_sync.set()
        super().tearDown()
        self.runner.store.close()
        self._tmp.cleanup()

    @override
    def get_app(self) -> tornado.web.Application:
        config = WoodglueConfig(
            namespaces={},
            auth=AuthConfig(enabled=True, roles=ROLES),
            storage=WoodglueStorageConfig(auth_db=self.store.db_path),
        )
        namespaces = _namespaces()
        namespaces["system"] = (
            build_system_namespace(namespaces, None, self.store, operations=self.runner),
            NamespaceEntry(gref="builtin:system"),
        )
        mounts = {p: MountContext(p, Path(self._tmp.name)) for p in namespaces}
        return create_app(
            namespaces=namespaces,
            config=config,
            auth_store=self.store,
            mounts=mounts,
            operations=self.runner,
        )

    def rpc(self, who: str, method: str, /, **params: Any) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.tokens[who]}",
        }
        body = json.dumps({"jsonrpc": "2.0", "method": method, "params": params, "id": 1})
        resp = self.fetch("/rpc", method="POST", body=body, headers=headers)
        return json.loads(resp.body)

    def ok(self, who: str, method: str, /, **params: Any) -> Any:
        data = self.rpc(who, method, **params)
        if "error" in data:
            raise AssertionError(f"{method} failed: {data['error']}")
        return data["result"]

    def submit(self, who: str, method: str, /, **kwargs: Any) -> dict[str, Any]:
        return self.ok(who, "system.submit", method=method, **kwargs)

    def finished(self, who: str, op_id: str) -> dict[str, Any]:
        return self.ok(who, "system.get_operation", id=op_id, wait_seconds=5)

    def test_submit_and_wait_for_result(self) -> None:
        for method in ("reports.add", "reports.slow_add"):
            op = self.submit("operator", method, params={"a": 2, "b": 3})
            assert op["state"] == "running" and op["owner"] != "admin"
            done = self.finished("operator", op["id"])
            assert done["state"] == "succeeded", done
            assert done["result"] == 5
            assert done["result_bytes"] == 1
            assert done["expires_at"] is not None

    def test_positional_params(self) -> None:
        op = self.submit("operator", "reports.add", params=[4, 5])
        assert self.finished("operator", op["id"])["result"] == 9

    def test_task_keeps_caller_and_mount(self) -> None:
        op = self.submit("operator", "reports.context")
        result = self.finished("operator", op["id"])["result"]
        assert result == {"user": op["owner"], "mount": "reports"}

    def test_submit_checks_access_and_params_like_call(self) -> None:
        direct = self.rpc("operator", "billing.add", a=1, b=2)["error"]
        submitted = self.rpc(
            "operator", "system.submit", method="billing.add", params={"a": 1, "b": 2}
        )["error"]
        assert direct == submitted and direct["code"] == METHOD_NOT_FOUND
        direct = self.rpc("operator", "reports.add", a=1)["error"]
        submitted = self.rpc("operator", "system.submit", method="reports.add", params={"a": 1})[
            "error"
        ]
        assert direct == submitted
        assert self.ok("admin", "system.list_operations") == []

    def test_errors_match_direct_call(self) -> None:
        for method in ("reports.reject", "reports.crash"):
            direct = self.rpc("operator", method)["error"]
            op = self.submit("operator", method)
            done = self.finished("operator", op["id"])
            assert done["state"] == "failed"
            assert done["error"] == direct
        assert direct["code"] == INTERNAL_ERROR and "secret" not in json.dumps(direct)

    def test_resubmit_same_id_does_not_rerun(self) -> None:
        first = self.submit("operator", "reports.add", params={"a": 1, "b": 1}, operation_id="x1")
        _ = self.finished("operator", "x1")
        again = self.submit("operator", "reports.add", params={"b": 1, "a": 1}, operation_id="x1")
        assert again["id"] == first["id"] == "x1"
        assert again["state"] == "succeeded"
        assert runs == ["add"]

    def test_resubmit_conflicts(self) -> None:
        _ = self.submit("operator", "reports.add", params={"a": 1, "b": 1}, operation_id="x1")
        for who, params in (("operator", {"a": 1, "b": 2}), ("other", {"a": 1, "b": 1})):
            err = self.rpc(
                who, "system.submit", method="reports.add", params=params, operation_id="x1"
            )["error"]
            assert err["code"] == CONFLICT
            assert "operator" not in err["message"]

    def test_operations_are_private_to_owner_and_admin(self) -> None:
        op = self.submit("operator", "reports.add", params={"a": 1, "b": 1})
        _ = self.finished("operator", op["id"])
        for method in ("get_operation", "cancel_operation", "delete_operation"):
            err = self.rpc("other", f"system.{method}", id=op["id"])["error"]
            assert err["code"] == -32001, method
        assert self.ok("other", "system.list_operations") == []
        assert [o["id"] for o in self.ok("operator", "system.list_operations")] == [op["id"]]
        assert [o["id"] for o in self.ok("admin", "system.list_operations")] == [op["id"]]
        assert self.ok("admin", "system.get_operation", id=op["id"])["result"] == 2
        assert self.ok("operator", "system.delete_operation", id=op["id"]) is True
        assert self.rpc("operator", "system.get_operation", id=op["id"])["error"]["code"] == -32001

    def test_list_filters_by_state(self) -> None:
        running = self.submit("operator", "reports.forever")
        done = self.submit("operator", "reports.add", params={"a": 1, "b": 1})
        _ = self.finished("operator", done["id"])
        listed = self.ok("operator", "system.list_operations", state="running")
        assert [o["id"] for o in listed] == [running["id"]]
        assert self.rpc("operator", "system.list_operations", state="bogus")["error"]["code"] == (
            -32602
        )
        _ = self.ok("operator", "system.cancel_operation", id=running["id"])

    def test_wait_times_out_on_running(self) -> None:
        op = self.submit("operator", "reports.forever")
        got = self.ok("operator", "system.get_operation", id=op["id"], wait_seconds=0.05)
        assert got["state"] == "running"
        cancelled = self.ok("operator", "system.cancel_operation", id=op["id"])
        assert cancelled["state"] == "cancelled"
        again = self.ok("operator", "system.cancel_operation", id=op["id"])
        assert again["finished_at"] == cancelled["finished_at"]

    def test_cancel_sync_discards_result(self) -> None:
        op = self.submit("operator", "reports.blocked")
        assert self.ok("operator", "system.cancel_operation", id=op["id"])["state"] == "cancelled"
        release_sync.set()
        got = self.ok("operator", "system.get_operation", id=op["id"])
        assert got["state"] == "cancelled" and got["result"] is None

    def test_disabled_owner_does_not_stop_run(self) -> None:
        op = self.submit("operator", "reports.blocked")
        self.store.set_disabled(op["owner"], True)
        release_sync.set()
        assert self.finished("admin", op["id"])["result"] == "done"
        err = self.rpc("operator", "system.get_operation", id=op["id"])["error"]
        assert err["code"] == -32000

    def test_purge_needs_admin(self) -> None:
        op = self.submit("operator", "reports.add", params={"a": 1, "b": 1})
        _ = self.finished("operator", op["id"])
        err = self.rpc("operator", "system.purge_operations", older_than=0)["error"]
        assert err["code"] == FORBIDDEN
        assert self.ok("admin", "system.purge_operations", older_than=0) == 1

    def test_restart_fails_running_operations(self) -> None:
        op = self.submit("operator", "reports.forever")
        restarted = OperationRunner(OperationStore(self.runner.store.db_path))
        got = restarted.store.get(op["id"])
        assert got is not None and got.state == "failed"
        assert got.error == {"code": INTERNAL_ERROR, "message": "Interrupted by restart"}
        restarted.store.close()

    def test_bad_operation_id(self) -> None:
        err = self.rpc(
            "operator", "system.submit", method="reports.add", params={}, operation_id="../x"
        )["error"]
        assert err["code"] == -32602


def test_operations_disabled() -> None:
    from woodglue.access import ANONYMOUS

    system_ns = build_system_namespace({}, None)
    token = current_caller.set(ANONYMOUS)
    try:
        system_ns.get("list_operations")()
    except RpcError as exc:
        assert "disabled" in exc.message
    else:
        raise AssertionError("expected an error")
    finally:
        current_caller.reset(token)
