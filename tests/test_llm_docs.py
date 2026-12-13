"""Tests for woodglue.apps.llm_docs generation."""

import json
from typing import Any

from lythonic.compose.namespace import Namespace
from pydantic import BaseModel, create_model

from woodglue.apps.llm_docs import (
    build_method_index,
    generate_llms_txt,
    generate_method_markdown,
    generate_openapi_spec,
)
from woodglue.config import NamespaceEntry


class ItemIn(BaseModel):
    name: str
    count: int


class ItemOut(BaseModel):
    label: str
    total: int


def create_item(input: ItemIn) -> ItemOut:
    """Create an item from input.

    This is a longer description that explains
    the full behavior of the method.
    """
    return ItemOut(label=input.name, total=input.count)


def simple_add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b


def _make_namespaces() -> dict[str, tuple[Namespace, NamespaceEntry]]:
    ns1 = Namespace()
    ns1.register(create_item, nsref="create_item", tags=["api"])

    ns2 = Namespace()
    ns2.register(simple_add, nsref="simple_add", tags=["api"])

    return {
        "items": (ns1, NamespaceEntry(gref="dummy")),
        "math": (ns2, NamespaceEntry(gref="dummy")),
    }


def test_generate_llms_txt():
    namespaces = _make_namespaces()
    index = build_method_index(namespaces)
    txt = generate_llms_txt(index)
    assert "# Woodglue API" in txt
    assert (
        "- [items.create_item](/docs/methods/items.create_item.md): Create an item from input."
        in txt
    )
    assert "- [math.simple_add](/docs/methods/math.simple_add.md): Add two numbers." in txt


def _identity(x: str) -> str:  # pyright: ignore[reportUnusedParameter]
    return x


def test_generate_llms_txt_no_docstring():
    """Methods without docstrings use the qualified name as teaser."""
    ns = Namespace()
    ns.register(_identity, nsref="identity", tags=["api"])
    index = build_method_index({"misc": (ns, NamespaceEntry(gref="dummy"))})
    txt = generate_llms_txt(index)
    assert "- [misc.identity](/docs/methods/misc.identity.md)" in txt


def test_expose_api_false_excluded_from_method_index():
    """Namespaces with expose_api=False are excluded from the method index."""
    ns_exposed = Namespace()
    ns_exposed.register(simple_add, nsref="simple_add", tags=["api"])
    ns_hidden = Namespace()
    ns_hidden.register(create_item, nsref="create_item", tags=["api"])

    namespaces = {
        "exposed": (ns_exposed, NamespaceEntry(gref="dummy")),
        "hidden": (ns_hidden, NamespaceEntry(gref="dummy", expose_api=False)),
    }
    index = build_method_index(namespaces)
    assert "exposed" in index
    assert "hidden" not in index


def test_generate_method_markdown_with_basemodel():
    namespaces = _make_namespaces()
    index = build_method_index(namespaces)
    md = generate_method_markdown("items", "create_item", index["items"]["create_item"])
    assert "# items.create_item" in md
    assert "Create an item from input." in md
    assert "## Parameters" in md
    assert "| input | ItemIn |" in md
    assert "## Returns" in md
    assert "`ItemOut`" in md
    assert "## Referenced Models" in md
    assert "### ItemIn" in md
    assert "### ItemOut" in md
    assert "| name | str |" in md
    assert "| count | int |" in md
    assert "| label | str |" in md
    assert "| total | int |" in md


def test_generate_method_markdown_simple_types():
    namespaces = _make_namespaces()
    index = build_method_index(namespaces)
    md = generate_method_markdown("math", "simple_add", index["math"]["simple_add"])
    assert "# math.simple_add" in md
    assert "## Parameters" in md
    assert "| a | int |" in md
    assert "| b | int |" in md
    assert "## Referenced Models" not in md


def test_generate_openapi_spec():
    namespaces = _make_namespaces()
    index = build_method_index(namespaces)
    spec = generate_openapi_spec(index)
    assert spec["openapi"] == "3.0.3"
    assert "/rpc/items.create_item" in spec["paths"]
    assert "/rpc/math.simple_add" in spec["paths"]


def test_openapi_x_global_ref():
    namespaces = _make_namespaces()
    index = build_method_index(namespaces)
    spec = generate_openapi_spec(index)
    # Check x-global-ref on request body schema (BaseModel param)
    create_op = spec["paths"]["/rpc/items.create_item"]["post"]
    req_schema = create_op["requestBody"]["content"]["application/json"]["schema"]
    input_prop = req_schema["properties"]["input"]
    assert "x-global-ref" in input_prop
    assert input_prop["x-global-ref"].endswith(":ItemIn")
    # Check x-global-ref on response schema (BaseModel return)
    resp_schema = create_op["responses"]["200"]["content"]["application/json"]["schema"]
    assert "x-global-ref" in resp_schema
    assert resp_schema["x-global-ref"].endswith(":ItemOut")
    # Simple types should NOT have x-global-ref
    add_op = spec["paths"]["/rpc/math.simple_add"]["post"]
    add_resp = add_op["responses"]["200"]["content"]["application/json"]["schema"]
    assert "x-global-ref" not in add_resp


def list_items(prefix: str) -> list[ItemOut]:
    return [ItemOut(label=prefix, total=1)]


def maybe_item(key: str) -> ItemOut | None:
    return None if key else ItemOut(label=key, total=0)


def items_by_key(inputs: list[ItemIn], tags: dict[str, int]) -> dict[str, ItemOut]:
    return {i.name: ItemOut(label=i.name, total=i.count + len(tags)) for i in inputs}


def _composite_spec() -> dict[str, Any]:
    ns = Namespace()
    for fn in (list_items, maybe_item, items_by_key):
        ns.register(fn, nsref=fn.__name__, tags=["api"])
    index = build_method_index({"c": (ns, NamespaceEntry(gref="dummy"))})
    return generate_openapi_spec(index)


def _op(spec: dict[str, Any], name: str) -> dict[str, Any]:
    return spec["paths"][f"/rpc/c.{name}"]["post"]


def _response_schema(spec: dict[str, Any], name: str) -> dict[str, Any]:
    return _op(spec, name)["responses"]["200"]["content"]["application/json"]["schema"]


def _deref(spec: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """Follow a `#/components/schemas/...` reference, unwrapping a single-`allOf` wrapper."""
    if len(schema.get("allOf", [])) == 1:
        schema = schema["allOf"][0]
    ref = schema.get("$ref")
    if ref is None:
        return schema
    assert ref.startswith("#/components/schemas/")
    return spec["components"]["schemas"][ref.removeprefix("#/components/schemas/")]


def test_openapi_list_of_models_return():
    spec = _composite_spec()
    schema = _response_schema(spec, "list_items")
    assert schema["type"] == "array"
    item = _deref(spec, schema["items"])
    assert set(item["properties"]) == {"label", "total"}
    assert schema["x-global-ref"].startswith("list[")
    assert schema["x-global-ref"].endswith(":ItemOut]")


def test_openapi_optional_and_dict_of_models_return():
    spec = _composite_spec()
    maybe = _response_schema(spec, "maybe_item")
    assert maybe["x-global-ref"].endswith(":ItemOut | None")
    variants = [_deref(spec, s) for s in maybe["anyOf"]]
    assert {"type": "null"} in variants
    assert any(set(v.get("properties", {})) == {"label", "total"} for v in variants)

    by_key = _response_schema(spec, "items_by_key")
    assert by_key["type"] == "object"
    assert set(_deref(spec, by_key["additionalProperties"])["properties"]) == {"label", "total"}
    assert by_key["x-global-ref"].startswith("dict[str, ")


def test_openapi_non_primitive_params():
    spec = _composite_spec()
    props = _op(spec, "items_by_key")["requestBody"]["content"]["application/json"]["schema"][
        "properties"
    ]
    inputs = props["inputs"]
    assert inputs["type"] == "array"
    assert set(_deref(spec, inputs["items"])["properties"]) == {"name", "count"}
    assert inputs["x-global-ref"].endswith(":ItemIn]")
    # Builtin-only composites get a real schema but need no reference.
    assert props["tags"] == {"type": "object", "additionalProperties": {"type": "integer"}}


class Shelf(BaseModel):
    items: list[ItemOut]


# Same class name as `ItemOut` above, from another module.
OtherItemOut = create_model("ItemOut", __module__="tests.other_models", code=(str, ...))


def get_shelf(single: ItemIn) -> Shelf:
    return Shelf(items=[ItemOut(label=single.name, total=single.count)])


def other_item(code: str) -> OtherItemOut:  # pyright: ignore[reportInvalidTypeForm, reportUnknownParameterType]
    return OtherItemOut(code=code)


def _rich_spec() -> dict[str, Any]:
    ns = Namespace()
    for fn in (create_item, list_items, maybe_item, items_by_key, get_shelf, other_item):
        ns.register(fn, nsref=fn.__name__, tags=["api"])
    index = build_method_index({"c": (ns, NamespaceEntry(gref="dummy"))})
    return generate_openapi_spec(index)


def _all_refs(node: Any) -> list[str]:
    if isinstance(node, dict):
        own = [node["$ref"]] if isinstance(node.get("$ref"), str) else []
        return own + [r for v in node.values() for r in _all_refs(v)]
    if isinstance(node, list):
        return [r for v in node for r in _all_refs(v)]
    return []


def _resolve_pointer(doc: dict[str, Any], ref: str) -> Any:
    assert ref.startswith("#/"), ref
    target: Any = doc
    for part in ref.removeprefix("#/").split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(target, dict) or part not in target:
            raise AssertionError(f"Dangling $ref {ref!r}")
        target = target[part]
    return target


def test_openapi_every_ref_resolves():
    spec = _rich_spec()
    refs = _all_refs(spec)
    assert refs, "expected the spec to use shared component schemas"
    for ref in refs:
        _resolve_pointer(spec, ref)
    assert "$defs" not in json.dumps(spec)


def test_openapi_single_model_uses_components():
    spec = _rich_spec()
    resp = _response_schema(spec, "create_item")
    assert resp["x-global-ref"].endswith(":ItemOut")
    assert set(_deref(spec, resp)["properties"]) == {"label", "total"}
    shelf = _deref(spec, _response_schema(spec, "get_shelf"))
    assert set(_deref(spec, shelf["properties"]["items"]["items"])["properties"]) == {
        "label",
        "total",
    }


def test_openapi_same_named_models_do_not_collide():
    spec = _rich_spec()
    mine = _deref(spec, _response_schema(spec, "create_item"))
    other = _deref(spec, _response_schema(spec, "other_item"))
    assert set(mine["properties"]) == {"label", "total"}
    assert set(other["properties"]) == {"code"}
    assert spec == _rich_spec()
