"""Bounded archive fixtures; no real app history or remote service access."""
import contextlib
import gzip
import hashlib
import io
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

import native_history as history
import native_sources


class NativeHistoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.output = self.root / "backups"

    def source(self, relative, content=b"fixture", sqlite=False):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if not sqlite:
            path.write_bytes(content)
        return {"path": str(path), "relative": relative, "app": "fixture", "sqlite": sqlite}

    def backup(self, sources=(), **kwargs):
        kwargs.setdefault("cloud_parent_id", "fixture-parent")
        kwargs.setdefault("cloud_owner", "owner@example.invalid")
        result = history.backup(
            self.home, self.output,
            inventory={"sources": list(sources), "unsupported": [], "exclusions": []},
            scratch_bytes=1024 * 1024, output_bytes=2 * 1024 * 1024, **kwargs,
        )
        return Path(result["run"])

    def manifest(self, run):
        return json.loads((run / "manifest.json").read_text())

    def parts(self, run):
        return [run / part["name"] for part in self.manifest(run)["parts"]]

    def manifest_without_catalog_size(self, run):
        candidate = {key: value for key, value in self.manifest(run).items() if key != "catalog"}
        path = self.root / "manifest-size-fixture.json"
        history.write_json(path, candidate, compact=True)
        return path.stat().st_size

    def cloud_receipt(self, run):
        handoff = json.loads((run / "cloud-handoff.json").read_text())
        return {
            "run_id": handoff["run_id"], "parent_folder_id": handoff["parent_folder_id"],
            "owner": handoff["owner"], "private": True, "folder_id": "fixture-folder",
            "files": [
                {"name": item["name"], "id": "fixture-" + str(index),
                 "parent_id": "fixture-folder", "bytes": item["bytes"],
                 "private": True, "sha256": item["sha256"]}
                for index, item in enumerate(handoff["files"])
            ],
        }

    def record(self, run, receipt):
        path = self.root / "remote-receipt.json"
        path.write_text(json.dumps(receipt))
        return history.record_cloud(run, path)

    def size_only_receipt(self, run):
        receipt = self.cloud_receipt(run)
        for item in receipt["files"]:
            item.pop("sha256")
        return receipt

    def readback_downloads(self, run):
        directory = self.root / 'downloaded'
        directory.mkdir(mode=0o700)
        for item in json.loads((run / 'cloud-handoff.json').read_text())['files']:
            shutil.copyfile(run / item['name'], directory / item['name'])
        return directory

    def test_compressed_codex_incremental_preserves_exact_bytes_and_selected_recovery(self):
        plain = self.source('.codex/sessions/original.jsonl', b'native fixture\n')
        inventory = history.discover(self.home)
        inventory['scope'] = 'all installed default-profile apps'
        base = Path(history.backup(self.home, self.output, inventory=inventory,
                    scratch_bytes=1024**2, output_bytes=2 * 1024**2)['run'])
        # A complete Zstandard frame containing a synthetic session_meta event.
        compressed = bytes.fromhex(
            '28b52ffd20410902007b2274696d657374616d70223a312c2274797065223a22'
            '73657373696f6e5f6d657461222c227061796c6f6164223a7b226964223a22'
            '66697874757265227d7d0a')
        source = self.source('.codex/archived_sessions/compressed.jsonl.zst', compressed)
        inventory = history.discover(self.home)
        inventory['scope'] = 'all installed default-profile apps'
        run = Path(history.backup(self.home, self.output, inventory=inventory, base_run=base,
                   scratch_bytes=1024**2, output_bytes=2 * 1024**2)['run'])
        manifest = self.manifest(run)
        self.assertEqual(manifest['retention'],
                         'archive does not set a native retention window; review with retention-plan --days; native deletion disabled')
        self.assertEqual(manifest['comparison']['new_files'], 1)
        self.assertEqual(manifest['comparison']['unchanged_files'], 1)
        self.assertEqual([record['name'] for record in manifest['files']], [source['relative']])
        record = manifest['files'][0]
        self.assertEqual(record['bytes'], len(compressed))
        self.assertEqual(record['sha256'], hashlib.sha256(compressed).hexdigest())
        plan = history.restore_plan(run, [source['relative']])
        self.assertEqual([origin['run_id'] for origin in plan['required_runs']], [run.name])
        restored = self.root / 'selected-compressed'
        history.extract_selected(run, restored, [source['relative']])
        self.assertEqual((restored / source['relative']).read_bytes(), compressed)
        self.assertFalse((restored / plain['relative']).exists())
        unchanged = Path(history.backup(self.home, self.output, inventory=inventory, base_run=run,
                         scratch_bytes=1024**2, output_bytes=2 * 1024**2)['run'])
        self.assertEqual(self.manifest(unchanged)['comparison']['unchanged_files'], 2)
        self.assertEqual(self.manifest(unchanged)['files'], [])

    def test_readback_verifies_released_payload_and_preserves_original_evidence(self):
        source = self.source('session.jsonl', b'original native fixture')
        database = self.source('history.sqlite', sqlite=True)
        with contextlib.closing(sqlite3.connect(database['path'])) as db:
            db.execute('CREATE TABLE messages (body TEXT)')
            db.execute("INSERT INTO messages VALUES ('fixture')")
            db.commit()
        run = self.backup([source, database], part_bytes=64)
        self.record(run, self.size_only_receipt(run))
        downloaded = self.readback_downloads(run)
        history.release_local(run, accept_size_only=True)
        retained = {path.name: path.read_bytes() for path in run.iterdir()}
        native = {Path(item['path']): Path(item['path']).read_bytes() for item in (source, database)}
        result = history.verify_readback(run, downloaded)
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(result['archive_verification']['files'], 2)
        self.assertEqual(result['archive_verification']['sqlite_integrity'], 'ok')
        self.assertEqual(result['manifest_sha256'], history.digest_file(run / 'manifest.json'))
        self.assertEqual(result['bindings']['cloud-receipt.json'], history.digest_file(run / 'cloud-receipt.json'))
        self.assertEqual({item['name'] for item in result['files']},
                         {path.name for path in downloaded.iterdir()})
        self.assertIn('not authenticated network origin', result['authority'])
        self.assertEqual(json.loads((run / 'cloud-receipt.json').read_text())['verification_level'], 'size-only')
        self.assertEqual(json.loads((run / 'cloud-readback.json').read_text()), result)
        self.assertEqual({name: (run / name).read_bytes() for name in retained}, retained)
        self.assertEqual({path: path.read_bytes() for path in native}, native)
        self.assertTrue(all(not part.exists() for part in self.parts(run)))

    def test_readback_rejects_corrupt_or_missing_downloads_and_substituted_manifest(self):
        for failure in ('corrupt_part', 'missing_part', 'manifest', 'restore', 'verification'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                run = self.backup([self.source('session.jsonl')])
                self.record(run, self.size_only_receipt(run))
                directory = Path(temporary)
                for item in json.loads((run / 'cloud-handoff.json').read_text())['files']:
                    shutil.copyfile(run / item['name'], directory / item['name'])
                part = directory / self.manifest(run)['parts'][0]['name']
                if failure == 'missing_part':
                    part.unlink()
                elif failure == 'corrupt_part':
                    part.write_bytes(b'x' * part.stat().st_size)
                else:
                    name = {'manifest': 'manifest.json', 'restore': 'RESTORE.md',
                            'verification': 'verification.json'}[failure]
                    target = directory / name
                    target.write_bytes(b'x' * target.stat().st_size)
                with self.assertRaises((ValueError, OSError)):
                    history.verify_readback(run, directory)
                self.assertFalse((run / 'cloud-readback.json').exists())

    def test_readback_runs_archive_checks_after_file_correspondence(self):
        for failure in ('member_hash', 'sqlite', 'full_archive'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                run = self.backup([self.source('session.jsonl')])
                manifest = self.manifest(run)
                if failure == 'member_hash':
                    manifest['files'][0]['sha256'] = '0' * 64
                elif failure == 'sqlite':
                    manifest['files'][0]['sqlite'] = True
                else:
                    manifest['archive_sha256'] = '0' * 64
                history.write_json(run / 'manifest.json', manifest)
                # All outer metadata agrees. A previously issued receipt must
                # never substitute for checking the actual supplied archive.
                verification = json.loads((run / 'verification.json').read_text())
                verification.update(manifest_sha256=history.digest_file(run / 'manifest.json'),
                                    archive_sha256=manifest['archive_sha256'])
                history.write_json(run / 'verification.json', verification)
                handoff = json.loads((run / 'cloud-handoff.json').read_text())
                for item in handoff['files']:
                    path = run / item['name']
                    item.update(bytes=path.stat().st_size, sha256=history.digest_file(path),
                                md5=history.digest_file(path, 'md5'))
                history.write_json(run / 'cloud-handoff.json', handoff)
                self.record(run, self.size_only_receipt(run))
                downloaded = Path(temporary)
                for item in handoff['files']:
                    shutil.copyfile(run / item['name'], downloaded / item['name'])
                with self.assertRaises((ValueError, sqlite3.Error)):
                    history.verify_readback(run, downloaded)
                self.assertFalse((run / 'cloud-readback.json').exists())

    def test_readback_rejects_unsafe_directories_and_symlinked_files(self):
        run = self.backup([self.source('session.jsonl')])
        self.record(run, self.size_only_receipt(run))
        downloaded = self.readback_downloads(run)
        linked = self.root / 'linked-download'
        linked.symlink_to(downloaded, target_is_directory=True)
        nested = run / 'download'
        nested.mkdir(mode=0o700)
        for invalid in (run, nested, linked, self.root / 'missing', downloaded / 'manifest.json'):
            with self.subTest(path=invalid), self.assertRaises((ValueError, OSError)):
                history.verify_readback(run, invalid)
        downloaded.chmod(0o755)
        with self.assertRaisesRegex(ValueError, 'private'):
            history.verify_readback(run, downloaded)
        downloaded.chmod(0o700)
        target = downloaded / 'RESTORE.md'
        target.unlink()
        target.symlink_to(run / 'RESTORE.md')
        with self.assertRaisesRegex(ValueError, 'symlink'):
            history.verify_readback(run, downloaded)
        self.assertFalse((run / 'cloud-readback.json').exists())

    def test_readback_cli_checkout_and_embedded_engine(self):
        run = self.backup([self.source('session.jsonl')])
        self.record(run, self.size_only_receipt(run))
        downloaded = self.readback_downloads(run)
        directory = Path(__file__).parent
        engine = '\n'.join((directory / name).read_text() for name in (
            'native_sources.py', 'native_retention.py', 'native_restore.py', 'native_history.py'))
        for launcher in ([sys.executable, str(directory / 'native_history.py')],
                         [sys.executable, '-I', '-c', 'import sys; exec(sys.stdin.read())']):
            with self.subTest(launcher=launcher[:2]):
                result = subprocess.run(launcher + ['verify-readback', '--run', str(run),
                                        '--download-dir', str(downloaded)], cwd=self.root,
                                        input=engine if launcher[1] == '-I' else None,
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)['status'], 'verified')
                self.assertEqual(json.loads(result.stdout)['downloads_performed'], 0)

    def archive_fixture(self, members, records=None, truncate=0):
        """Write internally checksummed hostile archives to exercise content checks."""
        run = self.root / "hostile"
        run.mkdir()
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as archive:
            for name, content, kind in members:
                info = tarfile.TarInfo(name)
                info.type = kind
                if kind == tarfile.REGTYPE:
                    info.size = len(content)
                    archive.addfile(info, io.BytesIO(content))
                else:
                    info.linkname = "../../outside"
                    archive.addfile(info)
        data = gzip.compress(raw.getvalue(), mtime=0)
        if truncate:
            data = data[:-truncate]
        name = "history.tar.gz.part00001"
        (run / name).write_bytes(data)
        if records is None:
            records = [{"name": name, "bytes": len(content), "sqlite": False,
                        "sha256": hashlib.sha256(content).hexdigest()}
                       for name, content, _ in members]
        manifest = {
            "format": "contrail-native-history-v1", "files": records,
            "parts": [{"name": name, "bytes": len(data),
                       "sha256": hashlib.sha256(data).hexdigest()}],
            "archive_bytes": len(data), "archive_sha256": hashlib.sha256(data).hexdigest(),
        }
        (run / "manifest.json").write_text(json.dumps(manifest))
        return run

    def test_roundtrip_preserves_native_bytes_and_never_overwrites(self):
        contents = {
            ".codex/sessions/session.jsonl": b'{"message":"fixture"}\n\x00\xff',
            ".claude/projects/project/media.bin": bytes(range(256)),
            ".cursor/chats/workspace/session/meta.json": b"",
        }
        sources = [self.source(name, data) for name, data in contents.items()]
        run = self.backup(sources)
        destination = self.root / "restored"
        receipt = history.extract(run, destination)
        self.assertEqual(receipt["files"], len(contents))
        for name, data in contents.items():
            self.assertEqual((destination / name).read_bytes(), data)
            self.assertEqual((self.home / name).read_bytes(), data)
        with self.assertRaisesRegex(ValueError, "must not exist"):
            history.extract(run, destination)

    def test_online_sqlite_backup_includes_committed_wal_without_changing_source(self):
        source = self.source(".codex/state_5.sqlite", sqlite=True)
        path = Path(source["path"])
        with contextlib.closing(sqlite3.connect(path)) as live:
            self.assertEqual(live.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            live.execute("PRAGMA wal_autocheckpoint=0")
            live.execute("CREATE TABLE messages (body TEXT)")
            live.execute("INSERT INTO messages VALUES ('committed fixture')")
            live.commit()
            wal = Path(str(path) + "-wal")
            self.assertGreater(wal.stat().st_size, 0)
            before = {item: item.read_bytes() for item in (path, wal)}
            run = self.backup([source])
            restored = self.root / "restored"
            history.extract(run, restored)
            self.assertEqual({item: item.read_bytes() for item in before}, before)
            with contextlib.closing(sqlite3.connect(restored / source["relative"])) as db:
                self.assertEqual(db.execute("SELECT body FROM messages").fetchall(), [("committed fixture",)])
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def test_codex_attached_thread_parents_survive_selected_recovery_without_live_changes(self):
        source = self.source(".codex/state_5.sqlite", sqlite=True)
        source["app"] = "codex"
        path = Path(source["path"])
        rows = [("parent", "sessions/parent.jsonl", None), ("child", "sessions/child.jsonl", "parent")]
        marker = "CODEX_ATTACHED_PARENT_AUTH_FIXTURE"
        with contextlib.closing(sqlite3.connect(path)) as live:
            self.assertEqual(live.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            live.execute("PRAGMA wal_autocheckpoint=0")
            live.execute("CREATE TABLE threads(id TEXT PRIMARY KEY,rollout_path TEXT,attached_thread_parent_id TEXT)")
            live.executemany("INSERT INTO threads VALUES(?,?,?)", rows)
            live.execute("CREATE TABLE remote_control_enrollments(token TEXT)")
            live.execute("INSERT INTO remote_control_enrollments VALUES(?)", (marker,))
            live.commit()
            wal = Path(str(path) + "-wal")
            before = {item: item.read_bytes() for item in (path, wal)}
            other = self.source(".codex/sessions/unselected.jsonl", b"unselected fixture")
            run = self.backup([source, other])
            self.assertEqual(history.verify(run)["files"], 2)
            restored = self.root / "selected-attached-thread-db"
            history.extract_selected(run, restored, [source["relative"]])
            restored_db = restored / source["relative"]
            self.assertFalse((restored / other["relative"]).exists())
            self.assertNotIn(marker.encode(), restored_db.read_bytes())
            with contextlib.closing(sqlite3.connect(restored_db)) as db:
                self.assertEqual(db.execute("SELECT id,rollout_path,attached_thread_parent_id FROM threads ORDER BY id").fetchall(), sorted(rows))
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual({item: item.read_bytes() for item in before}, before)
            self.assertEqual(live.execute("SELECT token FROM remote_control_enrollments").fetchall(), [(marker,)])

    def test_desktop_wal_snapshot_is_projected_without_touching_live_auth(self):
        source = self.source("Library/Application Support/Cursor/User/globalStorage/state.vscdb", sqlite=True)
        source["app"] = "cursor-desktop"
        path = Path(source["path"])
        marker = "PRIVATE_AUTH_FIXTURE_NOT_HISTORY"
        with contextlib.closing(sqlite3.connect(path)) as live:
            live.execute("PRAGMA journal_mode=WAL")
            live.execute("PRAGMA wal_autocheckpoint=0")
            live.execute("CREATE TABLE ItemTable(key TEXT,value TEXT)")
            live.executemany("INSERT INTO ItemTable VALUES (?,?)", [
                ("composer.composerData", "history fixture"), ("cursorAuth/accessToken", marker),
            ])
            live.commit()
            wal = Path(str(path) + "-wal")
            before = {item: item.read_bytes() for item in (path, wal)}
            run = self.backup([source])
            restored = self.root / "restored"
            history.extract(run, restored)
            restored_db = restored / source["relative"]
            self.assertNotIn(marker.encode(), restored_db.read_bytes())
            with contextlib.closing(sqlite3.connect(restored_db)) as db:
                self.assertEqual(db.execute("SELECT key,value FROM ItemTable").fetchall(), [
                    ("composer.composerData", "history fixture"),
                ])
            self.assertEqual({item: item.read_bytes() for item in before}, before)
            self.assertEqual(live.execute("SELECT value FROM ItemTable WHERE key='cursorAuth/accessToken'").fetchone(), (marker,))

    def test_archive_is_deterministic_sorted_and_bounded_in_numbered_parts(self):
        sources = [self.source("z.bin", bytes(range(256)) * 8), self.source("a.txt", b"first")]
        first = self.backup(sources, part_bytes=127)
        second = self.backup(list(reversed(sources)), part_bytes=127)
        left, right = self.manifest(first), self.manifest(second)
        self.assertEqual(left["archive_sha256"], right["archive_sha256"])
        self.assertEqual(left["parts"], right["parts"])
        self.assertEqual([item["name"] for item in left["files"]], ["a.txt", "z.bin"])
        self.assertGreater(len(left["parts"]), 1)
        for index, part in enumerate(left["parts"], 1):
            self.assertEqual(part["name"], "history.tar.gz.part%05d" % index)
            self.assertLessEqual(part["bytes"], 127)
            self.assertLessEqual(part["bytes"], 80 * 1024 * 1024)
            self.assertEqual(part["sha256"], history.digest_file(first / part["name"]))
        with self.assertRaisesRegex(ValueError, "80 MiB"):
            self.backup(sources, part_bytes=history.PART_LIMIT + 1)
        left["parts"].reverse()
        (first / "manifest.json").write_text(json.dumps(left))
        with self.assertRaisesRegex(ValueError, "order"):
            history.verify(first)

    def test_antigravity_is_archived_before_later_codex_work_removes_live_sources(self):
        codex = self.source(".codex/sessions/slow.jsonl", b"Codex history fixture")
        codex["app"] = "codex"
        antigravity = [
            self.source(".gemini/antigravity-cli/brain/session/z.jsonl", b"last Antigravity fixture"),
            self.source(".gemini/antigravity-cli/brain/session/a.jsonl", b"first Antigravity fixture"),
        ]
        contents = {source["relative"]: Path(source["path"]).read_bytes() for source in [codex, *antigravity]}
        for source in antigravity:
            source["app"] = "antigravity"
        snapshot = history.snapshot_file
        observed = []

        def remove_antigravity_when_codex_starts(source, destination, max_bytes):
            observed.append(source["relative"])
            if source["app"] == "codex":
                for transient in antigravity:
                    Path(transient["path"]).unlink()
            return snapshot(source, destination, max_bytes)

        with mock.patch.object(history, "snapshot_file", side_effect=remove_antigravity_when_codex_starts):
            run = self.backup([codex, *antigravity])
        expected = sorted(source["relative"] for source in antigravity) + [codex["relative"]]
        self.assertEqual(observed, expected)
        self.assertEqual([record["name"] for record in self.manifest(run)["files"]], expected)
        self.assertEqual([record["name"] for record in self.manifest(run)["catalog"]], sorted(contents))
        self.assertEqual(history.verify(run)["files"], len(contents))
        restored = self.root / "restored-antigravity-cutoff"
        history.extract(run, restored)
        for name, content in contents.items():
            self.assertEqual((restored / name).read_bytes(), content)
        self.assertTrue(all(not Path(source["path"]).exists() for source in antigravity))
        self.assertEqual(Path(codex["path"]).read_bytes(), contents[codex["relative"]])

    def test_antigravity_missing_before_snapshot_still_fails_and_discards_run(self):
        source = self.source(".gemini/antigravity-cli/brain/session/removed.jsonl")
        source["app"] = "antigravity"
        Path(source["path"]).unlink()
        with self.assertRaisesRegex(ValueError, "snapshot failed for antigravity"):
            self.backup([source])
        self.assertEqual(list(self.output.iterdir()), [])

    def test_absent_apps_have_a_valid_empty_backup(self):
        run = self.backup()
        self.assertEqual(history.verify(run)["files"], 0)
        self.assertEqual(self.manifest(run)["files"], [])
        history.extract(run, self.root / "restored")
        self.assertEqual(list((self.root / "restored").iterdir()), [])

    def test_corrupted_part_fails_without_creating_restore(self):
        run = self.backup([self.source("session.jsonl")])
        part = self.parts(run)[0]
        data = bytearray(part.read_bytes())
        data[len(data) // 2] ^= 1
        part.write_bytes(data)
        destination = self.root / "restored"
        with self.assertRaisesRegex(ValueError, "checksum"):
            history.extract(run, destination)
        self.assertFalse(destination.exists())

    def test_truncated_gzip_footer_is_rejected_even_with_matching_part_hashes(self):
        run = self.archive_fixture([("safe.txt", b"fixture", tarfile.REGTYPE)], truncate=4)
        with self.assertRaises((EOFError, OSError, tarfile.TarError, ValueError)):
            history.verify(run)

    def test_verification_budget_still_bounds_padding_after_tar_terminator(self):
        run = self.archive_fixture([('safe.txt', b'fixture', tarfile.REGTYPE)])
        manifest = self.manifest(run)
        part = run / manifest['parts'][0]['name']
        data = gzip.compress(gzip.decompress(part.read_bytes()) + b'\0' * 65536, mtime=0)
        part.write_bytes(data)
        manifest['parts'][0].update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        manifest.update(archive_bytes=len(data), archive_sha256=hashlib.sha256(data).hexdigest())
        history.write_json(run / 'manifest.json', manifest)
        with self.assertRaisesRegex(ValueError, 'bounded TAR allowance'):
            history.verify(run, max_bytes=7, include_base=False)

    def test_manifest_and_tar_path_traversal_are_rejected(self):
        for name in ("../outside", "/absolute", "dir/../outside", "dir\\outside", "dir//file"):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "unsafe"):
                    history.safe_name(name)
        records = [{"name": "safe.txt", "bytes": 7, "sqlite": False,
                    "sha256": hashlib.sha256(b"fixture").hexdigest()}]
        run = self.archive_fixture([("../outside", b"fixture", tarfile.REGTYPE)], records)
        with self.assertRaisesRegex(ValueError, "unsafe"):
            history.extract(run, self.root / "restored")
        self.assertFalse((self.root / "outside").exists())
        self.assertFalse((self.root / "restored").exists())

    def test_duplicate_and_link_members_are_rejected(self):
        for kind in (tarfile.REGTYPE, tarfile.SYMTYPE, tarfile.LNKTYPE):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(dir=self.root) as directory:
                old_root, self.root = self.root, Path(directory)
                try:
                    members = [("safe.txt", b"fixture", kind)]
                    if kind == tarfile.REGTYPE:
                        members.append(members[0])
                    record = {"name": "safe.txt", "bytes": 7, "sqlite": False,
                              "sha256": hashlib.sha256(b"fixture").hexdigest()}
                    run = self.archive_fixture(members, [record])
                    with self.assertRaisesRegex(ValueError, "duplicate|non-regular"):
                        history.verify(run)
                finally:
                    self.root = old_root

    def test_duplicate_manifest_members_are_rejected(self):
        run = self.archive_fixture([("safe.txt", b"fixture", tarfile.REGTYPE)])
        manifest = self.manifest(run)
        manifest["files"].append(manifest["files"][0])
        (run / "manifest.json").write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            history.verify(run)

    def test_symlink_source_part_and_extract_parent_are_rejected(self):
        source = self.source("safe.txt")
        alias = self.home / "alias.txt"
        alias.symlink_to(source["path"])
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.backup([{**source, "path": str(alias), "relative": "alias.txt"}])
        run = self.backup([source])
        parent = self.root / "alias-parent"
        parent.symlink_to(self.home, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            history.extract(run, parent / "restored")
        part = self.parts(run)[0]
        original = part.with_suffix(".saved")
        part.rename(original)
        part.symlink_to(original)
        with self.assertRaisesRegex(ValueError, "symlink"):
            history.verify(run)

    def test_symlink_sqlite_sidecars_are_rejected_without_reading_target(self):
        source = self.source("state.sqlite", sqlite=True)
        path = Path(source["path"])
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE fixture (value TEXT)")
        target = self.root / "unrelated"
        target.write_bytes(b"private fixture bytes")
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                sidecar = Path(str(path) + suffix)
                sidecar.symlink_to(target)
                try:
                    with self.assertRaisesRegex(ValueError, "symlink SQLite sidecar"):
                        self.backup([source])
                finally:
                    sidecar.unlink()
                self.assertEqual(target.read_bytes(), b"private fixture bytes")
                self.assertEqual(list(self.output.iterdir()), [])

    def test_changed_source_retries_and_keeps_only_stable_bytes(self):
        source = self.source("session.jsonl", b"old")
        path = Path(source["path"])
        original = history.fingerprint
        calls = []
        def change_after_first_copy(candidate):
            calls.append(candidate)
            if len(calls) == 3:
                path.write_bytes(b"stable replacement")
            return original(candidate)
        destination = self.root / "snapshot"
        with mock.patch.object(history, "fingerprint", side_effect=change_after_first_copy):
            history.snapshot_file(source, destination, 1024)
        self.assertEqual(destination.read_bytes(), b"stable replacement")
        self.assertEqual(len(calls), 6)

    def test_projected_sqlite_accepts_two_copy_budget_and_rejects_one_byte_less(self):
        for app in ("codex", "cursor-desktop"):
            with self.subTest(app=app):
                source = self.source(app + ".sqlite", sqlite=True)
                source["app"] = app
                path = Path(source["path"])
                with contextlib.closing(sqlite3.connect(path)) as db:
                    if app == "codex":
                        db.execute("CREATE TABLE threads(id TEXT,rollout_path TEXT,title TEXT)")
                        db.execute("INSERT INTO threads VALUES('session','history.jsonl','history')")
                    else:
                        db.execute("CREATE TABLE ItemTable(key TEXT,value TEXT)")
                        db.execute("INSERT INTO ItemTable VALUES('composer.composerData','history')")
                    db.commit()
                size = path.stat().st_size
                destination = self.root / (app + "-snapshot.sqlite")
                before = path.read_bytes()
                with self.assertRaisesRegex(ValueError, "source exceeds single snapshot scratch limit"):
                    history.snapshot_file(source, destination, 2 * size - 1)
                self.assertFalse(destination.exists())
                result = history.snapshot_file(source, destination, 2 * size)
                self.assertEqual(result["history_projection"]["quick_check"], "ok")
                self.assertEqual(path.read_bytes(), before)

    def test_projected_open_wal_respects_committed_page_budget(self):
        for app in ("codex", "cursor-desktop"):
            with self.subTest(app=app):
                source = self.source(app + "-wal.sqlite", sqlite=True)
                source["app"] = app
                path = Path(source["path"])
                with contextlib.closing(sqlite3.connect(path)) as db:
                    db.execute("PRAGMA journal_mode=WAL")
                    payload = "committed history " * 1000
                    if app == "codex":
                        db.execute("CREATE TABLE threads(id TEXT,rollout_path TEXT,title TEXT)")
                        db.execute("INSERT INTO threads VALUES('session','history.jsonl',?)", (payload,))
                        query = "SELECT title FROM threads"
                    else:
                        db.execute("CREATE TABLE ItemTable(key TEXT,value TEXT)")
                        db.execute("INSERT INTO ItemTable VALUES('composer.composerData',?)", (payload,))
                        query = "SELECT value FROM ItemTable"
                    db.commit()
                    size = db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
                    self.assertGreater(size, path.stat().st_size)
                    before = path.read_bytes()
                    destination = self.root / (app + "-wal-snapshot.sqlite")
                    with self.assertRaisesRegex(ValueError, "SQLite snapshot exceeds scratch limit"):
                        history.snapshot_file(source, destination, 2 * size - 1)
                    self.assertFalse(destination.exists())
                    history.snapshot_file(source, destination, 2 * size)
                    with contextlib.closing(sqlite3.connect(destination)) as compact:
                        self.assertEqual(compact.execute(query).fetchone(), (payload,))
                    self.assertEqual(path.read_bytes(), before)

    def test_changing_source_exhausts_three_attempts_and_cleans_run(self):
        source = self.source("session.jsonl", b"old")
        original = history.fingerprint
        count = [0]
        def unstable(candidate):
            count[0] += 1
            value = original(candidate)
            return (*value[:-1], count[0])
        with mock.patch.object(history, "fingerprint", side_effect=unstable):
            with self.assertRaisesRegex(ValueError, "three snapshot attempts"):
                self.backup([source])
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertEqual(Path(source["path"]).read_bytes(), b"old")

    def test_interrupted_backup_cleans_partial_run_and_can_retry(self):
        source = self.source("session.jsonl")
        with mock.patch.object(history, "snapshot_file", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.backup([source])
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertEqual(history.verify(self.backup([source]))["files"], 1)

    def test_interrupted_offline_projection_discards_parts_and_preserves_live_store(self):
        for app in ("codex", "cursor-desktop"):
            with self.subTest(app=app):
                source = self.source("z-" + app + ".sqlite", sqlite=True)
                source["app"] = app
                path = Path(source["path"])
                with contextlib.closing(sqlite3.connect(path)) as db:
                    if app == "codex":
                        db.execute("CREATE TABLE threads(id TEXT,rollout_path TEXT,title TEXT)")
                    else:
                        db.execute("CREATE TABLE ItemTable(key TEXT,value TEXT)")
                    db.execute("CREATE TABLE credentials(secret TEXT)")
                    db.execute("INSERT INTO credentials VALUES(?)", ("credential" * 5000,))
                    db.commit()
                before = path.read_bytes()
                real_connect = sqlite3.connect
                interrupted = []
                test = self

                class InterruptedProjection:
                    def __init__(self, db):
                        self.db = db

                    def execute(self, statement, *args):
                        result = self.db.execute(statement, *args)
                        if statement.startswith('DROP TABLE "credentials"'):
                            test.assertEqual(self.db.execute("PRAGMA journal_mode").fetchone(), ("off",))
                            interrupted.append(True)
                            raise KeyboardInterrupt("fixture interrupted offline projection")
                        return result

                    def close(self):
                        self.db.close()

                def connect(database, *args, **kwargs):
                    db = real_connect(database, *args, **kwargs)
                    if "?mode=rw" in str(database):
                        return InterruptedProjection(db)
                    return db

                earlier = self.source("a-history.jsonl", b"preserved transcript")
                with mock.patch.object(history.sqlite3, "connect", side_effect=connect):
                    with self.assertRaisesRegex(KeyboardInterrupt, "offline projection"):
                        self.backup([earlier, source])
                self.assertEqual(interrupted, [True])
                self.assertEqual(list(self.output.iterdir()), [])
                self.assertEqual(path.read_bytes(), before)
                for suffix in ("-wal", "-shm", "-journal"):
                    self.assertFalse(Path(str(path) + suffix).exists())

    def test_budget_failures_leave_sources_intact_and_no_partial_run(self):
        source = self.source("session.jsonl", bytes(range(256)))
        for budget, limit in (("scratch_bytes", 16), ("output_bytes", 16)):
            with self.subTest(budget=budget):
                options = {"scratch_bytes": 1024 * 1024, "output_bytes": 1024 * 1024}
                options[budget] = limit
                with self.assertRaisesRegex(ValueError, "limit|budget"):
                    history.backup(self.home, self.output, inventory={"sources": [source]}, **options)
                self.assertEqual(list(self.output.iterdir()), [])
                self.assertEqual(Path(source["path"]).read_bytes(), bytes(range(256)))

    def test_manifest_compaction_preserves_incremental_catalog_and_selected_recovery(self):
        changed = self.source("changed.jsonl", b"old version")
        missing = self.source("missing.jsonl", b"retained missing source")
        base = self.backup([changed, missing])
        base_metadata = {name: (base / name).read_bytes() for name in (
            "manifest.json", "verification.json", "cloud-handoff.json")}
        Path(changed["path"]).write_bytes(b"changed version")
        Path(missing["path"]).unlink()
        new = self.source("new.jsonl", b"new source")
        run = self.backup([changed, new], base_run=base)
        before = self.manifest(run)
        catalog = history.archive_chain(run)[1]
        parts = {part: part.read_bytes() for part in self.parts(run)}
        self.assertEqual(before["comparison"]["changed_files"], 1)
        self.assertEqual(before["comparison"]["missing_local_preserved"], 1)
        limit = self.manifest_without_catalog_size(run)
        self.assertLess(limit, (run / "manifest.json").stat().st_size)
        with mock.patch.object(history, "MANIFEST_UPLOAD_LIMIT", limit):
            handoff = history.handoff(run)
        self.assertEqual(self.manifest(run), {key: value for key, value in before.items() if key != "catalog"})
        self.assertEqual(history.archive_chain(run)[1], catalog)
        self.assertEqual(history.verify(run)["files"], 3)
        self.assertEqual({part: part.read_bytes() for part in parts}, parts)
        self.assertEqual({name: (base / name).read_bytes() for name in base_metadata}, base_metadata)
        manifest_hash = history.digest_file(run / "manifest.json")
        self.assertEqual(next(item["sha256"] for item in handoff["files"] if item["name"] == "manifest.json"), manifest_hash)
        self.assertEqual(json.loads((run / "verification.json").read_text())["manifest_sha256"], manifest_hash)
        destination = self.root / "selected-compacted"
        history.extract_selected(run, destination, [changed["relative"], missing["relative"]])
        self.assertEqual((destination / changed["relative"]).read_bytes(), b"changed version")
        self.assertEqual((destination / missing["relative"]).read_bytes(), b"retained missing source")
        self.assertFalse((destination / new["relative"]).exists())

    def test_backup_compacts_before_returning_final_manifest_binding(self):
        source = self.source("session.jsonl")
        ordinary = self.backup([source])
        limit = self.manifest_without_catalog_size(ordinary) + 128
        self.assertLess(limit, (ordinary / "manifest.json").stat().st_size)
        with mock.patch.object(history, "MANIFEST_UPLOAD_LIMIT", limit):
            result = history.backup(self.home, self.output,
                inventory={"sources": [source], "unsupported": [], "exclusions": []},
                scratch_bytes=1024**2, output_bytes=2 * 1024**2,
                cloud_parent_id="fixture-parent", cloud_owner="owner@example.invalid")
        run = Path(result["run"])
        self.assertNotIn("catalog", self.manifest(run))
        self.assertEqual(result["manifest_sha256"], history.digest_file(run / "manifest.json"))
        self.assertLessEqual((run / "manifest.json").stat().st_size, limit)
        self.assertEqual(history.verify(run)["files"], 1)
        before = (run / "manifest.json").read_bytes()
        self.assertFalse(history.compact_manifest(run, max_bytes=limit))
        self.assertEqual((run / "manifest.json").read_bytes(), before)

    def test_manifest_compaction_refuses_closed_proofs_before_mutation(self):
        run = self.backup([self.source("session.jsonl")])
        for name in ("cloud-receipt.json", "local-release.json", "cloud-readback.json"):
            with self.subTest(proof=name):
                proof = run / name
                proof.write_text("{}")
                before = {path.name: path.read_bytes() for path in run.iterdir()}
                with self.assertRaisesRegex(ValueError, "bound by cloud or release evidence"):
                    history.compact_manifest(run, max_bytes=1)
                self.assertEqual({path.name: path.read_bytes() for path in run.iterdir()}, before)
                proof.unlink()

    def test_manifest_compaction_refuses_existing_child_without_changing_either_run(self):
        source = self.source("session.jsonl", b"base fixture")
        base = self.backup([source])
        Path(source["path"]).write_bytes(b"changed fixture")
        child = self.backup([source], base_run=base)
        self.assertEqual(history.verify(base)["status"], "verified")
        self.assertEqual(history.verify(child)["status"], "verified")
        before = {path: path.read_bytes() for folder in (base, child) for path in folder.iterdir()}
        with self.assertRaisesRegex(ValueError, "referenced by a child backup"):
            history.compact_manifest(base, max_bytes=self.manifest_without_catalog_size(base))
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertEqual(history.verify(child)["status"], "verified")
        self.assertFalse((self.output / ".native-history.lock").exists())

    def test_manifest_compaction_refuses_unsafe_or_malformed_sibling_manifests(self):
        run = self.backup([self.source("session.jsonl")])
        sibling = self.output / "candidate-child"
        sibling.mkdir()
        candidate = sibling / "manifest.json"
        before = (run / "manifest.json").read_bytes()
        for malformed in ("{", "[]", '{"format":"contrail-native-history-v1","base":[]}'):
            with self.subTest(manifest=malformed):
                candidate.write_text(malformed)
                with self.assertRaisesRegex(ValueError, "sibling backup"):
                    history.compact_manifest(run, max_bytes=self.manifest_without_catalog_size(run))
                self.assertEqual((run / "manifest.json").read_bytes(), before)
                self.assertEqual(candidate.read_text(), malformed)
                self.assertFalse((self.output / ".native-history.lock").exists())
        candidate.unlink()
        candidate.symlink_to(run / "manifest.json")
        with self.assertRaisesRegex(ValueError, "symlink"):
            history.compact_manifest(run, max_bytes=self.manifest_without_catalog_size(run))
        self.assertEqual((run / "manifest.json").read_bytes(), before)

    def test_manifest_compaction_preserves_an_existing_output_lock(self):
        run = self.backup([self.source("session.jsonl")])
        lock = self.output / ".native-history.lock"
        lock.write_text("other backup fixture")
        before = (run / "manifest.json").read_bytes()
        with self.assertRaises(FileExistsError):
            history.compact_manifest(run, max_bytes=self.manifest_without_catalog_size(run))
        self.assertEqual((run / "manifest.json").read_bytes(), before)
        self.assertEqual(lock.read_text(), "other backup fixture")

    def test_manifest_compaction_rechecks_a_child_created_during_staging(self):
        run = self.backup([self.source("session.jsonl")])
        before = (run / "manifest.json").read_bytes()
        original = history.write_json

        def create_child_during_write(path, *args, **kwargs):
            original(path, *args, **kwargs)
            if path.name.startswith("manifest-compaction-"):
                child = self.output / "concurrent-child"
                child.mkdir()
                original(child / "manifest.json", {
                    "format": "contrail-native-history-v1",
                    "base": {"run_id": run.name, "manifest_sha256": history.digest_file(run / "manifest.json")},
                })

        with mock.patch.object(history, "write_json", side_effect=create_child_during_write):
            with self.assertRaisesRegex(ValueError, "referenced by a child backup"):
                history.compact_manifest(run, max_bytes=self.manifest_without_catalog_size(run))
        self.assertEqual((run / "manifest.json").read_bytes(), before)
        self.assertFalse(list(run.glob("manifest-compaction-*.tmp")))
        self.assertFalse((self.output / ".native-history.lock").exists())

    def test_manifest_compaction_rejects_bad_catalog_and_size_without_mutation(self):
        run = self.backup([self.source("session.jsonl")])
        for malformed in (False, True):
            with self.subTest(malformed=malformed):
                if malformed:
                    manifest = self.manifest(run)
                    manifest["catalog"][0]["sha256"] = "0" * 64
                    history.write_json(run / "manifest.json", manifest, compact=True)
                before = {path.name: path.read_bytes() for path in run.iterdir()}
                error = "catalog does not match" if malformed else "still exceeds upload limit"
                with self.assertRaisesRegex(ValueError, error):
                    history.compact_manifest(run, max_bytes=1)
                self.assertEqual({path.name: path.read_bytes() for path in run.iterdir()}, before)

    def test_manifest_compaction_preserves_a_concurrent_manifest_writer(self):
        run = self.backup([self.source("session.jsonl")])
        original = history.write_json
        concurrent = {**self.manifest(run), "boundary": "concurrent writer fixture"}

        def concurrent_write(path, *args, **kwargs):
            original(path, *args, **kwargs)
            if path.name.startswith("manifest-compaction-"):
                original(run / "manifest.json", concurrent, compact=True)

        with mock.patch.object(history, "write_json", side_effect=concurrent_write):
            with self.assertRaisesRegex(ValueError, "manifest chain changed"):
                history.compact_manifest(run, max_bytes=self.manifest_without_catalog_size(run))
        self.assertEqual(self.manifest(run), concurrent)
        self.assertFalse(list(run.glob("manifest-compaction-*.tmp")))

    def test_manifest_compaction_rechecks_new_cloud_binding_before_replacement(self):
        run = self.backup([self.source("session.jsonl")])
        before = (run / "manifest.json").read_bytes()
        original = history.write_json

        def bind_during_write(path, *args, **kwargs):
            original(path, *args, **kwargs)
            if path.name.startswith("manifest-compaction-"):
                (run / "cloud-receipt.json").write_text("{}")

        with mock.patch.object(history, "write_json", side_effect=bind_during_write):
            with self.assertRaisesRegex(ValueError, "bound by cloud or release evidence"):
                history.compact_manifest(run, max_bytes=self.manifest_without_catalog_size(run))
        self.assertEqual((run / "manifest.json").read_bytes(), before)
        self.assertFalse(list(run.glob("manifest-compaction-*.tmp")))

    def test_manifest_compaction_rechecks_parent_hash_after_chain_read(self):
        source = self.source("session.jsonl", b"base")
        base = self.backup([source])
        Path(source["path"]).write_bytes(b"changed")
        run = self.backup([source], base_run=base)
        before = (run / "manifest.json").read_bytes()
        rewritten_parent = (base / "manifest.json").read_bytes() + b"\n"
        original = history.archive_chain

        def parent_rewrite_after_read(folder):
            result = original(folder)
            (base / "manifest.json").write_bytes(rewritten_parent)
            return result

        with mock.patch.object(history, "archive_chain", side_effect=parent_rewrite_after_read):
            with self.assertRaisesRegex(ValueError, "base manifest checksum changed"):
                history.compact_manifest(run, max_bytes=self.manifest_without_catalog_size(run))
        self.assertEqual((run / "manifest.json").read_bytes(), before)
        self.assertEqual((base / "manifest.json").read_bytes(), rewritten_parent)
        self.assertFalse(list(run.glob("manifest-compaction-*.tmp")))

    def test_incremental_verification_budgets_only_current_checked_archive(self):
        previous = self.source('retained.jsonl', b'a' * 32)
        base = self.backup([previous])
        current = self.source('current.jsonl', b'b' * 8)
        real_verify = history.verify

        def bounded_verify(*args, **kwargs):
            return real_verify(*args, max_bytes=8, **kwargs)

        # Exercise backup's final verification and cloud handoff, with a small
        # budget standing in for the default 64 GiB rather than large fixtures.
        with mock.patch.object(history, 'verify', side_effect=bounded_verify):
            run = self.backup([current], base_run=base)
        self.assertEqual(sum(record['bytes'] for record in self.manifest(run)['catalog']), 40)
        self.assertEqual(history.verify(run, max_bytes=8, include_base=False)['status'], 'verified')
        destination = self.root / 'current-only'
        history.verify(run, extract_to=destination, max_bytes=8, include_base=False)
        self.assertEqual((destination / current['relative']).read_bytes(), b'b' * 8)
        self.assertFalse((destination / previous['relative']).exists())
        for extract_to in (None, self.root / 'oversized-current'):
            with self.subTest(extract_to=extract_to):
                with mock.patch.object(history, 'verify_archive') as archive:
                    with self.assertRaisesRegex(ValueError, 'verification budget'):
                        history.verify(run, extract_to=extract_to, max_bytes=7, include_base=False)
                    archive.assert_not_called()
        self.assertFalse((self.root / 'oversized-current').exists())

    def test_full_chain_budget_counts_all_checked_versions_before_extraction(self):
        source = self.source('session.jsonl', b'a' * 32)
        base = self.backup([source])
        Path(source['path']).write_bytes(b'b' * 16)
        run = self.backup([source], base_run=base)
        self.assertEqual(sum(record['bytes'] for record in self.manifest(run)['catalog']), 16)
        # The final overlay is 16 bytes, but checking/extracting both versions
        # consumes 48 bytes. Each individual origin also fits this smaller limit.
        for extract_to in (None, self.root / 'oversized-chain'):
            with self.subTest(extract_to=extract_to):
                with mock.patch.object(history, 'verify_archive') as archive:
                    with self.assertRaisesRegex(ValueError, 'verification budget'):
                        history.verify(run, extract_to=extract_to, max_bytes=32)
                    archive.assert_not_called()
        self.assertFalse((self.root / 'oversized-chain').exists())
        destination = self.root / 'full-chain'
        receipt = history.verify(run, extract_to=destination, max_bytes=48)
        self.assertTrue(receipt['base_archives_checked'])
        self.assertEqual((destination / source['relative']).read_bytes(), b'b' * 16)

    def test_verify_cli_accepts_explicit_chain_budget_and_rejects_nonpositive(self):
        source = self.source('session.jsonl', b'a' * (600 * 1024))
        base = self.backup([source])
        Path(source['path']).write_bytes(b'b' * (600 * 1024))
        run = self.backup([source], base_run=base)
        directory = Path(history.__file__).parent
        embedded = '\n'.join((directory / name).read_text() for name in (
            'native_sources.py', 'native_retention.py', 'native_restore.py', 'native_history.py'))
        for launcher in ([sys.executable, str(directory / 'native_history.py')],
                         [sys.executable, '-c', embedded]):
            for budget, succeeds in ((1, False), (2, True), (0, False), (-1, False), (None, True)):
                with self.subTest(embedded='-c' in launcher, budget=budget):
                    arguments = ['verify', '--run', str(run)]
                    if budget is not None:
                        arguments += ['--max-expanded-mib', str(budget)]
                    result = subprocess.run(launcher + arguments, text=True, capture_output=True, timeout=30)
                    self.assertEqual(result.returncode == 0, succeeds, result.stderr)
                    if succeeds:
                        self.assertEqual(json.loads(result.stdout)['status'], 'verified')
                    else:
                        error = json.loads(result.stderr)['error']
                        self.assertIn('must be positive' if budget <= 0 else 'verification budget', error)

    def test_full_extract_cli_forwards_budget_to_both_verification_passes(self):
        source = self.source('session.jsonl', b'a' * 8)
        base = self.backup([source])
        Path(source['path']).write_bytes(b'b' * 8)
        run = self.backup([source], base_run=base)
        real_verify = history.verify
        default_bytes = 65536 * 1024**2
        for budget in (None, 131072, 0, -1):
            with self.subTest(budget=budget):
                destination = self.root / ('full-extract-' + str(budget))
                arguments = ['history', 'extract', '--run', str(run),
                             '--destination', str(destination)]
                if budget is not None:
                    arguments += ['--max-expanded-mib', str(budget)]
                checked_budgets = []

                def scaled_verify(*args, max_bytes=default_bytes, **kwargs):
                    checked_budgets.append(max_bytes)
                    # Scale the real 64/128 GiB CLI limits to 8/16-byte fixtures.
                    return real_verify(*args, max_bytes=max_bytes * 8 // default_bytes, **kwargs)

                with mock.patch.object(sys, 'argv', arguments), \
                        mock.patch.object(history, 'verify', side_effect=scaled_verify), \
                        contextlib.redirect_stdout(io.StringIO()) as output:
                    if budget == 131072:
                        history.main()
                    else:
                        expected = 'verification budget' if budget is None else 'must be positive'
                        with self.assertRaisesRegex(ValueError, expected):
                            history.main()
                if budget == 131072:
                    self.assertEqual(checked_budgets, [2 * default_bytes, 2 * default_bytes])
                    self.assertEqual(json.loads(output.getvalue())['status'], 'verified')
                    self.assertEqual((destination / source['relative']).read_bytes(), b'b' * 8)
                else:
                    self.assertEqual(checked_budgets, [default_bytes] if budget is None else [])
                    self.assertFalse(destination.exists())

    def test_lock_and_retry_preserve_completed_backup(self):
        source = self.source("session.jsonl")
        run = self.backup([source])
        before = {part.name: part.read_bytes() for part in self.parts(run)}
        lock = self.output / ".native-history.lock"
        lock.write_text("fixture active writer")
        with self.assertRaises(FileExistsError):
            self.backup([source])
        self.assertEqual(lock.read_text(), "fixture active writer")
        lock.unlink()
        next_run = self.backup([source])
        self.assertNotEqual(run, next_run)
        self.assertEqual({part.name: part.read_bytes() for part in self.parts(run)}, before)
        self.assertEqual(history.verify(run)["files"], 1)
        first = history.handoff(run)
        second = history.handoff(run)
        self.assertEqual([f['name'] for f in first['files']], [f['name'] for f in second['files']])
        verification = next(f for f in second['files'] if f['name'] == 'verification.json')
        self.assertEqual(verification['sha256'], history.digest_file(run / 'verification.json'))
        self.assertEqual(len([path for path in self.output.iterdir() if path.is_dir()]), 2)

    def test_cloud_receipt_mismatches_cannot_release_parts(self):
        run = self.backup([self.source("session.jsonl")])
        valid = self.cloud_receipt(run)
        for field, value in (("run_id", "other-run"), ("owner", "other-owner"),
                             ("parent_folder_id", "other-parent"), ("private", False)):
            with self.subTest(field=field):
                receipt = {**valid, field: value}
                with self.assertRaises(ValueError):
                    self.record(run, receipt)
                self.assertTrue(all(part.exists() for part in self.parts(run)))
        receipt = self.cloud_receipt(run)
        receipt["files"][0]["bytes"] += 1
        with self.assertRaisesRegex(ValueError, "metadata"):
            self.record(run, receipt)
        self.assertFalse((run / "cloud-receipt.json").exists())

    def test_local_backup_needs_no_cloud_configuration(self):
        with mock.patch.dict(history.os.environ, {}, clear=True):
            run = self.backup([self.source("session.jsonl")], cloud_parent_id=None, cloud_owner=None)
            self.assertNotIn("cloud_destination", self.manifest(run))
            self.assertFalse((run / "cloud-handoff.json").exists())
            self.assertEqual(history.verify(run)["files"], 1)
            with self.assertRaisesRegex(ValueError, "configure.*cloud-parent-id"):
                history.handoff(run)
            handoff = history.handoff(run, cloud_parent_id="other-fixture-parent",
                                      cloud_owner="archive-owner@example.invalid")
        self.assertEqual(handoff["parent_folder_id"], "other-fixture-parent")
        self.assertEqual(handoff["owner"], "archive-owner@example.invalid")
        self.record(run, self.cloud_receipt(run))
        self.assertEqual(history.release_local(run)["verification_level"], "sha256")

    def test_cloud_configuration_environment_and_pair_validation(self):
        with mock.patch.dict(history.os.environ, {"CONTRAIL_HISTORY_CLOUD_PARENT": "environment-parent",
                                                  "CONTRAIL_HISTORY_CLOUD_OWNER": "environment@example.invalid"}, clear=True):
            run = self.backup(cloud_parent_id=None, cloud_owner=None)
            self.assertEqual(self.manifest(run)["cloud_destination"],
                             {"parent_id": "environment-parent", "owner": "environment@example.invalid"})
        with mock.patch.dict(history.os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "both be configured"):
                self.backup(cloud_owner=None)

    def test_legacy_recorded_cloud_configuration_is_preserved(self):
        run = self.backup([self.source("session.jsonl")])
        manifest = self.manifest(run)
        manifest.pop("cloud_destination")
        history.write_json(run / "manifest.json", manifest)
        verification = history.verify(run)
        verification.pop("manifest_sha256")  # Original receipts did not bind this field.
        history.write_json(run / "verification.json", verification)
        with mock.patch.dict(history.os.environ, {}, clear=True):
            handoff = history.handoff(run)
        self.assertEqual(handoff["parent_folder_id"], "fixture-parent")
        self.assertEqual(handoff["owner"], "owner@example.invalid")
        self.record(run, self.cloud_receipt(run))
        self.assertEqual(history.release_local(run)["verification_level"], "sha256")

    def test_handoff_and_release_delta_with_released_parent(self):
        source = self.source("session.jsonl", b"base")
        base = self.backup([source])
        self.record(base, self.cloud_receipt(base))
        history.release_local(base)
        Path(source["path"]).write_bytes(b"delta")
        run = self.backup([source], base_run=base)
        self.assertEqual(history.handoff(run)["required_base_runs"], [base.name])
        self.record(run, self.cloud_receipt(run))
        self.assertEqual(history.release_local(run)["verification_level"], "sha256")
        self.assertFalse(any(part.exists() for part in self.parts(run)))
        self.assertEqual(Path(source["path"]).read_bytes(), b"delta")

    def test_incremental_backup_with_legacy_released_parent(self):
        source = self.source("session.jsonl", b"base")
        base = self.backup([source])
        manifest = self.manifest(base)
        manifest.pop("catalog")
        manifest.pop("backup_kind")
        manifest.pop("comparison")
        history.write_json(base / "manifest.json", manifest)
        verification = history.verify(base)
        verification.pop("manifest_sha256")
        history.write_json(base / "verification.json", verification)
        history.handoff(base)
        self.record(base, self.cloud_receipt(base))
        history.release_local(base)
        retained = {name: (base / name).read_bytes() for name in ("manifest.json", "verification.json", "cloud-handoff.json")}
        Path(source["path"]).write_bytes(b"delta")
        run = self.backup([source], base_run=base)
        self.assertEqual(history.handoff(run)["required_base_runs"], [base.name])
        self.record(run, self.cloud_receipt(run))
        self.assertEqual(history.release_local(run)["verification_level"], "sha256")
        self.assertEqual(retained, {name: (base / name).read_bytes() for name in retained})

    def test_released_legacy_base_requires_checksum_evidence_for_new_backup(self):
        source = self.source("session.jsonl", b"base")
        base = self.backup([source])
        verification = history.verify(base)
        verification.pop("manifest_sha256")
        history.write_json(base / "verification.json", verification)
        history.handoff(base)
        self.record(base, self.cloud_receipt(base))
        history.release_local(base)
        receipt_path = base / "cloud-receipt.json"
        receipt = json.loads(receipt_path.read_text())
        for item in receipt["files"]:
            item.pop("sha256")
        receipt_path.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, "checksum verified"):
            self.backup([source], base_run=base)

    def test_released_parent_remote_evidence_revalidated_for_delta(self):
        source = self.source("session.jsonl", b"base")
        base = self.backup([source])
        self.record(base, self.cloud_receipt(base))
        history.release_local(base)
        Path(source["path"]).write_bytes(b"delta")
        run = self.backup([source], base_run=base)
        self.record(run, self.cloud_receipt(run))
        receipt_path = base / "cloud-receipt.json"
        original = json.loads(receipt_path.read_text())
        for checksum in (None, "wrong-checksum"):
            with self.subTest(checksum=checksum):
                receipt = json.loads(json.dumps(original))
                for item in receipt["files"]:
                    if checksum is None:
                        item.pop("sha256")
                    else:
                        item["sha256"] = checksum
                receipt_path.write_text(json.dumps(receipt))
                for operation in (history.handoff, history.release_local):
                    with self.assertRaisesRegex(ValueError, "checksum"):
                        operation(run)
                self.assertTrue(all(part.exists() for part in self.parts(run)))
        receipt_path.write_text(json.dumps(original))
        manifest_path = base / "manifest.json"
        manifest = self.manifest(base)
        manifest["parts"][0]["sha256"] = "wrong-manifest-checksum"
        manifest_path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "base manifest checksum mismatch"):
            history.release_local(run)
        self.assertTrue(all(part.exists() for part in self.parts(run)))

    def test_size_only_and_wrong_checksums_retain_local_parts(self):
        run = self.backup([self.source("session.jsonl")])
        for checksum in (None, "wrong-checksum"):
            with self.subTest(checksum=checksum):
                receipt = self.cloud_receipt(run)
                for item in receipt["files"]:
                    if checksum is None:
                        item.pop("sha256")
                    else:
                        item["sha256"] = checksum
                if checksum is None:
                    result = self.record(run, receipt)
                    self.assertEqual(result["verification_level"], "size-only")
                    with self.assertRaisesRegex(ValueError, "checksum verified"):
                        history.release_local(run)
                else:
                    with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                        self.record(run, receipt)
                self.assertTrue(all(part.exists() for part in self.parts(run)))
        self.assertFalse((run / "local-release.json").exists())

    def test_each_supplied_cloud_checksum_must_match_even_if_other_is_correct(self):
        run = self.backup([self.source("session.jsonl")])
        handoff = json.loads((run / "cloud-handoff.json").read_text())
        for algorithm in ("sha256", "md5"):
            with self.subTest(algorithm=algorithm):
                receipt = self.cloud_receipt(run)
                for remote, local in zip(receipt["files"], handoff["files"]):
                    remote["md5"] = local["md5"]
                receipt["files"][0][algorithm] = "wrong-checksum"
                with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                    self.record(run, receipt)
                self.assertTrue(all(part.exists() for part in self.parts(run)))
        self.assertFalse((run / "cloud-receipt.json").exists())

    def test_size_only_release_requires_explicit_opt_in_and_records_bindings(self):
        source = self.source("session.jsonl")
        run = self.backup([source])
        self.record(run, self.size_only_receipt(run))
        with self.assertRaisesRegex(ValueError, "checksum verified"):
            history.release_local(run)
        self.assertTrue(all(part.exists() for part in self.parts(run)))
        with mock.patch.object(history, "verify", side_effect=AssertionError("release repeated archive extraction")):
            result = history.release_local(run, accept_size_only=True)
        self.assertEqual(result["verification_level"], "size-only")
        self.assertEqual(result["release_policy"], "provider-upload-integrity")
        self.assertTrue(result["accept_size_only"])
        self.assertEqual(result["bindings"], history.release_bindings(run))
        self.assertFalse(any(part.exists() for part in self.parts(run)))
        self.assertEqual(Path(source["path"]).read_bytes(), b"fixture")
        self.assertEqual(history.release_local(run), result)

    def test_incremental_continuation_from_authorized_size_only_released_base(self):
        source = self.source("session.jsonl", b"base")
        base = self.backup([source])
        self.record(base, self.size_only_receipt(base))
        history.release_local(base, accept_size_only=True)
        Path(source["path"]).write_bytes(b"delta")
        run = self.backup([source], base_run=base)
        self.assertEqual(history.handoff(run)["required_base_runs"], [base.name])
        self.record(run, self.cloud_receipt(run))
        with self.assertRaisesRegex(ValueError, "checksum verified"):
            history.release_local(run)
        self.assertTrue(all(part.exists() for part in self.parts(run)))
        result = history.release_local(run, accept_size_only=True)
        self.assertEqual(result["release_policy"], "provider-upload-integrity")
        self.assertFalse(any(part.exists() for part in self.parts(run)))

    def test_strict_release_accepts_bound_full_parent_readback_without_rewriting_history(self):
        source = self.source('session.jsonl', b'base')
        base = self.backup([source])
        self.record(base, self.size_only_receipt(base))
        downloaded = self.readback_downloads(base)
        history.release_local(base, accept_size_only=True)
        history.verify_readback(base, downloaded)
        retained = {path.name: path.read_bytes() for path in base.iterdir()}
        Path(source['path']).write_bytes(b'delta')
        run = self.backup([source], base_run=base)
        self.record(run, self.cloud_receipt(run))
        proof_path = base / 'cloud-readback.json'
        proof = json.loads(proof_path.read_text())
        proof['files'][0]['sha256'] = '0' * 64
        history.write_json(proof_path, proof)
        with self.assertRaisesRegex(ValueError, 'readback evidence'):
            history.release_local(run)
        self.assertTrue(all(part.exists() for part in self.parts(run)))
        proof_path.write_bytes(retained[proof_path.name])
        result = history.release_local(run)
        self.assertEqual(result['release_policy'], 'checksums-required')
        self.assertEqual(result['verification_level'], 'sha256')
        self.assertFalse(result['accept_size_only'])
        self.assertEqual({name: (base / name).read_bytes() for name in retained}, retained)
        self.assertFalse(any(part.exists() for part in self.parts(run)))

    def test_parent_readback_refuses_tampered_incomplete_or_wrong_origin_proofs(self):
        source = self.source('session.jsonl', b'base')
        base = self.backup([source])
        self.record(base, self.size_only_receipt(base))
        downloaded = self.readback_downloads(base)
        history.release_local(base, accept_size_only=True)
        original = history.verify_readback(base, downloaded)
        manifest = self.manifest(base)
        mutations = [
            lambda p: p.update(format='unknown'),
            lambda p: p.update(status='pending'),
            lambda p: p.update(verification_level='size-only'),
            lambda p: p.update(run_id='other-run'),
            lambda p: p.update(manifest_sha256='0' * 64),
            lambda p: p.update(archive_sha256='0' * 64),
            lambda p: p.update(owner='other@example.invalid'),
            lambda p: p.update(parent_folder_id='other-parent'),
            lambda p: p.update(folder_id='other-folder'),
            lambda p: p.update(private=False),
            lambda p: p['bindings'].pop('verification.json'),
            lambda p: p['bindings'].update({'cloud-receipt.json': '0' * 64}),
            lambda p: p['archive_verification'].update(status='pending'),
            lambda p: p['archive_verification'].update(files=0),
            lambda p: p['archive_verification'].update(sqlite_integrity='failed'),
            lambda p: p['archive_verification'].update(archive_sha256='0' * 64),
            lambda p: p['archive_verification'].pop('verification'),
            lambda p: p.pop('archive_verification'),
            lambda p: p['files'].pop(),
            lambda p: p['files'].append(p['files'][0]),
            lambda p: p['files'][0].update(id='other-id'),
            lambda p: p['files'][0].update(bytes=999),
            lambda p: p['files'][0].update(sha256='0' * 64),
        ]
        for index, mutate in enumerate(mutations):
            with self.subTest(index=index):
                proof = json.loads(json.dumps(original))
                mutate(proof)
                history.write_json(base / 'cloud-readback.json', proof)
                with self.assertRaisesRegex(ValueError, 'readback evidence'):
                    history.verified_cloud_archive(base, manifest)

    def test_parent_readback_refuses_stale_original_evidence_and_reused_remote_ids(self):
        source = self.source('session.jsonl', b'base')
        base = self.backup([source])
        self.record(base, self.size_only_receipt(base))
        downloaded = self.readback_downloads(base)
        history.release_local(base, accept_size_only=True)
        history.verify_readback(base, downloaded)
        for name, field in (('verification.json', 'verified_utc'),
                            ('cloud-handoff.json', 'workflow'), ('cloud-receipt.json', 'recorded_utc')):
            with self.subTest(name=name):
                path = base / name
                original = path.read_bytes()
                changed = json.loads(original)
                changed[field] = 'changed'
                history.write_json(path, changed)
                try:
                    with self.assertRaisesRegex(ValueError, 'readback evidence|cloud handoff'):
                        history.verified_cloud_archive(base, self.manifest(base))
                finally:
                    path.write_bytes(original)
        receipt_path = base / 'cloud-receipt.json'
        receipt = json.loads(receipt_path.read_text())
        receipt['files'][1]['id'] = receipt['files'][0]['id']
        history.write_json(receipt_path, receipt)
        proof_path = base / 'cloud-readback.json'
        proof = json.loads(proof_path.read_text())
        proof['files'][1]['id'] = proof['files'][0]['id']
        proof['bindings']['cloud-receipt.json'] = history.digest_file(receipt_path)
        history.write_json(proof_path, proof)
        with self.assertRaisesRegex(ValueError, 'readback evidence'):
            history.verified_cloud_archive(base, self.manifest(base))

    def test_size_only_released_base_requires_unchanged_authorization_bindings(self):
        source = self.source("session.jsonl", b"base")
        base = self.backup([source])
        self.record(base, self.size_only_receipt(base))
        history.release_local(base, accept_size_only=True)
        Path(source["path"]).write_bytes(b"delta")
        run = self.backup([source], base_run=base)
        self.record(run, self.cloud_receipt(run))
        release_path = base / "local-release.json"
        original = json.loads(release_path.read_text())
        release = json.loads(json.dumps(original))
        release["bindings"]["manifest.json"] = "changed-binding"
        release_path.write_text(json.dumps(release))
        for operation in (lambda: self.backup([source], base_run=base),
                          lambda: history.handoff(run),
                          lambda: history.release_local(run, accept_size_only=True)):
            with self.assertRaisesRegex(ValueError, "authorization evidence changed"):
                operation()
        self.assertTrue(all(part.exists() for part in self.parts(run)))
        release_path.write_text(json.dumps(original))
        receipt_path = base / "cloud-receipt.json"
        receipt = json.loads(receipt_path.read_text())
        receipt["recorded_utc"] = "changed"
        receipt_path.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, "authorization evidence changed"):
            history.handoff(run)
        self.assertTrue(all(part.exists() for part in self.parts(run)))

    def test_missing_base_parts_cannot_use_unapproved_size_only_receipt(self):
        source = self.source("session.jsonl", b"base")
        base = self.backup([source])
        self.record(base, self.size_only_receipt(base))
        for part in self.parts(base):
            part.unlink()
        with self.assertRaisesRegex(ValueError, "checksum verified"):
            self.backup([source], base_run=base)

    def test_interrupted_size_only_release_requires_same_explicit_policy(self):
        run = self.backup([self.source("session.jsonl", bytes(range(256)) * 4)], part_bytes=64)
        parts = self.parts(run)
        self.record(run, self.size_only_receipt(run))
        original = Path.unlink
        def interrupt_second_part(path, *args, **kwargs):
            if path == parts[1]:
                raise KeyboardInterrupt("fixture interruption")
            return original(path, *args, **kwargs)
        with mock.patch.object(Path, "unlink", interrupt_second_part):
            with self.assertRaises(KeyboardInterrupt):
                history.release_local(run, accept_size_only=True)
        self.assertFalse(parts[0].exists())
        with self.assertRaisesRegex(ValueError, "same explicit release policy"):
            history.release_local(run)
        self.assertTrue(parts[1].exists())
        result = history.release_local(run, accept_size_only=True)
        self.assertEqual(result["verification_level"], "size-only")
        self.assertFalse(any(part.exists() for part in parts))

    def test_release_recomputes_cloud_evidence_instead_of_trusting_stale_level(self):
        source = self.source("session.jsonl")
        run = self.backup([source])
        self.record(run, self.cloud_receipt(run))
        receipt_path = run / "cloud-receipt.json"
        receipt = json.loads(receipt_path.read_text())
        for item in receipt["files"]:
            item.pop("sha256")
        receipt_path.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, "checksum verified"):
            history.release_local(run)
        self.assertTrue(all(part.exists() for part in self.parts(run)))
        self.assertEqual(Path(source["path"]).read_bytes(), b"fixture")

    def test_matching_but_stale_handoff_and_receipt_cannot_release_current_bytes(self):
        run = self.backup([self.source("session.jsonl")])
        receipt = self.cloud_receipt(run)
        handoff_path = run / "cloud-handoff.json"
        handoff = json.loads(handoff_path.read_text())
        handoff["files"][0]["sha256"] = "stale-checksum"
        receipt["files"][0]["sha256"] = "stale-checksum"
        handoff_path.write_text(json.dumps(handoff))
        with self.assertRaisesRegex(ValueError, "handoff.*local bytes"):
            self.record(run, receipt)
        self.assertTrue(all(part.exists() for part in self.parts(run)))
        self.assertFalse((run / "cloud-receipt.json").exists())

    def test_interrupted_release_can_resume_after_one_part_was_removed(self):
        source = self.source("session.jsonl", bytes(range(256)) * 4)
        run = self.backup([source], part_bytes=64)
        parts = self.parts(run)
        self.assertGreater(len(parts), 2)
        self.record(run, self.cloud_receipt(run))
        original = Path.unlink
        def interrupt_second_part(path, *args, **kwargs):
            if path == parts[1]:
                raise KeyboardInterrupt("fixture interrupted release")
            return original(path, *args, **kwargs)
        with mock.patch.object(Path, "unlink", interrupt_second_part):
            with self.assertRaises(KeyboardInterrupt):
                history.release_local(run)
        self.assertFalse(parts[0].exists())
        self.assertTrue(parts[1].exists())
        result = history.release_local(run)
        self.assertEqual(set(result["removed_parts"]), {part.name for part in parts})
        self.assertFalse(any(part.exists() for part in parts))
        self.assertEqual(Path(source["path"]).read_bytes(), bytes(range(256)) * 4)

    def test_failed_cloud_receipt_write_can_be_retried_without_stale_temp(self):
        run = self.backup([self.source("session.jsonl")])
        receipt = self.cloud_receipt(run)
        with mock.patch.object(history.os, "replace", side_effect=OSError("fixture interrupted metadata write")):
            with self.assertRaisesRegex(OSError, "interrupted metadata write"):
                self.record(run, receipt)
        self.assertTrue(all(part.exists() for part in self.parts(run)))
        self.assertEqual(list(run.glob("cloud-receipt.json*.tmp")), [])
        self.assertEqual(self.record(run, receipt)["verification_level"], "sha256")

    def test_verified_cloud_release_removes_only_archive_parts(self):
        source = self.source("session.jsonl")
        run = self.backup([source])
        parts = self.parts(run)
        self.record(run, self.cloud_receipt(run))
        result = history.release_local(run)
        self.assertEqual(result["native_histories_deleted"], 0)
        self.assertFalse(any(part.exists() for part in parts))
        self.assertTrue((run / "manifest.json").exists())
        self.assertTrue((run / "cloud-receipt.json").exists())
        self.assertEqual(Path(source["path"]).read_bytes(), b"fixture")
        self.assertEqual(history.release_local(run), result)


class AntigravityHistoryTests(unittest.TestCase):
    setUp = NativeHistoryTests.setUp
    source = NativeHistoryTests.source
    backup = NativeHistoryTests.backup
    manifest = NativeHistoryTests.manifest

    def test_antigravity_only_incremental_adds_legacy_profiles_without_path_collisions(self):
        identity = '12345678-1234-1234-1234-123456789012'
        relative = 'conversations/' + identity + '.pb'
        current = self.source('.gemini/antigravity/' + relative, b'current-profile')
        current['app'] = 'antigravity'
        inventory = history.discover(self.home)
        inventory['scope'] = ['antigravity']
        base = Path(history.backup(self.home, self.output, inventory=inventory,
                    scratch_bytes=1024**2, output_bytes=2 * 1024**2)['run'])
        expected = {current['relative']: b'current-profile'}
        for profile in ('antigravity-cli', 'antigravity-ide'):
            source = self.source('.gemini/' + profile + '/' + relative, profile.encode())
            expected[source['relative']] = profile.encode()
        summary = self.source('.gemini/antigravity-cli/jetbox_summaries_proto.pb', b'legacy-summary')
        expected[summary['relative']] = b'legacy-summary'
        self.source('.gemini/antigravity-backup/' + relative, b'redundant-copy')
        self.source('.gemini/antigravity-cli/auth.json', b'private-profile-marker')
        inventory = history.discover(self.home)
        inventory['scope'] = ['antigravity']
        run = Path(history.backup(self.home, self.output, inventory=inventory, base_run=base,
                   scratch_bytes=1024**2, output_bytes=2 * 1024**2)['run'])
        manifest = self.manifest(run)
        self.assertEqual(manifest['inventory']['scope'], ['antigravity'])
        self.assertEqual(manifest['comparison']['new_files'], 3)
        self.assertEqual(manifest['comparison']['unchanged_files'], 1)
        self.assertEqual({record['name'] for record in manifest['catalog']}, set(expected))
        self.assertEqual({record['app'] for record in manifest['catalog']}, {'antigravity'})
        target = self.root / 'restored-legacy-profiles'
        history.extract(run, target)
        self.assertEqual({name: (target / name).read_bytes() for name in expected}, expected)
        self.assertFalse((target / '.gemini/antigravity-backup').exists())
        self.assertFalse((target / '.gemini/antigravity-cli/auth.json').exists())

    def test_antigravity_legacy_unknown_database_schema_fails_without_native_changes(self):
        identity = '12345678-1234-1234-1234-123456789012'
        for profile in ('antigravity-cli', 'antigravity-ide'):
            with self.subTest(profile=profile):
                source = self.source('.gemini/' + profile + '/conversations/' + identity + '.db', sqlite=True)
                source['app'] = 'antigravity'
                with contextlib.closing(sqlite3.connect(source['path'])) as database:
                    database.execute('CREATE TABLE account_credentials(token TEXT)')
                    database.execute("INSERT INTO account_credentials VALUES ('private-profile-marker')")
                    database.commit()
                before = Path(source['path']).read_bytes()
                with self.assertRaisesRegex(ValueError, 'unrecognized Antigravity history database layout'):
                    self.backup([source])
                self.assertEqual(Path(source['path']).read_bytes(), before)
                self.assertEqual(list(self.output.iterdir()), [])

    def test_backup_output_refuses_legacy_antigravity_profiles_and_descendants(self):
        for profile in ('antigravity-cli', 'antigravity-ide'):
            root = self.home / '.gemini' / profile
            for output in (root, root / 'backups', root / 'nested/backups'):
                with self.subTest(output=output):
                    with self.assertRaisesRegex(ValueError, 'outside live app stores'):
                        history.backup(self.home, output, inventory={'sources': []})
                    self.assertFalse(root.exists())
            root.mkdir(parents=True)
            alias = self.root / (profile + '-alias')
            alias.symlink_to(root, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, 'symlink output'):
                history.backup(self.home, alias / 'backups', inventory={'sources': []})
            self.assertFalse((root / 'backups').exists())

    def test_antigravity_incremental_from_legacy_all_apps_and_recovery(self):
        codex = self.source(".codex/sessions/session.jsonl", b"old-history")
        codex['app'] = 'codex'
        legacy = {'sources': [codex], 'versions': {'codex': None},
                  'unsupported': [], 'exclusions': [], 'scope': 'all installed default-profile apps'}
        base = Path(history.backup(self.home, self.output, inventory=legacy,
                    scratch_bytes=1024**2, output_bytes=2 * 1024**2)['run'])
        identity = '12345678-1234-1234-1234-123456789012'
        conversation = self.source('.gemini/antigravity/conversations/' + identity + '.pb', b'native-protobuf')
        conversation['app'] = 'antigravity'
        inventory = history.discover(self.home)
        inventory['scope'] = 'all installed default-profile apps'
        run = Path(history.backup(self.home, self.output, inventory=inventory, base_run=base,
                   scratch_bytes=1024**2, output_bytes=2 * 1024**2)['run'])
        manifest = self.manifest(run)
        self.assertEqual(manifest['comparison']['new_files'], 1)
        self.assertEqual(manifest['comparison']['unchanged_files'], 1)
        self.assertEqual(manifest['base']['run_id'], base.name)
        self.assertEqual({r['app'] for r in manifest['catalog']}, {'codex', 'antigravity'})
        self.assertEqual(history.list_catalog(run, app='antigravity')['matched_files'], 1)
        self.assertNotIn('\n ', (run / 'manifest.json').read_text())
        target = self.root / 'restored'
        history.extract(run, target)
        self.assertEqual((target / conversation['relative']).read_bytes(), b'native-protobuf')
        self.assertEqual((target / codex['relative']).read_bytes(), b'old-history')

    def test_handoff_persists_fresh_verification_and_binds_it(self):
        run = self.backup([self.source('session.jsonl')])
        stale = json.loads((run / 'verification.json').read_text())
        stale['verified_utc'] = 'stale-fixture'
        history.write_json(run / 'verification.json', stale)
        handoff = history.handoff(run)
        fresh = json.loads((run / 'verification.json').read_text())
        self.assertNotEqual(fresh['verified_utc'], 'stale-fixture')
        self.assertEqual(fresh['manifest_sha256'], history.digest_file(run / 'manifest.json'))
        entry = next(f for f in handoff['files'] if f['name'] == 'verification.json')
        self.assertEqual(entry['sha256'], history.digest_file(run / 'verification.json'))

    def test_antigravity_live_wal_snapshot_projects_only_private_copy(self):
        identity = '12345678-1234-1234-1234-123456789012'
        source = self.source('.gemini/antigravity/conversations/' + identity + '.db', sqlite=True)
        source['app'] = 'antigravity'
        with contextlib.closing(sqlite3.connect(source['path'])) as live:
            live.execute('PRAGMA journal_mode=WAL')
            for name in ('trajectory_meta', 'steps'):
                columns = native_sources._ANTIGRAVITY_COLUMNS[name].split()
                live.execute('CREATE TABLE ' + name + ' (' + ','.join(c + ' BLOB' for c in columns) + ')')
                live.execute('INSERT INTO ' + name + ' VALUES (' + ','.join('?' for _ in columns) + ')', tuple(b'history' for _ in columns))
            live.execute('CREATE TABLE account_credentials(token TEXT)')
            live.execute("INSERT INTO account_credentials VALUES ('private-profile-marker')")
            live.commit()
            run = self.backup([source])
            self.assertEqual(live.execute('SELECT token FROM account_credentials').fetchone(), ('private-profile-marker',))
            target = self.root / 'restored'
            history.extract(run, target)
            with contextlib.closing(sqlite3.connect(target / source['relative'])) as restored:
                self.assertEqual(restored.execute('SELECT step_payload FROM steps').fetchone(), (b'history',))
                self.assertFalse(restored.execute("SELECT 1 FROM sqlite_master WHERE name='account_credentials'").fetchall())

    def test_antigravity_cli_scope_inventory_catalog_and_output_guard(self):
        import sys
        identity = '12345678-1234-1234-1234-123456789012'
        for profile in ('antigravity', 'antigravity-cli', 'antigravity-ide'):
            self.source('.gemini/' + profile + '/conversations/' + identity + '.pb', b'fixture')
        self.source('.codex/sessions/unselected.jsonl', b'unselected-app')
        with mock.patch.object(sys, 'argv', ['history', 'inventory', '--home', str(self.home)]), contextlib.redirect_stdout(io.StringIO()) as output:
            history.main()
        self.assertEqual(json.loads(output.getvalue())['app_counts']['antigravity'], 3)
        with mock.patch.object(sys, 'argv', ['history', 'backup', '--home', str(self.home), '--output', str(self.output), '--app', 'antigravity', '--scratch-mib', '1', '--output-mib', '2']), contextlib.redirect_stdout(io.StringIO()) as output:
            history.main()
        run = Path(json.loads(output.getvalue())['run'])
        self.assertEqual(self.manifest(run)['inventory']['scope'], ['antigravity'])
        self.assertEqual({record['app'] for record in self.manifest(run)['files']}, {'antigravity'})
        with mock.patch.object(sys, 'argv', ['history', 'catalog', '--run', str(run), '--app', 'antigravity']), contextlib.redirect_stdout(io.StringIO()) as output:
            history.main()
        self.assertEqual(json.loads(output.getvalue())['matched_files'], 3)
        with self.assertRaisesRegex(ValueError, 'outside live app stores'):
            history.backup(self.home, self.home / '.gemini/antigravity/backup')


if __name__ == "__main__":
    unittest.main()
