# Event Watchdog: SRE Log Anomaly Detector (MVP Architecture)

> Status: **Approved. MVP complete:** Phases 1–6 are built. Sections 12–15 record how Phases 3–6 differ from the original proposal. Section 16 adds the machine-learning detector and the optional AI incident summary.

## 1. What it does

```
 raw logs ──► Parser ──► log_entries ──► Aggregator ──► health_buckets (per service, per minute)
 (API/file)     │                                              │
                └─ fingerprint (error signature)               ▼
                                                     Detector (statistical "AI")
                                                               │ breach?
                                                               ▼
                                                  anomalies ──► Notifier ──► simulated webhook
                                                               │              (built-in mock receiver)
                                                               ▼
                                                      Dashboard (health trends)
```

1. **Ingest:** logs arrive through `POST /api/v1/logs/ingest` (raw lines or JSON) or through a file upload.
2. **Parse:** each line becomes `{timestamp, service, level, message}`. The parser also makes a **fingerprint**: the message with variable parts (numbers, IDs, IPs, UUIDs) masked out, so `"Timeout after 3012ms for user 8812"` and `"Timeout after 95ms for user 12"` count as the same error signature.
3. **Aggregate:** counts are rolled up into one-minute buckets per service (total, errors, warnings, error rate).
4. **Detect:** after every ingest, the buckets that changed are scored against each service's own recent baseline.
5. **Alert:** a breach creates an `anomaly` row and sends a webhook in the background. A cooldown stops one incident from flooding alerts.
6. **Visualize:** the dashboard polls the API and draws health trends, anomaly markers and the alert history.

## 2. Folder structure

```
event-watchdog/
├── app/
│   ├── main.py              # FastAPI app factory, router wiring, static mount
│   ├── config.py            # Settings from env (DB URL, webhook URL, thresholds)
│   ├── database.py          # SQLAlchemy engine, session, Base
│   ├── models.py            # ORM tables (section 3)
│   ├── schemas.py           # Pydantic request/response models
│   ├── api/
│   │   ├── logs.py          # ingest, upload, query
│   │   ├── health.py        # summary + trends
│   │   ├── anomalies.py     # list, ack, resolve, manual detect
│   │   ├── webhooks.py      # deliveries, test fire, mock receiver
│   │   └── settings.py      # detection thresholds
│   ├── services/
│   │   ├── parser.py        # log-line parsing + fingerprinting
│   │   ├── aggregator.py    # minute-bucket upserts
│   │   ├── detector.py      # anomaly scoring
│   │   └── notifier.py      # webhook payload, send, retry, cooldown
│   └── static/
│       ├── index.html       # dashboard
│       ├── dashboard.js
│       └── styles.css
├── scripts/
│   ├── simulate_traffic.py  # normal traffic + injected error spikes
│   └── sample_logs/app.log  # sample file for upload
├── tests/                   # pytest: parser, detector, API
├── requirements.txt
├── run.sh                   # create venv, install, start server
├── README.md
├── ARCHITECTURE.md
└── prompts.md
```

## 3. Data model (SQLite)

### `log_entries`: every parsed log line
| column | type | notes |
|---|---|---|
| id | INTEGER PK | |
| timestamp | DATETIME, indexed | when the event happened (from the log) |
| service | VARCHAR(64), indexed | e.g. `payments`, `auth` |
| level | VARCHAR(16), indexed | DEBUG / INFO / WARN / ERROR / CRITICAL |
| message | TEXT | |
| response_time_ms | FLOAT, nullable | request latency, from the JSON field or a `latency=`/`rt=` token |
| fingerprint | VARCHAR(64), indexed | hash of the masked message template |
| template | TEXT | masked message, e.g. `Timeout after <NUM>ms for user <NUM>` |
| raw | TEXT | original line |
| ingested_at | DATETIME | |

### `health_buckets`: one-minute roll-ups (what the charts and detector read)
| column | type | notes |
|---|---|---|
| id | INTEGER PK | |
| service | VARCHAR(64) | |
| bucket_start | DATETIME | truncated to the minute |
| total_count | INTEGER | |
| error_count | INTEGER | ERROR + CRITICAL |
| warn_count | INTEGER | |
| latency_sum / latency_count | FLOAT / INTEGER | for average latency |
| latency_max | FLOAT, nullable | |
| | | **UNIQUE(service, bucket_start)** |

### `anomalies`: detected incidents
| column | type | notes |
|---|---|---|
| id | INTEGER PK | |
| service | VARCHAR(64), indexed | |
| bucket_start | DATETIME | the minute that broke |
| kind | VARCHAR(32) | `error_spike` / `error_rate` / `new_signature` |
| severity | VARCHAR(16) | `warning` / `critical` |
| observed | FLOAT | e.g. 42 errors |
| baseline | FLOAT | e.g. a mean of 3.1 |
| score | FLOAT | z-score or rate |
| summary | TEXT | plain-language explanation |
| details | JSON | top error templates, sample lines |
| status | VARCHAR(16) | `open` / `acknowledged` / `resolved` |
| created_at / updated_at | DATETIME | |
| | | **UNIQUE(service, bucket_start, kind)**: re-scoring the same minute updates the row instead of duplicating it |

### `webhook_deliveries`: audit of every alert sent
| column | type | notes |
|---|---|---|
| id | INTEGER PK | |
| anomaly_id | FK → anomalies.id, nullable | null for test fires |
| target_url | VARCHAR(512) | |
| payload | JSON | |
| status_code | INTEGER, nullable | |
| success | BOOLEAN | |
| attempts | INTEGER | |
| error | TEXT, nullable | |
| sent_at | DATETIME | |

### `detection_settings`: thresholds you can change at runtime (one row per service; `*` is the default)
| column | type | default |
|---|---|---|
| service | VARCHAR(64) PK | `*` |
| z_threshold | FLOAT | 3.0 (warning); critical at 5.0 |
| min_errors | INTEGER | 5 (ignore tiny spikes such as 0 → 2) |
| error_rate_threshold | FLOAT | 0.25 (25% of requests failing) |
| min_volume | INTEGER | 10 lines per minute before the rate rule applies |
| baseline_window | INTEGER | 30 minutes |
| cooldown_minutes | INTEGER | 5 |
| webhook_enabled | BOOLEAN | true |

## 4. API endpoints (`/api/v1`)

| Method | Path | Purpose |
|---|---|---|
| POST | `/logs/ingest` | Batch ingest: `{"lines": ["..."]}` or `{"entries": [{...}]}`. Returns parsed/failed counts and any anomalies raised. |
| POST | `/logs/upload` | Upload a `.log` file (multipart) |
| GET | `/logs` | Query with filters: `service`, `level`, `since`, `until`, `q`, `limit` |
| GET | `/logs/signatures` | Top error templates by count |
| GET | `/health/summary` | KPIs plus a status per service (healthy / degraded / critical) |
| GET | `/health/trends` | Per-window series (`?service=&minutes=60&window=5&until=`): total, errors, error rate, avg / p95 / max latency |
| GET | `/anomalies` | List with filters: `status`, `service`, `kind` |
| PATCH | `/anomalies/{id}` | `{"status": "acknowledged" \| "resolved"}` |
| POST | `/anomalies/detect` | Re-run detection over a time window manually |
| GET | `/settings/detection` | Current thresholds |
| PUT | `/settings/detection/{service}` | Update thresholds |
| GET | `/webhooks/deliveries` | Delivery log |
| POST | `/webhooks/test` | Send a test alert |
| POST | `/webhooks/mock-receiver` | **Simulated** external endpoint (stands in for Slack or PagerDuty); stores what it receives |
| GET | `/webhooks/mock-receiver` | View what the mock receiver got |
| GET | `/health` *(root)* | Liveness check |
| GET | `/` *(root)* | Dashboard |
| GET | `/docs` *(root)* | Auto-generated OpenAPI UI |

### Supported log formats (auto-detected)
1. **JSON lines:** `{"ts": "...", "service": "payments", "level": "ERROR", "msg": "..."}`
2. **Standard text:** `2026-12-13T18:55:01Z ERROR [payments] Timeout after 3012ms`
3. **Python logging style:** `2026-12-13 18:55:01,123 - payments - ERROR - Timeout ...`

Lines that don't match any format are counted as `failed` and returned in the response. They never crash the ingest.

## 5. Anomaly detection ("AI logic")

Explainable statistical detection. It needs no training data, no GPU and no paid API, and every alert states *why* it fired. There are three detectors:

**A. Error-spike detector (adaptive baseline, z-score)**
- For service *s* and minute *t*, the baseline is the error counts of the previous `baseline_window` (30) minutes, empty minutes counted as 0.
- `z = (errors_t − mean) / max(std, 1.0)`. The floor of 1.0 stops a perfectly flat baseline (std = 0) from turning one extra error into an infinite score.
- Fire when `z ≥ z_threshold` **and** `errors_t ≥ min_errors`. Severity is `critical` when z ≥ 5.
- Cold start: with fewer than 5 minutes of history, only detector B runs.
- Because the baseline comes from each service's own history, a noisy service and a quiet one each get thresholds that fit them.

**B. Error-rate threshold (static guardrail)**
- Fire when `errors/total ≥ error_rate_threshold` and `total ≥ min_volume`. Severity is `critical` at ≥ 50%.
- This catches "everything is failing" even while the baseline is still learning.

**C. New error signature (log-template novelty)**
- A fingerprint at ERROR or CRITICAL level that hasn't appeared for this service in the last 24 hours means a new kind of failure, which often comes right after a deploy.
- Severity is `warning`, and each new signature alerts only once.

**Alert hygiene**
- Detection re-runs on every minute an ingest touched, so a spike can fire while that minute is still filling up.
- The unique key `(service, bucket, kind)` updates or escalates the existing row instead of creating a duplicate.
- **Cooldown:** at most one webhook per service and kind every 5 minutes. An escalation from warning to critical skips the cooldown.

**Webhook (simulated)**
- `WEBHOOK_URL` defaults to the app's own `/api/v1/webhooks/mock-receiver`, so it works out of the box. Pointing it at a real Slack or Discord webhook needs only that one setting changed.
- Sent with httpx in a FastAPI background task: 3 attempts with backoff (0.5s, 1s, 2s), and each delivery is logged in `webhook_deliveries`.
- Payload:
```json
{
  "event": "anomaly.detected",
  "anomaly_id": 17, "service": "payments", "kind": "error_spike",
  "severity": "critical", "observed": 42, "baseline": 3.1, "score": 8.7,
  "summary": "payments: 42 errors/min vs baseline 3.1 (z=8.7)",
  "top_signatures": [{"template": "Timeout after <NUM>ms", "count": 31}],
  "bucket_start": "2026-12-13T19:02:00Z",
  "dashboard_url": "http://localhost:8000/#anomaly-17"
}
```

## 6. Dashboard design

One page served at `/`: plain HTML and JS with Chart.js from a CDN. It has no build step, uses a dark SRE-console theme and refreshes every 5 seconds.

```
┌──────────────────────────────────────────────────────────────────────┐
│ Event Watchdog ● live        [service ▾ all] [window ▾ 60m]  [⟳ 5s]   │
├──────────────┬──────────────┬──────────────┬─────────────────────────┤
│ Logs (1h)    │ Error rate   │ Open         │ Webhooks sent           │
│ 18,204       │ 2.4% ▲       │ anomalies 3  │ 7 (1 failed)            │
├──────────────┴──────────────┴──────────────┴─────────────────────────┤
│ Service health                                                        │
│  payments  ● CRITICAL  err 31%  ▁▂▁▁▇█   auth  ● HEALTHY  err 0.4% ▁▁▁ │
├──────────────────────────────────────────────────────────────────────┤
│ Error trend (errors/min)   ── errors  ┄┄ baseline band  ▲ anomaly     │
│  [line chart with shaded mean ± z·std band and red anomaly markers]  │
├───────────────────────────────────┬──────────────────────────────────┤
│ Anomalies                         │ Top error signatures             │
│ ▲ CRIT payments spike z=8.7 [Ack] │ 31× Timeout after <NUM>ms        │
│ ▲ WARN auth new signature  [Res]  │ 12× DB pool exhausted            │
├───────────────────────────────────┴──────────────────────────────────┤
│ Webhook deliveries: time · anomaly · status · attempts                │
└──────────────────────────────────────────────────────────────────────┘
```

- **Service status:** `critical` if it has an open critical anomaly; `degraded` if it has an open warning or an error rate above 5%; otherwise `healthy`.
- **Trend chart:** shows *why* an alert fired, with the observed line, the shaded expected band, and a marker on each anomalous minute.
- **Ack / Resolve** buttons call `PATCH /anomalies/{id}`.

## 7. Simulator

`scripts/simulate_traffic.py --rate 20 --duration 600 --spike-at 300 --spike-service payments`
- Sends realistic mixed logs (INFO-heavy, ~1–2% errors) for 4–5 services to `/logs/ingest`.
- Injects a spike (errors ×15) and one brand-new error message at a set time, so all three detectors can be shown live.
- `--backfill 60` first fills in 60 minutes of history so the baseline is ready right away.

## 8. Dependencies

`fastapi`, `uvicorn[standard]`, `sqlalchemy>=2`, `pydantic>=2`, `pydantic-settings`, `httpx`, `python-multipart`, `pytest`.
No pandas or numpy: the statistics are a few lines of the standard `statistics` module.

## 9. Build plan

| Phase | Work | Est. |
|---|---|---|
| 1 | Scaffold: config, DB, models, `/health`, test harness | 40m |
| 2 | Parser + fingerprinting + ingest/upload/query API + aggregator | 70m |
| 3 | Detector (A/B/C) + anomalies API + settings | 70m |
| 4 | Notifier + mock receiver + deliveries | 40m |
| 5 | Dashboard | 70m |
| 6 | Simulator, README, `run.sh`, end-to-end check | 40m |
| | **Total** | **≈ 5h 30m** |

## 10. Out of scope for the MVP (possible later work)
- Multi-tenancy and per-user accounts. (An optional shared API key for write endpoints was added: see section 17.)
- Streaming ingest (Kafka, syslog listener), log retention jobs
- Seasonality-aware baselines (time-of-day profiles). (An Isolation Forest detector was added after the MVP: see section 16.)
- Postgres migration with Alembic (the code stays portable through `DATABASE_URL`)

## 11. Errors and limits (Phase 2)

Every error uses one shape: `{"error": {"code": "...", "message": "...", "details": [...]}}`.

| Code | HTTP | When |
|---|---|---|
| `validation_error` | 422 | Body or query fails validation; `details` lists each field and problem |
| `no_valid_lines` | 422 | None of the submitted lines parsed; `details` lists line numbers and reasons |
| `empty_file` / `invalid_encoding` | 422 | Upload is empty or not UTF-8 |
| `unsupported_file_type` | 415 | Upload extension is not .log, .txt, .jsonl, .ndjson or .json |
| `file_too_large` | 413 | Upload is over `WATCHDOG_MAX_UPLOAD_BYTES` (default 5 MB) |
| `invalid_level` / `invalid_window` | 422 | Bad query parameter |

Batch limit: `WATCHDOG_MAX_BATCH_SIZE` (default 5000) entries + lines per `/logs/ingest` call.
Structured `entries` are all-or-nothing; raw `lines` and uploaded files are stored line by line, with bad lines reported.

## 12. Phase 3 as built (changes from sections 3–5)

**Incident types:** `error_rate_spike`, `latency_spike` and `new_signature`. They replace the proposed `error_spike` / `error_rate` pair: the error z-score and the static error-rate guardrail now raise one incident type, and `details.rules` records which rule fired.

**Table `incidents`** (proposed as `anomalies`; the API path stays `/api/v1/anomalies`). Key columns: `service`, `kind`, `severity`, `status`, `metric` (`error_rate` / `avg_latency_ms` / `occurrences`), `value` (peak), `baseline`, `score` (z), `started_at` / `last_seen_at` (breached minutes), `occurrences`, `dedup_key` (fingerprint for signatures), `summary`, `details` (JSON), plus `acknowledged_at`, `resolved_at` and `notified_at` (for Phase 4).

**Cooldown = incident merging:** a breach joins an unresolved incident of the same service and type (and fingerprint) if it falls within `cooldown_minutes` of that incident. An ongoing spike stays one incident and its `occurrences` count goes up; the peak value is kept and severity can only escalate. A resolved incident is never reused, and re-scanning or re-ingesting the minutes it covers doesn't raise it again.

**Detection rules (defaults):**
- Error-rate spike, statistical: `z = (errors − mean) / max(std, √mean, 1)` over the previous 30 minutes. Fires when z ≥ **4.0**, errors ≥ 5 and errors ≥ 2× the baseline mean; critical at z ≥ 5.
- Error-rate spike, guardrail: error rate ≥ 25% with ≥ 10 lines/min; critical at ≥ 50%. This works before a baseline exists.
- Latency spike: the minute's average vs the previous minutes' averages; `z = (avg − mean) / max(std, 10% of mean, 5 ms)`. Fires when z ≥ 4 and avg ≥ 1.5× baseline, with ≥ 5 samples; critical when z ≥ 5 and avg ≥ 3× baseline.
- New signature: an ERROR/CRITICAL template unseen for this service in 24h. Applies only after the service has 30 minutes of history.

**Why the warning z is 4.0, not 3.0.** These rates were measured on synthetic traffic: 25 seeds × 180 minutes × 3 services = 13,500 service-minutes. The noisy service runs about 200 lines/min with about 10 errors/min.

| z threshold | False incidents | Noisy service, 3× errors caught |
|---|---|---|
| 3.0 | 13 (about 1 per 6h on the noisy service) | 20/20 |
| 4.0 | 1 (about 1 per 75h) | 19/20 |

Other detection rates measured at the defaults:

| Spike | Caught |
|---|---|
| 15× errors on a quiet service (about 0.6 errors/min) | 20/20 |
| 1.6× latency on a fast or a slow service | 19/20 and 20/20 |

Smaller bumps on quiet services are ignored on purpose, because `min_errors = 5` sets the minimum evidence.

**Thresholds API:** `GET /api/v1/settings/detection`, then `GET`, `PUT` (partial) or `DELETE` on `/api/v1/settings/detection/{service}`, where `default` or `*` means all services. Values are layered: config defaults → global override → service override. Invalid combinations are rejected with `invalid_thresholds`.

## 13. Phase 4 as built: webhook alerts

**When an alert is sent:** on `incident.created` and on `incident.escalated` (warning → critical, sent even inside the cooldown). An `updated` event, meaning the same incident seen again, sends nothing. Incident merging already provides the cooldown, so one incident gives one alert plus at most one escalation. Rescans follow the same rules.

**How it is sent:** in a FastAPI background task after the ingest response, with its own DB session.
- It's a JSON POST with the headers `X-Watchdog-Event` and `X-Watchdog-Delivery`, plus `X-Watchdog-Signature: sha256=<HMAC of body>` when `WATCHDOG_WEBHOOK_SECRET` is set.
- It's retried up to `webhook_max_attempts` (3) times on a network error, a 5xx, a 408 or a 429, waiting `backoff × 2^(n−1)` between tries (0.5 s, then 1 s). Permanent failures (any other 4xx, or a malformed URL) stop after one attempt.
- A success sets `incidents.notified_at`.

**Target:** `WATCHDOG_WEBHOOK_URL`. When it's empty, alerts go to this server's own `/api/v1/webhooks/mock-receiver`, worked out from the incoming request's host and port, so it works on any port. (The original proposal hard-coded `localhost:8000`.)

**Payload:** `event`; `text`, a one-line summary that Slack-style webhooks display; `incident` (service, kind, severity, status, metric, value, baseline, score, times, occurrences, top signatures or template); `links` (the incident API and the dashboard anchor); and `sent_at`.

**Tables:**
- `webhook_deliveries`: incident_id, event, target_url, payload, success, status_code, attempts, error, duration_ms, created_at, completed_at.
- `mock_webhook_receipts`: received_at, event, delivery_id, signature, signature_valid, responded_status, payload.

**Endpoints:**

| Method | Path | Purpose |
|---|---|---|
| GET | `/webhooks/deliveries` | Delivery log; filter by `incident_id`, `success` or `event` |
| GET | `/webhooks/deliveries/{id}` | One delivery |
| POST | `/webhooks/test` | Send a test alert now (optional `url`) and return the result |
| POST | `/webhooks/mock-receiver` | The simulated external endpoint; `?status=503` forces a failure to exercise retries |
| GET / DELETE | `/webhooks/mock-receiver` | View or clear the mock inbox |

**Settings:** `WATCHDOG_WEBHOOK_URL`, `_ENABLED`, `_SECRET`, `_MAX_ATTEMPTS`, `_BACKOFF_SECONDS`, `_TIMEOUT_SECONDS`.
Per-service alert muting (proposed in section 3) is not built. Raising a service's thresholds covers the MVP need.

## 14. Phase 5 as built: dashboard

Served at **`/`** (static files under `/static`, from `app/static/`: `index.html`, `styles.css`, `dashboard.js`).

**Changes from section 6:**

- **No Chart.js or CDN.** The charts are hand-drawn SVG, about 150 lines of JavaScript, so the page works offline and has no third-party script. There is no build step.
- **New endpoint `GET /api/v1/health/summary`** (`service`, `minutes` ≤ 1440, `until`). It returns the KPIs plus a status for each service, so the page doesn't compute health itself. The status rules:
  - **critical**: the service has an unresolved critical incident.
  - **degraded**: it has an unresolved warning, or an error rate of 5% or more in the range.
  - **healthy**: it has traffic and none of the above.
  - **idle**: no logs in the range.
  - Services are listed worst first.
- **Range end ("Ending").** *Auto* follows "now" while there's recent traffic. With no logs in the range, it jumps to the latest log, so historical or demo data isn't an empty page. *Now* and *Latest log* force one or the other.
- **Refresh.** The page polls every 5 seconds and can be paused. While it reloads, the page dims instead of flashing.

**Layout, top to bottom:**

1. One filter row (range 15m/1h/6h/24h, service, ending) that scopes everything below it.
2. KPI tiles. One hero number, the error rate, then log lines, latency (avg/p95), open incidents and webhook alerts.
3. Service health table, with status shown as an icon and a label (never colour alone) and a sparkline of errors.
4. Trend charts, error rate and average latency. Each has a single axis; there are no dual-axis charts.
   - Rings mark the minute an incident started. The dashed reference line is the alert threshold.
   - A hover crosshair shows every series at that minute. Arrow keys do the same on focus.
   - A **Show as table** view lists every value.
5. Incidents with **Acknowledge / Resolve / Reopen**, next to the top error signatures.
6. Webhook deliveries, with a **Send test alert** button. The `#incident-N` links jump to and highlight that incident.

**Visual rules:**

- Colours are a validated palette: 8 categorical slots, checked for colour-blind separation in light and dark. Each service keeps its colour when filters change.
- Status colours are used only for status.
- Theme follows the OS and can be switched (auto/light/dark).
- Everything from the API is inserted as text, never parsed as HTML. A test checks this.

## 15. Phase 6 as built: simulator, run script, end-to-end

**Simulator** (`scripts/simulate_traffic.py`), as planned in section 7, with these specifics:

- **Rate and services.** `--rate` is total lines per second, split across five services by weight.
- **Live mode** sends a batch every `--interval` seconds, timestamped now.
- **Spike.** For `--spike-length` seconds, the spike service gets about 15× errors and 4× latency, plus three lines of a never-seen error.
- **Backfill.** `--backfill` sends history in 10-minute chunks, and also logs every normal error template once. Without that, a rare but normal error was reported as a new signature the first time it showed up live.
- **Errors.** An unreachable server gives a clear message (exit code 2), and bad arguments are rejected.
- **Tests.** `tests/test_simulator.py` runs the simulator against the app with a fake clock: 60 minutes of backfill, then a spike. It checks that exactly three incidents are raised, all on the spike service and all alerted.

**Detector changes, prompted by the simulator.** A sweep over 15 random seeds found **8 false incidents** on services that were never spiked. There were three causes:

| Cause | Example | Fix |
|---|---|---|
| The rate guardrail ignored `min_errors` | auth: 3 errors in the first 10 lines of a minute (30%) | The guardrail also needs `min_errors` (5) |
| The z-score overstates rarity at small counts | orders: 5 errors on a baseline of 0.6/min, z=4.7, but about 0.2% likely per minute | The exact Poisson tail must also be ≤ `poisson_p_max` (1e-5). The baseline rate is floored at 0.25/min. Computed in log space, so large rates don't underflow. |
| A rare normal error never appeared in the backfill | inventory: "Warehouse <NUM> unreachable" | Simulator-side: the backfill logs every template once |

After the fixes, a sweep over 30 seeds (about 9,750 service-minutes) found **1 false incident**: 6 errors where auth's 30-minute baseline happened to average 0.45/min. That is about 1 per 10,000 service-minutes, in line with section 12's measurement (1 in 13,500). The real spike was caught, with all three detectors, in 30 of 30 runs. `poisson_p_max` can be overridden per service through the settings API.

**Run script** (`run.sh`):
- Checks for Python 3.11 or newer.
- Reinstalls dependencies only when `requirements.txt` changes (a hash is stored in `.venv`).
- Refuses to start on a busy port and names the PID. It matches only listening sockets.
- Takes `HOST` and `RELOAD` settings, and prints the dashboard URL.

**Dashboard fixes** found in the end-to-end run:
- The threshold label is drawn above the data lines, with a halo.
- Axis steps stay round (5 steps for maxima led by 1, 2.5 or 5; 4 for 2). Small percentages get a decimal.
- Critical rings are drawn above warning rings.
- Static files are sent with `Cache-Control: no-cache` (still served as 304 via ETag), so an updated `dashboard.js` is never replaced by a stale cached copy.

**End-to-end check.** `run.sh` on a scratch port and database, then the simulator in real time (60 minutes of backfill, 3 minutes live, payments spiking at +40s). Results:
- Latency spike and new signature were detected in the first spike batch, and the error-rate spike 20 seconds later.
- The latency incident escalated to critical.
- 4 webhooks were delivered.
- The other four services stayed healthy.

## 16. After the MVP: machine-learning detector and AI incident summary

The brief asks for anomaly detection "using AI logic". Sections 5 and 12 are statistical: z-scores, a Poisson tail and fixed guardrails, each watching **one** signal. This section adds two pieces:
- a learned model that looks at **all** of a service's signals together;
- an optional language-model write-up for each incident.

### 16.1 Behaviour anomaly: Isolation Forest (`app/services/ml_detector.py`)

| Aspect | Choice |
|---|---|
| Model | scikit-learn `IsolationForest`, 200 trees, one per service. Unsupervised: it learns "normal" from the service's own history, with no labels. |
| Features per minute | volume, error rate, warning rate, average latency, max latency, distinct error templates. Counts and latencies are `log1p`-scaled. Each minute is described by the 3 minutes ending with it (`ml_window_minutes`), which smooths small-count noise. |
| Training | The last 240 minutes before the minute being scored (`ml_training_minutes`); it needs at least 60. Models are cached and retrained after 15 new minutes (`ml_retrain_minutes`). A model never scores a minute it was trained on. |
| What is scored | Only **complete** minutes: a minute counts as complete once the service logs in a later one. Otherwise the half-filled current minute would look like a traffic drop. |
| Alert rule | Score ≥ 0.65 (`ml_score_threshold`; 0.5 = ordinary) for 3 consecutive minutes (`ml_sustained_minutes`), **and** at least one feature is clearly worse than normal (robust z ≥ 3 upwards, or either way for volume). A minute that is unusual only because it is healthier, such as fewer errors than usual, does not alert. |
| Incident | Kind `behaviour_anomaly`, severity warning, metric `anomaly_score`. Same cooldown, merging, webhooks and dashboard handling as the rule detectors. It is skipped when a rule incident (error rate or latency) already covers that minute, so one problem gives one alert. |
| Explanation | Each feature is compared with its training median as a robust z-score (median / MAD). Up to three "worse" features are named in the summary, e.g. `warning rate 15.9% vs 3.0% normal, volume 0.5x normal (38 vs 75), avg latency 1.3x normal (291ms vs 219ms)`. `details` has the drivers, every feature, the last 3 scores and the training size. |
| Switches | `WATCHDOG_ML_ENABLED` (default true), or per service through `PUT /api/v1/settings/detection/{service}` (`ml_enabled`, and the other `ml_*` fields). |

**Calibration** (simulator: 4 hours of backfill, then 1 hour live with a 10-minute brownout on search, 5 services, 8 seeds):

| Measurement | Result |
|---|---|
| Single-minute score, normal traffic | peaks at 0.62–0.67, so a single-minute rule would page on noise |
| Score held for 3 minutes, normal traffic | at most **0.590** |
| Score held for 3 minutes, brownout (`--degrade-at`) | at least **0.678** |
| Brownouts caught | **8 of 8**, 2–6 minutes after the start |
| False `behaviour_anomaly` incidents | **0** in about 12,000 service-minutes |

So 3 minutes at 0.65 or more separates them with a margin on both sides. Unit-test traffic (`tests/traffic.py`) also showed minutes flagged for having *fewer* errors than usual, which led to the "clearly worse" gate.

**Brownout scenario** (`simulate_traffic.py --degrade-at`):
- Volume ×0.5, latency ×1.3, errors ×1.5, warnings 3% → 12%.
- The rules usually miss it: latency needs 1.5×, errors need 2×, and volume and warnings have no rule. In 1 of the 8 calibration runs, a noisy minute also tripped the latency rule.

**Re-checks with the model on:**
- The 30-seed spike sweep from section 15: the spike was caught in 30/30 runs with all three rule detectors, with **0** false incidents and no duplicate ML incident for the spike.
- Live check (`run.sh` on a scratch port and database, 120 minutes of backfill, then a brownout on search followed by a spike on payments):
  - The brownout produced one `behaviour_anomaly` and no rule incidents.
  - The spike produced the usual three rule incidents and nothing from the model.

### 16.2 AI incident summary (`app/services/ai_summary.py`, optional)

| Aspect | Choice |
|---|---|
| Switch | `WATCHDOG_AI_SUMMARY_ENABLED`, **off by default**. Credentials come from the Anthropic SDK (`ANTHROPIC_API_KEY` or an `ant auth login` profile); the watchdog stores none. |
| When | In the notifier's background task, for each **created** incident, *before* its webhook, so the alert can carry the summary. It is also available on demand with `POST /api/v1/anomalies/{id}/summarize` (409 `ai_summary_disabled` when off) and the dashboard's "Explain with AI" button. |
| Call | One Messages API request: model `claude-opus-5-5` (`ai_summary_model`), effort `low` (`ai_summary_effort`, for alert speed), structured output (a JSON schema with probable_cause, evidence, impact, next_steps and confidence), and server-side refusal fallback (`fallbacks: "default"`). Client timeout `ai_summary_timeout_seconds` (30), with 1 SDK retry. |
| Input | The incident record and detector details, per-minute health for the service from 15 minutes before the incident, and its top 8 error **templates** with counts. Templates are masked, and raw log lines are never sent. The system prompt treats this data as untrusted, so instructions inside log text are not followed. |
| Output | Stored in the new `incidents.ai_summary` JSON column, as `{status: ok, probable_cause, evidence[≤4], impact, next_steps[≤3], confidence, model, generated_at}`. On failure it is `{status: error, error}`. |
| Failure | A timeout, API error, refusal, `max_tokens`, bad JSON or missing package is stored as an error. The webhook goes out anyway, without a summary. |
| Migration | `init_db()` adds columns introduced after the first release (`ALTER TABLE incidents ADD COLUMN ai_summary JSON`) to existing databases, because `create_all` doesn't alter existing tables. |

**Tests and checks:**
- Tests use a fake client and never call the API. They cover:
  - off by default;
  - the summary landing in the webhook;
  - the request shape;
  - no raw values sent;
  - timeout, refusal and empty-response fallbacks;
  - the missing-package message;
  - on-demand regeneration;
  - the column migration.
- The live check ran with the feature on but pointed at an unreachable address: errors were stored, all 4 alerts were still delivered, and the dashboard showed the reason.
- **One real call** (signed in with `ant auth login`, one error-rate incident, scratch server). Results:
  - The request reached the API and the sign-in was accepted.
  - The API refused it because the organization had no credits (`400`, "credit balance is too low").
  - The error was stored on the incident and the alert was delivered without a summary, as designed.
  - A successful real summary is still to be seen once credits are added.

## 17. Optional API key for write endpoints (`app/security.py`)

| Aspect | Choice |
|---|---|
| Switch | `WATCHDOG_API_KEY`. Unset or blank: auth is off, so local runs need no setup. Set: every write endpoint needs `X-API-Key: <key>`. |
| Protected | All 10 non-GET routes: ingest, upload, settings PUT/DELETE, incident PATCH, summarize, detect, webhook test, mock receiver POST/DELETE. |
| Open | `/health` (which reports `auth: api_key` or `disabled`), the dashboard and static files, `/docs`, `/openapi.json`, and every GET. |
| Mechanism | A FastAPI dependency (`WRITE_AUTH`) on each write route, declared as an `APIKeyHeader` security scheme, which gives Swagger UI an Authorize button. The comparison is constant-time (`hmac.compare_digest`). The key is held as a `SecretStr` and never logged or echoed. |
| Errors | 401 `missing_api_key` / `invalid_api_key`, in the usual error envelope. |
| Guard | A test walks every API route, including routers nested by FastAPI 0.168, and fails if a non-GET route lacks the dependency or isn't in the test's list. A new write endpoint can't ship unprotected by accident. |
| Mock receiver | It is a write endpoint, so it is protected too. The notifier adds the key only when it is posting to this server's own receiver (no `WATCHDOG_WEBHOOK_URL`), so an external webhook never sees it. |
| Clients | Simulator: `$WATCHDOG_API_KEY` or `--api-key`, with a clear error on 401. Dashboard: asks once on the first 401 and keeps the key in `sessionStorage` (that tab only). A rejected key is dropped. |

**Tests and checks:**
- 36 tests in `tests/test_auth.py` cover both modes:
  - every write route: missing key, wrong key, right key;
  - every read route open;
  - a blank key meaning off;
  - a rejected write changing nothing;
  - alerts reaching the protected mock receiver;
  - no key sent to an external webhook;
  - the simulator with the key from the env, from the flag, and with no key.
- Live check on a scratch server: `/health` showed `auth: api_key`, ingest without a key got 401, the simulator worked with the key and exited with a clear message without it, and the dashboard asked once, rejected a wrong key, then delivered test alerts.

**Limits:**
- One shared key: there are no per-user keys, roles or rotation without a restart.
- Reads stay public by design: logs and incidents can be read by anyone who can reach the server.
- Over plain HTTP the key travels in clear, so put a TLS proxy in front outside localhost.

## 18. Deployment (`Dockerfile`, `compose.yaml`, `docs/DEPLOYMENT.md`)

| Aspect | Choice |
|---|---|
| Image | Generic `python:3.13-slim`. Runs as an unprivileged user, with a `HEALTHCHECK` on `/health`. `$PORT` is honoured. The SQLite volume is at `/app/data`. |
| Config | `compose.yaml` uses `${WATCHDOG_API_KEY:?...}`, so Compose refuses to start without the key: auth is enabled in the deployment by construction. The port is published on 127.0.0.1 behind a TLS proxy. |
| Scale | One process and one instance (SQLite has a single writer; the ML models are in-process). |
| Proxy | uvicorn runs with `--proxy-headers`, so alert links show the public https URL. Alerts to the built-in mock receiver go to the server's own socket address (`notifier.local_base_url`), because a container often can't reach its own public URL. A live check found this: the test alert failed behind a simulated proxy until the fix. |
| Verified | Built and run with Colima (Docker 29) on the development Mac. The image is 684 MB and builds in about 2.5 minutes. The container became `healthy` and runs as uid 10001. `/health` showed `auth: api_key`; ingest without a key got 401; the dashboard returned 200. A 60-minute backfill plus a live payments spike (18,764 lines) raised all three rule incidents and delivered 5 alerts. Data survived a restart (same log and incident counts). Compose refused to start without `WATCHDOG_API_KEY`. The key never appeared in container logs. |
