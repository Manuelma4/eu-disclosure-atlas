# 0008: REST, SSE and MCP as public interfaces, with caching keyed to data snapshots

Status: accepted (2026-10-20)

## Context
Consumers are browsers, apps, researchers and AI agents. Data changes in discrete commits, a few times an hour.

## Decision
- **REST `/v1`** with OpenAPI 3.1 generated from the models, cursor pagination, RFC 9457 errors and API keys.
  GraphQL is not used: arbitrary query shapes defeat CDN caching, and heavy analytical needs are better served
  by bulk Parquet and SQL.
- **Caching:** the cacheable data reads include the snapshot version in their ETag. Current responses use bounded
  cache lifetimes, and the website's Cache Components use the version as a cache tag.
  Issuer queries with `?as_of=<snapshot>` measure their 90-day and 365-day windows from the snapshot's
  commit timestamp. Live issuer, overview and flow responses also fingerprint their content in the ETag.
  Revalidation recomputes the live result so a record leaving a rolling window can invalidate the ETag
  while the snapshot stays fixed. Issuer and overview queries break ordering ties before applying limits
  or fingerprinting a list. If several issuer filings share the latest timestamp, the greatest record ID
  selects the reported name and country. The pinned issuer ETag version changes with the representation.
  Pinned issuer responses use `public, no-cache` because references can change independently.
  Detail revalidation checks both filing existence and current enrichment in one query before returning 304.
  Pinned transaction responses retain immutable caching.
  A missing issuer still returns 404 with a wildcard validator. Overview totals and largest purchases
  use the same database time for their 30-day window.
- **SSE** for live filings: one-way, works through proxies and CDNs, resumes with `Last-Event-ID`.
  WebSockets are not needed for a one-way feed.
- **Webhooks** following the Standard Webhooks spec for server-to-server notifications.
- **MCP** (spec 2026-07-28, stateless) so AI agents can use the dataset with the same guardrails as the API.

## Reproduce the cache checks

From the repository root, use the project's Python environment with the
development dependencies and DuckLake extension available.

```sh
python -m pytest -q tests/test_api.py \
  -k 'cutoff_when_the_clock_crosses or only_the_aggregate_changes or only_the_annual_late_share_changes or tied_rows_have_stable_order or same_latest_filing or pinned_issuer_windows or pinned_issuer_revalidation or live_etag_changes'
```

The eleven selected cases use synthetic filings and a local DuckLake catalog.
They exercise ties in issuer and overview queries, a clock crossing within a
single overview request, and a change to a live response at a fixed snapshot.
An unchanged conditional request returns an empty HTTP 304. A changed live
response returns 200 with a new ETag. The pinned issuer cases also check that
previous validator formats receive the current representation and a matching
validator uses only an existence check. Verified with DuckDB 1.5.0.

## Consequences
- The CDN absorbs most read traffic; API replicas stay small and stateless.
- Third parties get the same API the website uses, so it is always exercised and documented.

### When only the total changes

The overview shows the eight largest purchases and the fifteen latest filings.
Neither list is a sufficient cache key. In the aggregate regression, the oldest
of sixteen purchases is also the smallest. Exactly 30 days after publication
it still counts. One microsecond later the count drops from 16 to 15 and the
total falls from EUR 136 to EUR 135. Both lists and the snapshot stay identical.

The previous ETag must now return the same body as an unconditional GET. The
new ETag can return an empty 304. The overview still reads the totals, country
breakdown, largest purchases and latest filings before checking that tag.

The annual late filing share has a separate cutoff. With one late filing
exactly 365 days old and one timely filing a day newer, the share is 0.5.
One microsecond later it is zero. The country breakdown still includes both
filings because it covers all dates. A validator based on the 30-day totals
and the two lists would miss this change.
