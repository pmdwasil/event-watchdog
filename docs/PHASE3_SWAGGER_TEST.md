# Phase 3: verify anomaly detection yourself in Swagger

This takes about 10 minutes. You upload 40 minutes of normal traffic for two demo services,
`orders` and `inventory`, then send payloads that trigger each type of incident.
Every expected result below was checked against a real run.

All demo data is dated **2026-12-12 09:00–09:55 UTC**, so it never mixes with your own logs.

---

## Step 0: start a separate demo server (keeps your real database clean)

Your normal server (`./run.sh`) uses `data/watchdog.db`. Run the demo on a second port with its own database. In a **new terminal**, inside the project folder:

```bash
PORT=8001 WATCHDOG_DATABASE_URL=sqlite:///./data/demo.db ./run.sh
```

Open **http://localhost:8001/docs**.

Swagger basics for every step: expand the endpoint → **Try it out** → fill in the fields or body → **Execute** → read the **Response body**.

> To copy a payload file straight to your clipboard: `pbcopy < scripts/swagger_demo/step4_error_spike.json`, then paste it into the Swagger body box.

---

## Step 1: look at the default thresholds

**`GET /api/v1/settings/detection`**, no parameters.

Expected: `"overrides": {}`. The `defaults` include `z_threshold: 4.0`, `z_critical: 5.0`, `min_errors: 5`, `error_rate_threshold: 0.25`, `latency_min_ratio: 1.5`, `signature_warmup_minutes: 30` and `cooldown_minutes: 5`.

---

## Step 2: upload 40 minutes of normal traffic (the baseline)

**`POST /api/v1/logs/upload`**: click **Choose File** and pick `scripts/swagger_demo/baseline.log`.

Expected:
```json
{"received": 1600, "stored": 1600, "failed": 0, "buckets_updated": 80, "errors": [], "anomalies": []}
```
`anomalies` is empty: normal traffic, with its occasional errors, raises nothing.

---

## Step 3: confirm there are no false positives

**`GET /api/v1/anomalies`**, no parameters.

Expected: `"total": 0`.

---

## Step 4: inject an error-rate spike (orders, 09:40)

**`POST /api/v1/logs/ingest`** with this body (`scripts/swagger_demo/step4_error_spike.json`). 12 of the 20 lines are errors; normal is about 1 error every 3 minutes:

```json
{
  "lines": [
    "2026-12-12T09:40:00Z ERROR [orders] Timeout after 3000ms calling stock latency=95ms",
    "2026-12-12T09:40:03Z ERROR [orders] Timeout after 3007ms calling stock latency=96ms",
    "2026-12-12T09:40:06Z ERROR [orders] Timeout after 3014ms calling stock latency=97ms",
    "2026-12-12T09:40:09Z INFO [orders] GET /api/orders/103 200 latency=93ms",
    "2026-12-12T09:40:12Z INFO [orders] GET /api/orders/104 200 latency=94ms",
    "2026-12-12T09:40:15Z ERROR [orders] Timeout after 3035ms calling stock latency=100ms",
    "2026-12-12T09:40:18Z ERROR [orders] Timeout after 3042ms calling stock latency=101ms",
    "2026-12-12T09:40:21Z ERROR [orders] Timeout after 3049ms calling stock latency=102ms",
    "2026-12-12T09:40:24Z INFO [orders] GET /api/orders/108 200 latency=98ms",
    "2026-12-12T09:40:27Z INFO [orders] GET /api/orders/109 200 latency=99ms",
    "2026-12-12T09:40:30Z ERROR [orders] Timeout after 3070ms calling stock latency=105ms",
    "2026-12-12T09:40:33Z ERROR [orders] Timeout after 3077ms calling stock latency=106ms",
    "2026-12-12T09:40:36Z ERROR [orders] Timeout after 3084ms calling stock latency=107ms",
    "2026-12-12T09:40:39Z INFO [orders] GET /api/orders/113 200 latency=103ms",
    "2026-12-12T09:40:42Z INFO [orders] GET /api/orders/114 200 latency=104ms",
    "2026-12-12T09:40:45Z ERROR [orders] Timeout after 3105ms calling stock latency=110ms",
    "2026-12-12T09:40:48Z ERROR [orders] Timeout after 3112ms calling stock latency=111ms",
    "2026-12-12T09:40:51Z ERROR [orders] Timeout after 3119ms calling stock latency=112ms",
    "2026-12-12T09:40:54Z INFO [orders] GET /api/orders/118 200 latency=108ms",
    "2026-12-12T09:40:57Z INFO [orders] GET /api/orders/119 200 latency=109ms"
  ]
}
```

Expected `anomalies`:
```json
[{"incident_id": 1, "service": "orders", "kind": "error_rate_spike", "severity": "critical",
  "action": "created", "minute": "2026-12-12T09:40:00Z",
  "summary": "orders: error rate 60.0% (12/20 lines) vs baseline 1.7%, z=11.7"}]
```

---

## Step 5: the spike continues (cooldown: no duplicate incident)

**`POST /api/v1/logs/ingest`** with `scripts/swagger_demo/step5_spike_continues.json`. It's the same as step 4, one minute later (09:41).

Expected: `"incident_id": 1, "action": "updated"`. It's the **same incident**, not a new one, because 09:41 is within the 5-minute cooldown of incident 1.

---

## Step 6: inject a latency spike (inventory, 09:42)

**`POST /api/v1/logs/ingest`** with this body (`scripts/swagger_demo/step6_latency_spike.json`). Responses of about 600 ms; normal is about 80 ms:

```json
{
  "lines": [
    "2026-12-12T09:42:00Z INFO [inventory] GET /api/stock/200 200 latency=580ms",
    "2026-12-12T09:42:03Z INFO [inventory] GET /api/stock/201 200 latency=583ms",
    "2026-12-12T09:42:06Z INFO [inventory] GET /api/stock/202 200 latency=586ms",
    "2026-12-12T09:42:09Z INFO [inventory] GET /api/stock/203 200 latency=589ms",
    "2026-12-12T09:42:12Z INFO [inventory] GET /api/stock/204 200 latency=592ms",
    "2026-12-12T09:42:15Z INFO [inventory] GET /api/stock/205 200 latency=595ms",
    "2026-12-12T09:42:18Z INFO [inventory] GET /api/stock/206 200 latency=598ms",
    "2026-12-12T09:42:21Z INFO [inventory] GET /api/stock/207 200 latency=601ms",
    "2026-12-12T09:42:24Z INFO [inventory] GET /api/stock/208 200 latency=604ms",
    "2026-12-12T09:42:27Z INFO [inventory] GET /api/stock/209 200 latency=607ms",
    "2026-12-12T09:42:30Z INFO [inventory] GET /api/stock/210 200 latency=610ms",
    "2026-12-12T09:42:33Z INFO [inventory] GET /api/stock/211 200 latency=613ms",
    "2026-12-12T09:42:36Z INFO [inventory] GET /api/stock/212 200 latency=616ms",
    "2026-12-12T09:42:39Z INFO [inventory] GET /api/stock/213 200 latency=619ms",
    "2026-12-12T09:42:42Z INFO [inventory] GET /api/stock/214 200 latency=622ms",
    "2026-12-12T09:42:45Z INFO [inventory] GET /api/stock/215 200 latency=625ms",
    "2026-12-12T09:42:48Z INFO [inventory] GET /api/stock/216 200 latency=628ms",
    "2026-12-12T09:42:51Z INFO [inventory] GET /api/stock/217 200 latency=631ms",
    "2026-12-12T09:42:54Z INFO [inventory] GET /api/stock/218 200 latency=634ms",
    "2026-12-12T09:42:57Z INFO [inventory] GET /api/stock/219 200 latency=637ms"
  ]
}
```

Expected:
```json
[{"incident_id": 2, "service": "inventory", "kind": "latency_spike", "severity": "critical",
  "action": "created", "summary": "inventory: avg latency 608ms vs baseline 80ms (z=65.8)"}]
```

---

## Step 7: a brand-new error message (orders, 09:43)

**`POST /api/v1/logs/ingest`** with this body (`scripts/swagger_demo/step7_new_signature.json`). It's a single error the service has never logged before:

```json
{
  "entries": [
    {
      "timestamp": "2026-12-12T09:43:10Z",
      "service": "orders",
      "level": "ERROR",
      "message": "Payment provider certificate expired for merchant 4411",
      "response_time_ms": 12
    }
  ]
}
```

Expected:
```json
[{"incident_id": 3, "service": "orders", "kind": "new_signature", "severity": "warning", "action": "created",
  "summary": "orders: new error signature 'Payment provider certificate expired for merchant <NUM>' (1x in first minute)"}]
```
One error line isn't enough for an error-rate spike, but it's still flagged as a new kind of failure.

---

## Step 8: list and filter incidents

**`GET /api/v1/anomalies`**, no parameters. Expected: `"total": 3`, newest first:

| id | service | kind | severity | metric | value | baseline | score | occurrences |
|---|---|---|---|---|---|---|---|---|
| 3 | orders | new_signature | warning | occurrences | 1.0 | 0.0 | null | 1 |
| 2 | inventory | latency_spike | critical | avg_latency_ms | 608.5 | 80.31 | 65.77 | 1 |
| 1 | orders | error_rate_spike | critical | error_rate | 0.6 | 0.0167 | 11.67 | **2** (09:40 and 09:41) |

Try the filters:
- `kind = latency_spike` returns `"total": 1`.
- `service = orders` returns `"total": 2`.
- `status = open` returns `"total": 3`.

---

## Step 9: inspect, acknowledge and resolve incident 1

1. **`GET /api/v1/anomalies/{incident_id}`** with `incident_id = 1`. Look at:
   - `details.rules`: `["zscore", "rate_threshold"]`, so both rules fired.
   - `details.baseline_errors_mean`: `0.333` errors/min.
   - `details.top_signatures`: `Timeout after <NUM>ms calling stock ...` × 12.
   - `started_at` 09:40 and `last_seen_at` 09:41.
2. **`PATCH /api/v1/anomalies/{incident_id}`** with `incident_id = 1` and body `{"status": "acknowledged"}`. Expected: `"status": "acknowledged"` and `acknowledged_at` set.
3. The same endpoint with body `{"status": "resolved"}`. Expected: `"status": "resolved"` and `resolved_at` set.
4. Optional: `{"status": "closed"}` returns **422** `validation_error`. Only `open`, `acknowledged` and `resolved` are allowed.

---

## Step 10: per-service thresholds

1. **`PUT /api/v1/settings/detection/{service}`** with `service = orders` and body:
   ```json
   {"z_threshold": 20, "z_critical": 25, "error_rate_threshold": 0.9, "error_rate_critical": 0.95}
   ```
   Expected: `"overrides"` shows those four values; `effective` shows them merged with the defaults.
2. **`POST /api/v1/logs/ingest`** with `scripts/swagger_demo/step10_spike_after_override.json`. It's the same 60% spike, at 09:50.
   Expected: `"anomalies": []`. The raised bar suppresses it.
3. **`DELETE /api/v1/settings/detection/{service}`** with `service = orders`. Expected: `"overrides": {}`, back to the defaults.
4. **`POST /api/v1/anomalies/detect`** with body:
   ```json
   {"service": "orders", "minutes": 15, "until": "2026-12-12T09:55:00Z"}
   ```
   Expected: `"buckets_scanned": 4` and two events:
   - `new_signature`, `"action": "updated"`: incident 3 is merged, not duplicated.
   - `error_rate_spike`, `"action": "created"`, `"minute": "...09:50:00Z"`: the 09:50 spike is caught now that the defaults are back.

   The 09:40–09:41 spike is **not** raised again, because you resolved it in step 9.

---

## Step 11: validation errors

**`PUT /api/v1/settings/detection/{service}`** with `service = orders`:
- Body `{"z_critical": 2}` returns **422** `invalid_thresholds`: *"z_critical must be greater than or equal to z_threshold"*.
- Body `{"zthreshold": 5}` (a typo) returns **422** `validation_error`: *"Extra inputs are not permitted"* on `body.zthreshold`.
- Body `{}` returns **422** `empty_update`.

---

## Step 12: see the spikes in the trends

**`GET /api/v1/health/trends`** with `service = orders`, `minutes = 60`, `window = 5` and `until = 2026-12-12T09:55:00Z`.

Expected: 12 points from 09:00. The windows before 09:40 show `error_rate` of about `0.01–0.02`. Then:

| window_start | errors | error_rate |
|---|---|---|
| 09:40 | 25 | 0.6098 |
| 09:45 | 0 | 0.0 |
| 09:50 | 12 | 0.6 |
| 09:55 | 0 | 0.0 |

---

## Finished: clean up

Stop the demo server with **Ctrl+C** in its terminal, then delete its database:

```bash
rm -f data/demo.db data/demo.db-shm data/demo.db-wal
```

To run the walkthrough again from the start, delete the database and restart the demo server. Fixed timestamps mean you'll get the same results every time.

---

### Why it works like this (quick reference)

| Type | Fires when (defaults) | Severity |
|---|---|---|
| `error_rate_spike` | errors/min ≥ 4 std devs above the last 30 min, ≥ 5 errors and ≥ 2× normal; **or** ≥ 25% of lines are errors (≥ 10 lines/min) | critical at z ≥ 5 or ≥ 50% errors |
| `latency_spike` | the minute's average ≥ 4 std devs above normal and ≥ 1.5× normal (≥ 5 samples) | critical at z ≥ 5 and ≥ 3× normal |
| `new_signature` | an error message pattern not seen for this service in 24h (after 30 min of history) | warning (critical if logged at CRITICAL) |

**Cooldown:** a breach within 5 minutes of an unresolved incident of the same type joins that incident (`occurrences` goes up). A resolved incident is never reopened by a rescan.
