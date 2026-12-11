# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-12-11 (Community Fork): SeekZilla v2.4.1 differential backup
#   when the kernel renamed the drive (e.g. nvme0n1 <-> nvme1n1 between
#   boots). Partitions are paired by partition number + PARTUUID +
#   file-system UUID; anything unconfirmed is saved as a full copy.
# ----------------------------------------------------------------------
#   This program is free software: you can redistribute it and/or modify
#   it under the terms of the GNU General Public License as published by
#   the Free Software Foundation, either version 3 of the License, or
#   (at your option) any later version.
#
#   This program is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty of
#   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#   GNU General Public License for more details.
#
#   You should have received a copy of the GNU General Public License
#   along with this program.  If not, see <http://www.gnu.org/licenses/>.
# ----------------------------------------------------------------------
import collections
import io
import os
import tempfile
import unittest

import backup_set as bs
import diff_format as df
import diff_synthesizer as ds
from test_backup_set import GIB, MODEL_PARTED, blkid_line, make_full_point
from test_diff_integration import (
    _FakeBinMixin,
    load_handler_class,
    make_images,
    snapshot_tree,
)

P1, P2, P3 = (
    "0a5f1c3e-0001-4d1e-9a10-aaaaaaaaaaa1",
    "0a5f1c3e-0002-4d1e-9a10-aaaaaaaaaaa2",
    "0a5f1c3e-0003-4d1e-9a10-aaaaaaaaaaa3",
)


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _live(parts):
    """{"/dev/<p>": {"uuid", "partuuid", "filesystem"}} like drive_state partitions."""
    out = collections.OrderedDict()
    for name, (uuid, partuuid) in parts.items():
        info = {"filesystem": "ext4"}
        if uuid is not None:
            info["uuid"] = uuid
        if partuuid is not None:
            info["partuuid"] = partuuid
        out["/dev/" + name] = info
    return out


class MapRenamedPartitionsTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.base = os.path.join(self._td.name, "base")
        os.makedirs(self.base)
        _write(os.path.join(self.base, "disk"), "nvme1n1\n")
        _write(
            os.path.join(self.base, "blkid.list"),
            "\n".join(
                [
                    blkid_line("nvme1n1p1", "AAAA-1111", P1.upper(), fstype="vfat"),
                    blkid_line("nvme1n1p2", "uuid-two", P2, fstype="ext4"),
                    blkid_line("nvme1n1p3", "uuid-three", P3, fstype="ext4"),
                    blkid_line("nvme1n1p4", None, "0a5f1c3e-0004", fstype="ext4"),
                    blkid_line("nvme1n1p5", "uuid-five", None, fstype="ext4"),
                    # another disk of the same machine: never used for pairing
                    blkid_line("nvme0n1p6", "uuid-six", "0a5f1c3e-0006", fstype="ext4"),
                ]
            )
            + "\n",
        )

    def tearDown(self):
        self._td.cleanup()

    def test_pairs_only_number_plus_partition_id_plus_filesystem_id(self):
        live = _live(
            {
                "nvme0n1p1": ("aaaa-1111", P1),  # case differs only: paired
                "nvme0n1p2": ("uuid-two", "ffffffff-0002"),  # partition ID differs
                "nvme0n1p3": ("uuid-other", P3),  # file-system UUID differs
                "nvme0n1p4": (None, "0a5f1c3e-0004"),  # no fs UUID on both sides
                "nvme0n1p5": ("uuid-five", "0a5f1c3e-0005"),  # base has no PARTUUID
                "nvme0n1p6": ("uuid-six", "0a5f1c3e-0006"),  # not in this base disk
            }
        )
        res = bs.map_renamed_partitions(self.base, "/dev/nvme0n1", live)
        self.assertEqual(res["base_disk"], "nvme1n1")
        self.assertEqual(
            dict(res["map"]), {"nvme0n1p1": "nvme1n1p1", "nvme0n1p4": "nvme1n1p4"}
        )
        self.assertEqual(
            dict(res["unmatched"]),
            {
                "nvme0n1p2": bs.RENAME_MATCH_PARTITION_ID_DIFFERS,
                "nvme0n1p3": bs.RENAME_MATCH_FS_ID_DIFFERS,
                "nvme0n1p5": bs.RENAME_MATCH_NO_PARTITION_ID,
                "nvme0n1p6": bs.RENAME_MATCH_NOT_IN_BASE,
            },
        )
        self.assertEqual(res["by_number"]["nvme0n1p3"], "nvme1n1p3")
        self.assertEqual(bs.base_partition_name(res, "nvme0n1p1"), "nvme1n1p1")
        self.assertIsNone(bs.base_partition_name(res, "nvme0n1p2"))

    def test_fs_uuid_only_on_one_side_is_not_paired(self):
        live = _live({"nvme0n1p4": ("new-uuid", "0a5f1c3e-0004")})
        res = bs.map_renamed_partitions(self.base, "/dev/nvme0n1", live)
        self.assertEqual(dict(res["map"]), {})
        self.assertEqual(res["unmatched"]["nvme0n1p4"], bs.RENAME_MATCH_FS_ID_DIFFERS)

    def test_same_name_unknown_disk_and_non_device_keep_by_name_behaviour(self):
        live = _live({"nvme1n1p1": ("aaaa-1111", P1)})
        self.assertIsNone(bs.map_renamed_partitions(self.base, "/dev/nvme1n1", live))
        self.assertEqual(bs.base_partition_name(None, "nvme1n1p1"), "nvme1n1p1")
        no_disk = os.path.join(self._td.name, "nodisk")
        os.makedirs(no_disk)
        self.assertIsNone(bs.map_renamed_partitions(no_disk, "/dev/nvme0n1", live))
        self.assertIsNone(bs.map_renamed_partitions(self.base, "/tmp/x/dev/sda", live))

    def test_sata_names_without_p_separator(self):
        _write(os.path.join(self.base, "disk"), "sdb\n")
        _write(
            os.path.join(self.base, "blkid.list"),
            blkid_line("sdb1", "u1", P1) + "\n" + blkid_line("sdb10", "u10", P2) + "\n",
        )
        live = _live({"sda1": ("u1", P1), "sda10": ("u10", P2), "sda2": ("u2", P3)})
        res = bs.map_renamed_partitions(self.base, "/dev/sda", live)
        self.assertEqual(dict(res["map"]), {"sda1": "sdb1", "sda10": "sdb10"})
        self.assertEqual(res["unmatched"]["sda2"], bs.RENAME_MATCH_NOT_IN_BASE)

    def test_missing_blkid_list_pairs_nothing(self):
        os.remove(os.path.join(self.base, "blkid.list"))
        live = _live({"nvme0n1p1": ("aaaa-1111", P1)})
        res = bs.map_renamed_partitions(self.base, "/dev/nvme0n1", live)
        self.assertEqual(dict(res["map"]), {})
        self.assertEqual(res["unmatched"]["nvme0n1p1"], bs.RENAME_MATCH_NOT_IN_BASE)

    def test_multi_disk_base_without_this_name_pairs_nothing(self):
        _write(os.path.join(self.base, "disk"), "sda sdb\n")
        live = _live({"nvme0n1p1": ("aaaa-1111", P1)})
        res = bs.map_renamed_partitions(self.base, "/dev/nvme0n1", live)
        self.assertEqual(dict(res["map"]), {})
        self.assertEqual(res["unmatched"]["nvme0n1p1"], bs.RENAME_MATCH_BASE_DISK_UNKNOWN)
        # ... but a multi-disk base that contains this name uses names as before
        _write(os.path.join(self.base, "disk"), "nvme0n1 nvme1n1\n")
        self.assertIsNone(bs.map_renamed_partitions(self.base, "/dev/nvme0n1", live))

    def test_manifest_entry_records_base_part_and_base_file_names(self):
        entry = df.make_partition_entry(
            short_part="nvme0n1p2",
            fs="ext4",
            compression="zstd",
            base_bhash_sha256=b"\x01" * 32,
            base_image_prefix="nvme1n1p2.ext4-ptcl-img.zst.",
            base_part="nvme1n1p2",
        )
        self.assertEqual(entry["base_part"], "nvme1n1p2")
        self.assertEqual(entry["base_bhash"], "Info-bhash-nvme1n1p2.rzbhash")
        self.assertEqual(entry["base_seekidx"], "Info-seekidx-nvme1n1p2.rzidx")
        self.assertEqual(entry["meta"], "nvme0n1p2.ext4-rzdiff.meta")
        df.validate_partition_entry("nvme0n1p2", entry)
        same = df.make_partition_entry(
            short_part="sda1", fs="ext4", compression="zstd", base_bhash_sha256=b"\x01" * 32
        )
        self.assertNotIn("base_part", same)
        bad = dict(entry, base_part="../x")
        with self.assertRaises(df.DiffFormatError):
            df.validate_partition_entry("nvme0n1p2", bad)


class SwappedDriveScanTest(unittest.TestCase):
    """Step 4: a renamed drive whose partitions pair up is a normal Differential target."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = self._td.name

    def tearDown(self):
        self._td.cleanup()

    def _set(self, partuuids=(P1, P2)):
        return make_full_point(
            os.path.join(self.root, "PC-nvme1n1"),
            disk="nvme1n1",
            parts=("nvme1n1p1", "nvme1n1p2"),
            blkid_lines=[
                blkid_line("nvme1n1p1", "uuid-one", partuuids[0]),
                blkid_line("nvme1n1p2", "uuid-two", partuuids[1]),
            ],
        )

    def _state(self):
        return {
            "/dev/nvme0n1": {
                "capacity": 2000 * GIB,
                "model": MODEL_PARTED,
                "partitions": _live(
                    {"nvme0n1p1": ("uuid-one", P1), "nvme0n1p2": ("uuid-two", P2)}
                ),
            }
        }

    def test_swapped_name_with_matching_partition_ids_allows_differential(self):
        set_dir = self._set()
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/nvme0n1"], self._state())
        sets = res["drives"]["/dev/nvme0n1"]["backup_sets"]
        self.assertEqual([s["set_dir"] for s in sets], [set_dir])
        entry = sets[0]
        self.assertFalse(entry["drifted"])
        self.assertTrue(entry["renamed"])
        self.assertEqual(entry["base_drive_name"], "nvme1n1")
        self.assertEqual(entry["diff_blocker"], "")
        self.assertEqual(entry["matched_partitions"], ["nvme0n1p1", "nvme0n1p2"])
        self.assertEqual(entry["preview_candidate"]["drifted_drives"], {})
        self.assertEqual(
            dict(entry["rename_match"]["map"]),
            {"nvme0n1p1": "nvme1n1p1", "nvme0n1p2": "nvme1n1p2"},
        )
        tags = load_handler_class({})[1]["backup_set_status_tags"](entry)
        texts = [t[0] for t in tags]
        self.assertIn("Drive renamed: partitions matched", texts)
        self.assertNotIn("Full only: drive name changed", texts)
        tip = next(t[2] for t in tags if t[0] == "Drive renamed: partitions matched")
        self.assertIn("named nvme1n1; it is now nvme0n1", tip)

    def test_swapped_name_without_any_confirmed_partition_stays_full_only(self):
        self._set(partuuids=("11111111-0001", "11111111-0002"))
        res = bs.discover_per_drive_backup_sets(self.root, ["/dev/nvme0n1"], self._state())
        entry = res["drives"]["/dev/nvme0n1"]["backup_sets"][0]
        self.assertTrue(entry["drifted"])
        self.assertEqual(entry["diff_blocker"], "device name changed")
        self.assertEqual(entry["preview_candidate"]["drifted_drives"], {"/dev/nvme0n1": "nvme1n1"})
        self.assertEqual(res["drives"]["/dev/nvme0n1"]["default_choice"]["action"], "new_full")


class SwappedDrivePreviewTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.preview = load_handler_class({})[1]["build_differential_partition_preview"]

    def tearDown(self):
        self._td.cleanup()

    def test_preview_uses_base_names_and_lists_unpaired_as_full(self):
        base = make_full_point(
            os.path.join(self._td.name, "base"),
            disk="nvme1n1",
            parts=("nvme1n1p1", "nvme1n1p2", "nvme1n1p3"),
            blkid_lines=[
                blkid_line("nvme1n1p1", "u1", P1),
                blkid_line("nvme1n1p2", "u2", P2),
                blkid_line("nvme1n1p3", "u3", P3),
            ],
        )
        parts = _live({"nvme0n1p1": ("u1", P1), "nvme0n1p2": ("u2", "ffff-0002")})
        for info in parts.values():
            info["filesystem"] = "ntfs"  # same file system as make_full_point()
        res = self.preview(
            ["/dev/nvme0n1"], {"/dev/nvme0n1": parts}, {"base_dirs_by_drive": {"/dev/nvme0n1": base}}
        )
        drive = res["drives"][0]
        modes = {p["short_part"]: (p["mode"], p["outcome"], p["base_short_part"]) for p in drive["partitions"]}
        self.assertEqual(modes["nvme0n1p1"], ("diff", "changes", "nvme1n1p1"))
        self.assertEqual(modes["nvme0n1p2"], ("full", "full_not_paired", None))
        # p3 of the base has no selected counterpart; p2 has one (by number)
        self.assertEqual(drive["omitted_base_parts"], ["nvme1n1p3"])
        self.assertEqual(drive["base_drive_name"], "nvme1n1")
        self.assertIn("Partitions were matched by partition number and partition ID", res["summary_text"])
        self.assertIn("could not be confirmed as the same one", res["summary_text"])


class SwappedDriveBackupTest(_FakeBinMixin, unittest.TestCase):
    """Real BackupManager differential pipeline against a base taken as nvme1n1."""

    def setUp(self):
        super().setUp()
        self.base_img, self.new_img, self.resized_img = make_images(seed=21)
        self.other_img, _n, _r = make_images(seed=99)
        self.base_dir = os.path.join(self.images_root, "PC-nvme1n1")
        bm = self.make_bm(self.base_dir)
        self.backup_partition(bm, self.write_dev("b1", self.base_img), "nvme1n1p1", "ext4")
        self.backup_partition(bm, self.write_dev("b2", self.other_img), "nvme1n1p2", "ext4")
        self.assertEqual(bm.failed_partition_count, 0, bm.ui_manager.errors)
        for fname, text in (
            ("parts", "nvme1n1p1 nvme1n1p2\n"),
            ("disk", "nvme1n1\n"),
            ("clonezilla-img", "log\n"),
            ("Info-img-id.txt", "IMG_ID=base\n"),
            (
                "blkid.list",
                blkid_line("nvme1n1p1", "u1", P1, fstype="ext4")
                + "\n"
                + blkid_line("nvme1n1p2", "u2", P2, fstype="ext4")
                + "\n",
            ),
        ):
            _write(os.path.join(self.base_dir, fname), text)
        self.base_snapshot = snapshot_tree(self.base_dir)

    def _diff_bm(self, name, live_parts):
        diff_dir = os.path.join(self.base_dir, "snapshots", name)
        bm = self.make_bm(diff_dir)
        bm.selected_drive_key = "/dev/nvme0n1"
        bm.drive_state = {"/dev/nvme0n1": {"partitions": live_parts}}
        bm.diff_base_dir = self.base_dir
        bm._reset_rzdiff_state()
        return bm, diff_dir

    def test_swapped_name_saves_only_changes_and_restores_byte_exact(self):
        bm, diff_dir = self._diff_bm(
            "2026-12-11-1000-diff",
            _live({"nvme0n1p1": ("u1", P1), "nvme0n1p2": ("u2", P2)}),
        )
        self.backup_partition(bm, self.write_dev("n1", self.new_img), "nvme0n1p1", "ext4")
        ok, msg = bm._finalize_rzdiff_manifest()
        self.assertTrue(ok, msg)
        self.assertEqual(bm.failed_partition_count, 0, bm.ui_manager.errors)
        names = set(os.listdir(diff_dir))
        self.assertIn("nvme0n1p1.ext4-rzdiff-img.zst.aa", names)
        self.assertNotIn("nvme0n1p1.ext4-ptcl-img.zst.aa", names)
        entry = df.load_diff_manifest(diff_dir)["partitions"]["nvme0n1p1"]
        self.assertEqual(entry["base_part"], "nvme1n1p1")
        self.assertEqual(entry["base_bhash"], "Info-bhash-nvme1n1p1.rzbhash")
        self.assertEqual(entry["base_seekidx"], "Info-seekidx-nvme1n1p1.rzidx")
        self.assertEqual(entry["base_image_prefix"], "nvme1n1p1.ext4-ptcl-img.zst.")
        self.assertLess(entry["stats"]["changed_chunks"], entry["stats"]["num_chunks"])
        out = io.BytesIO()
        ds.synthesize_partition_stream(diff_dir, None, "nvme0n1p1", out)
        self.assertEqual(out.getvalue(), self.new_img)
        self.assertEqual(snapshot_tree(self.base_dir)["Info-bhash-nvme1n1p1.rzbhash"],
                         self.base_snapshot["Info-bhash-nvme1n1p1.rzbhash"])

    def test_merge_renamed_diff_into_standalone_full(self):
        bm, diff_dir = self._diff_bm(
            "2026-12-11-1600-diff", _live({"nvme0n1p1": ("u1", P1)})
        )
        self.backup_partition(bm, self.write_dev("n1", self.new_img), "nvme0n1p1", "ext4")
        self.assertTrue(bm._finalize_rzdiff_manifest()[0])
        _write(os.path.join(diff_dir, "parts"), "nvme0n1p1\n")
        merged = os.path.join(self.images_root, "merged")
        ds.merge_diff_image(diff_dir, merged)
        names = set(os.listdir(merged))
        self.assertIn("Info-bhash-nvme0n1p1.rzbhash", names)
        self.assertFalse(any("nvme1n1" in n for n in names), names)
        paths, fmt = ds.find_partition_splits(merged, "nvme0n1p1")
        self.assertEqual(fmt, "zstd")
        # The base's own files are untouched (the diff lives in its snapshots/).
        own = {k: v for k, v in snapshot_tree(self.base_dir).items() if k != "." and not k.startswith("snapshots")}
        self.assertEqual(own, {k: v for k, v in self.base_snapshot.items() if k != "."})

    def test_unconfirmed_partition_is_saved_as_full_copy(self):
        bm, diff_dir = self._diff_bm(
            "2026-12-11-1100-diff", _live({"nvme0n1p1": ("u1", "ffffffff-0001")})
        )
        self.backup_partition(bm, self.write_dev("n1", self.new_img), "nvme0n1p1", "ext4")
        ok, msg = bm._finalize_rzdiff_manifest()
        self.assertTrue(ok, msg)
        self.assertEqual(bm.failed_partition_count, 0, bm.ui_manager.errors)
        self.assertEqual(
            bm.rzdiff_full_partitions["nvme0n1p1"]["reason"], "renamed_partition_not_paired"
        )
        names = set(os.listdir(diff_dir))
        self.assertIn("nvme0n1p1.ext4-ptcl-img.zst.aa", names)
        self.assertFalse(any(df.is_diff_artifact_filename(n) for n in names), names)
        self.assertIn("could not be confirmed", bm.summary_message)

    def test_deliberately_wrong_base_partition_still_restores_exactly(self):
        # Simulate a WRONG pairing that passed every ID check (e.g. cloned
        # disks): the base is another partition of the same geometry. The
        # per-chunk SHA-256 comparison only reuses identical chunks, so the
        # result is still byte-exact; it just stores more changed chunks.
        bm, diff_dir = self._diff_bm(
            "2026-12-11-1200-diff", _live({"nvme0n1p1": ("u1", P1)})
        )
        bm.diff_base_part_map = {"base_disk": "nvme1n1", "map": {"nvme0n1p1": "nvme1n1p2"}, "unmatched": {}}
        self.backup_partition(bm, self.write_dev("n1", self.new_img), "nvme0n1p1", "ext4")
        ok, msg = bm._finalize_rzdiff_manifest()
        self.assertTrue(ok, msg)
        self.assertEqual(bm.failed_partition_count, 0, bm.ui_manager.errors)
        entry = df.load_diff_manifest(diff_dir)["partitions"]["nvme0n1p1"]
        self.assertEqual(entry["base_part"], "nvme1n1p2")
        out = io.BytesIO()
        ds.synthesize_partition_stream(diff_dir, None, "nvme0n1p1", out)
        self.assertEqual(out.getvalue(), self.new_img)
        right_bm, right_dir = self._diff_bm(
            "2026-12-11-1300-diff", _live({"nvme0n1p1": ("u1", P1)})
        )
        self.backup_partition(right_bm, self.write_dev("n1b", self.new_img), "nvme0n1p1", "ext4")
        self.assertTrue(right_bm._finalize_rzdiff_manifest()[0])
        right = df.load_diff_manifest(right_dir)["partitions"]["nvme0n1p1"]
        self.assertGreater(entry["stats"]["changed_chunks"], right["stats"]["changed_chunks"])

    def test_wrong_geometry_pairing_falls_back_to_full(self):
        bm, diff_dir = self._diff_bm(
            "2026-12-11-1400-diff", _live({"nvme0n1p1": ("u1", P1)})
        )
        self.backup_partition(bm, self.write_dev("n1", self.resized_img), "nvme0n1p1", "ext4")
        self.assertTrue(bm._finalize_rzdiff_manifest()[0])
        self.assertEqual(bm.failed_partition_count, 0, bm.ui_manager.errors)
        self.assertEqual(
            bm.rzdiff_full_partitions["nvme0n1p1"]["reason"], "fallback_incompatible_base"
        )

    def test_base_replaced_after_backup_fails_closed(self):
        bm, diff_dir = self._diff_bm(
            "2026-12-11-1500-diff", _live({"nvme0n1p1": ("u1", P1)})
        )
        self.backup_partition(bm, self.write_dev("n1", self.new_img), "nvme0n1p1", "ext4")
        self.assertTrue(bm._finalize_rzdiff_manifest()[0])
        # Someone swaps the base's p1 index for p2's: the recorded SHA-256 no
        # longer matches, so reading the diff must refuse instead of guessing.
        os.replace(
            os.path.join(self.base_dir, "Info-bhash-nvme1n1p2.rzbhash"),
            os.path.join(self.base_dir, "Info-bhash-nvme1n1p1.rzbhash"),
        )
        with self.assertRaises(Exception):
            ds.synthesize_partition_stream(diff_dir, None, "nvme0n1p1", io.BytesIO())


if __name__ == "__main__":
    unittest.main()
