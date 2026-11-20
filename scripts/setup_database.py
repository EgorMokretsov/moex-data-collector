"""Create the dedicated local database; enter the admin password in a terminal.

Run from the project root:
    .venv/Scripts/python.exe scripts/setup_database.py
"""

import argparse
import getpass
import secrets
import sys
from pathlib import Path

import psycopg
from dotenv import dotenv_values, set_key
from psycopg import sql
from sqlalchemy.engine import URL, make_url

PROJECT_ROOT = Path(__file__).resolve().parent.parent
APP_USER = "moex_app"
APP_DATABASE = "moex_data"
HOST = "127.0.0.1"
PORT = 5432


class DatabaseConnectionError(RuntimeError):
    """A connection failure that can be displayed without credentials or SQL."""


def connection_error_message(error: psycopg.Error, user: str) -> str:
    """Connection-time libpq errors often have no SQLSTATE, including bad passwords."""
    messages = [str(error)]
    pgconn = getattr(error, "pgconn", None)
    raw_message = pgconn.error_message if pgconn is not None else None
    if isinstance(raw_message, bytes):
        # Russian Windows PostgreSQL may send connection errors in CP1251
        # before the client encoding is negotiated. str(error) then contains
        # replacement characters and loses the actual reason for rejection.
        for encoding in ("utf-8", "cp1251"):
            try:
                messages.append(raw_message.decode(encoding))
                break
            except UnicodeDecodeError:
                continue
    message = "\n".join(messages).casefold()
    if error.sqlstate == "28P01" or any(marker in message for marker in (
        "password authentication failed", "не прошёл проверку подлинности",
        "не прошел проверку подлинности", "неверный пароль",
    )):
        if user == "postgres":
            return (
                "PostgreSQL rejected the password for postgres. "
                "Enter the postgres password set during PostgreSQL installation."
            )
        return (
            "PostgreSQL rejected the moex_app password from .env. "
            "Check the existing application credentials; no password was reset."
        )
    if "no password supplied" in message:
        return f"No password was supplied for PostgreSQL user {user}."
    if "pg_hba.conf" in message:
        return f"PostgreSQL authentication rules in pg_hba.conf rejected user {user}."
    if any(marker in message for marker in ("timeout", "timed out", "время ожидания")):
        return f"PostgreSQL at {HOST}:{PORT} did not respond in time. Check the server service."
    if any(marker in message for marker in ("connection refused", "actively refused", "10061")):
        return f"PostgreSQL at {HOST}:{PORT} is not accepting connections. Check the server service."
    state = f", SQLSTATE={error.sqlstate}" if error.sqlstate else ""
    return (
        f"Cannot connect to PostgreSQL at {HOST}:{PORT} as {user} "
        f"({type(error).__name__}{state}). Check the PostgreSQL server log."
    )


def connect_database(user: str, database: str, password: str, **options):
    """Wrap connection errors with a safe message identifying the failing login."""
    try:
        return psycopg.connect(
            host=HOST, port=PORT, dbname=database, user=user,
            password=password, connect_timeout=5, **options,
        )
    except psycopg.Error as exc:
        raise DatabaseConnectionError(connection_error_message(exc, user)) from exc


def existing_app_password(env_file: Path) -> str | None:
    """Reuse only credentials belonging to this exact local project database."""
    value = dotenv_values(env_file).get("DATABASE_URL") if env_file.exists() else None
    if not value:
        return None
    try:
        url = make_url(value)
    except Exception as exc:
        raise ValueError("DATABASE_URL is invalid; correct it locally in .env.") from exc
    if (
        url.get_backend_name() != "postgresql" or url.username != APP_USER
        or url.database != APP_DATABASE or url.host not in ("localhost", HOST)
        or url.port not in (None, PORT)
    ):
        raise ValueError("DATABASE_URL points to another database; .env was preserved.")
    return url.password if url.password not in (None, "", "YOUR_PASSWORD") else None


def save_app_credentials(env_file: Path, password: str) -> None:
    """Save the application secret locally while retaining the other settings."""
    url = URL.create(
        "postgresql+psycopg", username=APP_USER, password=password,
        host=HOST, port=PORT, database=APP_DATABASE,
    )
    set_key(str(env_file), "DATABASE_URL", url.render_as_string(hide_password=False))


def setup_database(admin_password: str, env_file: Path) -> None:
    """Provision new objects or verify existing ones; never reset or drop data."""
    app_password = existing_app_password(env_file)
    if not admin_password:
        raise ValueError("The postgres password is empty. Enter the password set during installation.")
    with connect_database("postgres", "postgres", admin_password, autocommit=True) as admin:
        with admin.cursor() as cursor:
            cursor.execute(
                "SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole, "
                "rolreplication, rolbypassrls FROM pg_roles WHERE rolname = %s",
                (APP_USER,),
            )
            role = cursor.fetchone()
            if role and (not role[0] or any(role[1:])):
                raise ValueError("Existing moex_app has unexpected privileges; review it in pgAdmin.")
            if role and app_password is None:
                raise ValueError("moex_app already exists; put its existing password in .env first.")
            cursor.execute(
                "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = %s",
                (APP_DATABASE,),
            )
            database = cursor.fetchone()
            if database and database[0] != APP_USER:
                raise ValueError("moex_data already has another owner; existing database was preserved.")
            app_password = app_password or secrets.token_urlsafe(32)
            # Persist before CREATE ROLE so an interrupted setup does not lose
            # the generated secret. A retry can use the same credentials.
            save_app_credentials(env_file, app_password)
            if role is None:
                cursor.execute(sql.SQL(
                    "CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER "
                    "NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
                ).format(sql.Identifier(APP_USER), sql.Literal(app_password)))
            if database is None:
                cursor.execute(sql.SQL(
                    "CREATE DATABASE {} OWNER {} ENCODING 'UTF8' TEMPLATE template0"
                ).format(sql.Identifier(APP_DATABASE), sql.Identifier(APP_USER)))

    with connect_database(APP_USER, APP_DATABASE, app_password) as connection:
        identity = connection.execute("SELECT current_database(), current_user").fetchone()
        if identity != (APP_DATABASE, APP_USER):
            raise ValueError("Unexpected database connection identity.")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Set up localhost:5432/moex_data and the restricted moex_app login."
    )
    parser.parse_args()
    if not sys.stdin.isatty():
        print("Run this command in your own terminal to enter the PostgreSQL password privately.")
        return 2
    try:
        password = getpass.getpass("PostgreSQL password for postgres: ")
        setup_database(password, PROJECT_ROOT / ".env")
    except (EOFError, KeyboardInterrupt):
        print("Setup cancelled.")
        return 130
    except ValueError as exc:
        print(f"Setup stopped: {exc}")
        return 1
    except DatabaseConnectionError as exc:
        print(f"Setup stopped: {exc}")
        return 1
    except psycopg.Error as exc:
        # Do not echo SQL/DSNs: DDL could contain the generated application secret.
        if exc.sqlstate == "28P01":
            print("Authentication failed. Check the postgres password or existing moex_app credentials.")
        else:
            print(f"PostgreSQL setup failed ({type(exc).__name__}). Check the server in pgAdmin.")
        return 1
    except OSError:
        print("Cannot read or write local configuration. Check file permissions.")
        return 1
    print("Connected successfully: moex_data as moex_app on 127.0.0.1:5432.")
    print("Application password saved in .env; administrator password was not saved.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
