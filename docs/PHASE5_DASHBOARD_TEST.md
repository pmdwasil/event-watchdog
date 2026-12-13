# Phase 5: verify the dashboard yourself

This takes about 5 minutes and reuses the demo files in `scripts/swagger_demo/`. Every expected result below was checked against a real run.

## Step 0: fresh demo server

Stop any old demo server (**Ctrl+C**). This must print nothing:

```bash
lsof -ti tcp:8001 -sTCP:LISTEN
```

If it prints process IDs, an old server is still running on 8001, possibly in a terminal tab you've closed. (`-sTCP:LISTEN` matches only the server listening on the port. Without it, `lsof` also lists clients connected to it, such as a browser tab with the dashboard open, and `kill` would hit the browser's networking process.) Stop it with:

```bash
kill $(lsof -ti tcp:8001 -sTCP:LISTEN)
```

Then run `lsof -ti tcp:8001 -sTCP:LISTEN` again: it should print nothing.

> **Why this matters:** if the old server keeps running, the new one fails with `[Errno 48] Address already in use`, and Swagger and the dashboard keep talking to the **old** server. If you also delete `demo.db` under that old server, SQLite creates an empty file with no tables. The server now detects that, recreates the tables, and returns `503 database_reset` ("retry the request") once, instead of a bare 500. The retry then works. Still, always stop the server before deleting its database.

Then, in the project folder:

```bash
rm -f data/demo.db data/demo.db-shm data/demo.db-wal
```

```bash
PORT=8001 WATCHDOG_DATABASE_URL=sqlite:///./data/demo.db ./run.sh
```

Open **http://localhost:8001/**. With an empty database you should see "No logs yet…" in Service health, 0% error rate, and "No data in this range" on both charts.

## Step 1: load the demo data

Open **http://localhost:8001/docs** in a second browser tab.

1. Run `POST /api/v1/logs/upload` with `scripts/swagger_demo/baseline.log`.
2. In order, paste each of these into `POST /api/v1/logs/ingest` (copy each one with `pbcopy < scripts/swagger_demo/<file>` in a second terminal tab):
   - `step4_error_spike.json`
   - `step5_spike_continues.json`
   - `step6_latency_spike.json`
   - `step7_new_signature.json`

Go back to the dashboard. It refreshes by itself within 5 seconds.

## Step 2: what you should see

The demo logs are from 2026-12-12, so the range note says **"no recent logs, showing the latest data"**. That's *Ending: Auto* jumping to the latest log.

| Area | Expected |
|---|---|
| Error rate (hero) | **2.8%**, "47 errors · alert threshold 25%" |
| Log lines | **1,661**, "2 services · 2 critical, 0 degraded" |
| Latency | **97ms / 120ms** |
| Open incidents | **3**, "2 critical · 1 warning" |
| Webhook alerts | **3**, "sent, none failed" |
| Service health | inventory and orders, both **✕ Critical** |
| Error-rate chart | orders jumps to **60%** with a red ring (incident #1); a yellow ring at 100% (new signature, #3); dashed "Alert threshold 25%" line |
| Latency chart | a red ring at about **608ms** on inventory (incident #2) |
| Incidents | #3 warning, #2 critical, #1 critical, each with "alert sent" |
| Top error signatures | `Timeout after <NUM>ms calling stock…` **38×** at the top |
| Webhook deliveries | 3 rows, **✓ Delivered (200)**, 1 attempt each |

## Step 3: interact

1. **Hover** the error-rate chart at the spike. The tooltip shows "60.0% orders" and "Critical #1 Error-rate spike".
2. **Acknowledge #1.** It gets an "acknowledged" badge, and its Acknowledge button disappears.
3. **Resolve #2.** It leaves the Unresolved list. Inventory turns **✓ Healthy**, and Open incidents drops to **2**. Click **All** to see it again, with a **Reopen** button.
4. Click **#1** in Webhook deliveries. The page scrolls to incident #1 and highlights it.
5. **Show as table** lists every minute's values (for example `60.0% (12/20)` at the spike).
6. **Theme** cycles auto → light → dark. **Service: orders** scopes every panel to orders.
7. **Send test alert** adds a `test` row to Webhook deliveries.

When you're done, stop the server with **Ctrl+C** and delete `data/demo.db*` as in Step 0.
