# Operations are a separate, short-lived store

Contract and scope: #47.

A call whose work outlasts an HTTP request is submitted as an Operation: any method can
be submitted through `system.submit`, and the client polls `system.get_operation` for
the result. Operations live in their own `operations.db`, not in the `dag_runs`
provenance store, and are removed by TTL (24 h after finishing by default) rather than
kept. Reading a result does not delete it, so a client that fails after reading can
read again; `system.delete_operation` and `system.purge_operations` free space on
demand, and nothing is evicted by size, which would drop unread results silently.

## Considered Options

- **Every submitted call is a DAG run.** lythonic's `DagRunner` already records a
  run id, status, outputs, initiator, and can restart, and woodglue exposes runs
  through system methods. Rejected for now as an early generalisation: it needs
  client-chosen run ids, `cancelled` status, and retention in lythonic, and ties a
  plain method call to DAG semantics. Worth revisiting if Operations and runs keep
  converging.
- **Mark long-running methods** so they always return an Operation. Rejected: it
  needs a new lythonic node field and release, while letting the caller choose keeps
  the method model unchanged.
- **Delete a result when it is read.** Rejected: a client that crashes after reading
  loses the result, and reads stop being idempotent.

## Consequences

- An Operation still running when the server stops is marked failed on restart; no
  method is resumed, since woodglue cannot know whether it is safe to re-run.
- Cancelling a sync method, which runs in a worker thread, discards its result but
  does not stop its side effects.
