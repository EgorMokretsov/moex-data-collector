"""Real MOEX prefixes plus explicitly synthetic edge cases for normalization."""

import json
import tracemalloc
from datetime import date
from decimal import Decimal
from pathlib import Path

import py7zr
import pytest

from app.cli import main
from app.datasets import iter_dataset
from app.markets import Market
from app.parser import ParseError, iter_events

DAY = date(2024, 10, 1)
HEADER_B = "SECCODE,BUYSELL,TIME,TRADENO,PRICE,VOLUME\n"
ROW_B = "CNYRUB_TOM,B,100000115274,687205918,13.2415,2000\n"
HEADER_A = "NO,SECCODE,BUYSELL,TIME,ORDERNO,ACTION,PRICE,VOLUME,TRADENO,TRADEPRICE\n"
FIXTURES = Path(__file__).parent / "fixtures/moex"


def read(path, market=Market.CURRENCIES, archive_type="B", **kwargs):
    return iter_events(path, market=market, archive_type=archive_type, trade_date=DAY, **kwargs)


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.txt")), ids=lambda p: p.name)
def test_real_cash_prefixes(path):
    market, kind, _ = path.name.split("_", 2)
    events = list(read(path, market=Market(market), archive_type=kind))
    for event in events:
        assert event.symbol == event.raw_data["SECCODE"]
        assert event.price == Decimal(event.raw_data["PRICE"])
        assert event.event_time.date() == DAY
        assert event.event_time.utcoffset().total_seconds() == 10800
        assert event.row_number >= 2


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("derivatives_*.csv")), ids=lambda p: p.name)
def test_real_derivative_prefixes(path):
    _, kind, _ = path.name.split("_", 2)
    events = list(read(path, market=Market.DERIVATIVES, archive_type=kind))
    assert events
    for event in events:
        assert event.symbol == event.raw_data["#SYMBOL"]
        assert event.event_time.utcoffset().total_seconds() == 10800
        assert event.trade_date == DAY
        assert event.row_number >= 2


def test_microseconds_prices_raw_values_and_provenance(tmp_path):
    path = tmp_path / "source.txt"
    path.write_text(HEADER_B + ROW_B, encoding="utf-8")
    event, = read(path)
    assert event.event_time.isoformat() == "2024-10-01T10:00:00.115274+03:00"
    assert event.price == Decimal("13.2415")
    assert event.trade_price == event.price
    assert event.trade_id == 687205918
    assert event.direction == "buy"
    assert event.event_kind == "trade"
    assert event.action is None
    assert event.order_id is None
    assert event.row_number == 2
    assert event.member_name == "source.txt"
    assert event.to_dict()["price"] == "13.2415"
    assert event.raw_data["TIME"] == "100000115274"


def test_real_missing_quote_marker_is_not_zero(tmp_path):
    path = tmp_path / "source.txt"
    # Original Currencies B sample: physical line 30399.
    path.write_text(HEADER_B + "GLDRUBTODTOM,S,100517706504,,-,-\n")
    event, = read(path)
    assert event.event_kind == "best_quote_clear"
    assert event.price is None and event.volume is None
    assert event.raw_data["PRICE"] == "-"


@pytest.mark.parametrize("action,expected", [(0, "order_cancel"), (1, "order_add"), (2, "trade")])
def test_action_semantics_and_market_order_zero_price(tmp_path, action, expected):
    path = tmp_path / "source.txt"
    trade_fields = "999999999999999999,253.4" if action == 2 else ","
    path.write_text(HEADER_A + f"1,GAZP,B,70007875267,77699,{action},0,1000,{trade_fields}\n")
    event, = read(path, archive_type="A")
    assert event.price == Decimal("0")
    assert event.event_time.hour == 7
    assert event.event_time.microsecond == 875267
    assert event.event_kind == expected
    if action == 2:
        assert event.trade_price == Decimal("253.4")
        assert event.trade_id == 999999999999999999


def test_legacy_millisecond_time_uses_trade_date_not_string_length(tmp_path):
    path = tmp_path / "old.txt"
    path.write_text(HEADER_B + "SBER,S,90000001,,96.47,300\n")
    event, = iter_events(path, market=Market.EQUITIES, archive_type="B", trade_date=date(2015, 1, 15))
    assert event.event_time.isoformat() == "2015-01-15T09:00:00.001000+03:00"


def test_unknown_columns_and_original_spacing_are_preserved(tmp_path):
    path = tmp_path / "extra.txt"
    path.write_text(HEADER_B.rstrip() + ',COMMENT\n  CNYRUB_TOM  , b ,100000115274,,13.241500,2000,"a,b"\n')
    event, = read(path)
    assert event.raw_data["SECCODE"] == "  CNYRUB_TOM  "
    assert event.raw_data["COMMENT"] == "a,b"
    assert event.symbol == "CNYRUB_TOM"
    assert event.direction == "buy"
    assert event.to_dict()["price"] == "13.241500"


@pytest.mark.parametrize("separator", [";", "\t", "|"])
def test_separator_detection_and_utf8_bom(tmp_path, separator):
    path = tmp_path / "source.txt"
    path.write_text((HEADER_B + ROW_B).replace(",", separator), encoding="utf-8-sig")
    assert len(list(read(path))) == 1


def test_explicit_cp1251_encoding(tmp_path):
    path = tmp_path / "source.txt"
    path.write_text(HEADER_B.rstrip() + ",NOTE\n" + ROW_B.rstrip() + ",тест\n", encoding="cp1251")
    with pytest.raises(ParseError):
        list(read(path))
    event, = read(path, encoding="cp1251")
    assert event.raw_data["NOTE"] == "тест"


@pytest.mark.parametrize("old,new,field", [
    ("13.2415", "NaN", "PRICE"), ("13.2415", "Infinity", "PRICE"),
    ("2000", "2.5", "VOLUME"), ("2000", "-1", "VOLUME"),
    (",B,", ",X,", "BUYSELL"), ("100000115274", "250000000000", "TIME"),
    ("687205918", "12.5", "TRADENO"), ("CNYRUB_TOM", "", "SECCODE"),
])
def test_invalid_values_fail_with_filename_line_and_field(tmp_path, old, new, field):
    path = tmp_path / "bad.txt"
    path.write_text(HEADER_B + ROW_B.replace(old, new))
    with pytest.raises(ParseError, match=field) as error:
        list(read(path))
    assert error.value.line == 2
    assert error.value.member_name == "bad.txt"


@pytest.mark.parametrize("header,row", [
    ("SECCODE,SECCODE\n", "a,b\n"),
    ("SECCODE,\n", "a,b\n"),
    (HEADER_B, "CNYRUB_TOM,B,100000115274\n"),
    (HEADER_B, ROW_B.rstrip() + ",extra\n"),
    (HEADER_B, '"unterminated\n'),
])
def test_bad_csv_and_headers_fail_loudly(tmp_path, header, row):
    path = tmp_path / "bad.txt"
    path.write_text(header + row)
    with pytest.raises(ParseError):
        list(read(path))


def test_type_a_cannot_silently_be_parsed_as_b(tmp_path):
    path = tmp_path / "source.txt"
    path.write_text(HEADER_A)
    with pytest.raises(ParseError, match="type A"):
        list(read(path))


def test_streaming_yields_valid_record_before_reading_later_error(tmp_path):
    path = tmp_path / "source.txt"
    path.write_text(HEADER_B + ROW_B + ROW_B.replace("2000", "bad"))
    events = read(path)
    assert next(events).volume == 2000
    with pytest.raises(ParseError) as error:
        next(events)
    assert error.value.line == 3


@pytest.mark.parametrize("text", ["", "\n", HEADER_B])
def test_empty_and_header_only_sources(tmp_path, text):
    path = tmp_path / "empty.txt"
    path.write_text(text)
    assert list(read(path)) == []


def test_derivative_specification_synthetic_edge_cases(tmp_path):
    # Synthetic rows using the documented schema; real source prefixes tested separately.
    path = tmp_path / "ord.txt"
    path.write_text(
        "#SYMBOL,SYSTEM,TYPE,MOMENT,ID,ACTION,PRICE,VOLUME,ID_DEAL,PRICE_DEAL\n"
        "SiZ4,F,S,20240930235959999,9007199254740993,2,-1.25000,3,22,-1.25000\n"
    )
    event, = read(path, market=Market.DERIVATIVES, archive_type="A")
    assert event.event_time.isoformat() == "2024-09-30T23:59:59.999000+03:00"
    assert event.trade_date == DAY  # Trading day and calendar day remain separate.
    assert event.order_id == 9007199254740993
    assert event.price == Decimal("-1.25000")
    assert event.instrument_type == "F"
    assert "#SYMBOL" in event.raw_data


def test_derivative_deals_supplement_has_optional_side_and_open_interest(tmp_path):
    path = tmp_path / "deals.csv"
    path.write_text(
        "SYMBOL,SYSTEM,MOMENT,ID_DEAL,PRICE_DEAL,VOLUME,OPEN_POS\n"
        "SiZ4,F,20241001100000123,42,95000,2,100\n"
    )
    event, = read(path, market=Market.DERIVATIVES)
    assert event.direction is None
    assert event.event_kind == "trade"
    assert event.trade_price == event.price
    assert event.open_interest == 100


def test_nested_archive_streaming_preserves_member_path(tmp_path):
    text = tmp_path / "source.txt"
    text.write_text(HEADER_B + ROW_B)
    inner = tmp_path / "inner.7z"
    with py7zr.SevenZipFile(inner, "w") as archive:
        archive.write(text, "source.txt")
    outer = tmp_path / "outer.7z"
    with py7zr.SevenZipFile(outer, "w") as archive:
        archive.write(inner, "inner.7z")
    event, = iter_dataset(outer, market=Market.CURRENCIES, archive_type="B", trade_date=DAY)
    assert event.member_name == "outer.7z!/inner.7z!/source.txt"


def test_cli_preview_export_validation_and_error_cleanup(tmp_path, capsys):
    path = tmp_path / "source.txt"
    path.write_text(HEADER_B + ROW_B * 6)
    arguments = ["parse", str(path), "--market", "currencies", "--date", "2024-10-01", "--type", "B"]
    assert main(arguments) == 0
    assert len(capsys.readouterr().out.splitlines()) == 5
    assert main(arguments + ["--validate-only"]) == 0
    assert json.loads(capsys.readouterr().out)["records"] == 6
    output = tmp_path / "output.jsonl"
    assert main(arguments + ["--output", str(output)]) == 0
    assert len(output.read_text().splitlines()) == 6
    assert main(arguments + ["--output", str(output)]) == 1  # Never overwrite.
    assert json.loads(output.read_text().splitlines()[0])["price"] == "13.2415"
    path.write_text(HEADER_B + ROW_B + "bad,row\n")
    bad_output = tmp_path / "bad.jsonl"
    assert main(arguments + ["--output", str(bad_output)]) == 1
    assert not bad_output.exists()
    assert not list(tmp_path.glob("*.part"))


def test_cli_preview_does_not_read_invalid_following_row(tmp_path, capsys):
    path = tmp_path / "source.txt"
    path.write_text(HEADER_B + ROW_B + "bad,row\n")
    assert main(["parse", str(path), "--market", "currencies", "--date", "2024-10-01",
                 "--type", "B", "--limit", "1"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 1


def test_reading_many_rows_keeps_memory_bounded(tmp_path):
    path = tmp_path / "large.txt"
    with path.open("w") as output:
        output.write(HEADER_B)
        for _ in range(10000):
            output.write(ROW_B)
    tracemalloc.start()
    try:
        assert sum(1 for _ in read(path)) == 10000
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 2 * 1024 * 1024  # A list of all raw/normalized rows exceeds this.


def test_unknown_encoding_and_missing_required_a_values(tmp_path):
    path = tmp_path / "source.txt"
    path.write_text(HEADER_B + ROW_B)
    with pytest.raises(ParseError, match="encoding"):
        list(read(path, encoding="not-an-encoding"))
    path.write_text(HEADER_A + ",GAZP,B,100000001000,1,1,0,10,,\n")
    with pytest.raises(ParseError, match="NO"):
        list(read(path, archive_type="A"))


def test_real_derivative_b_column_alias_for_trade(tmp_path):
    path = tmp_path / "tick.csv"
    path.write_text(
        "#SYMBOL,SYSTEM,TYPE,MOMENT,DEAL_ID,PRICE,VOLUME\n"
        "SiZ4,F,B,20241001100000123,2012576796792324097,95315.00000,2\n"
    )
    event, = read(path, market=Market.DERIVATIVES)
    assert event.trade_id == 2012576796792324097
    assert event.event_kind == "trade"
    assert event.trade_price == Decimal("95315.00000")
    assert "DEAL_ID" in event.raw_data
    assert "ID_DEAL" not in event.raw_data


def test_conflicting_aliases_and_source_date_are_rejected(tmp_path):
    path = tmp_path / "tick.csv"
    path.write_text("#SYMBOL,SYSTEM,TYPE,MOMENT,DEAL_ID,ID_DEAL,PRICE,VOLUME\n")
    with pytest.raises(ParseError, match="duplicate"):
        list(read(path, market=Market.DERIVATIVES))
    dated = tmp_path / "OrderLog20241002.txt"
    dated.write_text(HEADER_B + ROW_B)
    with pytest.raises(ParseError, match="Trading date"):
        list(read(dated))
