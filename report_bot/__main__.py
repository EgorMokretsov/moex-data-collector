"""Run the Telegram interface as a separate process from the collector API."""

import asyncio
import logging
import os
from pathlib import Path

import httpx
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError
from aiogram.utils.token import TokenValidationError
from dotenv import load_dotenv

from report_bot.handlers import create_router


async def run_bot(token: str, api_url: str, user_id: int | None):
    dispatcher = Dispatcher()
    dispatcher.include_router(create_router(user_id))
    async with httpx.AsyncClient(base_url=api_url, timeout=40, trust_env=False) as api:
        async with Bot(token).context() as bot:
            await dispatcher.start_polling(
                bot, api=api, allowed_updates=dispatcher.resolve_used_update_types(), close_bot_session=False,
            )


def main() -> int:
    load_dotenv(Path(__file__).with_name(".env"))
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("Укажи TELEGRAM_BOT_TOKEN в report_bot/.env.")
        return 2
    api_url = os.getenv("COLLECTOR_API_URL", "http://127.0.0.1:8000").strip()
    user = os.getenv("TELEGRAM_USER_ID", "").strip()
    try:
        user_id = int(user) if user else None
        if user_id is not None and user_id <= 0:
            raise ValueError
    except ValueError:
        print("TELEGRAM_USER_ID должен быть положительным числом из команды /id.")
        return 2
    try:
        url = httpx.URL(api_url)
    except httpx.InvalidURL:
        print("Проверь COLLECTOR_API_URL в report_bot/.env.")
        return 2
    if url.scheme not in ("http", "https") or not url.host:
        print("Проверь COLLECTOR_API_URL в report_bot/.env.")
        return 2

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    if user_id is None:
        print("Отправь боту /id и добавь число в TELEGRAM_USER_ID, чтобы открыть отчёты.", flush=True)
    try:
        asyncio.run(run_bot(token, api_url, user_id))
    except (TokenValidationError, TelegramUnauthorizedError):
        print("Проверь TELEGRAM_BOT_TOKEN в report_bot/.env.")
        return 1
    except TelegramNetworkError:
        print("Telegram недоступен. Проверь подключение к интернету и запусти бота снова.")
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
