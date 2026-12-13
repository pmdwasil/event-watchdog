"""Generate the Phase 3 Swagger demo files (deterministic, safe to re-run).

    .venv/bin/python scripts/make_swagger_demo.py

Writes scripts/swagger_demo/baseline.log: 40 minutes (2026-12-12 09:00-09:39 UTC) of normal
traffic for two demo services, "orders" and "inventory", 20 lines per minute each:

* orders:    ~100 ms latency, one "Timeout ... calling stock" error every 3rd minute
* inventory: ~80 ms latency,  one "Stock sync failed ..." error every 5th minute

Upload it first so every baseline is ready; then the spike payloads in
docs/PHASE3_SWAGGER_TEST.md trigger incidents.
"""

import random
from datetime import datetime, timedelta
from pathlib import Path

START = datetime(2026, 12, 12, 9, 0)
MINUTES = 40
OUT = Path(__file__).parent / "swagger_demo" / "baseline.log"

SERVICES = {
    # name: (latency mean, latency std, error every N minutes, error template)
    "orders": (100, 15, 3, "Timeout after {n}ms calling stock"),
    "inventory": (80, 12, 5, "Stock sync failed for SKU {n}"),
}
PATHS = ["GET /api/orders/{n} 200", "POST /api/orders 201", "GET /api/stock/{n} 200", "PUT /api/cart/{n} 200"]


def main() -> None:
    rng = random.Random(2026)
    lines = []
    for m in range(MINUTES):
        minute = START + timedelta(minutes=m)
        for svc, (mean, std, every, template) in SERVICES.items():
            for i in range(20):
                ts = (minute + timedelta(seconds=i * 3)).strftime("%Y-%m-%dT%H:%M:%SZ")
                latency = max(5, round(rng.gauss(mean, std)))
                if i == 10 and m % every == 0:
                    level, msg = "ERROR", template.format(n=rng.randint(1000, 9999))
                elif i == 15 and m % 7 == 0:
                    level, msg = "WARN", "Retrying request to cache"
                else:
                    level, msg = "INFO", rng.choice(PATHS).format(n=rng.randint(1, 500))
                lines.append(f"{ts} {level} [{svc}] {msg} latency={latency}ms")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(lines) + "\n")
    print(f"wrote {len(lines)} lines to {OUT}")


if __name__ == "__main__":
    main()
