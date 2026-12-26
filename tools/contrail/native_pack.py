"""Immutable local history packs. No app access or network dependencies."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import NamedTuple, Optional
import zlib

import native_history as history
from native_sources import _checked

try:
    from compression import zstd
except ImportError:  # Archives written by older Python still work on newer Python.
    zstd = None

MIB = 1024**2
BLOCK = MIB
MIN_BLOCK = 64 * 1024
# Nine 2-bit symbols give an anchor about every 256 KiB on uniform data.
# Only the split uses this lossy mapping. SHA-256 always covers the real bytes.
_CLASSES = bytes(i & 3 for i in range(256))
_ANCHOR = bytes((2, 0, 3, 2, 1, 3, 0, 2, 1))
MAX_INDEX = 192 * MIB
MAX_FILES = 1_000_000
LEGACY_FORMAT = "contrail-storage-v1"
FORMAT = "contrail-storage-v2"
APPS = ("codex", "cursor-cli", "cursor-desktop", "claude-code", "antigravity")
ID = re.compile(r"[0-9]{8}-[0-9a-f]{64}")
_HEX = re.compile(r"[0-9a-f]{64}")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def number(value, minimum=0, maximum=2**63 - 1):
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not minimum <= value <= maximum
    ):
        raise ValueError("invalid archive size")
    return value


def digest(value):
    if not isinstance(value, str) or not _HEX.fullmatch(value):
        raise ValueError("invalid SHA-256")
    return value


def member(name):
    if not isinstance(name, str) or len(name) > 4096:
        raise ValueError("invalid member")
    history.safe_name(name)
    # Only home-relative records. Reject drive-qualified paths on every platform.
    if ":" in name.split("/")[0] or len(name.split("/")) < 2:
        raise ValueError("invalid member root")
    return name


def checked_file(path):
    info = _checked(path)
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("missing or unsafe archive file")
    return info


def _inflate(data, size):
    decoder = zlib.decompressobj()
    raw = decoder.decompress(data, size + 1)
    if len(raw) > size or not decoder.eof or decoder.unused_data:
        raise ValueError("invalid or oversized compressed data")
    return raw


def encode(raw, codec):
    if codec == "zstd":
        if zstd is None:
            raise ValueError("Zstandard requires Python 3.14+ with compression.zstd")
        result = zstd.compress(raw, level=3)
    elif codec == "zlib":
        result = zlib.compress(raw, level=4)
    else:
        raise ValueError("unknown compression")
    return (codec, result) if len(result) < len(raw) else ("raw", raw)


def decode(data, codec, size, basis=None):
    if codec == "raw":
        return data
    if codec == "zlib":
        return _inflate(data, size)
    if codec not in ("zstd", "zstd-dict") or zstd is None:
        raise ValueError(
            "Zstandard recovery requires Python 3.14+ with compression.zstd"
        )
    try:
        kwargs = {}
        if codec == "zstd-dict":
            if basis is None or len(basis) != size or size != BLOCK:
                raise ValueError("invalid dictionary size")
            kwargs["zstd_dict"] = zstd.ZstdDict(basis, is_raw=True)
        decoder = zstd.ZstdDecompressor(
            options={zstd.DecompressionParameter.window_log_max: 20}, **kwargs
        )
        raw = decoder.decompress(data, size + 1)
        if not decoder.eof or decoder.unused_data or len(raw) > size:
            raise ValueError("invalid or oversized Zstandard block")
        return raw
    except zstd.ZstdError as exc:
        raise ValueError("invalid Zstandard block") from exc


class Block(NamedTuple):
    directory: Path
    offset: int
    stored: int
    size: int
    codec: str
    basis: Optional[str] = None


def chunks(stream):
    """Re-synchronize after insertions without scanning each byte in Python."""
    pending = b""
    symbols = b""
    for data in iter(lambda: stream.read(BLOCK), b""):
        if not pending and len(data) < MIN_BLOCK:
            yield data
            return
        pending += data
        symbols += data.translate(_CLASSES)
        pos = 0
        while pos + MIN_BLOCK <= len(pending):
            end = pos + BLOCK
            mark = symbols.find(_ANCHOR, pos + MIN_BLOCK - len(_ANCHOR), end)
            if mark >= 0:
                end = mark + len(_ANCHOR)
            elif end > len(pending):
                break
            yield pending[pos:end]
            pos = end
        pending = pending[pos:]
        symbols = symbols[pos:]
    if pending:
        yield pending


class Writer:
    """Write one sequential pack, indexing only first occurrences."""

    def __init__(self, stream, previous, limit, codec, reader=None):
        self.stream = stream
        self.previous = previous
        self.limit = limit
        self.codec = codec
        self.blocks = {}
        self.pack_hash = hashlib.sha256()
        self.unique = 0
        self.reused = 0
        self.repeated = 0
        self.reader = reader
        self.dictionary_saved = 0
        self.dictionary_blocks = 0

    def _encode(self, raw, prior_key):
        tag, wire = encode(raw, self.codec)
        if (
            self.codec != "zstd"
            or prior_key is None
            or len(raw) != BLOCK
            or len(wire) < 4096
            or self.reader is None
        ):
            return tag, wire, None
        # SQLite can move otherwise identical records during compaction. Use
        # an independent block from the same offset, never a dictionary chain.
        base = self.previous[prior_key].basis or prior_key
        if self.previous[base].size != BLOCK:
            return tag, wire, None
        dictionary = zstd.ZstdDict(self.reader.read(base), is_raw=True)
        delta = zstd.compress(raw, level=3, zstd_dict=dictionary)
        # A second block read must earn its cost. Avoid small or marginal wins.
        saved = len(wire) - len(delta)
        if saved < 1024 or saved * 5 < len(wire):
            return tag, wire, None
        self.dictionary_saved += saved
        self.dictionary_blocks += 1
        return "zstd-dict", delta, base

    def capture(self, path, *, sqlite=False, prior_blocks=()):
        file_hash = hashlib.sha256()
        keys = []
        size = 0
        with path.open("rb") as f:
            for raw in iter(lambda: f.read(BLOCK), b"") if sqlite else chunks(f):
                size += len(raw)
                file_hash.update(raw)
                key = sha(raw)
                keys.append(key)
                if key in self.previous:
                    self.reused += len(raw)
                elif key in self.blocks:
                    self.repeated += len(raw)
                else:
                    i = len(keys) - 1
                    prior = (
                        prior_blocks[i] if sqlite and i < len(prior_blocks) else None
                    )
                    codec, wire, basis = self._encode(raw, prior)
                    if self.stream.tell() + len(wire) > self.limit:
                        raise ValueError("archive exceeds --output-mib")
                    self.stream.write(wire)
                    self.pack_hash.update(wire)
                    self.unique += len(raw)
                    self.blocks[key] = [len(raw), len(wire), codec]
                    if basis:
                        self.blocks[key].append(basis)
        return size, file_hash.hexdigest(), keys


def write_index(directory, data, remaining):
    raw = json.dumps(data, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > MAX_INDEX:
        raise ValueError("snapshot index too large")
    wire = zlib.compress(raw, level=3)
    if len(wire) > min(MAX_INDEX, remaining):
        raise ValueError("snapshot index exceeds output budget")
    with (directory / "index.zlib").open("xb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(wire)
        f.flush()
        os.fsync(f.fileno())
    return sha(wire), len(wire)


def _distinct(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate index field")
    return result


def read_index(directory, snapshot):
    path = directory / "index.zlib"
    if checked_file(path).st_size > MAX_INDEX:
        raise ValueError("oversized index")
    with path.open("rb") as f:
        wire = f.read(MAX_INDEX + 1)
    if len(wire) > MAX_INDEX or sha(wire) != snapshot[9:]:
        raise ValueError("index hash mismatch")
    return json.loads(_inflate(wire, MAX_INDEX), object_pairs_hook=_distinct)


def generations(store, through=None):
    """Numbers are consecutive. An interrupted private staging tree is never visible."""
    ids = []
    for p in store.iterdir():
        if p.name == ".DS_Store" or p.name.startswith(".building-"):
            continue
        if through and ID.fullmatch(p.name) and p.name[:8] > through[:8]:
            continue
        if not ID.fullmatch(p.name) or p.is_symlink() or not p.is_dir():
            raise ValueError("expected a dedicated archive store")
        ids.append(p.name)
    ids.sort()
    for i, name in enumerate(ids, 1):
        if not name.startswith(f"{i:08d}-"):
            raise ValueError("missing or conflicting snapshot generation")
    return ids


class Catalog:
    """Each delta contains only new blocks, changed files and absent names.

    Old versions remain recoverable by ID. A restore never overlays a missing
    file from yesterday onto today's snapshot.
    """

    def __init__(self):
        self.blocks = {}
        self.packs = {}
        self.files = {}
        self.removed = {}
        self.whole_files = {}
        self.snapshots = []
        self.identity = None

    @property
    def latest(self):
        return self.snapshots[-1]["snapshot"] if self.snapshots else None

    def dictionary_bytes(self, record):
        # Charge every read, including repeated occurrences of the same key.
        return sum(
            self.blocks[key].size for key in record["blocks"] if self.blocks[key].basis
        )

    @classmethod
    def load(cls, store, snapshot=None):
        if snapshot is not None and not ID.fullmatch(snapshot):
            raise ValueError("expected a complete snapshot ID")
        result = cls()
        for name in generations(store, snapshot):
            result.apply(store / name, name)
        if snapshot is not None and result.latest != snapshot:
            raise ValueError("unknown snapshot")
        return result

    def apply(self, directory, snapshot):
        index = read_index(directory, snapshot)
        if (
            not isinstance(index, dict)
            or not isinstance(index.get("blocks"), dict)
            or not isinstance(index.get("files"), dict)
            or not isinstance(index.get("absent"), list)
            or not isinstance(index.get("created_utc"), str)
        ):
            raise ValueError("invalid snapshot index")
        if (
            index["format"] not in (LEGACY_FORMAT, FORMAT)
            or index["parent"] != self.latest
        ):
            raise ValueError("wrong format or parent")
        legacy = index["format"] == LEGACY_FORMAT
        if legacy and self.snapshots and self.snapshots[-1]["format"] != LEGACY_FORMAT:
            raise ValueError("incompatible format downgrade")
        scope = index["apps"]
        if not scope or not set(scope).issubset(APPS) or sorted(set(scope)) != scope:
            raise ValueError("invalid app scope")
        identity = (digest(index["home_sha256"]), scope)
        if self.identity is not None and self.identity != identity:
            raise ValueError("different home or app scope")
        self.identity = identity
        offset = 0
        for key, row in index["blocks"].items():
            if not isinstance(row, list) or len(row) not in (3, 4):
                raise ValueError("invalid block definition")
            size, stored, codec = row[:3]
            if digest(key) in self.blocks:
                raise ValueError("invalid block definition")
            number(size, 1, BLOCK)
            number(stored, 1, size)
            basis = None
            if not legacy and codec == "zstd-dict" and len(row) == 4:
                basis = digest(row[3])
                independent = self.blocks.get(basis)
                if (
                    independent is None
                    or independent.directory == directory
                    or independent.basis is not None
                    or independent.size != BLOCK
                    or size != BLOCK
                ):
                    raise ValueError("invalid dictionary reference")
            elif codec not in ("raw", "zlib", "zstd") or len(row) != 3:
                raise ValueError("invalid block definition")
            self.blocks[key] = Block(directory, offset, stored, size, codec, basis)
            offset += stored
        self.packs[directory] = (offset, digest(index["pack_sha256"]))
        changed = index["files"]
        self.whole_files = {}
        unreferenced = set(index["blocks"])
        for name in index["absent"]:
            if name in changed or name not in self.files:
                raise ValueError("invalid absence record")
            # The portable history catalog retains missing names. A byte-identical
            # reappearance would therefore cost no whole-file payload either.
            self.removed[name] = self.files.pop(name)
        for name, record in changed.items():
            member(name)
            if not isinstance(record, dict):
                raise ValueError("invalid file record")
            if record["app"] not in scope or not isinstance(record["sqlite"], bool):
                raise ValueError("invalid file metadata")
            digest(record["sha256"])
            remaining = number(record["bytes"])
            if not isinstance(record["blocks"], list):
                raise ValueError("invalid file block list")
            for key in record["blocks"]:
                block = self.blocks.get(digest(key))
                if (
                    not block
                    or block.size > remaining
                    or (block.size < remaining and block.size < MIN_BLOCK)
                ):
                    raise ValueError("invalid block reference")
                remaining -= block.size
                unreferenced.discard(key)
            if remaining:
                raise ValueError("missing file blocks")
            prior = self.removed.pop(name, None) or self.files.get(name)
            if prior is None or any(
                prior[k] != record[k] for k in ("sha256", "bytes", "app", "sqlite")
            ):
                self.whole_files[name] = record
            self.files[name] = record
            if len(self.files) + len(self.removed) > MAX_FILES:
                raise ValueError("too many members in archive chain")
        if unreferenced:
            raise ValueError("unreferenced data in generation")
        totals = {app: {"files": 0, "sqlite": 0, "bytes": 0} for app in scope}
        for record in self.files.values():
            app = totals[record["app"]]
            app["files"] += 1
            app["sqlite"] += int(record["sqlite"])
            app["bytes"] += record["bytes"]
        expanded = sum(app["bytes"] for app in totals.values())
        dictionaries = sum(self.dictionary_bytes(f) for f in self.files.values())
        self.snapshots.append(
            dict(
                snapshot=snapshot,
                format=index["format"],
                created_utc=index["created_utc"],
                files=len(self.files),
                changed=len(changed),
                absent=len(index["absent"]),
                pack_bytes=offset,
                index_bytes=(directory / "index.zlib").stat().st_size,
                expanded_bytes=expanded,
                dictionary_bytes=dictionaries,
                required_expanded_mib=(expanded + dictionaries + MIB - 1) // MIB,
                by_app=totals,
                apps=scope,
            )
        )


class Reader:
    """Random access by verified offsets, with a bounded number of open packs."""

    def __init__(self, catalog):
        self.catalog = catalog
        self.streams = {}

    def close(self):
        for stream in self.streams.values():
            stream.close()

    def read(self, key):
        block = self.catalog.blocks[key]
        directory = block.directory
        if directory not in self.streams:
            path = directory / "blocks"
            size, _ = self.catalog.packs[directory]
            if checked_file(path).st_size != size:
                raise ValueError("pack size mismatch")
            if len(self.streams) >= 16:
                self.streams.pop(next(iter(self.streams))).close()
            self.streams[directory] = path.open("rb")
        f = self.streams[directory]
        f.seek(block.offset)
        wire = f.read(block.stored)
        if len(wire) != block.stored:
            raise ValueError("truncated block")
        basis = self.read(block.basis) if block.basis else None
        raw = decode(wire, block.codec, block.size, basis)
        if len(raw) != block.size or sha(raw) != key:
            raise ValueError("block checksum mismatch")
        return raw
