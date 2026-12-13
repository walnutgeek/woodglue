# Call the API from a notebook or script

`SyncWoodglueClient` makes blocking calls that work in a Jupyter notebook,
whose kernel already runs an event loop (so `asyncio.run(...)` fails there),
and in plain scripts:

```python
from woodglue.client import SyncWoodglueClient

client = SyncWoodglueClient("http://127.0.0.1:5321")
totals = client.call("reports.daily_totals", day="2026-10-01")
```

The token comes from `wgl login`, or pass `token=...`. Against a local server,
`SyncWoodglueClient.from_env(data_dir=Path("data"))` takes the URL and the
admin token from its data dir; see `resolve_endpoint`.

Results are typed from the server's spec, which the client fetches once and
reuses. Errors raise the same classes as the async client, e.g.
`woodglue.rpc_errors.NotFound`.

To skip repeating the namespace:

```python
reports = client.ns("reports")
reports.call("daily_totals", day="2026-10-01")
```

Each client runs a daemon thread; call `client.close()` (or use it in a
`with` block) when done.
