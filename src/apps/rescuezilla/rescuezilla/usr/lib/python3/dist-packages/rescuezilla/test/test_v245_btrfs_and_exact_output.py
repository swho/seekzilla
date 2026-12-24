#!/usr/bin/env python3
# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-12-24 (Community Fork, v2.4.5) (GPL-3.0-or-later).
# ----------------------------------------------------------------------
"""SeekZilla v2.4.5: exact command output in the backup folder, the partclone patch in the build, growing Btrfs."""

import os
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PKG_DIR)
sys.path.insert(0, os.path.dirname(PKG_DIR))

import backup_manager  # noqa: E402
from utility import Utility  # noqa: E402
from wizard_state import RESCUEZILLA_MOUNT_TMP_DIR  # noqa: E402

BAD_UTF8 = b"Boot0002* \xff\xa6Windows Boot Manager\tname=\xed\xa1\xa6\n"


def printf_cmd(data):
    return ["printf", "".join("\\%03o" % b for b in data)]


def make_manager():
    bm = backup_manager.BackupManager.__new__(backup_manager.BackupManager)
    bm.requested_stop = False
    bm.proc = {}
    bm._proc_lock = threading.RLock()
    bm._pgroup_pids = set()
    bm._touch_progress = lambda *args, **kwargs: None
    return bm


class RunCancellableExactOutputTest(unittest.TestCase):
    """_run_cancellable() replaces Utility.run() during a backup, so it needs the same byte handling."""

    def run_cmd(self, cmd, **kwargs):
        with mock.patch("builtins.print"):
            return make_manager()._run_cancellable("x", cmd, use_c_locale=True, **kwargs)

    def test_file_gets_the_exact_bytes_and_text_is_replaced(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "efi-nvram.dat")
            Path(path).write_bytes(b"header\n")
            process, _, fail_description = self.run_cmd(printf_cmd(BAD_UTF8), output_filepath=path)
            self.assertEqual(0, process.returncode)
            self.assertEqual(b"header\n" + BAD_UTF8, Path(path).read_bytes())
        self.assertEqual(BAD_UTF8, process.stdout_bytes)
        self.assertIn("\N{REPLACEMENT CHARACTER}", process.stdout)
        self.assertIn("Windows Boot Manager", process.stdout)
        self.assertIsInstance(fail_description, str)

    def test_failing_command_with_invalid_stderr(self):
        process, _, fail_description = self.run_cmd(["sh", "-c", "printf 'bad \\377 name' >&2; exit 3"])
        self.assertEqual(3, process.returncode)
        self.assertIn("bad \N{REPLACEMENT CHARACTER} name", process.stderr)
        self.assertIn("bad \N{REPLACEMENT CHARACTER} name", fail_description)


class PipelineTextTest(unittest.TestCase):
    def test_partclone_message_with_invalid_utf8_does_not_raise(self):
        with tempfile.TemporaryFile() as comp_err, tempfile.TemporaryFile() as split_err:
            procs = backup_manager.spawn_backup_pipeline(
                ["sh", "-c", "printf 'open \\377 failed\\n' >&2; printf data"],
                ["cat"],
                ["sh", "-c", "cat > /dev/null"],
                dict(os.environ),
                comp_err,
                split_err,
            )
            text = procs[0].stderr.read()
            for p in procs:
                self.assertEqual(0, p.wait(timeout=10))
            procs[0].stderr.close()
        self.assertEqual("open \N{REPLACEMENT CHARACTER} failed\n", text)


def repo_root():
    for parent in Path(PKG_DIR).parents:
        if (parent / "Makefile").is_file() and (parent / "src" / "third-party").is_dir():
            return parent
    return None


@unittest.skipIf(repo_root() is None, "not running from the source tree")
class PartclonePatchTest(unittest.TestCase):
    def setUp(self):
        self.patches = sorted((repo_root() / "src/third-party/patches/partclone-latest").glob("*.patch"))

    def test_only_the_btrfs_code_is_patched(self):
        # Any other file could change the images of other file systems, and with them the match with existing bases.
        self.assertTrue(self.patches)
        for patch in self.patches:
            changed = re.findall(r"^\+\+\+ b/(\S+)", patch.read_text(encoding="utf-8"), re.M)
            self.assertEqual(["src/btrfsclone.c"], changed, patch.name)

    def test_build_applies_the_patches_before_compiling(self):
        makefile = (repo_root() / "Makefile").read_text(encoding="utf-8")
        recipe = makefile[makefile.index("\npartclone-latest:\n") :]
        recipe = recipe[: recipe.index("\npartclone-utils:")]
        self.assertIn("src/third-party/patches/partclone-latest/*.patch", makefile)
        self.assertIn('test -n "$(PARTCLONE_LATEST_PATCHES)"', recipe)
        self.assertLess(recipe.index("rsync "), recipe.index("--forward --fuzz=0"))
        self.assertLess(recipe.index("--forward --fuzz=0"), recipe.index("autoreconf"))
        self.assertRegex(makefile, r"PARTCLONE_PKG_VERSION=0\.3\.47\+seekzilla\d+\n")


class GrowRestoredBtrfsTest(unittest.TestCase):
    """The resize step after a restore: one umount, and no mount of a file system on several devices."""

    def grow(self, num_devices, failing=()):
        ran = []

        def run(description, cmd, use_c_locale, logger=None, **kwargs):
            ran.append(cmd)
            return mock.Mock(returncode=int(cmd[0] in failing)), " ".join(cmd), cmd[0] + " failed"

        with tempfile.TemporaryDirectory() as d:
            device = os.path.join(d, "partition")
            super_block = bytearray(0x1000)
            super_block[0x40:0x48] = b"_BHRfS_M"
            super_block[0x88:0x90] = num_devices.to_bytes(8, "little")
            Path(device).write_bytes(bytes(0x10000) + super_block)
            with (
                mock.patch.object(Utility, "run", side_effect=run),
                mock.patch.object(Utility, "umount_warn_on_busy", return_value=(True, "")),
                mock.patch("utility.shutil.which", return_value="/bin/true"),
                mock.patch("utility.os.path.exists", return_value=True),
            ):
                return Utility.grow_filesystems("btrfs", device, mock.Mock()), ran, device

    def test_mounts_resizes_and_unmounts_once(self):
        result, ran, device = self.grow(1)
        self.assertEqual((True, ""), result)
        self.assertEqual(
            [
                ["mount", "-t", "btrfs", device, RESCUEZILLA_MOUNT_TMP_DIR],
                ["btrfs", "filesystem", "resize", "max", RESCUEZILLA_MOUNT_TMP_DIR],
                ["umount", RESCUEZILLA_MOUNT_TMP_DIR],
            ],
            ran,
        )

    def test_failed_resize_is_reported_after_the_umount(self):
        result, ran, _ = self.grow(1, failing=("btrfs",))
        self.assertEqual((False, "btrfs failed"), result)
        self.assertEqual(["umount", RESCUEZILLA_MOUNT_TMP_DIR], ran[-1])

    def test_failed_umount_is_reported(self):
        self.assertEqual((False, "umount failed"), self.grow(1, failing=("umount",))[0])

    def test_member_of_a_file_system_on_several_devices_is_not_mounted(self):
        result, ran, _ = self.grow(2)
        self.assertEqual((True, ""), result)
        self.assertEqual([], ran)

    def test_other_content_has_no_btrfs_devices(self):
        with tempfile.TemporaryDirectory() as d:
            for name, content in (("empty", b""), ("zeros", bytes(0x11000))):
                path = os.path.join(d, name)
                Path(path).write_bytes(content)
                self.assertEqual(0, Utility.query_btrfs_num_devices(path))
            self.assertEqual(0, Utility.query_btrfs_num_devices(os.path.join(d, "missing")))


if __name__ == "__main__":
    unittest.main()
