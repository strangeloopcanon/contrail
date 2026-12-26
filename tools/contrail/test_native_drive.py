"""Transport tests. No Google credentials, network, or real histories."""

from argparse import Namespace
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

import native_drive as drive
import native_google as google
import native_pack as pack
import native_storage as storage
import native_vault as v

OWNER = "user@example.test"
GROUP = "c1-00000001-" + "a" * 32
COMMIT = GROUP + "-commit.bin"


def remote(id_="item", parent="dir", title=COMMIT):
    return dict(
        id=id_,
        name=title,
        mimeType=v.BINARY,
        shared=False,
        trashed=False,
        parents=[parent],
        capabilities={"canShare": True},
        permissions=[dict(type="user", role="owner", emailAddress=OWNER)],
        size="42",
        sha256Checksum="5" * 64,
    )


class Private(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.keypath = self.root / "key"
        self.piece = dict(name=COMMIT, id="item", bytes=42, sha256="5" * 64)

    def test_owner_only_including_folders_and_trash(self):
        good = google.normalize(remote())
        v.validate_object(good, OWNER, "dir", self.piece)
        for field, value in [
            ("parent_ids", ["other"]),
            ("title", "different"),
            ("mime_type", "text/plain"),
            ("shared", True),
            ("trashed", True),
            ("trashed", None),
            ("drive_id", "team"),
            ("shortcut_target_id", "file"),
            ("current_user_can_share", False),
            ("permissions", []),
            ("permissions", good["permissions"] * 2),
            ("permissions", [dict(type="anyone")]),
            ("permissions", [dict(type="user", role="reader", emailAddress=OWNER)]),
            (
                "permissions",
                [dict(type="user", role="owner", emailAddress="other@example.test")],
            ),
            ("size", "43"),
            ("sha256_checksum", "6" * 64),
            ("id", "other"),
        ]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                v.validate_object({**good, field: value}, OWNER, "dir", self.piece)
        good.pop("trashed")
        v.validate_object({**good, "active_parent_id": "dir"}, OWNER, "dir", self.piece)
        with self.assertRaises(ValueError):
            v.validate_object(
                {**good, "active_parent_id": "another"}, OWNER, "dir", self.piece
            )
        with self.assertRaises(ValueError):
            v.validate_folder(good, OWNER)

    def test_plain_framing_is_explicit_and_checks_damage(self):
        name = "p1-" + GROUP[3:] + "-commit.bin"
        encrypted = GROUP + "-commit.bin"
        data = b"readable"
        wire = v.crypt(None, name, data)
        self.assertEqual(wire[40:], data)
        self.assertEqual(v.crypt(None, name, wire, decrypt=True), data)
        for bad in (wire[:-1], wire[:7], wire[:-1] + b"x"):
            with self.assertRaises(ValueError):
                v.crypt(None, name, bad, decrypt=True)
        with self.assertRaises(ValueError):
            v.crypt(None, encrypted, wire, decrypt=True)
        with self.assertRaises(ValueError):
            v.crypt(bytes(32), name, wire, decrypt=True)

    def test_no_key_overwrite_leak_links_or_shared_mode(self):
        path = self.keypath
        generated = v.generate_key(path)
        self.assertEqual(len(generated), 32)
        with self.assertRaises(FileExistsError):
            v.generate_key(path)
        self.assertEqual(v.load_key(path), generated)
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            v.load_key(path)
        path.chmod(0o600)
        link = self.root / "alias"
        link.symlink_to(path)
        with self.assertRaises(ValueError):
            v.load_key(link)
        link.unlink()
        os.link(path, link)
        with self.assertRaises(ValueError):
            v.load_key(path)
        self.assertTrue(link.exists())
        link.unlink()
        path.write_bytes(v.KEY_TAG + b"A\n")
        with self.assertRaises(ValueError):
            v.load_key(path)

    def test_link_interruption_and_unrelated_file(self):
        key = v.generate_key(self.keypath)
        alias = self.root / (v._writer_prefix(self.keypath) + "12345678")
        os.link(self.keypath, alias)
        self.assertEqual(v.load_key(self.keypath), key)
        self.assertFalse(alias.exists())
        job = self.root / "job.json"
        tmp = self.root / (v._writer_prefix(job) + "abc_1234")
        tmp.touch(mode=0o600)
        other = self.root / ".creating-retain"
        other.touch(mode=0o600)
        v.clean_interrupted_write(job)
        self.assertFalse(tmp.exists())
        self.assertTrue(other.exists())

    def test_private_stage_recovery_without_deleting_unknown_siblings(self):
        label = "capture"
        stage = self.root / (".work-capture-" + "a" * 32)
        other = self.root / (".work-capture-" + "b" * 32)
        stage.mkdir(mode=0o700)
        other.mkdir(mode=0o700)
        (stage / "partial").write_bytes(b"incomplete")
        marker = self.root / ".work-capture.json"
        v.save(marker, {"name": stage.name})
        with v.stage_area(self.root, label) as new:
            self.assertFalse(stage.exists())
            self.assertTrue(new.exists())
        self.assertFalse(new.exists())
        self.assertTrue(other.exists())
        v.save(marker, {"name": "../elsewhere"})
        with self.assertRaises(ValueError), v.stage_area(self.root, label):
            pass
        self.assertTrue(other.exists())

    def test_sync_locations_and_live_paths_excluded(self):
        for part in [
            "CloudStorage/Dropbox",
            "OneDrive - Work",
            "Mobile Documents",
            "Google Drive",
            ".codex",
            ".cursor",
        ]:
            with self.subTest(part=part), self.assertRaises(ValueError):
                drive.private_path(self.root / part / "private")
        for item in ["../a", "z/f", "a b", "", "root", "id?", "id\n"]:
            with self.assertRaises(ValueError):
                v.checked_id(item)

    def test_stale_receipt_and_interrupted_download(self):
        ex = drive.Exchange(self.root, OWNER)
        meta = google.normalize(remote())
        path = self.root / "meta-item.json"
        v.save(path, meta)
        os.utime(path, (0, 0))
        with self.assertRaises(drive.Waiting):
            ex.metadata(["item"])
        self.assertFalse(path.exists())
        self.assertEqual(ex.requests[0]["op"], "metadata")
        ex.requests = []
        out = ex.location(self.piece)
        out.write_bytes(b"truncated")
        with self.assertRaises(drive.Waiting):
            ex.download([self.piece])
        self.assertFalse(out.exists())
        out.write_bytes(b"wrong again")
        with self.assertRaises(ValueError):
            ex.download([self.piece])

    def test_linked_download_and_unfinished_metadata_write_recover(self):
        ex = drive.Exchange(self.root, OWNER)
        obj = {**self.piece, "sha256": pack.sha(b"x" * 42)}
        path = ex.location(obj)
        path.write_bytes(b"x" * 42)
        alias = path.with_name(v._writer_prefix(path) + "12345678")
        os.link(path, alias)
        ex.download([obj])
        self.assertFalse(alias.exists())
        self.assertEqual(path.read_bytes(), b"x" * 42)
        stub = self.root / (v._writer_prefix(self.root / "meta-item.json") + "12345678")
        stub.touch(mode=0o600)
        with self.assertRaises(drive.Waiting):
            ex.metadata(["item"])
        self.assertFalse(stub.exists())

    def test_selected_part_ranges_include_dictionary_and_offsets(self):
        cat = pack.Catalog()
        cat.blocks = {
            "base": pack.Block(Path("before"), 1, 20, 40, "raw"),
            "center": pack.Block(Path("after"), v.PART - 2, 6, 40, "zstd-dict", "base"),
        }
        files = {"target": {"blocks": ["center", "center"]}}
        self.assertEqual(v.selected_parts(cat, files), {"before": {0}, "after": {0, 1}})

    def test_replay_checks_bytes_including_reused_blocks(self):
        path = self.root / "staged"
        path.write_bytes(b"1234")
        first = pack.sha(b"12")
        second = pack.sha(b"34")
        prev = {first: pack.Block(self.root, 0, 2, 2, "raw")}
        new = {second: [2, 2, "raw"]}
        original = pack.sha(b"1234")
        storage._check_recipe(path, prev, new, [first, second], original)
        for b in [b"1243", b"2134", b"123", b"12345"]:
            path.write_bytes(b)
            with self.assertRaises(ValueError):
                storage._check_recipe(path, prev, new, [first, second], original)

    def test_strict_control_size_and_duplicate_fields(self):
        for bad in [b'{"a":1,"a":2}', b"[" * (v.CONTROL + 1)]:
            with self.assertRaises(ValueError):
                v.parse(bad)
        with self.assertRaises(ValueError):
            v.reference({**self.piece, "group": GROUP, "folder": "../folder"})
        with self.assertRaises(ValueError):
            v.check_piece({**self.piece, "bytes": v.PART + v.OVERHEAD + 1})

    def test_misconfigured_key_blocks_before_provider_or_capture(self):
        opts = Namespace(
            home=self.root,
            key_file=self.keypath,
            connector=True,
            sign_in=False,
            folder="folder-id",
            owner=OWNER,
            app=["codex"],
        )
        state = storage._store(self.root / "state", create=True)
        drive.setup(opts, state)
        self.keypath.unlink()
        v.generate_key(self.keypath)
        with self.assertRaisesRegex(ValueError, "key changed"):
            drive.configuration(state)
        self.assertFalse((state / "pending").exists())


class HTTP(unittest.TestCase):
    def setUp(self):
        self.g = google.Google(OWNER)
        self.g.token = "placeholder"
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_get_only_provider_hosts_and_bounded_responses(self):
        for url in (
            "http://www.googleapis.com/drive/v3/files",
            "https://example.test/",
            "https://www.googleapis.com.example.test/drive/v3/",
        ):
            with self.assertRaises(ValueError):
                self.g.request("GET", url)
        self.assertIsNone(google.NoRedirect().redirect_request(None))
        with patch.object(
            self.g.opener, "open", return_value=io.BytesIO(b"oversized")
        ), self.assertRaises(ValueError):
            self.g.request("GET", google.BASE + "files", limit=1)

    def test_refresh_and_reread_account(self):
        failures = urllib.error.HTTPError(google.BASE, 401, "expired", {}, None)
        data = json.dumps({"user": {"emailAddress": OWNER}}).encode()
        with patch.object(
            self.g.opener, "open", side_effect=[failures, io.BytesIO(data)]
        ), patch.object(
            self.g, "_auth", side_effect=lambda: setattr(self.g, "token", "refreshed")
        ) as auth, patch.object(google.time, "sleep"):
            self.g.owner_check()
            self.assertEqual(auth.call_count, 1)
        with patch.object(
            self.g,
            "request",
            return_value={"user": {"emailAddress": "someone@example.test"}},
        ), self.assertRaises(ValueError):
            self.g.owner_check()

    def test_latest_rejects_duplicate_or_incomplete_listings(self):
        obj = {**remote("dir", "parent", GROUP), "mimeType": v.FOLDER}
        folder = google.normalize(obj)
        pages = [
            ({"incompleteSearch": True}, "incomplete"),
            ({"files": [obj, obj]}, "multiple"),
            (
                {"files": [{**obj, "name": GROUP.replace("00000001", "00000002")}]},
                "missing",
            ),
            ({"files": [], "nextPageToken": "again"}, "invalid Drive page"),
        ]
        for page, error in pages:
            with self.subTest(error=error), patch.object(
                self.g, "owner_check"
            ), patch.object(self.g, "metadata", return_value=folder), patch.object(
                self.g, "request", return_value=page
            ), self.assertRaisesRegex(ValueError, error):
                self.g.latest("folder")

    def test_latest_handles_empty_first_page(self):
        obj = {**remote("dir", "parent", GROUP), "mimeType": v.FOLDER}
        with patch.object(self.g, "owner_check"), patch.object(
            self.g, "metadata", return_value=google.normalize(obj)
        ), patch.object(
            self.g,
            "request",
            side_effect=[
                {"files": [], "nextPageToken": "go"},
                {"files": [obj]},
                {"files": [remote()]},
            ],
        ) as calls:
            self.assertEqual(self.g.latest("parent"), ("item", {1: (GROUP, "dir")}))
            self.assertIn("pageToken=go", calls.call_args_list[1].args[1])

    def test_interrupted_upload_reuses_reserved_id(self):
        journal = self.root / "id.reserved"
        calls = []
        url = google.UPLOAD + "&upload_id=session"

        def request(method, endpoint, **kwargs):
            calls.append((method, endpoint))
            if "generateIds" in endpoint:
                return {"ids": ["reserved"]}
            if method == "POST":
                self.assertEqual(v.read(journal), {"id": "reserved"})
                self.assertEqual(kwargs["body"]["parents"], ["dir"])
                self.assertEqual(kwargs["body"]["id"], "reserved")
                return {"Location": url}, b""
            if method == "PUT":
                self.assertEqual(endpoint, url)
                self.assertEqual(kwargs["body"], b"sealed")
                raise OSError("lost acknowledgement")
            if not any(m == "PUT" for m, u in calls):
                return None
            return remote("reserved")

        with patch.object(self.g, "request", side_effect=request):
            with self.assertRaises(OSError):
                self.g.create(journal, COMMIT, "dir", data=b"sealed")
            self.assertEqual(
                self.g.create(journal, COMMIT, "dir", data=b"sealed"), "reserved"
            )
        self.assertEqual(1, sum(m == "POST" for m, u in calls))
        self.assertEqual(1, sum("generateIds" in u for m, u in calls))

    def test_upload_redirect_rejected(self):
        with patch.object(
            self.g,
            "request",
            side_effect=[
                {"ids": ["reserved"]},
                None,
                ({"location": "https://example.test/"}, b""),
            ],
        ) as send:
            with self.assertRaises(ValueError):
                self.g.create(self.root / "new", COMMIT, "dir", data=b"sealed")
            self.assertEqual(send.call_count, 3)

    def test_transport_records_observations_and_never_saves_wrong_bytes(self):
        target = self.root / "download"
        action = dict(
            op="download", id="item", bytes=3, sha256=pack.sha(b"abc"), write=target
        )
        with patch.object(self.g, "owner_check"), patch.object(
            self.g, "request", return_value=({}, b"xyz")
        ):
            with self.assertRaises(ValueError):
                self.g.perform([action])
        self.assertFalse(target.exists())
        with patch.object(self.g, "owner_check"), patch.object(
            self.g, "request", return_value=({}, b"abc")
        ):
            self.g.perform([action])
        self.assertEqual(target.read_bytes(), b"abc")
