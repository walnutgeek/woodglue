"""
System namespace: server introspection, engine management, and access control.

Builds a Namespace with introspection methods (list_namespaces, list_methods,
describe_method), engine/trigger facade methods, and User and token management,
all tagged `["api"]`. Always mounted as the `system` prefix with
`expose_api=True`.

`system` is not granted as a namespace. Each method checks the action it needs
(see `woodglue.access`) against the namespace it touches:

- Introspection shows only namespaces the Caller can see; others are reported
  as not found.
- `recent_runs`, `active_runs`, `inspect_run`, `load_io`, `child_runs`, and
  `list_triggers` need `read`.
- `fire_trigger`, `activate_trigger`, and `deactivate_trigger` need `trigger`.
  Firing or activating also needs the Required Action of the trigger's node,
  so `trigger` cannot run a node its holder could not call.
- `list_uis` shows the UIs the Caller may open (`view` on `ui:<name>`, or
  public ones).
- `describe_initiators` names the Users behind runs' `initiated_by`, and needs
  `read` on some namespace.
- `whoami` and a User's own tokens (`create_token`, `list_tokens`,
  `revoke_token`) need no Grant. Only an unnarrowed Personal Access Token or
  a Session of an `active` User can create tokens (see
  `Caller.may_issue_credentials`).
- User management (`list_users`, `list_roles`, `create_service_user`,
  `approve_user`, `disable_user`, `enable_user`, `delete_user`, `assign_role`,
  `unassign_role`) and other Users' tokens need `admin`. Denying a `pending`
  User is `disable_user`. `list_users` shows each Role assignment's source
  (`manual`, or synced at sign-in) and the User's Identity Providers;
  `whoami().admin` tells a client such as the Console whether to offer them.
  `builtin` on a User or Role marks the built-in `admin`, which cannot be
  disabled, deleted, or lose the `admin` Role.
- Operations (see `woodglue.operations`): `submit` runs any method in the
  background and needs what a direct call of it needs. An Operation belongs to
  the User who submitted it (`anonymous` with auth disabled): `get_operation`,
  `cancel_operation` and `delete_operation` are allowed to it and to `admin`,
  and report any other Operation as not found; `list_operations` shows one's
  own, or all with `admin`. `purge_operations` needs `admin`. A User disabled,
  or a token revoked, while its Operation runs does not stop it, but reading
  the result needs a valid credential.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from lythonic.compose.dag_provenance import DagRun
from lythonic.compose.dag_runner import DagRunResult
from lythonic.compose.namespace import Namespace, NamespaceNode
from pydantic import BaseModel

from woodglue.access import (
    ADMIN_ROLE,
    ANY_ACTION,
    AccessDenied,
    Action,
    Caller,
    check,
    current_caller,
    required_action,
)
from woodglue.apps.llm_docs import API_TAG, walk_namespace
from woodglue.apps.operation_runner import OperationRunner
from woodglue.apps.rpc import SYSTEM_PREFIX
from woodglue.apps.ui_process import UiProcesses, UiState
from woodglue.apps.uis import CONSOLE, ui_path
from woodglue.auth_store import (
    AuthStore,
    IssuedToken,
    TokenInfo,
    UnknownUser,
    User,
    UserDisabled,
    UserPending,
)
from woodglue.config import NamespaceEntry, UiEntry
from woodglue.engine import EngineRegistry, NamespaceEngine
from woodglue.operations import (
    MAX_WAIT_SECONDS,
    Operation,
    OperationConflict,
    OperationState,
    new_operation_id,
)
from woodglue.rpc_errors import Conflict, InternalError, InvalidParams, NotFound

_OPERATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


class ArgInfo(BaseModel):
    name: str
    type: str
    required: bool
    description: str | None = None
    default: str | None = None


class TriggerInfo(BaseModel):
    name: str
    schedule: str | None = None


class MethodInfo(BaseModel):
    """
    Method metadata. Summary fields are always populated.
    Detail fields (`doc`, `args`, `return_type`, `cache_config`,
    `trigger_configs`) are only populated by `describe_method`.
    """

    nsref: str
    tags: list[str]
    has_cache: bool
    has_triggers: bool
    doc_teaser: str | None = None
    required_action: str = Action.call
    """The action a Caller needs on the namespace to call this method."""
    can_call: bool = True
    """Whether the Caller of the listing holds `required_action` on the namespace."""

    doc: str | None = None
    args: list[ArgInfo] | None = None
    return_type: str | None = None
    cache_config: dict[str, Any] | None = None
    trigger_configs: list[TriggerInfo] | None = None


class WhoAmI(BaseModel):
    user_id: str | None
    name: str
    email: str | None = None
    roles: list[str]
    narrowed: bool
    """Whether the request's credential is limited to a subset of the User's Grants."""
    admin: bool
    """
    Whether this request may manage Users. From the `admin` Grant, so a custom
    Role granting it counts as well as the built-in `admin` Role.
    """


class RoleInfo(BaseModel):
    """A Role defined in `woodglue.yaml`, or the built-in `admin`, with its Grants."""

    name: str
    grants: list[str]
    builtin: bool = False
    """The built-in `admin` Role, which cannot be redefined."""


class UiInfo(BaseModel):
    name: str
    path: str
    label: str
    public: bool
    state: UiState | None = None
    """For a supervised Process-backed UI, whether its process is up."""


class NamespaceInfo(BaseModel):
    prefix: str
    expose_api: bool
    run_engine: bool
    method_count: int
    has_cache: bool


def _docstring_teaser(doc: str | None) -> str:
    if not doc:
        return ""
    return doc.strip().split("\n")[0].strip()


def _node_has_cache(node: NamespaceNode) -> bool:
    return getattr(node.config, "type", None) == "cache"


def _node_has_triggers(node: NamespaceNode) -> bool:
    return bool(node.config.triggers)


def _get_engine(registry: EngineRegistry | None, namespace: str) -> NamespaceEngine:
    if registry is None:
        raise InvalidParams(f"No engine for namespace '{namespace}': no engines configured")
    try:
        return registry.get(namespace)
    except KeyError:
        available = ", ".join(registry.list_prefixes()) or "(none)"
        raise InvalidParams(
            f"No engine for namespace '{namespace}'. Available: {available}"
        ) from None


def _can_see(namespace: str) -> bool:
    caller = current_caller.get()
    return namespace == SYSTEM_PREFIX or caller is None or caller.can_see(namespace)


def _check_trigger_node(engine: NamespaceEngine, namespace: str, name: str) -> None:
    try:
        node, _tc = engine.namespace.get_trigger(name)
    except KeyError:
        return  # the trigger manager reports an unknown trigger
    check(required_action(node.requires), namespace)


def _operation_owner() -> str:
    caller = current_caller.get()
    return caller.user_id if caller is not None and caller.user_id else "anonymous"


def _is_admin() -> bool:
    caller = current_caller.get()
    return caller is None or caller.can(Action.admin)


def _require_user_caller() -> Caller:
    caller = current_caller.get()
    if caller is None or caller.user_id is None:
        raise InvalidParams("Tokens belong to a User; this request has none")
    return caller


def build_system_namespace(
    namespaces: dict[str, tuple[Namespace, NamespaceEntry]],
    registry: EngineRegistry | None,
    auth_store: AuthStore | None = None,
    uis: Mapping[str, UiEntry] | None = None,
    console: bool = True,
    ui_processes: UiProcesses | None = None,
    operations: OperationRunner | None = None,
) -> Namespace:
    """
    Build the system Namespace. `auth_store` is `None` when auth is disabled;
    the token and User management methods then report that. `uis` and
    `console` describe the UIs `list_uis` reports. Without `operations`, the
    Operation methods report that Operations are disabled.
    """
    ns = Namespace()
    tags = ["api"]

    def _store() -> AuthStore:
        if auth_store is None:
            raise InvalidParams("Auth is disabled on this server")
        return auth_store

    def _find_user(ref: str) -> User:
        try:
            return _store().find_user(ref)
        except UnknownUser as exc:
            raise InvalidParams(str(exc)) from None

    def _runner() -> OperationRunner:
        if operations is None:
            raise InvalidParams("Operations are disabled on this server")
        return operations

    def _own_operation(operation_id: str) -> Operation:
        op = _runner().store.get(operation_id)
        if op is None or (op.owner != _operation_owner() and not _is_admin()):
            raise NotFound(f"No operation {operation_id!r}")
        return op

    # -- Introspection methods --

    def list_namespaces() -> list[NamespaceInfo]:
        """List all mounted namespaces with config summary."""
        result: list[NamespaceInfo] = []
        for prefix in sorted(p for p in namespaces if _can_see(p)):
            ns_obj, entry = namespaces[prefix]
            nodes = walk_namespace(ns_obj)
            api_nodes = [(ref, node) for ref, node in nodes if API_TAG in node.tags]
            any_cache = any(_node_has_cache(node) for _, node in nodes)
            result.append(
                NamespaceInfo(
                    prefix=prefix,
                    expose_api=entry.expose_api,
                    run_engine=entry.run_engine,
                    method_count=len(api_nodes),
                    has_cache=any_cache,
                )
            )
        return result

    def list_methods(namespace: str) -> list[MethodInfo]:
        """List methods in a namespace with summary metadata."""
        if namespace not in namespaces or not _can_see(namespace):
            raise InvalidParams(f"Namespace '{namespace}' not found")
        ns_obj, _entry = namespaces[namespace]
        caller = current_caller.get()
        result: list[MethodInfo] = []
        for nsref, node in walk_namespace(ns_obj):
            if API_TAG not in node.tags:
                continue
            action = required_action(node.requires)
            result.append(
                MethodInfo(
                    nsref=nsref,
                    tags=sorted(node.tags),
                    has_cache=_node_has_cache(node),
                    has_triggers=_node_has_triggers(node),
                    doc_teaser=_docstring_teaser(node.method.doc) or None,
                    required_action=action,
                    can_call=caller is None or caller.can(action, namespace),
                )
            )
        return result

    def describe_method(namespace: str, nsref: str) -> MethodInfo:
        """Full method detail including args, return type, and config."""
        if namespace not in namespaces or not _can_see(namespace):
            raise InvalidParams(f"Namespace '{namespace}' not found")
        ns_obj, _entry = namespaces[namespace]
        try:
            node = ns_obj.get(nsref)
        except KeyError:
            raise InvalidParams(f"Method '{nsref}' not found in namespace '{namespace}'") from None

        method = node.method
        iface = method.interface
        caller = current_caller.get()
        action = required_action(node.requires)
        args_info: list[ArgInfo] = [
            ArgInfo(
                name=p.name,
                type=p.type_str,
                required=not p.is_optional,
                description=p.description or None,
                default=str(p.default) if p.default is not None else None,
            )
            for p in iface.params
        ]
        return_type = iface.return_type

        cache_config: dict[str, Any] | None = None
        if _node_has_cache(node):
            # NsCacheConfig *is* the cache config (type="cache")
            cache_config = {
                k: v
                for k, v in node.config.model_dump().items()
                if k not in ("type", "nsref", "gref", "tags", "triggers", "requires")
            }

        trigger_configs: list[TriggerInfo] | None = None
        if _node_has_triggers(node):
            trigger_configs = []
            for tc in node.config.triggers:
                assert tc.name is not None, "trigger name must be set after registration"
                trigger_configs.append(TriggerInfo(name=tc.name, schedule=tc.schedule))

        return MethodInfo(
            nsref=nsref,
            tags=sorted(node.tags),
            has_cache=_node_has_cache(node),
            has_triggers=_node_has_triggers(node),
            doc_teaser=_docstring_teaser(method.doc) or None,
            required_action=action,
            can_call=caller is None or caller.can(action, namespace),
            doc=method.doc.strip() if method.doc else None,
            args=args_info,
            return_type=return_type,
            cache_config=cache_config,
            trigger_configs=trigger_configs,
        )

    # -- Engine methods --

    def recent_runs(namespace: str, limit: int = 20, status: str | None = None) -> list[DagRun]:
        """Recent DAG runs for a namespace."""
        check(Action.read, namespace)
        engine = _get_engine(registry, namespace)
        return engine.namespace._provenance.get_recent_runs(limit, status)  # pyright: ignore[reportPrivateUsage]

    def active_runs(namespace: str) -> list[DagRun]:
        """Currently active DAG runs for a namespace."""
        check(Action.read, namespace)
        engine = _get_engine(registry, namespace)
        return engine.namespace._provenance.get_active_runs()  # pyright: ignore[reportPrivateUsage]

    def inspect_run(namespace: str, run_id: str) -> DagRun | None:
        """Inspect a single DAG run by ID."""
        check(Action.read, namespace)
        engine = _get_engine(registry, namespace)
        return engine.namespace._provenance.inspect_run(run_id)  # pyright: ignore[reportPrivateUsage]

    def load_io(namespace: str, run_id: str, node_labels: list[str] | None = None) -> DagRun | None:
        """Inspect a DAG run and load I/O payloads for its nodes."""
        check(Action.read, namespace)
        engine = _get_engine(registry, namespace)
        prov = engine.namespace._provenance  # pyright: ignore[reportPrivateUsage]
        dag_run = prov.inspect_run(run_id)
        if dag_run is None:
            return None
        labels: Sequence[str] | None = node_labels
        prov.load_io(dag_run, labels)
        return dag_run

    def child_runs(namespace: str, parent_run_id: str) -> list[DagRun]:
        """Get child runs spawned by a parent run."""
        check(Action.read, namespace)
        engine = _get_engine(registry, namespace)
        return engine.namespace._provenance.get_child_runs(parent_run_id)  # pyright: ignore[reportPrivateUsage]

    def list_triggers(namespace: str) -> list[dict[str, Any]]:
        """List active poll triggers for a namespace."""
        check(Action.read, namespace)
        engine = _get_engine(registry, namespace)
        return engine.trigger_store.get_active_poll_triggers()

    async def fire_trigger(
        namespace: str, name: str, payload: dict[str, Any] | None = None
    ) -> DagRunResult:
        """Fire a trigger by name."""
        check(Action.trigger, namespace)
        engine = _get_engine(registry, namespace)
        _check_trigger_node(engine, namespace, name)
        with engine.mount.activate():
            return await engine.trigger_manager.fire(name, payload)

    def activate_trigger(namespace: str, name: str) -> dict[str, Any]:
        """Activate a trigger by name."""
        check(Action.trigger, namespace)
        engine = _get_engine(registry, namespace)
        _check_trigger_node(engine, namespace, name)
        with engine.mount.activate():
            engine.trigger_manager.activate(name)
        activation = engine.trigger_store.get_activation(name)
        return activation or {"name": name, "status": "activated"}

    def deactivate_trigger(namespace: str, name: str) -> dict[str, Any]:
        """Deactivate a trigger by name. It stays disabled across restarts until `activate_trigger`."""
        check(Action.trigger, namespace)
        engine = _get_engine(registry, namespace)
        with engine.mount.activate():
            engine.trigger_manager.deactivate(name)
        return {"name": name, "status": "deactivated"}

    # -- UIs --

    def list_uis() -> list[UiInfo]:
        """UIs this server hosts that you may open, the Console first."""
        caller = current_caller.get()
        result: list[UiInfo] = []
        if console:
            result.append(
                UiInfo(name=CONSOLE, path=ui_path(CONSOLE), label="Console", public=False)
            )
        for name in sorted(uis or {}):
            entry = (uis or {})[name]
            label = entry.label or name.replace("-", " ").replace("_", " ").title()
            state = ui_processes.state(name) if ui_processes else None
            result.append(
                UiInfo(name=name, path=ui_path(name), label=label, public=entry.public, state=state)
            )
        if caller is None:
            return result
        return [u for u in result if u.public or caller.can(Action.view, f"ui:{u.name}")]

    # -- Identity and tokens --

    def whoami() -> WhoAmI:
        """The Caller of this request: User, Roles, and whether its token is narrowed."""
        caller = current_caller.get()
        if caller is None:
            return WhoAmI(user_id=None, name="in-process", roles=[], narrowed=False, admin=True)
        return WhoAmI(
            user_id=caller.user_id,
            name=caller.name,
            email=caller.email,
            roles=list(caller.roles),
            narrowed=caller.narrowed,
            admin=caller.can(Action.admin),
        )

    def create_token(
        name: str, expires_in_days: int | None = None, grants: list[str] | None = None
    ) -> IssuedToken:
        """
        Create a Personal Access Token for yourself. The secret is returned only
        once. `grants` narrows it to a subset of your Grants.
        """
        caller = _require_user_caller()
        assert caller.user_id is not None
        if caller.pending:
            raise InvalidParams("Users pending approval cannot create tokens")
        if not caller.may_issue_credentials:
            raise InvalidParams("Narrowed and Delegated Tokens cannot create tokens")
        expires_at = (
            datetime.now(UTC) + timedelta(days=expires_in_days) if expires_in_days else None
        )
        try:
            return _store().create_token(caller.user_id, name, expires_at=expires_at, grants=grants)
        except (ValueError, UserPending, UserDisabled) as exc:
            raise InvalidParams(str(exc)) from None

    def list_tokens(user: str | None = None) -> list[TokenInfo]:
        """Your Personal Access Tokens, or another User's (needs `admin`). Secrets are never shown."""
        caller = _require_user_caller()
        user_id = caller.user_id
        if user is not None:
            target = _find_user(user)
            if target.id != caller.user_id:
                check(Action.admin)
            user_id = target.id
        return _store().list_tokens(user_id)

    def revoke_token(token_id: str) -> bool:
        """Revoke one of your Personal Access Tokens, or any token with `admin`."""
        caller = _require_user_caller()
        owner = _store().token_owner(token_id)
        if owner is None or (owner != caller.user_id and not caller.can(Action.admin)):
            raise InvalidParams(f"No token {token_id!r}")
        return _store().revoke_token(token_id)

    def describe_initiators(initiators: list[str]) -> dict[str, str]:
        """
        Display names for `initiated_by` values of runs and trigger changes:
        `Name <email>` for a User id, anything else (`scheduler`, `cli:<user>`,
        an unknown id) as is.

        Needs `read` on some namespace: that is what shows runs and trigger
        changes, the only places these values come from, and it keeps a Caller
        with no Grants (such as a `pending` User) from looking up names and
        emails by User id.
        """
        caller = current_caller.get()
        if caller is not None and not any(
            caller.can(Action.read, ns) for ns in namespaces if ns != SYSTEM_PREFIX
        ):
            raise AccessDenied(Action.read, "")
        result = {i: i for i in initiators}
        if auth_store is None:
            return result
        users = {u.id: u for u in auth_store.list_users()}
        for initiator in initiators:
            user = users.get(initiator)
            if user is not None:
                result[initiator] = f"{user.name} <{user.email}>" if user.email else user.name
        return result

    # -- Operations --

    async def submit(
        method: str,
        params: dict[str, Any] | list[Any] | None = None,
        operation_id: str | None = None,
    ) -> Operation:
        """
        Start `method` with `params` in the background and return its Operation
        at once. Needs what a direct call needs. Resubmitting an `operation_id`
        with the same method and params returns the existing Operation; any
        other use of a live id is a conflict.
        """
        runner = _runner()
        if runner.dispatcher is None:
            raise InternalError("Operations are not attached to a server")
        if operation_id is not None and not _OPERATION_ID.fullmatch(operation_id):
            raise InvalidParams(
                "operation_id must be 1-128 letters, digits, '.', '_', ':' or '-', "
                + "starting with a letter or digit"
            )
        call = runner.dispatcher.prepare(current_caller.get(), method, params)
        try:
            return runner.submit(call, _operation_owner(), operation_id or new_operation_id())
        except OperationConflict as exc:
            raise Conflict(str(exc)) from None

    async def get_operation(id: str, wait_seconds: float = 0) -> Operation:
        """
        An Operation of yours (any, with `admin`), with its result or error once
        finished. With `wait_seconds`, waits up to that long (at most 15 s) for
        a running Operation to finish.
        """
        op = _own_operation(id)
        if not op.finished and wait_seconds > 0:
            await _runner().wait(id, min(wait_seconds, MAX_WAIT_SECONDS))
            op = _own_operation(id)
        return op

    def list_operations(state: OperationState | None = None) -> list[Operation]:
        """Your Operations (everyone's, with `admin`), newest first, without results."""
        if state is not None:
            try:
                state = OperationState(state)
            except ValueError:
                raise InvalidParams(f"Unknown state {state!r}") from None
        owner = None if _is_admin() else _operation_owner()
        return _runner().store.list_operations(owner=owner, state=state)

    def cancel_operation(id: str) -> Operation:
        """
        Cancel a running Operation; a finished one is left as is. An async
        method is stopped; a sync one runs on, but its result is discarded.
        """
        _ = _own_operation(id)
        _runner().cancel(id)
        return _own_operation(id)

    def delete_operation(id: str) -> bool:
        """Delete an Operation, cancelling it first if it is running."""
        _ = _own_operation(id)
        _runner().cancel(id)
        return _runner().store.delete(id)

    def purge_operations(older_than: float) -> int:
        """
        Delete every finished Operation that finished at least `older_than`
        seconds ago. Returns how many.
        """
        check(Action.admin)
        return _runner().store.purge(timedelta(seconds=older_than))

    # -- User management (admin) --

    def list_users() -> list[User]:
        """All Users with their Roles."""
        check(Action.admin)
        return _store().list_users()

    def list_roles() -> list[RoleInfo]:
        """Every defined Role, including the built-in `admin`, with its Grants."""
        check(Action.admin)
        roles = _store().roles
        # The `admin` Role's reach to every declared action cannot be written in
        # config, so it is not shown as a Grant to copy.
        return [
            RoleInfo(
                name=n,
                grants=[str(g) for g in roles[n] if g.action != ANY_ACTION],
                builtin=n == ADMIN_ROLE,
            )
            for n in sorted(roles)
        ]

    def create_service_user(name: str) -> User:
        """Create a Service User, for daemons and CI."""
        check(Action.admin)
        try:
            return _store().create_service_user(name)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from None

    def approve_user(user: str, roles: list[str] | None = None) -> None:
        """
        Approve a `pending` User, making it `active` with its synced Roles plus
        `roles`. Fails if the User is not pending.
        """
        check(Action.admin)
        try:
            _store().approve_user(_find_user(user).id, roles or ())
        except ValueError as exc:
            raise InvalidParams(str(exc)) from None

    def disable_user(user: str) -> None:
        """Disable a User and revoke all of its credentials. This also denies a `pending` User."""
        check(Action.admin)
        try:
            _store().set_disabled(_find_user(user).id, True)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from None

    def enable_user(user: str) -> None:
        """
        Re-enable a disabled User, making it `active`. Its revoked credentials
        stay revoked. A `pending` User must be approved instead.
        """
        check(Action.admin)
        try:
            _store().set_disabled(_find_user(user).id, False)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from None

    def delete_user(user: str) -> None:
        """
        Erase a User from `auth.db`, ending its credentials. Run history keeps its
        id, which `describe_initiators` then returns as is.
        """
        check(Action.admin)
        try:
            _store().delete_user(_find_user(user).id)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from None

    def assign_role(user: str, role: str) -> None:
        """Give a User a Role."""
        check(Action.admin)
        try:
            _store().assign_role(_find_user(user).id, role)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from None

    def unassign_role(user: str, role: str) -> None:
        """Take a Role away from a User. The built-in `admin` always keeps `admin`."""
        check(Action.admin)
        try:
            _store().unassign_role(_find_user(user).id, role)
        except ValueError as exc:
            raise InvalidParams(str(exc)) from None

    for fn, fn_nsref in [
        (list_uis, "list_uis"),
        (whoami, "whoami"),
        (create_token, "create_token"),
        (list_tokens, "list_tokens"),
        (revoke_token, "revoke_token"),
        (describe_initiators, "describe_initiators"),
        (submit, "submit"),
        (get_operation, "get_operation"),
        (list_operations, "list_operations"),
        (cancel_operation, "cancel_operation"),
        (delete_operation, "delete_operation"),
        (purge_operations, "purge_operations"),
        (list_users, "list_users"),
        (list_roles, "list_roles"),
        (create_service_user, "create_service_user"),
        (approve_user, "approve_user"),
        (disable_user, "disable_user"),
        (enable_user, "enable_user"),
        (delete_user, "delete_user"),
        (assign_role, "assign_role"),
        (unassign_role, "unassign_role"),
        (list_namespaces, "list_namespaces"),
        (list_methods, "list_methods"),
        (describe_method, "describe_method"),
        (recent_runs, "recent_runs"),
        (active_runs, "active_runs"),
        (inspect_run, "inspect_run"),
        (load_io, "load_io"),
        (child_runs, "child_runs"),
        (list_triggers, "list_triggers"),
        (fire_trigger, "fire_trigger"),
        (activate_trigger, "activate_trigger"),
        (deactivate_trigger, "deactivate_trigger"),
    ]:
        ns.register(fn, nsref=fn_nsref, tags=tags)

    return ns
