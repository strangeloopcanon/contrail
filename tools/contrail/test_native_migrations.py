"""History field compatibility and protection of nested application data."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from native_sources import sanitize_codex_snapshot


class Migrations(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name).resolve() / "test.sqlite"
        with closing(sqlite3.connect(self.path)) as c, c:
            c.executescript("""
    CREATE TABLE thread_turns(thread_id TEXT,turn_id TEXT,client_turn_id TEXT);
    INSERT INTO thread_turns VALUES('thread','turn','client');
    CREATE TABLE thread_history_projection_state(thread_id TEXT, next_rollout_byte_offset INTEGER, next_rollout_ordinal INTEGER,items_revision TEXT,items_revision_byte_offset INTEGER);
    INSERT INTO thread_history_projection_state VALUES('thread',45,1,'rev',40);
    CREATE TABLE credentials(secret TEXT);
   """)

    def test_native_values(self):
        sanitize_codex_snapshot(self.path)
        with closing(sqlite3.connect(self.path)) as c, c:
            self.assertEqual(
                c.execute("select client_turn_id from thread_turns").fetchone(),
                ("client",),
            )
            self.assertEqual(
                c.execute(
                    "select items_revision,items_revision_byte_offset from thread_history_projection_state"
                ).fetchone(),
                ("rev", 40),
            )
            self.assertFalse(
                c.execute(
                    "select name from sqlite_master where name='credentials'"
                ).fetchall()
            )

    def reject(self, t):
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("alter table " + t + " add column unrelated_secret text")
        with self.assertRaisesRegex(
            ValueError, "unrecognized Codex history schema: " + t
        ):
            sanitize_codex_snapshot(self.path)
        with closing(sqlite3.connect(self.path)) as c, c:
            self.assertTrue(
                c.execute(
                    "select name from sqlite_master where name='credentials'"
                ).fetchall()
            )

    def test_unknown_turn(self):
        self.reject("thread_turns")

    def test_unknown_projection(self):
        self.reject("thread_history_projection_state")


class ConversationArtifacts(unittest.TestCase):
    def test_private_paths(self):
        from native_sources import discover

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            expected = set()
            for profile in ("antigravity", "antigravity-cli", "antigravity-ide"):
                for group in ("brain", "browser_recordings"):
                    root = (
                        home
                        / ".gemini"
                        / profile
                        / group
                        / "12345678-abcd-1234-abcd-123456789abc"
                        / "artifacts"
                    )
                    for rel in (
                        "scratch/chrome-profile/Cookies",
                        "nested/logs/debug",
                        "config/state",
                        "plugins/x",
                        "auth.json",
                        "binaries/run",
                        "code_tracker/source",
                        "credentials.json",
                        "task.md",
                        "result.png",
                    ):
                        p = root / rel
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.touch()
                        if rel in ("task.md", "result.png"):
                            expected.add(str(p))
            self.assertEqual({s["path"] for s in discover(home)["sources"]}, expected)
