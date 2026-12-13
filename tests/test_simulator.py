"""scripts/simulate_traffic.py: traffic shape, argument checks, and an end-to-end run
against the app with a fake clock (no sleeping)."""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import simulate_traffic as sim  # noqa: E402

T0 = datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self, t: datetime):
        self.t = t

    def __call__(self) -> datetime:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += timedelta(seconds=seconds)


def test_window_rate_and_shape_are_exact_over_time():
    traffic = sim.Traffic(list(sim.PROFILES), rate=5, seed=1)
    lines = []
    for i in range(30):  # 30 windows of 2s = 60s
        lines += traffic.window(T0 + timedelta(seconds=2 * i), T0 + timedelta(seconds=2 * (i + 1)))
    assert 299 <= len(lines) <= 300  # fractional lines carry over between windows
    assert {l["service"] for l in lines} == set(sim.PROFILES)
    assert all(T0.strftime("%Y-%m-%dT%H:%M") <= l["timestamp"] < "2026-12-13T10:01" for l in lines)
    errors = sum(l["level"] == "ERROR" for l in lines)
    assert errors < 20  # 1-2% normally


def test_spike_window_raises_errors_latency_and_adds_new_signature():
    traffic = sim.Traffic(["payments"], rate=2, seed=3)
    normal = traffic.window(T0, T0 + timedelta(minutes=5))
    spiked = traffic.window(T0, T0 + timedelta(minutes=5), spike_service="payments", new_error=True)
    err = lambda ls: sum(l["level"] == "ERROR" for l in ls) / len(ls)
    lat = lambda ls: sum(l["response_time_ms"] for l in ls) / len(ls)
    assert err(spiked) > 5 * err(normal)
    assert lat(spiked) > 2.5 * lat(normal)
    assert sum("certificate expired" in l["message"] for l in spiked) == 3


@pytest.mark.parametrize(
    "argv, msg",
    [
        (["--spike-at", "700"], "--spike-at must fall inside"),
        (["--services", "auth,nope"], "unknown service"),
        (["--services", "auth", "--spike-service", "payments"], "is not in --services"),
        (["--rate", "0"], "must be positive"),
    ],
)
def test_bad_arguments_are_rejected(argv, msg, capsys):
    with pytest.raises(SystemExit) as exc:
        sim.parse_args(argv)
    assert exc.value.code == 2
    assert msg in capsys.readouterr().err


def test_unreachable_server_gives_a_clear_error(capsys):
    code = sim.main(["--url", "http://127.0.0.1:9", "--duration", "0", "--backfill", "1"])
    assert code == 2
    assert "Is the server running?" in capsys.readouterr().err


def test_end_to_end_spike_raises_all_three_incidents_and_nothing_else(client, capsys):
    clock = FakeClock(T0)
    code = sim.main(
        ["--backfill", "60", "--duration", "300", "--spike-at", "60", "--spike-length", "120", "--seed", "7"],
        client=client, clock=clock, sleep=clock.sleep,
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "[SPIKE]" in out and "Done:" in out

    incidents = client.get("/api/v1/anomalies").json()["items"]
    kinds = {(i["service"], i["kind"]) for i in incidents}
    assert kinds == {("payments", "error_rate_spike"), ("payments", "latency_spike"), ("payments", "new_signature")}
    # The spike is one incident per kind (cooldown merges the minutes), and each sent an alert.
    assert len(incidents) == 3
    assert all(i["notified_at"] for i in incidents)

    summary = client.get("/api/v1/health/summary", params={"minutes": 10, "until": clock().isoformat()}).json()
    status = {s["service"]: s["status"] for s in summary["services"]}
    assert status["payments"] == "critical"
    assert all(v == "healthy" for k, v in status.items() if k != "payments")
