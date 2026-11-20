"""Atomic, streamed PostgreSQL imports with persistent attempt history."""

import codecs
import hashlib
import logging
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from sqlalchemy import Engine

from app.database import SCHEMA_REVISION
from app.errors import CollectorError
from app.markets import Market
from app.parser import PARSER_VERSION, iter_events
from app.records import MarketEvent
from app.sources import PreparedSource, prepare_source

LOGGER = logging.getLogger(__name__)
COPY_SQL = """COPY market_events (
    archive_id, member_name, row_number, symbol, direction, event_time,
    event_kind, price, volume, sequence_number, order_id, action, trade_id,
    trade_price, instrument_type, open_interest, raw_data
) FROM STDIN"""


class ImportBusy(CollectorError):
    """Another importer owns this logical archive's session lock."""


@dataclass(frozen=True)
class ImportResult:
    archive_id: int
    run_id: int
    status: str
    rows_read: int
    rows_imported: int
    archive_rows: int


def lock_key(market: Market, archive_type: str, trade_date: date) -> int:
    value = f"moex-import:{market.value}:{archive_type}:{trade_date.isoformat()}"
    return int.from_bytes(hashlib.sha256(value.encode("ascii")).digest()[:8], "big", signed=True)


def _one(connection, query, parameters=()):
    with connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute(query, parameters)
        return cursor.fetchone()


def _check_schema(connection) -> None:
    if connection.execute("SELECT to_regclass('alembic_version')").fetchone()[0] is None:
        raise CollectorError("Database schema is not initialized. Run: python -m app init-db")
    versions = connection.execute("SELECT version_num FROM alembic_version").fetchall()
    if versions != [(SCHEMA_REVISION,)]:
        raise CollectorError("Database schema version is unsupported. Run init-db with matching collector code.")


def _start_run(
    connection, source: PreparedSource, market: Market, archive_type: str,
    trade_date: date, options: dict, source_url: str | None,
) -> tuple[int, int, str | None, int]:
    """Commit the attempt before bulk work so its history survives a rollback."""
    with connection.transaction():
        archive = _one(connection, """
            SELECT * FROM archives WHERE market=%s AND archive_type=%s AND trade_date=%s
        """, (market.value, archive_type, trade_date))
        error = None
        if archive is None:
            archive = _one(connection, """
                INSERT INTO archives (
                    market, archive_type, trade_date, filename, source_path, source_url,
                    content_sha256, source_sha256, source_size, parser_version, parse_options
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *
            """, (
                market.value, archive_type, trade_date, source.path.name, str(source.path), source_url,
                source.content_sha256, source.source_sha256, source.source_size,
                PARSER_VERSION, Jsonb(options),
            ))
        archive_id = archive["id"]
        # The session lock was acquired: no other importer can own these runs.
        connection.execute("""
            UPDATE import_runs SET status='interrupted', rows_read=NULL,
                rows_imported=0, finished_at=clock_timestamp(),
                error_type='InterruptedRun', error_message='Previous importer disconnected before finishing.'
            WHERE archive_id=%s AND status='running'
        """, (archive_id,))
        actual_rows = connection.execute(
            "SELECT count(*) FROM market_events WHERE archive_id=%s", (archive_id,),
        ).fetchone()[0]
        if archive["status"] == "completed":
            if archive["content_sha256"] != source.content_sha256:
                error = "A completed dataset with this market/type/date has different source contents; existing rows were preserved."
            elif archive["parser_version"] != PARSER_VERSION or archive["parse_options"] != options:
                error = "The completed dataset used different parsing options/version; existing rows were preserved."
            elif actual_rows != archive["rows_count"]:
                error = "Completed archive row count is inconsistent with stored events; manual review is required."
            status = "failed" if error else "skipped"
        elif actual_rows != 0 or archive["rows_count"] != 0:
            error = "Unfinished archive unexpectedly has committed events; manual review is required."
            status = "failed"
        else:
            status = "running"

        run = _one(connection, """
            INSERT INTO import_runs (
                archive_id, source_path, content_sha256, parser_version, parse_options,
                status, error_type, error_message, finished_at
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,
                CASE WHEN %s = 'running' THEN NULL ELSE clock_timestamp() END)
            RETURNING id
        """, (
            archive_id, str(source.path), source.content_sha256, PARSER_VERSION, Jsonb(options),
            status, "SourceConflict" if error else None, error, status,
        ))
        if status == "running":
            connection.execute("""
                UPDATE archives SET filename=%s, source_path=%s, source_url=%s,
                    content_sha256=%s, source_sha256=%s, source_size=%s,
                    parser_version=%s, parse_options=%s, status='importing',
                    updated_at=clock_timestamp(), completed_at=NULL
                WHERE id=%s
            """, (
                source.path.name, str(source.path), source_url, source.content_sha256,
                source.source_sha256, source.source_size, PARSER_VERSION, Jsonb(options), archive_id,
            ))
    return archive_id, run["id"], error if error else ("skipped" if status == "skipped" else None), actual_rows


def _copy_batch(connection, archive_id: int, batch: list[MarketEvent]) -> None:
    with connection.cursor() as cursor, cursor.copy(COPY_SQL) as copy:
        for event in batch:
            copy.write_row((
                archive_id, event.member_name, event.row_number, event.symbol, event.direction,
                event.event_time, event.event_kind, event.price, event.volume,
                event.sequence_number, event.order_id, event.action, event.trade_id,
                event.trade_price, event.instrument_type, event.open_interest, Jsonb(event.raw_data),
            ))


def _record_failure(connection, archive_id: int, run_id: int, rows_read: int, error: BaseException) -> None:
    status = "interrupted" if isinstance(error, (KeyboardInterrupt, SystemExit)) else "failed"
    if isinstance(error, psycopg.Error):
        # Never persist SQL/parameters or connection strings from an exception.
        message = f"{type(error).__name__}; SQLSTATE={error.sqlstate or 'unknown'}"
        if error.diag.message_primary:
            message += ": " + error.diag.message_primary
    else:
        message = str(error)
    try:
        with connection.transaction():
            updated = connection.execute("""
                UPDATE import_runs SET status=%s, rows_read=%s, rows_imported=0,
                    error_type=%s, error_message=%s, finished_at=clock_timestamp()
                WHERE id=%s AND status='running'
            """, (status, rows_read, type(error).__name__, message[:4096], run_id))
            if updated.rowcount:
                connection.execute("""
                    UPDATE archives SET status=%s, rows_count=0, updated_at=clock_timestamp()
                    WHERE id=%s AND status='importing'
                """, (status, archive_id))
    except Exception:
        # A lost connection cannot journal its own failure. The committed
        # running attempt is reconciled after acquiring the lock on next retry.
        LOGGER.warning("Could not finalize import run %s; retry will reconcile its status.", run_id)


def import_source(
    engine: Engine, path: Path, *, market: Market, archive_type: str, trade_date: date,
    batch_size: int = 5000, encoding: str = "utf-8-sig", delimiter: str | None = None,
    source_url: str | None = None,
) -> ImportResult:
    """Import the complete source atomically; one dataset per market/type/date."""
    if engine.dialect.name != "postgresql":
        raise ValueError("Import requires PostgreSQL.")
    if batch_size < 1:
        raise ValueError("Batch size must be positive.")
    market = Market(market)
    archive_type = archive_type.upper().translate(str.maketrans("АВ", "AB"))
    if archive_type not in ("A", "B"):
        raise ValueError("Archive type must be A or B.")
    if delimiter not in (None, ",", ";", "\t", "|"):
        raise ValueError("Unsupported CSV delimiter.")
    options = {"encoding": codecs.lookup(encoding).name, "delimiter": delimiter}
    key = lock_key(market, archive_type, trade_date)
    with prepare_source(path) as source:
        # SQLAlchemy restores the connection's isolation/autocommit settings
        # when it returns to the pool; the session lock is explicitly released.
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as wrapper:
            connection = wrapper.connection.driver_connection
            _check_schema(connection)
            if not connection.execute("SELECT pg_try_advisory_lock(%s)", (key,)).fetchone()[0]:
                raise ImportBusy("This market/type/date is already being imported; retry after it finishes.")
            try:
                source.verify_unchanged()
                archive_id, run_id, outcome, existing_rows = _start_run(
                    connection, source, market, archive_type, trade_date, options, source_url,
                )
                if outcome == "skipped":
                    return ImportResult(archive_id, run_id, "skipped", 0, 0, existing_rows)
                if outcome:
                    raise CollectorError(f"Import run {run_id}: {outcome}")
                rows_read = 0
                try:
                    with connection.transaction():
                        batch = []
                        for member in source.members:
                            for event in iter_events(
                                member.path, member_name=member.name, market=market,
                                archive_type=archive_type, trade_date=trade_date,
                                encoding=encoding, delimiter=delimiter,
                            ):
                                batch.append(event)
                                rows_read += 1
                                if len(batch) >= batch_size:
                                    _copy_batch(connection, archive_id, batch)
                                    batch.clear()
                                    if rows_read % 50000 == 0:
                                        LOGGER.info("Run %s: read %s records (not committed yet)", run_id, rows_read)
                        if batch:
                            _copy_batch(connection, archive_id, batch)
                        source.verify_unchanged()
                        connection.execute("""
                            UPDATE archives SET status='completed', rows_count=%s,
                                completed_at=clock_timestamp(), updated_at=clock_timestamp()
                            WHERE id=%s
                        """, (rows_read, archive_id))
                        connection.execute("""
                            UPDATE import_runs SET status='completed', rows_read=%s, rows_imported=%s,
                                finished_at=clock_timestamp() WHERE id=%s
                        """, (rows_read, rows_read, run_id))
                except BaseException as error:
                    _record_failure(connection, archive_id, run_id, rows_read, error)
                    raise
                return ImportResult(archive_id, run_id, "completed", rows_read, rows_read, rows_read)
            finally:
                if not connection.closed:
                    try:
                        connection.execute("SELECT pg_advisory_unlock(%s)", (key,)).fetchone()
                    except Exception:
                        # Prevent a possibly locked/failed session returning to the pool.
                        wrapper.invalidate()
