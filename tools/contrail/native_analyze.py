"""Aggregate storage measurements for allowlisted native history files."""

from collections import Counter, defaultdict
from contextlib import closing, contextmanager
import ctypes
import hashlib
from itertools import combinations
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
from typing import Iterable, Optional

import native_sources

_CHUNK_BYTES = 1024 * 1024
_MAX_COPY_BYTES = 1024**3
_SIDECARS = {"-wal": "sqlite_wal", "-shm": "sqlite_shm", "-journal": "sqlite_journal"}
_FIELDS = ("title", "preview", "first_user_message")
_PAIRS = tuple(combinations(_FIELDS, 2))


def _size(value):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:,} B" if unit == "B" else f"{value:,.2f} {unit}"
        value /= 1024


def _count(n, singular, plural=None):
    unit = singular if n == 1 else (plural or singular + "s")
    return f"{n:,} {unit}"


def summary(report):
    """Terminal view of the same aggregate result, without paths or content."""
    columns = "{:<16} {:>10} {:>14} {:>14} {:>14}"
    rows = [
        "Supported native history",
        columns.format("App", "Files", "Logical", "Databases", "Transcripts"),
    ]
    for app, data in report["apps"].items():
        totals = data["total"]
        categories = data["categories"]
        database = sum(
            v["logical_bytes"] for k, v in categories.items() if k.startswith("sqlite_")
        )
        transcripts = categories.get("transcripts", {}).get("logical_bytes", 0)
        rows.append(
            columns.format(
                app,
                f'{totals["files"]:,}',
                _size(totals["logical_bytes"]),
                _size(database),
                _size(transcripts),
            )
        )
    total = report["total"]
    rows.extend(
        [
            "",
            f'{_size(total["logical_bytes"])} in {_count(total["files"], "file")} including database sidecars.',
            f'Capture needs at least {report["scratch_floor_mib"]:,} MiB of scratch space before growth and output.',
        ]
    )
    if report["deep"]:
        same = report["exact_file_duplicates"]
        rows.append(
            f'{_size(same["duplicate_logical_bytes"])} repeated across ordinary files. '
            f'{_count(same["skipped_files"], "candidate")} skipped.'
        )
        text = report["codex_thread_repetition"]
        if text["databases_found"]:
            skipped = sum(text["databases_skipped"].values())
            rows.append(
                f'{_size(text["repeated_logical_bytes"])} repeated within Codex thread fields. '
                f'{_count(text["rows_examined"], "row")} checked, {_count(skipped, "database")} skipped.'
            )
            paths = text["rollout_paths"]
            rows.append(
                f'{paths["unmatched"]:,} unmatched Codex transcript paths in '
                f'{paths["examined"]:,} references. '
                f'{paths["automation_files"]:,} automation transcripts discovered.'
            )
        rows.append(
            "Repeated bytes do not predict how much disk space deletion would free."
        )
    else:
        rows.append(
            "Use --deep to measure file duplicates and repeated Codex thread fields."
        )
    notices = report["discovery"]
    rows.append(
        f'{_count(notices["unsupported_notices"], "coverage notice")} across all profiles. '
        f'{_count(sum(notices["unavailable_entries"].values()), "entry", "entries")} unavailable.'
    )
    rows.append("Read-only scan. No native files removed.")
    return "\n".join(rows)


class _Skipped(ValueError):
    """A fixed reason suitable for aggregate reporting."""


def _stat(path: Path) -> os.stat_result:
    info = native_sources._checked(path)
    if info is None:
        raise FileNotFoundError()
    if not stat.S_ISREG(info.st_mode):
        raise _Skipped("unsafe_entry")
    return info


def _identity(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino)


def _generation(info: os.stat_result) -> tuple:
    return (
        *_identity(info),
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_nlink,
    )


@contextmanager
def _source(path: Path, expected: os.stat_result):
    """Open through no-follow directory descriptors and verify the leaf."""
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        raise _Skipped("safe_open_unavailable")
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(path.anchor, dir_flags)
    try:
        for part in path.parts[1:-1]:
            next_directory = os.open(part, dir_flags, dir_fd=directory)
            os.close(directory)
            directory = next_directory
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path.name, flags, dir_fd=directory), "rb") as stream:
            actual = os.fstat(stream.fileno())
            if not stat.S_ISREG(actual.st_mode) or _generation(actual) != _generation(
                expected
            ):
                raise _Skipped("changed")
            yield stream
            if _generation(os.fstat(stream.fileno())) != _generation(
                expected
            ) or _generation(_stat(path)) != _generation(expected):
                raise _Skipped("changed")
    finally:
        os.close(directory)


def _category(source: dict) -> str:
    if source["sqlite"]:
        return "sqlite_db"
    app = source["app"]
    path = Path(source["relative"])
    parts = path.parts
    if app == "codex":
        return (
            "transcripts"
            if parts[1] in ("sessions", "archived_sessions", "automations")
            else "metadata"
        )
    if app == "cursor-cli":
        if (parts[1] != "projects" and path.name == "meta.json") or (
            parts[1] == "projects" and len(parts) == 4 and path.name == "repo.json"
        ):
            return "metadata"
        if parts[1] != "projects" or parts[3] == "agent-transcripts":
            return "transcripts"
        return "tool_results" if parts[3] == "agent-tools" else "attachments"
    if app == "cursor-desktop":
        if "History" in parts:
            return "local_history"
        return "metadata" if path.name == "workspace.json" else "attachments"
    if app == "claude-code":
        if parts[1] == "file-history":
            return "local_history"
        if parts[1] in ("todos", "tasks") or path.name == "sessions-index.json":
            return "metadata"
        return "tool_results" if parts[4:5] == ("tool-results",) else "transcripts"
    if parts[2] == "conversations" or (
        ".system_generated" in parts and path.suffix == ".jsonl"
    ):
        return "transcripts"
    if parts[2] in ("brain", "browser_recordings"):
        return "artifacts"
    return "metadata"


def _sidecars(path: Path) -> dict:
    found = {}
    for suffix in _SIDECARS:
        try:
            found[suffix] = _stat(path.with_name(path.name + suffix))
        except FileNotFoundError:
            pass
    return found


def _read_generation(source, remaining: int):
    while remaining:
        block = source.read(min(remaining, _CHUNK_BYTES))
        if not block:
            raise _Skipped("changed")
        remaining -= len(block)
        yield block
    if source.read(1):
        raise _Skipped("changed")


def _hash_file(path: Path, info: os.stat_result) -> bytes:
    digest = hashlib.sha256()
    with _source(path, info) as stream:
        for block in _read_generation(stream, info.st_size):
            digest.update(block)
    return digest.digest()


def _exact_duplicates(files_by_size: dict) -> dict:
    result = {
        "eligible_files": sum(len(files) for files in files_by_size.values()),
        "hashed_files": 0,
        "skipped_files": 0,
        "groups": 0,
        "duplicate_files": 0,
        "duplicate_logical_bytes": 0,
        "hardlink_aliases_in_duplicate_groups": 0,
    }
    for size, files in files_by_size.items():
        if len(files) < 2:
            continue
        by_digest = defaultdict(list)
        for path, info in files:
            try:
                digest = _hash_file(path, info)
            except (OSError, ValueError):
                result["skipped_files"] += 1
                continue
            by_digest[digest].append(_identity(info))
            result["hashed_files"] += 1
        for identities in by_digest.values():
            duplicates = len(identities) - 1
            if duplicates:
                result["groups"] += 1
                result["duplicate_files"] += duplicates
                result["duplicate_logical_bytes"] += duplicates * size
                result["hardlink_aliases_in_duplicate_groups"] += len(identities) - len(
                    set(identities)
                )
    return result


def _clone_function():
    if sys.platform != "darwin":
        return None
    clone = getattr(ctypes.CDLL(None, use_errno=True), "fclonefileat", None)
    if clone is not None:
        clone.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
        clone.restype = ctypes.c_int
    return clone


def _copy_generation(files: list, scratch: Path, clone, limit=None) -> None:
    """Stage the DB and its WAL without a live SQLite handle."""
    free = shutil.disk_usage(scratch).free
    copy_limit = (
        min(limit, free - 256 * _CHUNK_BYTES)
        if limit is not None
        else min(_MAX_COPY_BYTES, free // 4)
    )
    copy_allowed = sum(info.st_size for _, info, _ in files) <= copy_limit
    directory = os.open(scratch, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for path, info, name in files:
            with _source(path, info) as source:
                if (
                    clone is not None
                    and clone(source.fileno(), directory, os.fsencode(name), 0) == 0
                ):
                    continue
                if not copy_allowed:
                    raise _Skipped("scratch_limit")
                with (scratch / name).open("xb") as stream:
                    for block in _read_generation(source, info.st_size):
                        stream.write(block)
    finally:
        os.close(directory)


def stage_file(path, destination, limit, *, single_link=False):
    """Capture one stable generation in private scratch, even for long rollouts."""
    if destination.exists() or destination.is_symlink():
        raise ValueError("expected a fresh private destination")
    clone = _clone_function()
    for _ in range(3):
        info = _stat(path)
        if single_link and info.st_nlink != 1:
            raise ValueError("linked automation transcript excluded")
        if info.st_size > limit:
            raise ValueError("source exceeds single snapshot scratch limit")
        try:
            _copy_generation(
                [(path, info, destination.name)], destination.parent, clone, limit
            )
            if _generation(info) != _generation(_stat(path)):
                raise _Skipped("changed")
            copied = _stat(destination)
            if (
                copied.st_size != info.st_size
                or copied.st_nlink != 1
                or _identity(copied) == _identity(info)
            ):
                raise ValueError("invalid private file copy")
            return
        except _Skipped as error:
            if str(error) != "changed":
                raise
            destination.unlink(missing_ok=True)
    raise ValueError("source changed during all three snapshot attempts")


def _thread_counts(connection: sqlite3.Connection) -> tuple:
    definition = connection.execute(
        "SELECT sql FROM main.sqlite_master WHERE type='table' AND name='threads'"
    ).fetchone()
    if definition is None or not (definition[0] or "").upper().startswith(
        "CREATE TABLE"
    ):
        raise _Skipped("unsupported_schema")
    columns = {row[1] for row in connection.execute("PRAGMA main.table_info(threads)")}
    fields_present = len(columns.intersection(_FIELDS))
    if fields_present < 2:
        raise _Skipped("unsupported_schema")
    # BLOB equality bypasses text collations and includes embedded NUL bytes.
    fields = [
        f"CASE WHEN typeof({name})='text' THEN CAST({name} AS BLOB) END AS {name}"
        if name in columns
        else f"NULL AS {name}"
        for name in _FIELDS
    ]
    pairs = [
        f"CASE WHEN length({first})>0 AND {first}={second} THEN length({first}) ELSE 0 END AS m{index}"
        for index, (first, second) in enumerate(_PAIRS)
    ]
    # Only lengths cross the SQLite boundary. Avoid evaluating multi-MiB text
    # comparisons repeatedly when SQLite inlines the aggregate expressions.
    query = (
        f"WITH fields AS (SELECT {', '.join(fields)} FROM main.threads) "
        f"SELECT {', '.join(pairs)} FROM fields"
    )
    counts = [0] * (4 + 2 * len(_PAIRS))
    for matches in connection.execute(query):
        counts[0] += 1
        counts[1] += any(matches)
        if all(matches):
            counts[2] += 1
            counts[3] += matches[0]
        for i, length in enumerate(matches):
            counts[4 + 2 * i] += length > 0
            counts[5 + 2 * i] += length
    return fields_present, counts


def _stage_database(path, scratch, clone, limit):
    database = _stat(path)
    sidecars = _sidecars(path)
    if "-journal" in sidecars:
        raise _Skipped("rollback_journal_present")
    wal = sidecars.get("-wal")
    files = [(path, database, "state.sqlite")]
    if wal is not None:
        files.append((path.with_name(path.name + "-wal"), wal, "state.sqlite-wal"))
    if limit is not None and sum(info.st_size for _, info, _ in files) > limit:
        raise _Skipped("database and WAL exceed scratch limit")
    _copy_generation(files, scratch, clone, limit)
    current = _sidecars(path)
    current_wal = current.get("-wal")
    before_wal = _generation(wal) if wal is not None else None
    after_wal = _generation(current_wal) if current_wal is not None else None
    if (
        _generation(database) != _generation(_stat(path))
        or "-journal" in current
        or before_wal != after_wal
    ):
        raise _Skipped("changed")
    # Only the isolated copy can create SHM when SQLite replays committed WAL.
    uri = (scratch / "state.sqlite").as_uri() + "?mode=ro"
    return uri + ("&immutable=1" if wal is None else "")


@contextmanager
def private_db(path, clone, *, directory=None, limit=None):
    """Stage one stable DB/WAL generation. Never connect SQLite to native files."""
    for _ in range(3):
        with tempfile.TemporaryDirectory(prefix="contrail-db-", dir=directory) as temp:
            try:
                uri = _stage_database(path, Path(temp).resolve(), clone, limit)
            except FileNotFoundError:
                continue
            except _Skipped as error:
                if str(error) != "changed":
                    raise
                continue
            with closing(sqlite3.connect(uri, uri=True)) as connection:
                connection.execute("PRAGMA query_only=ON")
                connection.execute("PRAGMA trusted_schema=OFF")
                yield connection
            return
    raise _Skipped("changed")


class RolloutPaths:
    """Compare metadata to the inventory without opening a path supplied by SQLite."""

    def __init__(self, sources):
        self.paths = {
            os.fsencode(s["path"])
            for s in sources
            if s["app"] == "codex" and _category(s) == "transcripts"
        }
        self.counts = {
            "automation_files": sum(
                s["app"] == "codex" and s["relative"].startswith(".codex/automations/")
                for s in sources
            ),
            "examined": 0,
            "exact": 0,
            "alternate_encoding": 0,
            "unmatched": 0,
            "databases_without_path_column": 0,
        }

    def _match(self, path):
        if path in self.paths:
            return "exact"
        if path and (
            (path.endswith(b".jsonl") and path + b".zst" in self.paths)
            or (path.endswith(b".jsonl.zst") and path[:-4] in self.paths)
        ):
            return "alternate_encoding"
        return "unmatched"

    def check(self, connection, *, refresh=None):
        columns = {
            row[1] for row in connection.execute("PRAGMA main.table_info(threads)")
        }
        if "rollout_path" not in columns:
            self.counts["databases_without_path_column"] += 1
            return
        counts = Counter()
        for (path,) in connection.execute(
            "SELECT CASE WHEN typeof(rollout_path)='text' "
            "AND length(CAST(rollout_path AS BLOB)) BETWEEN 1 AND 4096 "
            "THEN CAST(rollout_path AS BLOB) END FROM main.threads"
        ):
            counts["examined"] += 1
            match = self._match(path)
            if match == "unmatched" and path and refresh is not None:
                # One bounded re-inventory per frozen database. Never open a
                # path from a row or use it as a discovery root.
                extra = RolloutPaths(refresh())
                refresh = None
                self.paths.update(extra.paths)
                self.counts["automation_files"] += extra.counts["automation_files"]
                match = self._match(path)
            counts[match] += 1
        for key, count in counts.items():
            self.counts[key] += count


def _thread_counts_from_store(path: Path, clone, limit, rollouts) -> tuple:
    with private_db(path, clone, limit=limit) as connection:
        result = _thread_counts(connection)
        rollouts.check(connection)
        return result


def _codex_repetition(databases: list, limit, rollouts) -> dict:
    result = {
        "databases_found": len(databases),
        "databases_examined": 0,
        "databases_with_partial_fields": 0,
        "rows_examined": 0,
        "matching_rows": 0,
        "repeated_values": 0,
        "repeated_logical_bytes": 0,
        "rollout_paths": rollouts.counts,
        "pairs": {
            first + "=" + second: {"matching_rows": 0, "matching_logical_bytes": 0}
            for first, second in _PAIRS
        },
    }
    skipped = Counter()
    clone = _clone_function()
    for path in databases:
        try:
            fields, counts = _thread_counts_from_store(path, clone, limit, rollouts)
        except _Skipped as error:
            skipped[str(error)] += 1
            continue
        except sqlite3.Error:
            skipped["sqlite_read_error"] += 1
            continue
        except (OSError, ValueError):
            skipped["unavailable_or_unsafe"] += 1
            continue
        result["databases_examined"] += 1
        result["databases_with_partial_fields"] += fields < len(_FIELDS)
        rows, matches, triple_rows, triple_bytes, *pairs = counts
        result["rows_examined"] += rows
        result["matching_rows"] += matches
        result["repeated_values"] += sum(pairs[::2]) - triple_rows
        result["repeated_logical_bytes"] += sum(pairs[1::2]) - triple_bytes
        for stats, rows, size in zip(result["pairs"].values(), pairs[::2], pairs[1::2]):
            stats["matching_rows"] += rows
            stats["matching_logical_bytes"] += size
    result["databases_skipped"] = dict(sorted(skipped.items()))
    return result


def _size_totals() -> dict:
    return {
        "files": 0,
        "logical_bytes": 0,
        "allocated_bytes": 0,
        "files_without_allocation_info": 0,
    }


def coverage(inventory):
    """Keep path details in the explicit history inventory, out of reports."""
    reasons = Counter()
    for notice in inventory["unsupported"]:
        if notice.startswith("Codex managed attachment"):
            reasons["Codex managed attachments outside discovery"] += 1
        else:
            reason, _, _ = notice.partition(": ")
            reasons[
                reason if "/" not in reason and "\\" not in reason else "other"
            ] += 1
    return {
        "notice_scope": "all profiles before app filtering",
        "exclusion_notices": len(inventory["exclusions"]),
        "unsupported_notices": len(inventory["unsupported"]),
        "unsupported_reasons": dict(sorted(reasons.items())),
    }


def _add_size(totals: dict, info: os.stat_result, count_allocated: bool) -> None:
    totals["files"] += 1
    totals["logical_bytes"] += info.st_size
    blocks = getattr(info, "st_blocks", None)
    if blocks is None:
        totals["files_without_allocation_info"] += 1
    elif count_allocated:
        totals["allocated_bytes"] += blocks * 512


def analyze(
    home: Path,
    apps: Optional[Iterable[str]] = None,
    *,
    deep: bool = False,
    scratch: Optional[int] = None,
) -> dict:
    """Measure native history storage without changing live files.

    Logical sizes count each pathname. Allocations count each inode once and
    attribute shared inodes to the first category visited. Filesystem clones
    and compression can make allocation totals differ from bytes freed.
    Discovery notices cover all apps since the allowlist runs before filtering.
    """
    if scratch is not None and (scratch < 1 or not deep):
        raise ValueError("a positive scratch limit requires --deep")
    try:
        for attempt in range(2):
            try:
                inventory = native_sources.discover(
                    home, include_automation_sessions=True
                )
                break
            except (FileNotFoundError, NotADirectoryError):
                if attempt:
                    raise
    except (OSError, ValueError):
        raise ValueError("native history discovery failed or home is unsafe") from None

    available = set(inventory["versions"])
    selected = available if apps is None else set(apps)
    if not selected <= available:
        raise ValueError("unknown native history app filter")
    apps_report = {
        app: {"total": _size_totals(), "categories": {}} for app in sorted(selected)
    }
    total = _size_totals()
    files_by_size = defaultdict(list)
    codex_databases = []
    accounted_paths = set()
    accounted_inodes = set()
    unavailable = Counter()
    sources = [source for source in inventory["sources"] if source["app"] in selected]
    largest_db = largest_file = 0

    def add(path, app, category, info):
        if path in accounted_paths:
            return
        identity = _identity(info)
        for subtotal in (
            total,
            apps_report[app]["total"],
            apps_report[app]["categories"].setdefault(category, _size_totals()),
        ):
            _add_size(subtotal, info, identity not in accounted_inodes)
        accounted_paths.add(path)
        accounted_inodes.add(identity)

    # Count known SQLite sidecars before ordinary files so a sidecar which an
    # artifact allowlist discovers cannot enter both categories.
    for source in sorted(sources, key=lambda source: not source["sqlite"]):
        path = Path(source["path"])
        if path in accounted_paths:
            continue
        app = source["app"]
        try:
            info = _stat(path)
            if (
                source["relative"].startswith(".codex/automations/")
                and info.st_nlink != 1
            ):
                raise _Skipped("linked automation transcript")
        except (OSError, ValueError):
            unavailable["source"] += 1
            continue
        add(path, app, _category(source), info)
        if source["sqlite"]:
            db_bytes = info.st_size
            for suffix, sidecar_category in _SIDECARS.items():
                sidecar = path.with_name(path.name + suffix)
                try:
                    sidecar_info = _stat(sidecar)
                    add(sidecar, app, sidecar_category, sidecar_info)
                    if suffix == "-wal":
                        db_bytes += sidecar_info.st_size
                except FileNotFoundError:
                    pass
                except (OSError, ValueError):
                    unavailable["sqlite_sidecar"] += 1
                    accounted_paths.add(sidecar)
            largest_db = max(largest_db, db_bytes)
            if (
                deep
                and app == "codex"
                and re.fullmatch(r"state_\d+\.sqlite", path.name)
            ):
                codex_databases.append(path)
        else:
            largest_file = max(largest_file, info.st_size)
            if deep:
                files_by_size[info.st_size].append((path, info))

    return {
        "schema_version": 1,
        "deep": deep,
        "apps": apps_report,
        "total": total,
        "discovery": {
            **coverage(inventory),
            "unavailable_entries": dict(sorted(unavailable.items())),
        },
        "largest_database_with_wal_bytes": largest_db,
        "scratch_floor_mib": (max(largest_file, largest_db * 2) + _CHUNK_BYTES - 1)
        // _CHUNK_BYTES,
        "live_bytes_reclaimed": 0,
        "exact_file_duplicates": _exact_duplicates(files_by_size) if deep else None,
        "codex_thread_repetition": _codex_repetition(
            codex_databases,
            scratch,
            RolloutPaths([s for s in sources if Path(s["path"]) in accounted_paths]),
        )
        if deep
        else None,
    }
