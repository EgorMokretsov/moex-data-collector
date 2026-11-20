"""Content identity independent of the outer archive path or compression."""

import hashlib
import json
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from app.datasets import ARCHIVE_SUFFIXES, TEXT_SUFFIXES, DatasetMember, dataset_members
from app.errors import CollectorError


def file_sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def source_snapshot(path: Path) -> tuple:
    """Detect source membership/metadata changes during extraction or import."""
    paths = [path] if path.is_file() else sorted(path.rglob("*"))
    result = []
    for member in paths:
        relative = member.name if path.is_file() else member.relative_to(path).as_posix()
        if any(part.startswith(".") for part in Path(relative).parts):
            continue
        if member.is_file() and member.suffix.lower() in TEXT_SUFFIXES | ARCHIVE_SUFFIXES:
            info = member.stat()
            result.append((relative, info.st_size, info.st_mtime_ns))
    return tuple(result)


def content_identity(members: tuple[DatasetMember, ...]) -> tuple[str, int]:
    digest = hashlib.sha256(b"moex-source-v1\n")
    size = 0
    for member in members:
        length = member.path.stat().st_size
        fingerprint = (member.name, length, file_sha256(member.path))
        digest.update(json.dumps(fingerprint, ensure_ascii=True, separators=(",", ":")).encode("ascii"))
        digest.update(b"\n")
        size += length
    return digest.hexdigest(), size


@dataclass(frozen=True)
class PreparedSource:
    path: Path
    members: tuple[DatasetMember, ...]
    content_sha256: str
    source_size: int
    source_sha256: str | None
    snapshot: tuple

    def verify_unchanged(self) -> None:
        if (
            source_snapshot(self.path) != self.snapshot
            or content_identity(self.members) != (self.content_sha256, self.source_size)
            or (self.source_sha256 is not None and file_sha256(self.path) != self.source_sha256)
        ):
            raise CollectorError("Source changed during import; all new records were rolled back.")


@contextmanager
def prepare_source(path: Path):
    path = Path(path)
    if path.is_symlink():
        raise CollectorError("A symbolic link cannot be an import source.")
    if not path.exists():
        raise CollectorError(f"Input does not exist: {path}")
    snapshot = source_snapshot(path)
    source_digest = file_sha256(path) if path.is_file() else None
    with dataset_members(path, include_root_archive=False) as iterator:
        members = tuple(sorted(iterator, key=lambda member: member.name))
        if not members:
            raise CollectorError("Source contains no TXT/CSV members.")
        if len({member.name for member in members}) != len(members):
            raise CollectorError("Source contains duplicate logical member names.")
        digest, size = content_identity(members)
        if source_snapshot(path) != snapshot:
            raise CollectorError("Source changed while being prepared; retry with a stable source.")
        yield PreparedSource(path.resolve(), members, digest, size, source_digest, snapshot)
