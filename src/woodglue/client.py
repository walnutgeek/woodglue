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
publishes for the method's result. The spec is fetched lazily by the first
`call` that needs it and then reused. If that fetch fails (no docs access, an
older server, a network error), results come back as raw JSON, and a call
30 seconds or more later tries the fetch again. A reference naming a class not
importable here also gives raw JSON. Call `load_spec(strict=True)` up front to
fail early instead.

The constructor's bearer token is chosen by `resolve_token`: `token`, else the
admin token of a local server's `data_dir`, else the token `wgl login` stored
for `base_url` (see `woodglue.cli_login`).

`from_env()` on either client also reads the environment, so a Process-backed
UI (whose process gets `WOODGLUE_URL` and `WOODGLUE_DATA_DIR`) builds a working
client with no arguments; `resolve_endpoint` documents the order.

A JSON-RPC error response raises `WoodglueRpcError`, or for a standard code the
matching class from `woodglue.rpc_errors` (e.g. `NotFound`), which is also a
`WoodglueRpcError`.

A call that may outlast the HTTP request (Tornado's 20 s default timeout) can
run in the background as an Operation (see `woodglue.operations`):

```
op = client.submit("reports.backfill", operation_id="backfill-2026-10", since="2026-10-01")
result = client.wait(op.id)  # typed like `call`; raises the call's error
```

`wait` long-polls `system.get_operation` 15 s at a time; with a `timeout` it
raises `OperationPending` if the Operation is still running then, and
`OperationCancelled` for a cancelled one. A client that gives up or crashes can
`wait` or `get_operation` again later, until the result expires on the server.
Resubmitting the same `operation_id` with the same arguments returns the
existing Operation rather than running the method again, so a retry is safe.
`submit` takes the method name positionally and reserves `operation_id` for
itself, so it cannot pass a method parameter of that name.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
import weakref
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import TracebackType
from typing import Any, Generic, ParamSpec, Protocol, TypeVar

from pydantic_core import to_jsonable_python
from tornado.httpclient import AsyncHTTPClient, HTTPRequest
from tornado.ioloop import IOLoop

from woodglue.operations import Operation, OperationState
from woodglue.rpc_errors import INTERNAL_ERROR, client_error
from woodglue.type_ref import parse_type_ref, type_adapter

logger = logging.getLogger(__name__)

P = ParamSpec("P")
T = TypeVar("T")
R = TypeVar("R")
R_co = TypeVar("R_co", covariant=True)


_SPEC_RETRY_SECONDS = 30.0
"""How long after a failed lazy spec fetch before a call tries again."""

_POLL_SECONDS = 15.0
"""Long-poll length of `wait`, the server's cap, under the 20 s request timeout."""


class OperationPending(Exception):
    """Raised by `wait` when the Operation is still running at its timeout."""

    def __init__(self, operation_id: str) -> None:
        self.operation_id: str = operation_id
        super().__init__(f"Operation {operation_id!r} is still running")


class OperationCancelled(Exception):
    """Raised by `wait` for an Operation that was cancelled."""

    def __init__(self, operation_id: str) -> None:
        self.operation_id: str = operation_id
        super().__init__(f"Operation {operation_id!r} was cancelled")


def _local_admin_token(auth_db: Path) -> str | None:
    """
    The admin token of a local server, or `None` if it has no auth database or
    no admin token. Raises `ValueError` if it has several, rather than guess
    which one is meant or quietly fall through to another identity.
    """
    if not auth_db.exists():
        return None
    from woodglue.access import resolve_roles
    from woodglue.auth_store import AuthStore

    tokens = AuthStore(auth_db, resolve_roles({})).admin_tokens()
    if len(tokens) > 1:
        raise ValueError(
            f"{len(tokens)} admin tokens in {auth_db}; pass a token or set WOODGLUE_TOKEN, "
            + "or run `wgl token --new` to replace them with one"
        )
    return tokens[0] if tokens else None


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


def resolve_token(
    url: str, token: str | None = None, *, data_dir: Path | None = None
) -> str | None:
    """
    The bearer token for `url`: `token`, else the admin token of the server in
    `data_dir` (its auth database as `woodglue.yaml` configures it), else the
    token `wgl login` stored for `url`, else `None`. Reads no environment.

    Raises `ValueError` if the data dir's server has several admin tokens.
    """
    if token:
        return token
    if data_dir is not None:
        _url, auth_db = _local_server(data_dir)
        if (admin := _local_admin_token(auth_db)) is not None:
            return admin
    from woodglue.cli_login import stored_token

    return stored_token(url)


def resolve_endpoint(
    url: str | None = None, token: str | None = None, *, data_dir: Path | None = None
) -> tuple[str, str | None]:
    """
    The `(url, token)` that `from_env()` of either client uses, taking each
    from the first source that has it.

    The data dir is `data_dir`, else `$WOODGLUE_DATA_DIR`, else none.
    The URL is `url`, else `$WOODGLUE_URL`, else the loopback address from the
    data dir's `woodglue.yaml` host and port. Raises `ValueError` if none gives one.
    The token is `token`, else `$WOODGLUE_TOKEN`, else as `resolve_token` finds
    it from the data dir and the URL.
    """
    if data_dir is None and (env_data_dir := os.environ.get("WOODGLUE_DATA_DIR")):
        data_dir = Path(env_data_dir)

    if not url and not (url := os.environ.get("WOODGLUE_URL")) and data_dir is not None:
        url, _auth_db = _local_server(data_dir)
    if not url:
        raise ValueError(
            "No woodglue URL: pass one, set WOODGLUE_URL, or give a data dir with a woodglue.yaml"
        )
    url = url.rstrip("/")
    return url, resolve_token(url, token or os.environ.get("WOODGLUE_TOKEN"), data_dir=data_dir)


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
        self._token: str | None = resolve_token(self._base_url, token, data_dir=data_dir)
        self._spec_loaded: bool = False
        self._spec_retry_at: float = 0.0
        self._spec_lock: asyncio.Lock = asyncio.Lock()

    @classmethod
    def from_env(
        cls, url: str | None = None, token: str | None = None, *, data_dir: Path | None = None
    ) -> WoodglueClient:
        """
        A client for the URL and token `resolve_endpoint` finds in the arguments,
        the environment, the data dir and stored logins.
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
        grefs = _return_type_refs(json.loads(resp.body))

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
        fetching it twice. A failed fetch is logged and retried only after
        `_SPEC_RETRY_SECONDS`, so calls in between return raw JSON rather than
        each paying for a fetch that likely fails again.
        """
        if self._spec_loaded or time.monotonic() < self._spec_retry_at:
            return
        async with self._spec_lock:
            if self._spec_loaded or time.monotonic() < self._spec_retry_at:
                return
            try:
                await self.load_spec()
            except Exception as exc:
                logger.warning("Cannot load OpenAPI spec from %s: %s", self._base_url, exc)
                self._spec_retry_at = time.monotonic() + _SPEC_RETRY_SECONDS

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
        result = await self._request(method, kwargs)
        return await self._decode(method, result, return_type, resolver)

    async def _request(self, method: str, params: dict[str, Any]) -> Any:
        """Send one JSON-RPC request and return its raw result."""
        self._request_id += 1

        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": to_jsonable_python(params),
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

        return data.get("result")

    async def _decode(
        self,
        method: str,
        result: Any,
        return_type: Any,
        resolver: Callable[[str], type | None] | None,
    ) -> Any:
        resolved_type = return_type
        if resolved_type is None:
            await self._ensure_spec()
            resolved_type = _resolve_return_type(
                self._return_grefs.get(method), self._return_types.get(method), resolver
            )

        if resolved_type is None:
            return result
        return type_adapter(resolved_type).validate_python(result)

    async def submit(
        self, method: str, /, operation_id: str | None = None, **params: Any
    ) -> Operation:
        """
        Start `method` in the background and return its Operation. Reusing an
        `operation_id` for the same call returns the existing Operation rather
        than running it again.
        """
        result = await self._request(
            "system.submit",
            {"method": method, "params": params, "operation_id": operation_id},
        )
        return Operation.model_validate(result)

    async def get_operation(self, operation_id: str, wait_seconds: float = 0) -> Operation:
        """The Operation, waiting up to `wait_seconds` (at most 15) for it to finish."""
        result = await self._request(
            "system.get_operation", {"id": operation_id, "wait_seconds": wait_seconds}
        )
        return Operation.model_validate(result)

    async def wait(
        self,
        operation_id: str,
        timeout: float | None = None,
        *,
        return_type: Any = None,
        resolver: Callable[[str], type | None] | None = None,
    ) -> Any:
        """
        Wait for an Operation and return its result, decoded as `call` decodes
        the method's result. Raises the error a direct call would have raised,
        `OperationCancelled`, or `OperationPending` if it is still running
        after `timeout` seconds (`None` waits indefinitely).
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            poll = (
                _POLL_SECONDS
                if deadline is None
                else min(_POLL_SECONDS, max(0.0, deadline - time.monotonic()))
            )
            op = await self.get_operation(operation_id, wait_seconds=poll)
            if op.state == OperationState.succeeded:
                return await self._decode(op.method, op.result, return_type, resolver)
            if op.state == OperationState.failed:
                raise client_error(op.error or {"code": INTERNAL_ERROR, "message": "Failed"})
            if op.state == OperationState.cancelled:
                raise OperationCancelled(operation_id)
            if deadline is not None and time.monotonic() >= deadline:
                raise OperationPending(operation_id)


async def _make_client(base_url: str, token: str | None, data_dir: Path | None) -> WoodglueClient:
    # Run on the private loop: tornado's `AsyncHTTPClient()` binds to the loop
    # current when it is created, so it must be made inside the loop it serves.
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
        """A client for the URL and token `resolve_endpoint` finds, as `WoodglueClient.from_env`."""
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

    def submit(self, method: str, /, operation_id: str | None = None, **params: Any) -> Operation:
        """Blocking `WoodglueClient.submit`."""
        return self._run(self._client.submit, method, operation_id, **params)

    def get_operation(self, operation_id: str, wait_seconds: float = 0) -> Operation:
        """Blocking `WoodglueClient.get_operation`."""
        return self._run(self._client.get_operation, operation_id, wait_seconds)

    def wait(
        self,
        operation_id: str,
        timeout: float | None = None,
        *,
        return_type: Any = None,
        resolver: Callable[[str], type | None] | None = None,
    ) -> Any:
        """Blocking `WoodglueClient.wait`."""
        return self._run(
            self._client.wait, operation_id, timeout, return_type=return_type, resolver=resolver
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


def _return_type_refs(spec: dict[str, Any]) -> dict[str, str]:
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


def _resolve_return_type(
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
