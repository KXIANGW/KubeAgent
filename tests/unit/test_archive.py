import gzip
import hashlib
import io
import tarfile

import pytest

from kubeagent.checkpoint.archive import (
    ArchiveLimits,
    ArchiveRejected,
    canonicalize_archive,
    empty_archive,
)


def make_tar(entries, compress=True):
    """entries: list of (TarInfo-kwargs dict, bytes|None)."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for meta, data in entries:
            info = tarfile.TarInfo(meta["name"])
            for key, value in meta.items():
                if key != "name":
                    setattr(info, key, value)
            if data is not None:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            else:
                tar.addfile(info)
    return gzip.compress(raw.getvalue()) if compress else raw.getvalue()


def reg(name, data=b"x", mode=0o644):
    return ({"name": name, "mode": mode}, data)


def directory(name):
    return ({"name": name, "type": tarfile.DIRTYPE, "mode": 0o755}, None)


def code_of(blob, limits=None):
    with pytest.raises(ArchiveRejected) as exc:
        canonicalize_archive(blob, limits)
    return exc.value.code


def test_valid_archive_is_canonicalized():
    blob = make_tar([
        directory("."),
        directory("./src"),
        reg("./src/main.py", b"print('hi')\n", mode=0o4755),  # setuid stripped
        reg("./README.md", "héllo 世界\n".encode()),
        reg("./data.bin", b"\x00\xff" * 10),
    ])
    result = canonicalize_archive(blob)
    assert result.file_count == 3 and result.dir_count == 1
    assert result.manifest["src/main.py"] == hashlib.sha256(b"print('hi')\n").hexdigest()
    assert result.sha256 == hashlib.sha256(result.data).hexdigest()
    with tarfile.open(fileobj=io.BytesIO(result.data), mode="r:gz") as tar:
        members = {m.name: m for m in tar.getmembers()}
    assert "." not in members and "" not in members  # root never restored
    assert members["src/main.py"].mode == 0o755  # no setuid
    assert members["README.md"].mode == 0o644
    assert all(m.uid == 0 and m.gid == 0 for m in members.values())
    # canonical output is idempotent
    again = canonicalize_archive(result.data)
    assert again.sha256 == result.sha256 and again.manifest == result.manifest


def test_empty_archive():
    result = empty_archive()
    assert result.file_count == 0 and result.manifest == {}


@pytest.mark.parametrize(
    ("entries", "code"),
    [
        ([reg("../escape.txt")], "PATH_TRAVERSAL"),
        ([reg("a/../../escape.txt")], "PATH_TRAVERSAL"),
        ([reg("/etc/passwd")], "ABSOLUTE_PATH"),
        ([({"name": "link", "type": tarfile.SYMTYPE, "linkname": "/etc/passwd"}, None)],
         "LINK_NOT_ALLOWED"),
        ([({"name": "inner", "type": tarfile.SYMTYPE, "linkname": "x"}, None)],
         "LINK_NOT_ALLOWED"),
        ([reg("a"), ({"name": "hard", "type": tarfile.LNKTYPE, "linkname": "a"}, None)],
         "LINK_NOT_ALLOWED"),
        ([({"name": "dev", "type": tarfile.CHRTYPE, "devmajor": 1, "devminor": 3}, None)],
         "SPECIAL_FILE_NOT_ALLOWED"),
        ([({"name": "blk", "type": tarfile.BLKTYPE}, None)], "SPECIAL_FILE_NOT_ALLOWED"),
        ([({"name": "fifo", "type": tarfile.FIFOTYPE}, None)], "SPECIAL_FILE_NOT_ALLOWED"),
        ([reg("a.txt"), reg("./a.txt")], "DUPLICATE_PATH"),
        ([reg("a"), reg("a/b")], "PATH_CONFLICT"),
        ([reg("a/b"), reg("a")], "PATH_CONFLICT"),  # child first, then a file as parent
        ([directory("d"), reg("d")], "DUPLICATE_PATH"),
        ([reg("bad\\name")], "BAD_PATH"),
        ([reg("/".join(["d"] * 40) + "/f")], "PATH_TOO_DEEP"),
    ],
)
def test_malicious_entries_rejected(entries, code):
    assert code_of(make_tar(entries)) == code


def test_member_count_limit():
    blob = make_tar([reg(f"f{i}") for i in range(11)])
    assert code_of(blob, ArchiveLimits(max_members=10)) == "TOO_MANY_MEMBERS"


def test_uncompressed_size_limit():
    blob = make_tar([reg("big", b"\x00" * 200_000)])  # compresses very well
    assert len(blob) < 10_000
    assert code_of(blob, ArchiveLimits(max_uncompressed_bytes=100_000)) == (
        "UNCOMPRESSED_TOO_LARGE")


def test_compressed_size_limit():
    import os
    blob = make_tar([reg("rand", os.urandom(300_000))])
    assert code_of(blob, ArchiveLimits(max_compressed_bytes=100_000)) == "COMPRESSED_TOO_LARGE"


@pytest.mark.parametrize("blob", [
    b"",
    b"not a gzip stream at all",
    gzip.compress(b"garbage that is not tar" * 10),
])
def test_corrupt_streams_rejected(blob):
    assert code_of(blob) == "CORRUPT_ARCHIVE"


def test_truncated_stream_rejected():
    blob = make_tar([reg("a", b"y" * 50_000)], compress=False)
    truncated = gzip.compress(blob[: len(blob) // 2])
    assert code_of(truncated) == "CORRUPT_ARCHIVE"


def test_huge_pax_header_is_bounded():
    """Tar headers count against the decompressed budget, not only member data."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        info = tarfile.TarInfo("a")
        info.pax_headers = {"comment": "x" * 3_000_000}
        info.size = 1
        tar.addfile(info, io.BytesIO(b"y"))
    blob = gzip.compress(raw.getvalue())
    assert len(blob) < 50_000
    limits = ArchiveLimits(max_uncompressed_bytes=100_000, max_members=10)
    assert code_of(blob, limits) == "UNCOMPRESSED_TOO_LARGE"


@pytest.mark.parametrize("damage", ["crc", "cut_trailer", "data_after_end"])
def test_damaged_tail_rejected(damage):
    """The tar end marker is not the end: gzip's CRC/length trailer is verified too."""
    good = make_tar([reg("a.py", b"print(1)\n")])
    if damage == "crc":
        blob = good[:-8] + bytes(b ^ 0xFF for b in good[-8:-4]) + good[-4:]
    elif damage == "cut_trailer":
        blob = good[:-4]
    else:
        raw = make_tar([reg("a.py", b"print(1)\n")], compress=False)
        blob = gzip.compress(raw + b"hidden" + b"\0" * 506)
    assert code_of(blob) == "CORRUPT_ARCHIVE"
    assert canonicalize_archive(good).file_count == 1
