"""Credential file boundaries for the interactive, local database setup."""

from dotenv import dotenv_values
from types import SimpleNamespace
import psycopg
import pytest

from scripts.setup_database import (
    DatabaseConnectionError,
    connection_error_message,
    existing_app_password,
    save_app_credentials,
    setup_database,
)


def test_generated_credentials_round_trip_without_losing_moex_settings(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("MOEX_CA_BUNDLE=certs/moex-ca.pem\nLOG_LEVEL=INFO\n", encoding="utf-8")
    password = "local@password:/with#special%characters"
    save_app_credentials(env_file, password)
    assert existing_app_password(env_file) == password
    assert dotenv_values(env_file)["MOEX_CA_BUNDLE"] == "certs/moex-ca.pem"
    assert dotenv_values(env_file)["LOG_LEVEL"] == "INFO"


@pytest.mark.parametrize("url", [
    "postgresql+psycopg://other:secret@127.0.0.1:5432/moex_data",
    "postgresql+psycopg://moex_app:secret@example.org:5432/moex_data",
    "postgresql+psycopg://moex_app:secret@127.0.0.1:5432/other_database",
])
def test_another_connection_is_not_overwritten(tmp_path, url):
    env_file = tmp_path / ".env"
    env_file.write_text("DATABASE_URL=" + url + "\n", encoding="utf-8")
    original = env_file.read_bytes()
    with pytest.raises(ValueError, match="another database"):
        existing_app_password(env_file)
    assert env_file.read_bytes() == original


def test_absent_and_placeholder_passwords_are_not_reused(tmp_path):
    env_file = tmp_path / ".env"
    assert existing_app_password(env_file) is None
    env_file.write_text(
        "DATABASE_URL=postgresql+psycopg://moex_app:YOUR_PASSWORD@localhost:5432/moex_data\n",
        encoding="utf-8",
    )
    assert existing_app_password(env_file) is None


@pytest.mark.parametrize("message", [
    'connection failed: FATAL: password authentication failed for user "postgres"',
    'ВАЖНО: пользователь "postgres" не прошёл проверку подлинности (по паролю)',
    'пользователь "postgres" не прошел проверку подлинности (по паролю)',
])
def test_bad_password_with_no_sqlstate_has_an_actionable_message(message):
    error = psycopg.OperationalError(message + " password=do-not-display-this")
    assert error.sqlstate is None  # This caused the original generic diagnostic.
    result = connection_error_message(error, "postgres")
    assert "rejected the password for postgres" in result
    assert "do-not-display-this" not in result


def test_admin_authentication_failure_preserves_env(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("MOEX_CA_BUNDLE=certs/moex-ca.pem\n", encoding="utf-8")
    original = env_file.read_bytes()

    def rejected(**kwargs):
        raise psycopg.OperationalError('password authentication failed for user "postgres"')

    monkeypatch.setattr("scripts.setup_database.psycopg.connect", rejected)
    with pytest.raises(DatabaseConnectionError, match="rejected the password for postgres"):
        setup_database("private-admin-password", env_file)
    assert env_file.read_bytes() == original


def test_app_authentication_failure_identifies_app_login():
    error = psycopg.OperationalError('password authentication failed for user "moex_app"')
    result = connection_error_message(error, "moex_app")
    assert "moex_app" in result and ".env" in result
    assert "password set during" not in result


def test_windows_cp1251_connection_error_is_decoded_from_libpq():
    raw = 'ВАЖНО: пользователь "postgres" не прошёл проверку подлинности (по паролю)'.encode("cp1251")
    error = psycopg.OperationalError(
        raw.decode("utf-8", errors="replace"), pgconn=SimpleNamespace(error_message=raw),
    )
    assert "проверку подлинности" not in str(error)
    assert "rejected the password for postgres" in connection_error_message(error, "postgres")


def test_empty_admin_password_is_rejected_before_connecting(tmp_path, monkeypatch):
    def unexpected_connection(**kwargs):
        pytest.fail("An empty password must be rejected before connecting")

    monkeypatch.setattr("scripts.setup_database.psycopg.connect", unexpected_connection)
    with pytest.raises(ValueError, match="password is empty"):
        setup_database("", tmp_path / ".env")
