"""FastAPI application: /v1 read API over the gold views, SSE live stream, RFC 9457 errors.

Cached responses use a data version in their ETag. Live rolling windows also use a fingerprint of
their response content, which can change without a new ingest (see docs/decisions/0008).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import time
from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import UTC, date, datetime
from http import HTTPStatus
from typing import Annotated, Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import __version__, connectors
from ..lake import Lake, UnknownSnapshot
from ..reference.prices import PriceStore, provider_from_env
from . import telemetry
from .exports import exports_router
from .prices import prices_router
from .readmodel import ReadModel, Snapshot
from .schemas import (
    TX_COLUMNS,
    AskRequest,
    AskResponse,
    CountryStat,
    FlowPoint,
    Health,
    IssuerDetail,
    IssuerSummary,
    MonthPoint,
    Overview,
    Page,
    RoleStat,
    SourceStatus,
    Transaction,
)
from .security import RateLimitMiddleware, SecurityHeadersMiddleware, rate_limit_settings
from .signals import signals_router

ISSUER_COLUMNS = """
    issuer_lei AS lei,
    arg_max(issuer_name, (published_at, record_id)) FILTER (WHERE published_at IS NOT NULL) AS name,
    arg_max(jurisdiction, (published_at, record_id)) FILTER (WHERE published_at IS NOT NULL) AS country,
    count(*) AS transactions, max(published_at) AS last_published_at,
    sum(direction * amount_eur) FILTER (WHERE is_open_market AND published_at >= coalesce(?, now()) - INTERVAL 365 DAY)
        AS net_open_market_eur_365d
"""
ENRICHED_COLUMNS = "e.legal_name, e.primary_ticker, e.primary_exchange, coalesce(e.tickers, []) AS tickers"
"""Issuer reference data (GLEIF legal name, OpenFIGI tickers) joined from the gold ``issuers`` view."""
CACHE_CONTROL = "public, max-age=30, s-maxage=60, stale-while-revalidate=600"
IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
PINNED_ISSUER_ETAG_VARIANT = "issuer-clock-order-v2-"
_ETAG_LIST_MEMBER = re.compile(r'[ \t]*(?:(?:W/)?"([\x21\x23-\x7e\x80-\xff]*)"[ \t]*)?(?:,|\Z)')
AsOf = Annotated[
    int | None,
    Query(ge=0, description="Time travel: answer from this DuckLake snapshot id (see the X-Atlas-Snapshot header)"),
]
DESCRIPTION = """
Open, unified data on insider trading (MAR Article 19) and short selling (SSR Article 6) across European
markets. Natural persons appear only as pseudonymous ids. Filing-backed endpoints identify the selected
DuckLake snapshot in the `X-Atlas-Snapshot` header. On transaction and issuer endpoints, `?as_of=<snapshot>`
selects the filing snapshot. Issuer enrichment can change when reference files are refreshed, and rolling
issuer metrics use snapshot time when pinned. Not investment advice.
"""


def _encode_cursor(published_at: datetime | None, record_id: str) -> str:
    raw = json.dumps([published_at.isoformat() if published_at else None, record_id]).encode()
    return urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime | None, str]:
    try:
        published, record = json.loads(urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        return (datetime.fromisoformat(published) if published else None), str(record)
    except (ValueError, TypeError) as exc:
        raise HTTPException(HTTPStatus.BAD_REQUEST, "Invalid cursor") from exc


def _parse_event_id(event_id: str) -> tuple[datetime, str]:
    try:
        seen, record = event_id.split("|", 1)
        return datetime.fromisoformat(seen), record
    except ValueError as exc:
        raise HTTPException(HTTPStatus.BAD_REQUEST, "Invalid stream position") from exc


def _if_none_match(value: str, opaque_tag: str) -> bool:
    """Match an HTTP validator list using weak comparison (RFC 9110, §13.1.2)."""
    if value.strip(" \t") == "*":
        return True
    offset = 0
    matched = False
    while offset < len(value):
        member = _ETAG_LIST_MEMBER.match(value, offset)
        if member is None:
            return False
        matched |= member[1] == opaque_tag
        offset = member.end()
    return matched


def _conditional(
    request: Request, response: Response, snapshot: Snapshot, *,
    live_payload: Any = None,
) -> Response | None:
    """Set cache headers and check the precondition for an existing representation."""
    variant = ""
    if not snapshot.pinned and live_payload is not None:
        # These models already serialize nested dates and aliases in JSON mode.
        # Avoid a second Python walk over every transaction in the response.
        payload = (live_payload.model_dump(mode="json", by_alias=True)
                   if isinstance(live_payload, (Overview, IssuerDetail)) else jsonable_encoder(live_payload))
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        variant = f"live-{hashlib.sha256(encoded).hexdigest()}-"
    opaque_tag = f"{snapshot.version}-{variant}{hashlib.sha1(str(request.url).encode()).hexdigest()[:10]}"
    etag = f'W/"{opaque_tag}"'
    cache = IMMUTABLE_CACHE_CONTROL if snapshot.pinned else CACHE_CONTROL
    headers = {"ETag": etag, "Cache-Control": cache, "X-Atlas-Snapshot": snapshot.version}
    if _if_none_match(",".join(request.headers.getlist("if-none-match")), opaque_tag):
        return Response(status_code=HTTPStatus.NOT_MODIFIED, headers=headers)
    response.headers.update(headers)
    return None


def _pinned_issuer_conditional(
    request: Request, response: Response, snapshot: Snapshot, result: dict[str, Any] | list[IssuerSummary],
) -> Response | None:
    # Reference files can change at a fixed filing snapshot. Bind each tag to its request.
    payload = json.dumps(jsonable_encoder(result), sort_keys=True, separators=(",", ":")).encode()
    url_hash = hashlib.sha1(str(request.url).encode()).hexdigest()[:10]
    opaque_tag = f"{snapshot.version}-{PINNED_ISSUER_ETAG_VARIANT}{hashlib.sha256(payload).hexdigest()}-{url_hash}"
    headers = {
        "ETag": f'W/"{opaque_tag}"',
        "Cache-Control": "public, no-cache",
        "X-Atlas-Snapshot": snapshot.version,
    }
    if _if_none_match(",".join(request.headers.getlist("if-none-match")), opaque_tag):
        return Response(status_code=HTTPStatus.NOT_MODIFIED, headers=headers)
    response.headers.update(headers)
    return None


def _problem(request: Request, status: int, detail: Any) -> JSONResponse:
    body = {"type": "about:blank", "title": HTTPStatus(status).phrase, "status": status, "detail": detail,
            "instance": request.url.path}
    return JSONResponse(body, status_code=status, media_type="application/problem+json")


def _mount_mcp(app: FastAPI, lake: Lake) -> Any:
    """Mount the stateless MCP server at /mcp when the `ai` extra is installed; returns its session manager."""
    try:
        from mcp.server.transport_security import TransportSecuritySettings

        from ..ai.guard import SandboxedLake
        from ..ai.mcp_server import build_server
    except ImportError:
        return None
    # DNS-rebinding protection: only these Host values are served ("*" turns the check off behind a gateway).
    setting = os.environ.get("ATLAS_MCP_ALLOWED_HOSTS", "127.0.0.1:*,localhost:*,[::1]:*")
    hosts = [h.strip() for h in setting.split(",") if h.strip()]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=setting.strip() != "*",
        allowed_hosts=hosts,
        allowed_origins=[f"{scheme}://{h}" for h in hosts for scheme in ("http", "https")],
    )
    server = build_server(ReadModel(SandboxedLake(lake)))
    mcp_app = server.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True, transport_security=security
    )
    app.router.routes.extend(mcp_app.routes)
    return server.session_manager


def create_app(
    lake_root: str | None = None,
    stream_poll_seconds: float = 5.0,
    asker: Any = None,
    rate_limit: tuple[int, int] | None = None,
    price_store: PriceStore | None = None,
) -> FastAPI:
    """The API. `asker` overrides the Ask the Atlas model client (tests and evaluations); `rate_limit` is
    (requests per minute, burst) per client IP, defaulting to the environment settings; `price_store` overrides
    the share-price provider (default: ATLAS_PRICE_PROVIDER)."""
    lake = Lake(lake_root or os.environ.get("ATLAS_LAKE", "lake"))
    read_model = ReadModel(lake)
    mcp_sessions: Any = None

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> Any:
        async with mcp_sessions.run() if mcp_sessions else contextlib.nullcontext():
            yield

    app = FastAPI(
        lifespan=lifespan,
        title="EU Disclosure Atlas API",
        version=__version__,
        description=DESCRIPTION,
        contact={"name": "Manuel David Maya Rosero", "url": "https://manuelma4.github.io/"},
        license_info={"name": "Apache-2.0", "identifier": "Apache-2.0"},
        openapi_tags=[
            {"name": "insider-transactions", "description": "Managers' transactions (MAR Article 19)"},
            {"name": "issuers", "description": "Issuer profiles and insider activity"},
            {"name": "stats", "description": "Market-wide aggregates"},
            {"name": "stream", "description": "Server-sent events for new filings"},
            {"name": "exports", "description": "Gold tables as Parquet files"},
            {"name": "ai", "description": "Ask the Atlas: questions in plain English, answered with SQL"},
            {"name": "signals", "description": "Insider-signal model scores (research output, not investment advice)"},
            {"name": "meta", "description": "Health and source coverage"},
        ],
    )
    mcp_sessions = _mount_mcp(app, lake)
    ai_read_model: ReadModel | None = None
    # Middleware runs outermost last-added: security headers, then CORS, then the per-IP rate limit.
    per_minute, burst = rate_limit or rate_limit_settings()
    if per_minute > 0:
        app.add_middleware(RateLimitMiddleware, per_minute=per_minute, burst=burst)
    origins = os.environ.get("ATLAS_CORS_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in origins.split(",") if o.strip()],
        allow_methods=["GET", "HEAD", "POST"],
        allow_headers=["*"],
        expose_headers=["ETag", "X-Atlas-Snapshot", "Accept-Ranges", "Content-Range", "Content-Length"],
    )
    app.add_middleware(SecurityHeadersMiddleware)
    app.include_router(prices_router(read_model, price_store or PriceStore(lake, provider_from_env())))
    app.include_router(exports_router(read_model, lake.root / "exports"))
    app.include_router(signals_router(lake.root))

    @app.exception_handler(StarletteHTTPException)
    async def http_problem(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _problem(request, exc.status_code, exc.detail)

    @app.exception_handler(UnknownSnapshot)
    async def unknown_snapshot(request: Request, exc: UnknownSnapshot) -> JSONResponse:
        return _problem(request, HTTPStatus.NOT_FOUND, str(exc))

    @app.exception_handler(RequestValidationError)
    async def validation_problem(request: Request, exc: RequestValidationError) -> JSONResponse:
        return _problem(request, HTTPStatus.UNPROCESSABLE_ENTITY, jsonable_errors(exc))

    @app.get("/v1/health", response_model=Health, tags=["meta"])
    def health() -> Health:
        with read_model.snapshot() as snap:
            records = snap.one("SELECT count(*) AS n FROM insider_transactions")["n"]
            return Health(status="ok", snapshot=snap.version, records=records)

    @app.get("/v1/sources", response_model=list[SourceStatus], tags=["meta"])
    def sources(request: Request, response: Response) -> Any:
        with read_model.snapshot() as snap:
            if not_modified := _conditional(request, response, snap):
                return not_modified
            stats = {
                row["source"]: row
                for row in snap.rows(
                    "SELECT source, count(*) AS records, max(published_at) AS last_published_at, "
                    "max(first_seen_at) AS last_ingested_at FROM insider_transactions GROUP BY 1 "
                    "UNION ALL SELECT source, count(*), max(published_at), max(first_seen_at) "
                    "FROM net_short_positions GROUP BY 1"
                )
            }
        return [
            SourceStatus(
                name=name, country=cls.jurisdiction, dataset=cls.dataset.value, authority=cls.authority,
                homepage=cls.homepage, records=stats.get(name, {}).get("records", 0),
                last_published_at=stats.get(name, {}).get("last_published_at"),
                last_ingested_at=stats.get(name, {}).get("last_ingested_at"),
            )
            for name, cls in connectors.all_connectors().items()
        ]

    @app.get("/v1/insider-transactions", response_model=Page[Transaction], tags=["insider-transactions"])
    def list_transactions(
        request: Request,
        response: Response,
        country: Annotated[list[str] | None, Query(description="ISO country codes, repeatable")] = None,
        issuer_lei: str | None = None,
        isin: str | None = None,
        nature: Annotated[list[str] | None, Query(description="buy, sell, grant, ... repeatable")] = None,
        role: Annotated[list[str] | None, Query(description="ceo, cfo, chair, ... repeatable")] = None,
        open_market: bool | None = None,
        since: Annotated[date | None, Query(description="Published on or after (YYYY-MM-DD)")] = None,
        until: Annotated[date | None, Query(description="Published on or before (YYYY-MM-DD)")] = None,
        min_amount_eur: float | None = None,
        q: Annotated[str | None, Query(description="Issuer name contains")] = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        cursor: str | None = None,
        as_of: AsOf = None,
    ) -> Any:
        where: list[str] = []
        params: list[Any] = []
        if country:
            where.append(f"jurisdiction IN ({', '.join('?' * len(country))})")
            params += [c.upper() for c in country]
        if issuer_lei:
            where.append("issuer_lei = ?")
            params.append(issuer_lei.upper())
        if isin:
            where.append("isin = ?")
            params.append(isin.upper())
        if nature:
            where.append(f"nature IN ({', '.join('?' * len(nature))})")
            params += nature
        if role:
            where.append(f"pdmr_role IN ({', '.join('?' * len(role))})")
            params += role
        if open_market is not None:
            where.append("is_open_market = ?")
            params.append(open_market)
        if since:
            where.append("CAST(timezone('UTC', published_at) AS DATE) >= ?")
            params.append(since)
        if until:
            where.append("CAST(timezone('UTC', published_at) AS DATE) <= ?")
            params.append(until)
        if min_amount_eur is not None:
            where.append("amount_eur >= ?")
            params.append(min_amount_eur)
        if q:
            where.append("issuer_name ILIKE ?")
            params.append(f"%{q}%")
        if cursor:
            published, record = _decode_cursor(cursor)
            if published is None:
                where.append("(published_at IS NULL AND record_id < ?)")
                params.append(record)
            else:
                where.append(
                    "(published_at < ? OR (published_at = ? AND record_id < ?) OR published_at IS NULL)"
                )
                params += [published, published, record]
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with read_model.snapshot(as_of) as snap:
            if not_modified := _conditional(request, response, snap):
                return not_modified
            rows = snap.rows(
                f"SELECT {TX_COLUMNS} FROM insider_transactions {clause} "
                "ORDER BY published_at DESC NULLS LAST, record_id DESC LIMIT ?",
                [*params, limit + 1],
            )
            has_more = len(rows) > limit
            items = rows[:limit]
            next_cursor = _encode_cursor(items[-1]["published_at"], items[-1]["id"]) if has_more else None
            return Page[Transaction](items=items, next_cursor=next_cursor, snapshot=snap.version)

    @app.get("/v1/insider-transactions/{record_id}", response_model=Transaction, tags=["insider-transactions"])
    def get_transaction(record_id: str, request: Request, response: Response, as_of: AsOf = None) -> Any:
        with read_model.snapshot(as_of) as snap:
            row = snap.one(f"SELECT {TX_COLUMNS} FROM insider_transactions WHERE record_id = ?", [record_id])
            if row is None:
                raise HTTPException(HTTPStatus.NOT_FOUND, f"No transaction {record_id}")
            if not_modified := _conditional(request, response, snap):
                return not_modified
        return row

    @app.get("/v1/issuers", response_model=list[IssuerSummary], tags=["issuers"])
    def list_issuers(
        request: Request,
        response: Response,
        q: Annotated[str | None, Query(description="Name contains, or exact LEI")] = None,
        country: str | None = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 50,
        as_of: AsOf = None,
    ) -> Any:
        where, params = ["issuer_lei IS NOT NULL"], []
        if q:
            where.append("(issuer_name ILIKE ? OR issuer_lei = ?)")
            params += [f"%{q}%", q.upper()]
        if country:
            where.append("jurisdiction = ?")
            params.append(country.upper())
        with read_model.snapshot(as_of) as snap:
            reference_time = lake.snapshot_time(as_of) if as_of is not None else None
            rows = snap.rows(
                f"SELECT s.*, {ENRICHED_COLUMNS} FROM ("
                f"SELECT {ISSUER_COLUMNS} FROM insider_transactions WHERE {' AND '.join(where)} "
                "GROUP BY issuer_lei ORDER BY last_published_at DESC NULLS LAST, lei LIMIT ?"
                ") s LEFT JOIN issuers e ON e.lei = s.lei ORDER BY s.last_published_at DESC NULLS LAST, s.lei",
                [reference_time, *params, limit],
            )
            if not snap.pinned and (not_modified := _conditional(request, response, snap, live_payload=rows)):
                return not_modified
            if not snap.pinned:
                return rows
        result = [IssuerSummary(**row) for row in rows]
        return _pinned_issuer_conditional(request, response, snap, result) or result

    @app.get("/v1/issuers/{lei}", response_model=IssuerDetail, tags=["issuers"])
    def get_issuer(lei: str, request: Request, response: Response, as_of: AsOf = None) -> Any:
        lei = lei.upper()
        with read_model.snapshot(as_of) as snap:
            reference_time = lake.snapshot_time(as_of) if as_of is not None else None
            if snap.pinned:
                # The filing snapshot fixes the aggregates, but reference files can change independently.
                reference = snap.one(
                    f"SELECT {ENRICHED_COLUMNS} FROM ("
                    "SELECT ? AS lei FROM insider_transactions WHERE issuer_lei = ? HAVING count(*) > 0"
                    ") s LEFT JOIN issuers e ON e.lei = s.lei",
                    [lei, lei],
                )
                if reference is None:
                    raise HTTPException(HTTPStatus.NOT_FOUND, f"No issuer with LEI {lei}")
                if not_modified := _pinned_issuer_conditional(request, response, snap, reference):
                    return not_modified
            summary = snap.one(
                f"""
                SELECT {ISSUER_COLUMNS},
                    count(DISTINCT pdmr_id) FILTER (WHERE is_open_market AND direction > 0
                        AND published_at >= coalesce(?, now()) - INTERVAL 90 DAY) AS distinct_buyers_90d,
                    count(DISTINCT pdmr_id) FILTER (WHERE is_open_market AND direction < 0
                        AND published_at >= coalesce(?, now()) - INTERVAL 90 DAY) AS distinct_sellers_90d
                FROM insider_transactions WHERE issuer_lei = ? GROUP BY issuer_lei
                """,
                [reference_time, reference_time, reference_time, lei],
            )
            if summary is None:
                raise HTTPException(HTTPStatus.NOT_FOUND, f"No issuer with LEI {lei}")
            summary |= reference if snap.pinned else (
                snap.one(f"SELECT {ENRICHED_COLUMNS} FROM issuers e WHERE e.lei = ?", [lei]) or {}
            )
            monthly = snap.rows(
                """
                SELECT CAST(date_trunc('month', transaction_date) AS DATE) AS month,
                    sum(amount_eur) FILTER (WHERE is_open_market AND direction > 0) AS buy_eur,
                    sum(amount_eur) FILTER (WHERE is_open_market AND direction < 0) AS sell_eur,
                    count(*) FILTER (WHERE is_open_market AND direction > 0) AS buys,
                    count(*) FILTER (WHERE is_open_market AND direction < 0) AS sells
                FROM insider_transactions WHERE issuer_lei = ? AND transaction_date IS NOT NULL
                GROUP BY 1 ORDER BY 1
                """,
                [lei],
            )
            roles = snap.rows(
                "SELECT pdmr_role AS role, count(*) AS transactions, count(DISTINCT pdmr_id) AS people "
                "FROM insider_transactions WHERE issuer_lei = ? GROUP BY 1 ORDER BY 2 DESC, 1",
                [lei],
            )
            recent = snap.rows(
                f"SELECT {TX_COLUMNS} FROM insider_transactions WHERE issuer_lei = ? "
                "ORDER BY published_at DESC NULLS LAST, record_id DESC LIMIT 100",
                [lei],
            )
            detail = IssuerDetail(
                **summary,
                monthly=[MonthPoint(**m) for m in monthly],
                roles=[RoleStat(**r) for r in roles],
                recent=[Transaction(**t) for t in recent],
            )
            if not snap.pinned and (not_modified := _conditional(request, response, snap, live_payload=detail)):
                return not_modified
            return detail

    @app.get("/v1/stats/overview", response_model=Overview, tags=["stats"])
    def overview(request: Request, response: Response) -> Any:
        recent_30 = "published_at >= now() - INTERVAL 30 DAY"
        with read_model.snapshot() as snap:
            totals = snap.one(
                f"""
                SELECT now() AS window_end, count(*) AS transactions, count(DISTINCT issuer_lei) AS issuers,
                    count(DISTINCT jurisdiction) AS countries, count(DISTINCT source) AS sources,
                    max(published_at) AS last_published_at, max(first_seen_at) AS last_ingested_at,
                    count(*) FILTER (WHERE is_open_market AND direction > 0 AND {recent_30}) AS open_market_buys_30d,
                    count(*) FILTER (WHERE is_open_market AND direction < 0 AND {recent_30}) AS open_market_sells_30d,
                    sum(amount_eur) FILTER (WHERE is_open_market AND direction > 0 AND {recent_30}) AS buy_eur_30d,
                    sum(amount_eur) FILTER (WHERE is_open_market AND direction < 0 AND {recent_30}) AS sell_eur_30d,
                    avg(CASE WHEN filing_lag_days > 5 THEN 1.0 ELSE 0.0 END) FILTER (
                        WHERE filing_lag_days IS NOT NULL AND published_at >= now() - INTERVAL 365 DAY
                    ) AS late_share_365d
                FROM insider_transactions
                """
            )
            window_end = totals.pop("window_end")
            by_country = snap.rows(
                """
                SELECT jurisdiction AS country, count(*) AS transactions, count(DISTINCT issuer_lei) AS issuers,
                    avg(CASE WHEN filing_lag_days > 5 THEN 1.0 ELSE 0.0 END)
                        FILTER (WHERE filing_lag_days IS NOT NULL) AS late_share
                FROM insider_transactions GROUP BY 1 ORDER BY 2 DESC, 1
                """
            )
            largest = snap.rows(
                f"SELECT {TX_COLUMNS} FROM insider_transactions WHERE is_open_market AND direction > 0 "
                "AND published_at >= CAST(? AS TIMESTAMPTZ) - INTERVAL 30 DAY "
                "AND amount_eur IS NOT NULL ORDER BY amount_eur DESC, record_id DESC LIMIT 8",
                [window_end],
            )
            latest = snap.rows(
                f"SELECT {TX_COLUMNS} FROM insider_transactions "
                "ORDER BY published_at DESC NULLS LAST, record_id DESC LIMIT 15"
            )
            result = Overview(
                snapshot=snap.version,
                **totals,
                by_country=[CountryStat(**c) for c in by_country],
                largest_buys_30d=[Transaction(**t) for t in largest],
                latest=[Transaction(**t) for t in latest],
            )
            return _conditional(request, response, snap, live_payload=result) or result

    @app.get("/v1/stats/flow", response_model=list[FlowPoint], tags=["stats"])
    def flow(
        request: Request,
        response: Response,
        bucket: Annotated[Literal["day", "week", "month"], Query()] = "week",
        days: Annotated[int, Query(ge=7, le=3660)] = 182,
        country: str | None = None,
    ) -> Any:
        """Open-market insider buying and selling (EUR) per period, by transaction date."""
        where, params = ["is_open_market", "transaction_date >= current_date - CAST(? AS INTEGER)"], [days]
        if country:
            where.append("jurisdiction = ?")
            params.append(country.upper())
        with read_model.snapshot() as snap:
            rows = snap.rows(
                f"""
                SELECT CAST(date_trunc('{bucket}', transaction_date) AS DATE) AS period,
                    sum(amount_eur) FILTER (WHERE direction > 0) AS buy_eur,
                    sum(amount_eur) FILTER (WHERE direction < 0) AS sell_eur,
                    count(*) FILTER (WHERE direction > 0) AS buys,
                    count(*) FILTER (WHERE direction < 0) AS sells
                FROM insider_transactions WHERE {' AND '.join(where)}
                GROUP BY 1 ORDER BY 1
                """,
                params,
            )
            return _conditional(request, response, snap, live_payload=rows) or rows

    def new_filings(position: tuple[datetime, str]) -> list[dict[str, Any]]:
        seen, record = position
        with read_model.snapshot() as snap:
            return snap.rows(
                f"SELECT {TX_COLUMNS} FROM insider_transactions "
                "WHERE first_seen_at > ? OR (first_seen_at = ? AND record_id > ?) "
                "ORDER BY first_seen_at, record_id LIMIT 200",
                [seen, seen, record],
            )

    @app.get(
        "/v1/stream",
        tags=["stream"],
        response_class=StreamingResponse,
        responses={200: {"content": {"text/event-stream": {}}, "description": "`filing` events, newest last"}},
    )
    async def stream(
        request: Request,
        since: Annotated[str | None, Query(description="Resume after this event id")] = None,
    ) -> StreamingResponse:
        start = request.headers.get("last-event-id") or since
        position = _parse_event_id(start) if start else (datetime.now(UTC), "")

        async def events() -> Any:
            nonlocal position
            telemetry.stream_opened()
            try:
                yield "retry: 5000\n\n"
                last_ping = time.monotonic()
                while not await request.is_disconnected():
                    for row in await run_in_threadpool(new_filings, position):
                        position = (row["first_seen_at"], row["id"])
                        event_id = f"{row['first_seen_at'].isoformat()}|{row['id']}"
                        yield f"id: {event_id}\nevent: filing\ndata: {Transaction(**row).model_dump_json()}\n\n"
                        telemetry.stream_event_sent(row["first_seen_at"])
                    if time.monotonic() - last_ping >= 15:
                        yield ": ping\n\n"
                        last_ping = time.monotonic()
                    await asyncio.sleep(stream_poll_seconds)
            finally:
                telemetry.stream_closed()

        return StreamingResponse(
            events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        )

    @app.post(
        "/v1/ask",
        response_model=AskResponse,
        tags=["ai"],
        responses={
            422: {"description": "The question could not be turned into a valid read-only query"},
            502: {"description": "The model provider failed"},
            503: {"description": "Ask the Atlas is not configured on this server"},
        },
    )
    def ask(body: AskRequest) -> Any:
        """Answer a question with a guarded, read-only SQL query over the gold views, the rows it returned
        and a short answer written from those rows. Research data, not investment advice."""
        nonlocal ai_read_model
        try:
            from ..ai.ask import Asker, AskError, AskUnavailable
            from ..ai.guard import SandboxedLake
        except ImportError as exc:
            raise HTTPException(HTTPStatus.SERVICE_UNAVAILABLE, "The ai extra is not installed") from exc
        try:
            client = asker or Asker.from_env()
        except AskUnavailable as exc:
            raise HTTPException(HTTPStatus.SERVICE_UNAVAILABLE, str(exc)) from exc
        ai_read_model = ai_read_model or ReadModel(SandboxedLake(lake))
        with ai_read_model.snapshot() as snap:
            try:
                result = client.ask(snap.cursor, body.question)
            except AskError as exc:
                raise HTTPException(HTTPStatus.UNPROCESSABLE_ENTITY, str(exc)) from exc
            except Exception as exc:
                if type(exc).__module__.startswith("anthropic"):
                    raise HTTPException(HTTPStatus.BAD_GATEWAY, "The model provider failed; try again") from exc
                raise
            return AskResponse(**result.to_dict(), snapshot=snap.version)

    def source_stats() -> list[dict[str, Any]]:
        with read_model.snapshot() as snap:
            return snap.rows(telemetry.SOURCE_STATS_SQL)

    telemetry.configure(app, source_stats)
    return app


def jsonable_errors(exc: RequestValidationError) -> list[dict[str, Any]]:
    return [{"loc": list(e.get("loc", [])), "msg": e.get("msg"), "type": e.get("type")} for e in exc.errors()]


def app_from_env() -> FastAPI:
    """Factory for uvicorn: `uvicorn disclosure_atlas.api.app:app_from_env --factory`."""
    return create_app()
