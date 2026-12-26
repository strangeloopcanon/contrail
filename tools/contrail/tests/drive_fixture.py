"""Native CLI exercise. No network access, real homes or live credentials."""

import hashlib
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

CLI = sys.argv[1]
OWNER = "only@example.test"
ROOT = "privateRoot"
FOLDER = "application/vnd.google-apps.folder"
CONTENT = b"private text that must not be visible to a provider"


class Service:
    def __init__(self):
        self.remote = {}
        self.bytes = {}
        self.downloaded = []
        self.create(ROOT, "root", None)

    def create(self, id_, title, parent, contents=None):
        assert id_ not in self.remote
        assert not any(m["title"] == title for m in self.remote.values())
        self.remote[id_] = {
            "id": id_,
            "mime_type": FOLDER if contents is None else "application/octet-stream",
            "title": title,
            "parent_ids": [parent],
            "shared": False,
            "trashed": False,
            "current_user_can_share": True,
            "permissions": [{"role": "owner", "emailAddress": OWNER, "type": "user"}],
        }
        if contents is not None:
            if title.startswith("p1-"):
                assert contents.startswith(b"CTPLAIN1")
            else:
                assert CONTENT not in contents and b".codex" not in contents
            self.bytes[id_] = contents
            self.remote[id_].update(
                size=str(len(contents)),
                sha256_checksum=hashlib.sha256(contents).hexdigest(),
            )

    def perform(self, a):
        target = Path(a["write"])
        assert not target.exists()
        if a["op"] in ("folder", "upload"):
            data = None
            if a["op"] == "upload":
                data = Path(a["path"]).read_bytes()
                assert (
                    a["bytes"] == len(data)
                    and a["sha256"] == hashlib.sha256(data).hexdigest()
                )
            id_ = "item" + str(len(self.remote))
            self.create(id_, a["name"], a["parent"], data)
            target.write_text(json.dumps({"id": id_}))
        elif a["op"] == "metadata":
            target.write_text(json.dumps(self.remote[a["id"]]))
        else:
            assert a["op"] == "download"
            self.downloaded.append(a["id"])
            target.write_bytes(self.bytes[a["id"]])


def invoke(*args, reject=False):
    r = subprocess.run(
        [CLI, "drive", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "HOME": str(root / "unconfigured-home")},
        cwd=root,
        timeout=90,
    )
    assert (r.returncode != 0) == reject, (str(args[0]), r.stderr[-1000:])
    if reject:
        assert b'"failed"' in r.stderr
        return
    return json.loads(r.stdout)


def complete(*args):
    for _ in range(35):
        plan = invoke(*args)
        if plan["status"] != "needs_drive":
            return plan
        for a in plan["requests"]:
            drive.perform(a)
    raise AssertionError("backup did not converge")


with tempfile.TemporaryDirectory() as td:
    root = Path(td).resolve()
    os.umask(0o077)
    key = root / "recovery.key"
    state = root / "state"
    home = root / "native"
    member = ".codex/sessions/private.jsonl"
    one = home / member
    one.parent.mkdir(mode=0o700, parents=True)
    one.write_bytes(CONTENT + os.urandom(32768))
    original = one.read_bytes()
    other = home / ".claude/history.jsonl"
    other.parent.mkdir()
    other.write_bytes(CONTENT)
    drive = Service()
    init = [
        "setup",
        "--state",
        state,
        "--home",
        home,
        "--key-file",
        key,
        "--owner",
        OWNER,
        "--folder",
        ROOT,
        "--connector",
    ]
    assert invoke("status", "--state", state)["status"] == "not_configured"
    assert not state.exists()
    setup = invoke(*init)
    assert setup["status"] == "configured" and setup["folder_url"].endswith("/" + ROOT)
    invoke(*init, reject=True)
    assert key.stat().st_mode & 0o777 == 0o600
    job = ["backup", "--state", state]
    plan = invoke(*job)
    assert plan["requests"][0]["op"] == "metadata"
    drive.perform(plan["requests"][0])
    plan = invoke(*job)
    assert plan["requests"][0]["op"] == "folder"
    # Simulate termination between moving the prepared payload and removing
    # its private staging journal. Do not regenerate that payload on retry.
    pending = state / "pending"
    leftover = ".work-preparing-" + "d" * 32
    (pending / leftover).mkdir(mode=0o700)
    (pending / ".work-preparing.json").write_text(json.dumps({"name": leftover}))
    assert invoke(*job)["requests"] == plan["requests"]
    assert not (pending / leftover).exists()
    drive.perform(plan["requests"][0])
    for req in invoke(*job)["requests"]:
        drive.perform(req)
    uploads = invoke(*job)["requests"]
    assert len(uploads) == 2 and uploads[0]["op"] == "upload"
    drive.perform(uploads[0])
    assert invoke(*job)["requests"] == uploads[1:]
    drive.perform(uploads[1])
    for req in invoke(*job)["requests"]:
        drive.perform(req)
    downloads = invoke(*job)["requests"]
    for req in downloads:
        drive.perform(req)
    first = Path(downloads[0]["write"])
    good = first.read_bytes()
    first.write_bytes(good[:-1] + bytes([good[-1] ^ 1]))
    retry = invoke(*job)
    assert retry["requests"] == [downloads[0]]
    assert Path(uploads[0]["path"]).exists() and not (state / "head.json").exists()
    drive.perform(retry["requests"][0])
    baseline = complete(*job)
    assert (
        baseline["status"] == "verified" and baseline["verification"]["mode"] == "full"
    )
    assert not (state / "pending").exists() and not list(state.rglob("*-blocks-*.bin"))
    assert one.read_bytes() == original
    assert invoke(*job, "--if-due-days", "14")["status"] == "not_due"
    assert not (state / "pending").exists()
    # All ancestors must still be private, even when no bytes changed.
    drive.remote[ROOT]["shared"] = True
    start = invoke(*job)
    for req in start["requests"]:
        drive.perform(req)
    invoke(*job, reject=True)
    drive.remote[ROOT]["shared"] = False
    for req in start["requests"]:
        if req["id"] == ROOT:
            Path(req["write"]).unlink()
    drive.downloaded.clear()
    one.write_bytes(original + b"appended")
    # An old payload can become unavailable during the upload. A fresh final
    # check must fail without releasing this job or advancing the trusted tip.
    ancestor = downloads[-1]["id"]
    for _ in range(20):
        step = invoke(*job, "--if-due-days", "14")
        requests = step["requests"]
        check = next(
            (
                a
                for a in requests
                if a["op"] == "metadata"
                and a["id"] == ancestor
                and Path(a["write"]).name.startswith("check-")
            ),
            None,
        )
        if check:
            drive.remote[ancestor]["trashed"] = True
        for req in requests:
            drive.perform(req)
        if check:
            invoke(*job, reject=True)
            assert (pending / "payload").is_dir()
            assert json.loads((state / "head.json").read_text()) == baseline["commit"]
            drive.remote[ancestor]["trashed"] = False
            os.utime(check["write"], (0, 0))
            break
    else:
        raise AssertionError("new generation did not recheck ancestor")
    follow = complete(*job, "--if-due-days", "14")
    assert follow["verification"]["mode"] == "incremental"
    assert follow["summary"]["unchanged_files"] == 1
    assert not set(drive.downloaded).intersection(d["id"] for d in downloads)
    steady = complete(*job)
    assert steady["summary"]["pack_bytes"] == 0
    assert invoke("status", "--state", state)["verified_snapshots"] == 3
    # Recovery on a fresh machine has no prior profile, state, or local packs.
    shutil.rmtree(state)
    shutil.rmtree(home)
    params = ["--connector", "--folder", ROOT, "--owner", OWNER, "--key-file", key]
    ref = steady["commit"]
    latest = [
        *params,
        "--commit",
        ref["id"],
        "--commit-sha256",
        ref["sha256"],
        "--exchange",
        root / "received",
    ]
    drive.downloaded.clear()
    assert complete("catalog", *latest, "--contains", "private")["matched"] == 1
    assert not any(
        "-blocks-" in drive.remote[c]["title"] for c in drive.downloaded[-6:]
    )
    result = complete("restore", *latest, "--destination", root / "recovered")
    assert result["generations"] == 3
    assert (root / "recovered" / member).read_bytes() == original + b"appended"
    assert (root / "recovered/.claude/history.jsonl").read_bytes() == CONTENT
    invoke("restore", *latest, "--destination", root / "recovered", reject=True)
    old = baseline["commit"]
    drive.remote[old["id"]].pop("sha256_checksum")
    older = [*params, "--commit", old["id"], "--exchange", root / "older"]
    result = complete(
        "restore", *older, "--member", member, "--destination", root / "previous"
    )
    assert (
        result["files"] == 1 and (root / "previous" / member).read_bytes() == original
    )
    assert not (root / "previous/.claude").exists()
    check = [*latest[:-1], root / "bad-pin"]
    for req in invoke("verify", *check, "--commit-sha256", "f" * 64)["requests"]:
        drive.perform(req)
    for req in invoke("verify", *check, "--commit-sha256", "f" * 64)["requests"]:
        drive.perform(req)
    invoke("verify", *check, "--commit-sha256", "f" * 64, reject=True)
    wrong = key.read_bytes()
    key.write_bytes(
        b"CONTRAIL-DRIVE-KEY-V1 " + base64.b64encode(os.urandom(32)) + b"\n"
    )
    other_key = [*latest[:-1], root / "bad-key"]
    for _ in range(3):
        for req in invoke("verify", *other_key)["requests"]:
            drive.perform(req)
    invoke("verify", *other_key, reject=True)
    key.write_bytes(wrong)
    assert complete("verify", *latest)["status"] == "verified"
    assert not list((root / "received").iterdir())
    drive.remote[ref["id"]]["trashed"] = True
    for req in invoke("verify", *latest)["requests"]:
        drive.perform(req)
    invoke("verify", *latest, reject=True)

# A different machine needs only the owner, folder and committed version.
with tempfile.TemporaryDirectory() as td:
    root = Path(td).resolve()
    state = root / "plain"
    home = root / "profile"
    member = ".claude/history.jsonl"
    source = home / member
    source.parent.mkdir(parents=True)
    source.write_bytes(CONTENT)
    drive = Service()
    params = ["--connector", "--owner", OWNER, "--folder", ROOT, "--unencrypted"]
    setup_args = ["setup", "--home", home, "--state", state, *params]
    invoke(*setup_args, "--key-file", root / "bad-key", reject=True)
    assert not invoke(*setup_args)["encrypted"]
    for data in (CONTENT, CONTENT + b"second"):
        source.write_bytes(data)
        r = complete("backup", "--state", state)
        assert not r["encrypted"] and r["local_archive_released"]
    assert not (root / "unconfigured-home/.config/contrail/drive-recovery.key").exists()
    shutil.rmtree(home)
    shutil.rmtree(state)
    dest = root / "restored"
    result = complete(
        "restore",
        *params,
        "--commit",
        r["commit"]["id"],
        "--exchange",
        root / "download",
        "--destination",
        dest,
    )
    assert result["generations"] == 2 and (dest / member).read_bytes() == data
