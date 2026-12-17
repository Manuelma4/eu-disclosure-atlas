# alerts (Go)

Watchlists, alert rules and notification delivery for signed-in users and partners.

```
atlas.filings.v1 ──evaluator──▶ atlas.notifications.v1 ──delivery──▶ webhook (Standard Webhooks) / email
                                   │ failure
                                   ▼
                     .retry.5m ──▶ .retry.1h ──▶ .dlq
```

- **API** (`/v1`, JSON, RFC 9457 errors): `watchlists` (+ `PUT|DELETE /v1/watchlists/{id}/issuers/{lei}`),
  `rules`, `webhook-endpoints` (the signing secret is returned once, on creation) and `deliveries`.
  Keycloak access tokens are verified against the realm's JWKS (issuer, audience `atlas-alerts`, expiry); reads
  need `alerts:read` or `alerts:write`, writes `alerts:write`. Every row is scoped to the token's `sub`.
  Requests with a JSON body accept one document, including surrounding whitespace, within 64 KiB.
- **Evaluator** (consumer group `atlas-alerts-evaluator`, starts at the end of the topic): matches each
  `filing.published.v1` event against enabled rules (watchlist issuers, natures, roles, countries, open-market
  only, minimum EUR amount), ignores events first seen more than `ATLAS_ALERTS_MAX_EVENT_AGE` ago (replays),
  records a pending delivery and produces one notification per channel, keyed by owner.
- **Delivery** (groups `atlas-alerts-delivery`, `-retry-5m`, `-retry-1h`, starting at the beginning of their
  topics): one consumer group per tier. A retry tier waits until a record has
  spent its delay in the topic, then retries; failures move on to the next tier and finally to the dead-letter
  topic, with the attempt count and last error. Offsets are committed after handling (at-least-once).
- **Idempotence:** the notification id is a UUIDv5 of rule × filing × channel and is both the deliveries
  primary key and the `webhook-id`. A persisted `delivered` or `failed` status suppresses later handling.
  Sending precedes recording the outcome: a crash or storage failure between those steps can cause a retry
  after the receiver has accepted the request. Delivery remains at-least-once; webhook receivers should
  deduplicate side effects by `webhook-id`. The [delivery handler](internal/delivery/delivery.go)
  and [attempt update](internal/store/store.go) perform these separate steps.
- **Webhooks:** endpoint URLs require a hostname and cannot contain credentials or a fragment.
  Requests carry `webhook-id`, `webhook-timestamp` and `webhook-signature: v1,<base64 HMAC-SHA256>` over
  `id.timestamp.body` with a `whsec_` secret ([Standard Webhooks](https://www.standardwebhooks.com)); https only,
  no redirects, 10 s timeout, and non-public IP addresses refused at dial time (SSRF), unless
  `ATLAS_ALERTS_ALLOW_PRIVATE_WEBHOOKS=true` (local development only).
  Verification authenticates the exact timestamp header text; numeric parsing is
  used only for the five-minute clock tolerance. Changing that text requires a
  new signature even when it represents the same Unix time.
  The dial-time guard also rejects RFC 6598 shared addresses (`100.64.0.0/10`),
  including IPv4-mapped IPv6 forms, unless the local-development override is enabled.
- **Email:** `ATLAS_EMAIL_PROVIDER=smtp` (`ATLAS_SMTP_ADDR`, optional `ATLAS_SMTP_USER`/`ATLAS_SMTP_PASSWORD`) or
  `resend` (`ATLAS_RESEND_API_KEY`), with `ATLAS_EMAIL_FROM`. Unset: email notifications go to the dead-letter topic.
- **Storage:** PostgreSQL schema `alerts`, migrations embedded in the binary (`internal/store/migrations`) and
  applied at start under an advisory lock.
- **Operations:** `:8080` with `/healthz`, `/readyz` (database), `/metrics` (`atlas_alerts_*`, Go runtime), OTLP
  traces and metrics when `OTEL_EXPORTER_OTLP_ENDPOINT` is set, JSON logs, graceful shutdown.
  `ATLAS_ALERTS_ROLES=api,evaluator,delivery` selects the parts to run, so each scales on its own signal.

| Variable | Default |
|---|---|
| `ATLAS_DATABASE_URL` | `postgres://atlas:atlas-dev-only@localhost:5432/atlas` |
| `ATLAS_KAFKA_BOOTSTRAP` (or `KAFKA_BROKERS`) | `localhost:19092` |
| `ATLAS_OIDC_ISSUER` / `ATLAS_OIDC_AUDIENCE` / `ATLAS_OIDC_JWKS_URL` | `http://localhost:8180/realms/atlas` / `atlas-alerts` / issuer certs |
| `ATLAS_CORS_ORIGINS` | `http://localhost:3000,http://127.0.0.1:3000` |
| `ATLAS_ALERTS_RETRY_DELAYS` | `5m,1h` |
| `ATLAS_ALERTS_MAX_EVENT_AGE` | `24h` |
| `ATLAS_WEBSITE_URL` | `http://localhost:3000` (links in emails) |

`cmd/webhook-sink` is a development receiver that verifies signatures (`WEBHOOK_SECRET`, comma-separated) and
lists received deliveries at `GET /deliveries`. It rejects bodies over 1 MiB with HTTP 413, including
streams without a known content length. Other body read failures return HTTP 400. Both
early responses leave the delivery history intact.

For the full suite, export `ATLAS_TEST_DATABASE_URL` as an admin connection to a
dedicated test PostgreSQL server reachable from the container. The
[test fixture](internal/testutil/testutil.go) drops and recreates per-package test
databases; PostgreSQL tests are skipped when that variable is unset. Run from
the repository root:

```bash
docker run --rm --env ATLAS_TEST_DATABASE_URL -v "$PWD":/src -w /src/services/alerts golang:1.27 go test -race ./...
```

## Measure rule evaluation locally

From `services/alerts` with the Go version declared in `go.mod`:

```bash
GOMAXPROCS=1 go test ./internal/rules -run '^TestMatch$' -bench '^BenchmarkMatch$' -benchmem -benchtime=100ms -count=3
```

One benchmark operation evaluates six rules against the same synthetic filing.
Three rules must match. The timed section measures only rule evaluation.
JSON decoding runs before timing. The benchmark needs no database, Kafka broker
or notification service. Use the same fixture and Go version when comparing runs.

To measure an enabled candidate list after issuer preselection:

```bash
GOMAXPROCS=1 go test ./internal/rules -run '^TestMatch$' -bench '^BenchmarkMatchCandidates$' -benchmem -benchtime=100ms -count=3
```

One operation evaluates 240 candidates across four synthetic filings and must
return 128 matches. Three filings have 64 candidates each and one without an
issuer has 48. The workload exercises early and late filter rejection, short
and long country lists, and amounts at, below or missing from a rule threshold.
It approximates an already selected batch and does not measure the store query
or notification delivery. Read `ns/op` as time for the entire batch.

## Local webhook checks

From the repository root, with a Go 1.27 toolchain already installed:

```bash
cd services/alerts
GOTOOLCHAIN=local GOPROXY=off GOMAXPROCS=2 go test -p 2 -race ./internal/webhook ./cmd/webhook-sink -count=1
GOTOOLCHAIN=local GOPROXY=off GOMAXPROCS=2 go vet -p 2 ./internal/webhook ./cmd/webhook-sink
```

This bounded check uses the installed toolchain without module-proxy downloads.
The [signer/sender tests](internal/webhook/webhook_test.go) cover signature
vectors, exact timestamp text, body changes, clock tolerance, empty signing keys,
HTTP outcomes and the dial-time address guard. The [receiver tests](cmd/webhook-sink/main_test.go)
cover signature rotation, delivery history and body-read limits/failures. HTTP
fixtures are local test servers or direct handler calls; shared-address cases
invoke the guard without connecting to those addresses.

These two packages do not validate the evaluator, PostgreSQL persistence,
Kafka retry/dead-letter processing or email delivery. Use the broader suite
above with its dependencies and a dedicated test database for that scope.
A webhook signature authenticates a request; receiver-side deduplication is a
separate responsibility.

### Measure in-memory alert evaluation

From `services/alerts`, run the fixture check and three short serial samples:

```sh
GOMAXPROCS=1 go test ./internal/rules \
  -run '^Test(Match|AlertEvaluationFixture)$' \
  -bench '^BenchmarkAlertEvaluation$' -benchmem -benchtime=100ms -count=3
```

Each operation uses four synthetic filings with the fields read by the matcher
and the decoder's required ID and timestamp. The match and combined stages
check 240 already selected candidates and expect 128 matches. The combined
stage decodes each filing once before evaluating its candidates. The match
stage uses predecoded filings for comparison. Fixture construction and
per-rule reference checks run before timing. Read `ns/op`, `B/op` and
`allocs/op` per four-filing batch. PostgreSQL selection, Kafka, notification
formatting and delivery are outside this benchmark.

### Run the delivery checks locally

From `services/alerts`, use Go 1.27 and PostgreSQL 16 tools on `PATH`. These two
integration tests use a throwaway database, a loopback HTTP receiver, a fake
producer and a fake mailer. The test helper drops and recreates databases named
`alerts_test_*` on the supplied server. Point it at a disposable cluster.

```bash
(
  set -e
  test_root=$(mktemp -d /tmp/atlas-alerts.XXXXXX)
  trap 'pg_ctl -D "$test_root/data" -m fast -w stop >/dev/null 2>&1 || true; rm -rf -- "$test_root"' EXIT
  initdb -D "$test_root/data" --username=postgres --auth-local=trust --auth-host=reject --no-locale >/dev/null
  pg_ctl -D "$test_root/data" -l "$test_root/postgres.log" \
    -o "-h '' -k $test_root -p 54839" -w start

  ATLAS_TEST_DATABASE_URL="postgres://postgres@/postgres?host=$test_root&port=54839&sslmode=disable" \
    go test -count=1 -v -run '^(TestFilingToWebhookAndEmailWithRetriesAndDeadLetter|TestLastTierSendsToDeadLetterTopic)$' \
      ./internal/delivery
)
```
