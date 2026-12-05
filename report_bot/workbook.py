"""Turn a collector report into a small Excel summary."""

from collections import Counter, defaultdict
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

MARKET_NAMES = {
    "equities": "Акции",
    "bonds": "Облигации",
    "currencies": "Валюты",
    "derivatives": "Срочный рынок",
}
EVENT_COLUMNS = {
    "order_add": "Добавление заявки",
    "order_cancel": "Отмена заявки",
    "trade": "Запись о сделке",
    "best_quote": "Лучшая котировка",
    "best_quote_clear": "Снятие котировки",
}


def build_workbook(summary: dict) -> bytes:
    archive = summary["archive"]
    instrument_counts = defaultdict(Counter)
    for event_count in summary["rows"]:
        instrument_counts[event_count["symbol"]][event_count["event_kind"]] += event_count["records"]

    book = Workbook()
    sheet = book.active
    sheet.title = "Сводка MOEX"
    sheet.append(["Сводка биржевых событий"])
    sheet["A1"].font = Font(size=16, bold=True, color="18324E")
    sheet.append(["Рынок", MARKET_NAMES[archive["market"]], "Торговый день",
                  archive["trade_date"], "Тип архива", archive["archive_type"]])
    sheet.append(["Записей в архиве", archive["rows_count"]])
    sheet.append([])
    sheet.append(["Инструмент", *EVENT_COLUMNS.values(), "Всего записей"])
    for cell in sheet[5]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill(fill_type="solid", fgColor="18324E")
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    sheet.row_dimensions[5].height = 30

    totals = Counter()
    for symbol, counts in sorted(instrument_counts.items()):
        sheet.append([symbol, *(counts[kind] for kind in EVENT_COLUMNS), counts.total()])
        # A symbol from a raw feed is text even if it starts with '='.
        sheet.cell(row=sheet.max_row, column=1).data_type = "s"
        totals.update(counts)
    sheet.auto_filter.ref = f"A5:G{sheet.max_row}"
    sheet.append(["Итого по отчёту", *(totals[kind] for kind in EVENT_COLUMNS), totals.total()])
    for cell in sheet[sheet.max_row]:
        cell.font = Font(bold=True, color="18324E")
        cell.fill = PatternFill(fill_type="solid", fgColor="E7EFF7")
    for row in sheet.iter_rows(min_row=6, min_col=2, max_col=7):
        for cell in row:
            cell.number_format = "#,##0"
    sheet.freeze_panes = "B6"
    for column, width in zip("ABCDEFG", (32, 22, 21, 21, 21, 21, 19), strict=True):
        sheet.column_dimensions[column].width = width
    with BytesIO() as output:
        book.save(output)
        return output.getvalue()
