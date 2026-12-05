"""Read completed archives and report counts over HTTP for IS No. 2."""

import logging
import os
from contextlib import asynccontextmanager
from datetime import date
from typing import Annotated, Literal

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError

from app.config import PROJECT_ROOT
from app.markets import Market
from app.models import Archive, MarketEvent

LOGGER = logging.getLogger(__name__)
ArchiveType = Literal["A", "B"]
COMPLETED_ARCHIVES = select(
    Archive.id, Archive.market, Archive.trade_date, Archive.archive_type, Archive.rows_count,
).where(Archive.status == "completed")


class ArchiveInfo(BaseModel):
    id: int
    market: Market
    trade_date: date
    archive_type: ArchiveType
    rows_count: int


class EventCount(BaseModel):
    symbol: str
    event_kind: str
    records: int


class ArchiveSummary(BaseModel):
    archive: ArchiveInfo
    rows: list[EventCount]


def create_app(database_url: str | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(api: FastAPI):
        load_dotenv(PROJECT_ROOT / ".env")
        connection_string = database_url or os.getenv("REPORT_DATABASE_URL")
        if not connection_string:
            raise RuntimeError("Run python -m scripts.setup_report_reader to configure REPORT_DATABASE_URL.")
        try:
            url = make_url(connection_string)
        except ArgumentError:
            raise RuntimeError("REPORT_DATABASE_URL in .env must be a PostgreSQL connection URL.") from None
        if url.drivername != "postgresql+psycopg":
            raise RuntimeError("REPORT_DATABASE_URL must use postgresql+psycopg.")
        engine = create_engine(
            url,
            pool_pre_ping=True,
            hide_parameters=True,
            connect_args={
                "connect_timeout": 5,
                "options": "-c default_transaction_read_only=on -c statement_timeout=30000",
            },
        )
        api.state.engine = engine
        try:
            yield
        finally:
            engine.dispose()

    api = FastAPI(title="MOEX Collector Reports API", lifespan=lifespan)

    @api.exception_handler(SQLAlchemyError)
    async def database_unavailable(_request: Request, error: SQLAlchemyError) -> JSONResponse:
        LOGGER.warning("Reading report data failed (%s). Check REPORT_DATABASE_URL and PostgreSQL.",
                       type(error).__name__)
        return JSONResponse(status_code=503, content={"detail": "Report database unavailable"})

    @api.get("/health")
    def health(request: Request) -> dict[str, str]:
        with request.app.state.engine.connect() as connection:
            connection.execute(COMPLETED_ARCHIVES.limit(0))
            connection.execute(select(MarketEvent.id).limit(0))
        return {"status": "ok"}

    @api.get("/archives", response_model=list[ArchiveInfo])
    def list_archives(
        request: Request,
        market: Market | None = None,
        trade_date: date | None = None,
        archive_type: ArchiveType | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 10,
    ):
        query = COMPLETED_ARCHIVES
        if market is not None:
            query = query.where(Archive.market == market.value)
        if trade_date is not None:
            query = query.where(Archive.trade_date == trade_date)
        if archive_type is not None:
            query = query.where(Archive.archive_type == archive_type)
        with request.app.state.engine.connect() as connection:
            return connection.execute(
                query.order_by(Archive.trade_date.desc(), Archive.id.desc()).limit(limit)
            ).mappings().all()

    @api.get("/archives/{archive_id}/summary", response_model=ArchiveSummary)
    def archive_summary(
        request: Request,
        archive_id: Annotated[int, Path(ge=1, le=2**63 - 1)],
        symbol: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
    ):
        with request.app.state.engine.connect() as connection:
            archive = connection.execute(
                COMPLETED_ARCHIVES.where(Archive.id == archive_id)
            ).mappings().one_or_none()
            if archive is None:
                raise HTTPException(status_code=404, detail="Completed archive not found")
            query = select(
                MarketEvent.symbol, MarketEvent.event_kind, func.count().label("records"),
            ).where(MarketEvent.archive_id == archive_id)
            if symbol is not None:
                query = query.where(MarketEvent.symbol == symbol)
            rows = connection.execute(
                query.group_by(MarketEvent.symbol, MarketEvent.event_kind)
                .order_by(MarketEvent.symbol, MarketEvent.event_kind)
            ).mappings().all()
        return {"archive": archive, "rows": rows}

    return api


app = create_app()
