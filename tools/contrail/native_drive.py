"""Back up native histories to private Google Drive and recover them offline."""

import argparse
import contextlib
import datetime
import json
import os
import re
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
import zlib

import native_google
import native_history as history
import native_pack as pack
import native_storage as storage
import native_vault as v
from native_sources import _checked

DEFAULT_STATE = Path.home() / ".contrail" / "drive"
DEFAULT_KEY = Path.home() / ".config" / "contrail" / "drive-recovery.key"


def private_path(path):
    """Guard common sync roots. Users must still choose a local private volume."""
    resolved = storage._location(path)
    for part in resolved.parts:
        name = part.casefold()
        v.require(
            name
            not in {
                "cloudstorage",
                "mobile documents",
                "icloud drive",
                "google drive",
                "my drive",
                "dropbox",
                "onedrive",
            }
            and not name.startswith(("googledrive-", "onedrive - ", "dropbox (")),
            "choose a private location outside sync folders",
        )
    return resolved


class Waiting(Exception):
    pass


class Exchange:
    """A transfer journal shared by the native and connected Drive adapters."""

    def __init__(self, root, owner):
        self.path = storage._store(root, create=True)
        self.owner = owner
        self.requests = []

    def flush(self):
        if self.requests:
            raise Waiting

    def metadata(self, ids, *, fresh=False):
        result = {}
        for item_id in dict.fromkeys(ids):
            prefix = "check-" if fresh else "meta-"
            path = self.path / (prefix + v.checked_id(item_id) + ".json")
            if path.exists() and time.time() - path.lstat().st_mtime > 4 * 3600:
                # Reacquire stale provider observations. Keep write IDs forever.
                v.read(path)
                path.unlink()
            if not path.exists():
                v.clean_interrupted_write(path)
                self.requests.append(dict(op="metadata", id=item_id, write=path))
                continue
            obj = v.read(path)
            v.require(obj["id"] == item_id, "Drive metadata ID mismatch")
            v.validate_private(obj, self.owner)
            result[item_id] = obj
        self.flush()
        return result

    def folder(self, root, name):
        v.require(v.GROUP.fullmatch(name), "invalid folder name")
        path = self.path / ("id-" + name + ".json")
        if not path.exists():
            v.clean_interrupted_write(path)
            self.requests.append(dict(op="folder", parent=root, name=name, write=path))
            self.flush()
        folder = v.checked_id(v.read(path)["id"])
        v.validate_folder(self.metadata([folder])[folder], self.owner, root, name)
        return folder

    def upload(self, directory, folder, items):
        result = []
        for item in items:
            v.check_piece(item)
            path = self.path / ("id-" + item["name"] + ".json")
            if not path.exists():
                v.clean_interrupted_write(path)
                source = directory / item["name"]
                v.read_piece(source, item)
                self.requests.append(
                    dict(op="upload", parent=folder, **item, path=source, write=path)
                )
            else:
                result.append({**item, "id": v.checked_id(v.read(path)["id"])})
        self.flush()
        v.require(
            len({i["id"] for i in result}) == len(result),
            "duplicate upload acknowledgement",
        )
        return result

    def location(self, item):
        return self.path / ("read-" + v.checked_id(item["id"]) + ".bin")

    def download(self, items):
        missing = []
        for obj in items:
            path = self.location(obj)
            if _checked(path):
                v.repair_alias(path)
                info = pack.checked_file(path)
                if info.st_size != obj["bytes"] or (
                    obj.get("sha256") and history.digest_file(path) != obj["sha256"]
                ):
                    ticket = path.with_suffix(".retried")
                    v.require(
                        not _checked(ticket),
                        "repeated Drive download mismatch; inspect transfer",
                    )
                    v.clean_interrupted_write(ticket)
                    v.save(ticket, {"id": obj["id"]})
                    path.unlink()
            if not path.exists():
                v.clean_interrupted_write(path)
                missing.append(
                    dict(
                        op="download",
                        id=obj["id"],
                        name=obj["name"],
                        bytes=obj["bytes"],
                        sha256=obj.get("sha256"),
                        write=path,
                    )
                )
        if missing:
            storage._space(self.path, sum(i["bytes"] for i in missing))
            self.requests.extend(missing)
            self.flush()

    def confirm(self, root, groups, *, fresh=False, download=False):
        ids = [root]
        for folder, _, objects in groups:
            ids.append(folder)
            ids.extend(o["id"] for o in objects)
        v.require(len(set(ids)) == len(ids), "conflicting Drive IDs")
        metadata = self.metadata(ids, fresh=fresh)
        v.validate_folder(metadata[root], self.owner)
        required = []
        for folder, name, objects in groups:
            v.validate_folder(metadata[folder], self.owner, root, name)
            for obj in objects:
                meta = metadata[obj["id"]]
                v.validate_object(meta, self.owner, folder, obj)
                if download or not meta.get("sha256_checksum"):
                    required.append(obj)
        self.download(required)


def run_exchange(exchange, connector, fn):
    client = None if connector else native_google.Google(exchange.owner)
    while True:
        exchange.requests = []
        try:
            return fn()
        except Waiting:
            v.require(exchange.requests, "empty Drive transfer")
            if connector:
                return {
                    "status": "needs_drive",
                    "owner": exchange.owner,
                    "exchange": exchange.path,
                    "requests": exchange.requests,
                }
            client.perform(exchange.requests)


def key_id(key):
    return None if key is None else pack.sha(key)


def setup(args, state):
    owner = v.account(args.owner)
    config = state / "config.json"
    v.require(not config.exists(), "Drive backup is already configured")
    home = args.home
    v.require(
        home.is_absolute()
        and ".." not in home.parts
        and _checked(home)
        and home.is_dir(),
        "invalid source home",
    )
    plain = getattr(args, "unencrypted", False)
    v.require(not (plain and args.key_file), "unencrypted mode cannot use a key file")
    keypath = None if plain else private_path(args.key_file or DEFAULT_KEY)
    v.require(
        plain or (state not in keypath.parents and state != keypath),
        "store the key outside backup state",
    )
    folder = args.folder
    if args.connector:
        v.require(not args.sign_in, "the connector already handles Google sign-in")
        v.require(folder, "provide an existing owner-only Drive folder")
    else:
        client = native_google.Google(owner)
        if args.sign_in:
            client.sign_in()
        client.owner_check()
        if not folder:
            folder = client.create(
                state / "folder-request.json",
                "Contrail unencrypted history"
                if plain
                else "Contrail encrypted history",
            )
        v.validate_folder(client.metadata(v.checked_id(folder)), owner)
        v.require(
            not client.groups(folder),
            "folder already contains Drive history; recover it or choose an empty folder",
        )
    v.checked_id(folder)
    key = (
        None
        if plain
        else (v.load_key(keypath) if keypath.exists() else v.generate_key(keypath))
    )
    settings = dict(
        format=v.PLAIN_FORMAT if key is None else v.FORMAT,
        owner=owner,
        root=folder,
        connector=args.connector,
        home=str(home),
        apps=sorted(set(args.app or pack.APPS)),
        key_file=None if plain else str(keypath),
        key_id=key_id(key),
    )
    v.save(config, settings)
    return {
        "status": "configured",
        "root": folder,
        "folder_url": "https://drive.google.com/drive/folders/" + folder,
        "connector": args.connector,
        "encrypted": not plain,
        "recovery_key_file": settings["key_file"],
        "next": "Anyone with Drive access can read this backup. Run contrail drive backup."
        if plain
        else "Keep a separate offline copy of the key, then run contrail drive backup.",
    }


def configuration(state):
    config = v.read(state / "config.json")
    v.require(
        config["format"] in (v.FORMAT, v.PLAIN_FORMAT)
        and v.account(config["owner"]) == config["owner"]
        and isinstance(config["connector"], bool)
        and v.checked_id(config["root"]),
        "invalid Drive setup",
    )
    if config["format"] == v.PLAIN_FORMAT:
        v.require(
            config["key_file"] is None and config["key_id"] is None,
            "inconsistent plain Drive configuration",
        )
        return config, None
    key = v.load_key(private_path(config["key_file"]))
    v.require(
        key_id(key) == config["key_id"], "recovery key changed; original key required"
    )
    return config, key


def cached(state, config, key):
    versions = storage._store(state / "verified", create=True)
    refs = []
    docs = []
    for p in sorted(versions.iterdir()):
        if p.name == ".DS_Store" or p.name.startswith(".building-"):
            continue
        v.require(v.GROUP.fullmatch(p.name), "invalid local Drive receipt directory")
        storage._store(p)
        receipt = v.read(p / "receipt.json")
        ref = receipt["commit"]
        v.require(
            receipt["status"] == "verified"
            and ref["group"] == p.name
            and v.reference(ref) == len(refs) + 1,
            "local Drive receipt sequence mismatch",
        )
        doc = v.open_commit(
            key,
            ref,
            v.read_piece(p / ref["name"], ref),
            config["owner"],
            config["root"],
        )
        v.require(
            doc["previous"] == (refs[-1] if refs else None),
            "local Drive parent disagreement",
        )
        refs.append(ref)
        docs.append(doc)
    pin = state / "head.json"
    if pin.exists():
        head = v.read(pin)
        # An interruption can leave a newly verified receipt just ahead of HEAD.
        valid = refs and (
            refs[-1] == head
            or (len(refs) > 1 and refs[-2] == head and (state / "pending").is_dir())
        )
        v.require(valid, "local Drive receipts disagree with the trusted head")
    elif refs:
        v.require(
            len(refs) == 1 and (state / "pending").is_dir(),
            "trusted Drive head is missing",
        )
    return refs, docs


def cached_path(state, item):
    match = v.OBJECT.fullmatch(item["name"])
    v.require(match and "-index-" in item["name"], "unexpected cached object")
    return state / "verified" / match[1] / item["name"]


def transfer_size(ref, doc):
    total = sum(o["bytes"] for o in doc["objects"]) + ref["bytes"]
    encrypted = doc["format"] == v.FORMAT
    return {
        "encrypted": encrypted,
        "stored_bytes": total,
        "encrypted_bytes": total if encrypted else 0,
    }


def publish_receipt(state, ref, doc, ex):
    versions = state / "verified"
    group = ref["group"]
    with tempfile.TemporaryDirectory(dir=versions, prefix=".building-") as temp:
        root = Path(temp) / "release"
        root.mkdir(mode=0o700)
        for obj in [ref, *v.pieces(doc, "index")]:
            v.store_private(root / obj["name"], v.read_piece(ex.location(obj), obj))
        v.save(
            root / "receipt.json",
            dict(
                status="verified",
                commit=ref,
                readback_utc=history.utc(),
                **transfer_size(ref, doc),
                verification=doc["verification"],
                native_histories_deleted=False,
            ),
        )
        v.require(not _checked(versions / group), "receipt already exists")
        os.rename(root, versions / group)
        v.sync_dir(versions)


def finish(state, ref, doc):
    # The only removable tree is our own serialized, matching, verified job.
    pending = storage._store(state / "pending")
    job = v.read(pending / "job.json")
    v.require(
        job["group"] == ref["group"]
        and v.read(state / "verified" / ref["group"] / "receipt.json")["commit"] == ref,
        "committed receipt and active job disagree",
    )
    expected = {"job.json", "exchange", "payload", ref["name"]}
    v.require(
        all(i.name in expected for i in pending.iterdir()),
        "foreign files in pending backup; move them before local release",
    )
    allowed = {"prepared.json", *(i["name"] for i in doc["objects"])}
    v.require(
        all(i.name in allowed for i in storage._store(pending / "payload").iterdir()),
        "unexpected pending payload; local release stopped",
    )
    for item in storage._store(pending / "exchange").iterdir():
        v.require(
            re.fullmatch(
                r"(?:(?:meta|check)-[A-Za-z0-9_-]+\.json|read-[A-Za-z0-9_-]+\.(?:bin|retried)|id-[cp]1-[0-9]{8}-[a-f0-9]{32}(?:-(?:commit|(?:index|blocks)-[0-9]{5})\.bin)?\.(?:json|reserved))",
                item.name,
            ),
            "unknown transfer evidence; local release stopped",
        )
    with v.stage_area(state, "pin") as work:
        tmp = Path(work) / "pin"
        v.save(tmp, ref)
        os.replace(tmp, state / "head.json")
        v.sync_dir(state)
    released = state / (".released-" + ref["group"])
    v.require(not _checked(released), "stale release scratch needs review")
    os.rename(pending, released)
    v.sync_dir(state)
    v.remove_stage(released)
    return dict(
        status="verified",
        commit=ref,
        verification=doc["verification"],
        summary=doc["summary"],
        **transfer_size(ref, doc),
        local_archive_released=True,
    )


def backup(args, state, config, key):
    root = config["root"]
    refs, docs = cached(state, config, key)
    if refs:
        stale = state / (".released-" + refs[-1]["group"])
        if _checked(stale):
            v.require(
                v.read(state / "head.json") == refs[-1], "unconfirmed release scratch"
            )
            v.remove_stage(stale)
    days = pack.number(args.if_due_days, 0, 36500)
    if days and refs and not _checked(state / "pending"):
        verified = docs[-1]["verification"]["verified_utc"]
        then = datetime.datetime.fromisoformat(verified).timestamp()
        elapsed = time.time() - then
        v.require(elapsed >= 0, "system time predates the last verified backup")
        if elapsed < days * 86400:
            return {
                "status": "not_due",
                "last_verified_utc": verified,
                "commit": refs[-1],
                "network_checked": False,
            }
    pending = storage._store(state / "pending", create=True)
    job_file = pending / "job.json"
    if not job_file.exists():
        v.clean_interrupted_write(job_file)
        v.require(not list(pending.iterdir()), "unexpected pending Drive files")
        seq = pack.number(len(refs) + 1, 1, v.MAX_GENERATIONS)
        v.save(
            job_file,
            dict(
                group=("p1-" if key is None else "c1-")
                + f"{seq:08}-{secrets.token_hex(16)}",
                previous=refs[-1] if refs else None,
                owner=config["owner"],
                root=root,
                key_id=key_id(key),
            ),
        )
    job = v.read(job_file)
    group = job["group"]
    v.require(
        v.GROUP.fullmatch(group)
        and group.startswith("p1-" if key is None else "c1-")
        and job["owner"] == config["owner"]
        and job["root"] == root
        and job["key_id"] == key_id(key),
        "wrong Drive job or key",
    )
    # A crash can occur between publishing the payload or commit and
    # removing its staging journal. Keep unrelated siblings untouched.
    for stage in ("preparing", "capture", "readback"):
        v.clean_stage(pending, stage)
    resuming_release = bool(refs and refs[-1]["group"] == group)
    v.require(
        resuming_release
        or (
            job["previous"] == (refs[-1] if refs else None)
            and int(group[3:11]) == len(refs) + 1
        ),
        "Drive job base changed",
    )
    ex = Exchange(pending / "exchange", config["owner"])
    parents = [
        (ref["folder"], ref["group"], [ref, *d["objects"]])
        for ref, d in zip(refs, docs)
    ]
    limit = pack.number(args.max_expanded_mib, 1) * pack.MIB
    home = Path(config["home"])

    def local(i):
        return cached_path(state, i)

    def step():
        if resuming_release:
            ex.confirm(root, parents, fresh=True)
            return finish(state, refs[-1], docs[-1])
        ex.confirm(root, parents)
        payload = pending / "payload"
        if not payload.exists():
            v.require(
                home.is_absolute()
                and ".." not in home.parts
                and _checked(home)
                and home.is_dir(),
                "source home unavailable",
            )
            scratch = (
                pack.number(args.scratch_mib, 1) * pack.MIB
                if args.scratch_mib is not None
                else None
            )
            output = (
                pack.number(args.output_mib, 1) * pack.MIB
                if args.output_mib is not None
                else None
            )
            with v.stage_area(pending, "preparing") as tmp:
                staging = Path(tmp) / "payload"
                staging.mkdir(mode=0o700)
                prepared = v.capture(
                    home,
                    pending,
                    key,
                    docs,
                    local,
                    config["apps"],
                    scratch,
                    output,
                    limit,
                    group,
                    staging,
                )
                v.save(staging / "prepared.json", prepared)
                os.rename(staging, payload)
                v.sync_dir(pending)
        storage._store(payload)
        prepared = v.read(payload / "prepared.json")
        folder = ex.folder(root, group)
        objects = ex.upload(payload, folder, prepared["objects"])
        ex.confirm(root, [(folder, group, objects)], download=True)
        descriptor = dict(
            format=v.PLAIN_FORMAT if key is None else v.FORMAT,
            owner=config["owner"],
            root=root,
            folder=folder,
            group=group,
            previous=job["previous"],
            snapshot=prepared["snapshot"],
            objects=objects,
            summary=prepared["summary"],
        )
        name = group + "-commit.bin"
        commit = pending / name
        if not commit.exists():
            v.clean_interrupted_write(commit)
            with v.stage_area(pending, "readback") as tmp:
                store = Path(tmp)
                storage._space(
                    store,
                    sum(i["bytes"] for i in objects)
                    + sum(i["bytes"] for doc in docs for i in v.pieces(doc, "index")),
                )

                def source(i):
                    return (
                        ex.location(i)
                        if i["name"].startswith(group + "-")
                        else local(i)
                    )

                catalog = v.indexes(key, [*docs, descriptor], source, store)
                files = storage._selection(catalog, None, limit)
                directory = store / descriptor["snapshot"]
                v.materialize(
                    key,
                    v.pieces(descriptor, "blocks"),
                    ex.location,
                    directory / "blocks",
                )
                if docs:
                    checked = v.verify_delta(catalog)
                    v.require(
                        checked == prepared["summary"]["new_blocks_verified"],
                        "changed block count mismatch",
                    )
                    proof = dict(
                        mode="incremental",
                        new_blocks_verified=checked,
                        verified_parents=len(docs),
                    )
                else:
                    storage._space(
                        store,
                        max(
                            (i["bytes"] for i in files.values() if i["sqlite"]),
                            default=0,
                        ),
                    )
                    storage._packs(catalog, files)
                    proof = dict(
                        mode="full",
                        **storage._reconstruct(catalog, files, store, False),
                    )
                proof.update(
                    verified_utc=history.utc(),
                    downloaded_objects=len(objects),
                    bytes_read_back=sum(i["bytes"] for i in objects),
                    native_import_performed=False,
                )
            encoded = v.serialize({**descriptor, "verification": proof})
            v.require(len(encoded) <= v.CONTROL, "oversized Drive commit")
            v.store_private(commit, v.crypt(key, name, encoded))
        item = v.descriptor(name, v.read_bytes(commit, v.CONTROL + v.OVERHEAD))
        uploaded = ex.upload(pending, folder, [item])[0]
        ref = dict(**uploaded, group=group, folder=folder)
        # Recheck every dependency after the potentially long upload. Prior
        # objects with trusted provider hashes need no second payload read.
        ex.confirm(root, [*parents, (folder, group, [*objects, ref])], fresh=True)
        ex.download([ref])
        doc = v.open_commit(
            key, ref, v.read_piece(ex.location(ref), ref), config["owner"], root
        )
        v.require(
            all(doc[k] == value for k, value in descriptor.items()),
            "final readback differs from committed objects",
        )
        publish_receipt(state, ref, doc, ex)
        return finish(state, ref, doc)

    return run_exchange(ex, config["connector"], step)


def remote_chain(ex, root, key, commit_id, expected):
    chain = []
    seen = set()
    ref = None
    while commit_id:
        v.require(
            commit_id not in seen and len(seen) < v.MAX_GENERATIONS,
            "cyclic or excessive Drive chain",
        )
        seen.add(commit_id)
        meta = ex.metadata([root, commit_id])
        v.validate_folder(meta[root], ex.owner)
        item = meta[commit_id]
        if ref is None:
            name = item["title"]
            v.require(
                isinstance(name, str)
                and v.OBJECT.fullmatch(name)
                and name.endswith("-commit.bin")
                and len(item["parent_ids"]) == 1,
                "expected a Drive commit ID",
            )
            group = name[:-11]
            folder = v.checked_id(item["parent_ids"][0])
            length = pack.number(int(item["size"]), v.OVERHEAD, v.CONTROL + v.OVERHEAD)
            checksum = expected or item.get("sha256_checksum")
            if not checksum:
                # With a trusted ID and no provider digest, derive a candidate
                # hash from the fetched bytes. Validate the selected format below.
                v.validate_folder(ex.metadata([folder])[folder], ex.owner, root, group)
                v.require(item["mime_type"] == v.BINARY, "invalid commit type")
                req = {"id": commit_id, "name": name, "bytes": length}
                ex.download([req])
                checksum = pack.sha(v.read_bytes(ex.location(req), length))
            ref = dict(
                name=name,
                group=group,
                folder=folder,
                id=commit_id,
                bytes=length,
                sha256=pack.digest(checksum),
            )
        v.reference(ref)
        ex.confirm(root, [(ref["folder"], ref["group"], [ref])], download=True)
        doc = v.open_commit(
            key, ref, v.read_piece(ex.location(ref), ref), ex.owner, root
        )
        chain.append(doc)
        ref = doc["previous"]
        commit_id = ref["id"] if ref else None
    return list(reversed(chain))


def recover(args):
    plain = getattr(args, "unencrypted", False)
    v.require(not (plain and args.key_file), "unencrypted mode cannot use a key file")
    visible = None
    if args.commit or args.latest:
        owner = v.account(args.owner)
        root = v.checked_id(args.folder)
        pin = pack.digest(args.commit_sha256) if args.commit_sha256 else None
        key = None if plain else v.load_key(private_path(args.key_file or DEFAULT_KEY))
        connector = args.connector
        if args.latest:
            v.require(
                not connector, "connected Drive recovery needs an exact commit ID"
            )
            commit, visible = native_google.Google(owner).latest(root)
        else:
            commit = v.checked_id(args.commit)
    else:
        v.require(
            not any(
                [
                    plain,
                    args.owner,
                    args.folder,
                    args.key_file,
                    args.commit_sha256,
                    args.connector,
                ]
            ),
            "explicit recovery requires --commit or --latest, owner and root folder",
        )
        state = storage._store(private_path(args.state))
        config, key = configuration(state)
        owner, root, connector = config["owner"], config["root"], config["connector"]
        head = v.read(state / "head.json")
        v.reference(head)
        commit, pin = head["id"], head["sha256"]
    limit = pack.number(args.max_expanded_mib, 1) * pack.MIB
    dest = None
    if args.command == "restore":
        dest = private_path(args.destination)
        v.require(not _checked(dest), "recovery requires a fresh destination")
        v.require(
            not any(
                p == dest or p in dest.parents
                for p in (
                    storage._location(args.state),
                    storage._location(args.key_file or DEFAULT_KEY),
                )
            ),
            "recover outside backup state and key files",
        )
    with contextlib.ExitStack() as stack:
        if connector:
            v.require(
                args.exchange,
                "connector recovery requires a private --exchange directory",
            )
            location = storage._store(private_path(args.exchange), create=True)
            v.require(
                not dest or (location != dest and location not in dest.parents),
                "recover outside the transfer directory",
            )
        else:
            v.require(not args.exchange, "--exchange applies only to the connector")
            location = Path(
                stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="contrail-download-")
                )
            ).resolve()
        stack.enter_context(storage._locked_store(location))
        if connector:
            job = location / "active.json"
            identity = pack.sha(
                v.serialize(
                    [
                        owner,
                        root,
                        commit,
                        pin,
                        key_id(key),
                        args.command,
                        str(dest),
                        getattr(args, "member", None),
                        getattr(args, "contains", None),
                    ]
                )
            )
            if not _checked(job):
                v.clean_interrupted_write(job)
                v.require(
                    not list(location.iterdir()),
                    "choose an empty connector recovery exchange",
                )
                v.save(job, dict(identity=identity, job=secrets.token_hex(16)))
            task = v.read(job)
            v.require(
                task["identity"] == identity
                and re.fullmatch("[0-9a-f]{32}", task["job"]),
                "another recovery owns this exchange; use a new directory",
            )
            location = location / ("work-" + task["job"])
        ex = Exchange(location, owner)

        def step():
            chain = remote_chain(ex, root, key, commit, pin)
            if visible is not None:
                v.require(
                    visible
                    == {
                        i: (doc["group"], doc["folder"])
                        for i, doc in enumerate(chain, 1)
                    },
                    "authenticated Drive chain does not match folder listing",
                )
            index_groups = [
                (d["folder"], d["group"], v.pieces(d, "index")) for d in chain
            ]
            ex.confirm(root, index_groups, download=True)
            with v.stage_area(location, "decode") as temp:
                store = Path(temp)
                storage._space(
                    store,
                    sum(i["bytes"] for _, _, items in index_groups for i in items),
                )
                catalog = v.indexes(key, chain, ex.location, store)
                if args.command == "catalog":
                    names = sorted(n for n in catalog.files if args.contains in n)
                    start = pack.number(args.offset)
                    return {
                        "status": "catalog",
                        "commit_id": commit,
                        "snapshot": catalog.latest,
                        "matched": len(names),
                        "members": [
                            {
                                "name": k,
                                "bytes": catalog.files[k]["bytes"],
                                "sha256": catalog.files[k]["sha256"],
                            }
                            for k in names[
                                start : start + pack.number(args.limit, 1, 10000)
                            ]
                        ],
                    }
                files = storage._selection(catalog, args.member, limit)
                if pack.zstd is None and any(
                    catalog.blocks[k].codec.startswith("zstd")
                    for item in files.values()
                    for k in item["blocks"]
                ):
                    raise ValueError(
                        "this snapshot requires Python 3.14 or newer with compression.zstd"
                    )
                wanted = v.selected_parts(catalog, files)
                groups = []
                for doc in chain:
                    seq = doc["snapshot"]
                    if seq in wanted:
                        items = [
                            item
                            for j, item in enumerate(v.pieces(doc, "blocks"))
                            if args.member is None or j in wanted[seq]
                        ]
                        groups.append((doc["folder"], doc["group"], items))
                ex.confirm(root, groups, download=True)
                storage._space(
                    store, sum(i["bytes"] for _, _, items in groups for i in items)
                )
                for doc in chain:
                    seq = doc["snapshot"]
                    if seq in wanted or (args.member is None and seq == catalog.latest):
                        target = store / seq / "blocks"
                        v.materialize(
                            key,
                            v.pieces(doc, "blocks"),
                            ex.location,
                            target,
                            selected=wanted.get(seq)
                            if args.member is not None
                            else None,
                        )
                if args.member is None:
                    storage._packs(catalog, files)
                result = storage.recover(
                    store, catalog.latest, args.member, dest, limit
                )
                return {
                    **result,
                    "commit_id": commit,
                    "generations": len(chain),
                    "downloaded_payload_objects": sum(len(g[-1]) for g in groups),
                    "source": "drive",
                }

        result = run_exchange(ex, connector, step)
        if connector and result["status"] != "needs_drive":
            v.remove_stage(location)
            job.unlink()
        return result


def main():
    parser = argparse.ArgumentParser(prog="contrail drive", description=__doc__)
    cmds = parser.add_subparsers(dest="command", required=True)
    for cmd, label in [
        ("setup", "Configure encrypted (default) or unencrypted Google Drive backups"),
        ("status", "Check the key and local receipts without network access"),
        (
            "backup",
            "Capture, package, upload, authenticate and verify a backup or resume a pending one",
        ),
        (
            "catalog",
            "Search a remote snapshot by downloading only its metadata",
        ),
        ("verify", "Authenticate, decode and check a snapshot directly from Drive"),
        ("restore", "Recover from Drive into a new offline directory"),
    ]:
        p = cmds.add_parser(cmd, help=label, description=label)
        p.add_argument(
            "--state",
            type=Path,
            default=DEFAULT_STATE,
            help="dedicated private state directory",
        )
        if cmd not in ("setup", "status"):
            p.add_argument(
                "--max-expanded-mib",
                type=int,
                default=98304,
                help="positive decoded data budget (default 98304)",
            )
        if cmd not in ("status", "backup"):
            p.add_argument(
                "--unencrypted",
                action="store_true",
                help="Plain backup or explicit recovery without a key. Anyone with file access can read the data.",
            )
            p.add_argument("--owner", required=cmd == "setup", help="exact owner email")
            p.add_argument("--folder", help="private parent Drive folder ID")
            p.add_argument(
                "--key-file",
                type=Path,
                help="private recovery key file outside the state directory",
            )
            p.add_argument(
                "--connector",
                action="store_true",
                help="use connected Drive transfer requests instead of gcloud",
            )
        if cmd == "setup":
            p.add_argument(
                "--sign-in",
                action="store_true",
                help="open Google sign-in through gcloud without changing the active account",
            )
            p.add_argument("--home", type=Path, default=Path.home())
            p.add_argument(
                "--app",
                action="append",
                choices=pack.APPS,
                help="optional, repeat to narrow the backup scope",
            )
        if cmd == "backup":
            p.add_argument(
                "--if-due-days",
                type=int,
                default=0,
                help="skip until this many days after the last verified backup; always resume pending uploads",
            )
            p.add_argument("--scratch-mib", type=int)
            p.add_argument("--output-mib", type=int)
        if cmd in ("restore", "verify", "catalog"):
            target = p.add_mutually_exclusive_group()
            target.add_argument(
                "--commit", help="trusted Drive commit file ID for independent recovery"
            )
            target.add_argument(
                "--latest",
                action="store_true",
                help="find the newest visible generation in --folder for --owner using gcloud",
            )
            p.add_argument(
                "--commit-sha256",
                help="optional pinned ciphertext SHA-256 for an explicit commit",
            )
            p.add_argument(
                "--exchange",
                type=Path,
                help="fresh private transfer directory for connected Drive recovery",
            )
            if cmd == "catalog":
                p.add_argument("--contains", default="")
                p.add_argument("--offset", type=int, default=0)
                p.add_argument("--limit", type=int, default=50)
            else:
                p.add_argument(
                    "--member",
                    action="append",
                    help="exact private path from catalog; repeatable",
                )
        if cmd == "restore":
            p.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "status" and not _checked(private_path(args.state)):
        print(
            json.dumps(
                {
                    "status": "not_configured",
                    "network_checked": False,
                    "next": "For a new backup, run contrail drive setup --owner EMAIL --sign-in. "
                    "For recovery, run contrail drive restore --help.",
                },
                indent=2,
            )
        )
        return
    if args.command in ("setup", "status", "backup"):
        state = storage._store(private_path(args.state), create=args.command == "setup")
        with storage._locked_store(state):
            if args.command == "setup":
                result = setup(args, state)
            else:
                config, key = configuration(state)
                if args.command == "backup":
                    result = backup(args, state, config, key)
                else:
                    refs, docs = cached(state, config, key)
                    result = {
                        "status": "ok",
                        "encrypted": key is not None,
                        "recovery_key_present": key is not None,
                        "connector": config["connector"],
                        "owner": config["owner"],
                        "folder": config["root"],
                        "folder_url": "https://drive.google.com/drive/folders/"
                        + config["root"],
                        "apps": config["apps"],
                        "pending": (state / "pending").exists(),
                        "verified_snapshots": len(refs),
                        "latest_commit": refs[-1] if refs else None,
                        "last_verified_utc": docs[-1]["verification"]["verified_utc"]
                        if docs
                        else None,
                        "last_verification": docs[-1]["verification"]["mode"]
                        if docs
                        else None,
                        "recovery_key_file": config["key_file"],
                        "off_device_key_backup": "unverified"
                        if key is not None
                        else None,
                        "next": "Run contrail drive backup"
                        if not refs or (state / "pending").exists()
                        else "Use contrail drive restore with a new destination."
                        if key is None
                        else "Store the key off-device. Use contrail drive restore with a new destination.",
                        "network_checked": False,
                    }
    else:
        result = recover(args)
    print(json.dumps(result, default=str, sort_keys=True, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        TypeError,
        ValueError,
        KeyError,
        IndexError,
        EOFError,
        RecursionError,
        sqlite3.Error,
        zlib.error,
        subprocess.SubprocessError,
    ) as exc:
        msg = (
            storage._failure(exc)
            if isinstance(exc, (ValueError, OSError, sqlite3.Error))
            else "invalid Drive response or archive"
        )
        print(json.dumps({"status": "failed", "error": msg}), file=sys.stderr)
        sys.exit(1)
