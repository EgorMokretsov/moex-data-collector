"""Interactive recovery for the local Windows PostgreSQL administrator.

Run: .venv/Scripts/python.exe -m scripts.reset_postgres_password --setup-project

The new password is requested before changing HBA. A temporary trust rule is
limited to postgres/postgres/127.0.0.1. The original HBA is restored BEFORE
changing the password over the established connection. No service restart.
"""

import argparse
import getpass
import os
import sys
import tempfile
from pathlib import Path

import psycopg
from psycopg import sql

from scripts.setup_database import (
    DatabaseConnectionError,
    PROJECT_ROOT,
    connection_error_message,
    setup_database,
)

DATA_DIRECTORY = Path(r"C:\Program Files\PostgreSQL\18\data")
RECOVERY_RULE = b"host postgres postgres 127.0.0.1/32 trust\r\n"
MARKER = b"# MOEX temporary local password recovery\r\n"


class RecoveryError(RuntimeError):
    """A recovery failure whose message is safe to print."""


def atomic_write(path: Path, content: bytes) -> None:
    """Replace a complete config file on the same volume, never a partial file."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".moex-hba-", suffix=".tmp", delete=False,
        ) as output:
            temporary = Path(output.name)
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def recovery_configuration(original: bytes) -> bytes:
    if MARKER.strip() in original:
        raise RecoveryError("A previous recovery rule is still present; restore its HBA backup first.")
    if original.startswith(b"\xef\xbb\xbf"):
        return b"\xef\xbb\xbf" + MARKER + RECOVERY_RULE + original[3:]
    return MARKER + RECOVERY_RULE + original


def _connect(port: int, password: str):
    return psycopg.connect(
        host="127.0.0.1", port=port, user="postgres", dbname="postgres",
        password=password, passfile=os.devnull, connect_timeout=5, autocommit=True,
    )


def reset_password(data_directory: Path, new_password: str, *, port: int = 5432) -> None:
    """Reset only the postgres password; retain all databases and original HBA."""
    if sys.platform != "win32":
        raise RecoveryError("This recovery script is for Windows HBA reload behavior only.")
    if not new_password:
        raise RecoveryError("The new password cannot be empty.")
    if "\x00" in new_password:
        raise RecoveryError("The new password cannot contain a NUL character.")
    data_directory = data_directory.resolve(strict=True)
    hba = data_directory / "pg_hba.conf"
    if hba.is_symlink() or hba.resolve().parent != data_directory:
        raise RecoveryError("The HBA file must be directly inside the selected data directory.")
    original = hba.read_bytes()
    temporary_rules = recovery_configuration(original)
    # An exclusive, persistent backup can be used even if the process is killed.
    descriptor, name = tempfile.mkstemp(
        dir=data_directory, prefix="pg_hba.conf.moex-backup-", suffix=".bak",
    )
    backup = Path(name)
    with os.fdopen(descriptor, "wb") as output:
        output.write(original)
        output.flush()
        os.fsync(output.fileno())
    print(f"Original authentication rules backed up to: {backup}", flush=True)

    connection = None
    installed_recovery_rule = False
    try:
        try:
            if hba.read_bytes() != original:
                raise RecoveryError("Authentication config changed concurrently; recovery was stopped.")
            atomic_write(hba, temporary_rules)
            installed_recovery_rule = True
            connection = _connect(port, "")
        finally:
            # On Windows every new connection reads HBA. Revert immediately;
            # the already authenticated connection remains usable afterwards.
            if installed_recovery_rule:
                try:
                    atomic_write(hba, original)
                    if hba.read_bytes() != original:
                        raise OSError("Restored configuration does not match the original")
                except OSError as exc:
                    raise RecoveryError(
                        f"HBA RESTORE FAILED. Restore {backup} to {hba} immediately."
                    ) from exc

        # Verify that new connections require a password again before ALTER ROLE.
        try:
            unexpected = _connect(port, "")
        except psycopg.OperationalError:
            pass
        else:
            unexpected.close()
            raise RecoveryError("Password-free access is still allowed by the original HBA; review it first.")

        # SCRAM is computed by libpq: plaintext never appears in the SQL command.
        verifier = connection.pgconn.encrypt_password(
            new_password.encode("utf-8"), b"postgres", b"scram-sha-256",
        ).decode("ascii")
        connection.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(
            sql.Identifier("postgres"), sql.Literal(verifier),
        ))
    finally:
        if connection is not None:
            connection.close()

    with _connect(port, new_password) as verified:
        if verified.execute("SELECT current_user").fetchone() != ("postgres",):
            raise RecoveryError("Unexpected login identity after recovery.")
    print("Postgres password changed and verified. Original password authentication is restored.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Recover the local Windows PostgreSQL 18 postgres password.")
    parser.add_argument("--setup-project", action="store_true", help="Then create moex_data/moex_app using the new password")
    args = parser.parse_args()
    if not sys.stdin.isatty():
        print("Run this command in your own terminal to enter the new password privately.")
        return 2
    try:
        print("Recovery briefly enables local postgres/postgres access on 127.0.0.1 only.")
        print("Original rules are restored immediately after connecting, before the password is changed.")
        password = getpass.getpass("New PostgreSQL password for postgres: ")
        confirmation = getpass.getpass("Repeat new password: ")
        if password != confirmation:
            raise RecoveryError("Passwords do not match; no configuration was changed.")
        reset_password(DATA_DIRECTORY, password)
        if args.setup_project:
            setup_database(password, PROJECT_ROOT / ".env")
            print("Project database ready: moex_data as moex_app; application credentials saved in .env.")
    except (KeyboardInterrupt, EOFError):
        print("Recovery interrupted. Check the restoration messages and the printed HBA backup path.")
        return 130
    except (RecoveryError, DatabaseConnectionError, ValueError) as exc:
        print(f"Recovery stopped: {exc}")
        return 1
    except PermissionError:
        print("Cannot write PostgreSQL configuration. Run PowerShell as administrator and repeat this command.")
        return 1
    except OSError:
        print("Cannot access the local PostgreSQL files. Check PostgreSQL 18 installation and file permissions.")
        return 1
    except psycopg.Error as exc:
        print(connection_error_message(exc, "postgres"))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
