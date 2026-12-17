# EU Disclosure Atlas

**Open, unified, research-grade data on insider trading and short selling across European markets: a live
website, a public API and versioned open data.**

[![CI](https://github.com/Manuelma4/eu-disclosure-atlas/actions/workflows/ci.yml/badge.svg)](https://github.com/Manuelma4/eu-disclosure-atlas/actions/workflows/ci.yml)

![EU Disclosure Atlas home page: insider buying in the last 30 days and key figures across seven countries](docs/img/home.jpg)

In the United States, every insider trade is filed on SEC Form 4 within two business days and is free,
structured and searchable on EDGAR. A whole ecosystem of academic research, retail tools and journalism is
built on that data.

In the European Union, the same information is **public by law**, but it is **practically inaccessible**:

| | United States | European Union |
|---|---|---|
| Insider trades | SEC Form 4, one database (EDGAR), XML, free API | MAR Article 19 notifications, published by ~30 national authorities (EU-27 + EEA) |
| Short positions | FINRA short interest, twice a month | SSR Article 6 net short positions >= 0.5%, one website per authority |
| Format | Machine-readable, one schema | PDF, Excel, CSV, HTML; different languages, identifiers and retention (e.g. one year in BaFin's database) |
| Free unified dataset | Yes | **No.** Commercial aggregators only |

The EU's own fix, the European Single Access Point (ESAP), opens in July 2027 and reaches full scope only in
January 2030. It centralises access to filings, not a harmonised, research-ready time series.

## Why now

- **The SEC now relies on these filings.** The Holding Foreign Insiders Accountable Act (adopted 18 December
  2025) extended Section 16(a) insider reporting to directors and officers of foreign private issuers from
  18 March 2026. On 5 March 2026, the SEC conditionally exempted insiders who report under "substantially
  similar" regimes and treated MAR Article 19 as one for EEA issuers, provided the filings are public in
  English within two business days. The AMF now publishes French declarations in French and English
  ([AMF, 28 August 2026](https://www.amf-france.org/fr/actualites-publications/actualites/lamf-publie-desormais-les-declarations-des-dirigeants-en-francais-et-en-anglais)).
  For many dual-listed European companies, MAR filings now play the role of Form 4, but there is no EDGAR for them.
- **A natural experiment is running.** The EU Listing Act (Regulation (EU) 2024/2809) raised the baseline
  PDMR notification threshold from EUR 5,000 to EUR 20,000 per year and lets each authority choose between
  EUR 10,000 and EUR 50,000. Thirty jurisdictions, different thresholds and the same rules otherwise make it a
  clean setting for policy evaluation.

## The platform

| Surface | What it does | Status |
|---|---|---|
| **Website** | English interface with a live tape, insider flow, company pages with price charts and insider markers, filings search, an in-browser explorer (DuckDB-WASM + Mosaic), and Ctrl/Cmd+K search | Live (Next.js 16.4) |
| **REST API `/v1`** | Filings, issuers, statistics; OpenAPI 3.1, cursor pagination, snapshot-aware ETags with live result checks | Live (FastAPI) |
| **Live stream `/v1/stream`** | Server-sent events for every newly ingested filing, resumable; fanned out from Kafka by a Go gateway | Live |
| **Open data** | Gold tables as Parquet (`disclosure-atlas export`, `GET /v1/exports`), daily releases next | Partial |
| **MCP server `/mcp`** | Tools, a guarded `sql` tool and an MCP App so AI agents can query the dataset ([docs/ai.md](docs/ai.md)) | Live |
| **Insider signals `/v1/signals`** | Scores from an MLflow-registered model, walk-forward validated, with drift monitoring and an honest [model card](research/signals/MODEL_CARD.md); research only | Live (needs the `ml` extra to score) |
| **Ask the Atlas `/v1/ask`** | Questions in plain English answered with guarded read-only SQL, gated by a golden set | Live (needs `ANTHROPIC_API_KEY`) |
| **Alerts and webhooks** | Sign-in (Keycloak, passkeys), watchlists, email and Standard Webhooks with retries (Go service on Kafka) | Live (local stack) |

Under the hood: connectors per regulator → a medallion lakehouse on DuckLake (bronze, silver, gold) orchestrated
by Dagster → snapshot-pinned read models → REST, SSE and a website whose cache is invalidated by data commits. AI-assisted extraction reads
PDF-only sources with an evaluation gate. Full design: [docs/architecture.md](docs/architecture.md), decisions:
[docs/decisions/](docs/decisions/), running it on Kubernetes (k3d locally, GitOps in production):
[docs/operations.md](docs/operations.md).

| Layer | Choice |
|---|---|
| Website | Next.js 16.4 (React 19.3, Cache Components), TypeScript, Tailwind CSS v4, typed client generated from OpenAPI |
| API | Python 3.14, FastAPI, Pydantic v2, OpenAPI 3.1, SSE, RFC 9457 errors |
| Data | DuckLake 1.0 on DuckDB 1.5: PostgreSQL 18 catalog, Parquet on local disk or Cloudflare R2, snapshot time travel |
| Pipeline | Connector plugins orchestrated by Dagster 1.13: partitioned assets, business-hours schedules, asset checks |
| Services | Python (ingestion, extraction, query-api, ai-service), Go (realtime-gateway, alerts), TypeScript (web) |
| Events | Apache Kafka 4 (KRaft) with a schema registry, CloudEvents contracts, retry and dead-letter topics |
| Platform | Kubernetes, Helm, Argo CD (GitOps), KEDA, Strimzi, CloudNativePG, OpenTofu on Scaleway (EU) |
| Security | Keycloak (OIDC, passkeys), Envoy Gateway, signed images, SBOM, threat model |
| Observability | OpenTelemetry, Prometheus, Loki, Tempo, Grafana, SLOs as code, Langfuse, MLflow |
| AI | Claude API or local Ollama for extraction and questions, MCP for agents, evaluation gates in CI |

## Coverage

| Jurisdiction | Authority | Insider trades (MAR 19) | Net short positions (SSR) |
|---|---|---|---|
| Sweden | Finansinspektionen | **Live** (`se_fi_pdmr`) | **Live** (`se_fi_shorts`) |
| France | AMF (BDIF) | **Live** (`fr_amf_pdmr`): PDF parsing, LLM fallback, evaluated | **Live** (`fr_amf_shorts`) |
| Germany | BaFin | Blocked: the database host disallows crawling (robots.txt) | **Live** (`de_bafin_shorts`) |
| Netherlands | AFM | **Live** (`nl_afm_pdmr`) | **Live** (`nl_afm_shorts`) |
| Spain | CNMV | **Live** (`es_cnmv_pdmr`) | **Live** (`es_cnmv_shorts`) |
| Ireland | Central Bank of Ireland | Blocked (see the source notes) | **Live** (`ie_cbi_shorts`) |
| Belgium | FSMA | **Live** (`be_fsma_pdmr`) | Researching |
| Denmark | Finanstilsynet (OAM) | **Live** (`dk_finanstilsynet_pdmr`) | Researching |
| Norway | Oslo Børs NewsWeb (OAM) | **Live** (`no_oslobors_pdmr`) | Researching |
| Italy | Consob | Researching | Blocked: CAPTCHA for automated clients |
| Finland, Poland, Austria, Portugal, others | | Blocked or deferred (see the source notes) | Researching |

Status and source notes: [docs/sources/README.md](docs/sources/README.md). Plan: [ROADMAP.md](ROADMAP.md).

## Run it

```bash
# Data and API (Python 3.14)
python3.14 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev,api,prices]'                       # prices: yfinance for company charts (development)
pytest                                                    # offline test suite
disclosure-atlas reference fx                             # ECB euro reference rates
disclosure-atlas reference lei|firds|figi                 # GLEIF names, FIRDS instruments, OpenFIGI tickers
disclosure-atlas ingest se_fi_pdmr --start 2026-04-20     # six months of Swedish filings into ./lake
disclosure-atlas ingest fr_amf_pdmr --start 2026-07-22    # 90 days of French filings (PDF, about 20 minutes)
disclosure-atlas serve                                    # API on http://127.0.0.1:8000, docs at /docs
disclosure-atlas watch se_fi_pdmr                         # optional: re-ingest every 5 minutes
pip install -e '.[ai]' && disclosure-atlas mcp            # optional: MCP server over stdio (docs/ai.md)
# or orchestrate every source with Dagster (schedules, backfills, checks): see docs/operations.md

# Website (Node.js 22 or later)
cd web && npm install && npm run dev                      # http://localhost:3000
cd web && npx playwright test                             # end-to-end tests against a fixture API
```

For `watch`, `--lookback` sets how many days before today to include; zero
selects today only. Repeated polling requires a positive `--every` interval.
With `--once`, the command runs once and returns without sleeping.

Run the event-driven platform locally (Kafka, PostgreSQL, Keycloak, the Go realtime-gateway and alerts):

```bash
pip install -e '.[dev,api,events]'
docker compose -p atlas -f infra/compose.yaml up -d --build  # Keycloak demo account: demo@example.org / demo-dev-only
ATLAS_KAFKA_BOOTSTRAP=localhost:19092 ATLAS_SCHEMA_REGISTRY_URL=http://localhost:18081 \
  disclosure-atlas watch se_fi_pdmr                       # new filings → atlas.filings.v1
cd web && NEXT_PUBLIC_ATLAS_STREAM_URL=http://localhost:8090 npm run dev   # live tape via the gateway; sign in → Watchlist
```

Alert emails land in Mailpit (http://localhost:8025); webhooks can target the dev sink
(`http://webhook-sink:8099/hook`, received payloads on http://localhost:8099/deliveries).
The history endpoint returns a JSON array, initially empty, with up to 100 deliveries.
Configured webhook secrets must decode to a nonempty signing key. During rotation,
a signature from another valid configured key can still verify.

Query the data directly:

```bash
disclosure-atlas query "
  SELECT transaction_date, issuer_name, pdmr_role, round(amount_eur / 1e6, 1) AS m_eur
  FROM insider_transactions WHERE is_open_market AND nature = 'buy'
  ORDER BY amount_eur DESC LIMIT 10"
disclosure-atlas export --out exports                     # gold tables as Parquet
disclosure-atlas publish --out dist/open-data/local       # full open-data release folder (docs/open-data.md)
```

### When can a cached total change without an ingestion?

A purchase published exactly 30 days ago still counts in the overview.
One microsecond later it leaves both the total and the list of largest buys.
The snapshot ID is unchanged. The API uses the same cutoff for both queries
and includes the live response in the ETag. This costs a fresh read on
revalidation, even when the response body can be omitted.

Run the [overview regression](tests/test_api.py) with the development and API
dependencies and the DuckLake extension available locally.

```bash
python -m pytest -q tests/test_api.py::test_overview_uses_one_cutoff_when_the_clock_crosses_during_a_request
```

With a synthetic filing and a controlled clock, the previous ETag gets a 200
after expiry. Repeating the request with the new ETag gets an empty 304.
[The caching decision](docs/decisions/0008-rest-sse-mcp-and-snapshot-caching.md)
also covers historical issuer requests.

## Open data

Every release is one DuckLake snapshot of the gold tables, published as a
[GitHub Release](https://github.com/Manuelma4/eu-disclosure-atlas/releases): Parquet files, a single DuckDB
database, a Frictionless `datapackage.json` (schemas, sources, licences, snapshot id), a data-quality report and
SHA-256 checksums. Natural persons appear only as pseudonyms; raw files are never included. Query it in one line:

```bash
duckdb -c "SELECT source, count(*) FROM 'https://github.com/Manuelma4/eu-disclosure-atlas/releases/latest/download/insider_transactions.parquet' GROUP BY 1"
```

Reuse follows each source's terms (FI and the Licence Ouverte allow it with attribution; AMF managers'
transactions exclude commercial use). Contents, licensing per source and how releases are made:
[docs/open-data.md](docs/open-data.md).

## Research agenda

Do European insiders beat the market? Do funds keep short positions just below the 0.5% publication threshold?
Did the Listing Act threshold change disclosure? How late are filings, country by country? See
[docs/research-agenda.md](docs/research-agenda.md). Results so far, each reproducible with one command:

- [Insider event study](research/insider_event_study/README.md) (Sweden, 2016 to 2026): purchases carry
  information (stocks rise about 0.7% on the first session after a purchase is published); sales carry much less.
- [Thresholds and regulation](research/thresholds/README.md): short-position exits land just below the 0.5%
  publication threshold 3.1 percentage points more often than the trend predicts; Sweden's Listing Act
  threshold rise (EUR 5,000 to 20,000) cut notifications by 21%; 30% of French filings are later than three
  business days, against 5% in Sweden.
- [Insider signals](research/signals/README.md): an MLOps pipeline whose model shows no out-of-sample skill,
  reported as such.

## Privacy, terms and disclaimer

Managers are natural persons. Their names never enter the silver or gold layers: each person becomes a keyed,
per-issuer pseudonym. Legal entities, such as holding companies of closely associated persons, keep their
names. Raw files stay in the private bronze layer and are not redistributed. Every source is crawled politely
and its terms are documented. See [docs/legal-and-ethics.md](docs/legal-and-ethics.md).

This is a research and transparency project. **Nothing here is investment advice.**

## Author

Built by [Manuel David Maya Rosero](https://manuelma4.github.io/), a software engineer in Paris working on data
platforms, applied AI and the economics of digital markets and regulation.

Code: [Apache-2.0](LICENSE). Data: subject to each source's terms; see [docs/sources/](docs/sources/).
