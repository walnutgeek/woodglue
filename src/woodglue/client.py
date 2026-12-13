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
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from tornado.httpclient import AsyncHTTPClient, HTTPRequest

from woodglue.type_ref import parse_type_ref, type_adapter

logger = logging.getLogger(__name__)


class WoodglueRpcError(Exception):
    """
    Raised when the server returns a JSON-RPC error response. `data` is the
    error object's optional `data` member, or `None` when absent.
    """

    def __init__(self, code: int, message: str, data: Any | None = None):
        self.code: int = code
        self.message: str = message
        self.data: Any | None = data
        super().__init__(f"JSON-RPC error {code}: {message}")


def _local_admin_token(auth_db: Path) -> str | None:
    """The admin token of a local server, if it has exactly one."""
    if not auth_db.exists():
        return None
    from woodglue.access import resolve_roles
    from woodglue.auth_store import AuthStore

    tokens = AuthStore(auth_db, resolve_roles({})).admin_tokens()
    return tokens[0] if len(tokens) == 1 else None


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

        `kwargs` are sent as the JSON-RPC `params` object. BaseModel
        values in kwargs are serialized via `model_dump(mode="json")`.
        """
        self._request_id += 1

        params: dict[str, Any] = {}
        for key, value in kwargs.items():
            if isinstance(value, BaseModel):
                params[key] = value.model_dump(mode="json")
            else:
                params[key] = value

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
            raise WoodglueRpcError(err["code"], err["message"], err.get("data"))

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
