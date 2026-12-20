"""Operations through `WoodglueClient` and `SyncWoodglueClient`."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
import tornado.testing
import tornado.web
from lythonic.compose.namespace import Namespace
from typing_extensions import override

from tests.test_sync_client import _serve_in_thread  # pyright: ignore[reportPrivateUsage]
from woodglue.apps.operation_runner import OperationRunner
from woodglue.apps.server import create_app
from woodglue.apps.system_api import build_system_namespace
from woodglue.client import (
    OperationCancelled,
    OperationPending,
    SyncWoodglueClient,
    WoodglueClient,
)
from woodglue.config import AuthConfig, NamespaceEntry, WoodglueConfig
from woodglue.hello import HelloOut
from woodglue.operations import OperationState, OperationStore
from woodglue.rpc_errors import NotFound

calls: list[str] = []


async def slow_hello(name: str, delay: float = 0.3) -> HelloOut:
    calls.append(name)
    await asyncio.sleep(delay)
    return HelloOut(eman=name[::-1], ega=len(name))


def lookup(key: str) -> str:
    raise NotFound(f"no {key}", data={"key": key})


async def forever() -> None:
    await asyncio.sleep(3600)


def _make_app() -> tornado.web.Application:
    ns = Namespace()
    for fn in (slow_hello, lookup, forever):
        ns.register(fn, nsref=fn.__name__, tags=["api"])
    namespaces = {"test": (ns, NamespaceEntry(gref="unused"))}
    runner = OperationRunner(OperationStore(":memory:"))
    namespaces["system"] = (
        build_system_namespace(namespaces, None, operations=runner),
        NamespaceEntry(gref="builtin:system"),
    )
    config = WoodglueConfig(namespaces={}, auth=AuthConfig(enabled=False))
    return create_app(namespaces=namespaces, config=config, operations=runner)


class TestClientOperations(tornado.testing.AsyncHTTPTestCase):
    @override
    def get_app(self) -> tornado.web.Application:
        calls.clear()
        return _make_app()

    def client(self) -> WoodglueClient:
        return WoodglueClient(self.get_url(""), data_dir=Path("/nonexistent"))

    @tornado.testing.gen_test
    async def test_slow_call_completes_over_several_polls(self) -> None:
        client = self.client()
        op = await client.submit("test.slow_hello", name="abc")
        assert op.state == OperationState.running
        with patch("woodglue.client._POLL_SECONDS", 0.05):
            result = await client.wait(op.id)
        assert isinstance(result, HelloOut) and (result.eman, result.ega) == ("cba", 3)

    @tornado.testing.gen_test
    async def test_result_readable_later(self) -> None:
        client = self.client()
        op = await client.submit("test.slow_hello", name="ab", delay=0)
        _ = await client.wait(op.id)
        later = await client.get_operation(op.id)
        assert later.state == OperationState.succeeded
        assert later.result["eman"] == "ba"
        again = await client.wait(op.id)
        assert isinstance(again, HelloOut) and again.ega == 2

    @tornado.testing.gen_test
    async def test_resubmit_does_not_rerun(self) -> None:
        client = self.client()
        first = await client.submit("test.slow_hello", operation_id="job-1", name="x", delay=0)
        again = await client.submit("test.slow_hello", operation_id="job-1", name="x", delay=0)
        assert first.id == again.id == "job-1"
        _ = await client.wait("job-1")
        assert calls == ["x"]

    @tornado.testing.gen_test
    async def test_wait_raises_stored_error(self) -> None:
        client = self.client()
        op = await client.submit("test.lookup", key="AAPL")
        with pytest.raises(NotFound) as info:
            _ = await client.wait(op.id)
        assert info.value.data == {"key": "AAPL"}

    @tornado.testing.gen_test
    async def test_wait_timeout_and_cancel(self) -> None:
        client = self.client()
        op = await client.submit("test.forever")
        with pytest.raises(OperationPending):
            _ = await client.wait(op.id, timeout=0.05)
        _ = await client.call("system.cancel_operation", id=op.id)
        with pytest.raises(OperationCancelled):
            _ = await client.wait(op.id)


@pytest.fixture(scope="module")
def server_url() -> Iterator[str]:
    yield from _serve_in_thread(_make_app)


def test_sync_client_submit_and_wait(server_url: str) -> None:
    with SyncWoodglueClient(server_url, data_dir=Path("/nonexistent")) as client:
        op = client.submit("test.slow_hello", name="sync", delay=0.05)
        result = client.wait(op.id)
        assert isinstance(result, HelloOut) and result.eman == "cnys"
        assert client.get_operation(op.id).state == OperationState.succeeded
