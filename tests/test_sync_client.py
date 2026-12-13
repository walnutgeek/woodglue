"""
Tests for `woodglue.client.SyncWoodglueClient`.

The server runs on its own loop in a background thread, since a blocking call
from a thread that also runs the server's loop would deadlock it.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from typing import Any

import pytest
import tornado.web
from tornado.httpserver import HTTPServer
from tornado.ioloop import IOLoop
from tornado.testing import bind_unused_port

from tests.test_client import _make_namespaces  # pyright: ignore[reportPrivateUsage]
from woodglue.apps.server import create_app
from woodglue.config import AuthConfig, NamespaceEntry, WoodglueConfig


def _serve_in_thread(make_app: Any) -> Iterator[str]:
    """Run the app built by `make_app()` on a loop in a daemon thread; yield its base URL."""
    sock, port = bind_unused_port()
    ioloop = IOLoop(make_current=False)
    started = threading.Event()

    def run() -> None:
        async def start() -> None:
            HTTPServer(make_app()).add_sockets([sock])
            started.set()

        ioloop.add_callback(start)
        ioloop.start()
        ioloop.close(all_fds=True)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    started.wait()
    yield f"http://127.0.0.1:{port}"
    ioloop.add_callback(ioloop.stop)
    thread.join()


@pytest.fixture(scope="module")
def server_url() -> Iterator[str]:
    def make_app() -> tornado.web.Application:
        config = WoodglueConfig(
            namespaces={"test": NamespaceEntry(gref="unused")}, auth=AuthConfig(enabled=False)
        )
        return create_app(namespaces=_make_namespaces(), config=config)

    yield from _serve_in_thread(make_app)


def test_call_from_sync_code(server_url: str) -> None:
    from woodglue.client import SyncWoodglueClient

    with SyncWoodglueClient(server_url, token="t") as client:
        assert client.call("test.hello", name="World") == 5


async def test_call_from_running_loop(server_url: str) -> None:
    from woodglue.client import SyncWoodglueClient

    with SyncWoodglueClient(server_url, token="t") as client:
        assert client.call("test.hello", name="World") == 5


def test_server_error_raised_as_async_client_does(server_url: str) -> None:
    from woodglue.client import SyncWoodglueClient, WoodglueClient
    from woodglue.rpc_errors import NotFound, WoodglueRpcError

    async def async_error() -> BaseException:
        try:
            await WoodglueClient(server_url, token="t").call("test.lookup", key="AAPL")
        except WoodglueRpcError as e:
            return e
        raise AssertionError("Expected NotFound")

    expected = asyncio.run(async_error())
    with SyncWoodglueClient(server_url, token="t") as client:
        try:
            client.call("test.lookup", key="AAPL")
            raise AssertionError("Expected NotFound")
        except NotFound as e:
            assert type(e) is type(expected)
            assert isinstance(e, WoodglueRpcError)
            assert (e.code, e.message, e.data) == (-32001, "no AAPL", {"key": "AAPL"})


def test_typed_returns(server_url: str) -> None:
    from woodglue.client import SyncWoodglueClient
    from woodglue.hello import HelloOut

    with SyncWoodglueClient(server_url, token="t") as client:
        client.load_spec(strict=True)
        result = client.call("test.list_hello", names=["ab", "cd"])
        assert [(r.eman, r.ega) for r in result] == [("ba", 0), ("dc", 1)]
        assert all(isinstance(r, HelloOut) for r in result)
        explicit = client.call("test.release_day", return_type=str)
        assert explicit == "2026-12-13"


def test_spec_fetched_once_across_calls() -> None:
    from tests.test_client import (
        _stub_spec,  # pyright: ignore[reportPrivateUsage]
        _StubRpcHandler,  # pyright: ignore[reportPrivateUsage]
        _StubSpecHandler,  # pyright: ignore[reportPrivateUsage]
    )
    from woodglue.client import SyncWoodglueClient
    from woodglue.hello import HelloOut

    spec_fetches: list[int] = []

    def make_app() -> tornado.web.Application:
        return tornado.web.Application(
            [(r"/rpc", _StubRpcHandler), (r"/docs/openapi.json", _StubSpecHandler)],
            spec=_stub_spec("list[woodglue.hello:HelloOut]"),
            spec_fetches=spec_fetches,
        )

    for url in _serve_in_thread(make_app):
        with SyncWoodglueClient(url, token="t") as client:
            first = client.call("stub.items")
            second = client.call("stub.items")
        assert isinstance(first[0], HelloOut)
        assert [(r.eman, r.ega) for r in second] == [("ba", 1)]
        assert len(spec_fetches) == 1


def test_closed_client_refuses_calls(server_url: str) -> None:
    from woodglue.client import SyncWoodglueClient

    client = SyncWoodglueClient(server_url, token="t")
    client.close()
    client.close()
    assert not any(t.name == "woodglue-client" for t in threading.enumerate())
    try:
        client.call("test.hello", name="World")
        raise AssertionError("Expected RuntimeError")
    except RuntimeError as e:
        assert "closed" in str(e)


def test_from_env(server_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from woodglue.client import SyncWoodglueClient

    monkeypatch.delenv("WOODGLUE_DATA_DIR", raising=False)
    monkeypatch.setenv("WOODGLUE_URL", server_url)
    monkeypatch.setenv("WOODGLUE_TOKEN", "t")
    with SyncWoodglueClient.from_env() as client:
        assert client.call("test.hello", name="World") == 5


def test_namespace_view(server_url: str) -> None:
    from woodglue.client import SyncWoodglueClient
    from woodglue.hello import HelloOut

    with SyncWoodglueClient(server_url, token="t") as client:
        test = client.ns("test")
        assert test.call("hello", name="World") == 5
        assert isinstance(test.call("maybe_hello", name="ab", return_type=HelloOut), HelloOut)
