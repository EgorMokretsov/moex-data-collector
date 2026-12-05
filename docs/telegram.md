# Отчёты MOEX в Telegram

ИС №1 читает завершённые импорты в PostgreSQL и отдаёт сводку по HTTP.
ИС №2 получает её через API, группирует показатели по инструментам,
собирает Excel-файл и отправляет его в личный чат Telegram.

## Установка и доступ к PostgreSQL

Выполни команды из корня проекта в PowerShell.

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[reports]"
.\.venv\Scripts\python.exe -m scripts.setup_report_reader
```

Скрипт один раз попросит пароль пользователя PostgreSQL `postgres`.
Он создаст отдельную роль `moex_reader` с правом читать `archives` и `market_events`
и запишет `REPORT_DATABASE_URL` в локальный `.env` проекта. Для отчётов нужен
хотя бы один импорт со статусом `completed`.

## Настройка бота

Создай файл настроек по шаблону и открой его в редакторе.

```powershell
if (-not (Test-Path .\report_bot\.env)) {
    Copy-Item .\report_bot\.env.example .\report_bot\.env
}
notepad .\report_bot\.env
```

Вставь токен BotFather в `TELEGRAM_BOT_TOKEN`. Файл `report_bot/.env`
исключён из Git. В `TELEGRAM_USER_ID` укажи числовой ID пользователя, которому
доступны отчёты. Если ID ещё неизвестен, запусти бота, отправь ему `/id` в личном
чате, запиши полученное число и перезапусти бота.

## Запуск

В первом терминале запусти API и оставь терминал открытым.

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.report_api:app --host 127.0.0.1 --port 8000
```

Во втором терминале проверь связь API с БД и запусти бота.

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
.\.venv\Scripts\python.exe -m report_bot
```

В личном чате с ботом отправь `/report` и нажми на архив. Можно также указать
параметры командой `/report currencies 2024-10-01 B`. Чтобы отфильтровать
по инструменту, используй команду `/report currencies 2024-10-01 B CNYRUB_TOM`.

В Excel по каждому инструменту показаны числа записей по типам событий.
Для полного примера Currencies B за 01.10.2024 итог равен 852 201.
Колонка «Запись о сделке» считает строки OrderLog, поэтому одна сделка может
быть представлена несколькими записями.

## Методы API

- `GET /health` проверяет доступ к таблицам.
- `GET /archives` возвращает список завершённых архивов. Параметры
  `market`, `trade_date` и `archive_type` задают фильтры.
- `GET /archives/{archive_id}/summary` возвращает число событий по инструменту
  и типу события. Параметр `symbol` позволяет выбрать один инструмент.

Интерактивная документация доступна по адресу `http://127.0.0.1:8000/docs`.
