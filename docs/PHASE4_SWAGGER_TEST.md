# Phase 4: verify webhook alerts yourself in Swagger

This takes about 5 minutes and reuses the Phase 3 demo files in `scripts/swagger_demo/`.
Every expected result below was checked against a real run.

**How alerts work:** an alert (webhook) is sent when an incident is **created** or **escalated** from warning to critical. An ongoing spike that merges into an open incident sends nothing more. By default, alerts go to this server's own **mock receiver**, a stand-in for Slack or PagerDuty that stores everything it's sent, so you can inspect it.

---

## Step 0: start a fresh demo server with a signing secret

Stop any old demo server with **Ctrl+C** in the tab where it's running. Then check that port 8001 is free. This command should print nothing:

```bash
lsof -ti tcp:8001 -sTCP:LISTEN
```

If it prints a process ID, a server is still running on 8001. Stop it first, or the new server fails with `[Errno 48] Address already in use`, and Swagger keeps talking to the **old** server, which has no secret. Then run:

```bash
rm -f data/demo.db data/demo.db-shm data/demo.db-wal
```

```bash
PORT=8001 WATCHDOG_DATABASE_URL=sqlite:///./data/demo.db WATCHDOG_WEBHOOK_SECRET=demo-secret ./run.sh
```

Open **http://localhost:8001/docs**. Run any `pbcopy` commands in a **second** terminal tab, so the server keeps running.

`WATCHDOG_WEBHOOK_SECRET` makes every alert carry an HMAC-SHA256 signature (`X-Watchdog-Signature`). The receiver uses it to prove the alert really came from the watchdog.

---

## Step 1: upload the baseline

**`POST /api/v1/logs/upload`** with `scripts/swagger_demo/baseline.log`. Expected: `"stored": 1600, "anomalies": []`.

**`GET /api/v1/webhooks/deliveries`**. Expected: `"total": 0`, because normal traffic sends no alerts.

---

## Step 2: trigger an incident, and its alert goes out

**`POST /api/v1/logs/ingest`** with `scripts/swagger_demo/step4_error_spike.json` (`pbcopy < scripts/swagger_demo/step4_error_spike.json`).
Expected: `anomalies[0]` has `"incident_id": 1, "action": "created"`.

**`GET /api/v1/webhooks/deliveries`**. Expected: one delivery:
```json
{"id": 1, "incident_id": 1, "event": "incident.created", "success": true, "status_code": 200,
 "attempts": 1, "error": null, "target_url": "http://localhost:8001/api/v1/webhooks/mock-receiver", ...}
```
`payload` shows exactly what was sent.

---

## Step 3: see what the "external system" received

**`GET /api/v1/webhooks/mock-receiver`**. Expected: `"total": 1`. The item shows:
- `"event": "incident.created"` and `"delivery_id": "1"`, which links it to step 2.
- `"signature_valid": true`: the signature matches the secret.
- `payload.text`: `🔴 [CRITICAL] orders: error rate 60.0% (12/20 lines) vs baseline 1.7%, z=11.7`. This is the line a Slack channel would show.
- `payload.incident`: the service, kind, severity, value, baseline, score, times and top error signatures.
- `payload.links.incident`: a link back to `GET /api/v1/anomalies/1`.

**`GET /api/v1/anomalies/{incident_id}`** with `incident_id = 1`. Expected: `notified_at` is now set.

---

## Step 4: an ongoing spike doesn't spam

**`POST /api/v1/logs/ingest`** with `scripts/swagger_demo/step5_spike_continues.json`.
Expected: `"action": "updated"`. **`GET /api/v1/webhooks/deliveries`** still shows `"total": 1`.

---

## Step 5: every new incident alerts once

**`POST /api/v1/logs/ingest`** with `step6_latency_spike.json`, then with `step7_new_signature.json`.

**`GET /api/v1/webhooks/deliveries`**. Expected: `"total": 3`, all `"event": "incident.created"` and `"success": true`, for incidents 3, 2 and 1.

---

## Step 6: test alert, and failures with retries

1. **`POST /api/v1/webhooks/test`**: Swagger pre-fills the body with `{}`, so execute it as is. That sends to the configured target.
   Expected: `"event": "test", "success": true, "status_code": 200, "attempts": 1`.
   A malformed URL such as `{"url": "https://"}` is rejected up front with **422**, and nothing is sent.
2. Simulate a receiver that is down. Same endpoint, with body:
   ```json
   {"url": "http://localhost:8001/api/v1/webhooks/mock-receiver?status=503"}
   ```
   Expected after about 1.5 seconds: `"success": false, "status_code": 503, "attempts": 3`, and `error` starting with `HTTP 503`. It retried 3 times, waiting 0.5 s and then 1 s.
3. Simulate an unreachable host:
   ```json
   {"url": "http://127.0.0.1:9/hook"}
   ```
   Expected: `"success": false, "attempts": 3, "error": "ConnectError: [Errno 61] Connection refused"`.
4. A receiver that answers **404**, a permanent error, isn't retried. Body:
   ```json
   {"url": "http://localhost:8001/api/v1/no-such-hook"}
   ```
   Expected: `"success": false, "status_code": 404, "attempts": 1`. Only network errors, 5xx, 408 and 429 are retried.
5. **`GET /api/v1/webhooks/deliveries`** with `success = false`. Expected: `"total": 3`, the three failed sends.

---

## Step 7: optional extras

- **`GET /api/v1/webhooks/deliveries`** with `incident_id = 1` shows the alert history for one incident.
- **`POST /api/v1/webhooks/mock-receiver`** with body `{"event": "forged"}` stores a receipt with `"signature_valid": false`, because there's no valid signature.
- **`DELETE /api/v1/webhooks/mock-receiver`** empties the mock inbox.
- The server terminal shows lines such as `INFO:     [app.services.notifier] webhook incident.created #1 -> ok after 1 attempt(s)`.

---

## Finished: clean up

Stop the demo server with **Ctrl+C**, then:

```bash
rm -f data/demo.db data/demo.db-shm data/demo.db-wal
```

---

### Sending real alerts later

Point the webhook at a real endpoint with one setting, for example a Slack incoming webhook. Slack displays the payload's `text` field:

```bash
WATCHDOG_WEBHOOK_URL=https://hooks.slack.com/services/XXX/YYY/ZZZ ./run.sh
```

Other settings: `WATCHDOG_WEBHOOK_ENABLED=false` turns alerts off, and `WATCHDOG_WEBHOOK_MAX_ATTEMPTS`, `WATCHDOG_WEBHOOK_BACKOFF_SECONDS` and `WATCHDOG_WEBHOOK_TIMEOUT_SECONDS` control retries and timeouts.
