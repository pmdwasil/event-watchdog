#!/usr/bin/env python3
"""Send realistic synthetic logs to a running Event Watchdog, with an optional incident.

Examples (run from the project folder, with the server running):

    # 60 minutes of history, then 10 minutes live with a spike on payments after 2 minutes
    .venv/bin/python scripts/simulate_traffic.py --backfill 60 --duration 600 --spike-at 120

    # history only (no live traffic), e.g. to fill the dashboard
    .venv/bin/python scripts/simulate_traffic.py --backfill 120 --duration 0

    # a different server or service
    .venv/bin/python scripts/simulate_traffic.py --url http://127.0.0.1:8001 --spike-service orders

The spike lasts --spike-length seconds. During it, the spike service sends about 15 times its
usual errors and 4 times its usual latency, plus one error message it has never logged before.
That triggers all three detectors: error-rate spike, latency spike and new error signature.
The new-signature detector needs 30 minutes of history first, so use --backfill 30 or more.

If the server has WATCHDOG_API_KEY set, the simulator sends it as X-API-Key: it reads
WATCHDOG_API_KEY from the environment, or takes --api-key.
"""

from __future__ import annotations

import argparse
import os
import random
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

INGEST = "/api/v1/logs/ingest"
MAX_BATCH = 4000  # below the server's default batch limit of 5000


@dataclass(frozen=True)
class Profile:
    weight: float      # share of total traffic
    error_rate: float  # normal share of ERROR lines
    latency_ms: float  # normal mean response time
    latency_sd: float
    endpoints: tuple[str, ...]
    errors: tuple[str, ...]  # recurring error templates; {n} varies, the template doesn't


PROFILES: dict[str, Profile] = {
    "payments": Profile(0.20, 0.02, 120, 25, ("POST /v1/charges", "GET /v1/charges/{n}", "POST /v1/refunds"),
                        ("Card declined by issuer for charge {n}", "Timeout after {n}ms calling bank gateway")),
    "auth": Profile(0.25, 0.01, 45, 10, ("POST /v1/login", "POST /v1/token/refresh", "GET /v1/me"),
                    ("Invalid refresh token for session {n}", "Rate limit exceeded for client {n}")),
    "search": Profile(0.25, 0.02, 220, 50, ("GET /v1/search?q=item{n}", "GET /v1/suggest?q=it{n}"),
                      ("Search shard {n} timed out", "Query parser failed at position {n}")),
    "orders": Profile(0.20, 0.015, 100, 20, ("POST /v1/orders", "GET /v1/orders/{n}", "PATCH /v1/orders/{n}"),
                      ("Timeout after {n}ms calling stock", "Order {n} not found")),
    "inventory": Profile(0.10, 0.01, 80, 15, ("GET /v1/stock/{n}", "PUT /v1/stock/{n}"),
                         ("Stock sync failed for SKU {n}", "Warehouse {n} unreachable")),
}

NEW_ERROR = "Payment provider certificate expired for merchant {n}"  # never logged in normal traffic
SPIKE_ERROR_X = 15.0
SPIKE_LATENCY_X = 4.0
# A "brownout": every signal moves a little, none enough to trip its own rule
# (latency rule needs 1.5x, error rule needs 2x; volume and warnings have no rule).
DEGRADE_LATENCY_X = 1.3
DEGRADE_ERROR_X = 1.5
DEGRADE_VOLUME_X = 0.5
DEGRADE_WARN_RATE = 0.12  # normally 3% of non-error lines


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def make_line(rng: random.Random, service: str, t: datetime, *, spike: bool = False,
              degrade: bool = False) -> dict:
    """One log entry for `service` at time `t`; during a spike, errors and latency rise sharply;
    during a degradation (brownout) they rise a little and more requests get WARN (429)."""
    p = PROFILES[service]
    err_x = SPIKE_ERROR_X if spike else DEGRADE_ERROR_X if degrade else 1.0
    lat_x = SPIKE_LATENCY_X if spike else DEGRADE_LATENCY_X if degrade else 1.0
    err_p = min(0.9, p.error_rate * err_x)
    latency = max(1.0, rng.gauss(p.latency_ms, p.latency_sd)) * lat_x
    if rng.random() < err_p:
        level, msg = "ERROR", rng.choice(p.errors).format(n=rng.randint(100, 9999))
    else:
        level = "WARN" if rng.random() < (DEGRADE_WARN_RATE if degrade else 0.03) else "INFO"
        status = 200 if level == "INFO" else 429
        msg = f"{rng.choice(p.endpoints).format(n=rng.randint(1, 5000))} {status}"
    return {"timestamp": _iso(t), "service": service, "level": level, "message": msg,
            "response_time_ms": round(latency, 1)}


class Traffic:
    """Generates lines for any time window at a fixed total rate (lines per second)."""

    def __init__(self, services: list[str], rate: float, seed: int | None = None):
        self.services = services
        self.rng = random.Random(seed)
        total = sum(PROFILES[s].weight for s in services)
        self.per_sec = {s: rate * PROFILES[s].weight / total for s in services}
        self._carry = dict.fromkeys(services, 0.0)  # fractional lines carried between windows

    def window(self, start: datetime, end: datetime, *, spike_service: str | None = None,
               new_error: bool = False, degrade_service: str | None = None) -> list[dict]:
        """Lines for [start, end). With spike_service, that service spikes for the whole window;
        with new_error, it also logs NEW_ERROR (a few times, so it's seen within one minute).
        With degrade_service, that service browns out (see DEGRADE_*) for the whole window."""
        seconds = (end - start).total_seconds()
        out: list[dict] = []
        for s in self.services:
            degrade = s == degrade_service
            want = self.per_sec[s] * seconds * (DEGRADE_VOLUME_X if degrade else 1.0) + self._carry[s]
            n = int(want)
            self._carry[s] = want - n
            for _ in range(n):
                t = start + timedelta(seconds=self.rng.uniform(0, seconds))
                out.append(make_line(self.rng, s, t, spike=(s == spike_service), degrade=degrade))
        if spike_service and new_error:
            for i in range(3):
                t = start + timedelta(seconds=min(seconds - 0.001, 1 + i))
                out.append({"timestamp": _iso(t), "service": spike_service, "level": "ERROR",
                            "message": NEW_ERROR.format(n=self.rng.randint(1000, 9999)),
                            "response_time_ms": PROFILES[spike_service].latency_ms})
        out.sort(key=lambda e: e["timestamp"])
        return out


    def every_error_once(self, start: datetime) -> list[dict]:
        """One line per normal error template per service. Sent with the backfill, so a rare
        but normal error isn't reported as a "new signature" the first time it shows up live."""
        out = []
        for s in self.services:
            for i, tpl in enumerate(PROFILES[s].errors):
                out.append({"timestamp": _iso(start + timedelta(seconds=i)), "service": s, "level": "ERROR",
                            "message": tpl.format(n=self.rng.randint(100, 9999)),
                            "response_time_ms": PROFILES[s].latency_ms})
        return out


def send(client: httpx.Client, entries: list[dict]) -> tuple[int, list[dict]]:
    """POST entries in batches; returns (stored, anomaly events)."""
    stored, events = 0, []
    for i in range(0, len(entries), MAX_BATCH):
        resp = client.post(INGEST, json={"entries": entries[i:i + MAX_BATCH]})
        if resp.status_code == 401:
            raise RuntimeError("the server requires an API key (HTTP 401). Set WATCHDOG_API_KEY in this "
                               "shell to the server's key, or pass --api-key.")
        if resp.status_code != 200:
            raise RuntimeError(f"ingest failed with HTTP {resp.status_code}: {resp.text[:300]}")
        body = resp.json()
        stored += body["stored"]
        events += body.get("anomalies", [])
    return stored, events


def report(events: list[dict], out=sys.stdout) -> None:
    for ev in events:
        if ev["action"] == "updated":
            continue  # a merge into an open incident; only new and escalated incidents are news
        mark = "!!" if ev["severity"] == "critical" else "! "
        print(f"  {mark} incident #{ev['incident_id']} {ev['action']}: {ev['summary']}", file=out)


def backfill(client: httpx.Client, traffic: Traffic, minutes: int, now: datetime) -> int:
    """Send `minutes` of normal history ending at the start of the current minute."""
    end = now.replace(second=0, microsecond=0)
    total = 0
    for m in range(minutes, 0, -10):  # 10 minutes per request group keeps memory and batches small
        start = end - timedelta(minutes=m)
        stop = min(end, start + timedelta(minutes=10))
        entries = traffic.window(start, stop)
        if m == minutes:
            entries = traffic.every_error_once(start) + entries
        stored, events = send(client, entries)
        total += stored
        report(events)
    return total


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("\n\n", 1)[1])
    ap.add_argument("--url", default="http://127.0.0.1:8000", help="watchdog base URL (default: %(default)s)")
    ap.add_argument("--rate", type=float, default=5.0, help="total log lines per second, all services (default: %(default)s)")
    ap.add_argument("--duration", type=int, default=600, help="seconds of live traffic; 0 = backfill only (default: %(default)s)")
    ap.add_argument("--interval", type=float, default=2.0, help="seconds between live batches (default: %(default)s)")
    ap.add_argument("--backfill", type=int, default=0, metavar="MINUTES", help="minutes of history to send first (default: %(default)s)")
    ap.add_argument("--services", default=",".join(PROFILES), help="comma-separated services (default: %(default)s)")
    ap.add_argument("--spike-at", type=int, default=None, metavar="SECONDS", help="start a spike this many seconds into the live run")
    ap.add_argument("--spike-service", default="payments", help="service that spikes (default: %(default)s)")
    ap.add_argument("--spike-length", type=int, default=120, metavar="SECONDS", help="how long the spike lasts (default: %(default)s)")
    ap.add_argument("--degrade-at", type=int, default=None, metavar="SECONDS",
                    help="start a brownout this many seconds into the live run: latency x1.3, errors x1.5, "
                         "volume x0.5, warnings 3%%->12%%. No single rule fires; the ML detector should")
    ap.add_argument("--degrade-service", default="search", help="service that browns out (default: %(default)s)")
    ap.add_argument("--degrade-length", type=int, default=600, metavar="SECONDS",
                    help="how long the brownout lasts (default: %(default)s)")
    ap.add_argument("--api-key", default=os.environ.get("WATCHDOG_API_KEY") or None,
                    help="sent as X-API-Key, for a server with WATCHDOG_API_KEY set "
                         "(default: $WATCHDOG_API_KEY if set, else none)")
    ap.add_argument("--seed", type=int, default=None, help="random seed, for repeatable traffic")
    args = ap.parse_args(argv)

    args.services = [s.strip().lower() for s in args.services.split(",") if s.strip()]
    unknown = [s for s in args.services if s not in PROFILES]
    if unknown or not args.services:
        ap.error(f"unknown service(s) {unknown}; choose from {', '.join(PROFILES)}")
    if args.spike_service not in args.services:
        ap.error(f"--spike-service {args.spike_service!r} is not in --services")
    if args.degrade_service not in args.services:
        ap.error(f"--degrade-service {args.degrade_service!r} is not in --services")
    if (args.rate <= 0 or args.interval <= 0 or args.duration < 0 or args.backfill < 0 or args.spike_length <= 0
            or args.degrade_length <= 0):
        ap.error("--rate and --interval must be positive; --duration, --backfill and the lengths can't be negative")
    if args.degrade_at is not None and not 0 <= args.degrade_at < args.duration:
        ap.error("--degrade-at must fall inside the live run (0 <= degrade-at < duration)")
    if args.spike_at is not None and not 0 <= args.spike_at < args.duration:
        ap.error("--spike-at must fall inside the live run (0 <= spike-at < duration)")
    return args


def main(argv: list[str] | None = None, *, client: httpx.Client | None = None,
         clock=lambda: datetime.now(timezone.utc), sleep=time.sleep) -> int:
    args = parse_args(argv)
    traffic = Traffic(args.services, args.rate, args.seed)
    own_client = client is None
    client = client or httpx.Client(base_url=args.url, timeout=30)
    if args.api_key:
        client.headers["X-API-Key"] = args.api_key

    spike_rate = traffic.per_sec[args.spike_service] * 60
    if args.spike_at is not None and spike_rate < 15:
        print(f"note: {args.spike_service} gets only {spike_rate:.0f} lines/min at --rate {args.rate}; "
              "the spike may be too small to detect (raise --rate)")
    if args.spike_at is not None and args.backfill < 30:
        print("note: the new-signature detector needs 30 minutes of history; use --backfill 30 or more to see it")

    stats = {"sent": 0, "incidents": 0}
    try:
        if args.backfill:
            print(f"Backfilling {args.backfill} minutes of history to {args.url} ...")
            stats["sent"] += backfill(client, traffic, args.backfill, clock())
            print(f"  sent {stats['sent']:,} lines")

        if args.duration:
            spike_txt = (f", {args.spike_service} spikes at +{args.spike_at}s for {args.spike_length}s"
                         if args.spike_at is not None else "")
            if args.degrade_at is not None:
                spike_txt += f", {args.degrade_service} browns out at +{args.degrade_at}s for {args.degrade_length}s"
            print(f"Sending live traffic for {args.duration}s at {args.rate:g} lines/s{spike_txt}. Ctrl+C to stop.")
            started = last = clock()
            new_error_sent = False
            while (elapsed := (clock() - started).total_seconds()) < args.duration:
                sleep(args.interval)
                now = clock()
                lo = (last - started).total_seconds()
                hi = (now - started).total_seconds()
                spiking = args.spike_at is not None and lo < args.spike_at + args.spike_length and hi > args.spike_at
                new_error = spiking and not new_error_sent
                degrading = (args.degrade_at is not None and lo < args.degrade_at + args.degrade_length
                             and hi > args.degrade_at)
                entries = traffic.window(last, now, spike_service=args.spike_service if spiking else None,
                                         new_error=new_error,
                                         degrade_service=args.degrade_service if degrading else None)
                new_error_sent |= new_error
                last = now
                stored, events = send(client, entries)
                stats["sent"] += stored
                created = [e for e in events if e["action"] != "updated"]
                stats["incidents"] += len(created)
                tag = (" [SPIKE]" if spiking else "") + (" [BROWNOUT]" if degrading else "")
                print(f"+{int(hi):>4}s  sent {stored:>4} lines{tag}")
                report(events)
    except KeyboardInterrupt:
        print("\nStopped.")
    except httpx.TransportError as exc:
        print(f"error: can't reach the watchdog at {args.url} ({exc.__class__.__name__}). Is the server running?",
              file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if own_client:
            client.close()

    print(f"Done: {stats['sent']:,} lines sent. Open {args.url}/ for the dashboard.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
