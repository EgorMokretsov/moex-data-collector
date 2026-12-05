"""Manual archive discovery, extraction and record normalization commands."""

import argparse
import json
import logging
import tempfile
from collections import Counter
from contextlib import closing
from datetime import date
from pathlib import Path

import requests
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app import __version__
from app.config import load_settings
from app.database import build_engine, initialize_schema
from app.discovery import discover_archives
from app.datasets import iter_dataset
from app.downloader import download_archive
from app.errors import CollectorError
from app.extractor import extract_archive
from app.http import create_session
from app.importer import import_source
from app.markets import MARKET_URLS, Market

LOGGER = logging.getLogger(__name__)


def _positive_integer(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("Use a positive integer.")
    return number


def _trade_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use a valid date in YYYY-MM-DD format.") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="moex-collector",
        description="Find, download, extract and normalize MOEX OrderLog archives.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("markets", help="Show configured MOEX market URLs")
    commands.add_parser("init-db", help="Create or upgrade the PostgreSQL schema")
    import_command = commands.add_parser("import", help="Import a complete local archive into PostgreSQL")
    import_command.add_argument("source", type=Path, help="TXT/CSV, ZIP/7z or extracted directory")
    import_command.add_argument("--market", required=True, choices=[m.value for m in Market])
    import_command.add_argument("--date", type=_trade_date, required=True, help="Archive trade date")
    import_command.add_argument("--type", dest="archive_type", type=str.upper, required=True)
    import_command.add_argument("--batch-size", type=_positive_integer, default=5000)
    import_command.add_argument("--encoding", default="utf-8-sig")
    import_command.add_argument("--delimiter", choices=("auto", "comma", "semicolon", "tab", "pipe"), default="auto")
    history = commands.add_parser("imports", help="Show recent PostgreSQL import attempts")
    history.add_argument("--limit", type=_positive_integer, default=20)
    parse = commands.add_parser("parse", help="Read and normalize local OrderLog records")
    parse.add_argument("source", type=Path, help="TXT/CSV, archive or extracted directory")
    parse.add_argument("--market", required=True, choices=[m.value for m in Market])
    parse.add_argument("--date", type=_trade_date, required=True, help="Archive trade date")
    parse.add_argument("--type", dest="archive_type", type=str.upper, choices=("A", "B"), required=True)
    parse.add_argument("--encoding", default="utf-8-sig", help="Strict input encoding (default utf-8-sig)")
    parse.add_argument("--delimiter", choices=("auto", "comma", "semicolon", "tab", "pipe"), default="auto")
    parse.add_argument("--limit", type=_positive_integer, help="Maximum rows (preview defaults to 5)")
    mode = parse.add_mutually_exclusive_group()
    mode.add_argument("--output", type=Path, help="Write normalized JSONL; refuses to overwrite files")
    mode.add_argument("--validate-only", action="store_true", help="Validate all records without writing them")
    for name, help_text in (
        ("archives", "List archives actually available on MOEX"),
        ("download", "Download one archive and extract its files"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--market", required=True, choices=[m.value for m in Market])
        command.add_argument("--date", type=_trade_date, required=name == "download")
        command.add_argument(
            "--type", dest="archive_type", type=str.upper, choices=("A", "B"),
            required=name == "download",
        )
        command.add_argument("--ca-bundle", type=Path, help="Trusted CA bundle in PEM format")
        if name == "download":
            command.add_argument("--downloads-dir", type=Path, help="Override archive folder")
            command.add_argument("--extracted-dir", type=Path, help="Override extraction folder")
            command.add_argument("--download-only", action="store_true", help="Skip extraction")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run a requested operation; expected failures use a nonzero exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "markets":
        for market, url in MARKET_URLS.items():
            print(f"{market.value}: {url}")
        return 0
    if args.command is None:
        parser.print_help()
        return 0

    settings = load_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(levelname)s: %(message)s",
    )
    try:
        if args.command == "parse":
            return _parse_records(args)
        if args.command == "init-db":
            engine = build_engine(settings)
            try:
                initialize_schema(engine)
            finally:
                engine.dispose()
            print("Database schema is ready.")
            return 0
        if args.command in ("import", "imports"):
            return _database_command(args, settings)
        ca_bundle = str(args.ca_bundle.resolve()) if args.ca_bundle else settings.moex_ca_bundle
        market = Market(args.market)
        with create_session(ca_bundle) as session:
            archives = discover_archives(market, session)
            selected = [
                item for item in archives
                if (args.date is None or item.trade_date == args.date)
                and (args.archive_type is None or item.archive_type == args.archive_type)
            ]
            if args.command == "archives":
                for item in selected:
                    print(f"{item.trade_date}  {item.archive_type}  {item.filename}")
                if not selected:
                    print("No matching archives are available on MOEX.")
                return 0
            if len(selected) != 1:
                dates = ", ".join(sorted({item.trade_date.isoformat() for item in archives}))
                raise CollectorError(
                    f"Expected one matching archive, found {len(selected)}. "
                    f"Available dates: {dates or 'none'}. Use the archives command to inspect the source."
                )
            archive = selected[0]
            path = download_archive(archive, args.downloads_dir or settings.downloads_dir, session)
            print(f"Archive: {path}")
            if not args.download_only:
                root = args.extracted_dir or settings.extracted_dir
                destination = root / market.value / path.stem
                extract_archive(path, destination)
                print(f"Extracted: {destination}")
        return 0
    except requests.exceptions.SSLError:
        LOGGER.error(
            "Cannot verify the MOEX TLS certificate. Provide a trusted PEM CA "
            "bundle using --ca-bundle or MOEX_CA_BUNDLE. See README.md."
        )
        return 1
    except (CollectorError, requests.RequestException, OSError, ValueError) as exc:
        LOGGER.error("%s", exc)
        return 1
    except SQLAlchemyError as exc:
        # SQLAlchemy connection exceptions can include the configured DSN.
        LOGGER.error("Database operation failed (%s). Check PostgreSQL and DATABASE_URL in .env.", type(exc).__name__)
        return 1
    except Exception as exc:
        # Driver-level errors must not print connection strings or credentials.
        if type(exc).__module__.startswith("psycopg"):
            state = getattr(exc, "sqlstate", None)
            LOGGER.error("Database operation failed (%s, SQLSTATE %s). Check PostgreSQL and .env.", type(exc).__name__, state or "unknown")
            return 1
        raise
    except KeyboardInterrupt:
        LOGGER.error("Operation interrupted; run the same command to retry.")
        return 130


def _parse_records(args: argparse.Namespace) -> int:
    """Stream a preview, validation, or atomically published JSONL export."""
    if args.output and (args.output.exists() or args.output.is_symlink()):
        raise CollectorError(f"Output already exists: {args.output}")
    delimiters = {"auto": None, "comma": ",", "semicolon": ";", "tab": "\t", "pipe": "|"}
    limit = args.limit
    if limit is None and not args.output and not args.validate_only:
        limit = 5
    temporary = None
    output = None
    count = 0
    kinds = Counter()
    complete = True
    try:
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            output = tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="\n", dir=args.output.parent,
                prefix=f".{args.output.name}.", suffix=".part", delete=False,
            )
            temporary = Path(output.name)
        with closing(iter_dataset(
            args.source, market=Market(args.market), archive_type=args.archive_type,
            trade_date=args.date, encoding=args.encoding, delimiter=delimiters[args.delimiter],
        )) as records:
            for record in records:
                count += 1
                kinds[record.event_kind] += 1
                if not args.validate_only:
                    text = json.dumps(record.to_dict(), ensure_ascii=False)
                    if output:
                        output.write(text + "\n")
                    else:
                        print(text)
                if limit is not None and count >= limit:
                    # No lookahead: a preview never reads/validates the next row.
                    complete = False
                    break
        if output:
            output.close()
            output = None
            # rename refuses to replace an existing file on Windows. Check also
            # for a file created while parsing on other supported platforms.
            if args.output.exists() or args.output.is_symlink():
                raise CollectorError(f"Output appeared while parsing: {args.output}")
            temporary.rename(args.output)
        summary = {"records": count, "event_kinds": dict(kinds), "complete": complete}
        if args.validate_only or args.output:
            print(json.dumps(summary, ensure_ascii=False))
        else:
            LOGGER.info("Previewed %s records; this is not full-file validation.", count)
        return 0
    finally:
        if output:
            output.close()
        if temporary:
            temporary.unlink(missing_ok=True)


def _database_command(args: argparse.Namespace, settings) -> int:
    engine = build_engine(settings)
    try:
        if args.command == "import":
            delimiters = {"auto": None, "comma": ",", "semicolon": ";", "tab": "\t", "pipe": "|"}
            result = import_source(
                engine, args.source, market=Market(args.market), archive_type=args.archive_type,
                trade_date=args.date, batch_size=args.batch_size, encoding=args.encoding,
                delimiter=delimiters[args.delimiter],
            )
            print(json.dumps({
                "archive_id": result.archive_id,
                "run_id": result.run_id,
                "status": result.status,
                "rows_read": result.rows_read,
                "rows_imported": result.rows_imported,
                "archive_rows": result.archive_rows,
            }, ensure_ascii=False))
            return 0

        with engine.connect() as connection:
            rows = connection.execute(text("""
                SELECT r.id AS run_id, r.status, a.market, a.archive_type, a.trade_date,
                       r.rows_read, r.rows_imported, r.started_at, r.finished_at,
                       r.error_type, r.error_message
                FROM import_runs AS r JOIN archives AS a ON a.id = r.archive_id
                ORDER BY r.started_at DESC LIMIT :limit
            """), {"limit": args.limit}).mappings().all()
        print(json.dumps([dict(row) for row in rows], default=str, ensure_ascii=False, indent=2))
        return 0
    finally:
        engine.dispose()
