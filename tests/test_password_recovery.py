"""Recovery must restore password authentication even on failures/interruption."""

import os
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import psycopg
import pytest

from scripts import reset_postgres_password as recovery

ORIGINAL = b"# original config\r\nhost all all 127.0.0.1/32 scram-sha-256\r\n"


def test_recovery_rule_is_narrow_and_preserves_original_bytes():
    result = recovery.recovery_configuration(ORIGINAL)
    assert result.endswith(ORIGINAL)
    assert b"host postgres postgres 127.0.0.1/32 trust" in result
    assert b"host all all" not in result[:len(result) - len(ORIGINAL)]
    bom = b"\xef\xbb\xbf"
    assert recovery.recovery_configuration(bom + ORIGINAL).startswith(bom + recovery.MARKER)


def test_existing_recovery_rule_requires_restoring_previous_backup():
    with pytest.raises(recovery.RecoveryError, match="previous recovery"):
        recovery.recovery_configuration(recovery.MARKER + ORIGINAL)


@pytest.fixture
def fake_cluster(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery.sys, "platform", "win32")
    hba = tmp_path / "pg_hba.conf"
    hba.write_bytes(ORIGINAL)
    return tmp_path, hba


@pytest.mark.parametrize("error", [psycopg.OperationalError("test connection failure"), KeyboardInterrupt()])
def test_failed_or_interrupted_connection_restores_original_hba(fake_cluster, monkeypatch, error):
    directory, hba = fake_cluster

    def fail(port, password):
        assert recovery.RECOVERY_RULE in hba.read_bytes()
        raise error

    monkeypatch.setattr(recovery, "_connect", fail)
    with pytest.raises(type(error)):
        recovery.reset_password(directory, "synthetic-new-password")
    assert hba.read_bytes() == ORIGINAL
    backups = list(directory.glob("pg_hba.conf.moex-backup-*.bak"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == ORIGINAL


def test_password_is_changed_only_after_hba_is_restored(fake_cluster, monkeypatch):
    directory, hba = fake_cluster
    connection = MagicMock()
    verifier = b"SCRAM-SHA-256$synthetic-test-verifier"
    connection.pgconn.encrypt_password.return_value = verifier
    verified = MagicMock()
    verified.__enter__.return_value.execute.return_value.fetchone.return_value = ("postgres",)
    calls = []

    def connect(port, password):
        calls.append(password)
        if len(calls) == 1:
            assert recovery.RECOVERY_RULE in hba.read_bytes()
            return connection
        assert hba.read_bytes() == ORIGINAL
        if len(calls) == 2:
            raise psycopg.OperationalError("no password supplied")
        assert password == "private-fixture-password"
        return verified

    def alter(statement):
        assert hba.read_bytes() == ORIGINAL
        assert "private-fixture-password" not in statement.as_string()
        assert verifier.decode() in statement.as_string()

    connection.execute.side_effect = alter
    monkeypatch.setattr(recovery, "_connect", connect)
    recovery.reset_password(directory, "private-fixture-password")
    connection.execute.assert_called_once()
    connection.close.assert_called_once()
    assert hba.read_bytes() == ORIGINAL


def test_restore_failure_stops_before_password_change_and_names_backup(fake_cluster, monkeypatch):
    directory, hba = fake_cluster
    connection = MagicMock()
    monkeypatch.setattr(recovery, "_connect", lambda *args: connection)
    original_writer = recovery.atomic_write
    count = 0

    def fail_restoration(path, content):
        nonlocal count
        count += 1
        if count == 2:
            raise PermissionError("synthetic restore failure")
        original_writer(path, content)

    monkeypatch.setattr(recovery, "atomic_write", fail_restoration)
    with pytest.raises(recovery.RecoveryError, match="HBA RESTORE FAILED"):
        recovery.reset_password(directory, "private-fixture-password")
    connection.execute.assert_not_called()
    connection.close.assert_called_once()
    assert list(directory.glob("pg_hba.conf.moex-backup-*.bak"))[0].read_bytes() == ORIGINAL


@pytest.fixture
def isolated_postgres(tmp_path):
    """Opt-in integration fixture; never uses the installed production cluster."""
    bin_dir = os.getenv("MOEX_TEST_POSTGRES_BIN")
    if not bin_dir or sys.platform != "win32":
        pytest.skip("Set MOEX_TEST_POSTGRES_BIN to run against a disposable Windows cluster")
    binary = Path(bin_dir) / "pg_ctl.exe"
    data = tmp_path / "data"
    password_file = tmp_path / "initial-password.txt"
    password_file.write_text("synthetic-old-password", encoding="utf-8")
    flags = subprocess.CREATE_NO_WINDOW

    def ctl(*args):
        # A Windows daemon may inherit pipe handles, preventing communicate()
        # from reaching EOF after pg_ctl exits. Files do not have that problem.
        with (tmp_path / "ctl.log").open("ab") as output:
            result = subprocess.run(
                [str(binary), *args], stdout=output, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, timeout=40, creationflags=flags,
            )
        assert result.returncode == 0, (tmp_path / "ctl.log").read_text(encoding="utf-8", errors="replace")

    try:
        ctl("initdb", "-D", str(data), "-o",
            f'--username=postgres --encoding=UTF8 --auth=scram-sha-256 --pwfile="{password_file}"')
    finally:
        password_file.unlink(missing_ok=True)
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    started = False
    try:
        ctl("start", "-D", str(data), "-l", str(tmp_path / "postgres.log"),
            "-o", f"-h 127.0.0.1 -p {port}", "-w", "-t", "20")
        started = True
        yield data, port
    finally:
        if started or (data / "postmaster.pid").exists():
            ctl("stop", "-D", str(data), "-m", "fast", "-w", "-t", "20")


def test_real_windows_recovery_on_disposable_cluster(isolated_postgres):
    data, port = isolated_postgres
    original_hba = (data / "pg_hba.conf").read_bytes()
    password = "новый-test-password-'with-quotes"
    recovery.reset_password(data, password, port=port)
    assert (data / "pg_hba.conf").read_bytes() == original_hba
    with psycopg.connect(
        host="127.0.0.1", port=port, user="postgres", dbname="postgres",
        password=password, connect_timeout=5,
    ) as connection:
        assert connection.execute("SELECT 1").fetchone() == (1,)
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(
            host="127.0.0.1", port=port, user="postgres", dbname="postgres",
            password="synthetic-old-password", connect_timeout=5,
        )
