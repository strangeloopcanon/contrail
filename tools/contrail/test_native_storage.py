"""Private disposable fixtures for the deduplicated store. Never use a real home."""

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import random
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import patch
import zlib

import native_pack as pack
import native_storage as storage


class StorageTests(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.root = Path(private.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.store = self.root / "archive"
        self.name = ".codex/sessions/long path/élément.jsonl"
        self.copy = ".claude/history.jsonl"
        self.blob = b'{"event":"private data"}\n' * 100

    def write(self, name, data):
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def archive(self, **kwargs):
        options = dict(scratch=32 * pack.MIB, output=12 * pack.MIB)
        options.update(kwargs)
        return storage.archive(self.home, self.store, **options)

    def restore(self, label, **kwargs):
        destination = self.root / label
        result = storage.recover(self.store, destination=destination, **kwargs)
        self.assertEqual("restored", result["status"])
        self.assertFalse(result["native_import_performed"])
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o700)
        return {
            item.relative_to(destination).as_posix(): item.read_bytes()
            for item in destination.rglob("*")
            if item.is_file()
        }

    def assert_clean(self, generations):
        self.assertEqual(len(list(self.store.iterdir())), generations)
        self.assertEqual(len(pack.generations(self.store)), generations)
        self.assertFalse(list(self.root.glob(".recover-*")))

    def test_automation_rollouts_recover_without_importing_settings_or_changing_portable_scope(
        self,
    ):
        root = ".codex/automations/fixture"
        rollout = (
            "rollout-2026-09-27T03-22-01-01234567-1234-4567-9abc-0123456789ab.jsonl"
        )
        regular = root + "/sessions/2026/09/27/" + rollout
        zipped = root + "/archived_sessions/" + rollout + ".zst"
        self.write(regular, self.blob)
        self.write(zipped, b"exact compressed bytes")
        excluded = [
            root + "/automation.toml",
            root + "/memory.md",
            root + "/auth.json",
            root + "/sessions/help.jsonl",
            root + "/sessions/2026/09/27/other.jsonl",
            root + "/sessions/logs/" + rollout,
            root + "/scratch/" + rollout,
            ".codex/automations/.hidden/sessions/" + rollout,
        ]
        for path in excluded:
            self.write(path, b"settings")
        (self.home / root / "sessions" / rollout).symlink_to(self.home / excluded[0])
        os.link(
            self.home / excluded[0], self.home / root / "archived_sessions" / rollout
        )
        (self.home / ".codex/automations/alias").symlink_to(self.home / root)
        self.assertEqual(storage.history.discover(self.home)["sources"], [])
        with closing(sqlite3.connect(self.home / ".codex/state_7.sqlite")) as db:
            db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY,rollout_path TEXT)")
            db.executemany(
                "INSERT INTO threads VALUES (?,?)",
                [
                    ("a", str(self.home / regular)),
                    ("b", str(self.home / zipped.removesuffix(".zst"))),
                    ("c", str(self.home / excluded[0])),
                ],
            )
            db.commit()
        receipt = self.archive()
        refs = receipt["codex_rollout_paths"]
        self.assertEqual(refs["automation_files"], 2)
        self.assertEqual((refs["examined"], refs["exact"]), (3, 1))
        self.assertEqual((refs["alternate_encoding"], refs["unmatched"]), (1, 1))
        self.assertNotIn(root, json.dumps(receipt))
        result = self.restore("copies")
        self.assertEqual(set(result), {regular, zipped, ".codex/state_7.sqlite"})
        self.assertEqual(result[regular], self.blob)
        self.assertEqual(result[zipped], b"exact compressed bytes")
        self.assertEqual(self.archive()["codex_rollout_paths"], refs)
        self.assert_clean(2)

    def test_thread_started_after_discovery_is_captured_without_trusting_sql_paths(
        self,
    ):
        db = self.write(".codex/state_5.sqlite", b"")
        automation = (
            ".codex/automations/timer/sessions/"
            "rollout-2026-01-01T12-00-00-12345678-1234-5678-abcd-0123456789ab.jsonl"
        )
        secret = self.write(".codex/auth.json", b"do not include")
        with closing(sqlite3.connect(db)) as cx:
            cx.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, rollout_path TEXT)")
            cx.executemany(
                "INSERT INTO threads VALUES (?, ?)",
                [
                    ("a", str(self.home / self.name)),
                    ("b", str(self.home / automation)),
                    ("c", str(secret)),
                ],
            )
            cx.commit()
        stage = storage._snapshot

        def during_capture(source, *args):
            if source["sqlite"]:
                self.write(self.name + ".zst", self.blob)
                self.write(automation, b"automation")
            return stage(source, *args)

        with patch.object(storage, "_snapshot", side_effect=during_capture):
            receipt = self.archive()
        refs = receipt["codex_rollout_paths"]
        self.assertEqual(refs["automation_files"], 1)
        self.assertEqual(
            (refs["exact"], refs["alternate_encoding"], refs["unmatched"]), (1, 1, 1)
        )
        recovered = self.restore("fresh")
        self.assertEqual(recovered.pop(self.name + ".zst"), self.blob)
        self.assertEqual(recovered.pop(automation), b"automation")
        self.assertEqual(list(recovered), [".codex/state_5.sqlite"])
        self.assert_clean(1)

    def test_byte_exact_duplicates_and_empty_files_under_private_permissions(self):
        empty = ".codex/archived_sessions/empty.jsonl"
        secret = self.write(".codex/auth.json", b"excluded")
        self.write(empty, b"")
        self.write(self.name, self.blob)
        self.write(self.copy, self.blob)
        result = self.archive(codec="zlib")
        self.assertEqual(result["files"], 3)
        self.assertEqual(result["repeated_block_bytes"], len(self.blob))
        self.assertEqual(result["new_block_bytes"], len(self.blob))
        self.assertEqual(result["encoded_bytes_avoided"], result["pack_bytes"])
        self.assertEqual(result["expanded_bytes"], 2 * len(self.blob))
        self.assertEqual(
            result["added_bytes"],
            sum(f.stat().st_size for f in self.store.rglob("*") if f.is_file()),
        )
        self.assertNotIn("élément", json.dumps(result, ensure_ascii=False))
        self.assertEqual(secret.read_bytes(), b"excluded")
        self.assertEqual(
            self.restore("whole"),
            {self.name: self.blob, self.copy: self.blob, empty: b""},
        )
        for path in [
            self.store,
            *self.store.rglob("*"),
            *(self.root / "whole").rglob("*"),
        ]:
            if path.is_file():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(0, storage.recover(self.store)["sqlite_checked"])
        self.assert_clean(1)

    def test_automation_hardlink_swap_during_capture_never_archives_a_secret(self):
        name = (
            ".codex/automations/private-name/sessions/"
            "rollout-2026-01-01T12-00-00-12345678-1234-5678-abcd-0123456789ab.jsonl"
        )
        original = self.write(name, self.blob)
        secret = self.write("secret", b"credential")
        stage = storage._snapshot

        def swap(source, *args):
            original.unlink()
            os.link(secret, original)
            return stage(source, *args)

        for size in (10, pack.MIB):
            original.unlink()
            self.write(name, b"x" * size)
            secret.write_bytes(b"private payload" * size)
            with patch.object(storage, "_snapshot", side_effect=swap):
                with self.assertRaisesRegex(ValueError, "linked automation"):
                    self.archive()
            self.assert_clean(0)
            self.assertTrue(original.samefile(secret))
            self.assertEqual(secret.stat().st_size, len(b"private payload") * size)

    def test_live_large_file_retry_does_not_commit_a_partial_generation(self):
        source = self.write(self.name, b"a" * pack.MIB)
        copy = storage.analyzer._copy_generation
        attempts = []

        def modified(*args):
            copy(*args)
            attempts.append(1)
            with source.open("ab") as writer:
                writer.write(b"next")

        with patch.object(storage.analyzer, "_copy_generation", side_effect=modified):
            with self.assertRaisesRegex(ValueError, "source changed"):
                self.archive()
        self.assertEqual(len(attempts), 3)
        self.assert_clean(0)
        with patch.object(storage.analyzer, "_clone_function", return_value=None):
            self.archive()
        self.assertEqual(self.restore("stable")[self.name], source.read_bytes())
        self.assert_clean(1)

    def test_large_file_clone_keeps_private_version_and_obeys_budget(self):
        original = self.write(self.name, b"b" * (pack.MIB + 1))
        target = self.root / "private-copy"
        stage = storage.analyzer.stage_file
        with self.assertRaisesRegex(ValueError, "scratch limit"):
            stage(original, target, pack.MIB)
        self.assertFalse(target.exists())
        stage(original, target, pack.MIB * 2)
        self.assertFalse(original.samefile(target))
        original.write_bytes(b"current")
        self.assertEqual(target.read_bytes(), b"b" * (pack.MIB + 1))
        with self.assertRaisesRegex(ValueError, "fresh"):
            stage(original, target, pack.MIB * 2)
        self.assertEqual(target.stat().st_size, pack.MIB + 1)

    def test_delta_retains_disappeared_versions_and_reuses_reappearing_data(self):
        a = self.write(self.name, self.blob)
        b = self.write(self.copy, b"other")
        first = self.archive()
        same = self.archive()
        self.assertEqual(same["unchanged_files"], 2)
        self.assertEqual(same["changed_file_bytes"], 0)
        self.assertEqual(same["encoded_bytes_avoided"], 0)
        self.assertEqual(same["pack_bytes"], 0)
        a.unlink()
        b.write_bytes(b"changed")
        third = self.archive()
        self.assertEqual((third["absent_files"], third["changed_files"]), (1, 1))
        self.assertEqual(self.restore("now"), {self.copy: b"changed"})
        self.assertEqual(
            self.restore("then", snapshot=first["snapshot"]),
            {self.name: self.blob, self.copy: b"other"},
        )
        a.write_bytes(self.blob)
        fourth = self.archive()
        self.assertEqual(fourth["pack_bytes"], 0)
        self.assertEqual(fourth["reused_changed_bytes"], len(self.blob))
        self.assertEqual(fourth["new_files"], 1)
        self.assertEqual(
            self.restore("selected", members=[self.name, self.name]),
            {self.name: self.blob},
        )
        with self.assertRaisesRegex(ValueError, "unknown"):
            storage.recover(self.store, snapshot=third["snapshot"], members=[self.name])
        self.assert_clean(4)

    def test_shifted_payload_recovers_after_insertion_and_keeps_most_blocks(self):
        initial = random.Random(418).randbytes(5 * pack.MIB)
        src = self.write(self.name, initial)
        original = self.archive()
        revised = b"added a header\n" + initial
        src.write_bytes(revised)
        updated = self.archive()
        self.assertLess(updated["new_block_bytes"], len(initial) // 2)
        self.assertGreater(updated["reused_changed_bytes"], len(initial) // 2)
        self.assertEqual(
            self.restore("previous", snapshot=original["snapshot"])[self.name], initial
        )
        self.assertEqual(self.restore("next")[self.name], revised)

    def test_catalog_is_metadata_only_and_selected_restore_needs_only_referenced_packs(
        self,
    ):
        a = self.write(self.name, self.blob)
        old = self.archive()
        a.write_bytes(b"replacement")
        self.write(self.copy, self.blob)
        self.archive()
        (self.store / old["snapshot"] / "blocks").unlink()
        self.assertEqual(len(pack.Catalog.load(self.store).files), 2)
        self.assertEqual(
            self.restore("available", members=[self.name]), {self.name: b"replacement"}
        )
        with self.assertRaisesRegex(ValueError, "missing"):
            storage.recover(self.store, members=[self.copy])
        with self.assertRaisesRegex(ValueError, "missing"):
            storage.recover(self.store)

    def test_missing_younger_generation_does_not_invalidate_prior_independent_recovery(
        self,
    ):
        self.write(self.name, self.blob)
        first = self.archive()
        middle = self.archive()
        self.archive()
        (self.store / middle["snapshot"]).rename(self.root / "missing")
        with self.assertRaisesRegex(ValueError, "generation"):
            storage.recover(self.store)
        self.assertEqual(
            self.restore("older", snapshot=first["snapshot"]), {self.name: self.blob}
        )
        for invalid in ("", "latest", first["snapshot"][:-1], "00000001-" + "f" * 64):
            with self.assertRaises(ValueError):
                storage.recover(self.store, snapshot=invalid)

    def test_scope_changes_are_refused_instead_of_dropping_an_app(self):
        self.write(self.name, self.blob)
        self.write(self.copy, b"other")
        self.archive(apps=["codex"])
        with self.assertRaisesRegex(ValueError, "scope"):
            self.archive()
        another = self.root / "second"
        another.mkdir()
        with self.assertRaisesRegex(ValueError, "home"):
            storage.archive(another, self.store, apps=["codex"])
        self.assertEqual(self.restore("codex-only"), {self.name: self.blob})
        self.assert_clean(1)

    def test_budget_failures_discard_staging_and_leave_previous_generation_usable(self):
        path = self.write(self.name, self.blob)
        self.archive()
        path.write_bytes(self.blob + b"extra")
        for options in (
            dict(scratch=1),
            dict(limit=1),
            dict(output=1),
            dict(output=128),
        ):
            with self.assertRaises(ValueError):
                self.archive(**options)
            self.assert_clean(1)
        with patch.object(storage.shutil, "disk_usage") as usage:
            usage.return_value.free = 256 * pack.MIB
            with self.assertRaisesRegex(ValueError, "headroom"):
                self.archive()
        self.assertEqual(self.restore("old"), {self.name: self.blob})
        self.assertEqual(path.read_bytes(), self.blob + b"extra")
        self.assert_clean(1)

    def test_recovery_budget_uses_expanded_selection_including_repeated_blocks(self):
        self.write(self.name, self.blob)
        self.write(self.copy, self.blob)
        self.archive()
        dst = self.root / "limit"
        for kwargs in (
            dict(limit=len(self.blob)),
            dict(limit=0),
            dict(members=[]),
            dict(members=["../a"]),
            dict(members=["a/b"]),
        ):
            with self.assertRaises(ValueError):
                storage.recover(self.store, destination=dst, **kwargs)
            self.assertFalse(dst.exists())
        self.assertEqual(
            self.restore("fits", members=[self.name], limit=len(self.blob)),
            {self.name: self.blob},
        )

    def test_locked_store_and_interruption_do_not_replace_valid_generation(self):
        self.write(self.name, self.blob)
        self.archive()
        with storage._locked_store(self.store):
            with self.assertRaisesRegex(ValueError, "writer"):
                self.archive()
            self.assertEqual(self.restore("read-while-locked"), {self.name: self.blob})
        with patch.object(storage, "_reconstruct", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.archive()
        self.assert_clean(1)
        leftover = self.store / ".building-unreviewed"
        leftover.mkdir()
        with self.assertRaisesRegex(ValueError, "interrupted"):
            self.archive()
        self.assertTrue(leftover.is_dir())
        self.assertEqual(storage.recover(self.store)["files"], 1)
        leftover.rmdir()
        self.archive()
        self.assert_clean(2)

    def test_failed_snapshot_and_failed_validation_never_commit(self):
        self.write(self.name, self.blob)
        self.archive()
        with patch.object(
            storage.history,
            "snapshot_file",
            side_effect=FileNotFoundError("private filename"),
        ):
            with self.assertRaisesRegex(ValueError, "snapshot failed") as err:
                self.archive()
            self.assertNotIn("private filename", str(err.exception))
        with patch.object(pack.Reader, "read", return_value=b"unexpected"):
            with self.assertRaisesRegex(ValueError, "checksum"):
                self.archive()
        self.assert_clean(1)
        self.assertEqual(storage.recover(self.store)["files"], 1)

    def test_wal_and_history_projection_are_committed_only_during_real_capture(self):
        db_name = ".codex/state_5.sqlite"
        db_path = self.home / db_name
        db_path.parent.mkdir()
        with closing(sqlite3.connect(db_path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute(
                "CREATE TABLE threads(id, rollout_path, title, preview, first_user_message, attached_thread_parent_id)"
            )
            writer.execute("CREATE TABLE private_account(value)")
            writer.execute(
                "INSERT INTO private_account VALUES('excluded-private-account')"
            )
            writer.execute(
                "INSERT INTO threads VALUES(1, 'one', 'kept', 'kept', 'kept', 'parent')"
            )
            writer.commit()
            writer.execute(
                "INSERT INTO threads VALUES(2, 'two', 'pending', 'pending', 'pending', NULL)"
            )
            paths = [db_path, Path(str(db_path) + "-wal")]
            before = [p.read_bytes() for p in paths]
            snapshot = self.archive()
            self.assertEqual(before, [p.read_bytes() for p in paths])
            self.assertEqual(
                writer.execute("SELECT COUNT(*) FROM threads").fetchone()[0], 2
            )
            self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone(), ("wal",))
        self.assertEqual(snapshot["sqlite_checked"], 1)
        recovered = self.restore("offline")[db_name]
        self.assertNotIn(b"excluded-private-account", recovered)
        with closing(
            sqlite3.connect(
                (self.root / "offline" / db_name).as_uri() + "?mode=ro&immutable=1",
                uri=True,
            )
        ) as db:
            self.assertEqual(
                db.execute("SELECT * FROM threads").fetchall(),
                [(1, "one", "kept", "kept", "kept", "parent")],
            )
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='private_account'"
                ).fetchone()
            )
        projection = pack.Catalog.load(self.store).files[db_name]["history_projection"]
        self.assertEqual(projection["layout"], "state")
        self.assertEqual(projection["tables"]["threads"]["kept"], 1)

    def test_unknown_schema_fails_closed_and_preserves_source(self):
        path = self.home / ".codex/state_5.sqlite"
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE threads(id, rollout_path, unknown_column)")
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "unrecognized Codex history schema"):
            self.archive()
        self.assert_clean(0)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(path.parent.iterdir()), [path])

    @unittest.skipIf(
        sqlite3.sqlite_version_info < (3, 31), "generated columns require SQLite 3.31"
    )
    def test_projection_rejects_hidden_fields_before_schema_changes(self):
        for name, schema, sanitizer in (
            (
                "state",
                "threads(id, rollout_path",
                storage.history.sanitize_codex_snapshot,
            ),
            (
                "cursor",
                "ItemTable(key, value",
                storage.history.sanitize_desktop_snapshot,
            ),
        ):
            path = self.root / (name + ".sqlite")
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE " + schema + ", extra AS ('private') STORED)")
            before = path.read_bytes()
            with self.assertRaisesRegex(ValueError, "history schema"):
                sanitizer(path)
            self.assertEqual(path.read_bytes(), before)

    def test_closed_wal_uses_no_new_live_sidecars(self):
        path = self.home / ".codex/state_5.sqlite"
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE threads(id, rollout_path)")
            db.execute("INSERT INTO threads VALUES(1, 'kept')")
            db.commit()
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        for ext in ("-wal", "-shm"):
            Path(str(path) + ext).unlink(missing_ok=True)
        before = path.read_bytes()
        self.archive()
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(path.read_bytes(), before)

    def test_large_projected_database_reuses_matching_ranges_across_edits(self):
        name = ".codex/state_5.sqlite"
        path = self.home / name
        path.parent.mkdir()
        rng = random.Random(37)
        with closing(sqlite3.connect(path)) as db:
            db.execute(
                "CREATE TABLE threads(id INTEGER PRIMARY KEY, rollout_path, title)"
            )
            db.executemany(
                "INSERT INTO threads VALUES(?, 'path', ?)",
                ((i, rng.randbytes(1500).hex()) for i in range(1500)),
            )
            db.commit()
            previous = db.execute(
                "SELECT title FROM threads WHERE id = 1234"
            ).fetchone()[0]
            base = self.archive()
            db.execute("UPDATE threads SET title=? WHERE id=1234", ("x" * 3000,))
            db.commit()
            changed = self.archive()
            self.assertEqual(changed["changed_files"], 1)
            self.assertGreater(
                changed["reused_changed_bytes"], changed["expanded_bytes"] // 2
            )
            self.assertLess(changed["pack_bytes"], base["pack_bytes"] // 2)
        for label, receipt, title in (
            ("before", base, previous),
            ("after", changed, "x" * 3000),
        ):
            self.restore(label, snapshot=receipt["snapshot"])
            uri = (self.root / label / name).as_uri() + "?mode=ro&immutable=1"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM threads").fetchone()[0], 1500
                )
                self.assertEqual(
                    db.execute("SELECT title FROM threads WHERE id=1234").fetchone()[0],
                    title,
                )

    def test_repeat_mixed_codec_changes_match_an_independent_version_map(self):
        rng = random.Random(22)
        names = [f".codex/sessions/test-{i}.jsonl" for i in range(9)]
        current = {names[0]: b""}
        self.write(names[0], b"")
        snapshots = {}
        for revision in range(10):
            for _ in range(6):
                name = rng.choice(names[1:])
                if name in current and rng.randrange(4) == 0:
                    (self.home / name).unlink()
                    del current[name]
                else:
                    data = rng.choice(
                        [
                            self.blob,
                            rng.randbytes(9211),
                            b"",
                            current.get(name, b"") + b"append",
                        ]
                    )
                    current[name] = data
                    self.write(name, data)
            codec = "zstd" if pack.zstd and revision % 2 else "zlib"
            saved = self.archive(codec=codec)
            self.assertEqual(saved["expanded_bytes"], sum(map(len, current.values())))
            snapshots[saved["snapshot"]] = dict(current)
        for i, (snapshot, expected) in enumerate(snapshots.items()):
            self.assertEqual(
                self.restore(f"generation-{i}", snapshot=snapshot), expected
            )
        self.assert_clean(10)

    def test_unreadable_sidecar_and_link_targets_are_excluded(self):
        path = self.home / ".codex/state_5.sqlite"
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE threads(id, rollout_path)")
        outside = self.write("secret", b"untouched")
        sidecar = Path(str(path) + "-wal")
        sidecar.symlink_to(outside)
        with self.assertRaises(ValueError):
            self.archive()
        self.assert_clean(0)
        self.assertEqual(outside.read_bytes(), b"untouched")
        sidecar.unlink()
        self.write(self.name, self.blob)
        alias = path.parent / "sessions" / "link.jsonl"
        alias.symlink_to(outside)
        result = self.archive()
        self.assertEqual(result["files"], 2)
        self.assertNotIn(
            str(alias.relative_to(self.home)), pack.Catalog.load(self.store).files
        )

    def test_unsafe_store_or_destination_does_not_touch_sentinels(self):
        self.write(self.name, self.blob)
        existing = self.root / "existing"
        existing.mkdir()
        (existing / "preserve").write_bytes(b"stay")
        alias = self.root / "link"
        alias.symlink_to(existing)
        invalid = [
            self.home / ".CoDeX/store",
            self.root / "fake/.gemini/store",
            self.root / "fake/Library/Application Support/Cursor/store",
            self.home / ".." / "archive",
            existing,
            alias / "store",
        ]
        for path in invalid:
            with self.subTest(path=path), self.assertRaises((ValueError, OSError)):
                storage.archive(self.home, path, scratch=pack.MIB, output=pack.MIB)
        self.archive()
        for dest in [
            *invalid,
            self.store,
            self.store / "inside",
            self.home,
            alias,
            existing / "preserve",
        ]:
            with self.subTest(destination=dest), self.assertRaises(
                (ValueError, OSError)
            ):
                storage.recover(self.store, destination=dest)
        self.assert_clean(1)
        self.assertEqual((existing / "preserve").read_bytes(), b"stay")
        self.assertEqual(len(list(existing.iterdir())), 1)
        self.store.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "private"):
            storage.recover(self.store)

    def test_concurrent_destination_creation_does_not_replace_directory(self):
        self.write(self.name, self.blob)
        self.archive()
        dest = self.root / "created"
        original = storage._reconstruct

        def create(*args):
            result = original(*args)
            dest.mkdir()
            (dest / "other").write_bytes(b"keep this")
            return result

        with patch.object(
            storage, "_reconstruct", side_effect=create
        ), self.assertRaises(FileExistsError):
            storage.recover(self.store, destination=dest)
        self.assertEqual((dest / "other").read_bytes(), b"keep this")
        self.assertFalse((dest / self.name).exists())
        self.assert_clean(1)

    def test_damage_to_pack_or_index_is_detected_before_restore_is_visible(self):
        self.write(self.name, self.blob)
        snapshot = self.archive()
        generation = self.store / snapshot["snapshot"]
        destination = self.root / "unsafe"
        for filename in ("blocks", "index.zlib"):
            path = generation / filename
            original = path.read_bytes()
            for corrupt in (
                original[:-1],
                bytes([original[0] ^ 1]) + original[1:],
                original + b"trailing",
            ):
                path.write_bytes(corrupt)
                for kwargs in ({}, dict(destination=destination)):
                    with self.assertRaises((ValueError, zlib.error)):
                        storage.recover(self.store, **kwargs)
                    self.assertFalse(destination.exists())
                self.assert_clean(1)
            path.write_bytes(original)
            link = self.root / ("copy-" + filename)
            os.link(path, link)
            with self.assertRaisesRegex(ValueError, "unsafe"):
                storage.recover(self.store)
            link.unlink()
            path.rename(link)
            path.symlink_to(link)
            with self.assertRaisesRegex(ValueError, "symlink"):
                storage.recover(self.store)
            path.unlink()
            link.rename(path)
        self.assertEqual(self.restore("valid"), {self.name: self.blob})

    def test_untrusted_index_cannot_escape_or_expand_past_its_budget(self):
        self.write(self.name, self.blob)
        original = self.archive()
        snapshot = original["snapshot"]
        directory = self.store / snapshot
        index = pack.read_index(directory, snapshot)
        record = index["files"][self.name]
        for name in (
            "/tmp/absolute",
            "unsafe/../escape",
            "./path",
            "a//b",
            "a\\b",
            "C:/traversal",
            "a/b\0",
        ):
            with self.assertRaises(ValueError):
                pack.member(name)
        key = record["blocks"][0]
        invalid = [
            {"blocks": {key: [pack.BLOCK + 1, 1, "zlib"]}},
            {"blocks": {key: [True, 1, "zlib"]}},
            {"blocks": {key: [1, 1, "external"]}},
            {"files": {"../escape": record}},
            {"files": {self.name: {**record, "blocks": ["0" * 64]}}},
            {"files": {self.name: {**record, "bytes": len(self.blob) + 1}}},
            {"files": {self.name: {**record, "sqlite": "no"}}},
            {"absent": ["not/found"]},
            {"parent": snapshot},
            {"apps": ["unknown"]},
            {"blocks": []},
            {"blocks": {**index["blocks"], "f" * 64: [1, 1, "raw"]}},
            {"files": None},
            {"format": "future"},
        ]
        for fields in invalid:
            with self.subTest(fields=list(fields)), patch.object(
                pack, "read_index", return_value={**index, **fields}
            ), self.assertRaises(ValueError):
                pack.Catalog.load(self.store)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            json.loads('{"size": 1, "size": 2}', object_pairs_hook=pack._distinct)
        with patch.object(pack, "MAX_INDEX", 1), self.assertRaisesRegex(
            ValueError, "oversized"
        ):
            pack.Catalog.load(self.store)

    def test_integrity_check_is_independent_of_file_checksum(self):
        self.write(self.name, self.blob)
        snapshot = self.archive()["snapshot"]
        directory = self.store / snapshot
        index = pack.read_index(directory, snapshot)
        index["files"][self.name]["sqlite"] = True
        with patch.object(pack, "read_index", return_value=index), self.assertRaises(
            sqlite3.DatabaseError
        ):
            storage.recover(self.store, destination=self.root / "bad")
        self.assertFalse((self.root / "bad").exists())
        self.assert_clean(1)

    def test_codec_bounds_and_unknown_runtime(self):
        codecs = ["zlib"] + (["zstd"] if pack.zstd else [])
        for codec in codecs:
            tag, encoded = pack.encode(self.blob, codec)
            self.assertEqual(tag, codec)
            self.assertEqual(pack.decode(encoded, tag, len(self.blob)), self.blob)
            for bad, size in (
                (encoded + encoded, len(self.blob)),
                (encoded[:-1], len(self.blob)),
                (encoded, 1),
            ):
                with self.assertRaises((ValueError, zlib.error)):
                    pack.decode(bad, codec, size)
        with patch.object(pack, "zstd", None):
            with self.assertRaisesRegex(ValueError, "3.14"):
                pack.decode(b"", "zstd", 1)
            with self.assertRaisesRegex(ValueError, "3.14"):
                pack.encode(b"test", "zstd")
        self.assertEqual(pack.encode(b"x", "zlib"), ("raw", b"x"))
        self.assertRaises(ValueError, pack.encode, b"data", "other")

    def test_chunk_stream_is_lossless_at_boundaries(self):
        random_bytes = random.Random(46).randbytes(3 * pack.MIB)
        for size in (
            0,
            1,
            pack.MIN_BLOCK - 1,
            pack.MIN_BLOCK,
            pack.BLOCK - 1,
            pack.BLOCK,
            pack.BLOCK + 1,
            len(random_bytes),
        ):
            for data in (random_bytes[:size], b"x" * size):
                parts = list(pack.chunks(io.BytesIO(data)))
                self.assertEqual(b"".join(parts), data)
                self.assertTrue(
                    all(pack.MIN_BLOCK <= len(b) <= pack.BLOCK for b in parts[:-1])
                )
                self.assertTrue(all(0 < len(b) <= pack.BLOCK for b in parts))

    def test_comparison_matches_real_portable_payload_even_after_reappearance(self):
        a = self.write(self.name, self.blob)
        b = self.write(self.copy, random.Random(36).randbytes(2 * pack.MIB + 31))
        self.write(".codex/archived_sessions/" + "a" * 130 + ".jsonl.zst", b"\x00bytes")
        last = None
        for version in range(4):
            if version == 1:
                a.unlink()
                b.write_bytes(b"appended" + b.read_bytes())
            elif version == 2:
                a.write_bytes(self.blob)
            new = self.archive()
            with patch.dict(
                os.environ,
                {
                    "CONTRAIL_HISTORY_CLOUD_PARENT": "",
                    "CONTRAIL_HISTORY_CLOUD_OWNER": "",
                },
            ):
                old = storage.history.backup(
                    self.home,
                    self.root / "portable",
                    base_run=last,
                    scratch_bytes=8 * pack.MIB,
                    output_bytes=8 * pack.MIB,
                )
            last = Path(old["run"])
            manifest = json.loads((last / "manifest.json").read_bytes())
            report = storage.compare(self.store)
            self.assertEqual(report["snapshot"], new["snapshot"])
            self.assertEqual(report["history_payload_bytes"], manifest["archive_bytes"])
            self.assertEqual(report["whole_files"], len(manifest["files"]))
            self.assertEqual(
                report["difference_bytes"],
                manifest["archive_bytes"] - new["added_bytes"],
            )
            if report["whole_files"]:
                with self.assertRaisesRegex(ValueError, "comparison"):
                    storage.compare(self.store, limit=1)

    def test_automatic_budgets_and_invalid_scope_or_caps(self):
        self.write(self.name, self.blob)
        with patch.object(storage.shutil, "disk_usage") as usage:
            usage.return_value.free = 400 * pack.MIB
            with self.assertRaisesRegex(ValueError, "headroom"):
                storage.archive(self.home, self.store)
            usage.return_value.free = 2 * 1024 * pack.MIB
            receipt = storage.archive(self.home, self.store)
        self.assertLess(receipt["scratch_budget_bytes"], 65 * pack.MIB)
        self.assertLess(receipt["output_budget_bytes"], 2 * 1024 * pack.MIB)
        self.assertEqual(receipt["files"], 1)
        for opts in (
            dict(scratch=0),
            dict(output=-1),
            dict(limit=-1),
            dict(apps=[]),
            dict(apps=["other"]),
            dict(codec="other"),
        ):
            with self.assertRaises(ValueError):
                storage.archive(self.home, self.store, **opts)
        self.assert_clean(1)

    def test_same_length_change_is_not_a_match_and_unchanged_never_rechunks(self):
        path = self.write(self.name, self.blob)
        self.archive()
        with patch.object(
            pack.Writer, "capture", side_effect=AssertionError("unexpected rewrite")
        ):
            self.assertEqual(self.archive()["new_block_bytes"], 0)
        prior = path.stat()
        path.write_bytes(self.blob[::-1])
        os.utime(path, ns=(prior.st_atime_ns, prior.st_mtime_ns))
        result = self.archive()
        self.assertEqual(result["changed_files"], 1)
        self.assertEqual(self.restore("reversed")[self.name], self.blob[::-1])

    def test_interrupted_or_missing_empty_pack_is_detected(self):
        self.write(self.name, self.blob)
        first = self.archive()
        empty = self.archive()
        (self.store / empty["snapshot"] / "blocks").unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            storage.recover(self.store)
        self.assertEqual(
            storage.recover(self.store, snapshot=first["snapshot"])["files"], 1
        )

    def test_archive_never_connects_sqlite_to_native_sources_and_cleans_scratch(self):
        path = self.home / ".codex/state_5.sqlite"
        path.parent.mkdir()
        real_connect = sqlite3.connect
        with closing(real_connect(path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE threads(id, rollout_path)")
            writer.execute("INSERT INTO threads VALUES(1, 'data')")
            writer.commit()
            opened = []

            def checked_connect(database, *args, **kwargs):
                opened.append(str(database))
                self.assertNotIn(str(self.home), str(database))
                return real_connect(database, *args, **kwargs)

            with patch.object(
                storage.analyzer, "_clone_function", return_value=None
            ), patch.object(sqlite3, "connect", side_effect=checked_connect):
                receipt = storage.archive(self.home, self.store)
            self.assertTrue(opened)
            self.assertEqual(receipt["sqlite_checked"], 1)
            self.assertFalse(list(self.store.rglob("contrail-db-*")))
            self.assertEqual(
                writer.execute("SELECT * FROM threads").fetchall(), [(1, "data")]
            )
            with self.assertRaisesRegex(ValueError, "WAL exceed"):
                self.archive(scratch=2 * path.stat().st_size)
            self.assert_clean(1)

    def test_appended_pack_with_corrupt_parent_fails_before_commit(self):
        self.write(self.name, self.blob)
        first = self.archive()
        path = self.store / first["snapshot"] / "blocks"
        original = path.read_bytes()
        self.write(self.copy, b"changed elsewhere")
        path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.archive()
        self.assert_clean(1)
        path.write_bytes(original)
        self.assertEqual(storage.recover(self.store)["files"], 1)

    def test_member_count_cap_and_nonpositive_validation(self):
        self.write(self.name, b"")
        self.write(self.copy, b"")
        with patch.object(pack, "MAX_FILES", 1), self.assertRaisesRegex(
            ValueError, "too many"
        ):
            self.archive()
        self.assert_clean(0)
        self.archive()
        with patch.object(pack, "MAX_FILES", 1), self.assertRaisesRegex(
            ValueError, "too many"
        ):
            storage.recover(self.store)

    def test_commands_emit_parseable_receipts_and_bounded_catalog_pages(self):
        self.write(self.name, self.blob)
        self.write(self.copy, self.blob)

        def run(*args):
            out, err = io.StringIO(), io.StringIO()
            with patch("sys.argv", ["contrail", *args]), redirect_stdout(
                out
            ), redirect_stderr(err):
                storage.main()
            self.assertNotIn("private data", err.getvalue())
            self.assertNotIn(str(self.home), err.getvalue())
            self.assertNotIn(str(self.home), out.getvalue())
            return json.loads(out.getvalue())

        store = ("--store", str(self.store))
        home = ("--home", str(self.home))
        self.assertEqual(
            run("analyze", *home, "--deep")["exact_file_duplicates"]["duplicate_files"],
            1,
        )
        receipt = run(
            "archive",
            *store,
            *home,
            "--scratch-mib",
            "1",
            "--output-mib",
            "1",
            "--codec",
            "zlib",
        )
        snapshot = receipt["snapshot"]
        self.assertEqual(run("list", *store)["snapshots"][0]["snapshot"], snapshot)
        self.assertEqual(
            run("compare", *store, "--snapshot", snapshot)["whole_files"], 2
        )
        first = run("catalog", *store, "--limit", "1")
        self.assertEqual(first["matched"], 2)
        self.assertEqual(len(first["files"]), 1)
        self.assertEqual(
            run("catalog", *store, "--offset", "1")["files"][0]["name"], self.name
        )
        self.assertEqual(run("catalog", *store, "--contains", "missing")["matched"], 0)
        self.assertEqual(run("verify", *store, "--member", self.copy)["files"], 1)
        self.assertEqual(
            run("restore", *store, "--destination", str(self.root / "result"))["files"],
            2,
        )
        self.assertEqual((self.root / "result" / self.name).read_bytes(), self.blob)


if __name__ == "__main__":
    unittest.main()
