"""Typed records shared by streaming parsers and future database importers."""

from dataclasses import dataclass, fields
from datetime import date, datetime
from decimal import Decimal

from app.markets import Market


@dataclass(frozen=True, slots=True)
class MarketEvent:
    """One source row. Prices retain decimal precision; source values stay intact."""

    market: Market
    archive_type: str
    trade_date: date
    member_name: str
    row_number: int
    symbol: str
    direction: str | None
    event_time: datetime
    event_kind: str
    price: Decimal | None
    volume: int | None
    sequence_number: int | None
    order_id: int | None
    action: int | None
    trade_id: int | None
    trade_price: Decimal | None
    instrument_type: str | None
    open_interest: int | None
    raw_data: dict[str, str]

    def to_dict(self) -> dict:
        """Return JSON-safe values; decimal prices are strings, never floats."""
        result = {}
        for field in fields(self):
            value = getattr(self, field.name)
            if isinstance(value, (date, datetime)):
                value = value.isoformat()
            elif isinstance(value, Decimal):
                value = format(value, "f")
            result[field.name] = value
        return result
