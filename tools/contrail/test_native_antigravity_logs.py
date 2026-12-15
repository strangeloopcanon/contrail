"""Restrict Antigravity log discovery to conversation records and media."""

import tempfile
import unittest
from pathlib import Path

import native_history
from native_sources import discover


class ConversationLogs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.identity = "12345678-abcd-1234-abcd-123456789abc"
        self.logs = Path("brain", self.identity, ".system_generated", "logs")
        self.app = self.home / ".gemini/antigravity"

    def put(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture\x00" + path.name.encode())
        return str(path.relative_to(self.home))

    def sources(self):
        return {s["relative"] for s in discover(self.home)["sources"]}

    def test_three_profiles_and_round_trip(self):
        expected = set()
        for profile in ("antigravity", "antigravity-cli", "antigravity-ide"):
            logs = self.app.with_name(profile) / self.logs
            for name in (
                "transcript.jsonl",
                "transcript_full.jsonl",
                "chunks/transcript/00000000.jsonl",
                "chunks/transcript_full/00000001.jsonl",
                "media/step_15_media_0.jpg",
                "media/step_12_media_2.png",
                "media/step_0_media_0.pdf",
                "media/step_1_media_0.mp4",
            ):
                expected.add(self.put(logs / name))
        self.assertEqual(self.sources(), expected)
        run = native_history.backup(self.home, self.root / "runs")["run"]
        destination = self.root / "extract"
        native_history.extract(run, destination)
        for name in expected:
            self.assertEqual(
                (destination / name).read_bytes(), (self.home / name).read_bytes()
            )

    def test_lookalikes_and_unrelated_logs(self):
        for path in (
            "logs/transcript.jsonl",
            "scratch/transcript.jsonl",
            "brain/tempmediaStorage/.system_generated/logs/transcript.jsonl",
            f"browser_recordings/{self.identity}/.system_generated/logs/transcript.jsonl",
            f"brain/{self.identity}/scratch/.system_generated/logs/transcript.jsonl",
            f"brain/{self.identity}/logs/transcript.jsonl",
        ):
            self.put(self.app / path)
        self.put(
            self.app.with_name("antigravity-backup") / self.logs / "transcript.jsonl"
        )
        for name in (
            "debug.jsonl",
            "credentials.json",
            "transcript.jsonl.bak",
            "media/auth.png",
            "media/step_1_media_0.exe",
            "media/nested/step_1_media_0.png",
            "chunks/auth/00000000.jsonl",
            "chunks/transcript/secret.jsonl",
            "chunks/transcript/00000000.jsonl.bak",
        ):
            self.put(self.app / self.logs / name)
        self.assertEqual(self.sources(), set())
        self.assertTrue(
            any("step_1_media_0.exe" in m for m in discover(self.home)["unsupported"])
        )

    def test_symlinked_media_and_chunk_are_not_followed(self):
        logs = self.app / self.logs
        self.put(self.home / "outside/step_1_media_0.png")
        self.put(logs / "chunks/transcript/00000000.jsonl")
        (logs / "media").symlink_to(self.home / "outside")
        (logs / "chunks/transcript_full").symlink_to(logs / "chunks/transcript")
        (logs / "transcript.jsonl").symlink_to(self.home / "outside/step_1_media_0.png")
        self.assertEqual(
            self.sources(),
            {str((logs / "chunks/transcript/00000000.jsonl").relative_to(self.home))},
        )
