#!/usr/bin/env python3
# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-12-24 (Community Fork, v2.4.5) (GPL-3.0-or-later).
# ----------------------------------------------------------------------
"""SeekZilla v2.4.5: exact command output in the backup folder, and the partclone patch in the build."""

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


if __name__ == "__main__":
    unittest.main()
