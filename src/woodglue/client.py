"""
Async JSON-RPC 2.0 client for woodglue servers.

`WoodglueClient` makes typed RPC calls. Uses Tornado's `AsyncHTTPClient`.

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
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic_core import to_jsonable_python
from tornado.httpclient import AsyncHTTPClient, HTTPRequest

from woodglue.rpc_errors import WoodglueRpcError as WoodglueRpcError
from woodglue.rpc_errors import client_error
from woodglue.type_ref import parse_type_ref, type_adapter

logger = logging.getLogger(__name__)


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
