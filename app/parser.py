"""Strict, streaming normalization of MOEX OrderLog text files."""

import codecs
import csv
import re
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from app.errors import CollectorError
from app.markets import Market
from app.records import MarketEvent

MOSCOW = ZoneInfo("Europe/Moscow")
PARSER_VERSION = "1"
ACTION_KINDS = {0: "order_cancel", 1: "order_add", 2: "trade"}
INTEGER = re.compile(r"[0-9]+", re.ASCII)
DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)", re.ASCII)
CASH_B = {"SECCODE", "BUYSELL", "TIME", "TRADENO", "PRICE", "VOLUME"}
CASH_A = CASH_B | {"NO", "ORDERNO", "ACTION", "TRADEPRICE"}
DERIVATIVE_B = {"SYMBOL", "SYSTEM", "TYPE", "MOMENT", "ID_DEAL", "PRICE", "VOLUME"}
DERIVATIVE_A = DERIVATIVE_B | {"ID", "ACTION", "PRICE_DEAL"}
DEALS = {"SYMBOL", "SYSTEM", "MOMENT", "ID_DEAL", "PRICE_DEAL", "VOLUME", "OPEN_POS"}
SOURCE_DATE = re.compile(r"^(?:OrderLog_?)?([0-9]{8})(?:[_.])", re.IGNORECASE)


class ParseError(CollectorError):
    """A malformed source row, with filename, physical line and field context."""

    def __init__(self, member_name: str, line: int, message: str):
        self.member_name = member_name
        self.line = line
        super().__init__(f"{member_name}: line {line}: {message}")


def _canonical(name: str) -> str:
    name = name.strip().lstrip("#").upper()
    # Actual derivatives B samples use DEAL_ID; specs and deals use ID_DEAL.
    return "ID_DEAL" if name == "DEAL_ID" else name


def _schema(columns: set[str], market: Market, archive_type: str) -> str:
    if market == Market.DERIVATIVES:
        if DEALS <= columns and "TYPE" not in columns and "ACTION" not in columns:
            return "deals"
        required = DERIVATIVE_A if archive_type == "A" else DERIVATIVE_B
    else:
        required = CASH_A if archive_type == "A" else CASH_B
    missing = required - columns
    if missing:
        raise ValueError(f"Missing required columns for {market.value}/{archive_type}: {', '.join(sorted(missing))}")
    if archive_type == "B" and "ACTION" in columns:
        raise ValueError("Header describes type A but type B was requested.")
    return "orders"


def _integer(raw: dict[str, str], field: str, *, optional: bool = False) -> int | None:
    text = raw.get(field, "").strip()
    if optional and not text:
        return None
    if not INTEGER.fullmatch(text):
        raise ValueError(f"{field}: expected a nonnegative integer, got {text[:80]!r}")
    return int(text)


def _decimal(raw: dict[str, str], field: str, *, optional: bool = False) -> Decimal | None:
    text = raw.get(field, "").strip()
    if optional and not text:
        return None
    if not DECIMAL.fullmatch(text):
        raise ValueError(f"{field}: expected a finite decimal, got {text[:80]!r}")
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"{field}: invalid decimal {text[:80]!r}") from exc


def _timestamp(raw: dict[str, str], market: Market, trade_date: date) -> datetime:
    if market == Market.DERIVATIVES:
        field = "MOMENT"
        value = raw[field].strip()
        if len(value) not in (17, 20) or not INTEGER.fullmatch(value):
            raise ValueError("MOMENT: expected YYYYMMDDHHMMSSmmm or YYYYMMDDHHMMSSffffff")
        try:
            day = datetime.strptime(value[:8], "%Y%m%d").date()
        except ValueError as exc:
            raise ValueError(f"MOMENT: invalid calendar date {value[:8]!r}") from exc
        clock = value[8:]
    else:
        field = "TIME"
        value = raw[field].strip()
        precision = 6 if trade_date >= date(2016, 3, 1) else 3
        if not INTEGER.fullmatch(value) or len(value) > 6 + precision:
            raise ValueError(f"TIME: expected HHMMSS with {precision} fractional digits")
        day = trade_date
        # MOEX stores times as integers: the leading zero of 07:00 can be absent.
        clock = value.zfill(6 + precision)
    try:
        return datetime(
            day.year, day.month, day.day, int(clock[:2]), int(clock[2:4]),
            int(clock[4:6]), int(clock[6:].ljust(6, "0")), tzinfo=MOSCOW,
        )
    except ValueError as exc:
        raise ValueError(f"{field}: invalid calendar/time value {value[:80]!r}") from exc


def _normalize(
    raw: dict[str, str], *, market: Market, archive_type: str, trade_date: date,
    member_name: str, row_number: int, schema: str,
) -> MarketEvent:
    values = {_canonical(key): value for key, value in raw.items()}
    derivative = market == Market.DERIVATIVES
    symbol_field = "SYMBOL" if derivative else "SECCODE"
    symbol = values[symbol_field].strip()
    if not symbol:
        raise ValueError(f"{symbol_field}: empty instrument code")
    side_field = "DIRECTION" if schema == "deals" else "TYPE" if derivative else "BUYSELL"
    side = values.get(side_field, "").strip().upper()
    if side not in (("", "B", "S") if schema == "deals" else ("B", "S")):
        raise ValueError(f"{side_field}: expected B or S, got {side[:80]!r}")
    instrument_type = values["SYSTEM"].strip().upper() if derivative else None
    if derivative and instrument_type not in ("F", "C", "P", "S"):
        raise ValueError(f"SYSTEM: unknown instrument type {instrument_type!r}")
    trade_id = _integer(values, "ID_DEAL" if derivative else "TRADENO", optional=True)
    action = _integer(values, "ACTION") if archive_type == "A" and schema != "deals" else None
    if action is not None and action not in ACTION_KINDS:
        raise ValueError(f"ACTION: unknown event code {action}")
    event_kind = "trade" if schema == "deals" or trade_id is not None else "best_quote"
    if action is not None:
        event_kind = ACTION_KINDS[action]
    price_field = "PRICE_DEAL" if schema == "deals" else "PRICE"
    cleared_quote = (
        archive_type == "B" and schema != "deals" and trade_id is None
        and values["PRICE"].strip() == "-" and values["VOLUME"].strip() == "-"
    )
    if cleared_quote:
        event_kind = "best_quote_clear"
    price = None if cleared_quote else _decimal(values, price_field)
    trade_price = (
        price if schema == "deals" or (archive_type == "B" and trade_id is not None)
        else _decimal(values, "PRICE_DEAL" if derivative else "TRADEPRICE", optional=True)
    )
    if event_kind == "trade" and (trade_id is None or trade_price is None):
        raise ValueError("Trade event requires a trade ID and trade price.")
    return MarketEvent(
        market=market, archive_type=archive_type, trade_date=trade_date,
        member_name=member_name, row_number=row_number, symbol=symbol,
        direction={"B": "buy", "S": "sell"}.get(side),
        event_time=_timestamp(values, market, trade_date), event_kind=event_kind,
        price=price, volume=None if cleared_quote else _integer(values, "VOLUME"),
        sequence_number=_integer(values, "NO", optional=derivative or archive_type != "A"),
        order_id=_integer(
            values, "ID" if derivative else "ORDERNO",
            optional=archive_type != "A" or schema == "deals",
        ),
        action=action, trade_id=trade_id, trade_price=trade_price,
        instrument_type=instrument_type,
        open_interest=_integer(values, "OPEN_POS", optional=True), raw_data=raw,
    )


def iter_events(
    path: Path, *, market: Market, archive_type: str, trade_date: date,
    encoding: str = "utf-8-sig", delimiter: str | None = None,
    member_name: str | None = None,
) -> Iterator[MarketEvent]:
    """Yield one event at a time; fail at the first invalid row without skipping it.

    Empty files and header-only files yield zero records (both occur in MOEX
    Bonds samples). Unknown columns and original cell strings are retained.
    row_number is the final physical line of the CSV record, including header.
    """
    path = Path(path)
    market = Market(market)
    archive_type = archive_type.upper().translate(str.maketrans("АВ", "AB"))
    if archive_type not in ("A", "B"):
        raise ValueError("Archive type must be A or B.")
    if delimiter is not None and delimiter not in (",", ";", "\t", "|"):
        raise ValueError("Delimiter must be comma, semicolon, tab or pipe.")
    source_name = member_name or path.name
    line_number = 1
    reader = None
    try:
        date_match = SOURCE_DATE.match(path.name)
        if date_match and date_match[1] != trade_date.strftime("%Y%m%d"):
            raise ValueError("Trading date does not match the date in the source filename.")
        try:
            codecs.lookup(encoding)
        except LookupError as exc:
            raise ValueError(f"Unknown input encoding: {encoding!r}") from exc
        with path.open("r", encoding=encoding, errors="strict", newline="") as source:
            # Inspect only the first nonblank line, then rewind for csv.reader.
            for header_line in source:
                if header_line.strip():
                    break
            else:
                return
            if delimiter is None:
                delimiter = max((",", ";", "\t", "|"), key=header_line.count)
            source.seek(0)
            reader = csv.reader(source, delimiter=delimiter, strict=True)
            header = next(row for row in reader if any(cell.strip() for cell in row))
            line_number = reader.line_num
            canonical = [_canonical(name) for name in header]
            if any(not name for name in canonical) or len(set(canonical)) != len(canonical):
                raise ValueError("Header contains empty or duplicate field names.")
            schema = _schema(set(canonical), market, archive_type)
            for cells in reader:
                line_number = reader.line_num
                if not cells or not any(cell.strip() for cell in cells):
                    continue
                if len(cells) != len(header):
                    raise ValueError(f"Expected {len(header)} columns, got {len(cells)}.")
                yield _normalize(
                    dict(zip(header, cells, strict=True)), market=market,
                    archive_type=archive_type, trade_date=trade_date,
                    member_name=source_name, row_number=line_number, schema=schema,
                )
    except (ValueError, UnicodeError, csv.Error) as exc:
        if reader is not None:
            line_number = max(line_number, reader.line_num)
        raise ParseError(source_name, line_number, str(exc)) from exc
