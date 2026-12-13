"""
Type references: a small text language naming a type annotation, published by
the server as the `x-global-ref` of a schema and turned back into an annotation
by clients.

A plain class is its `GlobalRef`, `module.path:QualName`, so a single model's
reference is the same string servers have always published. Composite
annotations combine those with builtin names, subscripts and unions:

```
expr  := term ("|" term)*
term  := atom ("[" expr ("," expr)* "]")?
atom  := "..." | builtin | gref
gref  := dotted.module ":" Dotted.QualName
```

`builtin` is one of `int`, `float`, `str`, `bool`, `bytes`, `None`, `Any`,
`list`, `dict`, `set`, `frozenset` and `tuple`. Parsing never evaluates the
text: bare names come only from that table and each `gref` is imported with
`GlobalRef` and must name a class.
"""

from __future__ import annotations

import operator
import re
import types
import typing
from collections.abc import Callable
from functools import reduce
from typing import Any

from lythonic import GlobalRef
from pydantic import TypeAdapter

_BUILTINS: dict[str, Any] = {
    "int": int,
    "float": float,
    "str": str,
    "bool": bool,
    "bytes": bytes,
    "None": None,
    "Any": Any,
    "list": list,
    "dict": dict,
    "set": set,
    "frozenset": frozenset,
    "tuple": tuple,
}
_BUILTIN_NAMES: dict[Any, str] = {v: k for k, v in _BUILTINS.items()} | {type(None): "None"}


def _builtin_name(annotation: Any) -> str | None:
    try:
        return _BUILTIN_NAMES.get(annotation)
    except TypeError:  # unhashable annotation
        return None


def _format(annotation: Any) -> tuple[str, bool] | None:
    """The reference text and whether it names any class, or `None` if unformattable."""
    name = _builtin_name(annotation)
    if name is not None:
        return name, False
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is typing.Annotated:
        return _format(args[0])
    if origin is types.UnionType or origin is typing.Union:  # pyright: ignore[reportDeprecated]
        return _join(" | ", args)
    if origin is None:
        # A parametrized pydantic generic model is a real subclass, not a generic alias.
        meta = getattr(annotation, "__pydantic_generic_metadata__", None)
        if meta and meta.get("origin") is not None and meta.get("args"):
            origin, args = meta["origin"], meta["args"]
    if origin is not None:
        head = _format(origin)
        inner = _join(", ", args)
        if head is None or inner is None:
            return None
        return f"{head[0]}[{inner[0]}]", head[1] or inner[1]
    if annotation is Ellipsis:
        return "...", False
    if not isinstance(annotation, type) or annotation.__module__ == "builtins":
        return None
    if "<locals>" in annotation.__qualname__:
        return None
    return f"{annotation.__module__}:{annotation.__qualname__}", True


def _join(sep: str, args: tuple[Any, ...]) -> tuple[str, bool] | None:
    parts = [_format(a) for a in args]
    if not parts or any(p is None for p in parts):
        return None
    return sep.join(p[0] for p in parts if p), any(p[1] for p in parts if p)


def format_type_ref(annotation: Any) -> str | None:
    """
    The type reference for `annotation`, or `None` when it names no importable
    class (plain builtins need no reference) or uses a construct the language
    cannot express (`Literal`, type variables, classes defined in a function).

    >>> from datetime import date
    >>> format_type_ref(date)
    'datetime:date'
    >>> format_type_ref(list[date])
    'list[datetime:date]'
    >>> format_type_ref(date | None)
    'datetime:date | None'
    >>> format_type_ref(dict[str, list[date]])
    'dict[str, list[datetime:date]]'
    >>> format_type_ref(tuple[date, ...])
    'tuple[datetime:date, ...]'
    >>> format_type_ref(list[int]) is None
    True
    """
    formatted = _format(annotation)
    if formatted is None or not formatted[1]:
        return None
    return formatted[0]


def parse_type_ref(ref: str, resolver: Callable[[str], type | None] | None = None) -> Any:
    """
    Turn a type reference back into an annotation usable with `TypeAdapter`.

    Each `gref` is first offered to `resolver`, if given; when it returns `None`
    the class is imported. Raises `ValueError` for malformed text and
    `ImportError` for a `gref` that cannot be resolved to a class.

    >>> parse_type_ref('datetime:date')
    <class 'datetime.date'>
    >>> parse_type_ref('list[datetime:date] | None')
    list[datetime.date] | None
    >>> parse_type_ref('dict[str, tuple[int, ...]]')
    dict[str, tuple[int, ...]]
    """
    tokens = _TOKEN_RE.findall(ref)
    if "".join(tokens) != re.sub(r"\s+", "", ref):
        raise ValueError(f"Invalid type reference: {ref!r}")
    pos = 0

    def peek() -> str | None:
        return tokens[pos] if pos < len(tokens) else None

    def take(expected: str | None = None) -> str:
        nonlocal pos
        tok = peek()
        if tok is None or (expected is not None and tok != expected):
            raise ValueError(f"Invalid type reference: {ref!r}")
        pos += 1
        return tok

    def expr() -> Any:
        members = [term()]
        while peek() == "|":
            take("|")
            members.append(term())
        if len(members) == 1:
            return members[0]
        return reduce(operator.or_, [type(None) if m is None else m for m in members])

    def term() -> Any:
        head = atom(take())
        if peek() != "[":
            return head
        take("[")
        args = [expr()]
        while peek() == ",":
            take(",")
            args.append(expr())
        take("]")
        return head[tuple(args)] if len(args) > 1 else head[args[0]]

    def atom(tok: str) -> Any:
        if tok == "...":
            return Ellipsis
        if tok in _BUILTINS:
            return _BUILTINS[tok]
        if ":" not in tok:
            raise ValueError(f"Unknown name {tok!r} in type reference: {ref!r}")
        return _resolve_class(tok, resolver)

    result = expr()
    if peek() is not None:
        raise ValueError(f"Invalid type reference: {ref!r}")
    return result


_TOKEN_RE = re.compile(r"\.\.\.|[A-Za-z_][\w.]*(?::[A-Za-z_][\w.]*)?|[\[\],|]")


def _resolve_class(gref: str, resolver: Callable[[str], type | None] | None) -> type:
    cls = resolver(gref) if resolver is not None else None
    if cls is None:
        try:
            cls = GlobalRef(gref).get_instance()
        except Exception as exc:
            raise ImportError(f"Cannot import {gref!r}") from exc
    if not isinstance(cls, type):
        raise ImportError(f"{gref!r} is not a class")
    return cls


_ADAPTERS: dict[Any, TypeAdapter[Any]] = {}


def type_adapter(annotation: Any) -> TypeAdapter[Any]:
    """
    A `TypeAdapter` for `annotation`, cached because building one compiles a
    validator. Unhashable annotations are not cached.

    >>> type_adapter(list[int]).validate_python(["1", 2])
    [1, 2]
    """
    try:
        return _ADAPTERS[annotation]
    except KeyError:
        adapter = _ADAPTERS[annotation] = TypeAdapter(annotation)
        return adapter
    except TypeError:
        return TypeAdapter(annotation)
