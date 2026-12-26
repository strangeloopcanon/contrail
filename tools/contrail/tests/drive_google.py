"""Full standalone flow with real packaged encryption and a local HTTP substitute."""

import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import urllib.error
import urllib.parse

sys.path.insert(0, sys.argv[2])
sys._contrail_exe = sys.argv[1]
drive = importlib.import_module("native_drive")
google = importlib.import_module("native_google")
v = importlib.import_module("native_vault")

EMAIL = "private@example.test"
TEST_BYTES = b"test history only\n" * 100
UPLOAD = (
    "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id="
)


class Reply(io.BytesIO):
    def __init__(self, content, headers=None):
        super().__init__(
            content if isinstance(content, bytes) else json.dumps(content).encode()
        )
        self.headers = headers or {}


class Service:
    def __init__(self):
        self.ids = 0
        self.items = {}
        self.starts = {}
        self.bodies = {}
        self.gets = []

    def remember(self, info, body=None):
        key = info["id"]
        assert key not in self.items
        item = {
            **info,
            "shared": False,
            "capabilities": {"canShare": True},
            "trashed": False,
            "permissions": [{"role": "owner", "type": "user", "emailAddress": EMAIL}],
        }
        self.items[key] = item
        if body is not None:
            if plain:
                assert body.startswith(b"CTPLAIN1")
            else:
                assert TEST_BYTES not in body
            self.bodies[key] = body
            item["size"] = str(len(body))
            item["sha256Checksum"] = hashlib.sha256(body).hexdigest()
        return Reply({"id": key})

    def open(self, req, timeout):
        assert timeout > 0 and req.get_header("Authorization") == "Bearer placeholder"
        url = req.full_url
        assert url.startswith("https://www.googleapis.com/")
        path = urllib.parse.urlparse(url).path
        args = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        if req.method == "GET":
            if path.endswith("/about"):
                return Reply({"user": {"emailAddress": EMAIL}})
            if path.endswith("/generateIds"):
                self.ids += 1
                return Reply({"ids": [f"provider{self.ids}"]})
            if path.endswith("/files"):
                query = args["q"][0]
                assert "trashed = false" in query
                parent = query.split("'")[1]
                return Reply(
                    {
                        "files": [
                            obj
                            for obj in self.items.values()
                            if obj.get("parents") == [parent]
                            and not obj["trashed"]
                            and (
                                f"name = '{obj['name']}'" in query
                                or f"mimeType = '{obj['mimeType']}'" in query
                            )
                        ]
                    }
                )
            key = path.split("/")[-1]
            if key not in self.items:
                raise urllib.error.HTTPError(url, 404, "not found", {}, None)
            if args.get("alt") == ["media"]:
                self.gets.append(key)
                return Reply(self.bodies[key])
            assert "permissions" in args["fields"][0] and "trashed" in args["fields"][0]
            return Reply(self.items[key])
        if req.method == "POST":
            data = json.loads(req.data)
            if data["mimeType"] == v.FOLDER:
                return self.remember(data)
            assert req.get_header("X-upload-content-type") == v.BINARY
            self.starts[data["id"]] = data
            return Reply(b"", {"Location": UPLOAD + data["id"]})
        assert req.method == "PUT" and url.startswith(UPLOAD)
        return self.remember(self.starts.pop(args["upload_id"][0]), req.data)


def run(*arguments):
    with patch.object(sys, "argv", ["drive", *map(str, arguments)]), patch.object(
        sys, "stdout", new_callable=io.StringIO
    ) as out:
        drive.main()
        return json.loads(out.getvalue())


for plain in (False, True):
    with tempfile.TemporaryDirectory() as root:
        root = Path(root).resolve()
        os.umask(0o077)
        source = root / "profile"
        item = ".claude/history.jsonl"
        (source / item).parent.mkdir(parents=True)
        (source / item).write_bytes(TEST_BYTES)
        folder = root / "state"
        key = root / "key"
        mode = ["--unencrypted"] if plain else ["--key-file", key]
        service = Service()

        def gcloud(args, **kwargs):
            assert (
                args[1:4] == ["auth", "print-access-token", "--account"]
                and args[4] == EMAIL
            )
            return SimpleNamespace(stdout=b"placeholder\n", returncode=0)

        original = google.subprocess.run
        with patch.object(
            google.urllib.request, "build_opener", return_value=service
        ), patch.object(google.shutil, "which", return_value="gcloud"), patch.object(
            google.subprocess, "run", wraps=google.subprocess.run
        ) as command:
            # Keep real process pipes for RustCrypto.
            command.side_effect = (
                lambda a, **k: gcloud(a, **k) if a[0] == "gcloud" else original(a, **k)
            )
            args = ["--state", folder]
            assert (
                run("setup", "--owner", EMAIL, *mode, "--home", source, *args)["status"]
                == "configured"
            )
            assert key.exists() == (not plain)
            state = run("status", *args)
            assert state["encrypted"] is not plain
            assert state["recovery_key_present"] is not plain
            first = run("backup", *args)
            assert first["encrypted"] is not plain and first["stored_bytes"] > 0
            assert first["commit"]["name"].startswith("p1-" if plain else "c1-")
            assert first["status"] == "verified"
            assert set(service.gets) == set(service.bodies)
            old = set(service.gets)
            service.gets.clear()
            (source / item).write_bytes(TEST_BYTES + b"new")
            second = run("backup", *args)
            assert second["verification"]["mode"] == "incremental"
            assert not old.intersection(service.gets)
            service.gets.clear()
            destination = root / "recovered"
            assert (
                run("restore", *args, "--destination", destination)["source"] == "drive"
            )
            assert (destination / item).read_bytes() == TEST_BYTES + b"new"
            assert (
                second["commit"]["id"] in service.gets
                and first["commit"]["id"] in service.gets
            )
            assert not list(folder.rglob("*-blocks-*.bin"))
            parent = service.items[second["commit"]["folder"]]["parents"][0]
            try:
                run(
                    "setup",
                    "--owner",
                    EMAIL,
                    "--key-file",
                    key,
                    "--home",
                    source,
                    "--state",
                    root / "unrelated",
                    "--folder",
                    parent,
                )
            except ValueError as exc:
                assert "already contains" in str(exc)
            else:
                raise AssertionError("a second chain would break automatic recovery")
            # Loss of local state should not require a per-run ID kept elsewhere.
            standalone = [
                "--owner",
                EMAIL,
                "--folder",
                service.items[second["commit"]["folder"]]["parents"][0],
                *mode,
                "--state",
                root / "blank",
                "--latest",
            ]
            assert run("catalog", *standalone)["commit_id"] == second["commit"]["id"]
            if plain:
                import shutil

                shutil.rmtree(folder)
                shutil.rmtree(source)
                assert not key.exists()
                with patch.object(
                    v, "load_key", side_effect=AssertionError("unexpected key read")
                ):
                    assert run("verify", *standalone)["status"] == "verified"
            offline = root / "offline"
            recovered = run("restore", *standalone, "--destination", offline)
            assert recovered["commit_id"] == second["commit"]["id"]
            assert (offline / item).read_bytes() == TEST_BYTES + b"new"
            assert not (root / "blank").exists()
            service.items[second["commit"]["id"]]["trashed"] = True
            try:
                run("verify", *standalone)
            except ValueError as exc:
                assert "unique commit" in str(exc)
            else:
                raise AssertionError("must not silently fall back to an older tip")
