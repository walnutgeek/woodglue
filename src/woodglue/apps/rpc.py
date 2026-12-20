"""
JSON-RPC 2.0 handler backed by a lythonic Namespace.

Dispatches JSON-RPC method calls to NamespaceNode callables, validates
parameters against Method.args, and returns standard JSON-RPC 2.0 responses.

Every request runs as a `woodglue.access.Caller` (see `woodglue.apps.authn`):

- No valid credential: `-32000 "Unauthorized"`.
- A Session-cookie request that is not `application/json` or comes from
  another origin: `-32003 "Cross-site request rejected"`.
- A namespace the Caller cannot see is reported as `-32601 "Method not found"`,
  so its existence does not leak.
- A visible namespace without a Grant for the method's Required Action
  (`call`, or the namespace action the node declares as `requires`):
  `-32003 "Forbidden: ..."`.
- DAG runs a call starts, and trigger changes it makes, record the Caller's
  User id as `initiated_by` (`anonymous` when auth is disabled).
- `system.*` methods check their own Grants (see `woodglue.apps.system_api`)
  and report a missing one as `-32003` too.

Errors raised by a node:

- `woodglue.rpc_errors.RpcError` (or a subclass, such as the standard ones
  in that module, which also lists every code) reports an application error
  to the client:
  the response error object is `{"code": exc.code, "message": exc.message}`,
  plus `"data"` when `exc.data` is not `None` (serialized like results).
  It is logged at WARNING with the method name, code and message, without a
  traceback, since it is an expected, client-caused failure.
- Opt-in is by subclassing only. Any other exception, even one with an
  integer `code` attribute (e.g. `urllib.error.HTTPError`), becomes
  `-32603 "Internal error"` with no message leaked to the client, and is
  logged at ERROR with its traceback. So does a `WoodglueRpcError` a nested
  client call raised.

`Dispatcher.prepare` does the resolution, access checks and parameter
validation above, and `PreparedCall.run` calls the node as its Caller;
`error_object` maps what a node raised. `system.submit` shares all three, so a
call submitted as an Operation (see `woodglue.apps.operation_runner`) fails
the same way a direct call does.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from dataclasses import dataclass
from typing import Any, cast

import tornado.web
from lythonic.compose.dag_provenance import initiated_by
from lythonic.compose.namespace import NamespaceNode
from pydantic import BaseModel, ValidationError
from pydantic_core import to_jsonable_python
from typing_extensions import override

from woodglue.access import AccessDenied, Caller, current_caller, required_action
from woodglue.apps.authn import AuthVia, authenticate, is_same_origin
from woodglue.mount import MountContext, current_mount
from woodglue.rpc_errors import (
    FORBIDDEN,
    INTERNAL_ERROR,
    INVALID_REQUEST,
    PARSE_ERROR,
    UNAUTHORIZED,
    Forbidden,
    InvalidParams,
    MethodNotFound,
    RpcError,
    WoodglueRpcError,
)

logger = logging.getLogger(__name__)

SYSTEM_PREFIX = "system"


def _error_response(
    code: int, message: str, request_id: Any = None, data: Any = None
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = serialize_result(data)
    return {
        "jsonrpc": "2.0",
        "error": error,
        "id": request_id,
    }


def serialize_result(result: Any) -> Any:
    """
    Serialize a result for JSON-RPC response. Anything pydantic can dump is
    converted (models in mode `json`); other objects fall back to `str()`.

    >>> from datetime import date
    >>> serialize_result({"day": date(2026, 1, 2), "pair": (1, 2)})
    {'day': '2026-01-02', 'pair': [1, 2]}
    """
    return to_jsonable_python(result, fallback=str)


def error_object(exc: BaseException, method: str) -> dict[str, Any]:
    """
    The JSON-RPC error object for an exception a method raised, logged as the
    module docstring describes. Shared by direct calls and Operations.
    """
    if isinstance(exc, AccessDenied):
        logger.warning("Access denied calling %s: %s", method, exc)
        return {"code": FORBIDDEN, "message": str(exc)}
    # An error from a nested client call; its code is not the caller's.
    if isinstance(exc, RpcError) and not isinstance(exc, WoodglueRpcError):
        # Expected, client-caused failure: no traceback.
        logger.warning("RPC error calling %s: %d %s", method, exc.code, exc.message)
        error: dict[str, Any] = {"code": exc.code, "message": exc.message}
        if exc.data is not None:
            error["data"] = serialize_result(exc.data)
        return error
    logger.exception("Internal error calling %s", method, exc_info=exc)
    return {"code": INTERNAL_ERROR, "message": "Internal error"}


@dataclass
class PreparedCall:
    """
    A method call that passed resolution, access checks and parameter
    validation, ready to `run`. `params` are the call's parameters as named
    JSON values, before models are built from them.
    """

    method: str
    node: NamespaceNode
    params: dict[str, Any]
    kwargs: dict[str, Any]
    caller: Caller | None
    mount: MountContext | None

    @property
    def is_async(self) -> bool:
        fn = self.node._decorated or self.node.method.o  # pyright: ignore[reportPrivateUsage]
        return inspect.iscoroutinefunction(fn)

    async def run(self, *, sync_in_thread: bool = False) -> Any:
        """
        Call the method as its Caller, in its namespace's mount, attributing
        any runs it starts to the Caller. With `sync_in_thread`, a sync method
        runs in a worker thread, which gets a copy of that context.
        """
        # Set current_mount context var for this namespace
        mount_token = current_mount.set(self.mount) if self.mount else None
        caller_token = current_caller.set(self.caller)
        try:
            with initiated_by(self.caller.user_id or "anonymous" if self.caller else None):
                if sync_in_thread and not self.is_async:
                    result = await asyncio.to_thread(self.node, **self.kwargs)
                else:
                    result = self.node(**self.kwargs)
                if inspect.isawaitable(result):
                    result = await result
                return result
        finally:
            current_caller.reset(caller_token)
            if mount_token is not None:
                current_mount.reset(mount_token)


class Dispatcher:
    """
    Resolves JSON-RPC method names to `PreparedCall`s. `method_index` maps
    each prefix to its exposed nodes; `mounts` maps a prefix to its mount.
    """

    def __init__(
        self,
        method_index: dict[str, dict[str, NamespaceNode]],
        mounts: dict[str, MountContext],
    ) -> None:
        self.method_index: dict[str, dict[str, NamespaceNode]] = method_index
        self.mounts: dict[str, MountContext] = mounts

    def prepare(self, caller: Caller | None, method: str, params: Any) -> PreparedCall:
        """
        Resolve `method` for `caller` and validate `params` (a JSON array,
        object, or `None`). Raises `RpcError` for an unknown or hidden method,
        a missing Grant, or invalid parameters.
        """
        # Resolve namespace and method via dot prefix
        dot_pos = method.find(".")
        prefix = method[:dot_pos] if dot_pos >= 0 else ""
        node = self.method_index.get(prefix, {}).get(method[dot_pos + 1 :])
        if (
            dot_pos < 0
            or node is None
            or (prefix != SYSTEM_PREFIX and caller is not None and not caller.can_see(prefix))
        ):
            raise MethodNotFound(f"Method not found: {method}")
        # System methods check the action they need against the namespace they touch.
        if prefix != SYSTEM_PREFIX and caller is not None:
            action = required_action(node.requires)
            if not caller.can(action, prefix):
                raise Forbidden(str(AccessDenied(action, prefix)))

        # Build kwargs from params
        method_args = node.method.args
        if params is None:
            named: dict[str, Any] = {}
        elif isinstance(params, list):
            # Positional params: zip with declared arg names
            named = {
                arg_info.name: value
                for arg_info, value in zip(method_args, cast(list[Any], params), strict=False)
            }
        elif isinstance(params, dict):
            named = dict(cast(dict[str, Any], params))
        else:
            raise InvalidParams("params must be an array or object")

        # Validate required params
        for arg_info in method_args:
            if not arg_info.is_optional and arg_info.name not in named:
                raise InvalidParams(f"Missing required parameter: {arg_info.name}")

        # Deserialize BaseModel params
        kwargs = dict(named)
        try:
            for arg_info in method_args:
                if (
                    arg_info.name in kwargs
                    and isinstance(arg_info.annotation, type)
                    and issubclass(arg_info.annotation, BaseModel)
                ):
                    kwargs[arg_info.name] = arg_info.annotation.model_validate(
                        kwargs[arg_info.name]
                    )
        except ValidationError as exc:
            raise InvalidParams(f"Invalid parameters: {exc}") from None

        return PreparedCall(
            method=method,
            node=node,
            params=named,
            kwargs=kwargs,
            caller=caller,
            mount=self.mounts.get(prefix),
        )


class JsonRpcHandler(tornado.web.RequestHandler):
    """Tornado handler that speaks JSON-RPC 2.0 over HTTP POST.

    Expects ``self.application.settings['namespaces']`` to be a dict mapping
    prefix strings to ``lythonic.compose.namespace.Namespace`` instances.
    """

    caller: Caller | None = None

    @override
    def prepare(self) -> None:
        self.set_header("Content-Type", "application/json")
        auth = authenticate(self)
        self.caller = auth.caller
        if self.caller is None:
            self._write_unauthorized()
            return
        # A cross-site form or `fetch` cannot send JSON without a CORS preflight,
        # which this server never answers, so the content type blocks most CSRF;
        # the origin check covers the rest.
        if auth.via == AuthVia.cookie and not (
            self.request.headers.get("Content-Type", "").startswith("application/json")
            and is_same_origin(self.request)
        ):
            self.write(_error_response(FORBIDDEN, "Cross-site request rejected"))
            self.finish()

    def _write_unauthorized(self) -> None:
        self.write(
            {
                "jsonrpc": "2.0",
                "error": {"code": UNAUTHORIZED, "message": "Unauthorized"},
                "id": None,
            }
        )
        self.finish()

    @override
    async def post(self) -> None:
        request_id: Any = None

        # Parse JSON body
        try:
            body = json.loads(self.request.body)
        except (json.JSONDecodeError, TypeError):
            self.write(_error_response(PARSE_ERROR, "Parse error"))
            return

        # Batch requests are not supported
        if isinstance(body, list):
            self.write(_error_response(INVALID_REQUEST, "Batch requests are not supported"))
            return

        request_id = body.get("id")

        # Validate required fields
        if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or "method" not in body:
            self.write(
                _error_response(
                    INVALID_REQUEST,
                    "Invalid Request: missing 'jsonrpc' or 'method'",
                    request_id,
                )
            )
            return

        method: str = body["method"]
        dispatcher: Dispatcher = self.application.settings["dispatcher"]
        try:
            call = dispatcher.prepare(self.caller, method, body.get("params"))
        except RpcError as exc:
            self.write(_error_response(exc.code, exc.message, request_id, exc.data))
            return
        try:
            result = await call.run()
        except Exception as exc:
            self.write({"jsonrpc": "2.0", "error": error_object(exc, method), "id": request_id})
            return

        # Return result
        self.write(
            {
                "jsonrpc": "2.0",
                "result": serialize_result(result),
                "id": request_id,
            }
        )
