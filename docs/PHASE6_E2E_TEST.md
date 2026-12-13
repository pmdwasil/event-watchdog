# Phase 6: end-to-end check with the simulator

This takes about 5 minutes. It runs the whole system the way a user would: the server, then live traffic with an incident, watched on the dashboard. Every expected result was checked against a real run.

## Step 0: a clean demo server

Make sure nothing is listening on 8001 (this should print nothing):

```bash
lsof -ti tcp:8001 -sTCP:LISTEN
```

```bash
rm -f data/demo.db data/demo.db-shm data/demo.db-wal
```

```bash
PORT=8001 WATCHDOG_DATABASE_URL=sqlite:///./data/demo.db ./run.sh
```

`run.sh` prints `Event Watchdog: dashboard http://127.0.0.1:8001/ …`. If the port were busy, it would stop and name the PID instead.

Open **http://127.0.0.1:8001/**. It should be empty ("No logs yet…").

## Step 1: start the simulator

In a **second** terminal tab, in the project folder:

```bash
.venv/bin/python scripts/simulate_traffic.py --url http://127.0.0.1:8001 --backfill 60 --duration 300 --spike-at 60
```

1. It prints `Backfilling 60 minutes of history …`, then `sent 18,0xx lines`.
2. It sends a batch every 2 seconds: `+   2s  sent   10 lines`.
3. From **+60s**, batches are marked `[SPIKE]` for 120 seconds.

## Step 2: what you should see

**In the simulator output**, within about 20 seconds of the spike:

```
  !  incident #1 created: payments: avg latency …ms vs baseline ~120ms (z=…)
  !  incident #2 created: payments: new error signature 'Payment provider certificate expired for merchant <NUM>' (3x in first minute)
  !! incident #3 created: payments: error rate …% (…) vs baseline ~2%, z=…
  !! incident #1 escalated: payments: avg latency ~450ms vs baseline ~120ms (z=…)
```

The incident numbers, order and exact values vary slightly between runs, because the traffic is random. The set is always the same: **latency spike, new signature and error-rate spike, all on payments.**

**On the dashboard** (it refreshes by itself):

| Area | Expected |
|---|---|
| Service health | **payments ✕ Critical**; auth, inventory, orders and search **✓ Healthy** |
| Open incidents | **3**: 2 critical, 1 warning |
| Webhook alerts | **4 or 5** sent, none failed: 3 created plus 1–2 escalations (an incident can open as a warning and escalate to critical) |
| Error-rate chart | The payments line jumps at the end, with a red ring. The axis reads 0 / 10 / 20% (round steps). |
| Latency chart | The payments line jumps to about 450ms, with a red ring |
| Top error signatures | includes `Payment provider certificate expired for merchant <NUM>` |

**No incidents on the other four services** is the important part: it shows normal noise doesn't page anyone.

## Step 3: options worth trying (optional)

- `--spike-service orders` makes a different service misbehave.
- `--seed 42` makes the traffic repeatable.
- `--duration 0 --backfill 120` sends history only, to fill the dashboard.
- Starting the simulator with the server stopped prints `error: can't reach the watchdog at … Is the server running?` and exits with code 2.

When you're done: **Ctrl+C** the simulator (if it's still running) and the server, then delete `data/demo.db*` as in Step 0.
