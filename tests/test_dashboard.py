"""Dashboard page and the summary endpoint it reads."""

import random

from tests.traffic import minute_of_traffic, normal_traffic, post, ts

UNTIL = "2026-12-13T11:05:00Z"  # tests.traffic starts at 10:00


def _summary(client, **params):
    resp = client.get("/api/v1/health/summary", params={"minutes": 60, "until": UNTIL, **params})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_dashboard_page_and_assets_are_served(client):
    page = client.get("/")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert "Event Watchdog" in page.text and "/static/dashboard.js" in page.text
    for asset, ctype in (("/static/dashboard.js", "javascript"), ("/static/styles.css", "text/css")):
        r = client.get(asset)
        assert r.status_code == 200 and ctype in r.headers["content-type"]


def test_dashboard_never_uses_innerhtml_for_data(client):
    """Service names and log messages are untrusted; the page must insert them as text."""
    js = client.get("/static/dashboard.js").text
    assert "innerHTML" not in js and "insertAdjacentHTML" not in js


def test_summary_empty_database(client):
    s = _summary(client)
    assert s["services"] == []
    assert s["totals"] == {"logs": 0, "errors": 0, "error_rate": 0.0, "avg_latency_ms": None, "p95_latency_ms": None}
    assert s["latest_log_at"] is None
    assert s["webhooks"] == {"sent": 0, "failed": 0}


def test_summary_statuses_and_totals(client):
    rng = random.Random(5)
    post(client, normal_traffic(rng, ["payments", "auth"], range(60)))
    post(client, minute_of_traffic(rng, "payments", 60, error_multiplier=15))  # critical incident
    s = _summary(client)

    by = {x["service"]: x for x in s["services"]}
    assert by["payments"]["status"] == "critical" and by["payments"]["open_critical"] == 1
    assert by["auth"]["status"] == "healthy"
    assert [x["service"] for x in s["services"]] == ["payments", "auth"]  # worst first

    assert s["totals"]["logs"] == by["payments"]["logs"] + by["auth"]["logs"]
    assert 0 < s["totals"]["error_rate"] < 0.1
    assert s["totals"]["p95_latency_ms"] >= s["totals"]["avg_latency_ms"]
    assert s["incidents"] == {"open_critical": 1, "open_warning": 0}
    assert s["webhooks"]["sent"] == 1
    assert s["status_counts"]["critical"] == 1 and s["status_counts"]["healthy"] == 1
    assert s["latest_log_at"].startswith("2026-12-13T11:00:5")
    assert s["thresholds"]["error_rate_threshold"] == 0.25

    # Resolving the incident clears the critical status.
    inc = client.get("/api/v1/anomalies").json()["items"][0]
    client.patch(f"/api/v1/anomalies/{inc['id']}", json={"status": "resolved"})
    by = {x["service"]: x for x in _summary(client)["services"]}
    assert by["payments"]["status"] in ("healthy", "degraded")
    assert by["payments"]["open_critical"] == 0


def test_summary_degraded_and_idle(client):
    # 2 errors in 20 lines = 10%: no incident (too few errors), but above the 5% degraded line.
    entries = [{"timestamp": ts(30, i), "service": "cart", "level": "ERROR" if i < 2 else "INFO", "message": "x"} for i in range(20)]
    entries += [{"timestamp": "2026-12-13T08:00:00Z", "service": "old", "level": "INFO", "message": "long ago"}]
    post(client, entries)
    by = {x["service"]: x for x in _summary(client)["services"]}
    assert by["cart"]["status"] == "degraded" and by["cart"]["error_rate"] == 0.1
    assert by["old"]["status"] == "idle" and by["old"]["logs"] == 0


def test_summary_service_filter_and_validation(client):
    post(client, normal_traffic(random.Random(1), ["payments", "auth"], range(10)))
    s = _summary(client, service="AUTH")
    assert [x["service"] for x in s["services"]] == ["auth"]
    assert s["totals"]["logs"] == s["services"][0]["logs"]
    assert client.get("/api/v1/health/summary", params={"minutes": 0}).status_code == 422


def test_static_files_are_revalidated_not_cached_stale(client):
    r = client.get("/static/dashboard.js")
    assert r.headers["cache-control"] == "no-cache"
    assert r.headers.get("etag")
    again = client.get("/static/dashboard.js", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304
