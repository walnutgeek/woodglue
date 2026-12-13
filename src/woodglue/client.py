"""
JSON-RPC 2.0 clients for woodglue servers.

`WoodglueClient` makes typed async RPC calls. Uses Tornado's `AsyncHTTPClient`.
`SyncWoodglueClient` makes the same calls blocking, and works whether or not
the calling thread runs an event loop, so it suits scripts and Jupyter
notebooks alike:

```
from woodglue.client import SyncWoodglueClient

with SyncWoodglueClient.from_env() as client:
    client.call("reports.daily_totals", day="2026-10-01")
    reports = client.ns("reports")
    reports.call("daily_totals", day="2026-10-02")
```

A method is named `<namespace>.<name>`; `ns(namespace)` on either client
returns a `NamespaceClient` that takes the short name.

Results are validated with a `TypeAdapter`, so a method returning a model,
`list[Model]`, `Model | None`, `dict[str, Model]` or a union of models comes
back typed. The type is the explicit `return_type`, or else the `x-global-ref`
type reference (see `woodglue.type_ref`) that the server's OpenAPI spec
publishes for the method's result. The spec is fetched once, lazily, by the
first `call` that needs it; if that fetch fails (no docs access, an older
server, a network error) or a reference names a class not importable here,
results come back as raw JSON. Call `load_spec(strict=True)` up front to fail
early instead.

The bearer token is, in order: `token`; the admin token of a local server's
`data_dir`; or the token `wgl login` stored for `base_url`
(see `woodglue.cli_login`).

`WoodglueClient.from_env()` also finds the URL and token in the environment,
so a process woodglue starts as a `command:` UI (which gets `WOODGLUE_URL` and
`WOODGLUE_DATA_DIR`) builds a working client with no arguments; see
`resolve_endpoint` for the order.

A JSON-RPC error response raises `WoodglueRpcError`, or for a standard code the
matching class from `woodglue.rpc_errors` (e.g. `NotFound`), which is also a
`WoodglueRpcError`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import weakref
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import TracebackType
from typing import Any, Generic, ParamSpec, Protocol, TypeVar

from pydantic_core import to_jsonable_python
from tornado.httpclient import AsyncHTTPClient, HTTPRequest
from tornado.ioloop import IOLoop

from woodglue.rpc_errors import WoodglueRpcError as WoodglueRpcError
from woodglue.rpc_errors import client_error
from woodglue.type_ref import parse_type_ref, type_adapter

logger = logging.getLogger(__name__)

P = ParamSpec("P")
T = TypeVar("T")
R = TypeVar("R")
R_co = TypeVar("R_co", covariant=True)


def _jsonable_params(kwargs: dict[str, Any]) -> dict[str, Any]:
    """
    Convert call kwargs to JSON-compatible values, recursing into containers
    and dumping models in mode `json`.

    >>> from datetime import date
    >>> _jsonable_params({"days": (date(2026, 1, 2),), "n": 1})
    {'days': ['2026-01-02'], 'n': 1}
    """
    return to_jsonable_python(kwargs)


def _local_admin_token(auth_db: Path) -> str | None:
    """The admin token of a local server, if it has exactly one."""
    if not auth_db.exists():
        return None
    from woodglue.access import resolve_roles
    from woodglue.auth_store import AuthStore

    tokens = AuthStore(auth_db, resolve_roles({})).admin_tokens()
    return tokens[0] if len(tokens) == 1 else None


def _local_server(data_dir: Path) -> tuple[str | None, Path]:
    """
    The loopback URL of the server in `data_dir` (`None` without a
    `woodglue.yaml`) and its auth database path.
    """
    from woodglue.config import CONFIG_FILENAME, load_config

    if not (data_dir / CONFIG_FILENAME).exists():
        return None, data_dir / "auth.db"
    from lythonic.compose.engine import resolve_file

    from woodglue.caddy import woodglue_address

    config = load_config(data_dir, expand_secrets=False)
    return f"http://{woodglue_address(config)}", resolve_file(
        data_dir, config.storage.auth_db, "auth.db"
    )


def resolve_endpoint(
    url: str | None = None, token: str | None = None, *, data_dir: Path | None = None
) -> tuple[str, str | None]:
    """
    The `(url, token)` a client should use, taking each from the first source
    that has it.

    The data dir is `data_dir`, else `$WOODGLUE_DATA_DIR`, else none.
    The URL is `url`, else `$WOODGLUE_URL`, else the loopback address from the
    data dir's `woodglue.yaml` host and port. Raises `ValueError` if none gives one.
    The token is `token`, else `$WOODGLUE_TOKEN`, else the admin token of the data
    dir's server (if it has exactly one), else the token `wgl login` stored for
    the URL, else `None`.
    """
    if data_dir is None and (env_data_dir := os.environ.get("WOODGLUE_DATA_DIR")):
        data_dir = Path(env_data_dir)
    local_url, auth_db = _local_server(data_dir) if data_dir is not None else (None, None)

    url = url or os.environ.get("WOODGLUE_URL") or local_url
    if not url:
        raise ValueError(
            "No woodglue URL: pass one, set WOODGLUE_URL, or give a data dir with a woodglue.yaml"
        )
    url = url.rstrip("/")

    token = token or os.environ.get("WOODGLUE_TOKEN") or None
    if token is None and auth_db is not None:
        token = _local_admin_token(auth_db)
    if token is None:
        from woodglue.cli_login import stored_token

        token = stored_token(url)
    return url, token


class _Caller(Protocol[R_co]):
    def call(
        self,
        method: str,
        *,
        return_type: Any = None,
        resolver: Callable[[str], type | None] | None = None,
        **kwargs: Any,
    ) -> R_co: ...


class NamespaceClient(Generic[R]):
    """
    A client's view of one namespace: `call(name, ...)` calls `<namespace>.<name>`.
    Returned by `ns()` of either client; `call` is awaitable for `WoodglueClient`.
    """

    def __init__(self, client: _Caller[R], namespace: str):
        self.client: _Caller[R] = client
        self.namespace: str = namespace

    def call(
        self,
        method: str,
        *,
        return_type: Any = None,
        resolver: Callable[[str], type | None] | None = None,
        **kwargs: Any,
    ) -> R:
        return self.client.call(
            f"{self.namespace}.{method}", return_type=return_type, resolver=resolver, **kwargs
        )


class WoodglueClient:
    """
    Async client for woodglue JSON-RPC servers.

    Resolution priority on `call()`:
    1. Explicit `return_type` parameter (any annotation; the spec is not fetched)
    2. The method's `x-global-ref` parsed with the `resolver` callable, which is
       offered each `module:Class` reference in it (for a single model, the
       whole `x-global-ref`) and may return `None` to have that class imported
    3. The method's `x-global-ref` resolved by importing its classes
    4. Return raw JSON

    A result that does not match the resolved type raises pydantic's
    `ValidationError`.
    """

    def __init__(self, base_url: str, *, token: str | None = None, data_dir: Path | None = None):
        self._base_url: str = base_url.rstrip("/")
        self._http: AsyncHTTPClient = AsyncHTTPClient()
        self._request_id: int = 0
        self._return_types: dict[str, Any] = {}
        self._return_grefs: dict[str, str] = {}
        if token is not None:
            self._token: str | None = token
        elif data_dir is not None:
            self._token = _local_admin_token(data_dir / "auth.db")
        else:
            from woodglue.cli_login import stored_token

            self._token = stored_token(base_url)
        self._spec_loaded: bool = False
        self._spec_lock: asyncio.Lock = asyncio.Lock()

    @classmethod
    def from_env(
        cls, url: str | None = None, token: str | None = None, *, data_dir: Path | None = None
    ) -> WoodglueClient:
        """
        A client whose URL and token come from, in order: the arguments;
        `$WOODGLUE_URL` and `$WOODGLUE_TOKEN`; for the token, the admin token of
        the data dir (`data_dir` or `$WOODGLUE_DATA_DIR`), then the token
        `wgl login` stored for the URL; for the URL, the data dir's
        `woodglue.yaml` host and port. See `resolve_endpoint`.
        """
        base_url, resolved_token = resolve_endpoint(url, token, data_dir=data_dir)
        return cls(base_url, token=resolved_token)

    def ns(self, namespace: str) -> NamespaceClient[Coroutine[Any, Any, Any]]:
        """A view calling methods of `namespace` by their short names."""
        return NamespaceClient(self, namespace)

    async def load_spec(self, strict: bool = False) -> None:
        """
        Fetch `/docs/openapi.json` and resolve each method's result
        `x-global-ref` to an annotation.

        `call` does this lazily, so calling it is only needed to fail early or
        to reload. Fetch errors propagate. With `strict=True`, raises
        `ImportError` if any reference cannot be resolved; otherwise those
        methods return raw JSON.
        """
        headers: dict[str, str] = {}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        resp = await self._http.fetch(f"{self._base_url}/docs/openapi.json", headers=headers)
        grefs = return_type_refs(json.loads(resp.body))

        return_types: dict[str, Any] = {}
        for op_id, gref_str in grefs.items():
            try:
                return_types[op_id] = parse_type_ref(gref_str)
            except (ImportError, ValueError) as exc:
                if strict:
                    raise ImportError(
                        f"Cannot resolve x-global-ref '{gref_str}' for method '{op_id}'"
                    ) from exc
        self._return_grefs.update(grefs)
        self._return_types.update(return_types)
        self._spec_loaded = True

    async def _ensure_spec(self) -> None:
        """
        Load the spec on first need. The lock keeps concurrent first calls from
        fetching it twice. A failed fetch is logged and not retried, so calls
        keep returning raw JSON rather than paying for a doomed fetch each time.
        """
        if self._spec_loaded:
            return
        async with self._spec_lock:
            if self._spec_loaded:
                return
            try:
                await self.load_spec()
            except Exception as exc:
                logger.warning("Cannot load OpenAPI spec from %s: %s", self._base_url, exc)
                self._spec_loaded = True

    async def call(
        self,
        method: str,
        *,
        return_type: Any = None,
        resolver: Callable[[str], type | None] | None = None,
        **kwargs: Any,
    ) -> Any:
        """
        Call a JSON-RPC method and return the deserialized result.

        `kwargs` are sent as the JSON-RPC `params` object. Any value pydantic
        can dump (models, nested containers, dates, enums) is serialized.
        """
        self._request_id += 1

        params = _jsonable_params(kwargs)

        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": params,
                "id": self._request_id,
            }
        )

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        req = HTTPRequest(
            f"{self._base_url}/rpc",
            method="POST",
            body=body,
            headers=headers,
        )
        resp = await self._http.fetch(req)
        data = json.loads(resp.body)

        if "error" in data:
            err = data["error"]
            raise client_error(err)

        result = data.get("result")

        resolved_type = return_type
        if resolved_type is None:
            await self._ensure_spec()
            resolved_type = resolve_return_type(
                self._return_grefs.get(method), self._return_types.get(method), resolver
            )

        if resolved_type is None:
            return result
        return type_adapter(resolved_type).validate_python(result)


async def _make_client(base_url: str, token: str | None, data_dir: Path | None) -> WoodglueClient:
    return WoodglueClient(base_url, token=token, data_dir=data_dir)


def _serve(ioloop: IOLoop) -> None:
    ioloop.start()
    ioloop.close(all_fds=True)


def _stop(ioloop: IOLoop) -> None:
    # `AsyncHTTPClient()` is a per-IOLoop singleton; this loop is private, so
    # closing it here cannot affect anyone else's client.
    AsyncHTTPClient().close()
    ioloop.stop()


class SyncWoodglueClient:
    """
    Blocking client for woodglue JSON-RPC servers, usable from plain scripts and
    from code that already runs an event loop, such as a Jupyter notebook:

    ```
    from woodglue.client import SyncWoodglueClient

    client = SyncWoodglueClient.from_env()  # or SyncWoodglueClient(url, token=...)
    client.call("cointoss.search", query="NVDA")
    client.ns("cointoss").call("search", query="NVDA")  # the same call
    client.close()
    ```

    It owns a `WoodglueClient` living on a private event loop in a daemon thread,
    so calls do not touch the caller's loop, and the lazily loaded spec is reused
    across calls. Arguments, return types and errors behave as in
    `WoodglueClient.call`. Use it as a context manager or call `close()`; an
    unclosed client stops its thread when garbage collected or at exit.
    """

    def __init__(self, base_url: str, *, token: str | None = None, data_dir: Path | None = None):
        self._ioloop: IOLoop = IOLoop(make_current=False)
        self._loop: asyncio.AbstractEventLoop = self._ioloop.asyncio_loop  # pyright: ignore[reportAttributeAccessIssue]
        self._thread: threading.Thread = threading.Thread(
            target=_serve, args=(self._ioloop,), name="woodglue-client", daemon=True
        )
        self._thread.start()
        self._finalizer: weakref.finalize[Any, Any] = weakref.finalize(
            self, self._ioloop.add_callback, _stop, self._ioloop
        )
        try:
            self._client: WoodglueClient = self._run(_make_client, base_url, token, data_dir)
        except BaseException:
            self.close()
            raise

    @classmethod
    def from_env(
        cls, url: str | None = None, token: str | None = None, *, data_dir: Path | None = None
    ) -> SyncWoodglueClient:
        """A client resolved as by `WoodglueClient.from_env` (see `resolve_endpoint`)."""
        base_url, resolved_token = resolve_endpoint(url, token, data_dir=data_dir)
        return cls(base_url, token=resolved_token)

    def _run(self, fn: Callable[P, Coroutine[Any, Any, T]], *args: P.args, **kwargs: P.kwargs) -> T:
        if not self._finalizer.alive:
            raise RuntimeError("SyncWoodglueClient is closed")
        if threading.current_thread() is self._thread:
            raise RuntimeError("SyncWoodglueClient cannot be called from its own loop")
        future = asyncio.run_coroutine_threadsafe(fn(*args, **kwargs), self._loop)
        try:
            return future.result()
        except KeyboardInterrupt:
            future.cancel()
            raise

    def call(
        self,
        method: str,
        *,
        return_type: Any = None,
        resolver: Callable[[str], type | None] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Blocking `WoodglueClient.call`."""
        return self._run(
            self._client.call, method, return_type=return_type, resolver=resolver, **kwargs
        )

    def ns(self, namespace: str) -> NamespaceClient[Any]:
        """A view calling methods of `namespace` by their short names."""
        return NamespaceClient(self, namespace)

    def load_spec(self, strict: bool = False) -> None:
        """Blocking `WoodglueClient.load_spec`."""
        self._run(self._client.load_spec, strict)

    def close(self) -> None:
        """Stop the background loop and its HTTP client. Idempotent."""
        self._finalizer()
        if threading.current_thread() is not self._thread:
            self._thread.join()

    def __enter__(self) -> SyncWoodglueClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


def return_type_refs(spec: dict[str, Any]) -> dict[str, str]:
    """`{operationId: x-global-ref}` for each operation whose result schema has one."""
    refs: dict[str, str] = {}
    for path_item in spec.get("paths", {}).values():
        for operation in path_item.values():
            op_id = operation.get("operationId")
            schema = (
                operation.get("responses", {})
                .get("200", {})
                .get("content", {})
                .get("application/json", {})
                .get("schema", {})
            )
            gref_str = schema.get("x-global-ref")
            if op_id and gref_str:
                refs[op_id] = gref_str
    return refs


def resolve_return_type(
    gref_str: str | None,
    imported: Any | None,
    resolver: Callable[[str], type | None] | None,
) -> Any | None:
    """
    The annotation to validate a result with: `gref_str` parsed with `resolver`
    when one is given, else the annotation `imported` at spec load. `None`
    means return raw JSON.
    """
    if resolver is not None and gref_str:
        try:
            return parse_type_ref(gref_str, resolver)
        except (ImportError, ValueError):
            pass
    return imported
