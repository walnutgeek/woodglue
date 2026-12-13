"""Tests for woodglue.type_ref beyond the doctests: errors, resolver, pydantic generics."""

from __future__ import annotations

from typing import Annotated, Generic, Literal, TypeVar

from pydantic import BaseModel, Field

from woodglue.hello import HelloIn, HelloOut

T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    items: list[T]


def test_round_trip_model_composites():
    from woodglue.type_ref import format_type_ref, parse_type_ref

    for ann in [
        HelloOut,
        list[HelloOut],
        HelloOut | None,
        dict[str, HelloOut],
        list[HelloOut] | int | None,
        Page[HelloOut],
    ]:
        ref = format_type_ref(ann)
        assert ref is not None, ann
        assert parse_type_ref(ref) == ann, ref
    assert format_type_ref(HelloOut) == "woodglue.hello:HelloOut"
    assert format_type_ref(Page[HelloOut]) == "tests.test_type_ref:Page[woodglue.hello:HelloOut]"


def test_format_unwraps_annotated_and_rejects_inexpressible():
    from woodglue.type_ref import format_type_ref

    assert format_type_ref(Annotated[list[HelloOut], Field(min_length=1)]) == (
        "list[woodglue.hello:HelloOut]"
    )
    assert format_type_ref(list[Literal["a"]]) is None
    assert format_type_ref(dict[str, T]) is None  # pyright: ignore[reportGeneralTypeIssues]

    class Local(BaseModel):
        x: int

    assert format_type_ref(Local) is None


def test_parse_rejects_malformed_and_unknown_names():
    from woodglue.type_ref import parse_type_ref

    for bad in ["list[", "list[int", "int]", "int |", "list[int]]", "x = 1", "os", "eval[int]"]:
        try:
            parse_type_ref(bad)
            raise AssertionError(f"Expected ValueError for {bad!r}")
        except ValueError:
            pass


def test_parse_unresolvable_gref_raises_import_error():
    from woodglue.type_ref import parse_type_ref

    for bad in ["no_such_module_xyz:Thing", "list[woodglue.hello:NoSuchClass]", "os:getcwd"]:
        try:
            parse_type_ref(bad)
            raise AssertionError(f"Expected ImportError for {bad!r}")
        except ImportError:
            pass


def test_parse_offers_each_gref_to_resolver():
    from woodglue.type_ref import parse_type_ref

    seen: list[str] = []

    def resolver(gref: str) -> type | None:
        seen.append(gref)
        return HelloOut if gref == "remote.pkg:Out" else None

    ann = parse_type_ref("dict[str, remote.pkg:Out] | woodglue.hello:HelloIn", resolver)
    assert ann == dict[str, HelloOut] | HelloIn
    assert seen == ["remote.pkg:Out", "woodglue.hello:HelloIn"]
