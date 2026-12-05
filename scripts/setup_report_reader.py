"""Create a separate local PostgreSQL login for the reports API."""

import getpass
import secrets
import sys
from pathlib import Path

import psycopg
from dotenv import dotenv_values, set_key
from psycopg import sql
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from scripts.setup_database import (
    APP_DATABASE, HOST, PORT, PROJECT_ROOT, DatabaseConnectionError, connect_database,
)

READER = "moex_reader"
ENV_KEY = "REPORT_DATABASE_URL"


def _saved_password(env_file: Path) -> str | None:
    value = dotenv_values(env_file).get(ENV_KEY)
    if not value:
        return None
    try:
        url = make_url(value)
    except ArgumentError:
        raise ValueError(f"{ENV_KEY} в .env задан некорректно.") from None
    if (
        url.drivername != "postgresql+psycopg" or url.username != READER
        or url.database != APP_DATABASE or url.host not in ("localhost", HOST)
        or url.port not in (None, PORT) or not url.password
    ):
        raise ValueError(f"{ENV_KEY} уже задан для другого подключения. Проверь .env.")
    return url.password


def setup_reader(admin_password: str, env_file: Path) -> None:
    if not admin_password:
        raise ValueError("Введи пароль администратора PostgreSQL.")
    reader = sql.Identifier(READER)
    with connect_database("postgres", APP_DATABASE, admin_password) as admin:
        # Verify the collector schema before creating a login or writing to .env.
        admin.execute("SELECT id FROM public.archives LIMIT 0")
        admin.execute("SELECT id FROM public.market_events LIMIT 0")
        admin.execute("SELECT pg_advisory_xact_lock(1457780824, 2)")
        saved = _saved_password(env_file)
        role = admin.execute(
            """
            SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, rolreplication,
                   rolbypassrls, EXISTS (SELECT 1 FROM pg_auth_members WHERE member = r.oid)
            FROM pg_roles AS r WHERE rolname = %s
            """, (READER,),
        ).fetchone()
        if role and (not role[0] or any(role[1:])):
            raise ValueError("У существующей роли moex_reader есть дополнительные привилегии. Проверь роль в pgAdmin.")
        if role and not saved:
            raise ValueError(f"Роль moex_reader уже существует. Укажи её действующее подключение в {ENV_KEY}.")
        if role is not None and saved is not None:
            with connect_database(READER, APP_DATABASE, saved):
                pass
        password = saved or secrets.token_urlsafe(32)
        if role is None:
            verifier = admin.pgconn.encrypt_password(
                password.encode("utf-8"), READER.encode("ascii"), b"scram-sha-256",
            ).decode("ascii")
            admin.execute(sql.SQL(
                "CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB "
                "NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT"
            ).format(reader, sql.Literal(verifier)))
        admin.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(APP_DATABASE), reader))
        admin.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(reader))
        admin.execute(sql.SQL("GRANT SELECT ON public.archives, public.market_events TO {}").format(reader))
        for table in ("public.archives", "public.market_events"):
            can_write = admin.execute(
                """
                SELECT has_table_privilege(%s, %s, 'DELETE, TRUNCATE, TRIGGER')
                    OR has_any_column_privilege(%s, %s, 'INSERT, UPDATE')
                """, (READER, table, READER, table),
            ).fetchone()[0]
            if can_write:
                raise ValueError(f"Роль moex_reader уже может изменять {table}. Проверь права в pgAdmin.")
        if not saved:
            url = URL.create("postgresql+psycopg", username=READER, password=password,
                             host=HOST, port=PORT, database=APP_DATABASE)
            # Save before commit so a retry can reuse the generated password.
            set_key(str(env_file), ENV_KEY, url.render_as_string(hide_password=False))

    with connect_database(READER, APP_DATABASE, password) as connection:
        connection.execute("SELECT id FROM public.archives LIMIT 0")
        connection.execute("SELECT id FROM public.market_events LIMIT 0")


def main() -> int:
    if not sys.stdin.isatty():
        print("Запусти команду в своём терминале, чтобы ввести пароль PostgreSQL.")
        return 2
    try:
        password = getpass.getpass("PostgreSQL password for postgres: ")
        setup_reader(password, PROJECT_ROOT / ".env")
    except (EOFError, KeyboardInterrupt):
        return 130
    except (DatabaseConnectionError, ValueError) as error:
        print(f"Настройка остановлена. {error}")
        return 1
    except psycopg.errors.UndefinedTable:
        print("Таблицы архива отсутствуют. Сначала выполни python -m app init-db.")
        return 1
    except (OSError, psycopg.Error) as error:
        print(f"Настройка остановлена ({type(error).__name__}). Проверь PostgreSQL и права на .env.")
        return 1
    print("Роль moex_reader может читать архивы и события. REPORT_DATABASE_URL записан в .env.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
