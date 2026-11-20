"""Iterate text members of extracted folders and nested MOEX archives."""

import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from app.errors import CollectorError
from app.extractor import MANIFEST, extract_archive
from app.markets import Market
from app.parser import iter_events
from app.records import MarketEvent

TEXT_SUFFIXES = {".txt", ".csv"}
ARCHIVE_SUFFIXES = {".zip", ".7z"}


@dataclass(frozen=True)
class DatasetMember:
    name: str
    path: Path


@contextmanager
def dataset_members(path: Path, *, include_root_archive: bool = True):
    """Keep extracted files alive while a caller fingerprints and reads them.

    Import omits only the outer container name: the same archive and its
    extracted directory then have the same canonical member names.
    """
    path = Path(path)
    if not path.exists():
        raise CollectorError(f"Input does not exist: {path}")
    with ExitStack() as stack:
        def walk(source: Path, name: str, depth: int):
            if source.is_symlink():
                raise CollectorError(f"Symbolic links are not accepted as input: {source}")
            if source.is_dir():
                for child in sorted(source.iterdir()):
                    if child.name.startswith(".") or child.name == MANIFEST:
                        continue
                    if child.is_dir() or child.suffix.lower() in TEXT_SUFFIXES | ARCHIVE_SUFFIXES:
                        yield from walk(child, f"{name}/{child.name}" if name else child.name, depth)
            elif source.suffix.lower() in ARCHIVE_SUFFIXES:
                if depth >= 3:
                    raise CollectorError(f"More than three archive levels: {name}")
                temporary = stack.enter_context(tempfile.TemporaryDirectory(prefix="moex-parse-"))
                unpacked = extract_archive(source, Path(temporary) / "contents")
                prefix = f"{name}!/" if name else ""
                for child in sorted(unpacked.iterdir()):
                    if child.name != MANIFEST:
                        yield from walk(child, f"{prefix}{child.name}", depth + 1)
            elif source.suffix.lower() in TEXT_SUFFIXES:
                yield DatasetMember(name, source)
            else:
                raise CollectorError(f"Unsupported source file: {source}")

        root_name = "" if path.is_dir() else path.name
        if path.suffix.lower() in ARCHIVE_SUFFIXES and not include_root_archive:
            root_name = ""
        yield walk(path, root_name, 0)


def iter_dataset(
    path: Path, *, market: Market, archive_type: str, trade_date: date,
    encoding: str = "utf-8-sig", delimiter: str | None = None,
) -> Iterator[MarketEvent]:
    """Preserve nested member paths; release temporary files when closed.

    Derivatives samples contain four inner 7z files (orders/deals for futures
    and options). Extraction uses the existing safe disk-based extractor.
    At most three archive levels are accepted; existing inputs are read-only.
    """
    options = dict(
        market=market, archive_type=archive_type, trade_date=trade_date,
        encoding=encoding, delimiter=delimiter,
    )

    with dataset_members(path) as members:
        for member in members:
            yield from iter_events(member.path, member_name=member.name, **options)
