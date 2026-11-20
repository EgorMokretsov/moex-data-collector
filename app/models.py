"""PostgreSQL models for source archives, atomic imports and market events."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger, CheckConstraint, Date, DateTime, ForeignKey, Identity, Index,
    Integer, Numeric, String, Text, UniqueConstraint, func, text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Common SQLAlchemy base for future database models."""


class Archive(Base):
    __tablename__ = "archives"
    __table_args__ = (
        UniqueConstraint("market", "archive_type", "trade_date", name="uq_archives_dataset"),
        CheckConstraint("market IN ('equities','bonds','currencies','derivatives')", name="ck_archives_market"),
        CheckConstraint("archive_type IN ('A','B')", name="ck_archives_type"),
        CheckConstraint("status IN ('pending','importing','completed','failed','interrupted')", name="ck_archives_status"),
        CheckConstraint("rows_count >= 0 AND source_size >= 0", name="ck_archives_counts"),
        Index("ix_archives_trade_date", "trade_date"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    market: Mapped[str] = mapped_column(String(20))
    archive_type: Mapped[str] = mapped_column(String(1))
    trade_date: Mapped[date] = mapped_column(Date)
    filename: Mapped[str] = mapped_column(Text)
    source_path: Mapped[str] = mapped_column(Text)
    source_url: Mapped[str | None] = mapped_column(Text)
    content_sha256: Mapped[str] = mapped_column(String(64))
    source_sha256: Mapped[str | None] = mapped_column(String(64))
    source_size: Mapped[int] = mapped_column(BigInteger)
    parser_version: Mapped[str] = mapped_column(String(20))
    parse_options: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(12), server_default="pending")
    rows_count: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.clock_timestamp())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.clock_timestamp())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ImportRun(Base):
    __tablename__ = "import_runs"
    __table_args__ = (
        CheckConstraint("status IN ('running','completed','skipped','failed','interrupted')", name="ck_import_runs_status"),
        CheckConstraint("rows_imported >= 0 AND (rows_read IS NULL OR rows_read >= 0)", name="ck_import_runs_counts"),
        Index("ix_import_runs_archive_started", "archive_id", "started_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    archive_id: Mapped[int] = mapped_column(ForeignKey("archives.id", ondelete="RESTRICT"))
    source_path: Mapped[str] = mapped_column(Text)
    content_sha256: Mapped[str] = mapped_column(String(64))
    parser_version: Mapped[str] = mapped_column(String(20))
    parse_options: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(12))
    rows_read: Mapped[int | None] = mapped_column(BigInteger, server_default=text("0"))
    rows_imported: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    error_type: Mapped[str | None] = mapped_column(String(100))
    error_message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.clock_timestamp())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MarketEvent(Base):
    __tablename__ = "market_events"
    __table_args__ = (
        UniqueConstraint("archive_id", "member_name", "row_number", name="uq_market_events_source_row"),
        CheckConstraint("row_number > 0", name="ck_market_events_row"),
        CheckConstraint("direction IS NULL OR direction IN ('buy','sell')", name="ck_market_events_direction"),
        CheckConstraint("action IS NULL OR action IN (0,1,2)", name="ck_market_events_action"),
        CheckConstraint("event_kind IN ('order_add','order_cancel','trade','best_quote','best_quote_clear')", name="ck_market_events_kind"),
        CheckConstraint("volume IS NULL OR volume >= 0", name="ck_market_events_volume"),
        CheckConstraint(
            "(event_kind = 'best_quote_clear' AND price IS NULL AND volume IS NULL) OR "
            "(event_kind <> 'best_quote_clear' AND price IS NOT NULL AND volume IS NOT NULL)",
            name="ck_market_events_quote_values",
        ),
        Index("ix_market_events_symbol_time", "symbol", "event_time"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    archive_id: Mapped[int] = mapped_column(ForeignKey("archives.id", ondelete="RESTRICT"))
    member_name: Mapped[str] = mapped_column(Text)
    row_number: Mapped[int] = mapped_column(BigInteger)
    symbol: Mapped[str] = mapped_column(Text)
    direction: Mapped[str | None] = mapped_column(String(4))
    event_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    event_kind: Mapped[str] = mapped_column(String(20))
    price: Mapped[Decimal | None] = mapped_column(Numeric())
    volume: Mapped[Decimal | None] = mapped_column(Numeric(38, 0))
    sequence_number: Mapped[Decimal | None] = mapped_column(Numeric(38, 0))
    order_id: Mapped[Decimal | None] = mapped_column(Numeric(38, 0))
    action: Mapped[int | None] = mapped_column(Integer)
    trade_id: Mapped[Decimal | None] = mapped_column(Numeric(38, 0))
    trade_price: Mapped[Decimal | None] = mapped_column(Numeric())
    instrument_type: Mapped[str | None] = mapped_column(String(1))
    open_interest: Mapped[Decimal | None] = mapped_column(Numeric(38, 0))
    raw_data: Mapped[dict[str, str]] = mapped_column(JSONB)
