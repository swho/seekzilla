# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-12-25 (Community Fork, SeekZilla v2.4.6): free space check and
#   backing up several drives at the same time (GPL-3.0-or-later).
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
import os
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from unittest.mock import patch

import backup_manager
import free_space
from backup_manager import BackupManager
from logger import Logger, ThreadOutputRouter
from ui_manager import UiManager

GB = 10**9
WEEK = 7 * 86400


def _point(kind, size, ts=0.0, base=None, complete=True, parts=("a1",), name="p", root=False):
    return {
        "kind": kind,
        "size_bytes": size,
        "sort_ts": ts,
        "complete": complete,
        "realpath": "/b/" + name,
        "base_resolved_realpath": base,
        "parts": list(parts),
        "name": name,
        "path": "/b/set/snapshots/" + name,
        "is_root": root,
    }


FULL = _point("full", 1000 * GB, name="full", root=True)
PART = {"/dev/a1": {"filesystem": "ntfs", "size": 500 * GB, "type": "primary"}}


class EstimateTest(unittest.TestCase):
    def _diff(self, size, week, **kw):
        return _point("diff", size, ts=week * WEEK, base="/b/full", name=f"d{week}", **kw)

    def test_growth_between_two_differentials_is_continued(self):
        points = [FULL, self._diff(90 * GB, 1), self._diff(126 * GB, 2)]
        est = free_space.estimate_differential(points, "/b/full", 3 * WEEK)
        self.assertEqual(est["basis"], free_space.BASIS_DIFF_TREND)
        self.assertEqual(est["likely"], 162 * GB)
        # A long pause never predicts more than twice the last one.
        est = free_space.estimate_differential(points, "/b/full", 60 * WEEK)
        self.assertEqual(est["likely"], 252 * GB)

    def test_shrinking_or_single_differential_uses_the_last_size(self):
        points = [FULL, self._diff(90 * GB, 1), self._diff(40 * GB, 2)]
        self.assertEqual(
            free_space.estimate_differential(points, "/b/full", 3 * WEEK)["likely"], 40 * GB
        )
        est = free_space.estimate_differential(points[:2], "/b/full", 3 * WEEK)
        self.assertEqual((est["basis"], est["likely"]), (free_space.BASIS_DIFF_LAST, 90 * GB))

    def test_differentials_of_another_base_or_incomplete_ones_do_not_count(self):
        points = [
            FULL,
            _point("diff", 500 * GB, ts=WEEK, base="/b/other"),
            self._diff(700 * GB, 2, complete=False),
        ]
        est = free_space.estimate_differential(points, "/b/full", 3 * WEEK)
        self.assertEqual(est["basis"], free_space.BASIS_DIFF_FIRST)
        self.assertFalse(est["known"])
        self.assertEqual(est["likely"], 0)

    def test_full_uses_newest_full_else_used_space(self):
        older = _point("full", 900 * GB, ts=0)
        newer = _point("full", 950 * GB, ts=WEEK)
        self.assertEqual(free_space.estimate_full([newer, older], 5)["likely"], 950 * GB)
        est = free_space.estimate_full([], 100 * GB)
        self.assertEqual((est["likely"], est["high"]), (40 * GB, 100 * GB))
        est = free_space.estimate_full([], 100 * GB, is_compressed=False)
        self.assertEqual(est["likely"], 100 * GB)
        self.assertFalse(free_space.estimate_full([], None)["known"])

    def test_points_with_other_partitions_are_not_comparable(self):
        two = _point("full", 9 * GB, parts=("a1", "a2"))
        parts = dict(PART, **{"/dev/a2": {"filesystem": "swap", "size": 1, "type": "x"}})
        self.assertEqual(free_space.comparable_points([two, FULL], parts), [FULL])

    def test_verdicts(self):
        def verdict(free, **est):
            base = {"likely": 100, "high": 120, "known": True}
            return free_space.assess(free, [dict(base, **est)])["verdict"]

        self.assertEqual(verdict(99), free_space.VERDICT_TOO_SMALL)
        self.assertEqual(verdict(110), free_space.VERDICT_TIGHT)
        self.assertEqual(verdict(120), free_space.VERDICT_OK)
        self.assertEqual(verdict(None), free_space.VERDICT_UNKNOWN)
        self.assertEqual(verdict(500, known=False), free_space.VERDICT_UNKNOWN)
        # Two drives need the sum of both.
        two = [{"likely": 100, "high": 120, "known": True}] * 2
        self.assertEqual(free_space.assess(199, two)["verdict"], free_space.VERDICT_TOO_SMALL)

    def test_real_case_of_two_drives(self):
        """2026-12-24: 39.5 GB free, differentials of 90.7 and 126.8 GB."""
        drives = [
            {
                "drive_key": "/dev/a",
                "mode": "diff",
                "base_dir": "/b/full",
                "points": [FULL, self._diff(90.7 * GB, 1), self._diff(126.8 * GB, 2)],
                "partitions": PART,
            },
            {"drive_key": "/dev/b", "mode": "full", "points": [], "partitions": PART},
        ]
        result = free_space.check_destination(
            "/b", drives, 3 * WEEK, reader=lambda *_a: 50 * GB, available=lambda _p: 39.5 * GB
        )
        self.assertEqual(result["verdict"], free_space.VERDICT_TOO_SMALL)
        self.assertTrue(result["known"])
        self.assertEqual([p["name"] for p in result["deletable"]], ["d1"])

    def test_only_older_differentials_are_suggested_for_deletion(self):
        full2 = _point("full", 800 * GB, ts=5 * WEEK, name="f2")
        broken = self._diff(3 * GB, 4, complete=False)
        points = [FULL, full2, self._diff(1 * GB, 1), self._diff(2 * GB, 2), broken]
        self.assertEqual([p["name"] for p in free_space.deletable_points(points)], ["d4", "d1"])

    def test_newest_differential_of_every_folder_is_kept(self):
        points = [self._diff(1 * GB, 1), self._diff(2 * GB, 2), self._diff(3 * GB, 3)]
        points[0]["path"] = "/b/old set/snapshots/d1"
        self.assertEqual([p["name"] for p in free_space.deletable_points(points)], ["d2"])

    def test_full_with_another_compression_is_not_used(self):
        compressed = dict(_point("full", 300 * GB), entries=["a1.ntfs-ptcl-img.zst.aa"])
        plain = dict(_point("full", 700 * GB), entries=["a1.ntfs-ptcl-img.uncomp.aa"])
        for is_compressed, points, likely in (
            (True, [compressed, plain], 300 * GB),
            (False, [compressed, plain], 700 * GB),
            (False, [compressed], 400 * GB),
            (True, [plain], 160 * GB),
        ):
            drive = {"mode": "full", "points": points, "partitions": PART}
            result = free_space.check_destination(
                "/b", [drive], 0, is_compressed, lambda *_a: 400 * GB, lambda _p: 10**15
            )
            self.assertEqual(result["likely"], likely)

    def test_no_space_messages(self):
        self.assertTrue(
            free_space.is_no_space_error("", "split: /mnt/x.aa: No space left on device")
        )
        self.assertTrue(free_space.is_no_space_error("OSError: [Errno 28] No space"))
        self.assertFalse(free_space.is_no_space_error("", None, "Errno 280"))

    def test_available_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            free = free_space.available_bytes(os.path.join(td, "not", "yet", "there"))
            self.assertGreater(free, 0)
            st = os.statvfs(td)
            self.assertLessEqual(free, st.f_blocks * st.f_frsize)
            with (
                patch.object(free_space, "_filesystem_type", return_value="ext4"),
                patch("free_space.os.geteuid", return_value=0),
                patch("free_space.os.statvfs") as statvfs,
            ):
                statvfs.return_value.f_bavail = 0
                statvfs.return_value.f_bfree = 7
                statvfs.return_value.f_frsize = 4096
                self.assertEqual(free_space.available_bytes(td), 7 * 4096)
                with patch.object(free_space, "_filesystem_type", return_value="btrfs"):
                    self.assertEqual(free_space.available_bytes(td), 0)

    def test_unreadable_partition(self):
        big = {"/dev/x": {"filesystem": "hfsplus", "size": 100 * GB, "type": ""}}
        small = {"/dev/y": {"filesystem": "vfat", "size": GB, "type": ""}}
        self.assertIsNone(free_space.drive_used_bytes(big, is_saved_with_dd=lambda _fs: False))
        # partclone.dd copies every block.
        self.assertEqual(
            free_space.drive_used_bytes(big, is_saved_with_dd=lambda _fs: True), 100 * GB
        )
        self.assertEqual(free_space.drive_used_bytes(small), GB)
        self.assertIsNone(free_space.used_bytes("/nonexistent", "ntfs"))
        with tempfile.NamedTemporaryFile() as fh:
            fh.write(b"\xff" * 200000)
            fh.flush()
            for fs in ("ntfs", "btrfs", "xfs", "ext4"):
                self.assertIsNone(free_space.used_bytes(fh.name, fs), fs)


class DamagedSuperblockTest(unittest.TestCase):
    """Any value on a damaged disk means "unknown", never an exception."""

    def test_random_values_behind_a_valid_magic(self):
        rng = random.Random(246)
        magics = {
            "ntfs": ((3, b"NTFS    "),),
            "btrfs": ((65536 + 0x40, b"_BHRfS_M"),),
            "xfs": ((0, b"XFSB"),),
            "ext4": ((1024 + 56, b"\x53\xef"),),
        }
        with tempfile.NamedTemporaryFile() as fh:
            for fs, patches in magics.items():
                for fill in [b"\x00", b"\xff"] + [None] * 60:
                    data = bytearray(rng.randbytes(80000) if fill is None else fill * 80000)
                    for offset, magic in patches:
                        data[offset : offset + len(magic)] = magic
                    fh.seek(0)
                    fh.write(data)
                    fh.flush()
                    used = free_space.used_bytes(fh.name, fs)
                    self.assertTrue(used is None or used >= 0, (fs, used))

    def test_large_ext4_and_btrfs_on_several_devices(self):
        with tempfile.NamedTemporaryFile() as fh:
            sb = bytearray(1024)
            sb[56:58] = b"\x53\xef"
            struct.pack_into("<III", sb, 4, 5, 0, 1)
            struct.pack_into("<I", sb, 24, 2)
            struct.pack_into("<I", sb, 96, 0x80)
            struct.pack_into("<I", sb, 0x150, 3)
            struct.pack_into("<I", sb, 0x158, 1)
            fh.write(b"\x00" * 1024 + sb)
            fh.flush()
            self.assertEqual(free_space.used_bytes(fh.name, "ext4"), ((2 << 32) + 4) * 4096)
            sb = bytearray(4096)
            sb[0x40:0x48] = b"_BHRfS_M"
            struct.pack_into("<QQQ", sb, 0x78, 900, 6, 2)
            struct.pack_into("<QQQ", sb, 0xC9, 1, 5000, 700)
            fh.seek(65536)
            fh.write(sb)
            fh.flush()
            self.assertEqual(free_space.used_bytes(fh.name, "btrfs"), 700)


class DestinationFullTest(unittest.TestCase):
    """The summary names the full drive, for a Full and for a differential image."""

    def _failed_process(self, *_args):
        for index in (4, 5):  # stderr files of the compressor / diff_writer and of split
            _args[index].write(b"split: x.aa: No space left on device\n")
        procs = [
            subprocess.Popen(
                ["sh", "-c", "exit 1"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
            for _ in range(3)
        ]
        for proc in procs:
            self.addCleanup(proc.stdout.close)
        for proc in procs[1:]:
            self.addCleanup(proc.stderr.close)
        return procs

    def test_reason_in_the_summary(self):
        for base_dir in (None, "/base"):
            with tempfile.TemporaryDirectory() as td:
                bm = BackupManager(_RecordingUi(), "test")
                bm.logger = None
                bm.dest_dir = td
                bm.is_rescue = bm.is_cloning = False
                bm.compression_dict = {"format": "zstd", "level": 3}
                bm.partitions_to_backup = {"/dev/a1": {"size": 1, "cumulative_bytes": 0}}
                bm.summary_message, bm.summary_message_lock = "", threading.Lock()
                bm.diff_base_dir = base_dir
                bm.rzdiff_partitions, bm.rzdiff_full_partitions = {}, {}
                eligible = {
                    "eligible": True,
                    "base_bhash_path": "/base/b",
                    "base_header_sha256_hex": "0" * 64,
                }
                with (
                    patch("backup_manager.shutil.which", return_value="/bin/true"),
                    patch("backup_manager.check_diff_eligibility", return_value=eligible),
                    patch("backup_manager.spawn_backup_pipeline", side_effect=self._failed_process),
                    patch.object(bm, "_log_diagnostics"),
                ):
                    result = bm._backup_partition_image("/dev/a1", "a1", "ntfs", {}, 1, 1)
                self.assertIsNone(result)  # goes on with the next partition
                self.assertEqual(bm.failed_partition_count, 1)
                self.assertIn("The destination drive is full.", bm.summary_message)
                self.assertEqual("(differential)" in bm.summary_message, base_dir is not None)


class SummaryTextTest(unittest.TestCase):
    def _summary(self, failed):
        ui = _RecordingUi()
        ui.shown = []
        ui.display_summary_text = lambda text_to_display: ui.shown.append(text_to_display)
        with tempfile.TemporaryDirectory() as td:
            bm = BackupManager(ui, "test")
            bm.logger = None
            bm.dest_dir = td
            bm.is_cloning = False
            bm.backup_timestart = datetime.now()
            bm.summary_message_lock = threading.Lock()
            bm.failed_partition_count = failed
            bm.at_least_one_non_fatal_error = True
            bm.completed_backup_callback = lambda _ok: None
            bm.summary_message = "<b>Failed to backup partition</b> /dev/a1 <ntfs>\n"
            with patch("backup_manager.Utility.umount_warn_on_busy", return_value=(True, "")):
                bm.completed_backup(True, "")
            self.assertFalse(os.path.exists(os.path.join(td, "Info-img-id.txt")) and failed)
        return "\n".join(ui.shown)

    def test_a_missing_partition_is_not_called_a_success(self):
        text = self._summary(failed=2)
        self.assertIn("This backup is incomplete: 2 partition(s) could not be saved.", text)
        self.assertNotIn("succeeded", text)
        # The tags of a translated message are not shown as text.
        self.assertIn("Failed to backup partition /dev/a1", text)
        self.assertEqual(text.count("<b>"), 1)  # the heading "Backup Summary"

    def test_other_problems_keep_the_old_heading(self):
        self.assertIn("Backup succeeded with some errors:", self._summary(failed=0))


class BootPartitionCheckTest(unittest.TestCase):
    """The check must not wait for the data that the other drive is writing."""

    def test_sync_limit(self):
        for group, limit in ((None, 30), (object(), 1)):
            bm = BackupManager(_RecordingUi(), "test")
            bm.logger = None
            bm._group = group
            ok = subprocess.CompletedProcess([], 0, "", "")
            with (
                tempfile.TemporaryDirectory() as td,
                patch("backup_manager.Utility.hack_sync_and_sleep") as sync,
                patch("backup_manager.Utility.run", return_value=(ok, "", "")),
                patch("backup_manager.Utility.umount_warn_on_busy", return_value=(True, "")) as um,
            ):
                self.assertEqual(
                    bm.is_partition_windows_boot_reserved("/dev/a1", td), (True, "", False)
                )
            limits = [c.kwargs["max_sync_seconds"] for c in sync.mock_calls + um.mock_calls]
            self.assertEqual(limits, [limit] * 3)


class UsedBytesOfRealFilesystemsTest(unittest.TestCase):
    """The small readers against file systems made by the real mkfs tools."""

    def _image(self, command, size):
        if shutil.which(command[0]) is None:
            self.skipTest(command[0] + " not installed")
        fh = tempfile.NamedTemporaryFile(suffix=".img")
        self.addCleanup(fh.close)
        fh.truncate(size)
        subprocess.run(
            command + [fh.name], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        return fh.name

    def test_ext4(self):
        name = self._image(["mkfs.ext4", "-F", "-q"], 256 << 20)
        used = free_space.used_bytes(name, "ext4")
        out = subprocess.run(["dumpe2fs", "-h", name], capture_output=True, text=True).stdout
        info = dict(line.split(":", 1) for line in out.splitlines() if ":" in line)
        expected = (int(info["Block count"]) - int(info["Free blocks"])) * int(info["Block size"])
        self.assertEqual(used, expected)

    def test_ntfs(self):
        name = self._image(["mkfs.ntfs", "-F", "-Q", "-q"], 256 << 20)
        used = free_space.used_bytes(name, "ntfs")
        self.assertGreater(used, 1 << 20)
        self.assertLess(used, 64 << 20)
        if shutil.which("ntfsinfo"):
            out = subprocess.run(["ntfsinfo", "-m", name], capture_output=True, text=True).stdout
            info = dict(line.split(":", 1) for line in out.splitlines() if ":" in line)
            info = {k.strip(): v.strip() for k, v in info.items()}
            free = int(info["Free Clusters"].split()[0])
            total = int(info["Volume Size in Clusters"])
            self.assertAlmostEqual(used, (total - free) * int(info["Cluster Size"]), delta=65536)

    def test_btrfs(self):
        name = self._image(["mkfs.btrfs", "-q"], 256 << 20)
        used = free_space.used_bytes(name, "btrfs")
        self.assertTrue(0 < used < (8 << 20), used)

    def test_xfs(self):
        name = self._image(["mkfs.xfs", "-q"], 512 << 20)
        used = free_space.used_bytes(name, "xfs")
        self.assertTrue(0 < used < (256 << 20), used)


class PhysicalDiskTest(unittest.TestCase):
    def test_partition_lvm_and_raid_lead_to_their_disks(self):
        with tempfile.TemporaryDirectory() as td:
            for path in ("sda/sda1", "sdb/sdb1", "dm-0/slaves/sda1", "md0/slaves/sdb1"):
                os.makedirs(os.path.join(td, "devices", path))
            for part in ("sda/sda1", "sdb/sdb1"):
                open(os.path.join(td, "devices", part, "partition"), "w").close()
            for name in ("sda", "sdb", "dm-0", "md0", "sda/sda1", "sdb/sdb1"):
                os.symlink(
                    os.path.join(td, "devices", name), os.path.join(td, os.path.basename(name))
                )

            def find(dev):
                return backup_manager.physical_disks(dev, sys_class_block=td)

            self.assertEqual(find("/dev/sda"), {"sda"})
            self.assertEqual(find("/dev/sda1"), {"sda"})
            self.assertEqual(find("/dev/dm-0"), {"sda"})
            self.assertEqual(find("/dev/md0"), {"sdb"})

            def reason(first, second, memory=8 << 30):
                return backup_manager.reason_to_back_up_in_sequence(
                    [(first, {}, "/x"), (second, {}, "/y")],
                    find_disks=find,
                    available_memory=memory,
                )

            self.assertEqual(reason("/dev/sda", "/dev/sdb"), "")
            self.assertEqual(reason("/dev/sda", "/dev/dm-0"), "same_disk")
            self.assertEqual(reason("/dev/sda", "/dev/sdb", 1 << 30), "low_memory")


class LoggerTest(unittest.TestCase):
    def test_each_thread_has_its_own_log(self):
        before = sys.stdout
        with tempfile.TemporaryDirectory() as td, open(os.devnull, "w") as null:
            sys.stdout = null
            try:
                router = ThreadOutputRouter().install()
                barrier = threading.Barrier(2)

                def work(name):
                    logger = router.open_logger(os.path.join(td, name))
                    barrier.wait()
                    for i in range(200):
                        print(f"{name} print {i}")
                        logger.write(f"{name} write {i}\n")
                    with router.not_logged():
                        print("text of all drives")
                    barrier.wait()
                    logger.close()
                    print(name + " after close")
                    router.release_logger()

                threads = [threading.Thread(target=work, args=(n,)) for n in ("one", "two")]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertIs(sys.stdout, router)
                router.uninstall()
                self.assertIs(sys.stdout, null)
            finally:
                sys.stdout = before
            for name, other in (("one", "two"), ("two", "one")):
                with open(os.path.join(td, name)) as fh:
                    text = fh.read()
                self.assertEqual(text.count(name + " print"), 200)
                self.assertEqual(text.count(name + " write"), 200)
                self.assertNotIn(other, text)
                self.assertNotIn("all drives", text)
                self.assertNotIn("after close", text)

    def test_normal_logger_still_captures_stdout(self):
        before = sys.stdout
        with tempfile.TemporaryDirectory() as td:
            logger = Logger(os.path.join(td, "log"))
            self.assertIs(sys.stdout, logger)
            logger.close()
        self.assertIs(sys.stdout, before)


class _RecordingUi(UiManager):
    def __init__(self):
        super().__init__()
        self.fractions, self.texts, self.summaries, self.errors = [], [], [], []

    def update_progress_bar(self, fraction):
        self.fractions.append(fraction)

    def update_progress_status(self, message):
        self.texts.append(message)

    def update_main_statusbar(self, message):
        pass

    def display_error_message(self, summary_message, heading=""):
        self.errors.append(summary_message)

    def display_summary_text(self, text_to_display):
        self.summaries.append(text_to_display)


class SimultaneousBackupTest(unittest.TestCase):
    """The real batch code with a fake "information" and "copy" step per drive."""

    def setUp(self):
        for target, kwargs in (
            ("backup_manager.Utility.schedule_shutdown_reboot", {"side_effect": AssertionError}),
            ("backup_manager.Utility.umount_warn_on_busy", {"return_value": (True, "")}),
            ("backup_manager.reason_to_back_up_in_sequence", {"return_value": ""}),
        ):
            p = patch(target, **kwargs)
            p.start()
            self.addCleanup(p.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.events = []
        self.lock = threading.Lock()
        self.active = {"information": 0, "copy": 0}
        self.most = {"information": 0, "copy": 0}
        self.failing = set()
        self.copy_seconds = 0.15

    def _step(self, manager, name, seconds):
        drive = manager.selected_drive_key
        with self.lock:
            self.active[name] += 1
            self.most[name] = max(self.most[name], self.active[name])
            self.events.append((name, "start", drive))
        end = time.monotonic() + seconds
        try:
            while time.monotonic() < end:
                if manager.requested_stop:
                    raise backup_manager._BackupCancelledError()
                manager.ui_manager.update_progress_bar(0.5)
                manager.ui_manager.update_progress_status(f"copying {drive}")
                time.sleep(0.02)
        finally:
            with self.lock:
                self.active[name] -= 1
                self.events.append((name, "end", drive))

    def _run(self, drives=("sda", "sdb"), simultaneous=True, started=None, sizes=None):
        test = self

        def fake_inner(manager):
            manager.failed_partition_count = 0
            manager.at_least_one_non_fatal_error = False
            manager.summary_message = "Summary of " + manager.selected_drive_key
            os.mkdir(manager.dest_dir)
            manager.logger = manager._open_logger(os.path.join(manager.dest_dir, "clonezilla-img"))
            print("log of " + manager.selected_drive_key)
            test._step(manager, "information", 0.05)
            manager._wait_to_copy_partitions()
            test._step(manager, "copy", test.copy_seconds)
            if manager.selected_drive_key in test.failing:
                raise RuntimeError("broken drive")
            manager.ui_manager.completed_operation(manager.completed_backup, True, "")
            return True, ""

        ui = _RecordingUi()
        bm = BackupManager(ui, "test")
        done = []
        sizes = sizes or [100] * len(drives)
        jobs = [
            ("/dev/" + d, {f"/dev/{d}1": {"size": size}}, os.path.join(self.dir, d))
            for d, size in zip(drives, sizes)
        ]
        before = sys.stdout
        with patch.object(BackupManager, "_do_backup_inner", fake_inner):
            if started is not None:
                threading.Thread(target=started, args=(bm,), daemon=True).start()
            bm.start_multi_drive_backup(
                backup_jobs=jobs,
                drive_state={},
                backup_notes="",
                compression_dict={"format": "zstd", "level": 3},
                is_rescue=False,
                completed_backup_callback=done.append,
                on_separate_thread=False,
                simultaneous=simultaneous,
            )
        self.assertIs(sys.stdout, before)
        self.assertFalse(bm.is_backup_in_progress())
        self.assertEqual(bm._drive_managers, [])
        return bm, ui, done

    def _order(self, name):
        return [e for e in self.events if e[0] == name]

    def test_default_is_one_after_the_other(self):
        _bm, ui, done = self._run(simultaneous=False)
        self.assertEqual(done, [True])
        self.assertEqual(self.most, {"information": 1, "copy": 1})
        self.assertNotIn("at the same time", ui.summaries[-1])

    def test_information_in_turn_then_copies_overlap(self):
        _bm, ui, done = self._run()
        self.assertEqual(done, [True])
        self.assertEqual(self.most, {"information": 1, "copy": 2})
        self.assertEqual(
            [e[1:] for e in self._order("information")],
            [("start", "/dev/sda"), ("end", "/dev/sda"), ("start", "/dev/sdb"), ("end", "/dev/sdb")],
        )
        # Nothing is copied before the last drive's information is saved.
        self.assertGreater(
            self.events.index(self._order("copy")[0]),
            self.events.index(("information", "end", "/dev/sdb")),
        )
        self.assertIn("at the same time", ui.summaries[-1])
        self.assertIn("2/2", ui.summaries[-1])
        both = [t for t in ui.texts if "copying /dev/sda" in t and "copying /dev/sdb" in t]
        self.assertTrue(both)
        self.assertAlmostEqual(ui.fractions[-1], 1.0)
        self.assertTrue(all(0 <= f <= 1.0 for f in ui.fractions))

    def test_logs_and_markers_are_separate(self):
        self._run()
        for own, other in (("sda", "sdb"), ("sdb", "sda")):
            folder = os.path.join(self.dir, own)
            self.assertTrue(os.path.isfile(os.path.join(folder, "Info-img-id.txt")))
            with open(os.path.join(folder, "clonezilla-img")) as fh:
                text = fh.read()
            self.assertIn("log of /dev/" + own, text)
            self.assertIn("copying /dev/" + own, text)
            self.assertNotIn("/dev/" + other, text)

    def test_at_most_two_copies(self):
        _bm, _ui, done = self._run(drives=("sda", "sdb", "sdc", "sdd"))
        self.assertEqual(done, [True])
        self.assertEqual(self.most, {"information": 1, "copy": 2})

    def test_one_broken_drive_does_not_stop_the_other(self):
        self.failing = {"/dev/sda"}
        _bm, ui, done = self._run()
        self.assertEqual(done, [False])
        self.assertIn("1/2", ui.summaries[-1])
        self.assertIn("broken drive", ui.summaries[-1])
        self.assertFalse(os.path.exists(os.path.join(self.dir, "sda", "Info-img-id.txt")))
        self.assertTrue(os.path.exists(os.path.join(self.dir, "sdb", "Info-img-id.txt")))

    def test_cancel_reaches_every_drive(self):
        self.copy_seconds = 30

        def cancel(bm):
            while self.most["copy"] < 2:
                time.sleep(0.01)
            bm.cancel_backup()

        started = time.monotonic()
        _bm, ui, done = self._run(started=cancel)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(done, [False])
        self.assertIn("0/2", ui.summaries[-1])
        for drive in ("sda", "sdb"):
            self.assertFalse(os.path.exists(os.path.join(self.dir, drive, "Info-img-id.txt")))

    def test_cancel_while_a_drive_waits_for_its_turn(self):
        def cancel(bm):
            while not self.events:
                time.sleep(0.005)
            bm.cancel_backup()

        _bm, _ui, done = self._run(started=cancel)
        self.assertEqual(done, [False])
        self.assertEqual(self._order("copy"), [])
        self.assertFalse(os.path.exists(os.path.join(self.dir, "sdb")))

    def test_falls_back_with_a_reason(self):
        with patch("backup_manager.reason_to_back_up_in_sequence", return_value="low_memory"):
            _bm, ui, done = self._run()
        self.assertEqual(done, [True])
        self.assertEqual(self.most["copy"], 1)
        self.assertIn("not enough memory", ui.summaries[-1])

    def test_progress_is_weighted_by_size(self):
        ui = _RecordingUi()
        board = backup_manager._SimultaneousStatusBoard(ui, [300, 100], ThreadOutputRouter())
        board.set_fraction(0, 1.0)
        self.assertAlmostEqual(ui.fractions[-1], 0.75)
        board.set_fraction(1, 1.0)
        self.assertAlmostEqual(ui.fractions[-1], 1.0)
        board = backup_manager._SimultaneousStatusBoard(ui, [300, 0], ThreadOutputRouter())
        board.set_fraction(0, 1.0)
        self.assertAlmostEqual(ui.fractions[-1], 0.5)

    def test_partclone_log_file_is_not_shared(self):
        bm = BackupManager(_RecordingUi(), "test")
        bm.selected_drive_key = "/dev/nvme0n1"
        self.assertEqual(bm._partclone_logfile(), "/var/log/partclone.log")
        bm._group = backup_manager._SimultaneousGroup(2)
        self.assertEqual(bm._partclone_logfile(), "/var/log/partclone.nvme0n1.log")


if __name__ == "__main__":
    unittest.main()
