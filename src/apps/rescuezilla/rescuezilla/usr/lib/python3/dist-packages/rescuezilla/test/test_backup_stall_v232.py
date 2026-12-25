# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-12-04 (Community Fork): SeekZilla v2.3.2 regression tests for
#   the "full backup stuck at 44%" report: partclone killed by SIGKILL after
#   a complete stream, the partition loop must go on; exit-status texts;
#   compact partclone stderr; stall watchdog + diagnostics; log flushing;
#   no global sync for unmounted source partitions (GPL-3.0-or-later).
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
import os
import random
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from unittest import mock

import backup_diagnostics as bd
import backup_manager
from backup_manager import BackupManager, describe_pipeline_failure, explain_exit_status
from logger import Logger
from utility import Utility

M32 = 0xFFFFFFFF

# Prints partclone-like stderr, writes the source file as the image and, when
# the source path contains KILLME, kill -9's itself right after the final
# "Partclone successfully cloned" line (the user's nvme0n1p2 on 2026-12-04).
# SLEEP<n> in the path: stay silent for n/10 s before writing anything
# (partclone.btrfs prints nothing while it calculates the bitmap).
FAKE_PARTCLONE = r'''#!{python}
import os, re, signal, sys, time
args = sys.argv[1:]
src = args[args.index("--source") + 1]
m = re.search(r"SLEEP(\d+)", src)
err = sys.stderr
err.write("Partclone v0.3.47 http://partclone.org\n")
err.write("Starting to clone device (%s) to image (-)\n" % src)
err.write("Calculating bitmap... Please wait... \n")
err.flush()
if m:
    time.sleep(int(m.group(1)) / 10.0)
with open(src, "rb") as fh:
    data = fh.read()
for i in range(3):
    err.write("\n")
    err.write(" " * 80 + "\n")
    err.write("Elapsed: 00:00:0%d, Remaining: 00:00:00, Completed: %d.00%%, Rate:  22.05GB/min,\n" % (i, 33 * (i + 1)))
    err.write("\n")
    err.write(" " * 80 + "\n")
    err.write("Current block:  1, Total block:  2, Complete: %d.00%%\x1b[A\n" % (33 * (i + 1)))
    err.flush()
    if "TICK" in src:
        time.sleep(0.15)
sys.stdout.buffer.write(data)
sys.stdout.buffer.flush()
err.write("Total Time: 00:00:01, Ave. Rate:  22.05GB/min, 100.00% completed!\n")
err.write("Syncing... OK!\n")
err.write("Partclone successfully cloned the device (%s) to the image (-)\n" % src)
err.flush()
sys.stdout.buffer.close()
if "KILLME" in src:
    os.kill(os.getpid(), signal.SIGKILL)
err.write("Cloned successfully.\n")
'''


def build_ptcl(blocks, totalblock, block_size=4096, bpcs=64):
    used = sorted(blocks)
    head = struct.pack(
        "<16s14s4sH16sQQQQI",
        b"partclone-image\x00",
        b"0.3.47".ljust(14, b"\x00"),
        b"0002",
        0xC0DE,
        b"EXTFS".ljust(16, b"\x00"),
        totalblock * block_size,
        totalblock,
        len(used),
        len(used),
        block_size,
    )
    opts = struct.pack("<IHHHHIBB", 18, 2, 64, 0x20, 4, bpcs, 1, 0x01)
    hdr = head + opts
    hdr += struct.pack("<I", zlib.crc32(hdr) ^ M32)
    bm = bytearray((totalblock + 7) // 8)
    for b in used:
        bm[b >> 3] |= 1 << (b & 7)
    out = bytearray(hdr + bm)
    out += struct.pack("<I", zlib.crc32(bytes(bm)) ^ M32)
    for gi in range(0, len(used), bpcs):
        group = b"".join(blocks[b] for b in used[gi : gi + bpcs])
        out += group + struct.pack("<I", zlib.crc32(group) ^ M32)
    return bytes(out)


class _Ui:
    def __init__(self):
        self.errors = []
        self.status = []

    def __getattr__(self, name):
        def _noop(*args, **kwargs):
            return None

        return _noop

    def get_post_task_action(self):
        return "DO_NOTHING"

    def update_progress_status(self, message):
        self.status.append(message)

    def display_error_message(self, summary_message, heading=""):
        self.errors.append(summary_message)


class _ListLogger:
    def __init__(self):
        self.lines = []

    def write(self, text):
        self.lines.append(text)

    def flush(self):
        pass

    def text(self):
        return "".join(self.lines)


def _fake_diag_run(cmd, **kwargs):
    if cmd[0] == "dmesg":
        out = (
            "[Fri Dec  4 21:20:19 2026] python3 invoked oom-killer: gfp_mask=0x140dca\n"
            "[Fri Dec  4 21:20:19 2026] Out of memory: Killed process 4242 (partclone.ntfs)\n"
            + "".join("[Fri Dec  4 21:20:2%d 2026] noise %d\n" % (i % 10, i) for i in range(200))
        )
    else:
        out = "              total        used        free\nMem:          64000       63000         100\n"
    return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr=None)


@unittest.skipUnless(shutil.which("split"), "GNU split not installed")
class PartitionLoopAfterSigkillTest(unittest.TestCase):
    """B.6: partclone SIGKILLed after a complete stream -> the loop goes on."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self._td.name)
        bindir = os.path.join(self.root, "bin")
        os.makedirs(bindir)
        p = os.path.join(bindir, "partclone.ext4")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(FAKE_PARTCLONE.format(python=sys.executable))
        os.chmod(p, os.stat(p).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self._env = mock.patch.dict(
            os.environ,
            {
                "PATH": bindir + os.pathsep + os.environ.get("PATH", ""),
                "RESCUEZILLA_SEEKABLE_INDEX": "1",
            },
        )
        self._env.start()
        self.devdir = os.path.join(self.root, "dev")
        os.makedirs(self.devdir)
        self.dest = os.path.join(self.root, "dest")
        os.makedirs(self.dest)
        # Never sync/umount/findmnt the host from a unit test.
        self._umount = mock.patch.object(
            backup_manager.Utility, "umount_warn_on_busy", return_value=(True, "")
        )
        self.umount_mock = self._umount.start()
        self._diag = mock.patch.object(
            bd, "_run_capture", side_effect=lambda cmd, timeout=10.0, run=None: _fake_diag_run(cmd).stdout
        )
        self._diag.start()

    def tearDown(self):
        self._diag.stop()
        self._umount.stop()
        self._env.stop()
        self._td.cleanup()

    def _make_bm(self, names, seed=7):
        rng = random.Random(seed)
        tb = 1024
        parts = collections.OrderedDict()
        total = 0
        for name in names:
            blocks = {b: rng.randbytes(4096) for b in range(tb) if rng.random() < 0.6}
            path = os.path.join(self.devdir, name)
            with open(path, "wb") as fh:
                fh.write(build_ptcl(blocks, tb))
            parts[path] = {"filesystem": "ext4", "size": tb * 4096, "cumulative_bytes": total}
            total += tb * 4096
        bm = BackupManager(_Ui(), "test")
        bm.logger = _ListLogger()
        bm.dest_dir = self.dest
        bm.compression_dict = {"format": "zstd", "level": 1}
        bm.is_cloning = False
        bm.is_rescue = False
        bm.requested_stop = False
        bm.summary_message_lock = threading.Lock()
        bm.summary_message = ""
        bm.at_least_one_non_fatal_error = False
        bm.failed_partition_count = 0
        bm.succeeded_partition_count = 0
        bm.failed_partition_details = []
        bm.partitions_to_backup = parts
        bm.diff_base_dir = None
        bm.selected_drive_key = "/dev/sda"
        bm._reset_rzdiff_state()
        return bm, total

    def _image_files(self, name):
        return [f for f in os.listdir(self.dest) if f.split(".")[0].endswith(name)]

    def test_loop_continues_after_partclone_sigkill(self):
        bm, total = self._make_bm(["p1", "p2KILLME", "p3", "p4"])
        result = bm._backup_partitions(env=Utility.get_env_C_locale(), total_size=total)

        self.assertIsNone(result)  # the whole backup was NOT aborted
        self.assertEqual(bm.failed_partition_count, 1)
        self.assertEqual(bm.succeeded_partition_count, 3)
        for name in ("p1", "p3", "p4"):
            files = self._image_files(name)
            self.assertTrue(any("-ptcl-img.zst.aa" in f for f in files), (name, files))
            self.assertTrue(any(f.endswith(".rzidx") for f in os.listdir(self.dest) if name in f))
            self.assertTrue(any(f.endswith(".rzbhash") for f in os.listdir(self.dest) if name in f))
        self.assertEqual([f for f in os.listdir(self.dest) if "KILLME" in f], [])
        # All four partitions were visited (umount check per partition).
        self.assertEqual(self.umount_mock.call_count, 4)
        for call in self.umount_mock.call_args_list:
            self.assertTrue(call.kwargs.get("skip_if_not_mounted"))

        # Which partition failed, and why, in plain words.
        self.assertEqual(len(bm.failed_partition_details), 1)
        key, reason = bm.failed_partition_details[0]
        self.assertTrue(key.endswith("p2KILLME"))
        self.assertIn("partclone: killed by SIGKILL (signal 9)", reason)
        self.assertIn("out of memory", reason)
        self.assertIn("killed by SIGKILL", bm.summary_message)
        self.assertIn("1 partition(s) could not be saved", bm.summary_message)
        self.assertIn("The other partitions were saved.", bm.summary_message)

        log = bm.logger.text()
        self.assertIn("Pipeline exit status (" + key + "): partclone=killed by SIGKILL (signal 9)", log)
        self.assertIn("compressor=exit code 0", log)
        self.assertIn("SeekZilla diagnostics: partition " + key + " failed", log)
        self.assertIn("Out of memory: Killed process 4242 (partclone.ntfs)", log)
        self.assertIn("/proc/meminfo", log)
        self.assertIn("continuing with the next partition", log)
        # The error text no longer carries every progress line.
        self.assertEqual(len(bm.ui_manager.errors), 1)
        self.assertNotIn("Elapsed: 00:00:00", bm.ui_manager.errors[0])
        self.assertIn("Partclone successfully cloned the device", bm.ui_manager.errors[0])
        # The user saw what was happening while the pipeline finished.
        self.assertTrue(any("Finishing" in s for s in bm.ui_manager.status))
        self.assertTrue(any("Removing the incomplete image files" in s for s in bm.ui_manager.status))
        self.assertTrue(any("Calculating bitmap" in s for s in bm.ui_manager.status))

    def test_all_ok_has_no_failure_summary(self):
        bm, total = self._make_bm(["p1", "p2"])
        self.assertIsNone(bm._backup_partitions(env=Utility.get_env_C_locale(), total_size=total))
        self.assertEqual(bm.failed_partition_count, 0)
        self.assertEqual(bm.succeeded_partition_count, 2)
        self.assertNotIn("could not be saved", bm.summary_message)

    def test_all_failed_omits_other_partitions_saved(self):
        # A5: when every partition fails, do not say "The other partitions were saved."
        bm, total = self._make_bm(["p1KILLME"])
        self.assertIsNone(bm._backup_partitions(env=Utility.get_env_C_locale(), total_size=total))
        self.assertEqual(bm.failed_partition_count, 1)
        self.assertEqual(bm.succeeded_partition_count, 0)
        self.assertIn("1 partition(s) could not be saved", bm.summary_message)
        self.assertNotIn("The other partitions were saved", bm.summary_message)

    def test_watchdog_not_triggered_when_progress_keeps_arriving(self):
        # M12: steady partclone progress resets the watchdog, so no stall is reported
        # even when total elapsed time exceeds RESCUEZILLA_STALL_SECONDS.
        bm, total = self._make_bm(["p1TICK"])
        with mock.patch.dict(os.environ, {"RESCUEZILLA_STALL_SECONDS": "0.35"}):
            bm._start_watchdog()
            try:
                self.assertIsNone(
                    bm._backup_partitions(env=Utility.get_env_C_locale(), total_size=total)
                )
            finally:
                bm._stop_watchdog()
        self.assertNotIn("No backup progress for", bm.logger.text())
        self.assertEqual(bm.succeeded_partition_count, 1)

    def test_do_backup_stops_watchdog_on_exception(self):
        # M3: do_backup() must stop the watchdog in finally even on unexpected error.
        bm, _total = self._make_bm(["p1"])
        with mock.patch.object(bm, "_do_backup_inner", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                bm.do_backup()
        self.assertIsNone(bm._watchdog)
        alive = [t for t in threading.enumerate() if t.name == "seekzilla-watchdog"]
        self.assertEqual(alive, [])

    def test_flush_destination_writes_wiring(self):
        # M8: _do_backup_inner flushes destination writes when not cloning, skips when cloning.
        with open(backup_manager.__file__, encoding="utf-8") as fh:
            src = fh.read()
        inner = src[src.index("    def _do_backup_inner(") :]
        inner = inner[: inner.index("\n    def ", 10)]
        self.assertIn("if not self.is_cloning:", inner)
        self.assertIn("self._flush_destination_writes()", inner)
        # Also test _flush_destination_writes itself calls os.sync and logs elapsed time.
        bm, _total = self._make_bm(["p1"])
        with mock.patch("backup_manager.os.sync") as sync_mock:
            bm._flush_destination_writes()
        sync_mock.assert_called_once()
        self.assertIn("Flushed data to the destination drive in", bm.logger.text())

    def test_watchdog_reports_silent_partclone(self):
        # partclone prints nothing for 1.5 s (like partclone.btrfs computing its
        # bitmap): with a 0.3 s stall limit the watchdog must log diagnostics
        # with this process's thread stacks and tell the user.
        bm, total = self._make_bm(["p1SLEEP15"])
        with mock.patch.dict(os.environ, {"RESCUEZILLA_STALL_SECONDS": "0.3"}):
            bm._start_watchdog()
            try:
                self.assertIsNone(
                    bm._backup_partitions(env=Utility.get_env_C_locale(), total_size=total)
                )
            finally:
                bm._stop_watchdog()
        log = bm.logger.text()
        self.assertIn("No backup progress for", log)
        self.assertIn("SeekZilla diagnostics: no progress for", log)
        self.assertIn("-- SeekZilla threads --", log)
        self.assertIn("_pump_partclone_progress", log)  # where the worker was waiting
        self.assertIn("partclone.ext4", log)  # child process state listed
        self.assertTrue(any("No progress for" in s for s in bm.ui_manager.status))
        self.assertEqual(bm.succeeded_partition_count, 1)


class ExitStatusTextTest(unittest.TestCase):
    def test_describe(self):
        self.assertEqual(bd.describe_exit_status(-9), "killed by SIGKILL (signal 9)")
        self.assertEqual(bd.describe_exit_status(-15), "killed by SIGTERM (signal 15)")
        self.assertEqual(bd.describe_exit_status(0), "exit code 0")
        self.assertEqual(bd.describe_exit_status(1), "exit code 1")
        self.assertEqual(bd.describe_exit_status(141), "exit code 141 (= 128 + SIGPIPE)")
        self.assertEqual(bd.describe_exit_status(None), "still running / not waited for")
        self.assertEqual(bd.exit_signal_number(-9), signal.SIGKILL)
        self.assertEqual(bd.exit_signal_number(137), signal.SIGKILL)
        self.assertEqual(bd.exit_signal_number(42), 0)

    def test_explain_and_pipeline_lines(self):
        self.assertIn("ran out of memory", explain_exit_status(-9))
        self.assertIn("stopped reading", explain_exit_status(141))
        self.assertEqual(explain_exit_status(1), "")
        lines = describe_pipeline_failure([("partclone", -9), ("compressor", 0), ("split", 1)])
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("partclone: killed by SIGKILL (signal 9). "))
        self.assertEqual(lines[1], "split: exit code 1")


class PartcloneStderrRecorderTest(unittest.TestCase):
    def test_progress_spam_is_collapsed(self):
        r = bd.PartcloneStderrRecorder()
        r.add("Partclone v0.3.47 http://partclone.org\n")
        r.add("Device size:  801.4 GB = 195663871 Blocks\n")
        for i in range(5400):
            r.add("Elapsed: 00:%02d:00, Remaining: 00:00:00, Completed: 1.00%%,\n" % (i % 60))
            r.add("Current block:  %d, Total block:  195663871, Complete:  1.00%%\n" % i)
        r.add("Syncing... OK!\n")
        r.add("Partclone successfully cloned the device (/dev/nvme0n1p2) to the image (-)\n")
        text = r.text()
        self.assertLess(len(text), 2000)
        self.assertIn("Device size:", text)
        self.assertIn("Current block:  5399,", text)  # last progress kept
        self.assertNotIn("Current block:  5398,", text)
        self.assertTrue(text.rstrip().endswith("to the image (-)"))
        self.assertIn("[10798 progress lines omitted]", text)

    def test_real_partclone_format_with_blank_and_space_lines(self):
        # S1: real partclone emits blank lines, 80-space clearing lines, \r, and
        # \x1b[A between progress updates; header lines must be preserved and
        # progress lines must actually collapse.
        r = bd.PartcloneStderrRecorder()
        r.add("Partclone v0.3.47 http://partclone.org\n")
        r.add("Starting to clone device (/dev/nvme0n1p2) to image (-)\n")
        r.add("Reading Super Block\n")
        r.add("Calculating bitmap... Please wait... \n")
        r.add("\n")
        r.add(" " * 80 + "\n")
        r.add("Elapsed: 00:00:01, Remaining: 00:01:39, Completed:   1.00%\n")
        r.add(" " * 80 + "\n")
        r.add("Elapsed: 00:00:01, Remaining: 00:00:00, Completed: 100.00%\n")
        r.add("Total Time: 00:00:01, 100.00% completed!\n")
        r.add("done!\n")
        r.add("File system:  NTFS\n")
        r.add("Device size:  801.4 GB = 195663871 Blocks\n")
        r.add("Space in use: 657.7 GB = 160571843 Blocks\n")
        r.add("Free Space:   143.7 GB = 35092028 Blocks\n")
        r.add("Block size:   4096 Byte\n")
        for i in range(1000):
            r.add("\n")
            r.add(" " * 80 + "\n")
            r.add("\rElapsed: 00:%02d:00, Remaining: 00:00:00, Completed: 50.00%%,\n" % (i % 60))
            r.add("\n")
            r.add(" " * 80 + "\n")
            r.add("Current block:  %d, Total block:  195663871, Complete: 50.00%%\x1b[A\n" % i)
        r.add("Syncing... OK!\n")
        r.add("Partclone successfully cloned the device (/dev/nvme0n1p2) to the image (-)\n")
        text = r.text()
        self.assertGreater(r.dropped_progress_lines, 1900)
        self.assertIn("Partclone v0.3.47", text)
        self.assertIn("Calculating bitmap", text)
        self.assertIn("Device size:  801.4 GB", text)
        self.assertIn("Current block:  999,", text)
        self.assertNotIn("Current block:  998,", text)
        self.assertNotIn("\x1b[A", text)
        self.assertTrue(text.rstrip().endswith("to the image (-)"))

    def test_other_lines_are_bounded(self):
        r = bd.PartcloneStderrRecorder(max_lines=50)
        for i in range(500):
            r.add("message %d\n" % i)
        text = r.text()
        self.assertEqual(text.count("\n"), 50)
        self.assertIn("message 0\n", text)
        self.assertIn("message 499\n", text)

    def test_small_max_lines_and_progress_tail_boundaries(self):
        # Review #2: progress_tail > tail_limit (e.g. max_lines=1, progress_tail=3)
        # must never raise IndexError and must keep the latest progress line.
        r = bd.PartcloneStderrRecorder(max_lines=1, progress_tail=3)
        for i in range(6):
            r.add("Current block: %d, Total block: 10, Complete: 50.00%%\n" % i)
        text = r.text()
        self.assertIn("Current block: 5,", text)
        self.assertNotIn("Current block: 4,", text)
        self.assertEqual(r.dropped_progress_lines, 5)

        # progress_tail=0 drops all progress lines while preserving non-progress lines.
        r0 = bd.PartcloneStderrRecorder(max_lines=10, progress_tail=0)
        r0.add("Partclone v0.3.47\n")
        for i in range(5):
            r0.add("Elapsed: 00:00:0%d, Remaining: 00:00:00, Completed: 50.00%%\n" % i)
        r0.add("Syncing... OK!\n")
        t0 = r0.text()
        self.assertEqual(r0.dropped_progress_lines, 5)
        self.assertIn("Partclone v0.3.47", t0)
        self.assertIn("Syncing... OK!", t0)
        self.assertNotIn("Elapsed:", t0)

        # head_lines filled by progress lines must transition cleanly to _tail.
        rh = bd.PartcloneStderrRecorder(max_lines=6, progress_tail=2, head_lines=2)
        rh.add("header 0\n")
        rh.add("Current block: 0, Total block: 10, Complete: 10.00%%\n")
        rh.add("Current block: 1, Total block: 10, Complete: 20.00%%\n")
        rh.add("Current block: 2, Total block: 10, Complete: 30.00%%\n")
        rh.add("Current block: 3, Total block: 10, Complete: 40.00%%\n")
        rh.add("done\n")
        th = rh.text()
        self.assertIn("header 0\n", th)
        self.assertIn("Current block: 3,", th)
        self.assertTrue(th.rstrip().endswith("done"))


class ProgressWatchdogTest(unittest.TestCase):
    def test_fake_clock(self):
        now = [0.0]
        calls = []
        w = bd.ProgressWatchdog(
            lambda phase, idle: calls.append((phase, idle)),
            stall_seconds=60,
            max_reports=3,
            clock=lambda: now[0],
        )
        w.touch("waiting for sync")
        now[0] = 59
        self.assertFalse(w.check())
        now[0] = 61
        self.assertTrue(w.check())
        self.assertEqual(calls[-1], ("waiting for sync", 61))
        now[0] = 100
        self.assertFalse(w.check())  # not again before another full interval
        now[0] = 122
        self.assertTrue(w.check())
        w.touch()  # progress resets the stall
        now[0] = 150
        self.assertFalse(w.check())
        self.assertEqual(w.phase, "waiting for sync")
        now[0] = 200
        self.assertTrue(w.check())
        now[0] = 400
        self.assertFalse(w.check())  # max_reports reached
        self.assertEqual(len(calls), 3)

    def test_thread_fires_and_stops(self):
        fired = threading.Event()
        w = bd.ProgressWatchdog(lambda p, i: fired.set(), stall_seconds=0.1).start()
        try:
            self.assertTrue(fired.wait(3.0))
        finally:
            w.stop()

    def test_env_override(self):
        with mock.patch.dict(os.environ, {"RESCUEZILLA_STALL_SECONDS": "12"}):
            self.assertEqual(bd.stall_seconds_from_env(), 12.0)
        with mock.patch.dict(os.environ, {"RESCUEZILLA_STALL_SECONDS": "x"}):
            self.assertEqual(bd.stall_seconds_from_env(), bd.DEFAULT_STALL_SECONDS)


class DiagnosticsTest(unittest.TestCase):
    def test_snapshot_contents(self):
        text = bd.collect_system_diagnostics("unit", pids=[os.getpid()], run=_fake_diag_run)
        self.assertIn("SeekZilla diagnostics: unit", text)
        self.assertIn("-- /proc/meminfo --", text)
        self.assertIn("MemAvailable", text)
        self.assertIn("-- PSI (/proc/pressure) --", text)
        self.assertIn("-- processes in uninterruptible sleep (D) --", text)
        # OOM lines older than the tail are still kept.
        self.assertIn("Out of memory: Killed process 4242", text)
        self.assertIn("-- last 60 kernel messages --", text)
        self.assertIn("noise 199", text)
        self.assertNotIn("noise 100\n", text)
        self.assertIn("===== end of diagnostics =====", text)

    def test_missing_dmesg_and_timeout_do_not_raise(self):
        def boom(cmd, **kw):
            if cmd[0] == "dmesg":
                raise subprocess.TimeoutExpired(cmd, 10)
            raise FileNotFoundError(cmd[0])

        text = bd.collect_system_diagnostics("unit", run=boom)
        self.assertIn("timed out", text)
        self.assertIn("<free not found>", text)

    def test_d_state_process_skips_cmdline(self):
        # S2: reading /proc/<pid>/cmdline on a D-state process acquires mmap_lock
        # and can block indefinitely; _proc_state must skip cmdline for state D.
        def fake_read(path, limit=65536):
            if path == "/proc/99999/stat":
                return "99999 (partclone.ntfs) D 1 2 3"
            if path == "/proc/99999/status":
                return "Name:\tpartclone.ntfs\nVmRSS:\t   51200 kB\nVmHWM:\t   52000 kB\n"
            if path == "/proc/99999/wchan":
                return "blk_mq_get_tag"
            if path == "/proc/99999/stack":
                return "[<0>] blk_mq_get_tag+0x1/0x2\n"
            if path == "/proc/99999/cmdline":
                raise AssertionError("must not read cmdline for D-state process")
            return "<unreadable>"

        with mock.patch.object(bd, "_read_text", side_effect=fake_read):
            out = bd._proc_state(99999)
        self.assertIn("state=D", out)
        self.assertIn("wchan=blk_mq_get_tag", out)
        self.assertIn("<skipped: D state>", out)
        self.assertIn("blk_mq_get_tag+0x1/0x2", out)

    def test_collect_with_timeout_does_not_hang(self):
        # S2: if diagnostics collection stalls, the backup worker must continue
        # within the timeout and log a timeout note.
        release = threading.Event()
        with mock.patch.object(
            bd, "collect_system_diagnostics", side_effect=lambda *a, **kw: release.wait(10) and ""
        ):
            t0 = time.monotonic()
            out = bd.collect_system_diagnostics_with_timeout("hung", timeout=0.2)
            elapsed = time.monotonic() - t0
        release.set()
        self.assertLess(elapsed, 2.0)
        self.assertIn("timed out after 0.2s", out)
        self.assertIn("continuing backup", out)


class LoggerFlushTest(unittest.TestCase):
    def test_every_write_reaches_the_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "clonezilla-img")
            real_stdout = sys.stdout
            lg = Logger(path)
            try:
                lg.stdout = open(os.devnull, "w")
                lg.write("E" * 100000)
                lg.write("umount. Running: umount /dev/nvme0n1p3 \n")
                # Read through a second descriptor WITHOUT closing the logger:
                # v2.3 kept the last (< 8 KiB) lines inside the process.
                with open(path, encoding="utf-8") as fh:
                    self.assertTrue(fh.read().endswith("umount /dev/nvme0n1p3 \n"))
            finally:
                lg.stdout.close()
                lg.stdout = None
                lg.close()
                sys.stdout = real_stdout


class UmountSyncTest(unittest.TestCase):
    def test_is_mounted_states_and_errors(self):
        # M1 & M11: direct unit tests for Utility.is_mounted().
        cp = subprocess.CompletedProcess
        with mock.patch("utility.subprocess.run", return_value=cp([], 0, stdout="/dev/sda1\n", stderr="")):
            self.assertTrue(Utility.is_mounted("/dev/sda1"))
        with mock.patch("utility.subprocess.run", return_value=cp([], 1, stdout="", stderr="")):
            self.assertFalse(Utility.is_mounted("/dev/sda1"))
        with mock.patch("utility.subprocess.run", return_value=cp([], 1, stdout="/dev/sda1\n", stderr="")):
            self.assertTrue(Utility.is_mounted("/dev/sda1"))
        with mock.patch("utility.subprocess.run", side_effect=FileNotFoundError("findmnt")):
            self.assertTrue(Utility.is_mounted("/dev/sda1"))
        with mock.patch("utility.subprocess.run", side_effect=subprocess.TimeoutExpired(["findmnt"], 30)):
            self.assertTrue(Utility.is_mounted("/dev/sda1"))

    def test_not_mounted_source_skips_global_sync(self):
        with (
            mock.patch.object(Utility, "is_mounted", return_value=False),
            mock.patch("utility.os.sync", side_effect=AssertionError("global sync")),
            mock.patch.object(Utility, "run", side_effect=AssertionError("umount run")),
        ):
            self.assertEqual(
                Utility.umount_warn_on_busy("/dev/nvme0n1p3", skip_if_not_mounted=True),
                (True, ""),
            )

    def test_mounted_target_still_unmounted(self):
        done = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with (
            mock.patch.object(Utility, "is_mounted", return_value=True),
            mock.patch("utility.os.sync") as sync,
            mock.patch("utility.sleep"),
            mock.patch.object(Utility, "run", return_value=(done, "", "")) as run,
        ):
            ok, _msg = Utility.umount_warn_on_busy("/mnt/x", skip_if_not_mounted=True)
        self.assertTrue(ok)
        self.assertEqual(sync.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[1], ["umount", "/mnt/x"])

    def test_sync_with_timeout_does_not_wait_forever(self):
        release = threading.Event()
        with mock.patch("utility.os.sync", side_effect=lambda: release.wait(10)):
            t0 = time.monotonic()
            self.assertFalse(Utility.sync_with_timeout(0.2))
            self.assertLess(time.monotonic() - t0, 2.0)
        release.set()
        with mock.patch("utility.os.sync"):
            self.assertTrue(Utility.sync_with_timeout(2.0))

    def test_backup_manager_source_wiring(self):
        with open(backup_manager.__file__, encoding="utf-8") as fh:
            src = fh.read()
        loop = src[src.index("    def _backup_partitions(") :]
        loop = loop[: loop.index("\n    def ", 10)]
        self.assertIn("skip_if_not_mounted=True", loop)
        self.assertIn("if partition_result is not None:", loop)
        boot = src[src.index("    def is_partition_windows_boot_reserved(") :]
        boot = boot[: boot.index("\n    def ", 10)]
        self.assertEqual(boot.count("max_sync_seconds=sync_seconds"), 3)
        self.assertIn("BOOT_RESERVED_CHECK_SYNC_SECONDS", boot)
        self.assertNotIn("hack_sync_and_sleep()", boot)


if __name__ == "__main__":
    unittest.main()
