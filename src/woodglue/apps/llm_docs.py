"""
LLM-friendly documentation generation for woodglue namespaces.

Generates three artifact types:
- `llms.txt`: index of all methods with one-line teasers
- Per-method markdown: full docs with parameters, return types, referenced models
- OpenAPI 3.0.3 spec: standard API spec
"""

from __future__ import annotations

import inspect
import types
import typing
from typing import Any

import tornado.web
from lythonic.compose import Method
from lythonic.compose.namespace import Namespace, NamespaceNode
from pydantic import BaseModel, TypeAdapter
from typing_extensions import override

from woodglue.access import Action, Caller, required_action
from woodglue.apps.authn import authenticate
from woodglue.config import NamespaceEntry
from woodglue.type_ref import format_type_ref


def walk_namespace(ns: Namespace) -> list[tuple[str, NamespaceNode]]:
    """Return `(nsref, node)` pairs for every NamespaceNode in `ns`."""
    return list(ns._nodes.items())  # pyright: ignore[reportPrivateUsage]


API_TAG = "api"


def build_method_index(
    namespaces: dict[str, tuple[Namespace, NamespaceEntry]],
) -> dict[str, dict[str, NamespaceNode]]:
    """
    Build a flat lookup: `{prefix: {leaf_name: node}}`.

    Only includes methods tagged with `"api"` from namespaces where
    `expose_api` is True. This resolves the nested namespace structure
    into a simple two-level dict suitable for both RPC dispatch and
    documentation generation.
    """
    index: dict[str, dict[str, NamespaceNode]] = {}
    for prefix, (ns, entry) in namespaces.items():
        if not entry.expose_api:
            continue
        methods: dict[str, NamespaceNode] = {}
        for leaf_name, node in walk_namespace(ns):
            if API_TAG in node.tags:
                methods[leaf_name] = node
        if methods:
            index[prefix] = methods
    return index


def _docstring_teaser(doc: str | None) -> str:
    """Extract the first line of a docstring as a teaser."""
    if not doc:
        return ""
    return doc.strip().split("\n")[0].strip()


def _type_display(annotation: Any) -> str:
    """Human-readable name for a type annotation."""
    if annotation is None or annotation is inspect.Parameter.empty:
        return "str"
    if hasattr(annotation, "__name__"):
        return annotation.__name__
    return str(annotation)


def _is_basemodel(annotation: Any) -> bool:
    """Check if annotation is a BaseModel subclass."""
    return isinstance(annotation, type) and issubclass(annotation, BaseModel)


def _resolve_annotations(method: Method) -> dict[str, Any]:
    """Resolve stringified annotations (from `from __future__ import annotations`)."""
    try:
        return typing.get_type_hints(method.o)
    except Exception:
        return {}


def _unwrap_annotation(ann: Any) -> Any:
    """Extract the inner type from generic wrappers like list[X] | None."""
    # Unwrap union (X | None → X) then list (list[X] → X), recursively
    while True:
        origin = getattr(ann, "__origin__", None)
        if isinstance(ann, types.UnionType) or origin is typing.Union:  # pyright: ignore[reportDeprecated]
            type_args = getattr(ann, "__args__", ())
            non_none = [a for a in type_args if a is not type(None)]
            if len(non_none) == 1:
                ann = non_none[0]
                continue
        if origin is list:
            type_args = getattr(ann, "__args__", ())
            if type_args:
                ann = type_args[0]
                continue
        break
    return ann


def _collect_referenced_models(method: Method) -> list[type[BaseModel]]:
    """
    Collect all BaseModel types referenced by a method's args and return type,
    recursively expanding nested models.
    """
    resolved = _resolve_annotations(method)
    seen: set[type[BaseModel]] = set()
    queue: list[type[BaseModel]] = []

    def _check(ann: Any) -> None:
        ann = _unwrap_annotation(ann)
        if _is_basemodel(ann):
            assert isinstance(ann, type) and issubclass(ann, BaseModel)
            if ann not in seen:
                seen.add(ann)
                queue.append(ann)

    for arg in method.args:
        ann = resolved.get(arg.name, arg.annotation)
        _check(ann)

    ret = resolved.get("return", method.return_annotation)
    _check(ret)

    # Expand nested models
    i = 0
    while i < len(queue):
        model = queue[i]
        for field_info in model.model_fields.values():
            _check(field_info.annotation)
        i += 1

    return queue


def _render_model_table(model: type[BaseModel]) -> str:
    """Render a BaseModel's fields as a markdown table."""
    lines = [
        f"### {model.__name__}",
        "",
        "| Field | Type | Required | Default | Description |",
        "|-------|------|----------|---------|-------------|",
    ]
    for name, field in model.model_fields.items():
        ftype = _type_display(field.annotation)
        required = "yes" if field.is_required() else "no"
        default = "-" if field.is_required() else repr(field.default)
        desc = field.description or "-"
        lines.append(f"| {name} | {ftype} | {required} | {default} | {desc} |")
    return "\n".join(lines)


# ---- llms.txt generation ----


def generate_llms_txt(method_index: dict[str, dict[str, NamespaceNode]]) -> str:
    """
    Generate an `llms.txt` index listing all methods in the method index.
    """
    lines = [
        "# Woodglue API",
        "",
        "> JSON-RPC 2.0 server",
        "",
        "## Methods",
        "",
    ]

    for prefix in sorted(method_index):
        for leaf_name, node in sorted(method_index[prefix].items()):
            teaser = _docstring_teaser(node.method.doc)
            qualified = f"{prefix}.{leaf_name}"
            # Replace ':' with '/' in doc URLs for cleaner paths
            doc_path = qualified.replace(":", "/")
            doc_link = f"/docs/methods/{doc_path}.md"
            line = f"- [{qualified}]({doc_link})"
            if teaser:
                line += f": {teaser}"
            action = required_action(node.requires)
            if action != Action.call:
                line += f" (requires `{action}`)"
            lines.append(line)
    lines.append("")
    return "\n".join(lines)


# ---- Per-method markdown generation ----


def generate_method_markdown(prefix: str, method_name: str, node: NamespaceNode) -> str:
    """
    Generate full markdown documentation for a single method.
    """
    method = node.method
    resolved = _resolve_annotations(method)
    qualified = f"{prefix}.{method_name}"

    doc = method.doc or ""
    full_doc = doc.strip() if doc else ""

    lines = [f"# {qualified}", "", full_doc, ""]
    action = required_action(node.requires)
    if action != Action.call:
        lines.extend([f"Requires the `{action}` action on `{prefix}`.", ""])
    lines.extend(
        [
            "## Parameters",
            "",
            "| Name | Type | Required | Description |",
            "|------|------|----------|-------------|",
        ]
    )

    for arg in method.args:
        ann = resolved.get(arg.name, arg.annotation)
        atype = _type_display(ann)
        required = "no" if arg.is_optional else "yes"
        desc = arg.description or "-"
        lines.append(f"| {arg.name} | {atype} | {required} | {desc} |")

    # Return type
    ret = resolved.get("return", method.return_annotation)
    if ret is not None and ret is not inspect.Parameter.empty:
        lines.extend(["", "## Returns", "", f"`{_type_display(ret)}`"])

    # Referenced models
    models = _collect_referenced_models(method)
    if models:
        lines.extend(["", "## Referenced Models", ""])
        for model in models:
            lines.append(_render_model_table(model))
            lines.append("")

    lines.append("")
    return "\n".join(lines)


# ---- OpenAPI generation ----


_COMPONENTS_REF_TEMPLATE = "#/components/schemas/{model}"

_PRIMITIVE_SCHEMAS: dict[Any, dict[str, Any]] = {
    None: {"type": "string"},
    inspect.Parameter.empty: {"type": "string"},
    int: {"type": "integer"},
    float: {"type": "number"},
    str: {"type": "string"},
    bool: {"type": "boolean"},
}


def _annotation_schemas(
    annotations: list[Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    JSON Schemas for `annotations`, in order, and the `components/schemas` they
    reference.

    Every model is emitted once into the shared components and referenced by
    `$ref`, so the document has no per-fragment `$defs`. Pydantic names a
    component after its class, qualifying it with the module only when two
    classes share a name, so names are stable for a given set of methods.

    Annotations that involve importable classes (a `BaseModel`, `list[Model]`,
    `Model | None`, ...) get an `x-global-ref` vendor extension holding their
    `woodglue.type_ref` reference for smart client deserialization; for a single
    class that is its `module:QualName`. A bare `$ref` is wrapped in `allOf`,
    since OpenAPI 3.0 ignores the siblings of a `$ref`. An annotation
    pydantic cannot describe gets the unconstrained schema `{}`.
    """
    schemas: list[dict[str, Any]] = []
    adapters: dict[int, TypeAdapter[Any]] = {}
    for i, annotation in enumerate(annotations):
        try:
            primitive = _PRIMITIVE_SCHEMAS.get(annotation)
        except TypeError:  # unhashable annotation
            primitive = None
        if primitive is not None:
            schemas.append(dict(primitive))
            continue
        schemas.append({})
        try:
            adapter: TypeAdapter[Any] = TypeAdapter(annotation)
            # Checked one by one so a single bad annotation cannot fail the batch.
            adapter.json_schema()
        except Exception:
            continue
        adapters[i] = adapter

    if not adapters:
        return schemas, {}
    by_key, defs = TypeAdapter.json_schemas(
        [(i, "validation", adapter) for i, adapter in adapters.items()],
        ref_template=_COMPONENTS_REF_TEMPLATE,
    )
    for (i, _mode), generated in by_key.items():
        schema: dict[str, Any] = {"allOf": [generated]} if set(generated) == {"$ref"} else generated
        gref = format_type_ref(annotations[i])
        if gref is not None:
            schema["x-global-ref"] = gref
        schemas[i] = schema
    return schemas, defs.get("$defs", {})


def _json_safe_default(value: Any) -> Any:
    """Return a JSON-serializable representation of a default value."""
    if isinstance(value, str | int | float | bool | type(None)):
        return value
    return str(value)


def generate_openapi_spec(
    method_index: dict[str, dict[str, NamespaceNode]],
) -> dict[str, Any]:
    """Build an OpenAPI 3.0.3 spec dict from the method index."""
    entries = [
        (f"{prefix}.{leaf_name}", node)
        for prefix in sorted(method_index)
        for leaf_name, node in sorted(method_index[prefix].items())
    ]
    # Every annotation is described in one pass so models share component schemas.
    annotations: list[Any] = []
    for _qualified, node in entries:
        annotations.extend(arg.annotation for arg in node.method.args)
        annotations.append(node.method.return_annotation)
    schemas, components = _annotation_schemas(annotations)
    next_schema = iter(schemas)

    paths: dict[str, Any] = {}
    for qualified, node in entries:
        method = node.method
        path = f"/rpc/{qualified}"

        properties: dict[str, Any] = {}
        required: list[str] = []
        for arg in method.args:
            prop = next(next_schema)
            if arg.description:
                prop["description"] = arg.description
            if arg.default is not None and arg.default is not inspect.Parameter.empty:
                prop["default"] = _json_safe_default(arg.default)
            properties[arg.name] = prop
            if not arg.is_optional:
                required.append(arg.name)

        request_body_schema: dict[str, Any] = {
            "type": "object",
            "properties": properties,
        }
        if required:
            request_body_schema["required"] = required

        response_schema = next(next_schema)
        ret = method.return_annotation
        if ret is None or ret is inspect.Parameter.empty:
            response_schema = {"type": "object"}

        summary = _docstring_teaser(method.doc)
        operation: dict[str, Any] = {
            "summary": summary or qualified,
            "operationId": qualified,
            "requestBody": {
                "required": bool(required),
                "content": {
                    "application/json": {
                        "schema": request_body_schema,
                    }
                },
            },
            "responses": {
                "200": {
                    "description": "Successful response",
                    "content": {
                        "application/json": {
                            "schema": response_schema,
                        }
                    },
                }
            },
        }
        if method.doc:
            operation["description"] = method.doc.strip()
        operation["x-required-action"] = str(required_action(node.requires))

        paths[path] = {"post": operation}

    spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": {
            "title": "Woodglue JSON-RPC API",
            "version": "1.0.0",
        },
        "paths": paths,
    }
    if components:
        spec["components"] = {"schemas": components}
    return spec


# ---- Tornado handlers ----


class _AuthDocHandler(tornado.web.RequestHandler):
    """
    Base handler for doc endpoints. Requires an authenticated Caller and shows
    only the namespaces that Caller can see; `system` is always shown.
    """

    caller: Caller | None = None

    @override
    def prepare(self) -> None:
        self.caller = authenticate(self).caller
        if self.caller is None:
            self.set_status(401)
            self.finish("Unauthorized")

    def visible_index(self) -> dict[str, dict[str, NamespaceNode]]:
        method_index: dict[str, dict[str, NamespaceNode]] = self.application.settings[
            "method_index"
        ]
        caller = self.caller
        return {
            prefix: methods
            for prefix, methods in method_index.items()
            if prefix == "system" or caller is None or caller.can_see(prefix)
        }


class LlmsTxtHandler(_AuthDocHandler):
    """GET /docs/llms.txt"""

    @override
    def get(self) -> None:
        self.set_header("Content-Type", "text/plain; charset=utf-8")
        self.write(generate_llms_txt(self.visible_index()))


class MethodDocHandler(_AuthDocHandler):
    """GET /docs/methods/{prefix}.{module}/{name}.md

    URL uses '/' in place of ':' for cleaner paths. The handler reverses
    this to look up the method by its nsref (which uses ':').
    """

    @override
    def get(self, path: str) -> None:
        method_index = self.visible_index()

        if not path.endswith(".md"):
            raise tornado.web.HTTPError(404)
        # Reverse the URL encoding: '/' back to ':'
        name = path[:-3].replace("/", ":")

        dot_pos = name.find(".")
        if dot_pos < 0:
            raise tornado.web.HTTPError(404)

        prefix = name[:dot_pos]
        method_name = name[dot_pos + 1 :]

        methods = method_index.get(prefix)
        if methods is None:
            raise tornado.web.HTTPError(404)

        node = methods.get(method_name)
        if node is None:
            raise tornado.web.HTTPError(404)

        md = generate_method_markdown(prefix, method_name, node)
        self.set_header("Content-Type", "text/markdown; charset=utf-8")
        self.write(md)


class OpenApiHandler(_AuthDocHandler):
    """GET /docs/openapi.json"""

    @override
    def get(self) -> None:
        self.set_header("Content-Type", "application/json")
        self.write(generate_openapi_spec(self.visible_index()))
