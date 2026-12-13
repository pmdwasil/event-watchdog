# Deploying Event Watchdog

Event Watchdog ships as a generic container image (`Dockerfile`), so it runs on any Docker host, VM or container platform. `compose.yaml` is the deployment config for a single Docker host. **API key auth is on in that config:** it won't start without `WATCHDOG_API_KEY`.

## What's in the image

| | |
|---|---|
| Base | `python:3.13-slim`. Dependencies come from `requirements.txt` (pytest is skipped). |
| Contents | `app/` and `scripts/`. `.dockerignore` keeps out tests, docs, `.env`, `.venv`, `data/` and databases. |
| User | Unprivileged `watchdog` (uid 10001). |
| Data | SQLite at `/app/data/watchdog.db`. **Mount a volume on `/app/data`**, or the data goes when the container does. |
| Port | `$PORT`, default 8000. Many platforms set `PORT`, and it is honoured. |
| Health | A `HEALTHCHECK` calls `GET /health` every 30 seconds. |
| Proxy | Started with `--proxy-headers`, so behind a TLS proxy the links in alerts use the public `https://` URL. |
| Processes | One uvicorn process on purpose: SQLite has one writer, and the ML models are cached in memory. Scale up, not out. |

## 1. Create the API key

Save it in a Docker-only key file. The command doesn't print the key, and the file is readable only by you:

```bash
( umask 077; python3 -c 'import secrets; print("WATCHDOG_API_KEY=" + secrets.token_urlsafe(32))' > .env.docker )
cat .env.docker      # when you need the key (dashboard, simulator, curl)
```

`.env.docker` is git-ignored; never commit the key. Use this file rather than `.env`: the app also reads `.env`, so a key there would turn auth on for local `./run.sh` runs too. A one-off `export WATCHDOG_API_KEY=...` also works, but only in that one shell. On a container platform, put the key in its secret store instead.

## 2a. Run with Docker Compose (a VM or any Docker host)

No Docker on a Mac? Colima is a free command-line option:

```bash
brew install colima docker docker-compose
colima start
```


```bash
docker compose --env-file .env.docker up -d --build
docker compose ps                  # STATUS shows "healthy" after about 20 seconds
curl -s localhost:8000/health      # {"status":"ok", ..., "auth":"api_key"}
```

The port is published on `127.0.0.1` only. Put a TLS reverse proxy in front (Caddy, nginx, or a cloud load balancer). With Caddy, for example:

```
watchdog.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Settings you can add to `.env.docker`, all optional apart from the key:

| Variable | Default | |
|---|---|---|
| `WATCHDOG_API_KEY` | none, so Compose refuses to start | Required by `compose.yaml` |
| `HOST_PORT` | 8000 | Host port, published on 127.0.0.1 |
| `WATCHDOG_WEBHOOK_URL` | empty: the built-in mock receiver | Real alert destination (Slack, PagerDuty and so on) |
| `WATCHDOG_WEBHOOK_SECRET` | empty | Signs alerts with HMAC-SHA256 |
| `WATCHDOG_AI_SUMMARY_ENABLED` | `false` | AI incident summary, which needs `ANTHROPIC_API_KEY` and API credits |
| `ANTHROPIC_API_KEY` | empty | Only for the AI summary |

## 2b. Run with plain Docker or a container platform

```bash
docker build -t event-watchdog .
docker run -d --name watchdog -p 127.0.0.1:8000:8000 \
  -e WATCHDOG_API_KEY \
  -v watchdog-data:/app/data \
  event-watchdog
```

On a container platform (any service that runs a Dockerfile), point it at this repository's `Dockerfile` and set:

- **Secret or environment variable:** `WATCHDOG_API_KEY`, from the platform's secret store.
- **Persistent disk or volume** mounted at `/app/data`, with exactly **one instance** (SQLite).
- **Health check path:** `/health`.
- **Port:** the platform's `PORT` is used automatically; otherwise use 8000.

## 3. Check it

```bash
URL=https://watchdog.example.com
curl -s $URL/health                                                  # "auth": "api_key"
curl -s -o /dev/null -w '%{http_code}\n' -X POST $URL/api/v1/webhooks/test     # 401: key required
curl -s -X POST $URL/api/v1/webhooks/test -H "X-API-Key: $WATCHDOG_API_KEY" \
     -H 'Content-Type: application/json' -d '{}'                     # "success": true
WATCHDOG_API_KEY=$WATCHDOG_API_KEY python3 scripts/simulate_traffic.py --url $URL --backfill 60 --duration 0
```

Open `$URL/` for the dashboard. It's read-only until you make a change; at that point it asks for the key once per browser tab.

## Operations

- **Backups:** stop the container, or use `sqlite3 .backup`, and copy `watchdog.db` from the volume. WAL mode also uses `watchdog.db-wal` and `watchdog.db-shm`.
- **Upgrades:** `git pull && docker compose --env-file .env.docker up -d --build`. New database columns are added automatically at start.
- **Rotating the key:** change `WATCHDOG_API_KEY` and restart. Update the simulator, any log shippers, and the dashboard (it asks again on the next 401).
- **Logs:** `docker compose logs -f watchdog`. The key is never logged.

## Security notes

- Reads stay public: anyone who can reach the URL can see logs and incidents. Restrict access at the proxy or network if that matters.
- Always serve over HTTPS outside localhost: the key is sent in a header on every write.
- An external `WATCHDOG_WEBHOOK_URL` never receives the API key. Only the built-in mock receiver does, over the container's own loopback.
