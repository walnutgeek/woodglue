"""Tests for woodglue.client.WoodglueClient."""

import asyncio
import json
import tempfile
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from unittest.mock import patch

import tornado.testing
import tornado.web
from lythonic.compose.namespace import Namespace
from pydantic import BaseModel
from typing_extensions import override

from woodglue.access import resolve_roles
from woodglue.apps.server import create_app
from woodglue.auth_store import AuthStore
from woodglue.client import WoodglueClient
from woodglue.config import AuthConfig, NamespaceEntry, WoodglueConfig, WoodglueStorageConfig
from woodglue.hello import HelloIn, HelloOut, hello, pydantic_hello
from woodglue.rpc_errors import RpcError, WoodglueRpcError


def reject(reason: str) -> str:
    raise RpcError(-32010, f"rejected: {reason}", data={"reason": reason})


def echo(value: Any) -> Any:
    return value


def release_day() -> date:
    return date(2026, 12, 13)


def greetings() -> tuple[HelloOut, ...]:
    return (HelloOut(eman="a", ega=-1), HelloOut(eman="b", ega=-2))


class Color(StrEnum):
    red = "red"


def lookup(key: str) -> str:
    from woodglue.rpc_errors import NotFound

    raise NotFound(f"no {key}", data={"key": key})


def list_hello(names: list[str]) -> list[HelloOut]:
    return [HelloOut(eman=n[::-1], ega=i) for i, n in enumerate(names)]


def maybe_hello(name: str) -> HelloOut | None:
    return HelloOut(eman=name[::-1], ega=0) if name else None


def hello_by_name(names: list[str]) -> dict[str, HelloOut]:
    return {n: HelloOut(eman=n[::-1], ega=len(n)) for n in names}


def _make_namespaces() -> dict[str, tuple[Namespace, NamespaceEntry]]:
    ns = Namespace()
    ns.register(echo, nsref="echo", tags=["api"])
    ns.register(release_day, nsref="release_day", tags=["api"])
    ns.register(greetings, nsref="greetings", tags=["api"])
    ns.register(hello, nsref="hello", tags=["api"])
    ns.register(pydantic_hello, nsref="pydantic_hello", tags=["api"])
    ns.register(reject, nsref="reject", tags=["api"])
    ns.register(lookup, nsref="lookup", tags=["api"])
    for fn in (list_hello, maybe_hello, hello_by_name):
        ns.register(fn, nsref=fn.__name__, tags=["api"])
    return {"test": (ns, NamespaceEntry(gref="test"))}


class TestWoodglueClient(tornado.testing.AsyncHTTPTestCase):
    @override
    def get_app(self):
        config = WoodglueConfig(
            namespaces={"test": NamespaceEntry(gref="unused")}, auth=AuthConfig(enabled=False)
        )
        return create_app(namespaces=_make_namespaces(), config=config)

    @tornado.testing.gen_test
    async def test_call_simple_method(self):
        client = WoodglueClient(self.get_url(""))
        result = await client.call("test.hello", name="World")
        assert result == 5

    @tornado.testing.gen_test
    async def test_namespace_view(self):
        client = WoodglueClient(self.get_url(""))
        assert await client.ns("test").call("hello", name="World") == 5

    @tornado.testing.gen_test
    async def test_call_loads_spec_lazily(self):
        """Without an explicit `load_spec()`, the first call loads it and types the result."""
        client = WoodglueClient(self.get_url(""))
        result = await client.call("test.pydantic_hello", input={"name": "Alice", "age": 30})
        assert isinstance(result, HelloOut)
        assert result.eman == "ecilA"
        assert result.ega == -30

    @tornado.testing.gen_test
    async def test_call_returns_typed_list(self):
        client = WoodglueClient(self.get_url(""))
        result = await client.call("test.list_hello", names=["ab", "cd"])
        assert isinstance(result, list)
        assert all(isinstance(r, HelloOut) for r in result)
        assert [(r.eman, r.ega) for r in result] == [("ba", 0), ("dc", 1)]

    @tornado.testing.gen_test
    async def test_call_returns_typed_optional(self):
        client = WoodglueClient(self.get_url(""))
        some = await client.call("test.maybe_hello", name="ab")
        assert isinstance(some, HelloOut)
        assert some.eman == "ba"
        assert await client.call("test.maybe_hello", name="") is None

    @tornado.testing.gen_test
    async def test_call_returns_typed_dict(self):
        client = WoodglueClient(self.get_url(""))
        result = await client.call("test.hello_by_name", names=["ab", "xyz"])
        assert set(result) == {"ab", "xyz"}
        assert isinstance(result["xyz"], HelloOut)
        assert result["xyz"].ega == 3

    @tornado.testing.gen_test
    async def test_call_with_composite_return_type(self):
        """An explicit composite `return_type` overrides the spec."""
        client = WoodglueClient(self.get_url(""))

        class Eman(BaseModel):
            eman: str

        result = await client.call("test.list_hello", names=["ab"], return_type=list[Eman])
        assert result == [Eman(eman="ba")]

    @tornado.testing.gen_test
    async def test_call_resolver_applies_to_composite_refs(self):
        """The resolver is offered each class reference inside a composite one."""
        client = WoodglueClient(self.get_url(""))
        seen: list[str] = []

        class LocalOut(HelloOut):
            pass

        def resolver(gref: str) -> type | None:
            seen.append(gref)
            return LocalOut if gref.endswith(":HelloOut") else None

        result = await client.call("test.list_hello", names=["ab"], resolver=resolver)
        assert isinstance(result[0], LocalOut)
        assert seen == ["woodglue.hello:HelloOut"]

    @tornado.testing.gen_test
    async def test_call_with_return_type(self):
        """Explicit return_type deserializes the result."""
        client = WoodglueClient(self.get_url(""))
        result = await client.call(
            "test.pydantic_hello", input={"name": "Alice", "age": 30}, return_type=HelloOut
        )
        assert isinstance(result, HelloOut)
        assert result.eman == "ecilA"
        assert result.ega == -30

    @tornado.testing.gen_test
    async def test_call_with_spec_loading(self):
        """After load_spec, return types are auto-resolved."""
        client = WoodglueClient(self.get_url(""))
        await client.load_spec(strict=True)
        result = await client.call("test.pydantic_hello", input={"name": "Bob", "age": 25})
        assert isinstance(result, HelloOut)
        assert result.eman == "boB"

    @tornado.testing.gen_test
    async def test_call_method_not_found(self):
        """Calling a non-existent method raises WoodglueRpcError."""
        client = WoodglueClient(self.get_url(""))
        try:
            await client.call("test.nonexistent")
            raise AssertionError("Expected WoodglueRpcError")
        except WoodglueRpcError as e:
            assert e.code == -32601
            assert e.data is None

    @tornado.testing.gen_test
    async def test_call_rpc_error_exposes_code_message_data(self):
        client = WoodglueClient(self.get_url(""))
        try:
            await client.call("test.reject", reason="too early")
            raise AssertionError("Expected WoodglueRpcError")
        except WoodglueRpcError as e:
            assert e.code == -32010
            assert e.message == "rejected: too early"
            assert e.data == {"reason": "too early"}

    @tornado.testing.gen_test
    async def test_standard_error_raised_as_its_class(self):
        from woodglue.rpc_errors import NotFound

        client = WoodglueClient(self.get_url(""))
        try:
            await client.call("test.lookup", key="AAPL")
            raise AssertionError("Expected NotFound")
        except NotFound as e:
            assert isinstance(e, WoodglueRpcError)
            assert type(e).__name__ == "NotFound"
            assert (e.code, e.message, e.data) == (-32001, "no AAPL", {"key": "AAPL"})

    @tornado.testing.gen_test
    async def test_call_with_resolver(self):
        """Custom resolver overrides spec resolution."""
        client = WoodglueClient(self.get_url(""))
        await client.load_spec(strict=True)

        def resolver(gref: str) -> type | None:
            if "HelloOut" in gref:
                return HelloOut
            return None

        client._return_types.clear()  # pyright: ignore[reportPrivateUsage]
        result = await client.call(
            "test.pydantic_hello", input={"name": "Eve", "age": 20}, resolver=resolver
        )
        assert isinstance(result, HelloOut)
        assert result.eman == "evE"

    @tornado.testing.gen_test
    async def test_load_spec_strict_succeeds(self):
        """strict=True succeeds when all grefs are resolvable."""
        client = WoodglueClient(self.get_url(""))
        await client.load_spec(strict=True)
        assert "test.pydantic_hello" in client._return_types  # pyright: ignore[reportPrivateUsage]

    @tornado.testing.gen_test
    async def test_basemodel_input_serialized(self):
        """BaseModel kwargs are serialized before sending."""
        client = WoodglueClient(self.get_url(""))
        result = await client.call(
            "test.pydantic_hello", input=HelloIn(name="Zoe", age=10), return_type=HelloOut
        )
        assert isinstance(result, HelloOut)
        assert result.eman == "eoZ"

    @tornado.testing.gen_test
    async def test_nested_and_non_json_kwargs_serialized(self):
        client = WoodglueClient(self.get_url(""))
        zoe = HelloIn(name="Zoe", age=10)
        sent = {
            "models": [zoe],
            "by_name": {"zoe": zoe},
            "day": date(2026, 12, 13),
            "at": datetime(2026, 12, 13, 9, 30),
            "color": Color.red,
        }
        result = await client.call("test.echo", value=sent)
        assert result == {
            "models": [{"name": "Zoe", "age": 10}],
            "by_name": {"zoe": {"name": "Zoe", "age": 10}},
            "day": "2026-12-13",
            "at": "2026-12-13T09:30:00",
            "color": "red",
        }

    @tornado.testing.gen_test
    async def test_date_result_serialized_as_iso(self):
        client = WoodglueClient(self.get_url(""))
        # `return_type=Any` skips spec resolution, exposing the wire JSON.
        assert await client.call("test.release_day", return_type=Any) == "2026-12-13"
        assert await client.call("test.release_day") == date(2026, 12, 13)

    @tornado.testing.gen_test
    async def test_tuple_of_models_result_serialized_as_list(self):
        client = WoodglueClient(self.get_url(""))
        raw = await client.call("test.greetings", return_type=Any)
        assert [(r["eman"], r["ega"]) for r in raw] == [("a", -1), ("b", -2)]
        typed = await client.call("test.greetings")
        assert isinstance(typed, tuple)
        assert [(r.eman, r.ega) for r in typed] == [("a", -1), ("b", -2)]


class TestWoodglueClientWithAuth(tornado.testing.AsyncHTTPTestCase):
    _tmp: tempfile.TemporaryDirectory[str]  # pyright: ignore[reportUninitializedInstanceVariable]
    _db_path: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    _token: str  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._db_path = Path(self._tmp.name) / "auth.db"
        store = AuthStore(self._db_path, resolve_roles({}))
        store.ensure_admin_token()
        self._token = store.admin_tokens()[0]
        super().setUp()

    @override
    def tearDown(self):
        super().tearDown()
        self._tmp.cleanup()

    @override
    def get_app(self):
        config = WoodglueConfig(
            namespaces={"test": NamespaceEntry(gref="unused")},
            auth=AuthConfig(enabled=True),
            storage=WoodglueStorageConfig(auth_db=self._db_path),
        )
        return create_app(namespaces=_make_namespaces(), config=config)

    @tornado.testing.gen_test
    async def test_client_with_token(self):
        client = WoodglueClient(self.get_url(""), token=self._token)
        result = await client.call("test.hello", name="World")
        assert result == 5

    @tornado.testing.gen_test
    async def test_client_without_token_fails(self):
        client = WoodglueClient(self.get_url(""))
        try:
            await client.call("test.hello", name="World")
            raise AssertionError("Expected WoodglueRpcError")
        except WoodglueRpcError as e:
            assert e.code == -32000

    @tornado.testing.gen_test
    async def test_client_auto_discover_token(self):
        client = WoodglueClient(self.get_url(""), data_dir=Path(self._tmp.name))
        result = await client.call("test.hello", name="World")
        assert result == 5


_STUB_RESULT = [{"eman": "ba", "ega": 1}]


def _stub_spec(gref: str) -> dict[str, Any]:
    schema = {"type": "array", "x-global-ref": gref}
    return {
        "paths": {
            "/rpc/stub.items": {
                "post": {
                    "operationId": "stub.items",
                    "responses": {"200": {"content": {"application/json": {"schema": schema}}}},
                }
            }
        }
    }


class _StubRpcHandler(tornado.web.RequestHandler):
    @override
    def post(self) -> None:
        req = json.loads(self.request.body)
        self.write({"jsonrpc": "2.0", "result": _STUB_RESULT, "id": req["id"]})


class _StubSpecHandler(tornado.web.RequestHandler):
    @override
    def get(self) -> None:
        self.settings["spec_fetches"].append(1)
        spec = self.settings["spec"]
        if spec is None:
            raise tornado.web.HTTPError(404)
        self.write(spec)


class TestWoodglueClientSpecEdgeCases(tornado.testing.AsyncHTTPTestCase):
    """Against a stub server whose spec can be missing or name unimportable types."""

    spec: dict[str, Any] | None = None
    spec_fetches: list[int]  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def get_app(self):
        self.spec_fetches = []
        return tornado.web.Application(
            [(r"/rpc", _StubRpcHandler), (r"/docs/openapi.json", _StubSpecHandler)],
            spec=self.spec,
            spec_fetches=self.spec_fetches,
        )

    def _set_spec(self, spec: dict[str, Any] | None) -> None:
        self._app.settings["spec"] = spec

    @tornado.testing.gen_test
    async def test_spec_fetch_failure_returns_raw_json(self):
        client = WoodglueClient(self.get_url(""), token="t")
        assert await client.call("stub.items") == _STUB_RESULT
        assert await client.call("stub.items") == _STUB_RESULT
        # A failed lazy load is not retried on every call.
        assert len(self.spec_fetches) == 1

    @tornado.testing.gen_test
    async def test_failed_spec_fetch_retried_later(self):
        client = WoodglueClient(self.get_url(""), token="t")
        with patch("woodglue.client._SPEC_RETRY_SECONDS", 0.0):
            assert await client.call("stub.items") == _STUB_RESULT
            self._set_spec(_stub_spec("list[woodglue.hello:HelloOut]"))
            result = await client.call("stub.items")
        assert isinstance(result[0], HelloOut)
        assert len(self.spec_fetches) == 2
        await client.call("stub.items")
        assert len(self.spec_fetches) == 2

    @tornado.testing.gen_test
    async def test_unimportable_ref_returns_raw_json(self):
        self._set_spec(_stub_spec("list[no_such_pkg.models:Thing]"))
        client = WoodglueClient(self.get_url(""), token="t")
        assert await client.call("stub.items") == _STUB_RESULT

    @tornado.testing.gen_test
    async def test_unimportable_ref_strict_raises(self):
        self._set_spec(_stub_spec("list[no_such_pkg.models:Thing]"))
        client = WoodglueClient(self.get_url(""), token="t")
        try:
            await client.load_spec(strict=True)
            raise AssertionError("Expected ImportError")
        except ImportError as e:
            assert "stub.items" in str(e)

    @tornado.testing.gen_test
    async def test_concurrent_first_calls_fetch_spec_once(self):
        self._set_spec(_stub_spec("list[woodglue.hello:HelloOut]"))
        client = WoodglueClient(self.get_url(""), token="t")
        results = await asyncio.gather(*(client.call("stub.items") for _ in range(3)))
        assert all(isinstance(r[0], HelloOut) for r in results)
        assert len(self.spec_fetches) == 1

    @tornado.testing.gen_test
    async def test_explicit_return_type_skips_spec(self):
        client = WoodglueClient(self.get_url(""), token="t")
        result = await client.call("stub.items", return_type=list[HelloOut])
        assert isinstance(result[0], HelloOut)
        assert self.spec_fetches == []
