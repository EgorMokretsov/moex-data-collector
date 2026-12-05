"""Accept report requests in private Telegram chats."""

from asyncio import to_thread
from datetime import date

import httpx
from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from report_bot.workbook import MARKET_NAMES, build_workbook

USAGE = (
    "Отправь /report, чтобы выбрать загруженный архив.\n"
    "Можно указать рынок, дату, тип архива и код инструмента.\n"
    "Пример: /report currencies 2024-10-01 B CNYRUB_TOM"
)
NO_ACCESS = "Отчёты доступны настроенному пользователю. Команда /id покажет твой Telegram ID."


class ReportError(Exception):
    """A message about an unavailable archive or API, safe to show in the chat."""


async def api_get(api: httpx.AsyncClient, path: str, **filters):
    try:
        response = await api.get(path, params=filters)
        if response.status_code == 404:
            raise ReportError("Этот архив пока недоступен. Команда /report покажет загруженные архивы.")
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError) as error:
        raise ReportError("Не удалось получить данные. Проверь, что API ИС №1 запущен.") from error


def parse_filters(args: str) -> tuple[dict[str, str], str | None]:
    parts = args.split()
    if len(parts) not in (3, 4):
        raise ValueError(USAGE)
    market, day, archive_type = parts[:3]
    archive_type = archive_type.upper().translate(str.maketrans("АВ", "AB"))
    if market not in MARKET_NAMES or archive_type not in ("A", "B"):
        raise ValueError(USAGE)
    try:
        trade_date = date.fromisoformat(day).isoformat()
    except ValueError:
        raise ValueError("Укажи дату в формате ГГГГ-ММ-ДД.\n" + USAGE) from None
    symbol = parts[3] if len(parts) == 4 else None
    if symbol and len(symbol) > 128:
        raise ValueError("Код инструмента слишком длинный.")
    return {"market": market, "trade_date": trade_date, "archive_type": archive_type}, symbol


async def send_report(message: Message, api: httpx.AsyncClient, archive_id: int, symbol: str | None = None):
    filters = {"symbol": symbol} if symbol is not None else {}
    summary = await api_get(api, f"/archives/{archive_id}/summary", **filters)
    if not summary["rows"]:
        await message.answer("Для выбранных параметров нет событий.")
        return
    archive = summary["archive"]
    data = await to_thread(build_workbook, summary)
    name = f"moex_{archive['market']}_{archive['trade_date']}_{archive['archive_type']}.xlsx"
    total = sum(row["records"] for row in summary["rows"])
    await message.answer_document(
        BufferedInputFile(data, filename=name),
        caption=f"Записей в отчёте: {total:,}".replace(",", " "),
    )


def create_router(allowed_user_id: int | None) -> Router:
    router = Router()
    private_chat = F.chat.type == ChatType.PRIVATE

    @router.message(private_chat, Command("start", "help"))
    async def help_command(message: Message):
        user = message.from_user
        await message.answer(USAGE if user and user.id == allowed_user_id else NO_ACCESS)

    @router.message(private_chat, Command("id"))
    async def show_id(message: Message):
        if message.from_user:
            await message.answer(f"Твой Telegram ID: {message.from_user.id}")

    @router.message(private_chat, Command("report"))
    async def report_command(message: Message, command: CommandObject, api: httpx.AsyncClient):
        if message.from_user is None or message.from_user.id != allowed_user_id:
            await message.answer(NO_ACCESS)
            return
        try:
            if command.args:
                filters, symbol = parse_filters(command.args)
                archives = await api_get(api, "/archives", limit=1, **filters)
                if not archives:
                    await message.answer("Архив за эту дату ещё не загружен. Список доступных архивов — /report.")
                    return
                await send_report(message, api, archives[0]["id"], symbol)
                return

            archives = await api_get(api, "/archives", limit=10)
            if not archives:
                await message.answer("В БД пока нет завершённых импортов.")
                return
            buttons = [
                [InlineKeyboardButton(
                    text=f"{MARKET_NAMES[item['market']]} · {item['trade_date']} · {item['archive_type']}",
                    callback_data=f"report:{item['id']}",
                )]
                for item in archives
            ]
            await message.answer("Выбери архив для отчёта.", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
        except (ReportError, ValueError) as error:
            await message.answer(str(error))

    @router.callback_query(F.data.regexp(r"^report:[1-9][0-9]{0,18}$"))
    async def choose_archive(callback: CallbackQuery, api: httpx.AsyncClient):
        message = callback.message
        if (
            callback.from_user.id != allowed_user_id
            or not isinstance(message, Message)
            or message.chat.type != ChatType.PRIVATE
        ):
            await callback.answer("Доступ к отчётам ограничен.", show_alert=True)
            return
        await callback.answer()
        try:
            await send_report(message, api, int(callback.data.split(":", 1)[1]))
        except ReportError as error:
            await message.answer(str(error))

    return router
