# Woodglue

Woodglue serves Python namespaces as a JSON-RPC API with a built-in UI, scheduled
triggers, and run history.

## Language

### Identity and access

**User**:
A person or service known to a woodglue server, held in its own records. Tokens,
roles, and revocation attach to the User, not to any outside login.
_Avoid_: account, principal

**User status**:
Whether a User may act: `pending` (signed in, awaiting an admin's approval, no
Grants), `active`, or `disabled` (refused everywhere, record kept). Only a person
can be pending. Denying a pending User is disabling it.
_Avoid_: approved, denied, blocked, suspended (as statuses)

**Identity Provider**:
An outside system that vouches for who someone is, such as Google, GitHub, Entra ID,
Auth0, Okta, or a trusted reverse proxy in front of woodglue.
_Avoid_: IdP (in prose), auth provider, SSO provider

**Linked Identity**:
One Identity Provider's assertion of a person (provider plus its subject id) tied to
a User. A User may have several, e.g. Google and GitHub.
_Avoid_: login, external account

**Role**:
A named set of Grants given to Users, e.g. `admin`, `operator`, `viewer`.
_Avoid_: group, permission set

**Role assignment**:
A Role given to a User by one source: _manual_ (by an admin) or _synced_ (set at
each sign-in by an Identity Provider's role mapping or `auth.admins`). A synced
assignment comes back at the next sign-in if removed.
_Avoid_: membership, role binding

**Grant**:
Permission to perform one Action on the targets matching a pattern, e.g. `call` on
`reports`, or `view` on `ui:*`.
_Avoid_: permission, scope, ACL entry

**Action**:
What a Grant permits. Built-in Actions (`call`, `read`, `trigger`, `view`, `admin`)
mean the same on every server; a namespace may add its own, such as `write`, by
naming them as Required Actions. No Action implies another.
_Avoid_: verb, operation, permission level

**Required Action**:
The one Action a method needs before it runs: `call` unless the method declares
another. A Grant for `call` on a namespace does not reach methods requiring a
different Action.
_Avoid_: guard, requires grant, method permission

**Service User**:
A User with no Linked Identity, used by daemons and CI. It can authenticate only with
Personal Access Tokens.
_Avoid_: bot, machine account, API key

**Session**:
A browser's authenticated state after a User logs in, held in a cookie that page
scripts cannot read.
_Avoid_: login, browser token

**Personal Access Token**:
A named, expirable, revocable secret owned by a User, presented as a bearer token by
the CLI and scripts.
_Avoid_: API key, auth token, the token

### Hosted interfaces

**Console**:
The built-in woodglue web interface for browsing namespaces, runs, and triggers.
_Avoid_: UI (alone), dashboard, admin UI

**UI**:
A project-specific web interface that a woodglue server hosts next to the Console,
built on the same API.
_Avoid_: app, site, frontend, SPA (as a name)

**Static UI**:
A UI made only of files that woodglue serves, such as a built single-page app.
_Avoid_: SPA UI, file UI

**Process-backed UI**:
A UI served by its own running server process, such as a Streamlit app, which
woodglue proxies to.
_Avoid_: dynamic UI, app server, Streamlit UI (as the general term)

**Delegated Token**:
A secret that woodglue hands to a process-backed UI so the UI can call the API as the
viewing User, limited to the UI's own Grants. It ends when that User's Session ends.
_Avoid_: forwarded token, impersonation token

### Calls and results

**Operation**:
One method call submitted to run in the background, held by the server with its
state and, once finished, its result or error. It belongs to the User who submitted
it and is removed after a retention period.
_Avoid_: job, task, run, future, long-running method
