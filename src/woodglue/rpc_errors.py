"""
JSON-RPC error codes and the exception classes that carry them, shared by the
server (nodes raise them) and the client (it raises them again). Imports no
server or HTTP dependencies.

Error codes woodglue uses:

| Code     | Class            | Meaning                                         |
|----------|------------------|-------------------------------------------------|
| `-32700` | `ParseError`     | Request body is not valid JSON                  |
| `-32600` | `InvalidRequest` | Not a JSON-RPC 2.0 request (or a batch)         |
| `-32601` | `MethodNotFound` | No such method, or its namespace is not visible |
| `-32602` | `InvalidParams`  | Invalid parameters                              |
| `-32603` | `InternalError`  | Unexpected server failure; details not leaked   |
| `-32000` | `Unauthorized`   | No valid credential                             |
| `-32001` | `NotFound`       | A requested entity does not exist               |
| `-32003` | `Forbidden`      | The Caller lacks a Grant, or cross-site request |
| `-32004` | `Conflict`       | The request conflicts with current state        |

Each class has a constant of the same name for its code (`InvalidParams` and
`INVALID_PARAMS`). The JSON-RPC 2.0 reserved codes keep the names the spec
gives them; woodglue's own codes are named for what they mean.

A node reports an application error by raising `RpcError` or a subclass
(see `woodglue.apps.rpc` for how the server reports it). Apps reuse these classes or subclass them, e.g.
`class TickerNotFound(NotFound)`; a subclass keeps its parent's code unless it
sets its own.

`WoodglueRpcError` is what `woodglue.client` raises. `client_error()` builds
it from a response error object: a code in the table above becomes a class that
subclasses both the standard class and `WoodglueRpcError`, so a caller can
catch `NotFound` or `WoodglueRpcError` alike. Any other code is a plain
`WoodglueRpcError`. App-specific subclasses are not reconstructed; the client
sees their standard parent.

>>> e = client_error({"code": -32001, "message": "no AAPL", "data": {"key": "AAPL"}})
>>> (type(e).__name__, isinstance(e, NotFound), isinstance(e, WoodglueRpcError))
('NotFound', True, True)
>>> (e.code, e.message, e.data, str(e))
(-32001, 'no AAPL', {'key': 'AAPL'}, 'JSON-RPC error -32001: no AAPL')
>>> type(client_error({"code": -32010, "message": "x"})) is WoodglueRpcError
True
"""

from __future__ import annotations

from typing import Any, overload

from typing_extensions import override

# JSON-RPC 2.0 standard error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

# Server-defined error codes
UNAUTHORIZED = -32000
NOT_FOUND = -32001
FORBIDDEN = -32003
CONFLICT = -32004


class RpcError(Exception):
    """
    Application-level JSON-RPC error that a node may raise to report a
    client-visible failure. `str(exc)` is the message.

    Construct as `RpcError(code, message, data=None)`, or set `code` as a
    class attribute on a subclass and construct it from just a message
    (`data` is then keyword-only):

    >>> class NotFound(RpcError):
    ...     code = -32001
    >>> e = NotFound("missing", data={"k": 1})
    >>> (e.code, e.message, e.data, str(e))
    (-32001, 'missing', {'k': 1}, 'missing')
    >>> RpcError(-32010, "x").code
    -32010
    """

    code: int
    message: str
    data: Any

    @overload
    def __init__(self, code: int, message: str, /, data: Any = None) -> None: ...
    @overload
    def __init__(self, message: str, /, *, data: Any = None) -> None: ...
    def __init__(
        self, code_or_message: int | str, message: str | None = None, /, data: Any = None
    ) -> None:
        if isinstance(code_or_message, str):
            if message is not None:
                raise TypeError("RpcError(message, ...) takes `data` only as a keyword")
            class_code = getattr(type(self), "code", None)
            if not isinstance(class_code, int):
                raise TypeError(f"{type(self).__name__} has no class-level `code`; pass one")
            message = code_or_message
        else:
            if message is None:
                raise TypeError("RpcError(code, message) requires a message")
            self.code = code_or_message
        self.message = message
        self.data = data
        super().__init__(message)


class ParseError(RpcError):
    code: int = PARSE_ERROR


class InvalidRequest(RpcError):
    code: int = INVALID_REQUEST


class MethodNotFound(RpcError):
    code: int = METHOD_NOT_FOUND


class InvalidParams(RpcError):
    code: int = INVALID_PARAMS


class InternalError(RpcError):
    code: int = INTERNAL_ERROR


class Unauthorized(RpcError):
    code: int = UNAUTHORIZED


class NotFound(RpcError):
    code: int = NOT_FOUND


class Forbidden(RpcError):
    code: int = FORBIDDEN


class Conflict(RpcError):
    code: int = CONFLICT


STANDARD_ERRORS: dict[int, type[RpcError]] = {
    cls.code: cls
    for cls in (
        ParseError,
        InvalidRequest,
        MethodNotFound,
        InvalidParams,
        InternalError,
        Unauthorized,
        NotFound,
        Forbidden,
        Conflict,
    )
}
"""Standard error class for each code woodglue uses."""


class WoodglueRpcError(RpcError):
    """
    Raised by the client when the server returns a JSON-RPC error response.
    `data` is the error object's optional `data` member, or `None` when absent.

    It is an `RpcError`, but the server does not relay one a node lets escape
    (e.g. from a nested call to another server): that is reported as an internal
    error, since the upstream code (say `Unauthorized`) need not hold for the
    caller. Re-raise a standard class explicitly to pass an error on.
    """

    def __init__(self, code: int, message: str, data: Any | None = None):
        super().__init__(code, message, data)

    @override
    def __str__(self) -> str:
        return f"JSON-RPC error {self.code}: {self.message}"


# Each `cls` is a strict subclass of `RpcError`, so the MRO is consistent at
# runtime; pyright only sees `type[RpcError]` before its own subclass.
_client_classes: dict[int, type[WoodglueRpcError]] = {
    code: type(cls.__name__, (cls, WoodglueRpcError), {"__module__": __name__})  # pyright: ignore[reportGeneralTypeIssues]
    for code, cls in STANDARD_ERRORS.items()
}


def client_error(error: dict[str, Any]) -> WoodglueRpcError:
    """
    The exception for a JSON-RPC response `error` object: an instance of the
    standard class for its code (that is also a `WoodglueRpcError`), or a plain
    `WoodglueRpcError` for any other code.
    """
    code: int = error["code"]
    cls = _client_classes.get(code, WoodglueRpcError)
    return cls(code, error["message"], error.get("data"))
