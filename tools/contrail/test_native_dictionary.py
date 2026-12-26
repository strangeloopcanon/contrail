"""Recovery and accounting for SQLite blocks compressed against prior bytes."""

from contextlib import closing
import copy
from pathlib import Path
import random
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import native_pack as pack
import native_storage as storage


@unittest.skipIf(pack.zstd is None, "Zstandard requires Python 3.14+")
class DictionaryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.store = self.root / "store"
        self.name = ".codex/state_5.sqlite"
        self.path = self.home / self.name
        self.path.parent.mkdir(parents=True)
        self.payload = bytearray(random.Random(527).randbytes(3 * pack.BLOCK))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY,rollout_path,title)")
            db.execute(
                "INSERT INTO threads VALUES ('id','old.jsonl',?)", (self.payload,)
            )
            db.commit()
        # Independent pre-dictionary format, still readable after the upgrade.
        with patch.object(pack, "FORMAT", pack.LEGACY_FORMAT):
            self.first = self.archive()
        self.original = bytes(self.payload)
        self.edit(1)
        self.second = self.archive()

    def archive(self, **kwargs):
        return storage.archive(
            self.home,
            self.store,
            scratch=12 * pack.MIB,
            output=8 * pack.MIB,
            codec="zstd",
            **kwargs,
        )

    def edit(self, shift):
        for offset in range(50000 + shift, len(self.payload), 300000):
            self.payload[offset] ^= 0x3A
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE threads SET title=?", (self.payload,))
            db.commit()

    def recover(self, receipt, label, expected):
        output = self.root / label
        result = storage.recover(
            self.store, receipt["snapshot"], members=[self.name], destination=output
        )
        self.assertEqual(result["sqlite_checked"], 1)
        with closing(
            sqlite3.connect(
                (output / self.name).as_uri() + "?immutable=1&mode=ro", uri=True
            )
        ) as db:
            self.assertEqual(
                db.execute("SELECT title FROM threads").fetchone()[0], expected
            )

    def test_one_step_references_recover_three_versions_and_unchanged_recipe(self):
        self.assertGreaterEqual(self.second["dictionary_blocks_written"], 2)
        self.assertGreater(self.second["dictionary_bytes_avoided"], 2 * pack.MIB)
        self.assertLess(self.second["pack_bytes"], self.first["pack_bytes"] // 5)
        previous = bytes(self.payload)
        self.edit(2)
        third = self.archive()
        self.assertGreaterEqual(third["dictionary_blocks_written"], 2)
        fourth = self.archive()
        self.assertEqual(fourth["pack_bytes"], 0)
        self.assertEqual(fourth["dictionary_bytes"], third["dictionary_bytes"])
        catalog = pack.Catalog.load(self.store)
        self.assertEqual(catalog.snapshots[0]["format"], pack.LEGACY_FORMAT)
        self.assertEqual(catalog.snapshots[-1]["format"], pack.FORMAT)
        for block in catalog.blocks.values():
            if block.basis:
                base = catalog.blocks[block.basis]
                self.assertIsNone(base.basis)
                self.assertNotEqual(block.directory, base.directory)
        self.recover(self.first, "first", self.original)
        self.recover(self.second, "second", previous)
        self.recover(fourth, "fourth", self.payload)

    def test_decode_budget_counts_each_dictionary_before_restore_or_compare(self):
        cap = self.second["expanded_bytes"] + self.second["dictionary_bytes"]
        self.assertGreater(self.second["dictionary_bytes"], 0)
        self.assertEqual(
            self.second["required_expanded_mib"], (cap + pack.MIB - 1) // pack.MIB
        )
        for operation in (storage.recover, storage.compare):
            result = operation(self.store, limit=cap)
            self.assertEqual(
                result["dictionary_bytes"], self.second["dictionary_bytes"]
            )
            with patch.object(pack.Reader, "read", side_effect=AssertionError):
                with self.assertRaisesRegex(ValueError, "max-expanded"):
                    operation(self.store, limit=cap - 1)
        with self.assertRaisesRegex(ValueError, "max-expanded"):
            storage.recover(
                self.store,
                members=[self.name],
                destination=self.root / "too-small",
                limit=cap - 1,
            )
        self.assertFalse((self.root / "too-small").exists())
        with self.assertRaisesRegex(ValueError, "max-expanded"):
            self.archive(limit=cap - 1)
        self.assertEqual(len(list(self.store.iterdir())), 2)
        self.recover(self.second, "safe", self.payload)

    def test_corrupt_base_fails_closed_even_on_selected_recovery(self):
        catalog = pack.Catalog.load(self.store)
        dep = next(block.basis for block in catalog.blocks.values() if block.basis)
        block = catalog.blocks[dep]
        path = block.directory / "blocks"
        with path.open("r+b") as f:
            f.seek(block.offset)
            value = f.read(1)
            f.seek(block.offset)
            f.write(bytes([value[0] ^ 1]))
        with self.assertRaisesRegex(ValueError, "pack checksum"):
            storage.recover(self.store)
        with self.assertRaises(ValueError):
            storage.recover(
                self.store, members=[self.name], destination=self.root / "unsafe"
            )
        self.assertFalse((self.root / "unsafe").exists())
        self.assertFalse(list(self.root.glob(".recover-*")))

    def test_invalid_references_and_codec_downgrade_are_rejected(self):
        self.edit(2)
        third = self.archive()
        catalog = pack.Catalog.load(self.store)
        dep = next(
            k
            for k, b in catalog.blocks.items()
            if b.directory.name == self.second["snapshot"] and b.basis
        )
        sid = third["snapshot"]
        data = pack.read_index(self.store / sid, sid)
        changed = next(k for k, r in data["blocks"].items() if len(r) == 4)
        row = data["blocks"][changed]
        read = pack.read_index
        for broken in [
            row[:3],
            row[:3] + [dep],
            row[:3] + [changed],
            row[:3] + ["b" * 64],
            [*row[:2], "raw", row[3]],
            [pack.BLOCK - 1, *row[1:]],
            row + ["extra"],
            None,
        ]:
            index = copy.deepcopy(data)
            index["blocks"][changed] = broken

            def corrupt(folder, identifier):
                return index if identifier == sid else read(folder, identifier)

            with patch.object(
                pack, "read_index", side_effect=corrupt
            ), self.assertRaises(ValueError):
                pack.Catalog.load(self.store)
        prior = pack.Catalog.load(self.store, self.second["snapshot"])
        with patch.object(
            pack, "read_index", return_value={**data, "format": pack.LEGACY_FORMAT}
        ), self.assertRaisesRegex(ValueError, "downgrade"):
            prior.apply(self.store / sid, sid)

    def test_dictionary_frame_bounds_and_invalid_fallback(self):
        base = self.original[: pack.BLOCK]
        raw = bytes(self.payload[: pack.BLOCK])
        wire = pack.zstd.compress(
            raw, level=3, zstd_dict=pack.zstd.ZstdDict(base, is_raw=True)
        )
        self.assertEqual(pack.decode(wire, "zstd-dict", pack.BLOCK, base), raw)
        for bad, basis in (
            (wire[:-1], base),
            (wire + wire, base),
            (wire, base[:-1]),
            (wire, None),
        ):
            with self.assertRaises(ValueError):
                pack.decode(bad, "zstd-dict", pack.BLOCK, basis)
        with patch.object(pack, "zstd", None), self.assertRaisesRegex(
            ValueError, "3.14"
        ):
            storage.recover(self.store, members=[self.name])
