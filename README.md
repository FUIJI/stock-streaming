# Stock Streaming Platform

Live US stock candles, with the news about them sorted by an LLM. A Kafka + Spark streaming
pipeline for development, plus a lite build of it (no Kafka or Spark) that runs in production
on a free 1 GB VM.

[![CI](https://github.com/FUIJI/stock-streaming/actions/workflows/ci.yml/badge.svg)](https://github.com/FUIJI/stock-streaming/actions/workflows/ci.yml)
[![Deploy](https://github.com/FUIJI/stock-streaming/actions/workflows/deploy.yml/badge.svg)](https://github.com/FUIJI/stock-streaming/actions/workflows/deploy.yml)

**Live:** [dashboard](https://stock-streaming.vercel.app) ·
[API docs (Swagger)](https://api.fuiji-stock.duckdns.org/docs) ·
[health](https://api.fuiji-stock.duckdns.org/health)

![Dashboard: AAPL 1-minute candles with news markers, and the LLM's 3-day outlook card](docs/images/dashboard.png)

## What it does

- **Live candles** for AAPL, MSFT, NVDA and TSLA, pre-market and after-hours included. Trades
  arrive over a WebSocket and become 1-minute OHLCV candles within seconds; 5m and 1h roll
  up from them, and 1d is Alpaca's daily bars plus today's live roll-up.
- **News that matters.** Alpaca's news feed is filtered by rules, then an LLM scores each
  article's importance and per-symbol sentiment and writes a one-line Thai headline (the
  dashboard is for Thai readers). Stories scored 3+ of 5 get a marker on the chart; 4+ also
  raise an alert.
- **A 3-day outlook per symbol.** Up to three times a day, the LLM writes a short card per
  symbol that sets the news supporting the stock against the news weighing on it, citing
  each article.
- **Scored, not just claimed.** Each card is checked against the real price move three
  sessions later, next to a naive "trend continues" baseline. So far the cards score about
  the same as the baseline ([live numbers](https://api.fuiji-stock.duckdns.org/digest/accuracy)).

## Highlights

| | |
|---|---|
| **Streaming** | Kafka (Redpanda) → Spark Structured Streaming: event-time windows, 30 s watermark, idempotent upserts into TimescaleDB |
| **Data lake** | Medallion layout on S3-compatible storage: raw trades → bronze Parquet, closed candles → silver |
| **Two deployments, one API** | Full stack for development (~2.4 GB). In production a lite stack aggregates inside the API instead of Spark, capped at 512 MB on a free Oracle Cloud VM |
| **CI/CD** | GitHub Actions: lint and 260+ tests, images to GHCR, SSH deploy, health-checked rollout, rollback by image tag |
| **LLM on a free tier** | Rules filter before any call; daily and per-minute quotas; a fallback model; 429 back-off; looping or garbled answers rejected; versioned prompts checked against a labelled eval set |

## Architecture

Full stack (`docker-compose.yml`, for development and demos):

```mermaid
flowchart LR
    SRC[Alpaca · Finnhub · simulator] --> ING[ingestion]
    ING -->|trades.raw| RP[(Redpanda / Kafka)]
    RP --> AGG[Spark: 1m OHLCV<br/>event time, 30s watermark]
    RP --> BR[Spark: trades to bronze]
    AGG -->|upsert every 10s| TS[(TimescaleDB<br/>hypertable + continuous aggregates)]
    AGG -->|closed candles| S3[(S3 storage · Silo<br/>bronze / silver Parquet)]
    BR --> S3
    RP -->|live trades| API[FastAPI<br/>REST + WebSocket]
    TS --> API
    API -->|news + AI results| TS
    NEWS[Alpaca News] --> API
    API -->|triage + outlook| LLM[Gemini API]
    API --> FE[Next.js dashboard]
```

Lite stack (`docker-compose.prod.yml`, production): no Kafka, Spark or object storage. The API
builds the candles itself with the same watermark rules:

```mermaid
flowchart LR
    SRC[Alpaca · Finnhub · simulator] --> ING[ingestion]
    ING -->|WS /internal/ingest<br/>bearer token| API[FastAPI]
    API -->|1m candles every 2s<br/>+ news, AI results| PG[(Postgres)]
    NEWS[Alpaca News] --> API
    API -->|triage + outlook| LLM[Gemini API]
    API -->|REST + WS| FE[Next.js on Vercel]
```

| | Full stack | Lite stack |
|---|---|---|
| Where | Locally | Oracle Cloud VM (1 GB RAM) behind Caddy, dashboard on Vercel |
| Candles | Spark Structured Streaming | `api/src/aggregator.py` |
| 5m / 1h roll-up | TimescaleDB continuous aggregates | `date_bin()` in SQL (works on any Postgres) |
| Memory | ~2.4 GB measured | 512 MB cap, ~135 MB measured |

Both serve the same API and dashboard and read the same `.env`; the API switches with
`TRADE_FEED=kafka|ingest`.

## Run it locally

```bash
cp .env.example .env        # works as is: simulated trades, no keys needed
docker compose up -d --build
```

| UI | URL |
|---|---|
| Dashboard | http://localhost:3000 |
| API docs | http://localhost:8000/docs |
| Redpanda Console | http://localhost:8080 |
| Object storage console (Silo) | http://localhost:9001 |

By default `TRADE_SOURCE=simulator` generates trades (a random walk), so the whole pipeline
runs 24/7, even when US markets are closed. For real data set `TRADE_SOURCE=alpaca` with
`ALPACA_API_KEY` / `ALPACA_API_SECRET` (free IEX feed); add `GEMINI_API_KEY` for the news AI.
`.env.example` explains every setting.

The lite stack runs locally too: `make lite-up` (api, ingestion, Postgres and the dashboard),
then optionally `make backfill DAYS=5` for history from Alpaca.

## Production

- **CI** (`.github/workflows/ci.yml`): ruff and pytest for api and ingestion (with a real
  Postgres for the integration tests), frontend tests, type check and build, and compose
  validation. The Spark tests run in their container (see `CLAUDE.md`).
  `PR lint` checks PR titles and commit messages.
- **Deploy** (`.github/workflows/deploy.yml`): after CI passes on `master`, build the images
  to GHCR, pull and restart them on the VM over SSH, then wait until `/health` reports the new
  version. Rollback: run the workflow with an earlier `image_tag`.
- **VM**: `deploy/bootstrap.sh` (swap, Docker network), `deploy/caddy/` (HTTPS, `/internal/*`
  blocked at the edge), `deploy/compose.vm.yml` (Postgres with 32 MB shared buffers and 20
  connections; memory limits total 512 MB).
- **Public API**: read-only. REST is rate-limited per IP (120/min, `/health` exempt), live
  WebSockets are capped per IP and in total, and `/internal/*` is blocked at the edge. The
  LLM runs only in a background worker, so no request can spend its quota.

Setup and operations, step by step: [`docs/runbook.md`](docs/runbook.md) (Thai).

## API

| Endpoint | Purpose |
|---|---|
| `GET /candles?symbol=&interval=1m\|5m\|1h\|1d&limit=` | OHLCV candles, oldest first. `1d`: past days from Alpaca daily bars, today rolled up live |
| `WS /ws/{symbol}` | Live trades for a tracked symbol |
| `GET /quotes?symbols=` | Last price, change vs previous close, day range (Alpaca snapshot + live feed) |
| `GET /market/status` | `pre` / `regular` / `post` / `closed` + next change, from the exchange calendar |
| `GET /symbols`, `/symbols/details` | Tracked symbols (with company name and exchange) |
| `GET /news?symbol=&min_importance=&limit=` | Recent news with the AI triage (Thai headline, importance, sentiment) and the 5m/30m price reaction |
| `GET /digest?symbol=` | The symbol's 3-day outlook card, with live counts and the source articles |
| `GET /digest/accuracy?symbol=` | How often outlook cards were right after 3 sessions, next to the naive baseline |
| `GET /health`, `/health/feed` | Liveness and deployed version; data freshness (503 when the feed stalls) |

Live data comes from Alpaca's free IEX feed; a nightly reconcile replaces it with SIP bars
(all exchanges) and fills any gaps.

## Design notes

- **Event time, not arrival time.** Candles use 1-minute event-time windows with a 30 s
  watermark, so a late trade still lands in the right candle.
- **Two sinks, two output modes.** TimescaleDB gets the forming candle every 10 s (update
  mode), so the chart moves live. Silver gets each candle once, after its minute closes
  (append mode, every 5 minutes), so the lake holds only final candles.
- **Serving layer.** TimescaleDB hypertable `ohlcv_1m` with continuous aggregates
  (`ohlcv_5m`, `ohlcv_1h`) for cheap multi-interval reads.
- **Fit the environment.** On a 1 GB VM there is no room for Kafka and Spark, so ingestion
  pushes trades straight to the API, which aggregates them with the same watermark rules
  and reloads the last two minutes on startup, so a restart mid-minute does not cut a candle.
- **Portable schema.** `001_schema.sql` is plain Postgres; only `002_hypertables.sql` needs
  TimescaleDB, so the lite stack should also run on a managed Postgres (Supabase, Neon).
- **LLM output is untrusted input.** Answers are checked against a schema; looping, leaked
  reasoning and garbled text are rejected before they are stored. Prompts are versioned and
  measured on a labelled set of 30 articles (`api/tests/news_eval/`).

## Repository

| Folder | What |
|---|---|
| `ingestion/` | Trade sources (Alpaca, Finnhub, simulator) → Kafka or the API |
| `processing/spark/` | Spark jobs: 1m OHLCV (TimescaleDB + silver), trades → bronze |
| `api/` | FastAPI: REST, WebSocket, in-process aggregator, news + LLM worker, migrations |
| `frontend/` | Next.js + lightweight-charts dashboard |
| `storage/` | TimescaleDB schema, bucket bootstrap |
| `deploy/` | VM bootstrap, Caddy, production compose overrides |
| `docs/` | Runbook and per-phase specs (Thai) |

## Roadmap

- [x] Full stack: ingestion → Redpanda → Spark → TimescaleDB + bronze/silver → API → dashboard
- [x] Lite stack for small VMs, deployed with CI/CD to Oracle Cloud + Vercel
- [x] Alpaca real-time trades, history backfill, nightly reconcile
- [x] Market sessions, quotes, daily candles, rate limits
- [x] News: rule filter → LLM triage → per-symbol outlook cards, scored against a baseline
- [x] News alerts in the dashboard
- [ ] Managed Postgres (Supabase) + watchlists
- [ ] Gold layer (the bucket exists, nothing writes to it yet)
