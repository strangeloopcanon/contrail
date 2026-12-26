"""Bounded transport for immutable Contrail storage generations.

Encrypted generations use authenticated encryption. Plain generations use
checksums for damage detection only. Both retain the same piece boundaries.
"""

import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile

import native_pack as pack
import native_storage as storage
import native_history as history
from native_sources import _checked

FORMAT = "contrail-drive-v1"
PLAIN_FORMAT = "contrail-drive-plain-v1"
PLAIN_HEADER = b"CTPLAIN1"
MIB = pack.MIB
PART = 96 * MIB
OVERHEAD = 40
MAX_PARTS = 10000
MAX_GENERATIONS = 4096
CONTROL = 8 * MIB
FOLDER = "application/vnd.google-apps.folder"
BINARY = "application/octet-stream"
OBJECT = re.compile(
    r"([cp]1-\d{8}-[a-f0-9]{32})-(?:commit|(?:index|blocks)-[0-9]{5})\.bin"
)
GROUP = re.compile(r"[cp]1-([0-9]{8})-[0-9a-f]{32}")
ID = re.compile(r"[a-zA-Z0-9_-]{1,180}")
EMAIL = re.compile(r"[A-Za-z0-9_.+%-]+@[A-Za-z0-9.-]+")
KEY_TAG = b"CONTRAIL-DRIVE-KEY-V1 "
CIPHER_EXE = getattr(sys, "_contrail_exe", None)


def require(test, reason):
    if not test:
        raise ValueError(reason)


def checked_id(value):
    require(
        isinstance(value, str)
        and ID.fullmatch(value)
        and value not in (".", "..", "root"),
        "invalid Drive ID",
    )
    return value


def account(value):
    require(
        isinstance(value, str) and EMAIL.fullmatch(value) and not value.startswith("-"),
        "expected a Google account email",
    )
    return value.lower()


def serialize(data):
    return json.dumps(
        data, sort_keys=True, allow_nan=False, separators=(",", ":")
    ).encode()


def parse(data):
    require(len(data) <= CONTROL, "oversized control file")
    return json.loads(data, object_pairs_hook=pack._distinct)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _writer_prefix(path):
    return ".creating-" + pack.sha(os.fsencode(path.name))[:20] + "-"


def clean_interrupted_write(path):
    """Called under the job lock before creating a missing journal."""
    prefix = _writer_prefix(path)
    for tmp in path.parent.glob(prefix + "*"):
        if re.fullmatch(re.escape(prefix) + r"[a-z0-9_]{8}", tmp.name):
            info = _checked(tmp)
            if (
                info
                and stat.S_ISREG(info.st_mode)
                and info.st_uid == os.geteuid()
                and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600
            ):
                tmp.unlink()


def store_private(path, data):
    """Publish only a complete private file, without replacing another writer."""
    _checked(path)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=_writer_prefix(path)
    ) as out:
        os.fchmod(out.fileno(), 0o600)
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
        os.link(out.name, path)
    sync_dir(path.parent)


def save(path, record):
    data = serialize(record)
    require(len(data) <= CONTROL, "oversized control file")
    store_private(path, data)


def repair_alias(path):
    info = _checked(path)
    if (
        info
        and stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and info.st_nlink == 2
    ):
        # A crash between link() and temporary-file cleanup can leave a second
        # name. Repair only our private temporary alias of this exact inode.
        for tmp in path.parent.glob(_writer_prefix(path) + "*"):
            if re.fullmatch(
                re.escape(_writer_prefix(path)) + r"[a-z0-9_]{8}", tmp.name
            ) and os.path.samestat(info, tmp.lstat()):
                tmp.unlink()
                info = _checked(path)
                break
    return info


def read_bytes(path, limit):
    info = repair_alias(path)
    require(
        info
        and stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.geteuid()
        and info.st_size <= limit,
        "missing, linked or oversized private file",
    )
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        require(os.path.samestat(info, os.fstat(fd)), "private file changed")
        data = f.read(limit + 1)
        require(len(data) == info.st_size, "private file changed size")
        return data


def read(path):
    return parse(read_bytes(path, CONTROL))


def load_key(path):
    parent = _checked(path.parent)
    key_info = _checked(path)
    require(
        parent
        and key_info
        and not stat.S_IMODE(key_info.st_mode) & 0o077
        and not stat.S_IMODE(parent.st_mode) & 0o022,
        "recovery key missing or permissions unsafe",
    )
    raw = read_bytes(path, 256)
    require(raw.startswith(KEY_TAG), "invalid recovery key file")
    try:
        key = base64.b64decode(raw[len(KEY_TAG) :].strip(), validate=True)
    except ValueError:
        raise ValueError("invalid recovery key file") from None
    require(len(key) == 32, "invalid recovery key length")
    return key


def generate_key(path):
    storage._location(path)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    require(
        not path.parent.stat().st_mode & 0o022
        and path.parent.stat().st_uid == os.geteuid(),
        "unsafe key directory",
    )
    store_private(path, KEY_TAG + base64.b64encode(secrets.token_bytes(32)) + b"\n")
    return load_key(path)


def remove_stage(path):
    storage._store(path)
    require(shutil.rmtree.avoids_symlink_attacks, "safe private cleanup unavailable")
    shutil.rmtree(path)


def clean_stage(parent, label):
    """Recover only the specific stage named by a private journal."""
    marker = parent / (".work-" + label + ".json")
    clean_interrupted_write(marker)
    if marker.exists():
        old = read(marker)["name"]
        require(
            re.fullmatch(r"\.work-" + re.escape(label) + r"-[a-f0-9]{32}", old),
            "unknown staging directory",
        )
        if _checked(parent / old):
            remove_stage(parent / old)
        marker.unlink()
    return marker


@contextlib.contextmanager
def stage_area(parent, label):
    """Give each disposable stage a durable random name to survive interruption."""
    marker = clean_stage(parent, label)
    name = ".work-" + label + "-" + secrets.token_hex(16)
    save(marker, {"name": name})
    path = parent / name
    path.mkdir(mode=0o700)
    try:
        yield path
    finally:
        remove_stage(path)
        marker.unlink()


def crypt(key, name, data, *, decrypt=False):
    if key is None:
        require(
            OBJECT.fullmatch(name) and name.startswith("p1-"),
            "expected unencrypted Drive object",
        )
        body = data[OVERHEAD:] if decrypt else data
        require(len(body) <= PART, "plain object exceeds bound")
        checksum = hashlib.sha256(PLAIN_HEADER + name.encode("ascii"))
        checksum.update(body)
        header = PLAIN_HEADER + checksum.digest()
        if decrypt:
            require(data[:OVERHEAD] == header, "plain Drive checksum mismatch")
            return body
        return header + body
    require(name.startswith("c1-"), "expected encrypted Drive object")
    require(
        CIPHER_EXE and OBJECT.fullmatch(name) and len(key) == 32,
        "use the installed Contrail binary and a valid object name",
    )
    size = len(data) - OVERHEAD if decrypt else len(data)
    require(0 <= size <= PART, "encrypted object exceeds bound")
    # Neither command-line arguments nor the environment contain the key.
    proc = subprocess.run(
        [CIPHER_EXE, "__drive_cipher", "open" if decrypt else "seal", name],
        input=key + data,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=300,
        check=False,
    )
    require(
        proc.returncode == 0
        and len(proc.stdout) == (size if decrypt else size + OVERHEAD),
        "Drive authentication or encryption failed",
    )
    return proc.stdout


def descriptor(name, wire):
    require(OBJECT.fullmatch(name), "invalid ciphertext name")
    return {"name": name, "bytes": len(wire), "sha256": pack.sha(wire)}


def check_piece(item):
    require(OBJECT.fullmatch(item["name"]), "invalid Drive object name")
    pack.number(item["bytes"], OVERHEAD, PART + OVERHEAD)
    pack.digest(item["sha256"])


def read_piece(path, item):
    check_piece(item)
    wire = read_bytes(path, item["bytes"])
    require(
        len(wire) == item["bytes"] and pack.sha(wire) == item["sha256"],
        "ciphertext byte mismatch",
    )
    return wire


def seal_store(key, directory, output, group):
    require(GROUP.fullmatch(group), "invalid generation name")
    objects = []
    for kind, file in [("index", "index.zlib"), ("blocks", "blocks")]:
        path = directory / file
        size = pack.checked_file(path).st_size
        require(
            size <= (pack.MAX_INDEX if kind == "index" else PART * MAX_PARTS),
            "generation too large",
        )
        with path.open("rb") as stream:
            for i in range((size + PART - 1) // PART):
                name = f"{group}-{kind}-{i:05}.bin"
                data = stream.read(PART)
                require(
                    len(data) == min(PART, size - i * PART),
                    "pack changed during packaging",
                )
                wire = crypt(key, name, data)
                record = descriptor(name, wire)
                store_private(output / name, wire)
                # No durable plaintext pack is needed once each local copy
                # has survived an independent open from disk.
                require(
                    crypt(key, name, read_piece(output / name, record), decrypt=True)
                    == data,
                    "local piece round trip failed",
                )
                objects.append(record)
            require(not stream.read(1), "archive grew during packaging")
    return objects


def validate_folder(meta, owner, parent=None, name=None):
    validate_private(meta, owner)
    require(meta["mime_type"] == FOLDER, "Drive path is not a folder")
    if parent is not None:
        require(
            meta["parent_ids"] == [parent] and meta["title"] == name,
            "unexpected Drive folder or parent",
        )


def validate_private(meta, owner):
    checked_id(meta["id"])
    require(
        meta.get("shared") is False
        and not meta.get("drive_id")
        and (
            meta.get("trashed") is False
            or (
                meta.get("trashed") is None
                and meta.get("active_parent_id")
                and meta.get("parent_ids") == [meta["active_parent_id"]]
            )
        )
        and meta.get("current_user_can_share") is True
        and not meta.get("shortcut_target_id"),
        "Drive item is shared, trashed or unverifiable",
    )
    perms = meta["permissions"]
    require(
        isinstance(perms, list)
        and len(perms) == 1
        and perms[0].get("type") == "user"
        and perms[0].get("role") == "owner"
        and perms[0].get("emailAddress") == owner,
        "expected the configured owner as the only Drive permission",
    )


def validate_object(meta, owner, parent, obj):
    check_piece(obj)
    validate_private(meta, owner)
    require(
        meta["id"] == obj["id"]
        and meta["title"] == obj["name"]
        and meta["parent_ids"] == [parent]
        and str(meta["size"]) == str(obj["bytes"])
        and meta["mime_type"] == BINARY,
        "unexpected Drive object metadata",
    )
    if meta.get("sha256_checksum"):
        require(
            meta["sha256_checksum"] == obj["sha256"], "Drive provider checksum mismatch"
        )


def reference(ref):
    check_piece(ref)
    checked_id(ref["id"])
    checked_id(ref["folder"])
    match = GROUP.fullmatch(ref["group"])
    require(
        match
        and ref["name"] == ref["group"] + "-commit.bin"
        and ref["bytes"] <= CONTROL + OVERHEAD,
        "invalid Drive commit reference",
    )
    return pack.number(int(match[1]), 1, MAX_GENERATIONS)


def pieces(data, kind):
    return [
        i
        for i in data["objects"]
        if i["name"].startswith(data["group"] + "-" + kind + "-")
    ]


def open_commit(key, ref, wire, owner, root):
    n = reference(ref)
    require(
        descriptor(ref["name"], wire)
        == {k: ref[k] for k in ("name", "sha256", "bytes")},
        "wrong Drive commit bytes",
    )
    doc = parse(crypt(key, ref["name"], wire, decrypt=True))
    require(
        doc["format"] == (PLAIN_FORMAT if key is None else FORMAT)
        and doc["owner"] == owner
        and doc["root"] == root
        and doc["group"] == ref["group"]
        and doc["folder"] == ref["folder"]
        and pack.ID.fullmatch(doc["snapshot"])
        and int(doc["snapshot"][:8]) == n,
        "Drive commit scope mismatch",
    )
    prev = doc["previous"]
    require(
        (prev is None and n == 1) or (n > 1 and prev and reference(prev) == n - 1),
        "missing or out-of-order Drive parent",
    )
    objects = doc["objects"]
    require(
        isinstance(objects, list)
        and 1 <= len(objects) <= MAX_PARTS + 1 + (pack.MAX_INDEX - 1) // PART,
        "invalid number of pieces",
    )
    ids = {ref["id"], root, ref["folder"]}
    for item in objects:
        check_piece(item)
        require(checked_id(item["id"]) not in ids, "duplicate Drive ID")
        ids.add(item["id"])
    ix, blocks = pieces(doc, "index"), pieces(doc, "blocks")
    require(ix and ix + blocks == objects, "missing or reordered Drive objects")
    for kind, items, maximum in (
        ("index", ix, pack.MAX_INDEX),
        ("blocks", blocks, PART * MAX_PARTS),
    ):
        require(
            sum(i["bytes"] - OVERHEAD for i in items) <= maximum,
            "oversized Drive stream",
        )
        for j, i in enumerate(items):
            require(
                i["name"] == f"{doc['group']}-{kind}-{j:05}.bin"
                and i["bytes"] > OVERHEAD
                and (j == len(items) - 1 or i["bytes"] == PART + OVERHEAD),
                "malformed Drive stream",
            )
    return doc


def materialize(key, items, source, destination, *, selected=None):
    """For a member restore, fill only the ranges touched by its recipes."""
    size = sum(i["bytes"] - OVERHEAD for i in items)
    with destination.open("xb") as out:
        os.fchmod(out.fileno(), 0o600)
        for j, item in enumerate(items):
            if selected is not None and j not in selected:
                continue
            cipher = read_piece(source(item), item)
            out.seek(j * PART)
            out.write(crypt(key, item["name"], cipher, decrypt=True))
        out.truncate(size)


def indexes(key, chain, source, store):
    catalog = pack.Catalog()
    for doc in chain:
        directory = store / doc["snapshot"]
        directory.mkdir(mode=0o700)
        materialize(key, pieces(doc, "index"), source, directory / "index.zlib")
        catalog.apply(directory, doc["snapshot"])
        expected = catalog.packs[directory][0]
        require(
            sum(i["bytes"] - OVERHEAD for i in pieces(doc, "blocks")) == expected,
            "wrong Drive pack size",
        )
    return catalog


def selected_parts(catalog, files):
    result = {}
    for item in files.values():
        for k in item["blocks"]:
            block = catalog.blocks[k]
            for part in (
                [block, catalog.blocks[block.basis]] if block.basis else [block]
            ):
                wanted = result.setdefault(part.directory.name, set())
                wanted.update(
                    range(
                        part.offset // PART, (part.offset + part.stored - 1) // PART + 1
                    )
                )
    return result


def verify_delta(catalog):
    """Validate a new cloud pack without silently trusting unverified ancestors."""
    folder = next(reversed(catalog.packs))
    size, sha = catalog.packs[folder]
    require(
        pack.checked_file(folder / "blocks").st_size == size
        and history.digest_file(folder / "blocks") == sha,
        "readback pack hash mismatch",
    )
    count = 0
    with contextlib.closing(pack.Reader(catalog)) as reader:
        for key, info in catalog.blocks.items():
            if info.directory == folder:
                require(info.basis is None, "unexpected released dictionary reference")
                reader.read(key)
                count += 1
    return count


def capture(
    home, stage, key, previous, source, scope, scratch, output, limit, group, spool
):
    with stage_area(stage, "capture") as store:
        storage._space(
            store, sum(i["bytes"] for doc in previous for i in pieces(doc, "index"))
        )
        catalog = indexes(key, previous, source, store)
        if not previous:
            result = storage.archive(home, store, scope, scratch, output, limit)
            directory = store / result["snapshot"]
        else:
            identity = pack.sha(os.fsencode(home))
            require(catalog.identity == (identity, scope), "history scope changed")
            directory = store / "new"
            directory.mkdir(mode=0o700)
            snapshot, result = storage._build(
                home,
                directory,
                catalog,
                scope,
                identity,
                scratch,
                output,
                limit,
                "zstd" if pack.zstd else "zlib",
                released=True,
            )
            catalog.apply(directory, snapshot)
            files = storage._selection(catalog, None, limit)
            checked = verify_delta(catalog)
            result.update(
                snapshot=snapshot,
                files=len(files),
                sqlite_checked=sum(f["sqlite"] for f in files.values()),
                expanded_bytes=sum(f["bytes"] for f in files.values()),
                new_blocks_verified=checked,
            )
        require(
            not result["codex_rollout_paths"]["unmatched"],
            "missing Codex transcript matches; prior backups retained",
        )
        storage._space(store, result["added_bytes"] + 8 * MIB)
        objects = seal_store(key, directory, spool, group)
        return {"snapshot": result["snapshot"], "summary": result, "objects": objects}
