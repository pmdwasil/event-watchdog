"""Webhook alerts for incidents.

When to send:
* ``incident.created``: a new incident (the cooldown has already merged ongoing spikes
  into existing incidents, so one incident = one alert).
* ``incident.escalated``: an open incident went from warning to critical. This is sent
  even inside the cooldown, because it is new information for the on-call.
* ``updated`` events (the same incident seen again) send nothing.

Each send is retried up to ``webhook_max_attempts`` times on a network error, a 5xx, a 408
or a 429, waiting ``backoff * 2**(n-1)`` seconds between tries. Permanent failures (other
4xx answers, a malformed URL) stop at once. Every send is recorded in
``webhook_deliveries``; a success sets ``incidents.notified_at``.

Sending runs in a FastAPI background task, after the ingest response has gone out, and
opens its own database session.
"""

import hashlib
import hmac
import json
import logging
import time

import httpx

from app.config import get_settings
from app.database import SessionLocal
from app.models import Incident, WebhookDelivery
from app import security
from app.services import ai_summary
from app.timeutil import as_aware_utc, utcnow

log = logging.getLogger(__name__)

MOCK_RECEIVER_PATH = "/api/v1/webhooks/mock-receiver"
NOTIFY_ACTIONS = {"created": "incident.created", "escalated": "incident.escalated"}
SIGNATURE_HEADER = "X-Watchdog-Signature"
# 4xx answers mean "your request is wrong" and won't change on retry, except these two.
RETRYABLE_4XX = {408, 429}
# Errors that are about the request itself (bad URL, unsupported scheme), not the network.
PERMANENT_ERRORS = (httpx.UnsupportedProtocol, httpx.InvalidURL)


def http_client() -> httpx.Client:
    """Factory for the outgoing HTTP client (tests replace this)."""
    return httpx.Client(timeout=get_settings().webhook_timeout_seconds, follow_redirects=False)


def resolve_target(base_url: str) -> str:
    """The configured webhook URL, or this server's own mock receiver at ``base_url``."""
    configured = get_settings().webhook_url
    return configured if configured else base_url.rstrip("/") + MOCK_RECEIVER_PATH


def local_base_url(request) -> str:
    """This server's own address as seen from inside (the socket uvicorn listens on).

    Behind a TLS proxy (``--proxy-headers``), ``request.base_url`` is the public https URL:
    right for links in alerts, but the server often can't reach itself that way (no hairpin
    route out of a container). Alerts to the built-in mock receiver use this address instead.
    """
    server = request.scope.get("server")
    if not server or server[1] is None:
        return str(request.base_url)
    host, port = server
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}/" if port == 80 else f"http://{host}:{port}/"


def sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _iso(dt):
    d = as_aware_utc(dt)
    return d.isoformat().replace("+00:00", "Z") if d else None


def build_payload(inc: Incident, event: str, base_url: str) -> dict:
    sev_icon = {"critical": "\U0001f534", "warning": "\U0001f7e0"}.get(inc.severity, "")
    text = f"{sev_icon} [{inc.severity.upper()}] {inc.summary}"
    if (inc.ai_summary or {}).get("status") == "ok":
        text += f"\nProbable cause ({inc.ai_summary['confidence']} confidence): {inc.ai_summary['probable_cause']}"
    return {
        "event": event,
        # "text" makes the payload readable as-is by Slack-style incoming webhooks.
        "text": text,
        "incident": {
            "id": inc.id,
            "service": inc.service,
            "kind": inc.kind,
            "severity": inc.severity,
            "status": inc.status,
            "metric": inc.metric,
            "value": inc.value,
            "baseline": inc.baseline,
            "score": inc.score,
            "summary": inc.summary,
            "started_at": _iso(inc.started_at),
            "last_seen_at": _iso(inc.last_seen_at),
            "occurrences": inc.occurrences,
            "top_signatures": (inc.details or {}).get("top_signatures", []),
            "template": (inc.details or {}).get("template"),
            "drivers": (inc.details or {}).get("drivers", []),
            "ai_summary": inc.ai_summary if (inc.ai_summary or {}).get("status") == "ok" else None,
        },
        "links": {
            "incident": f"{base_url.rstrip('/')}/api/v1/anomalies/{inc.id}",
            "dashboard": f"{base_url.rstrip('/')}/#incident-{inc.id}",
        },
        "sent_at": _iso(utcnow()),
    }


def send(db, delivery: WebhookDelivery) -> WebhookDelivery:
    """POST ``delivery.payload`` with retries; records the outcome on the row and commits."""
    settings = get_settings()
    body = json.dumps(delivery.payload, separators=(",", ":"), ensure_ascii=False).encode()
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "event-watchdog/" + settings.version,
        "X-Watchdog-Event": delivery.event,
        "X-Watchdog-Delivery": str(delivery.id),
    }
    if settings.webhook_secret:
        headers[SIGNATURE_HEADER] = sign(body, settings.webhook_secret)
    # With auth on, this server's own mock receiver needs the key like any write endpoint.
    # Only then: a configured external URL (Slack, PagerDuty...) must never see it.
    if not settings.webhook_url and (key := security.configured_key()):
        headers[security.API_KEY_HEADER] = key

    started = time.perf_counter()
    with http_client() as client:
        for attempt in range(1, settings.webhook_max_attempts + 1):
            delivery.attempts = attempt
            try:
                resp = client.post(delivery.target_url, content=body, headers=headers)
                delivery.status_code = resp.status_code
                if 200 <= resp.status_code < 300:
                    delivery.success, delivery.error = True, None
                    break
                delivery.error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                if 400 <= resp.status_code < 500 and resp.status_code not in RETRYABLE_4XX:
                    break  # permanent: retrying won't help
            except PERMANENT_ERRORS as exc:
                delivery.status_code = None
                delivery.error = f"{exc.__class__.__name__}: {exc}"[:500]
                break
            except httpx.HTTPError as exc:
                delivery.status_code = None
                delivery.error = f"{exc.__class__.__name__}: {exc}"[:500]
            if attempt < settings.webhook_max_attempts and settings.webhook_backoff_seconds:
                time.sleep(settings.webhook_backoff_seconds * 2 ** (attempt - 1))

    delivery.duration_ms = round((time.perf_counter() - started) * 1000, 1)
    delivery.completed_at = utcnow()
    db.commit()
    level = logging.INFO if delivery.success else logging.WARNING
    log.log(level, "webhook %s #%s -> %s after %d attempt(s)", delivery.event, delivery.id,
            "ok" if delivery.success else delivery.error, delivery.attempts)
    return delivery


def notify_incident(incident_id: int, event: str, base_url: str, local_base: str | None = None) -> int | None:
    """Send one incident alert. Returns the delivery id (None if alerts are off or the incident is gone)."""
    settings = get_settings()
    if not settings.webhook_enabled:
        return None
    with SessionLocal() as db:
        inc = db.get(Incident, incident_id)
        if inc is None:
            return None
        delivery = WebhookDelivery(
            incident_id=inc.id,
            event=event,
            target_url=resolve_target(local_base or base_url),
            payload=build_payload(inc, event, base_url),
        )
        db.add(delivery)
        db.commit()
        send(db, delivery)
        if delivery.success:
            inc.notified_at = utcnow()
            db.commit()
        return delivery.id


def summarize_incident(incident_id: int) -> None:
    """Write the optional AI summary for a new incident (its own session; never raises)."""
    with SessionLocal() as db:
        inc = db.get(Incident, incident_id)
        if inc is not None and inc.ai_summary is None:
            ai_summary.summarize(db, inc)


def notify_events(events, base_url: str, local_base: str | None = None) -> list[int]:
    """Background-task entry point, in order per event: for a new incident, write the AI
    summary first (when enabled) so the alert can carry it; then alert on created/escalated."""
    ids = []
    for e in events:
        event = NOTIFY_ACTIONS.get(e.action)
        if not event:
            continue
        try:
            if e.action == "created" and ai_summary.is_enabled():
                summarize_incident(e.incident_id)
            if (d := notify_incident(e.incident_id, event, base_url, local_base)) is not None:
                ids.append(d)
        except Exception:  # pragma: no cover - never let one alert break the rest
            log.exception("webhook for incident %s failed", e.incident_id)
    return ids


def wants_notification(events) -> bool:
    settings = get_settings()
    return (settings.webhook_enabled and any(e.action in NOTIFY_ACTIONS for e in events)) or (
        settings.ai_summary_enabled and any(e.action == "created" for e in events)
    )
