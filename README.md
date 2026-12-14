# Event Watchdog

An API-first observability watchdog for SRE teams. It parses application and platform logs, learns each service's normal behaviour, detects **error-rate spikes**, **latency spikes** and **new error signatures**, sends a **webhook alert** when a threshold is breached, and shows health trends on a live dashboard.

Built with FastAPI, SQLAlchemy 2 and SQLite. No external services are needed: alerts go to a built-in mock receiver unless you point them at a real webhook URL.

**Presentation:** an 18-slide overview deck: [PowerPoint](docs/PRESENTATION.pptx) or [Markdown source](docs/PRESENTATION.md) (Marp). To rebuild the PowerPoint after editing: `npx @marp-team/marp-cli docs/PRESENTATION.md --pptx -o docs/PRESENTATION.pptx`.

## Quick start

Needs Python 3.11 or newer, on macOS or Linux.

```bash
./run.sh
```

The first run creates `.venv` and installs the dependencies. Then open:

- **Dashboard:** http://127.0.0.1:8000/
- **API docs (Swagger):** http://127.0.0.1:8000/docs
- **Health check:** http://127.0.0.1:8000/health

In a second terminal, start some traffic. This sends an hour of history, then 10 minutes of live logs, and makes `payments` misbehave two minutes in:

```bash
.venv/bin/python scripts/simulate_traffic.py --backfill 60 --duration 600 --spike-at 120
```

Within a few seconds of the spike, the dashboard turns `payments` **Critical** and lists three incidents: an error-rate spike, a latency spike and a new error signature. Each one sends a webhook alert, shown under *Webhook deliveries*.

### run.sh options

| Variable | Default | Purpose |
|---|---|---|
| `PORT` | `8000` | Port to listen on. The script stops with a clear message if the port is taken. |
| `HOST` | `127.0.0.1` | `0.0.0.0` makes it reachable from your network |
| `RELOAD` | `1` | `0` turns off auto-reload on code changes |
| `WATCHDOG_DATABASE_URL` | `sqlite:///./data/watchdog.db` | Database file. Use a separate one for demos. |
| `PYTHON` | first 3.11+ found | Python used to build `.venv`. The script skips an old system `python3` (such as Xcode's 3.9), and rebuilds `.venv` if the Python it was built from has been removed, for example by `brew cleanup`. |

Example of a demo server that leaves your main database alone:

```bash
PORT=8001 WATCHDOG_DATABASE_URL=sqlite:///./data/demo.db ./run.sh
```

## Sending logs

**JSON entries:**

```bash
curl -s localhost:8000/api/v1/logs/ingest -H 'Content-Type: application/json' -d '{
  "entries": [{"timestamp": "2026-12-13T10:00:00Z", "service": "payments", "level": "ERROR",
               "message": "Timeout after 3012ms calling bank", "response_time_ms": 3012}]}'
```

**Raw lines.** The format is detected for you: JSON lines, `TS LEVEL [service] message`, or Python logging style.

```bash
curl -s localhost:8000/api/v1/logs/ingest -H 'Content-Type: application/json' \
  -d '{"lines": ["2026-12-13T10:00:01Z ERROR [payments] Card declined latency=180ms"]}'
```

**A file** (`.log`, `.txt`, `.jsonl`, `.ndjson` or `.json`; 5 MB maximum):

```bash
curl -s localhost:8000/api/v1/logs/upload -F file=@scripts/sample_logs/app.log
```

Every ingest response reports how many lines were stored or rejected and why, plus any incidents the batch raised. Bad lines never fail the whole batch.

## The simulator

`scripts/simulate_traffic.py` sends realistic traffic for five services (`payments`, `auth`, `search`, `orders`, `inventory`). The traffic is mostly INFO lines with 1–2% errors from recurring templates and realistic latency.

| Option | Default | Purpose |
|---|---|---|
| `--url` | `http://127.0.0.1:8000` | Watchdog to send to |
| `--rate` | `5` | Log lines per second, across all services |
| `--duration` | `600` | Seconds of live traffic; `0` sends the backfill only |
| `--backfill` | `0` | Minutes of history to send first. Detectors need about 5 minutes of baseline; new signatures need 30. |
| `--spike-at` | none | Seconds into the live run when the spike starts |
| `--spike-service` | `payments` | Service that spikes |
| `--spike-length` | `120` | Spike duration in seconds |
| `--degrade-at` | none | Seconds into the live run when a **brownout** starts (see below) |
| `--degrade-service` | `search` | Service that browns out |
| `--degrade-length` | `600` | Brownout duration in seconds |
| `--services` | all five | Comma-separated subset |
| `--seed` | random | Makes the traffic repeatable |

During the spike, the service logs about 15× its normal errors at 4× its normal latency, plus an error message it has never logged before.

During a brownout, every signal moves a little and none enough to trip its own rule: volume halves, latency rises 1.3×, errors 1.5×, and warnings (429s) go from 3% to 12%. The rules usually stay quiet; the ML detector reports it (8 of 8 calibration runs, 2–6 minutes in). To see it, give the model an hour of history first:

```bash
python scripts/simulate_traffic.py --backfill 90 --duration 900 --degrade-at 120
```

## How detection works

For each service, every minute is compared with the 30 minutes before it:

- **Error-rate spike.** Fires when errors per minute have a z-score of 4 or more, with at least 5 errors and at least twice the baseline mean. The count must also be less than 1-in-100,000 likely under a Poisson model of the baseline: with small counts, z-scores make a few extra errors look rarer than they are. A fixed guardrail also fires at 25% errors with at least 10 lines and 5 errors, and marks the incident critical at 50%.
- **Latency spike.** Fires when the minute's average latency has a z-score of 4 or more and is at least 1.5× the baseline. It's critical at a z-score of 5 or more and 3× the baseline.
- **New error signature.** Fires for an ERROR message template not seen in the last 24 hours, once the service has 30 minutes of history. Templates hide numbers, IDs, IPs and hex values, so `Timeout after 3012ms` and `Timeout after 87ms` count as one signature.

- **Behaviour anomaly (machine learning, on by default).** An Isolation Forest per service learns what a normal minute looks like from the service's last 4 hours (no labels needed). It looks at volume, error rate, warning rate, average and max latency, and the number of distinct errors together, each smoothed over 3 minutes. It reports a warning when a service has been unusual for 3 minutes in a row *and* at least one signal is clearly worse than normal. The summary says what changed, for example `volume 0.5x normal (38 vs 75), warning rate 12.4% vs 3.1% normal`. It catches combined, moderate changes that stay under every rule, and it stays quiet when a rule has already raised the same problem. It starts after 60 minutes of history and retrains every 15 minutes. Turn it off with `WATCHDOG_ML_ENABLED=false`, or per service with `{"ml_enabled": false}` in the settings API.

A breach within 5 minutes of an open incident of the same kind merges into it instead of creating a duplicate. Severity only goes up. Webhooks are sent when an incident is **created** or **escalated**, with retries on network errors and on 5xx, 408 and 429 responses.

Thresholds can be changed globally (`.env`, see `.env.example`) or per service at runtime:

```bash
curl -s -X PUT localhost:8000/api/v1/settings/detection/search -H 'Content-Type: application/json' \
  -d '{"z_threshold": 5, "min_errors": 10}'
```

ARCHITECTURE.md has the full design, including why z = 4.0: false positives were measured on synthetic traffic.

## Webhook alerts

By default, alerts go to this server's own mock receiver (`/api/v1/webhooks/mock-receiver`), which stores every alert it receives. To send them somewhere real, such as a Slack incoming webhook, set these in `.env`:

```
WATCHDOG_WEBHOOK_URL=https://hooks.slack.com/services/...
WATCHDOG_WEBHOOK_SECRET=change-me   # optional: adds an HMAC-SHA256 X-Watchdog-Signature header
```

The payload includes a ready-to-post `text` field, the incident, and a link to it on the dashboard.

## AI incident summary (optional, off by default)

When it's on, each new incident gets a short write-up from Claude before its alert goes out: the probable cause, the evidence, the impact and up to three next steps, with a confidence level. It's stored on the incident, added to the webhook (`incident.ai_summary`, plus a "Probable cause" line in `text`) and shown on the dashboard, where an **Explain with AI** button can also ask for one on demand.

To turn it on, install the dependencies (`anthropic` is in `requirements.txt`) and sign in once:

```bash
ant auth login   # or set ANTHROPIC_API_KEY
```

Then add to `.env` and restart:

```
WATCHDOG_AI_SUMMARY_ENABLED=true
# WATCHDOG_AI_SUMMARY_MODEL=claude-opus-5-5
# WATCHDOG_AI_SUMMARY_EFFORT=low        # low keeps alerts fast; medium or high for deeper analysis
# WATCHDOG_AI_SUMMARY_TIMEOUT_SECONDS=30
```

- **What is sent:** the incident record, per-minute health numbers for that service around the incident, and its top error **templates** with counts. Templates have numbers, IDs, IPs and hex values masked; raw log lines are never sent.
- **Failures don't block alerts.** On a timeout, an API error, a refusal or a missing package, the reason is stored on the incident and the alert is sent without a summary.
- **Cost and speed:** one API call per new incident, billed to your Anthropic account. The alert waits for the summary, up to the timeout.
- If the model declines a request, the API retries it on Anthropic's recommended fallback model (`fallbacks: "default"`).
- **No API credits?** Signing in works, but every summary fails with "Your credit balance is too low" until the Console organization has credits (Console → Plans & Billing). The reason shows on the incident, and alerts still go out.

## Deploying (Docker)

A generic `Dockerfile` and a `compose.yaml` deployment config are included. The compose config **requires** `WATCHDOG_API_KEY`, so a deployed server always has write auth on:

```bash
( umask 077; python3 -c 'import secrets; print("WATCHDOG_API_KEY=" + secrets.token_urlsafe(32))' > .env.docker )   # key file, not printed
docker compose --env-file .env.docker up -d --build
```

See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for plain Docker, container platforms, TLS, backups and key rotation.

## API key (optional)

Auth is **off** by default, so local runs need no setup. Set a key and every endpoint that changes data needs an `X-API-Key` header:

```bash
export WATCHDOG_API_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
./run.sh
```

| Needs `X-API-Key` (when set) | Always open |
|---|---|
| `POST /logs/ingest`, `POST /logs/upload` | `/health` (shows `"auth": "api_key"` or `"disabled"`) |
| `PUT` / `DELETE /settings/detection/{service}` | the dashboard (`/`) and `/static/*` |
| `PATCH /anomalies/{id}`, `POST /anomalies/{id}/summarize`, `POST /anomalies/detect` | every `GET` endpoint |
| `POST /webhooks/test`, `POST` / `DELETE /webhooks/mock-receiver` | `/docs`, `/openapi.json` |

- A missing header gets 401 `missing_api_key`, and a wrong one 401 `invalid_api_key`.
- **curl:** `curl -X POST localhost:8000/api/v1/logs/ingest -H "X-API-Key: $WATCHDOG_API_KEY" -H 'Content-Type: application/json' -d '{"entries": [...]}'`
- **Simulator:** sends the key automatically when `WATCHDOG_API_KEY` is set in its shell, or with `--api-key`.
- **Swagger UI** (`/docs`): click **Authorize** and paste the key.
- **Dashboard:** viewing needs nothing. The first change (Acknowledge, Resolve, Send test alert, Explain with AI) asks for the key once and keeps it for that browser tab only.
- **Alerts:** the server's alerts to its own mock receiver include the key. A configured `WATCHDOG_WEBHOOK_URL` (Slack and so on) never receives it.
- Use a long random key and HTTPS outside your machine: the header is sent in clear over plain HTTP.

## API overview

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/logs/ingest` | Ingest JSON entries or raw lines |
| POST | `/api/v1/logs/upload` | Upload a log file |
| GET | `/api/v1/logs` | Search logs (service, level, time, text) |
| GET | `/api/v1/logs/signatures` | Top error templates |
| GET | `/api/v1/health/summary` | KPIs plus a status per service |
| GET | `/api/v1/health/trends` | Error rate and latency per time window |
| GET, PATCH | `/api/v1/anomalies`, `/api/v1/anomalies/{id}` | List incidents; acknowledge or resolve one |
| POST | `/api/v1/anomalies/detect` | Re-run detection over a time range |
| POST | `/api/v1/anomalies/{id}/summarize` | Write the AI summary now (needs the feature on) |
| GET, PUT, DELETE | `/api/v1/settings/detection[/{service}]` | View and override thresholds |
| GET, POST | `/api/v1/webhooks/deliveries`, `/api/v1/webhooks/test` | Delivery log; send a test alert |
| GET, POST, DELETE | `/api/v1/webhooks/mock-receiver` | The simulated alert endpoint |

Errors always use one shape: `{"error": {"code", "message", "details"}}`.

## Project layout

```
app/            FastAPI app: api/ (routes), services/ (parser, aggregator, detector, notifier, summary), static/ (dashboard)
tests/          pytest suite
scripts/        simulate_traffic.py, sample logs, Swagger demo data
docs/           step-by-step verification guides for each phase
ARCHITECTURE.md design and the decisions behind it
prompts.md      log of the prompts used to build this project
```

## Tests

```bash
.venv/bin/pytest -q
```

Tests use their own database (`data/test_watchdog.db`) and never touch your data.
