"""Validation and canonicalisation of untrusted workspace archives (PROJECT_SPEC 8.2).

Archives produced inside a sandbox are untrusted. The trusted service only *parses* them
(never extracts to the host), rejects anything other than regular files and directories,
enforces size/count/path limits, and rebuilds a canonical ``tar.gz`` that contains only
validated entries with normalised paths, ownership and permissions. Only the canonical
archive is stored or restored, so tar's extraction semantics never see attacker-chosen
metadata (links, devices, setuid bits, absolute or ``..`` paths, the mount root itself).
"""

from __future__ import annotations

import gzip
import hashlib
import io
import posixpath
import tarfile
import zlib
from dataclasses import dataclass, field
from typing import BinaryIO

_CHUNK = 64 * 1024


class ArchiveRejected(Exception):  # noqa: N818 - domain name used in events
    """The archive violates the workspace archive policy."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class ArchiveLimits:
    max_compressed_bytes: int = 50 * 1024**2
    max_uncompressed_bytes: int = 50 * 1024**2
    max_members: int = 2000
    max_path_length: int = 1024
    max_depth: int = 32


@dataclass(frozen=True)
class CanonicalArchive:
    data: bytes  # canonical tar.gz
    sha256: str  # of ``data``
    file_count: int
    dir_count: int
    total_bytes: int  # uncompressed regular-file bytes
    manifest: dict[str, str] = field(default_factory=dict)  # path -> sha256 of contents


class _CountingReader(io.RawIOBase):
    """Read-through wrapper enforcing a size limit (compressed or decompressed stream)."""

    def __init__(self, inner: BinaryIO, limit: int, code: str = "COMPRESSED_TOO_LARGE") -> None:
        self.inner = inner
        self.limit = limit
        self.code = code
        self.count = 0

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:  # type: ignore[override]
        data = self.inner.read(len(buffer))
        if not data:
            return 0
        self.count += len(data)
        if self.count > self.limit:
            raise ArchiveRejected(self.code, f">{self.limit} bytes")
        buffer[: len(data)] = data
        return len(data)


def normalize_member_path(name: str, limits: ArchiveLimits) -> str | None:
    """Return the canonical relative POSIX path, ``None`` for the root, or reject."""
    if "\x00" in name or "\\" in name:
        raise ArchiveRejected("BAD_PATH", repr(name))
    if len(name.encode("utf-8", "surrogateescape")) > limits.max_path_length:
        raise ArchiveRejected("PATH_TOO_LONG", name[:80])
    if name.startswith("/"):
        raise ArchiveRejected("ABSOLUTE_PATH", name)
    raw_parts = [p for p in name.split("/") if p not in ("", ".")]
    if ".." in raw_parts:
        raise ArchiveRejected("PATH_TRAVERSAL", name)
    if not raw_parts:
        return None
    normalized = posixpath.normpath("/".join(raw_parts))
    if normalized.startswith("..") or posixpath.isabs(normalized):
        raise ArchiveRejected("PATH_TRAVERSAL", name)
    if len(raw_parts) > limits.max_depth:
        raise ArchiveRejected("PATH_TOO_DEEP", name[:80])
    return normalized


def canonicalize_archive(
    source: bytes | BinaryIO, limits: ArchiveLimits | None = None
) -> CanonicalArchive:
    """Validate an untrusted ``tar.gz`` and rebuild it canonically, or raise ArchiveRejected."""
    limits = limits or ArchiveLimits()
    stream: BinaryIO = io.BytesIO(source) if isinstance(source, bytes | bytearray) else source
    counted = io.BufferedReader(_CountingReader(stream, limits.max_compressed_bytes))
    # Bound the whole decompressed stream, not only member data: tar headers (including
    # PAX extended headers) are read by the parser before any member is inspected.
    budget = limits.max_uncompressed_bytes + limits.max_members * 4096 + 1024**2
    tar_stream = io.BufferedReader(_CountingReader(
        gzip.GzipFile(fileobj=counted, mode="rb"), budget, "UNCOMPRESSED_TOO_LARGE"))

    out = io.BytesIO()
    files: dict[str, str] = {}
    dirs: set[str] = set()
    implied: set[str] = set()  # ancestors of every entry seen so far
    total = 0
    members = 0
    try:
        with (
            tarfile.open(fileobj=tar_stream, mode="r|") as src,
            gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as gz,
            tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as dst,
        ):
            for member in src:
                members += 1
                if members > limits.max_members:
                    raise ArchiveRejected("TOO_MANY_MEMBERS", f">{limits.max_members}")
                path = normalize_member_path(member.name, limits)
                if member.issym() or member.islnk():
                    raise ArchiveRejected("LINK_NOT_ALLOWED", member.name)
                if not (member.isreg() or member.isdir()):
                    raise ArchiveRejected("SPECIAL_FILE_NOT_ALLOWED", member.name)
                if member.issparse():
                    raise ArchiveRejected("SPECIAL_FILE_NOT_ALLOWED", f"sparse {member.name}")
                if path is None:
                    if member.isdir():
                        continue  # the workspace root itself: never restored
                    raise ArchiveRejected("BAD_PATH", "file entry for archive root")
                if path in files or path in dirs:
                    raise ArchiveRejected("DUPLICATE_PATH", path)
                if not member.isdir() and path in implied:  # a file where a directory was
                    raise ArchiveRejected("PATH_CONFLICT", path)
                parent = posixpath.dirname(path)
                while parent:
                    if parent in files:
                        raise ArchiveRejected("PATH_CONFLICT", path)
                    implied.add(parent)
                    parent = posixpath.dirname(parent)

                info = tarfile.TarInfo(path)
                info.mtime = max(0, int(member.mtime))
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                if member.isdir():
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    dst.addfile(info)
                    dirs.add(path)
                    continue

                total += member.size
                if total > limits.max_uncompressed_bytes:
                    raise ArchiveRejected(
                        "UNCOMPRESSED_TOO_LARGE", f">{limits.max_uncompressed_bytes}"
                    )
                fileobj = src.extractfile(member)
                if fileobj is None:
                    raise ArchiveRejected("SPECIAL_FILE_NOT_ALLOWED", member.name)
                data = _read_exact(fileobj, member.size)
                info.type = tarfile.REGTYPE
                info.size = len(data)
                info.mode = 0o755 if member.mode & 0o100 else 0o644
                dst.addfile(info, io.BytesIO(data))
                files[path] = hashlib.sha256(data).hexdigest()
            # Read to the end (within the budget) so gzip verifies its CRC/length trailer
            # and a truncated or damaged tail is rejected; after the tar end marker only
            # zero padding may follow.
            while chunk := tar_stream.read(_CHUNK):
                if chunk.strip(b"\0"):
                    raise ArchiveRejected("CORRUPT_ARCHIVE", "data after the tar end marker")
    except ArchiveRejected:
        raise
    except (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile, OSError) as exc:
        raise ArchiveRejected("CORRUPT_ARCHIVE", f"{type(exc).__name__}: {exc}") from exc

    data = out.getvalue()
    return CanonicalArchive(
        data=data,
        sha256=hashlib.sha256(data).hexdigest(),
        file_count=len(files),
        dir_count=len(dirs),
        total_bytes=total,
        manifest=dict(sorted(files.items())),
    )


def _read_exact(fileobj: BinaryIO, size: int) -> bytes:
    chunks = []
    remaining = size
    while remaining > 0:
        chunk = fileobj.read(min(_CHUNK, remaining))
        if not chunk:
            raise ArchiveRejected("CORRUPT_ARCHIVE", "truncated member data")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_members(data: bytes) -> tuple[dict[str, bytes], set[str]]:
    """Files (path -> bytes) and directories of a *canonical* archive, read in memory.

    Only use on archives produced by ``canonicalize_archive`` (regular files and
    directories with validated relative paths); nothing is extracted to disk.
    """
    files: dict[str, bytes] = {}
    dirs: set[str] = set()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar:
            if member.isdir():
                dirs.add(member.name)
            elif member.isreg():
                fileobj = tar.extractfile(member)
                files[member.name] = fileobj.read() if fileobj else b""
    return files, dirs


def empty_archive() -> CanonicalArchive:
    """Canonical archive of an empty workspace (initial recovery point)."""
    out = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT),
    ):
        pass
    return canonicalize_archive(out.getvalue())
