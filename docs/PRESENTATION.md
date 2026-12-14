---
marp: true
theme: default
paginate: true
title: "Event Watchdog: Intelligent Observability"
style: |
  section { font-size: 24px; padding: 48px 64px 40px; justify-content: flex-start; }
  section h1 { font-size: 52px; }
  section h2 { font-size: 36px; margin: 0 0 0.4em; }
  section ul, section ol { margin: 0.3em 0; }
  section li { margin: 0.15em 0; }
  section p { margin: 0.45em 0; }
  section table { font-size: 0.88em; margin: 0.5em 0; }
  section pre { font-size: 0.72em; margin: 0.5em 0; }
  section.dense { font-size: 20px; }
  section.lead { justify-content: center; }
---

<!--
Slide deck in Marp Markdown. On GitHub it reads as one page; each "---" is a new slide.
To present: open in VS Code with the "Marp for VS Code" extension, or export with
  npx @marp-team/marp-cli docs/PRESENTATION.md --pptx -o docs/PRESENTATION.pptx    (or --pdf / --html)
The committed docs/PRESENTATION.pptx was built this way (slides are images, so edit this file, not the .pptx).
-->

<!-- _class: lead -->

# Event Watchdog
## Intelligent Observability & Event Watchdog

An API-first service that reads application logs, spots trouble on its own, raises an alert and shows service health on a live dashboard.

Python · FastAPI · SQLAlchemy 2 · SQLite · scikit-learn · Docker

github.com/pmdwasil/event-watchdog

---

## The problem

- Services write thousands of log lines a minute, and **nobody reads them until something breaks**.
- Fixed alert thresholds fail in both directions:
  - **too tight:** they page on normal noise, and people learn to ignore the alerts;
  - **too loose:** a slow "brownout" stays below every threshold.
- On-call engineers need to know **what changed, why it fired, and where to look**, not just "error count > 50".

**Goal:** turn raw logs into a small number of explained, trustworthy incidents.

---

## What it does

1. **Ingest:** JSON or raw log lines through the API, or a file upload. JSON lines, standard text and Python logging formats are detected automatically.
2. **Parse:** pull out timestamp, service, level, message and latency. Mask variable parts to get an *error signature*:
   `"Timeout after 3012ms for user 8812"` becomes `Timeout after <NUM>ms for user <NUM>`.
3. **Aggregate:** one-minute health buckets per service.
4. **Detect:** score each service against **its own** recent baseline.
5. **Alert:** create or escalate an incident, then send a signed webhook with retries.
6. **Visualize:** dashboard with health trends, incident markers and alert history.

---

## Architecture

```
 raw logs ─► Parser ─► log_entries ─► Aggregator ─► health_buckets (service × minute)
 (API/file)    │                                          │
               └─ fingerprint (error signature)           ▼
                                        Detectors: 3 statistical rules + Isolation Forest
                                                          │ breach?
                                                          ▼
                              incidents ─► (optional AI summary) ─► Notifier ─► webhook
                                  │                                   (mock receiver,
                                  ▼                                    Slack, PagerDuty…)
                         Dashboard (polls the REST API)
```

- **API-first:** the dashboard uses the same public REST API as every other client; OpenAPI docs at `/docs`.
- **One process, SQLite in WAL mode:** nothing else to run; one writer, and readers never block it.

---

## Tech choices

| Need | Choice | Why |
|---|---|---|
| API | **FastAPI** + Pydantic | Typed validation, automatic OpenAPI, background tasks |
| Storage | **SQLAlchemy 2** + SQLite (WAL) | No setup; easy to swap for Postgres later |
| Detection | Statistics + **scikit-learn** Isolation Forest | Explainable, needs no labels or GPU |
| Alerts | httpx, HMAC-SHA256 signing | Retries with backoff and a delivery log |
| Dashboard | Plain HTML, CSS and JS, SVG charts | No build step; light and dark themes |
| Optional AI | Anthropic SDK (Claude) | Writes a short incident summary; off by default |
| Ship | Docker + Compose | Any host; API key required when deployed |

---

## Detection 1: three explainable rules

**Error-rate spike** (adaptive baseline)
- Compared with the service's previous 30 minutes: z ≥ 4 **and** errors ≥ 5 **and** ≥ 2× the mean **and** an exact Poisson tail ≤ 1e-5.
- A static **25% error-rate guardrail** catches "everything is failing" while the baseline is still learning.

**Latency spike:** z ≥ 4 and at least 1.5× the baseline average.

**New error signature:** an ERROR-level template this service hasn't logged in 24 hours. That's often a bad deploy.

Every alert says **why** it fired, for example: *error rate 16.4% (10/61 lines) vs baseline 2.6%, z=6.8*.

---

<!-- _class: dense -->

## Alert hygiene: fewer, better incidents

- **One incident per problem:** repeat detections update the existing incident instead of opening new ones.
- **5-minute cooldown** per service and kind. **Escalation** (warning to critical) skips it and alerts right away.
- **Thresholds per service** can be changed at runtime through the API, with no restart.

**Measured, not guessed.** A random-traffic sweep with the simulator found false incidents. The fixes:

| Before | After |
|---|---|
| 8 false incidents over 15 seeds | **1 in about 10,000 service-minutes** (30 seeds) |
| | Real spike caught by **all 3 detectors in 30 of 30** runs |

The fixes were a Poisson tail check for small counts, `min_errors` on the guardrail, and a better simulator backfill.

---

<!-- _class: dense -->

## Detection 2: machine learning (Isolation Forest)

Catches a **brownout**: several signals slightly off at once, none of them past a rule threshold.

- **One unsupervised model per service** (200 trees), trained on its last 240 minutes. No labels needed.
- **6 features per minute:** volume, error rate, warning rate, average and max latency, distinct error templates, each smoothed over 3 minutes.
- **Alerts only when it's sustained and worse:** score ≥ 0.65 for 3 minutes in a row **and** at least one feature clearly worse than normal. Healthier-than-usual traffic never pages.
- **Explained:** *warning rate 15.9% vs 3.0% normal, volume 0.5× normal (38 vs 75), avg latency 1.3× normal*

| Calibration | Result |
|---|---|
| Normal traffic, highest 3-minute score | 0.590 |
| Brownout, lowest 3-minute score | 0.678 |
| Brownouts caught | **8 of 8**, 2–6 minutes in |
| False ML incidents | **0** in about 12,000 service-minutes |

---

## Optional AI incident summary

When it's switched on, each new incident gets a short summary from Claude **before** the alert goes out:

- **Probable cause** with a confidence level, **evidence**, **impact** and **next steps**.
- Only masked error templates and health numbers are sent, never raw log lines. The prompt treats log data as untrusted.
- **Structured JSON output**, a time limit, and it never blocks or breaks alerting. If it fails, the alert still goes out, with the error recorded.
- Also available on demand: the **"Explain with AI"** button, or `POST /anomalies/{id}/summarize`.

**Status:** built and tested with a stand-in client (9 tests). A real API call reached Anthropic but was refused because the account had no API credits, and alerting carried on as designed.

---

## Webhook alerts

- Sent on **created** and **escalated** incidents, in the background so log ingest is never slowed.
- **3 attempts** with backoff; permanent failures (4xx other than 408 and 429) are not retried; every attempt is in the **delivery log**.
- **HMAC-SHA256 signature** header when a secret is set.
- Works out of the box with a built-in **mock receiver**. Point `WATCHDOG_WEBHOOK_URL` at Slack or PagerDuty for real alerts.
- The payload carries the summary, severity, the evidence, the top error signatures and links to the incident and the dashboard.

---

## Dashboard

- **Key figures:** error rate, log volume, latency (average and p95), open incidents, alert delivery.
- **Service health table:** status, error rate, a sparkline, latency and open incidents per service.
- **Health trends:** error rate and latency over time, with incident markers and the alert threshold.
- **Incidents:** why each one fired; Acknowledge, Resolve and Reopen; the AI summary when enabled.
- **Webhook log** and a "Send test alert" button.
- Time range of 15 minutes to 24 hours, a service filter, auto-refresh, light and dark themes.

---

## Security: optional API key

- `WATCHDOG_API_KEY` **unset** means no auth, so local runs need no setup.
- When it's **set**, all **10 write endpoints** need an `X-API-Key` header; reads, `/health` and the dashboard stay open.
- Constant-time comparison; the key is never logged or echoed.
- **A guard test fails the build** if anyone adds a write endpoint without the check.
- The key goes only to the server's own mock receiver, **never to an external webhook**.
- The dashboard asks for the key once per browser tab; the simulator reads it from the environment.

---

## Deployment: Docker

```bash
( umask 077; python3 -c 'import secrets; print("WATCHDOG_API_KEY=" + secrets.token_urlsafe(32))' > .env.docker )
docker compose --env-file .env.docker up -d --build
```

- Generic `python:3.13-slim` image; runs as a **non-root** user; `HEALTHCHECK` on `/health`; data on a volume.
- `compose.yaml` **won't start without the key**, so auth is always on when deployed.
- Published on localhost for a TLS proxy (Caddy, nginx or a load balancer); proxy-aware links in alerts.

**Checked for real (Colima, Docker 29):** container healthy · 401 without the key · spike gave 3 incidents and 4 of 4 alerts delivered · data kept across a restart.

---

## Quality

| | |
|---|---|
| Automated tests | **168 passing** (pytest), about 2.5 minutes |
| Test areas | parser, aggregation, rule and ML detectors, API, upload, webhooks, dashboard, AI summary, auth, database recovery, simulator |
| Simulator | Realistic traffic for 5 services; error and latency **spike** and slow **brownout** modes; backfill of history |
| End-to-end runs | Live server plus simulator for every phase, plus the Docker container |
| Code | about 3,300 lines of Python, 1,000 of dashboard code, 1,750 of tests |

Each phase was checked by running it, not only by tests: Swagger walk-throughs and dashboard checks are in `docs/`.

---

<!-- _class: dense -->

## Live demo (about 5 minutes)

```bash
./run.sh                                     # http://localhost:8000
.venv/bin/python scripts/simulate_traffic.py --backfill 60 --duration 300 --spike-at 60
```

1. Dashboard: 5 healthy services, with 60 minutes of history.
2. At about +60s, payments spikes. Within about 15 seconds the dashboard shows:
   - **new error signature**: "Payment provider certificate expired…"
   - **latency spike** (escalates to critical)
   - **error-rate spike**: 16.4% vs 2.6%
3. Open an incident: why it fired, the top signatures, the webhook delivery.
4. Acknowledge, then Resolve.
5. Optional: `--degrade-at 60` for a slow brownout that only the **ML detector** catches.

---

<!-- _class: dense -->

## How it was built

- **AI-paired build:** an AI assistant wrote all of the code from the prompts; no code was edited by hand. Every prompt is logged in `prompts.md` (emails redacted).
- A **commit after every feature**: 40+ commits.

| Milestone | Elapsed |
|---|---|
| Scaffold, parser and ingest (Phases 1–2) | 0h 20m |
| Rule detectors and incident API (Phase 3) | 1h 07m |
| Webhook alerts (Phase 4) | 2h 11m |
| Dashboard (Phase 5) | 2h 20m |
| **MVP complete:** simulator, run script, README (Phase 6) | **2h 47m** |
| ML detector and AI summary | 4h 11m |
| API key auth, then Docker deployment | 5h 18m, then 5h 50m |

Target: MVP in 4–6 hours (16-hour maximum). **The MVP was done in 2h 47m.**

---

## Limits and next steps

**Known limits**
- SQLite means one instance and one writer: fine for a team, not for fleet scale.
- One shared API key; reads are public by design.
- AI summary not yet proven against the live API (blocked by account credits).

**Next steps**
- Postgres plus a queue for scale-out; log retention and down-sampling.
- Per-user keys and roles; authenticated reads.
- Slack and PagerDuty formatting; on-call routing.
- Learn per-service thresholds from acknowledged and resolved incidents.

---

<!-- _class: lead -->

# Thank you

**Repo:** github.com/pmdwasil/event-watchdog

**Docs:** `README.md` · `ARCHITECTURE.md` · `docs/DEPLOYMENT.md` · `prompts.md`

Questions?
