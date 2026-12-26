"""Analyze native histories and keep verified, deduplicated local snapshots."""

import argparse
import contextlib
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
import time
import zlib

import native_analyze as analyzer
import native_history as history
import native_pack as pack
from native_sources import _checked

MIB = pack.MIB
LIVE_ROOTS = (
    ".codex",
    ".cursor",
    ".claude",
    ".gemini",
    "Library/Application Support/Cursor",
    ".config/Cursor",
    "AppData/Roaming/Cursor",
)


def _location(path):
    """Exclude native profile trees, even under alternate homes or case aliases."""
    path = Path(path)
    if ".." in path.parts:
        raise ValueError("parent traversal is not supported")
    path = path.absolute()
    _checked(path)
    normalized = "/" + path.as_posix().casefold().strip("/") + "/"
    if any("/" + suffix.casefold() + "/" in normalized for suffix in LIVE_ROOTS):
        raise ValueError("use a location outside live app profiles")
    return path


def _store(path, create=False):
    store = _location(path)
    if create:
        store.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = store.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise ValueError("choose a dedicated private store (mode 0700)")
    return store


@contextlib.contextmanager
def _locked_store(store):
    """A process exit releases the writer lock. No stale lockfile to remove."""
    import fcntl

    directory = os.open(store, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("another archive writer owns this store") from None
        if any(p.name.startswith(".building-") for p in store.iterdir()):
            raise ValueError("interrupted archive staging directory requires review")
        yield directory
    finally:
        os.close(directory)


def _space(directory, need):
    if shutil.disk_usage(directory).free < need + 256 * MIB:
        raise ValueError("insufficient disk headroom for requested budgets")


def _budgets(directory, sources, scratch, output):
    # Size against one staged source, not the sum of every history ever captured.
    if scratch is None:
        peak = 0
        for source in sources:
            path = Path(source["path"])
            need = analyzer._stat(path).st_size
            if source["sqlite"]:
                wal = analyzer._sidecars(path).get("-wal")
                need = 2 * (need + (wal.st_size if wal else 0))
            peak = max(peak, need)
        scratch = peak + max(64 * MIB, peak // 16)
    if output is None:
        available = shutil.disk_usage(directory).free - scratch - 512 * MIB
        if available <= 0:
            raise ValueError("insufficient disk headroom for automatic budgets")
        output = min(24576 * MIB, available)
    _space(directory, scratch + output)
    return scratch, output


def _restore_space(directory, files):
    # A large set of tiny files can require much more space than its byte sum.
    fs = os.statvfs(directory)
    unit = max(1, fs.f_frsize)
    needed = sum(((f["bytes"] + unit - 1) // unit) * unit for f in files.values())
    if fs.f_files and fs.f_favail < len(files):
        raise ValueError("insufficient free file entries for recovery")
    _space(directory, needed)


def _check_sqlite(path):
    # Only reconstructed private bytes. Never attach to a live database.
    with contextlib.closing(
        sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        if db.execute("PRAGMA integrity_check(1)").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity failure")


def _selection(catalog, members, limit):
    files = catalog.files
    if members is not None:
        if not members or any(pack.member(name) not in files for name in members):
            raise ValueError("unknown or empty member selection")
        files = {name: files[name] for name in dict.fromkeys(members)}
    _decode_budget(catalog, files, limit)
    return files


def _decode_budget(catalog, files, limit, operation="reconstruction"):
    expanded = sum(item["bytes"] for item in files.values())
    dictionaries = sum(catalog.dictionary_bytes(item) for item in files.values())
    if expanded + dictionaries > limit:
        required = (expanded + dictionaries + MIB - 1) // MIB
        raise ValueError(
            f"{operation} of expanded files and dictionaries exceeds --max-expanded-mib (need {required} MiB)"
        )
    return expanded, dictionaries


def _reconstruct(catalog, files, scratch, extracting):
    last = time.monotonic()
    db_count = 0
    with contextlib.closing(pack.Reader(catalog)) as reader:
        for i, (name, item) in enumerate(files.items(), 1):
            path = scratch / name if extracting else scratch / "check.sqlite"
            if extracting:
                path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
            file_hash = hashlib.sha256()
            with contextlib.ExitStack() as stack:
                out = None
                if extracting or item["sqlite"]:
                    out = stack.enter_context(path.open("xb"))
                    os.fchmod(out.fileno(), 0o600)
                for key in item["blocks"]:
                    data = reader.read(key)
                    file_hash.update(data)
                    if out:
                        out.write(data)
            if file_hash.hexdigest() != item["sha256"]:
                raise ValueError("file checksum mismatch")
            if extracting and history.digest_file(path) != item["sha256"]:
                raise ValueError("restored file checksum mismatch")
            if item["sqlite"]:
                _check_sqlite(path)
                db_count += 1
                if not extracting:
                    path.unlink()
            if time.monotonic() - last >= 30:
                history.progress_event(
                    "storage_recovery", completed_files=i, total_files=len(files)
                )
                last = time.monotonic()
    return {
        "snapshot": catalog.latest,
        "files": len(files),
        "sqlite_checked": db_count,
        "expanded_bytes": sum(f["bytes"] for f in files.values()),
        "dictionary_bytes": sum(catalog.dictionary_bytes(f) for f in files.values()),
        "native_import_performed": False,
    }


def _packs(catalog, files):
    required = set()
    for f in files.values():
        for k in f["blocks"]:
            block = catalog.blocks[k]
            required.add(block.directory)
            if block.basis:
                required.add(catalog.blocks[block.basis].directory)
    # Include this generation even when its pack is intentionally empty.
    required.add(next(reversed(catalog.packs)))
    for directory in required:
        size, expected = catalog.packs[directory]
        path = directory / "blocks"
        if (
            pack.checked_file(path).st_size != size
            or history.digest_file(path) != expected
        ):
            raise ValueError("pack checksum mismatch")


class _Count:
    """Discard gzip output immediately. No second archive to store or remove."""

    def __init__(self):
        self.size = 0

    def write(self, data):
        self.size += len(data)
        return len(data)


class _MemberStream(io.RawIOBase):
    def __init__(self, reader, record):
        self.reader = reader
        self.keys = iter(record["blocks"])
        self.pending = memoryview(b"")
        self.digest = hashlib.sha256()

    def readable(self):
        return True

    def readinto(self, buf):
        if not self.pending:
            key = next(self.keys, None)
            if key is None:
                return 0
            self.pending = memoryview(self.reader.read(key))
            self.digest.update(self.pending)
        n = min(len(buf), len(self.pending))
        buf[:n] = self.pending[:n]
        self.pending = self.pending[n:]
        return n


def compare(store, snapshot=None, limit=65536 * MIB):
    """Measure the portable gzip/TAR payload for exactly these captured bytes."""
    catalog = pack.Catalog.load(_store(store), snapshot)
    if not catalog.latest:
        raise ValueError("empty archive store")
    generation = catalog.snapshots[-1]
    files = catalog.whole_files
    total, dictionary_bytes = _decode_budget(
        catalog, files, pack.number(limit, 1), "comparison"
    )
    counter = _Count()
    last = time.monotonic()
    # Same gzip defaults, PAX headers, discovery order and file-skip rule as
    # history backup. Compare compressed payload, excluding legacy metadata.
    with contextlib.ExitStack() as stack:
        reader = stack.enter_context(contextlib.closing(pack.Reader(catalog)))
        gz = stack.enter_context(
            gzip.GzipFile(fileobj=counter, mode="wb", filename="", mtime=0)
        )
        tar = stack.enter_context(
            tarfile.open(fileobj=gz, mode="w|", format=tarfile.PAX_FORMAT)
        )
        for i, (name, record) in enumerate(files.items(), 1):
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = record["bytes"], 0o600, 0
            stream = _MemberStream(reader, record)
            with io.BufferedReader(stream, buffer_size=65536) as data:
                tar.addfile(info, data)
            if stream.digest.hexdigest() != record["sha256"]:
                raise ValueError("file checksum mismatch")
            if time.monotonic() - last >= 30:
                history.progress_event(
                    "storage_comparison",
                    completed_files=i,
                    total_files=len(files),
                    payload_bytes=counter.size,
                )
                last = time.monotonic()
    added = generation["pack_bytes"] + generation["index_bytes"]
    return dict(
        snapshot=catalog.latest,
        whole_files=len(files),
        expanded_bytes=total,
        dictionary_bytes=dictionary_bytes,
        history_payload_bytes=counter.size,
        added_bytes=added,
        difference_bytes=counter.size - added,
        history_metadata_included=False,
        storage_index_included=True,
    )


def _publish_restore(stage, destination):
    """Reserve the new directory. Do not replace a concurrent user's directory."""
    destination.mkdir(mode=0o700)
    ident = destination.lstat()
    try:
        if not os.path.samestat(ident, destination.lstat()):
            raise ValueError("changed reservation")
        os.rename(stage, destination)
    finally:
        if (
            stage.exists()
            and destination.exists()
            and os.path.samestat(ident, destination.lstat())
        ):
            destination.rmdir()


def recover(store, snapshot=None, members=None, destination=None, limit=65536 * MIB):
    store = _store(store)
    catalog = pack.Catalog.load(store, snapshot)
    if not catalog.latest:
        raise ValueError("empty archive store")
    files = _selection(catalog, members, pack.number(limit, 1))
    if destination is not None:
        destination = _location(destination)
        if destination.exists() or any(
            p.exists() and store.samefile(p) for p in destination.parents
        ):
            raise ValueError("restore into a new directory outside the archive store")
        destination.parent.mkdir(parents=True, exist_ok=True)
        _restore_space(destination.parent, files)
        with tempfile.TemporaryDirectory(
            prefix=".recover-", dir=destination.parent
        ) as scratch:
            stage = Path(scratch) / "files"
            stage.mkdir(mode=0o700)
            receipt = _reconstruct(catalog, files, stage, True)
            _location(destination)
            _publish_restore(stage, destination)
        return {"status": "restored", **receipt}
    if members is None:
        _packs(catalog, files)
    size = max((f["bytes"] for f in files.values() if f["sqlite"]), default=0)
    with tempfile.TemporaryDirectory(prefix="contrail-verify-") as scratch:
        root = Path(scratch).resolve()
        _space(root, size)
        return {"status": "verified", **_reconstruct(catalog, files, root, False)}


@contextlib.contextmanager
def _reader(path, destination, limit):
    # A mode=ro SQLite connection can still create SHM/WAL on a writable
    # volume. Open only the isolated generation, including any committed WAL.
    with analyzer.private_db(
        path, analyzer._clone_function(), directory=destination.parent, limit=limit
    ) as db:
        yield db, False


def _snapshot(source, path, budget):
    if not source["sqlite"]:
        original = Path(source["path"])
        automation = source["relative"].startswith(".codex/automations/")
        if automation or original.lstat().st_size >= MIB:
            analyzer.stage_file(original, path, budget, single_link=automation)
            return {"finished_utc": history.utc()}
    result = history.snapshot_file(
        source, path, budget, deadline_seconds=300, reader=_reader
    )
    if source["sqlite"]:
        result["boundary"] = (
            "Stable private database and WAL copy; committed transactions only"
        )
    return result


def _failure(error):
    """Avoid exposing profile paths, identifiers or SQLite contents in logs."""
    if isinstance(error, FileNotFoundError):
        return "required source or archive file is missing"
    if isinstance(error, (KeyError, TypeError, RecursionError)):
        return "invalid archive metadata"
    if isinstance(error, PermissionError):
        return "permission denied"
    if isinstance(error, OSError):
        return "filesystem error" + (f" ({error.errno})" if error.errno else "")
    if isinstance(error, sqlite3.Error):
        return "SQLite " + getattr(error, "sqlite_errorname", "read failure")
    message = str(error)
    if message.startswith("unrecognized") and "schema" in message:
        return message.split(":")[0]
    if any(x in message for x in ("/", "\\", "\n", "\r")):
        return "invalid or unsafe path or input"
    return message[:180]


def _check_recipe(path, previous, current, keys, expected):
    """Check every boundary against private source bytes while they are available.

    A cloud parent may have only its authenticated index on this device. The
    parent already passed readback. Recheck the hashes of reused blocks against
    this capture and independently decode the new pack after transfer.
    """
    file_hash = hashlib.sha256()
    with path.open("rb") as stream:
        for key in keys:
            size = previous[key].size if key in previous else current[key][0]
            data = stream.read(size)
            if len(data) != size or pack.sha(data) != key:
                raise ValueError("source block recipe mismatch")
            file_hash.update(data)
        if stream.read(1) or file_hash.hexdigest() != expected:
            raise ValueError("source file recipe mismatch")


def _build(
    home,
    stage,
    catalog,
    apps,
    identity,
    scratch,
    output,
    limit,
    codec,
    *,
    released=False,
):
    inventory = history.discover(home, include_automation_sessions=True)
    sources = sorted(
        (s for s in inventory["sources"] if s["app"] in apps),
        key=lambda s: (s["app"] != "antigravity", s["relative"]),
    )
    if not sources:
        raise ValueError("no supported history found for this scope")
    if len(sources) > pack.MAX_FILES:
        raise ValueError("too many history files")
    names = {pack.member(s["relative"]) for s in sources}
    if len(names) != len(sources):
        raise ValueError("duplicate source paths")
    scratch, output = _budgets(stage, sources, scratch, output)
    rollouts = analyzer.RolloutPaths(sources)

    def new_rollouts():
        # A thread can start while earlier apps are being captured. Append
        # newly discovered transcripts to the work queue. Every original
        # source remains required, including files that have since moved.
        offset = len(sources)
        fresh = history.discover(home, include_automation_sessions=True)
        for candidate in fresh["sources"]:
            if (
                candidate["app"] != "codex"
                or analyzer._category(candidate) != "transcripts"
            ):
                continue
            name = pack.member(candidate["relative"])
            if name in names:
                continue
            if len(sources) >= pack.MAX_FILES:
                raise ValueError("too many history files")
            names.add(name)
            sources.append(candidate)
        return sources[offset:]

    changes = {}
    total = 0
    new = 0
    last = time.monotonic()
    history.progress_event("storage_capture", total_files=len(sources))
    with (stage / "blocks").open("xb") as stream, contextlib.closing(
        pack.Reader(catalog)
    ) as prior:
        os.fchmod(stream.fileno(), 0o600)
        # A released parent has no local payload. Never read an unavailable
        # dictionary or substitute unverified bytes from a live profile.
        writer = pack.Writer(
            stream, catalog.blocks, output, codec, reader=None if released else prior
        )
        with tempfile.TemporaryDirectory(dir=stage) as private:
            path = Path(private) / "snapshot"
            for i, source in enumerate(sources, 1):
                name = source["relative"]
                try:
                    boundary = _snapshot(source, path, scratch)
                except (OSError, ValueError, sqlite3.Error) as exc:
                    raise ValueError(
                        "snapshot failed for "
                        + source["app"]
                        + " member "
                        + pack.sha(name.encode())[:12]
                        + ": "
                        + _failure(exc)
                    ) from None
                if source["sqlite"] and name.startswith(".codex/state_"):
                    with contextlib.closing(
                        sqlite3.connect(
                            path.as_uri() + "?mode=ro&immutable=1", uri=True
                        )
                    ) as db:
                        db.execute("PRAGMA trusted_schema=OFF")
                        rollouts.check(db, refresh=new_rollouts)
                size = path.stat().st_size
                total += size
                if total > limit:
                    raise ValueError("snapshot exceeds --max-expanded-mib")
                old = catalog.files.get(name)
                if (
                    old
                    and (old["bytes"], old["app"], old["sqlite"])
                    == (size, source["app"], source["sqlite"])
                    and old["sha256"] == history.digest_file(path)
                ):
                    # Retain the previous block recipe, even across encoder changes.
                    writer.reused += size
                else:
                    size, key, blocks = writer.capture(
                        path,
                        sqlite=source["sqlite"],
                        prior_blocks=old["blocks"] if old and old["sqlite"] else (),
                    )
                    if released:
                        _check_recipe(path, catalog.blocks, writer.blocks, blocks, key)
                        if source["sqlite"]:
                            _check_sqlite(path)
                    new += old is None
                    changes[name] = dict(
                        app=source["app"],
                        sqlite=source["sqlite"],
                        bytes=size,
                        sha256=key,
                        blocks=blocks,
                        captured_utc=boundary["finished_utc"],
                    )
                    if source["sqlite"]:
                        changes[name]["boundary"] = boundary["boundary"]
                        if "history_projection" in boundary:
                            changes[name]["history_projection"] = boundary[
                                "history_projection"
                            ]
                path.unlink()
                if time.monotonic() - last >= 30:
                    history.progress_event(
                        "storage_capture",
                        app=source["app"],
                        completed_files=i,
                        total_files=len(sources),
                        pack_bytes=stream.tell(),
                    )
                    last = time.monotonic()
        stream.flush()
        os.fsync(stream.fileno())
        stored = stream.tell()
    missing = sorted(catalog.files.keys() - names)
    index = dict(
        format=pack.FORMAT,
        parent=catalog.latest,
        home_sha256=identity,
        apps=apps,
        created_utc=history.utc(),
        files=changes,
        blocks=writer.blocks,
        pack_sha256=writer.pack_hash.hexdigest(),
        absent=missing,
        versions=inventory["versions"],
        discovery=analyzer.coverage(inventory),
        codex_rollout_paths=rollouts.counts,
    )
    checksum, metadata = pack.write_index(stage, index, output - stored)
    changed_bytes = sum(r["bytes"] for r in changes.values())
    # Count repeated references at their actual encoded lengths. This separates
    # block reuse from whole files the legacy incremental would already skip.
    encoded = sum(
        catalog.blocks[k].stored if k in catalog.blocks else writer.blocks[k][1]
        for f in changes.values()
        for k in f["blocks"]
    )
    summary = dict(
        new_files=new,
        changed_files=len(changes) - new,
        unchanged_files=len(sources) - len(changes),
        absent_files=len(missing),
        codex_rollout_paths=rollouts.counts,
        **analyzer.coverage(inventory),
        changed_file_bytes=changed_bytes,
        unchanged_file_bytes=total - changed_bytes,
        reused_changed_bytes=changed_bytes - writer.unique,
        changed_blocks_encoded_bytes=encoded,
        encoded_bytes_avoided=encoded - stored,
        dictionary_blocks_written=writer.dictionary_blocks,
        dictionary_bytes_avoided=writer.dictionary_saved,
        prior_block_bytes=writer.reused,
        repeated_block_bytes=writer.repeated,
        new_block_bytes=writer.unique,
        pack_bytes=stored,
        index_bytes=metadata,
        added_bytes=stored + metadata,
        compression=codec,
        scratch_budget_bytes=scratch,
        output_budget_bytes=output,
    )
    return f"{len(catalog.snapshots)+1:08d}-{checksum}", summary


def archive(
    home,
    store,
    apps=None,
    scratch=None,
    output=None,
    limit=65536 * MIB,
    codec=None,
):
    home = Path(home)
    if not home.is_absolute() or ".." in home.parts or not _checked(home):
        raise ValueError("expected an absolute home directory")
    pack.number(limit, 1)
    for value in (scratch, output):
        if value is not None:
            pack.number(value, 1)
    apps = sorted(set(pack.APPS if apps is None else apps))
    codec = codec or ("zstd" if pack.zstd else "zlib")
    identity = pack.sha(os.fsencode(home))
    if not apps or not set(apps).issubset(pack.APPS):
        raise ValueError("unknown app scope")
    if codec not in ("zlib", "zstd") or (codec == "zstd" and pack.zstd is None):
        raise ValueError(
            "compression codec unavailable; Zstandard requires Python 3.14+"
        )
    store = _store(store, create=True)
    with _locked_store(store) as directory:
        catalog = pack.Catalog.load(store)
        if catalog.identity and catalog.identity != (identity, apps):
            raise ValueError("different home or app scope; use a separate store")
        with tempfile.TemporaryDirectory(prefix=".building-", dir=store) as scratch_dir:
            stage = Path(scratch_dir) / "generation"
            stage.mkdir(mode=0o700)
            name, result = _build(
                home, stage, catalog, apps, identity, scratch, output, limit, codec
            )
            catalog.apply(stage, name)
            files = _selection(catalog, None, limit)
            _packs(catalog, files)
            receipt = _reconstruct(catalog, files, Path(scratch_dir), False)
            stage_fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(stage_fd)
            finally:
                os.close(stage_fd)
            if _checked(store / name) or not os.path.samestat(
                os.fstat(directory), store.lstat()
            ):
                raise ValueError("archive store changed during capture")
            os.rename(stage, store / name)
            os.fsync(directory)
        return {
            "status": "verified",
            "required_expanded_mib": catalog.snapshots[-1]["required_expanded_mib"],
            **receipt,
            **result,
        }


def main():
    parser = argparse.ArgumentParser(prog="contrail storage", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("analyze", "measure supported history without modifying it"),
        ("archive", "append and verify a deduplicated snapshot in a private store"),
        ("list", "show snapshot IDs without opening payloads"),
        ("compare", "measure the equivalent history backup payload without saving it"),
        ("catalog", "list private home-relative file names for recovery"),
        ("verify", "verify snapshot bytes and SQLite integrity"),
        ("restore", "recover into a new directory, never a running app"),
    ):
        cmd = commands.add_parser(name, help=help_text)
        if name in ("analyze", "archive"):
            cmd.add_argument("--home", type=Path, default=Path.home())
            cmd.add_argument("--app", choices=pack.APPS, action="append")
        if name == "analyze":
            cmd.add_argument(
                "--summary",
                action="store_true",
                help="print a compact terminal report instead of JSON",
            )
            cmd.add_argument(
                "--scratch-mib",
                type=int,
                help="explicit per-database copy budget for --deep",
            )
            cmd.add_argument(
                "--deep",
                action="store_true",
                help="hash files and check Codex text repetition",
            )
        else:
            cmd.add_argument("--store", type=Path, required=True)
        if name in ("catalog", "verify", "restore", "compare"):
            cmd.add_argument("--snapshot", help="exact ID (default latest)")
        if name in ("archive", "verify", "restore", "compare"):
            cmd.add_argument(
                "--max-expanded-mib",
                type=int,
                default=65536,
                help="limit decoded file and dictionary bytes in MiB (default 65536)",
            )
        if name == "archive":
            cmd.add_argument(
                "--scratch-mib",
                type=int,
                help="default sizes to the largest file or database plus WAL",
            )
            cmd.add_argument(
                "--output-mib",
                type=int,
                help="default fits available space, up to 24 GiB",
            )
            cmd.add_argument("--codec", choices=("zlib", "zstd"))
        if name in ("verify", "restore"):
            cmd.add_argument(
                "--member", action="append", help="exact member path, repeatable"
            )
        if name == "restore":
            cmd.add_argument("--destination", type=Path, required=True)
        if name == "catalog":
            cmd.add_argument("--contains", default="")
            cmd.add_argument("--limit", type=int, default=100)
            cmd.add_argument("--offset", type=int, default=0)
    args = parser.parse_args()
    if args.command == "analyze":
        result = analyzer.analyze(
            args.home,
            args.app,
            deep=args.deep,
            scratch=args.scratch_mib * MIB if args.scratch_mib is not None else None,
        )
        if args.summary:
            print(analyzer.summary(result))
            return
    elif args.command == "archive":
        result = archive(
            args.home,
            args.store,
            args.app,
            args.scratch_mib * MIB if args.scratch_mib is not None else None,
            args.output_mib * MIB if args.output_mib is not None else None,
            args.max_expanded_mib * MIB,
            args.codec,
        )
    elif args.command == "list":
        result = {"snapshots": pack.Catalog.load(_store(args.store)).snapshots}
    elif args.command == "compare":
        result = compare(args.store, args.snapshot, args.max_expanded_mib * MIB)
    elif args.command == "catalog":
        catalog = pack.Catalog.load(_store(args.store), args.snapshot)
        names = sorted(name for name in catalog.files if args.contains in name)
        start = pack.number(args.offset)
        end = start + pack.number(args.limit, 1, 10000)
        result = {
            "snapshot": catalog.latest,
            "matched": len(names),
            "files": [
                dict(
                    name=k,
                    bytes=catalog.files[k]["bytes"],
                    dictionary_bytes=catalog.dictionary_bytes(catalog.files[k]),
                    sha256=catalog.files[k]["sha256"],
                )
                for k in names[start:end]
            ],
        }
    else:
        result = recover(
            args.store,
            args.snapshot,
            args.member,
            getattr(args, "destination", None),
            args.max_expanded_mib * MIB,
        )
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (
        ValueError,
        OSError,
        sqlite3.Error,
        KeyError,
        TypeError,
        zlib.error,
        EOFError,
        RecursionError,
    ) as error:
        print(
            json.dumps({"status": "failed", "error": _failure(error)}), file=sys.stderr
        )
        sys.exit(1)
