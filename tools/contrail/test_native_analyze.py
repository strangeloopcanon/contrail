"""Storage analyzer tests using only disposable native history fixtures."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import native_analyze


class NativeAnalyzeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()

    def write(self, relative, content):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def state_db(self, number):
        path = self.home / ".codex" / f"state_{number}.sqlite"
        path.parent.mkdir(exist_ok=True)
        return path

    def test_thread_path_coverage_uses_the_private_inventory_only(self):
        automation = self.write(
            ".codex/automations/private-name/sessions/2026/10/01/"
            "rollout-2026-10-01T02-03-04-01234567-1234-4567-9abc-0123456789ab.jsonl",
            b"fixture",
        )
        compressed = self.write(".codex/sessions/test.jsonl.zst", b"fixture")
        moved = self.write(".codex/archived_sessions/test.jsonl", b"fixture")
        outside = self.write("private-name.jsonl", b"unrelated")
        with closing(sqlite3.connect(self.state_db(9))) as db:
            db.execute("CREATE TABLE threads(title,preview,rollout_path)")
            paths = [
                str(automation),
                str(compressed.with_suffix("")),
                str(moved) + ".zst",
                str(outside),
                str(self.home / ".codex/history.jsonl"),
                None,
            ]
            db.executemany(
                "INSERT INTO threads VALUES ('a','b',?)", [(p,) for p in paths]
            )
            db.commit()
        self.write(".codex/history.jsonl", b"metadata")
        report = native_analyze.analyze(self.home, deep=True)
        refs = report["codex_thread_repetition"]["rollout_paths"]
        self.assertEqual(refs["examined"], 6)
        self.assertEqual((refs["exact"], refs["alternate_encoding"]), (1, 2))
        self.assertEqual(refs["unmatched"], 3)
        self.assertEqual(refs["automation_files"], 1)
        self.assertNotIn("private-name", json.dumps(report))
        self.assertEqual(
            report["apps"]["codex"]["categories"]["transcripts"]["files"], 3
        )
        self.assertIn(
            "3 unmatched Codex transcript paths", native_analyze.summary(report)
        )

    def test_shallow_counts_allowlisted_categories_and_unique_allocations(self):
        transcript = self.write(".codex/sessions/private-name.jsonl", b"transcript")
        alias = transcript.with_name("alias.jsonl")
        os.link(transcript, alias)
        database = self.write(".codex/state_5.sqlite", b"database")
        wal = self.write(".codex/state_5.sqlite-wal", b"active-wal")
        self.write(".codex/auth.json", b"secret")
        self.write(".codex/sessions/private-unknown.bin", b"unknown")
        self.write(".claude/history.jsonl", b"other app")
        wal.with_name("state_5.sqlite-shm").symlink_to(transcript)
        os.mkfifo(transcript.with_name("private-pipe.jsonl"))

        with patch.object(
            native_analyze, "_hash_file", side_effect=AssertionError
        ), patch.object(native_analyze.sqlite3, "connect", side_effect=AssertionError):
            report = native_analyze.analyze(self.home, ["codex"])

        self.assertEqual(set(report["apps"]), {"codex"})
        self.assertEqual(report["total"]["files"], 4)
        self.assertEqual(
            report["total"]["logical_bytes"],
            sum(path.stat().st_size for path in (transcript, alias, database, wal)),
        )
        self.assertEqual(
            report["total"]["allocated_bytes"],
            sum(path.stat().st_blocks * 512 for path in (transcript, database, wal)),
        )
        categories = report["apps"]["codex"]["categories"]
        self.assertEqual(categories["transcripts"]["files"], 2)
        self.assertEqual(
            categories["sqlite_db"]["logical_bytes"], database.stat().st_size
        )
        self.assertEqual(categories["sqlite_wal"]["logical_bytes"], wal.stat().st_size)
        self.assertEqual(
            report["discovery"]["unavailable_entries"], {"sqlite_sidecar": 1}
        )
        self.assertGreaterEqual(report["discovery"]["unsupported_notices"], 1)
        self.assertIsNone(report["exact_file_duplicates"])
        self.assertEqual(report["live_bytes_reclaimed"], 0)
        self.assertNotIn("private-", json.dumps(report))

    def test_deep_hashes_only_candidate_sizes_and_never_reports_content_or_digests(
        self,
    ):
        original = self.write(".codex/sessions/private-file.jsonl", b"private text")
        self.write(".claude/history.jsonl", original.read_bytes())
        os.link(original, original.with_name("alias.jsonl"))
        self.write(".codex/sessions/different.jsonl", b"another text")
        self.write(".codex/history.jsonl", b"unique size")
        self.write(".codex/thread_history_1.sqlite", original.read_bytes())

        report = native_analyze.analyze(self.home, deep=True)
        self.assertEqual(
            report["exact_file_duplicates"],
            {
                "eligible_files": 5,
                "hashed_files": 4,
                "skipped_files": 0,
                "groups": 1,
                "duplicate_files": 2,
                "duplicate_logical_bytes": len(b"private text") * 2,
                "hardlink_aliases_in_duplicate_groups": 1,
            },
        )
        serialized = json.dumps(report)
        self.assertNotIn("private", serialized)
        self.assertNotIn(
            native_analyze.hashlib.sha256(b"private text").hexdigest(), serialized
        )

    def test_codex_repeated_fields_use_exact_bytes_and_count_excess_once(self):
        with closing(sqlite3.connect(self.state_db(5))) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                "CREATE TABLE threads(title TEXT COLLATE NOCASE, preview TEXT, first_user_message TEXT)"
            )
            connection.executemany(
                "INSERT INTO threads VALUES(?,?,?)",
                [
                    ("pé\x00q", "pé\x00q", "pé\x00q"),
                    ("Mixed", "mixed", None),
                    (None, "second", "second"),
                    ("", "", ""),
                    ("a\x00b", "a\x00c", None),
                    (None, None, None),
                ],
            )
            connection.commit()
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        path = self.state_db(5)
        for suffix in ("-wal", "-shm"):
            path.with_name(path.name + suffix).unlink(missing_ok=True)
        before = {p.name: p.read_bytes() for p in path.parent.iterdir()}
        report = native_analyze.analyze(self.home, deep=True)["codex_thread_repetition"]

        self.assertEqual(
            {p.name: p.read_bytes() for p in path.parent.iterdir()}, before
        )
        self.assertEqual(report["databases_examined"], 1)
        self.assertEqual(report["databases_skipped"], {})
        self.assertEqual(report["rows_examined"], 6)
        self.assertEqual(report["matching_rows"], 2)
        self.assertEqual(report["repeated_values"], 3)
        self.assertEqual(
            report["repeated_logical_bytes"],
            len("pé\x00q".encode()) * 2 + len("second"),
        )
        self.assertEqual(
            report["pairs"]["preview=first_user_message"]["matching_rows"], 2
        )
        self.assertNotIn("second", json.dumps(report))

    def test_open_wal_snapshot_includes_commits_and_preserves_live_sidecars(self):
        path = self.state_db(6)
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE threads(title, preview)")
            writer.execute("INSERT INTO threads VALUES('match', 'match')")
            writer.commit()
            writer.execute("INSERT INTO threads VALUES('uncommitted', 'uncommitted')")
            before = {item.name: item.read_bytes() for item in path.parent.iterdir()}
            self.assertIn(path.name + "-wal", before)
            self.assertIn(path.name + "-shm", before)
            report = native_analyze.analyze(self.home, deep=True)
            with patch.object(native_analyze, "_clone_function", return_value=None):
                streamed_copy_report = native_analyze.analyze(self.home, deep=True)
            self.assertEqual(report, streamed_copy_report)
            self.assertEqual(
                {item.name: item.read_bytes() for item in path.parent.iterdir()}, before
            )

        self.assertGreater(
            report["apps"]["codex"]["categories"]["sqlite_wal"]["logical_bytes"], 0
        )
        counts = report["codex_thread_repetition"]
        self.assertEqual(counts["databases_with_partial_fields"], 1)
        self.assertEqual(counts["rows_examined"], 1)
        self.assertEqual(counts["repeated_logical_bytes"], len("match"))

    def test_fallback_scratch_limit_reports_incomplete_deep_coverage(self):
        path = self.state_db(7)
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE threads(title, preview)")
        with patch.object(
            native_analyze, "_clone_function", return_value=None
        ), patch.object(native_analyze, "_MAX_COPY_BYTES", 1):
            counts = native_analyze.analyze(self.home, deep=True)[
                "codex_thread_repetition"
            ]
        self.assertEqual(counts["databases_found"], 1)
        self.assertEqual(counts["databases_examined"], 0)
        self.assertEqual(counts["databases_skipped"], {"scratch_limit": 1})
        with patch.object(
            native_analyze, "_clone_function", return_value=None
        ), patch.object(native_analyze, "_MAX_COPY_BYTES", 1):
            expanded = native_analyze.analyze(self.home, deep=True, scratch=1024 * 1024)
            self.assertEqual(
                expanded["codex_thread_repetition"]["databases_examined"], 1
            )
        with self.assertRaisesRegex(ValueError, "positive"):
            native_analyze.analyze(self.home, deep=True, scratch=0)
        with self.assertRaisesRegex(ValueError, "deep"):
            native_analyze.analyze(self.home, scratch=1)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_db_generation_change_during_collection_discards_result_and_scratch(self):
        path = self.state_db(8)
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("CREATE TABLE threads(title, preview)")
        copy_generation = native_analyze._copy_generation
        scratch_dirs = []

        def simulate_writer(files, scratch, clone, limit):
            scratch_dirs.append(scratch)
            copy_generation(files, scratch, clone, limit)
            with closing(sqlite3.connect(path)) as writer:
                writer.execute("INSERT INTO threads VALUES('new', 'new')")
                writer.commit()

        with patch.object(
            native_analyze, "_copy_generation", side_effect=simulate_writer
        ):
            counts = native_analyze.analyze(self.home, deep=True)[
                "codex_thread_repetition"
            ]

        self.assertEqual(counts["databases_skipped"], {"changed": 1})
        self.assertEqual(counts["databases_examined"], 0)
        self.assertEqual(len(scratch_dirs), 3)
        self.assertTrue(all(not scratch.exists() for scratch in scratch_dirs))

    def test_symlink_swap_between_inventory_and_read_is_skipped(self):
        first = self.write(".codex/sessions/first.jsonl", b"same")
        second = self.write(".codex/sessions/second.jsonl", b"same")
        target = self.write("unallowlisted.jsonl", b"same")
        digest = native_analyze._hash_file

        def swap(path, info):
            if path == second:
                path.unlink()
                path.symlink_to(target)
            return digest(path, info)

        with patch.object(native_analyze, "_hash_file", side_effect=swap):
            result = native_analyze.analyze(self.home, deep=True)[
                "exact_file_duplicates"
            ]
        self.assertEqual(result["skipped_files"], 1)
        self.assertEqual(result["hashed_files"], 1)
        self.assertEqual(result["duplicate_files"], 0)
        self.assertEqual(first.read_bytes(), b"same")

    def test_summary_is_aggregate_and_separates_repeated_text_from_live_storage(self):
        self.write(".codex/sessions/private-snippet.jsonl", b"secret" * 1024)
        with closing(sqlite3.connect(self.state_db(5))) as db:
            db.execute("CREATE TABLE threads(title,preview)")
            db.execute("INSERT INTO threads VALUES('secret','secret')")
            db.commit()
        shallow = native_analyze.summary(native_analyze.analyze(self.home))
        deep = native_analyze.summary(native_analyze.analyze(self.home, deep=True))
        self.assertIn("6.00 KiB", deep)
        self.assertIn("--deep", shallow)
        self.assertIn("6 B repeated within Codex", deep)
        for text in [shallow, deep]:
            self.assertNotIn("secret", text)
            self.assertNotIn("private-snippet", text)
            self.assertIn("No native files removed", text)

    def test_mixed_app_breakdown_respects_explicit_roots_and_filters(self):
        uid = "12345678-1234-1234-abcd-123456789012"
        cases = {
            ".codex/history.jsonl": ("codex", "metadata"),
            ".cursor/chats/a/meta.json": ("cursor-cli", "metadata"),
            ".cursor/projects/p/agent-transcripts/x.md": ("cursor-cli", "transcripts"),
            ".cursor/projects/p/agent-tools/output": ("cursor-cli", "tool_results"),
            ".cursor/projects/p/attachments/meta.json": ("cursor-cli", "attachments"),
            ".config/Cursor/User/History/a/b": ("cursor-desktop", "local_history"),
            ".config/Cursor/User/workspaceStorage/p/workspace.json": (
                "cursor-desktop",
                "metadata",
            ),
            ".config/Cursor/User/workspaceStorage/p/images/a": (
                "cursor-desktop",
                "attachments",
            ),
            ".claude/file-history/a/b": ("claude-code", "local_history"),
            ".claude/tasks/task.json": ("claude-code", "metadata"),
            ".claude/projects/p/s/tool-results/a": ("claude-code", "tool_results"),
            ".claude/projects/p/s.jsonl": ("claude-code", "transcripts"),
            f".gemini/antigravity-cli/conversations/{uid}.pb": (
                "antigravity",
                "transcripts",
            ),
            f".gemini/antigravity/annotations/{uid}.pbtxt": ("antigravity", "metadata"),
            f".gemini/antigravity-ide/brain/{uid}/notes.md": (
                "antigravity",
                "artifacts",
            ),
        }
        for path in cases:
            self.write(path, b"test")
        self.write(".cursor/projects/p/canvases/private-name", b"unverified")
        self.write(
            ".gemini/antigravity-backup/annotations/" + uid + ".pbtxt", b"excluded"
        )
        report = native_analyze.analyze(self.home)
        self.assertEqual(report["total"]["files"], len(cases))
        for app, category in cases.values():
            with self.subTest(app=app, category=category):
                self.assertEqual(
                    report["apps"][app]["categories"][category]["files"], 1
                )
        self.assertEqual(
            report["discovery"]["unsupported_reasons"][
                "Cursor project dependency not supported"
            ],
            1,
        )
        self.assertNotIn("private-name", json.dumps(report))
        self.assertNotIn(uid, json.dumps(report))
        with self.assertRaisesRegex(ValueError, "unknown"):
            native_analyze.analyze(self.home, ["unknown"])

    def test_live_changes_rollback_journal_and_invalid_layout_are_reported(self):
        path = self.state_db(5)
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE other(x)")
        bad = self.state_db(6)
        bad.write_bytes(b"invalid sqlite")
        Path(str(path) + "-journal").write_bytes(b"busy")
        report = native_analyze.analyze(self.home, deep=True)
        self.assertEqual(
            report["codex_thread_repetition"]["databases_skipped"],
            {"rollback_journal_present": 1, "sqlite_read_error": 1},
        )
        Path(str(path) + "-journal").unlink()
        counts = native_analyze.analyze(self.home, deep=True)["codex_thread_repetition"]
        self.assertEqual(counts["databases_skipped"]["unsupported_schema"], 1)
        with self.assertRaisesRegex(ValueError, "discovery"):
            native_analyze.analyze(self.home / "missing")


if __name__ == "__main__":
    unittest.main()
