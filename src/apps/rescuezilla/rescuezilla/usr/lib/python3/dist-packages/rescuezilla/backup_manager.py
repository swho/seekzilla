# ----------------------------------------------------------------------
#   Copyright (C) 2012 RedoBackup.org
#   Copyright (C) 2003-2025 Steven Shiau <steven _at_ clonezilla org>
#   Copyright (C) 2019-2025 Rescuezilla.com <rescuezilla@gmail.com>
#   Modified 2026-11-25 (Community Fork): Added seekable multi-frame
#   compression and Info-seekidx-<part>.rzidx generation during backup
#   (GPL-3.0-or-later).
#   Modified 2026-11-27 (Community Fork): Added multi-disk sequential batch
#   backup with per-disk destination folder naming (GPL-3.0-or-later).
#   Modified 2026-11-28 (Community Fork): seekable_compressor telemetry
#   logging, os-prober cancel cleanup ordering (SIGKILL before lazy umount),
#   and testable 3-process pipeline spawn helper (GPL-3.0-or-later).
#   Modified 2026-11-28 (Community Fork): SeekZilla Phase 3 `.rzbhash`
#   generation during full backups, differential (rzdiff) backup mode with
#   automatic full-backup fallback and Info-rzdiff-manifest.json
#   (GPL-3.0-or-later).
#   Modified 2026-12-04 (Community Fork, v2.3.2): a failed partition never
#   stops the remaining partitions (loop extracted to _backup_partitions),
#   exit status / signal names and likely causes in the summary, system
#   diagnostics (dmesg, memory, PSI, process states) in clonezilla-img on
#   failure or when no progress is made for several minutes, visible
#   "what is happening now" status, no global sync for unmounted source
#   partitions (GPL-3.0-or-later).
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
import glob
import hashlib
import json
import os
import pprint
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime
from time import sleep
import re
from typing import Any, Dict, List, Tuple

from ui_manager import UiManager
from free_space import is_no_space_error
from logger import Logger, ThreadOutputRouter
from backup_diagnostics import (
    PartcloneStderrRecorder,
    ProgressWatchdog,
    collect_system_diagnostics_with_timeout,
    describe_exit_status,
    exit_signal_number,
    stall_seconds_from_env,
)
from parser.combined_drive_state import CombinedDriveState
from parser.lvm import Lvm
from parser.partclone import Partclone
from parser.parted import Parted
from parser.proc_mdstat import ProcMdstat
from parser.sfdisk import Sfdisk
from parser.swappt import Swappt
from utility import Utility, _, join_sentences


def normalize_drive_key(drive_key: str) -> str:
    """Normalize a Linux block device specifier to canonical '/dev/...' form."""
    raw = str(drive_key).strip()
    if not raw:
        raise ValueError("Drive key must not be empty")
    if not raw.startswith("/"):
        raw = "/dev/" + raw
    return os.path.normpath(raw)


def sanitize_drive_suffix(drive_key: str) -> str:
    """Return a clean filename-safe short device name (e.g. '/dev/nvme0n1' -> 'nvme0n1')."""
    short = re.sub(r"^/dev/", "", str(drive_key).strip())
    short = re.sub(r"[^A-Za-z0-9._-]+", "_", short).strip("._-")
    return short or "disk"


def compute_backup_dest_dirs(
    base_dest_dir: str, selected_drive_keys
) -> collections.OrderedDict:
    """Compute per-drive backup destination folder paths.

    - Single selected drive: keeps exact base_dest_dir (100% identical to upstream).
    - Multiple selected drives: appends '-<short_drive_name>' to base_dest_dir for each drive,
      producing standalone upstream-compatible Rescuezilla/Clonezilla backup folders.
    - Duplicate drives (including unnormalized aliases like '/dev/sda' and 'sda') raise ValueError.
    """
    keys = (
        [selected_drive_keys]
        if isinstance(selected_drive_keys, str)
        else list(selected_drive_keys)
    )
    seen_norm = set()
    for dk in keys:
        norm = normalize_drive_key(dk)
        if norm in seen_norm:
            raise ValueError(f"Duplicate source drive specified: {dk} ({norm})")
        seen_norm.add(norm)

    result = collections.OrderedDict()
    if len(keys) <= 1:
        for dk in keys:
            result[dk] = base_dest_dir
        return result

    clean_base = (
        base_dest_dir.rstrip(os.sep) if base_dest_dir != os.sep else base_dest_dir
    )
    used = set()
    for dk in keys:
        suffix = sanitize_drive_suffix(dk)
        candidate = f"{clean_base}-{suffix}"
        if candidate in used:
            n = 2
            while f"{candidate}-{n}" in used:
                n += 1
            candidate = f"{candidate}-{n}"
        used.add(candidate)
        result[dk] = candidate
    return result


def prepare_cli_backup_jobs(
    drive_state: Dict[str, Any], raw_sources, raw_partitions, destination: str
):
    """Validate and normalize CLI backup sources/partitions into backup_jobs tuples.

    Returns a list of (drive_key, partitions_to_backup, dest_dir) tuples.
    Raises ValueError before any directory is created if sources are duplicated/unknown
    or if explicit --partitions cannot be cleanly mapped to the selected drives.
    """
    src_list = [raw_sources] if isinstance(raw_sources, str) else list(raw_sources)
    if not src_list:
        raise ValueError("At least one source drive must be specified.")
    norm_sources = [normalize_drive_key(dk) for dk in src_list]
    # Validates uniqueness across normalized names and builds per-drive destination paths.
    dest_dirs = compute_backup_dest_dirs(destination, norm_sources)

    for dk in norm_sources:
        if dk not in drive_state:
            raise ValueError(f"Source drive not found in system drive list: {dk}")
        if "partitions" not in drive_state[dk]:
            raise ValueError(f"Source drive {dk} has no partition table or filesystem.")

    is_all = raw_partitions == "all" or (
        isinstance(raw_partitions, list)
        and (len(raw_partitions) == 0 or "all" in raw_partitions)
    )
    if is_all:
        return [(dk, ["all"], dest_dirs[dk]) for dk in norm_sources]

    req_parts = (
        [raw_partitions] if isinstance(raw_partitions, str) else list(raw_partitions)
    )
    norm_req_parts = [normalize_drive_key(p) for p in req_parts]
    matched_req = set()
    jobs = []
    for dk in norm_sources:
        drive_parts = drive_state[dk]["partitions"]
        selected_parts = collections.OrderedDict()
        for pk in norm_req_parts:
            if pk in drive_parts:
                part_entry = dict(drive_parts[pk])
                part_entry["description"] = (
                    CombinedDriveState.flatten_partition_description(
                        drive_state, dk, pk
                    )
                )
                selected_parts[pk] = part_entry
                matched_req.add(pk)
        if not selected_parts:
            raise ValueError(
                f"No requested partitions {norm_req_parts} belong to selected source drive {dk}. "
                "Use --partitions all for multi-drive backups or specify partitions for every selected drive."
            )
        jobs.append((dk, selected_parts, dest_dirs[dk]))

    unmatched = [p for p in norm_req_parts if p not in matched_req]
    if unmatched:
        raise ValueError(
            f"Requested partition(s) not found on selected source drive(s): {', '.join(unmatched)}"
        )
    return jobs


# SeekZilla v2.4.6: "Back up these drives at the same time". All drives write to
# the same destination, so more than two do not help.
MAX_DRIVES_AT_ONCE = 2
# Below this much available memory the drives are saved one after the other.
SIMULTANEOUS_MIN_MEMORY_BYTES = 2 * 1024**3

SEQUENTIAL_REASON_SAME_DISK = "same_disk"
SEQUENTIAL_REASON_LOW_MEMORY = "low_memory"

# The Windows boot partition check mounts every drive's partition on one folder.
_NTFS_CHECK_MOUNT_LOCK = threading.Lock()


def physical_disks(device_node: str, sys_class_block: str = "/sys/class/block") -> set:
    """Kernel names of the disk(s) that hold a drive, partition, RAID or LVM volume."""

    def _walk(name, depth):
        directory = os.path.realpath(os.path.join(sys_class_block, name))
        try:
            slaves = sorted(os.listdir(os.path.join(directory, "slaves")))
        except OSError:
            slaves = []
        if slaves and depth < 8:
            found = set()
            for slave in slaves:
                found |= _walk(slave, depth + 1)
            return found
        if os.path.exists(os.path.join(directory, "partition")):
            return {os.path.basename(os.path.dirname(directory))}
        return {name}

    return _walk(os.path.basename(os.path.realpath(device_node)), 0)


def reason_to_back_up_in_sequence(jobs, find_disks=physical_disks, available_memory=None):
    """Why these drives must not be read at the same time ("" = they can be)."""
    seen = set()
    for drive_key, partitions, _dest_dir in jobs:
        disks = set(find_disks(drive_key))
        for partition_key in partitions or ():
            if str(partition_key).startswith("/dev/"):
                disks |= set(find_disks(partition_key))
        if seen & disks:
            return SEQUENTIAL_REASON_SAME_DISK
        seen |= disks
    if available_memory is None:
        from seekable_compressor import _get_available_memory_bytes

        available_memory = _get_available_memory_bytes()
    if available_memory is not None and available_memory < SIMULTANEOUS_MIN_MEMORY_BYTES:
        return SEQUENTIAL_REASON_LOW_MEMORY
    return ""


class _SimultaneousGroup:
    """Order of work of the drives that are backed up at the same time.

    1. The drive information (partition tables, os-prober, LVM, ...) is saved
       for one drive after the other: os-prober mounts partitions of EVERY
       drive, so nothing may be copied before the last drive is done with it.
    2. Then the partitions are copied, at most MAX_DRIVES_AT_ONCE drives at a time.
    """

    def __init__(self, total_drives: int, max_copying: int = MAX_DRIVES_AT_ONCE):
        self._condition = threading.Condition()
        self._total = total_drives
        self._max_copying = max(1, max_copying)
        self._information_saved = set()
        self._copying = set()

    def _wait(self, is_ready, tick, on_ready=None):
        while True:
            tick()
            with self._condition:
                if is_ready():
                    if on_ready is not None:
                        on_ready()
                    return
                self._condition.wait(timeout=0.5)

    def wait_for_turn(self, index: int, tick):
        self._wait(lambda: self._information_saved.issuperset(range(index)), tick)

    def start_copying(self, index: int, tick):
        with self._condition:
            self._information_saved.add(index)
            self._condition.notify_all()
        self._wait(
            lambda: len(self._information_saved) == self._total
            and len(self._copying) < self._max_copying,
            tick,
            on_ready=lambda: self._copying.add(index),
        )

    def finished(self, index: int):
        """Must be called however the backup of the drive ended."""
        with self._condition:
            self._information_saved.add(index)
            self._copying.discard(index)
            self._condition.notify_all()


class _SimultaneousStatusBoard:
    """Combines the progress of several drives into one bar and one text."""

    def __init__(self, real_ui: UiManager, weights, router: ThreadOutputRouter):
        self._real_ui = real_ui
        # The text of all drives must not end up in the log of one drive.
        self._router = router
        weights = [float(w) if w and w > 0 else 0.0 for w in weights]
        if not all(weights):
            weights = [1.0] * len(weights)
        self._weights = [w / sum(weights) for w in weights]
        self._fractions = [0.0] * len(weights)
        self._texts = [""] * len(weights)
        self._lock = threading.Lock()

    def set_fraction(self, index: int, fraction: float):
        with self._lock, self._router.not_logged():
            self._fractions[index] = fraction
            overall = sum(w * f for w, f in zip(self._weights, self._fractions))
            self._real_ui.update_progress_bar(fraction=min(1.0, overall))

    def set_text(self, index: int, text: str):
        # One block per drive, without the blank lines a single drive uses.
        text = "\n".join(line for line in text.splitlines() if line.strip())
        with self._lock, self._router.not_logged():
            if self._texts[index] == text:
                return
            self._texts[index] = text
            self._real_ui.update_progress_status(
                message="\n\n".join(t for t in self._texts if t)
            )


class _BatchDriveUiProxy:
    """Per-drive UiManager proxy used during multi-disk sequential backup.

    Scales progress across all drives, prefixes status messages with '[i/N: drive]',
    and captures per-drive completion/errors synchronously without advancing wizard
    tabs, unmounting /mnt/backup, or scheduling shutdown mid-batch.
    """

    def __init__(
        self, real_ui: UiManager, drive_index: int, total_drives: int, drive_key: str
    ):
        self._real_ui = real_ui
        self._drive_index = drive_index
        self._total_drives = max(1, total_drives)
        self._drive_key = drive_key
        self._short_drive = sanitize_drive_suffix(drive_key)
        self._prefix = f"[{drive_index + 1}/{self._total_drives} {self._short_drive}] "
        self.logger = None
        self.succeeded = None
        self.message = ""
        self.error_messages = []

    def set_logger(self, logger):
        self.logger = logger
        self._real_ui.set_logger(logger)

    def update_progress_bar(self, fraction: float):
        clamped = max(0.0, min(1.0, float(fraction)))
        overall = (self._drive_index + clamped) / self._total_drives
        self._real_ui.update_progress_bar(fraction=overall)

    def update_progress_status(self, message: str):
        prefixed = self._prefix + message if message else ""
        self._real_ui.update_progress_status(message=prefixed)

    def get_post_task_action(self) -> str:
        return "DO_NOTHING"

    def update_main_statusbar(self, message: str):
        prefixed = self._prefix + message if message else ""
        self._real_ui.update_main_statusbar(message=prefixed)

    def display_status(self, msg1: str, msg2: str):
        self._real_ui.display_status(msg1=self._prefix + msg1, msg2=msg2)

    def remove_all_main_statusbar(self, context_id: str):
        # Keep statusbar active until entire batch completes.
        return

    def display_error_message(self, summary_message: str, heading: str = ""):
        text = f"{heading}\n{summary_message}".strip() if heading else summary_message
        self.error_messages.append(text)
        if self.logger is not None:
            self.logger.write(text)
        else:
            print(text)

    def completed_operation(self, callable_fn, succeeded: bool, message: str):
        # Record per-drive completion without triggering GUI tab transition or umount.
        self.succeeded = succeeded
        self.message = message or ""
        return succeeded, self.message

    def _on_operation_completed_callback(self, is_success):
        pass

    def escape_text(self, input: str) -> str:
        return self._real_ui.escape_text(input=input)

    def display_summary_text(self, text_to_display):
        # Deferred to final consolidated multi-drive summary page.
        return


class _SimultaneousDriveUiProxy(_BatchDriveUiProxy):
    """UiManager of one drive while several are backed up at the same time.

    Everything shown goes through the shared status board, and is written only
    to the log of its own drive.
    """

    def __init__(self, board: _SimultaneousStatusBoard, **kwargs):
        super().__init__(**kwargs)
        self._board = board

    def _log_text(self, message: str):
        logger = self.logger
        if logger is not None and message:
            logger.write(message + "\n")

    def set_logger(self, logger):
        self.logger = logger

    def update_progress_bar(self, fraction: float):
        clamped = max(0.0, min(1.0, float(fraction)))
        self._log_text("Progress of this drive: %.4f" % clamped)
        self._board.set_fraction(self._drive_index, clamped)

    def update_progress_status(self, message: str):
        # An empty message only clears the line before the next step.
        if message.strip():
            self._log_text(message.rstrip())
            self._board.set_text(self._drive_index, self._prefix + message)

    def display_status(self, msg1: str, msg2: str):
        self.update_progress_status(message=msg1 + (("\n" + msg2) if msg2 else ""))


class _BackupCancelledError(Exception):
    """Internal control-flow signal raised when user cancels during a metadata command."""


SEEKABLE_COMPRESSOR_STATS_PREFIX = "[seekable_compressor]"

# v2.3.2: the read-only mount used to detect a Windows boot-reserved NTFS
# partition does not need the destination drive's dirty data to be flushed;
# wait at most this long for the (global) sync around that mount/umount.
BOOT_RESERVED_CHECK_SYNC_SECONDS = 30
# v2.4.6: while another drive is copied at the same time, that sync would only
# wait for the data of the other drive.
SIMULTANEOUS_CHECK_SYNC_SECONDS = 1
# Windows Boot Reserved partitions ("System Reserved" / "Recovery") are small;
# never spend time mounting/unmounting huge (>10 GiB) NTFS data/OS partitions
# just to look for /Boot/bootmgr/BOOTSECT.BAK.
NTFS_BOOT_RESERVED_MAX_BYTES = 10 * 1024 * 1024 * 1024


def _is_listed_in_proc_mounts(path: str) -> bool:
    """True if `path` is a mountpoint in /proc/self/mounts (no stat(), so it also
    detects dead FUSE mounts where lstat() fails with ENOTCONN)."""
    target = os.path.normpath(path)
    try:
        with open("/proc/self/mounts", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                fields = line.split()
                if len(fields) >= 2:
                    # /proc/mounts octal-escapes spaces etc. (e.g. "\040")
                    mnt = re.sub(
                        r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[1]
                    )
                    if os.path.normpath(mnt) == target:
                        return True
    except OSError:
        return False
    return False


def extract_seekable_compressor_stats(stderr_text: str) -> List[str]:
    """Return the `[seekable_compressor] ...` telemetry lines found in stderr text."""
    if not stderr_text:
        return []
    return [
        line.strip()
        for line in stderr_text.splitlines()
        if line.strip().startswith(SEEKABLE_COMPRESSOR_STATS_PREFIX)
    ]


def strip_seekable_compressor_stats(stderr_text: str) -> str:
    """Remove benign `[seekable_compressor]` telemetry lines from stderr text."""
    if not stderr_text:
        return ""
    kept = [
        line
        for line in stderr_text.splitlines()
        if not line.strip().startswith(SEEKABLE_COMPRESSOR_STATS_PREFIX)
    ]
    return "\n".join(kept).strip()


def explain_exit_status(returncode) -> str:
    """Plain-language likely cause for a failed pipeline process ("" if none)."""
    sig = exit_signal_number(returncode)
    if sig == signal.SIGKILL:
        return _(
            "It was forcibly stopped (SIGKILL) by the system or by another program. "
            "The most common cause is that the computer ran out of memory. "
            "The system messages and memory usage recorded at that moment are in the log file clonezilla-img."
        )
    if sig == signal.SIGPIPE:
        return _(
            "The next program in the chain stopped reading its output early; see the other programs' messages."
        )
    if sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        return _("It was asked to stop.")
    if sig in (signal.SIGSEGV, signal.SIGBUS, signal.SIGABRT, signal.SIGILL, signal.SIGFPE):
        return _("The program crashed.")
    return ""


def describe_pipeline_failure(named_returncodes) -> List[str]:
    """One line per failed process: 'partclone: killed by SIGKILL (signal 9). <cause>'."""
    lines = []
    for name, rc in named_returncodes:
        if rc is None or rc == 0:
            continue
        line = name + ": " + describe_exit_status(rc)
        cause = explain_exit_status(rc)
        if cause:
            line += ". " + cause
        lines.append(line)
    return lines


def no_space_reason_text() -> str:
    return _(
        "The destination drive is full. Free some space on it (for example delete an older differential point on Step 4) and back up again."
    )


def spawn_backup_pipeline(
    partclone_cmd_list,
    compression_cmd_list,
    split_cmd_list,
    env,
    comp_stderr_file,
    split_stderr_file,
):
    """Spawn `partclone | compressor | split` and return (p_partclone, p_comp, p_split).

    The parent's copies of each intermediate stdout pipe are closed immediately
    after the downstream process is spawned, so an upstream writer receives
    SIGPIPE/EPIPE (instead of deadlocking) if a downstream process exits early
    (e.g. compressor crash or `split` hitting a full disk). On any spawn
    failure, already-started processes are terminated and their pipes closed.
    """
    p_partclone = None
    p_comp = None
    p_split = None
    try:
        p_partclone = subprocess.Popen(
            partclone_cmd_list,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            encoding="utf-8",
            errors="replace",
        )
        p_comp = subprocess.Popen(
            compression_cmd_list,
            stdin=p_partclone.stdout,
            stdout=subprocess.PIPE,
            stderr=comp_stderr_file,
            env=env,
            encoding="utf-8",
            errors="replace",
        )
        # Close parent's copy of p_partclone.stdout immediately so p_partclone
        # receives SIGPIPE instead of deadlocking if p_comp exits early!
        p_partclone.stdout.close()
        p_split = subprocess.Popen(
            split_cmd_list,
            stdin=p_comp.stdout,
            stdout=subprocess.DEVNULL,
            stderr=split_stderr_file,
            env=env,
            encoding="utf-8",
            errors="replace",
        )
        # Close parent's copy of p_comp.stdout immediately so p_comp receives
        # SIGPIPE instead of deadlocking if p_split exits early (e.g. disk full)!
        p_comp.stdout.close()
    except Exception:
        for spawned in (p_split, p_comp, p_partclone):
            if spawned is not None:
                try:
                    if spawned.poll() is None:
                        spawned.terminate()
                        spawned.wait(timeout=3.0)
                except Exception:
                    try:
                        spawned.kill()
                        spawned.wait(timeout=2.0)
                    except Exception:
                        pass
                for pipe in (spawned.stdout, spawned.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except Exception:
                            pass
        raise
    return p_partclone, p_comp, p_split


# ----------------------------------------------------------------------
# SeekZilla Phase 3: differential (rzdiff) backup helpers
# ----------------------------------------------------------------------

SEEKABLE_DIFF_STATS_PREFIX = "[seekable_diff]"
# diff_writer.py exit code: new partition is incompatible with the base
# (geometry / filesystem / .rzbhash); nothing was written, do a full backup.
RZDIFF_EXIT_FALLBACK_FULL = 42

# Manifest "reason" values for partitions saved as full images in diff mode.
RZDIFF_REASON_FALLBACK = "fallback_incompatible_base"
RZDIFF_REASON_DD = "non_partclone_dd"
RZDIFF_REASON_COMPRESSION = "unsupported_compression"
RZDIFF_REASON_MISSING_BHASH = "missing_base_bhash"
RZDIFF_REASON_INVALID_BHASH = "invalid_base_bhash"
RZDIFF_REASON_MISSING_BASE_DIR = "missing_base_dir"
RZDIFF_REASON_MISSING_BASE_IMAGE = "missing_base_image"
RZDIFF_REASON_UNREADABLE_BASE_IMAGE = "unreadable_base_image"
RZDIFF_REASON_UNSAFE_NAME = "unsafe_partition_name"
RZDIFF_REASON_CLONING = "cloning"
RZDIFF_REASON_NOT_PAIRED = "renamed_partition_not_paired"


def diff_full_reason_text(reason, partition, detail=""):
    """Plain summary sentence for a partition saved as a full copy in diff mode.

    `reason` is the manifest code (RZDIFF_REASON_*; it is still written to the
    manifest unchanged); this is only what the backup summary shows. Unknown
    codes fall back to the technical `detail`.
    """
    texts = {
        RZDIFF_REASON_FALLBACK: _(
            "{partition}: the partition changed too much since the base backup (for example it was resized or has another file system), so it was saved as a full copy."
        ),
        RZDIFF_REASON_DD: _(
            "{partition}: this partition is saved with partclone.dd, which cannot save only the changes, so it was saved as a full copy."
        ),
        RZDIFF_REASON_COMPRESSION: _(
            "{partition}: saving only the changes needs zstd or gzip compression, so it was saved as a full copy."
        ),
        RZDIFF_REASON_MISSING_BHASH: _(
            "{partition}: the base has no index for this partition, so it was saved as a full copy."
        ),
        RZDIFF_REASON_INVALID_BHASH: _(
            "{partition}: the index of the base for this partition is damaged, so it was saved as a full copy."
        ),
        RZDIFF_REASON_MISSING_BASE_DIR: _(
            "{partition}: the base backup folder was not found, so it was saved as a full copy."
        ),
        RZDIFF_REASON_MISSING_BASE_IMAGE: _(
            "{partition}: the base backup has no image of this partition, so it was saved as a full copy."
        ),
        RZDIFF_REASON_UNREADABLE_BASE_IMAGE: _(
            "{partition}: the image of this partition in the base backup cannot be read, so it was saved as a full copy."
        ),
        RZDIFF_REASON_UNSAFE_NAME: _(
            "{partition}: this partition name cannot be used for a differential backup, so it was saved as a full copy."
        ),
        RZDIFF_REASON_CLONING: _(
            "{partition}: cloning cannot save only the changes, so it was copied in full."
        ),
        RZDIFF_REASON_NOT_PAIRED: _(
            "{partition}: the drive name changed and this partition could not be confirmed as the same partition of the base backup, so it was saved as a full copy."
        ),
    }
    template = texts.get(reason)
    if template is None:
        return _(
            "{partition}: only the changes could not be saved ({detail}), so it was saved as a full copy."
        ).format(partition=partition, detail=detail or str(reason))
    return template.format(partition=partition)


def _sibling_script_path(script_name: str) -> str:
    """Absolute path of a helper script next to this module (cwd-independent).

    Always executed as `[sys.executable, <path>]`, never via `-m` or a bare
    import, so `rescuezilla.py` (the GUI entry point) can never shadow it.
    """
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), script_name)


def _import_diff_modules():
    """Lazily import the Phase 1/2 diff modules (only needed in diff mode)."""
    import block_hash
    import diff_format
    import diff_synthesizer

    return block_hash, diff_format, diff_synthesizer


def build_diff_writer_cmd_list(
    base_bhash_path,
    meta_path,
    diff_seekidx_path,
    base_header_sha256_hex,
    compression_format,
    level,
    stats_json_path,
):
    """Command list for the streaming differential writer stage of the pipeline."""
    return [
        sys.executable,
        _sibling_script_path("diff_writer.py"),
        "--base-bhash",
        base_bhash_path,
        "--meta-output",
        meta_path,
        "--index-output",
        diff_seekidx_path,
        "--base-header-sha256",
        base_header_sha256_hex,
        "--format",
        compression_format,
        "--level",
        str(level),
        "--stats-json-output",
        stats_json_path,
        "--print-stats",
    ]


def get_rzdiff_partition_paths(dest_dir, short_device_node, filesystem, compression_format):
    """Return (meta_path, diff_seekidx_path, diff_data_prefix) for one partition."""
    _bh, _df, _ds = _import_diff_modules()
    comp_suffix = Utility.get_compression_suffix(compression_format)
    return (
        os.path.join(dest_dir, _df.get_diff_meta_filename(short_device_node, filesystem)),
        os.path.join(dest_dir, _df.get_diff_seekidx_filename(short_device_node)),
        os.path.join(
            dest_dir,
            _df.get_diff_data_prefix(short_device_node, filesystem, comp_suffix),
        ),
    )


def read_base_partclone_header_sha256(split_paths, fmt) -> str:
    """SHA-256 (hex) of the base image's raw Partclone header (CRC32-verified).

    Read-only: opens the base split files for reading and never writes there.
    Raises on any unreadable / non-Partclone-v0002 base stream.
    """
    _bh, _df, _ds = _import_diff_modules()
    stream = _ds.SeekableSplitStream(list(split_paths), fmt, None)
    try:
        header, _bitmap = _ds.read_partclone_preamble(stream)
    finally:
        try:
            stream.close()
        except Exception:
            pass
    return hashlib.sha256(header.raw).hexdigest()


def check_diff_eligibility(
    base_dir,
    short_device_node,
    filesystem,
    compression_format,
    is_cloning=False,
    uses_partclone_fs=True,
    base_short_device_node=None,
):
    """Decide whether a partition can be saved as a differential image.

    `base_short_device_node`: the partition's name inside the base when the
    drive was renamed since the base was taken (e.g. base `nvme1n1p3`, now
    `nvme0n1p3`); None = same name.

    Returns a dict with `eligible` (bool), `reason` (manifest reason when not
    eligible), `detail` (human readable) and, when eligible, the base
    `.rzbhash` path / SHA-256, the base split files, their compression format,
    the base image prefix (basename) and the base Partclone header SHA-256.
    Strictly read-only with respect to `base_dir`.
    """
    result = {"eligible": False, "reason": None, "detail": ""}

    def _no(reason, detail):
        result["reason"] = reason
        result["detail"] = detail
        return result

    if is_cloning:
        return _no(RZDIFF_REASON_CLONING, _("device-to-device cloning"))
    if not uses_partclone_fs:
        return _no(RZDIFF_REASON_DD, _("partition is saved with partclone.dd"))
    if compression_format not in ("zstd", "gzip"):
        return _no(
            RZDIFF_REASON_COMPRESSION,
            _("differential backup needs zstd or gzip, not {compression}").format(
                compression=str(compression_format)
            ),
        )
    if not base_dir or not os.path.isdir(base_dir):
        return _no(
            RZDIFF_REASON_MISSING_BASE_DIR,
            _("base folder not found: {path}").format(path=str(base_dir)),
        )
    try:
        _bh, _df, _ds = _import_diff_modules()
    except Exception as exc:
        return _no(
            RZDIFF_REASON_UNREADABLE_BASE_IMAGE,
            _("diff modules unavailable: {error}").format(error=str(exc)),
        )
    base_short = base_short_device_node or short_device_node
    try:
        _df.validate_safe_identifier(short_device_node, "partition name")
        _df.validate_safe_identifier(base_short, "partition name")
        _df.validate_safe_identifier(filesystem, "filesystem name")
    except _df.DiffFormatError as exc:
        return _no(RZDIFF_REASON_UNSAFE_NAME, str(exc))

    base_bhash_path = os.path.join(base_dir, _bh.bhash_index_filename(base_short))
    if not os.path.isfile(base_bhash_path):
        return _no(
            RZDIFF_REASON_MISSING_BHASH,
            _("base has no {filename}").format(filename=os.path.basename(base_bhash_path)),
        )
    try:
        base_bhash = _bh.load_bhash_file(base_bhash_path)
    except Exception as exc:
        return _no(
            RZDIFF_REASON_INVALID_BHASH,
            _("base .rzbhash unusable: {error}").format(error=str(exc)),
        )

    try:
        split_paths, split_fmt = _ds.find_partition_splits(base_dir, base_short)
    except Exception as exc:
        return _no(
            RZDIFF_REASON_MISSING_BASE_IMAGE,
            _("base partition image: {error}").format(error=str(exc)),
        )

    try:
        header_sha_hex = read_base_partclone_header_sha256(split_paths, split_fmt)
    except Exception as exc:
        return _no(
            RZDIFF_REASON_UNREADABLE_BASE_IMAGE,
            _("base Partclone header unreadable: {error}").format(error=str(exc)),
        )

    base_prefix = os.path.basename(split_paths[0])[:-2]
    result.update(
        {
            "eligible": True,
            "reason": None,
            "detail": "",
            "base_dir": base_dir,
            "base_short": base_short,
            "base_bhash_path": base_bhash_path,
            "base_bhash_sha256": base_bhash.file_sha256,
            "base_split_paths": split_paths,
            "base_split_format": split_fmt,
            "base_image_prefix": base_prefix,
            "base_header_sha256_hex": header_sha_hex,
        }
    )
    return result


def remove_rzdiff_partition_files(
    meta_path, diff_seekidx_path, stats_json_path, diff_prefix
) -> List[str]:
    """Delete partial differential outputs of one partition; returns failed paths."""
    candidates = []
    for path in (meta_path, diff_seekidx_path, stats_json_path):
        if path:
            # Also removes atomic_write_bytes temporary siblings ("<path>.tmp...").
            candidates.extend(glob.glob(glob.escape(path) + "*"))
    if diff_prefix:
        candidates.extend(glob.glob(glob.escape(diff_prefix) + "*"))
    failed = []
    for path in sorted(set(candidates)):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            failed.append(path)
    return failed


def _read_base_img_id(base_dir):
    path = os.path.join(base_dir, "Info-img-id.txt")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("IMG_ID="):
                    return line[len("IMG_ID=") :]
    except OSError:
        pass
    return None


def _read_base_disk(base_dir):
    path = os.path.join(base_dir, "disk")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read().strip()
        return text or None
    except OSError:
        return None


BACKUP_SET_SNAPSHOTS_DIRNAME = "snapshots"


def _is_backup_set_root(path):
    """A SeekZilla Backup-Set root is a Clonezilla-format image folder (`parts`)."""
    return os.path.isdir(path) and os.path.isfile(os.path.join(path, "parts"))


def _is_literal_backup_set_snapshot_dir(norm):
    parent = os.path.dirname(norm)
    return (
        os.path.basename(parent) == BACKUP_SET_SNAPSHOTS_DIRNAME
        and _is_backup_set_root(os.path.dirname(parent))
    )


def is_backup_set_snapshot_dir(path):
    """True for `<set_root>/snapshots/<name>` (whether or not `<name>` exists yet).

    Checked on the literal path AND on the real location of its parent, so a
    symbolic link such as `link -> <set>/snapshots` is recognised too.
    """
    norm = os.path.normpath(os.path.abspath(path))
    if _is_literal_backup_set_snapshot_dir(norm):
        return True
    real = os.path.join(os.path.realpath(os.path.dirname(norm)), os.path.basename(norm))
    return real != norm and _is_literal_backup_set_snapshot_dir(real)


def prepare_backup_set_snapshot_parent(dest_dir):
    """Create `<set_root>/snapshots/` before `os.mkdir(<set_root>/snapshots/<snap>)`.

    Only acts when the grandparent of `dest_dir` is an existing backup-set root.
    Returns None on success / nothing to do, else an error message. A
    `snapshots` entry that is a symlink or a regular file is refused (never
    followed), so a backup can not be redirected outside the backup set.
    """
    if not is_backup_set_snapshot_dir(dest_dir):
        return None
    parent = os.path.dirname(os.path.normpath(os.path.abspath(dest_dir)))
    if is_backup_set_snapshot_dir(os.path.dirname(parent)) or is_backup_set_snapshot_dir(
        os.path.realpath(os.path.dirname(parent))
    ):
        # `<set>/snapshots/<point>/snapshots/<x>`: a point never owns snapshots
        # (no scan would ever find them).
        return _(
            "Refusing to write into {path}: {point} is a recovery point of a backup set, "
            "not a backup-set folder."
        ).format(path=parent, point=os.path.dirname(parent))
    if os.path.islink(parent) or (os.path.lexists(parent) and not os.path.isdir(parent)):
        return _(
            "Refusing to write into {path}: it is a symbolic link or not a folder."
        ).format(path=parent)
    try:
        os.mkdir(parent)
    except FileExistsError:
        if os.path.islink(parent) or not os.path.isdir(parent):
            return _(
                "Refusing to write into {path}: it is a symbolic link or not a folder."
            ).format(path=parent)
    return None


def build_rzdiff_manifest(dest_dir, base_dir, partitions, full_partitions=None):
    """Build the Info-rzdiff-manifest.json dict (diff entries + full fallbacks).

    Only differential entries go into `partitions` (every entry there is
    strictly validated on load); partitions stored as full images are listed
    under `full_partitions` with their `reason`.
    """
    _bh, _df, _ds = _import_diff_modules()
    abs_dest = os.path.abspath(dest_dir)
    abs_base = os.path.abspath(base_dir)
    manifest = _df.make_manifest(
        base_relative_path=os.path.relpath(abs_base, abs_dest),
        base_suggested_dir_name=os.path.basename(os.path.normpath(abs_base)),
        partitions=collections.OrderedDict(partitions),
    )
    manifest["base_image"]["img_id"] = _read_base_img_id(base_dir)
    manifest["base_image"]["disk"] = _read_base_disk(base_dir)
    manifest["full_partitions"] = collections.OrderedDict(full_partitions or {})
    manifest["created"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    return manifest


def write_rzdiff_manifest_and_readme(dest_dir, base_dir, partitions, full_partitions=None):
    """Atomically write Info-rzdiff-manifest.json + README-RZDIFF.txt into dest_dir."""
    _bh, _df, _ds = _import_diff_modules()
    manifest = build_rzdiff_manifest(dest_dir, base_dir, partitions, full_partitions)
    _df.write_diff_manifest(dest_dir, manifest)
    _df.write_diff_readme(dest_dir, os.path.basename(os.path.normpath(os.path.abspath(base_dir))))
    return manifest


def _lookup_drive_mapping(mapping, drive_key):
    """Look up `drive_key` in a {drive_key: value} dict, tolerating '/dev/' aliases."""
    if not mapping:
        return None
    if drive_key in mapping:
        return mapping[drive_key]
    try:
        norm = normalize_drive_key(drive_key)
    except ValueError:
        return None
    for key, value in mapping.items():
        try:
            if normalize_drive_key(key) == norm:
                return value
        except ValueError:
            continue
    return None


# Signals should automatically propagate to processes called with subprocess.run().
# TODO: This class uses 'subprocess.call', which provides exit code but not stdout/stderr. It would be
# TODO: VERY useful to display stdout/stderr when the exit code is non-zero, like the RestoreManager does.
class BackupManager:
    def __init__(self, ui_manager: UiManager, human_readable_version: str):
        self.ui_manager = ui_manager
        self.backup_in_progress_lock = threading.Lock()
        self.backup_in_progress = False
        self.human_readable_version = human_readable_version
        # proc dictionary
        self._proc_lock = threading.Lock()
        self.proc = collections.OrderedDict()
        self._pgroup_pids = set()
        self.logger = None

        self.requested_stop = False
        self._is_batch_mode = False
        self._single_backup_completed = False
        self.failed_partition_count = 0
        self.succeeded_partition_count = 0
        # v2.3.2: [(partition_key, reason text)] for the final summary.
        self.failed_partition_details = []
        self._watchdog = None
        self.at_least_one_non_fatal_error = False
        self.simultaneous = False
        # v2.4.6: set on the one-drive managers of a simultaneous backup.
        self._group = None
        self._group_index = 0
        self._output_router = None
        # One BackupManager per drive while drives are backed up at the same time.
        self._drive_managers = []

    # ------------------------------------------------------------------
    # v2.4.6: several drives at the same time
    # ------------------------------------------------------------------

    def _open_logger(self, filepath):
        if self._output_router is not None:
            logger = self._output_router.open_logger(filepath)
            self.ui_manager.set_logger(logger)
            return logger
        return Logger(filepath)

    def _partclone_logfile(self):
        """partclone empties its log file at start: never share one between drives."""
        if self._group is None:
            return "/var/log/partclone.log"
        return "/var/log/partclone." + sanitize_drive_suffix(self.selected_drive_key) + ".log"

    def _shown_status(self, message, partition_key, filesystem):
        """Progress text of a partition: without the long paths when several drives share the page."""
        if self._group is None:
            return message
        return _("Saving {partition_name} ({filesystem})").format(
            partition_name=partition_key, filesystem=filesystem
        )

    def _wait_tick(self):
        if self.requested_stop:
            raise _BackupCancelledError()
        self._touch_progress()

    def _wait_for_information_turn(self):
        if self._group is None:
            return
        if self._group_index > 0:
            self._set_phase(_("Waiting until the information of the other drives is saved..."))
        self._group.wait_for_turn(self._group_index, self._wait_tick)

    def _wait_to_copy_partitions(self):
        if self._group is None:
            return
        self._set_phase(_("Waiting for the other drives..."))
        self._group.start_copying(self._group_index, self._wait_tick)

    def _log(self, message: str):
        logger = self.logger
        if logger is not None:
            try:
                logger.write(message)
            except Exception:
                print(message)

    # ------------------------------------------------------------------
    # v2.3.2: progress phases, stall watchdog, failure evidence
    # ------------------------------------------------------------------

    def _touch_progress(self, phase=None):
        watchdog = self._watchdog
        if watchdog is not None:
            watchdog.touch(phase)

    def _set_phase(self, message: str, show: bool = True):
        """Record what the backup is doing now (watchdog) and show it in the GUI."""
        self._touch_progress(message)
        if show:
            self.ui_manager.update_progress_status(message=message)

    def _active_pids(self):
        with self._proc_lock:
            procs = list(self.proc.values())
        pids = []
        for p in procs:
            pid = getattr(p, "pid", None)
            if pid is not None and getattr(p, "returncode", None) is None:
                pids.append(pid)
        return pids

    def _log_diagnostics(self, title: str, pids=(), timeout: float = 15.0):
        text = collect_system_diagnostics_with_timeout(
            title, pids=pids, timeout=timeout
        )
        # Logger.write() hands the text to the kernel at once; no fsync here
        # (Logger.flush() would block on a slow or stuck destination drive).
        self._log("\n" + text)
        return text

    def _on_backup_stall(self, phase: str, idle_seconds: float):
        minutes = max(1, int(idle_seconds // 60))
        self._log(
            "\nNo backup progress for "
            + str(int(idle_seconds))
            + " seconds. Current step: "
            + (phase or "-")
            + "\n"
        )
        self._log_diagnostics(
            "no progress for " + str(int(idle_seconds)) + " s", pids=self._active_pids()
        )
        notice = _(
            "No progress for {minutes} minutes. SeekZilla is still waiting for the step above to finish; "
            "diagnostic information was written to the log file clonezilla-img."
        ).format(minutes=minutes)
        try:
            self.ui_manager.update_progress_status(
                message=((phase + "\n\n") if phase else "") + notice
            )
        except Exception:
            pass

    def _start_watchdog(self):
        self._stop_watchdog()
        self._watchdog = ProgressWatchdog(
            self._on_backup_stall, stall_seconds=stall_seconds_from_env()
        ).start()

    def _stop_watchdog(self):
        watchdog = self._watchdog
        self._watchdog = None
        if watchdog is not None:
            watchdog.stop()

    def _record_partition_failure(self, partition_key, reason_lines, pids=()):
        """Summary + log text for a failed partition; diagnostics go to clonezilla-img."""
        reason = "\n".join(reason_lines)
        self.failed_partition_details.append((partition_key, reason))
        self._log(
            "Partition "
            + partition_key
            + " failed:\n"
            + (reason or "(no exit status recorded)")
            + "\n"
        )
        self._log_diagnostics("partition " + partition_key + " failed", pids=pids)
        return reason

    def _flush_destination_writes(self):
        """Wait for the destination drive to receive all data, with a visible status."""
        self._set_phase(
            _(
                "Writing the remaining data to the destination drive. "
                "On a slow USB drive this can take several minutes..."
            )
        )
        started = time.monotonic()
        os.sync()
        self._log(
            "Flushed data to the destination drive in "
            + "%.1f" % (time.monotonic() - started)
            + " seconds.\n"
        )

    def _log_compression_telemetry(
        self, partition_key: str, comp_rc, compression_stderr: str
    ) -> List[str]:
        """Log `[seekable_compressor]` stats lines into clonezilla-img when comp_rc == 0."""
        if comp_rc != 0:
            return []
        lines = extract_seekable_compressor_stats(compression_stderr)
        for line in lines:
            self._log("Compression telemetry (" + partition_key + "): " + line + "\n")
        return lines

    def _run_cancellable(
        self,
        short_description,
        cmd_list,
        use_c_locale,
        output_filepath=None,
        logger=None,
    ):
        """Drop-in cancellable replacement for Utility.run() during backup metadata collection.

        Registers the active subprocess in self.proc['_active_cmd'] (with its own session/pgid)
        so cancel_backup() terminates slow commands (smartctl, os-prober, lshw, etc.) immediately.
        """
        if self.requested_stop:
            raise _BackupCancelledError()
        self._touch_progress(short_description)
        if use_c_locale:
            env = Utility.get_env_C_locale()
        else:
            env = os.environ.copy()
        flat_command_string = Utility.print_cli_friendly(short_description, [cmd_list])
        # Captured as bytes, like Utility.run: the saved file must hold the command's exact output.
        proc = subprocess.Popen(
            cmd_list,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        registered = False
        already_cancelled = False
        try:
            with self._proc_lock:
                if self.requested_stop:
                    already_cancelled = True
                else:
                    self.proc["_active_cmd"] = proc
                    self._pgroup_pids.add(proc.pid)
                    registered = True

            if already_cancelled:
                # Terminate and reap OUTSIDE self._proc_lock so GUI cancel_backup() never blocks.
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                try:
                    proc.communicate(timeout=3.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    try:
                        proc.communicate(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                raise _BackupCancelledError()

            stdout_data, stderr_data = proc.communicate()
        finally:
            if registered:
                with self._proc_lock:
                    if self.proc.get("_active_cmd") is proc:
                        del self.proc["_active_cmd"]
                    self._pgroup_pids.discard(proc.pid)
            if (
                self.requested_stop
                and cmd_list
                and cmd_list[0] in ("os-prober", "linux-boot-prober")
            ):
                # M-A: os-prober spawns FUSE `grub-mount <dev> /var/lib/os-prober/mount` which
                # daemonizes out of os-prober's process group. Unmount synchronously first (so
                # FUSE gets DESTROY and exits cleanly), then terminate any detached grub-mount
                # targeting /var/lib/os-prober/mount so zero stale mounts or FUSE daemons remain.
                os_prober_mnt = "/var/lib/os-prober/mount"
                for _attempt in range(4):
                    if os.path.exists(os_prober_mnt):
                        try:
                            res_u = subprocess.run(
                                ["umount", os_prober_mnt],
                                check=False,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=5.0,
                            )
                            if res_u.returncode != 0 and os.path.ismount(os_prober_mnt):
                                subprocess.run(
                                    ["umount", "-l", os_prober_mnt],
                                    check=False,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL,
                                    timeout=5.0,
                                )
                        except Exception:
                            pass
                    try:
                        res_pk = subprocess.run(
                            [
                                "pkill",
                                "-TERM",
                                "-f",
                                "grub-mount.*/var/lib/os-prober/mount",
                            ],
                            check=False,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=3.0,
                        )
                    except Exception:
                        break
                    if res_pk.returncode != 0 and not os.path.ismount(os_prober_mnt):
                        break
                    sleep(0.2)
                # L1: SIGKILL any surviving grub-mount FIRST, then lazily detach the
                # mountpoint, so a killed FUSE daemon never leaves a stale
                # "Transport endpoint is not connected" mount behind.
                try:
                    subprocess.run(
                        [
                            "pkill",
                            "-KILL",
                            "-f",
                            "grub-mount.*/var/lib/os-prober/mount",
                        ],
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=3.0,
                    )
                except Exception:
                    pass
                # os.path.ismount() returns False when lstat() fails with ENOTCONN on a
                # dead FUSE mount, so also consult the kernel mount table directly.
                if os.path.ismount(os_prober_mnt) or _is_listed_in_proc_mounts(
                    os_prober_mnt
                ):
                    try:
                        subprocess.run(
                            ["umount", "-l", os_prober_mnt],
                            check=False,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=5.0,
                        )
                    except Exception:
                        pass

        if self.requested_stop:
            raise _BackupCancelledError()

        completed = subprocess.CompletedProcess(
            cmd_list,
            proc.returncode,
            Utility.decode_output(stdout_data),
            Utility.decode_output(stderr_data),
        )
        completed.stdout_bytes = stdout_data
        logging_output = (
            short_description
            + ": "
            + flat_command_string
            + " returned "
            + str(completed.returncode)
            + ": "
            + completed.stdout
            + " "
            + completed.stderr
            + "\n"
        )
        if logger is None:
            print(logging_output)
        else:
            logger.write(logging_output)

        if output_filepath is not None:
            with open(output_filepath, "ab") as filehandle:
                filehandle.write(completed.stdout_bytes)
                filehandle.flush()

        fail_description = (
            _("Failed to run command: ")
            + flat_command_string
            + "\n\n"
            + completed.stdout
            + "\n"
            + completed.stderr
            + "\n\n"
        )
        return completed, flat_command_string, fail_description

    def _terminate_and_wait_partition_procs(self, partition_key: str):
        """Terminate and reap partclone/compression/split procs for one partition."""
        proc_names = [
            "partclone_backup_" + partition_key,
            "compression_" + partition_key,
            "split_" + partition_key,
        ]
        procs = []
        with self._proc_lock:
            for name in proc_names:
                p = self.proc.get(name)
                if p is not None:
                    procs.append(p)
        for p in procs:
            try:
                if p.poll() is None:
                    p.terminate()
            except Exception:
                pass
        for p in procs:
            try:
                if p.poll() is None:
                    p.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                try:
                    p.kill()
                    p.wait(timeout=2.0)
                except Exception:
                    pass
            except Exception:
                pass
            for pipe in (p.stdout, p.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass

    def _remove_partition_output_files(
        self, filepath: str, seekidx_path=None, bhash_path=None
    ):
        """Delete partial or failed partition image splits, .rzidx and .rzbhash using glob.escape."""
        failed_paths = glob.glob(glob.escape(filepath) + "*")
        if seekidx_path is not None:
            failed_paths.extend(glob.glob(glob.escape(seekidx_path) + "*"))
        if bhash_path is not None:
            failed_paths.extend(glob.glob(glob.escape(bhash_path) + "*"))
        for file_path in failed_paths:
            try:
                os.remove(file_path)
            except OSError:
                self._log("Unable to remove: " + file_path)
                with self.summary_message_lock:
                    self.summary_message += (
                        _("Unable to remove: {path}").format(path=file_path) + "\n"
                    )

    def is_backup_in_progress(self):
        with self.backup_in_progress_lock:
            return self.backup_in_progress

    def start_backup(
        self,
        selected_drive_key,
        partitions_to_backup,
        drive_state,
        dest_dir,
        backup_notes,
        compression_dict,
        is_rescue,
        completed_backup_callback,
        metadata_only_image_to_annotate=None,
        on_separate_thread=True,
        diff_base_dir=None,
    ):
        """Back up one drive.

        diff_base_dir: optional existing full SeekZilla image folder (with
        `.rzbhash` files) to take a differential backup against. `None`
        (default) performs the regular full backup. Falls back to
        `compression_dict["diff_base_dir"]` when not given explicitly.
        """
        self.backup_timestart = datetime.now()
        self.completed_backup_callback = completed_backup_callback
        self.selected_drive_key = selected_drive_key
        self.dest_dir = dest_dir
        self.backup_notes = backup_notes
        self.compression_dict = compression_dict
        if diff_base_dir is None and isinstance(compression_dict, dict):
            diff_base_dir = compression_dict.get("diff_base_dir")
        self.diff_base_dir = diff_base_dir or None
        self.is_rescue = is_rescue
        self.partitions_to_backup = partitions_to_backup
        # Entire machine's drive state
        # TODO: This is a crutch that ideally will be removed. It's very bad from an abstraction perspective, and
        # TODO: clear abstractions is important for ensuring correctness of the backup/restore operation
        self.drive_state = drive_state
        self.ui_manager.update_progress_bar(fraction=0)
        self.requested_stop = False
        with self.backup_in_progress_lock:
            self._is_batch_mode = False
            self._single_backup_completed = False
            self.backup_in_progress = True
        self.metadata_only_image_to_annotate = metadata_only_image_to_annotate
        self.is_cloning = False
        if self.metadata_only_image_to_annotate is not None:
            self.is_cloning = True
        else:
            self.is_cloning = False
        if on_separate_thread:
            thread = threading.Thread(target=self.do_backup_wrapper)
            thread.daemon = True
            thread.start()
        else:
            return self.do_backup()

    def start_multi_drive_backup(
        self,
        backup_jobs,
        drive_state,
        backup_notes,
        compression_dict,
        is_rescue,
        completed_backup_callback,
        on_separate_thread=True,
        diff_base_dirs_by_drive=None,
        simultaneous=False,
    ):
        """Back up multiple drives, each into its own standalone backup folder.

        The drives are saved one after the other, or at the same time with
        `simultaneous=True` (v2.4.6, never the default).

        Args:
            backup_jobs: List of (drive_key, partitions_to_backup, dest_dir) tuples.
            diff_base_dirs_by_drive: Optional {drive_key: base_dir} for differential
                backups; drives without an entry get a regular full backup.
        """
        jobs = list(backup_jobs)
        if len(jobs) == 0:
            raise ValueError("backup_jobs must not be empty")
        if diff_base_dirs_by_drive is None and isinstance(compression_dict, dict):
            diff_base_dirs_by_drive = compression_dict.get("diff_base_dirs_by_drive")
        if len(jobs) == 1:
            dk, parts, dest = jobs[0]
            return self.start_backup(
                selected_drive_key=dk,
                partitions_to_backup=parts,
                drive_state=drive_state,
                dest_dir=dest,
                backup_notes=backup_notes,
                compression_dict=compression_dict,
                is_rescue=is_rescue,
                completed_backup_callback=completed_backup_callback,
                metadata_only_image_to_annotate=None,
                on_separate_thread=on_separate_thread,
                diff_base_dir=_lookup_drive_mapping(diff_base_dirs_by_drive, dk),
            )

        self.backup_timestart = datetime.now()
        self.completed_backup_callback = completed_backup_callback
        self.diff_base_dirs_by_drive = dict(diff_base_dirs_by_drive or {})
        self.diff_base_dir = None
        self.simultaneous = bool(simultaneous)
        self._drive_managers = []
        self.backup_jobs = jobs
        self.drive_state = drive_state
        self.backup_notes = backup_notes
        self.compression_dict = compression_dict
        self.is_rescue = is_rescue
        self.metadata_only_image_to_annotate = None
        self.is_cloning = False
        self.requested_stop = False
        self.summary_message_lock = threading.Lock()
        self.summary_message = ""
        self.ui_manager.update_progress_bar(fraction=0)
        with self.backup_in_progress_lock:
            self._is_batch_mode = True
            self.backup_in_progress = True

        if on_separate_thread:
            thread = threading.Thread(target=self._do_multi_drive_backup_wrapper)
            thread.daemon = True
            thread.start()
        else:
            return self._do_multi_drive_backup()

    def _do_multi_drive_backup_wrapper(self):
        try:
            self._do_multi_drive_backup()
        except Exception:
            tb = traceback.format_exc()
            traceback.print_exc()
            self.ui_manager.completed_operation(
                callable_fn=self._completed_multi_drive_backup,
                succeeded=False,
                message=_("Error creating backup: ") + tb,
            )
            return

    def _do_multi_drive_backup(self):
        real_ui = self.ui_manager
        total_drives = len(self.backup_jobs)
        notice = ""
        if self.simultaneous:
            reason = reason_to_back_up_in_sequence(self.backup_jobs)
            if reason:
                self.simultaneous = False
                notice = {
                    SEQUENTIAL_REASON_SAME_DISK: _(
                        "The drives were backed up one after the other, because they share a physical disk."
                    ),
                    SEQUENTIAL_REASON_LOW_MEMORY: _(
                        "The drives were backed up one after the other, because not enough memory is free."
                    ),
                }[reason]
                print(notice)
        if self.simultaneous:
            results = self._back_up_drives_simultaneously(real_ui)
        else:
            results = []
            for idx, (drive_key, partitions, dest_dir) in enumerate(self.backup_jobs):
                if self.requested_stop:
                    results.append(self._not_started_result(idx, drive_key, dest_dir))
                    continue
                proxy = _BatchDriveUiProxy(
                    real_ui=real_ui,
                    drive_index=idx,
                    total_drives=total_drives,
                    drive_key=drive_key,
                )
                results.append(
                    self._back_up_batch_drive(idx, drive_key, partitions, dest_dir, proxy)
                )

        cancelled = any(r["cancelled"] for r in results)
        succeeded_count = sum(1 for r in results if r["succeeded"])
        failed_count = sum(1 for r in results if r["failed"])
        overall_succeeded = (
            (failed_count == 0)
            and (not cancelled)
            and (succeeded_count == total_drives)
        )
        self.at_least_one_non_fatal_error = any(r["non_fatal"] for r in results)
        self.summary_message_lock = threading.Lock()
        header = _("Multi-drive backup: {succeeded}/{total} drive(s) succeeded").format(
            succeeded=succeeded_count, total=total_drives
        )
        if failed_count > 0:
            header += ", " + _("{failed} failed").format(failed=failed_count)
        if cancelled:
            header += " (" + _("cancelled") + ")"
        if self.simultaneous:
            header += "\n" + _("The drives were backed up at the same time.")
        elif notice:
            header += "\n" + notice
        self.summary_message = (
            header + "\n\n" + "\n\n".join(r["section"] for r in results) + "\n"
        )
        if overall_succeeded:
            real_ui.update_progress_bar(fraction=1.0)
        err_msg = _("Operation cancelled by user.") if cancelled else ""
        return real_ui.completed_operation(
            callable_fn=self._completed_multi_drive_backup,
            succeeded=overall_succeeded,
            message=err_msg,
        )

    def _not_started_result(self, idx, drive_key, dest_dir):
        return {
            "section": f"[{idx + 1}/{len(self.backup_jobs)}] {drive_key} -> {dest_dir}\n"
            f"  " + _("Operation cancelled by user."),
            "succeeded": False,
            "failed": False,
            "cancelled": True,
            "non_fatal": False,
        }

    def _back_up_batch_drive(self, idx, drive_key, partitions_to_backup, dest_dir, proxy):
        """Back up one drive of a batch with this manager; returns its part of the summary."""
        drive_start = datetime.now()
        previous_ui = self.ui_manager
        self.ui_manager = proxy
        self.selected_drive_key = drive_key
        self.partitions_to_backup = partitions_to_backup
        self.dest_dir = dest_dir
        self.diff_base_dir = _lookup_drive_mapping(
            getattr(self, "diff_base_dirs_by_drive", None), drive_key
        )
        self.logger = None
        self.failed_partition_count = 0
        self.succeeded_partition_count = 0
        drive_succeeded = False
        drive_err_msg = ""

        try:
            ret = self.do_backup()
            if proxy.succeeded is not None:
                drive_succeeded = bool(proxy.succeeded)
                drive_err_msg = proxy.message
            elif isinstance(ret, tuple) and len(ret) >= 2:
                drive_succeeded = bool(ret[0])
                drive_err_msg = str(ret[1] or "")
            else:
                drive_succeeded = True
            # Never treat a drive with failed partitions as succeeded in batch summary.
            if self.failed_partition_count > 0:
                drive_succeeded = False
        except Exception:
            tb = traceback.format_exc()
            traceback.print_exc()
            drive_succeeded = False
            drive_err_msg = _("Error creating backup: ") + tb
        finally:
            try:
                self._finalize_clonezilla_img_and_id(
                    dest_dir=dest_dir,
                    write_img_id=(drive_succeeded and not self.requested_stop),
                )
            except Exception:
                traceback.print_exc()
            self.ui_manager = previous_ui
            previous_ui.set_logger(None)

        drive_elapsed = Utility.get_human_readable_minutes_seconds(
            (datetime.now() - drive_start).total_seconds()
        )
        drive_summary = (self.summary_message or "").strip()
        cancelled = bool(self.requested_stop)

        if cancelled:
            status_line = _("Operation cancelled by user.")
        elif drive_succeeded:
            status_line = (
                _("Backup succeeded with some errors:")
                if self.at_least_one_non_fatal_error
                else _("Backup saved successfully.")
            )
        else:
            status_line = _("Backup operation failed:")

        sec_lines = [
            f"=== [{idx + 1}/{proxy._total_drives}] {drive_key} -> {dest_dir} ({drive_elapsed} min) ===",
            status_line,
        ]
        if drive_summary:
            sec_lines.append(drive_summary)
        if drive_err_msg:
            sec_lines.append(drive_err_msg)
        if proxy.error_messages:
            sec_lines.extend(proxy.error_messages)
        return {
            "section": "\n".join(sec_lines),
            "succeeded": drive_succeeded and not cancelled,
            "failed": cancelled or not drive_succeeded,
            "cancelled": cancelled,
            "non_fatal": bool(self.at_least_one_non_fatal_error),
        }

    def _back_up_drives_simultaneously(self, real_ui):
        """One BackupManager and one thread per drive; returns the results in job order.

        Every manager has its own processes, log file, summary and watchdog, so
        the backup of one drive runs exactly as it does alone.
        """
        total_drives = len(self.backup_jobs)
        group = _SimultaneousGroup(total_drives)
        weights = []
        for _drive_key, partitions, _dest_dir in self.backup_jobs:
            sizes = partitions.values() if isinstance(partitions, dict) else ()
            weights.append(sum(int(part.get("size") or 0) for part in sizes))
        router = ThreadOutputRouter()
        board = _SimultaneousStatusBoard(real_ui, weights, router)
        results = [None] * total_drives
        managers = []
        for idx, (drive_key, _partitions, _dest_dir) in enumerate(self.backup_jobs):
            proxy = _SimultaneousDriveUiProxy(
                board=board,
                real_ui=real_ui,
                drive_index=idx,
                total_drives=total_drives,
                drive_key=drive_key,
            )
            manager = BackupManager(proxy, self.human_readable_version)
            manager._group = group
            manager._group_index = idx
            manager._output_router = router
            manager.backup_timestart = self.backup_timestart
            manager.completed_backup_callback = lambda is_success: None
            manager.diff_base_dirs_by_drive = self.diff_base_dirs_by_drive
            manager.drive_state = self.drive_state
            manager.backup_notes = self.backup_notes
            manager.compression_dict = dict(self.compression_dict)
            manager.is_rescue = self.is_rescue
            manager.metadata_only_image_to_annotate = None
            manager.is_cloning = False
            manager.summary_message_lock = threading.Lock()
            manager.summary_message = ""
            managers.append(manager)

        def _worker(idx):
            manager = managers[idx]
            drive_key, partitions, dest_dir = self.backup_jobs[idx]
            try:
                results[idx] = manager._back_up_batch_drive(
                    idx, drive_key, partitions, dest_dir, manager.ui_manager
                )
                if results[idx]["succeeded"]:
                    manager.ui_manager.update_progress_bar(1.0)
                    manager.ui_manager.update_progress_status(_("This drive is finished."))
                else:
                    manager.ui_manager.update_progress_status(
                        _("The backup of this drive did not succeed; see the summary at the end.")
                    )
            except Exception:
                results[idx] = {
                    "section": f"=== [{idx + 1}/{total_drives}] {drive_key} -> {dest_dir} ===\n"
                    + _("Error creating backup: ")
                    + traceback.format_exc(),
                    "succeeded": False,
                    "failed": True,
                    "cancelled": bool(manager.requested_stop),
                    "non_fatal": True,
                }
            finally:
                group.finished(idx)
                router.release_logger()

        # Published before the check of requested_stop: a cancel request either
        # finds the managers here, or is seen by the line below.
        self._drive_managers = managers
        if self.requested_stop:
            for manager in managers:
                manager.requested_stop = True
        router.install()
        try:
            threads = [
                threading.Thread(target=_worker, args=(idx,), daemon=True)
                for idx in range(total_drives)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        finally:
            router.uninstall()
            self._drive_managers = []
        self.failed_partition_count = sum(m.failed_partition_count for m in managers)
        self.succeeded_partition_count = sum(m.succeeded_partition_count for m in managers)
        return results

    def _completed_multi_drive_backup(self, succeeded, message):
        callback_succeeded = succeeded
        try:
            self.ui_manager.update_progress_status(message="")
            self.ui_manager.remove_all_main_statusbar(context_id="backup")
            backup_timeend = datetime.now()
            duration_minutes = Utility.get_human_readable_minutes_seconds(
                (backup_timeend - self.backup_timestart).total_seconds()
            )
            duration_message = _("Operation took {num_minutes} minutes.").format(
                num_minutes=duration_minutes
            )

            is_unmounted, umount_message = Utility.umount_warn_on_busy(
                "/mnt/backup", is_lazy_umount=True
            )
            if not is_unmounted:
                print(umount_message)

            with self.summary_message_lock:
                if succeeded:
                    if not self.at_least_one_non_fatal_error:
                        self.summary_message = (
                            _("Backup saved successfully.")
                            + "\n\n"
                            + self.summary_message
                            + "\n"
                        )
                    else:
                        self.summary_message = (
                            _("Backup succeeded with some errors:")
                            + "\n\n"
                            + self.summary_message
                            + "\n"
                        )
                else:
                    heading = _("Backup operation failed:")
                    extra = ("\n\n" + message) if message else ""
                    self.summary_message = (
                        heading + "\n\n" + self.summary_message + extra + "\n"
                    )
                    self.ui_manager.display_error_message(
                        summary_message=self.summary_message, heading=heading
                    )

                if not is_unmounted and umount_message:
                    self.summary_message += umount_message + "\n"

                self.summary_message += duration_message + "\n"
                post_task_action: str = self.ui_manager.get_post_task_action()
                if post_task_action != "DO_NOTHING":
                    if succeeded:
                        has_scheduled, msg = Utility.schedule_shutdown_reboot(
                            post_task_action
                        )
                        self.summary_message += "\n" + msg
                    else:
                        self.summary_message += "\n" + _(
                            "Shutdown/Reboot cancelled due to errors."
                        )

            self.populate_summary_page()
        except Exception:
            callback_succeeded = False
            raise
        finally:
            with self.backup_in_progress_lock:
                self._is_batch_mode = False
                self.backup_in_progress = False
            self.completed_backup_callback(callback_succeeded)

    # Intended to be called via event thread
    def cancel_backup(self):
        self.requested_stop = True
        for manager in list(self._drive_managers):
            manager.cancel_backup()
        try:
            self.ui_manager.update_progress_status(
                message=_("Stopping backup operation...")
            )
        except Exception:
            pass
        with self._proc_lock:
            active_procs = list(self.proc.items())
            pgroup_pids = set(self._pgroup_pids)
        if len(active_procs) == 0:
            self._log("Nothing to cancel")
        else:
            self._log(
                "Will send cancel signal to " + str(len(active_procs)) + " processes."
            )
            for _key, process in active_procs:
                try:
                    self._log("Sending SIGTERM to " + str(process))
                    pid = getattr(process, "pid", None)
                    if pid is not None and pid in pgroup_pids:
                        try:
                            os.killpg(pid, signal.SIGTERM)
                            continue
                        except Exception:
                            pass
                    process.terminate()
                except Exception:
                    self._log("Error killing process. (Maybe already dead?)")
        # Both batch and single-drive worker threads observe self.requested_stop,
        # terminate/reap active subprocesses, clean up partial files, unmount
        # /mnt/backup once, and invoke the completion callback exactly once.
        return

    def do_backup_wrapper(self):
        try:
            self.do_backup()
        except Exception:
            tb = traceback.format_exc()
            traceback.print_exc()
            self.ui_manager.completed_operation(
                callable_fn=self.completed_backup,
                succeeded=False,
                message=_("Error creating backup: ") + tb,
            )
            return

    def _get_all_partitions(self) -> Dict[str, Any]:
        # CLI version of Drive query's populate_partition_selection_table that's then extracted
        # by handler.py based on user-selection, with data flowing through the Gtk ListStore table.
        # This is confusing, and needs refactoring.
        to_return = collections.OrderedDict()
        partitions = self.drive_state[self.selected_drive_key]["partitions"]
        for partition_key in partitions:
            to_return[partition_key] = partitions[partition_key]
            to_return[partition_key]["description"] = (
                CombinedDriveState.flatten_partition_description(
                    self.drive_state, self.selected_drive_key, partition_key
                )
            )
        return to_return

    def _note_informational_failure(self, process, flat_command_string):
        # Hardware and firmware info (lshw, dmidecode, lspci, efibootmgr) is saved for reference only: a restore
        # never needs it. Clonezilla doesn't check these commands at all, so a failure (eg, lspci on a board with no
        # PCI bus, or efibootmgr when firmware variables can't be read) is noted in the summary, not fatal. Utility.run
        # has already logged the full output, so the summary gets only the command, exit code and end of stderr.
        stderr_tail = "\n".join(process.stderr.strip().splitlines()[-3:])
        note = "{} (exit code {})".format(
            flat_command_string.strip(), process.returncode
        )
        if stderr_tail:
            note += ":\n" + stderr_tail
        with self.summary_message_lock:
            if not self.informational_failure_noted:
                self.summary_message += (
                    _(
                        "Could not save some hardware information (the backup continues):"
                    )
                    + "\n"
                )
                self.informational_failure_noted = True
            self.summary_message += note + "\n"

    def do_backup(self):
        self._start_watchdog()
        try:
            self._wait_for_information_turn()
            return self._do_backup_inner()
        except _BackupCancelledError:
            self.ui_manager.completed_operation(
                callable_fn=self.completed_backup,
                succeeded=False,
                message=_("User requested operation to stop."),
            )
            return False, _("User requested operation to stop.")
        finally:
            self._stop_watchdog()

    def _do_backup_inner(self):
        pp = pprint.PrettyPrinter(indent=4)
        pp.pprint(self.partitions_to_backup)
        self.at_least_one_non_fatal_error = False
        self.informational_failure_noted = False
        self.failed_partition_count = 0
        self.succeeded_partition_count = 0
        self.failed_partition_details = []
        refusal = self._reset_rzdiff_state()
        if refusal:
            # Fail before anything is created (no mkdir, no Logger).
            self.summary_message_lock = threading.Lock()
            # The reason travels as `message` (shown once in the summary,
            # also in the multi-drive batch summary).
            self.summary_message = ""
            self.ui_manager.completed_operation(
                callable_fn=self.completed_backup,
                succeeded=False,
                message=refusal,
            )
            return False, refusal
        # Clear proc dictionary under lock
        with self._proc_lock:
            self.proc.clear()
            self._pgroup_pids.clear()
        self.summary_message_lock = threading.Lock()
        self.summary_message = ""
        if self.requested_stop:
            raise _BackupCancelledError()

        # partitions_to_backup is normally dictionary, except when it's set by the CLI argument then it's a list.
        # TODO: this is a silly quick-fix and the CLI argument should be refactored.
        if (
            len(self.partitions_to_backup) == 1
            and isinstance(self.partitions_to_backup, list)
            and self.partitions_to_backup[0] == "all"
        ):
            self.partitions_to_backup = self._get_all_partitions()

        if self.is_rescue and not self.is_cloning:
            with self.summary_message_lock:
                self.summary_message += _("Rescue option is enabled.") + "\n"

        env = Utility.get_env_C_locale()

        failed_to_write = _(
            "Failed to write destination file. Please confirm it is valid to create the provided file path, and try again."
        )
        try:
            print("mkdir " + self.dest_dir)
            # SeekZilla Backup-Set: `<set_root>/snapshots/` is created on demand
            # (only below an existing image folder); `dest_dir` itself is still
            # created atomically and must not exist yet.
            snapshot_parent_error = prepare_backup_set_snapshot_parent(self.dest_dir)
            if snapshot_parent_error:
                raise OSError(snapshot_parent_error)
            os.mkdir(self.dest_dir)
        except Exception:
            tb = traceback.format_exc()
            traceback.print_exc()
            error_message = failed_to_write + "\n\n" + tb
            self.ui_manager.completed_operation(
                callable_fn=self.completed_backup,
                succeeded=False,
                message=error_message,
            )
            return False, error_message

        short_selected_device_node = re.sub("/dev/", "", self.selected_drive_key)
        enduser_date = datetime.today().strftime("%Y-%m-%d-%H%M")
        clonezilla_img_filepath = os.path.join(self.dest_dir, "clonezilla-img")
        with open(clonezilla_img_filepath, "w", encoding="utf-8") as filehandle:
            try:
                output = (
                    "This image was saved by Rescuezilla at "
                    + enduser_date
                    + "\nSaved by "
                    + self.human_readable_version
                    + "\nThe log during saving:\n----------------------------------------------------------\n\n"
                )
                filehandle.write(output)
            except Exception:
                tb = traceback.format_exc()
                traceback.print_exc()
                error_message = failed_to_write + "\n\n" + tb
                self.ui_manager.completed_operation(
                    callable_fn=self.completed_backup,
                    succeeded=False,
                    message=error_message,
                )
                return False, error_message

        self.logger = self._open_logger(clonezilla_img_filepath)

        # Backup RAID information (Clonezilla's dump_software_raid_info_if_exists function)
        original_proc_mdstat_filepath = "/proc/mdstat"
        if os.path.isfile(original_proc_mdstat_filepath):
            # Read once as bytes: decoded only for parsing, and saved unaltered below.
            with open(original_proc_mdstat_filepath, "rb") as filehandle:
                proc_mdstat_bytes = filehandle.read()
            proc_mdstat_string = Utility.decode_output(proc_mdstat_bytes)
            proc_mdstat_dict = ProcMdstat.parse_proc_mdstat_string(proc_mdstat_string)
            if len(proc_mdstat_dict.keys()) > 0:
                # Copy the mdstat file to the destination disk, as CLonezilla
                copied_proc_mdstat_filepath = os.path.join(self.dest_dir, "mdstat.txt")
                self.ui_manager.display_status(
                    msg1=_("Saving: {file}").format(file=copied_proc_mdstat_filepath),
                    msg2="",
                )
                with open(copied_proc_mdstat_filepath, "wb") as filehandle:
                    filehandle.write(proc_mdstat_bytes)
                    filehandle.flush()
                # Save mdadm.conf
                mdadm_conf_filepath = os.path.join(self.dest_dir, "mdadm.conf")
                self.ui_manager.display_status(
                    msg1=_("Saving: {file}").format(file=mdadm_conf_filepath), msg2=""
                )
                process, flat_command_string, failed_message = self._run_cancellable(
                    "Saving mdadm.conf",
                    ["mdadm", "--detail", "--scan"],
                    use_c_locale=True,
                    output_filepath=mdadm_conf_filepath,
                    logger=self.logger,
                )
                if process.returncode != 0:
                    # Clonezilla doesn't handle non-zero return code, so to maximize compatibility Rescuezilla doesn't
                    # either
                    self.ui_manager.display_error_message(
                        summary_message=failed_message
                    )
                # Export details for each RAID device
                for raid_dev_key in proc_mdstat_dict.keys():
                    raid_device_query_filepath = os.path.join(
                        self.dest_dir, raid_dev_key + ".txt"
                    )
                    self.ui_manager.display_status(
                        msg1=_("Saving: {file}").format(
                            file=raid_device_query_filepath
                        ),
                        msg2="",
                    )
                    process, flat_command_string, failed_message = (
                        self._run_cancellable(
                            "Saving " + raid_device_query_filepath,
                            [
                                "mdadm",
                                "--query",
                                "--detail",
                                "--export",
                                "/dev/" + raid_dev_key,
                            ],
                            use_c_locale=True,
                            output_filepath=raid_device_query_filepath,
                            logger=self.logger,
                        )
                    )
                    if process.returncode != 0:
                        # Clonezilla doesn't handle non-zero return code, so to maximize compatibility Rescuezilla
                        # doesn't either
                        self.ui_manager.display_error_message(
                            summary_message=failed_message
                        )

        if not self.is_cloning:
            backup_notes_filepath = os.path.join(
                self.dest_dir, "rescuezilla.description.txt"
            )
            if self.backup_notes.strip() != "":
                self.logger.write(
                    "Writing backup description file to " + backup_notes_filepath
                )
                self.ui_manager.display_status(
                    msg1=_("Saving: {file}").format(file=backup_notes_filepath), msg2=""
                )
                with open(backup_notes_filepath, "w", encoding="utf-8") as filehandle:
                    filehandle.write(self.backup_notes)
                    filehandle.flush()

            blkdev_list_filepath = os.path.join(self.dest_dir, "blkdev.list")
            self.ui_manager.display_status(
                msg1=_("Saving: {file}").format(file=blkdev_list_filepath), msg2=""
            )
            process, flat_command_string, failed_message = self._run_cancellable(
                "Saving blkdev.list",
                [
                    "lsblk",
                    "-oKNAME,NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,MODEL",
                    self.selected_drive_key,
                ],
                use_c_locale=True,
                output_filepath=blkdev_list_filepath,
                logger=self.logger,
            )
            if process.returncode != 0:
                with self.summary_message_lock:
                    self.summary_message += failed_message
                self.ui_manager.completed_operation(
                    callable_fn=self.completed_backup,
                    succeeded=False,
                    message=failed_message,
                )
                return False, failed_message

            blkid_list_filepath = os.path.join(self.dest_dir, "blkid.list")
            self.ui_manager.display_status(
                msg1=_("Saving: {file}").format(file=blkid_list_filepath), msg2=""
            )
            blkid_cmd_list = ["blkid"]
            sort_cmd_list = ["sort", "-V"]
            Utility.print_cli_friendly("blkid ", [blkid_cmd_list, sort_cmd_list])
            process, flat_command_string, failed_message = self._run_cancellable(
                "Saving blkid.list",
                ["blkid"],
                use_c_locale=True,
                output_filepath=blkid_list_filepath,
                logger=self.logger,
            )
            if process.returncode != 0:
                with self.summary_message_lock:
                    self.summary_message += failed_message
                self.ui_manager.completed_operation(
                    callable_fn=self.completed_backup,
                    succeeded=False,
                    message=failed_message,
                )
                return False, failed_message

            info_lshw_filepath = os.path.join(self.dest_dir, "Info-lshw.txt")
            self.ui_manager.display_status(
                msg1=_("Saving: {file}").format(file=info_lshw_filepath), msg2=""
            )
            process, flat_command_string, failed_message = self._run_cancellable(
                "Saving Info-lshw.txt",
                ["lshw"],
                use_c_locale=True,
                output_filepath=info_lshw_filepath,
                logger=self.logger,
            )
            if process.returncode != 0:
                self._note_informational_failure(process, flat_command_string)

            info_dmi_txt_filepath = os.path.join(self.dest_dir, "Info-dmi.txt")
            self.ui_manager.display_status(
                msg1=_("Saving: {file}").format(file=info_dmi_txt_filepath), msg2=""
            )
            with open(info_dmi_txt_filepath, "w", encoding="utf-8") as filehandle:
                filehandle.write(
                    "# This image was saved from this machine with DMI info at "
                    + enduser_date
                    + ":\n"
                )
                filehandle.flush()
            process, flat_command_string, failed_message = self._run_cancellable(
                "Saving Info-dmi.txt",
                ["dmidecode"],
                use_c_locale=True,
                output_filepath=info_dmi_txt_filepath,
                logger=self.logger,
            )
            if process.returncode != 0:
                self._note_informational_failure(process, flat_command_string)

            info_lspci_filepath = os.path.join(self.dest_dir, "Info-lspci.txt")
            with open(info_lspci_filepath, "w", encoding="utf-8") as filehandle:
                # TODO: Improve datetime format string.
                filehandle.write(
                    "This image was saved from this machine with PCI info at "
                    + enduser_date
                    + "\n"
                )
                filehandle.write("'lspci' results:\n")
                filehandle.flush()

            process, flat_command_string, failed_message = self._run_cancellable(
                "Appending `lspci` output to Info-lspci.txt",
                ["lspci"],
                use_c_locale=True,
                output_filepath=info_lspci_filepath,
                logger=self.logger,
            )
            if process.returncode != 0:
                self._note_informational_failure(process, flat_command_string)

            msg_delimiter_star_line = (
                "*****************************************************."
            )
            with open(info_lspci_filepath, "a+", encoding="utf-8") as filehandle:
                filehandle.write(msg_delimiter_star_line + "\n")
                filehandle.write("'lspci -n' results:\n")
                filehandle.flush()

            # Show PCI vendor and device codes as numbers instead of looking them up in the PCI ID list.
            process, flat_command_string, failed_message = self._run_cancellable(
                "Appending `lspci -n` output to Info-lspci.txt",
                ["lspci", "-n"],
                use_c_locale=True,
                output_filepath=info_lspci_filepath,
                logger=self.logger,
            )
            if process.returncode != 0:
                self._note_informational_failure(process, flat_command_string)

            info_smart_filepath = os.path.join(self.dest_dir, "Info-smart.txt")
            self.ui_manager.display_status(
                msg1=_("Saving: {file}").format(file=info_smart_filepath), msg2=""
            )
            with open(info_smart_filepath, "w", encoding="utf-8") as filehandle:
                filehandle.write(
                    "This image was saved from this machine with hard drive S.M.A.R.T. info at "
                    + enduser_date
                    + "\n"
                )
                filehandle.write(msg_delimiter_star_line + "\n")
                filehandle.write("For the drive: " + self.selected_drive_key + "\n")
                filehandle.flush()

            # VirtualBox doesn't support smart, so ignoring the exit code here.
            # FIXME: Improve this.
            process, flat_command_string, failed_message = self._run_cancellable(
                "Saving Info-smart.txt",
                ["smartctl", "--all", self.selected_drive_key],
                use_c_locale=True,
                output_filepath=info_smart_filepath,
                logger=self.logger,
            )

            info_os_prober_filepath = os.path.join(self.dest_dir, "Info-OS-prober.txt")
            self.ui_manager.display_status(
                msg1=_("Saving: {file}").format(file=info_os_prober_filepath), msg2=""
            )
            with open(info_os_prober_filepath, "w", encoding="utf-8") as filehandle:
                filehandle.write(
                    "This OS-related info was saved from this machine with os-prober at "
                    + enduser_date
                    + "\n"
                )
                filehandle.flush()
            process, flat_command_string, failed_message = self._run_cancellable(
                "Running os-prober and appending output to Info-OS-prober.txt",
                ["os-prober"],
                use_c_locale=True,
                output_filepath=info_os_prober_filepath,
                logger=self.logger,
            )
            if process.returncode != 0:
                self.logger.write(failed_message)
                # Not considering os-prober exit code as fatal, to match Clonezilla's behavior

            with open(info_os_prober_filepath, "a+", encoding="utf-8") as filehandle:
                filehandle.write(msg_delimiter_star_line + "\n")
                filehandle.write(
                    "This Linux boot related info was saved from this machine with linux-boot-prober at "
                    + enduser_date
                    + "\n"
                )
                filehandle.flush()

            for partition_key in self.partitions_to_backup:
                process, flat_command_string, failed_message = self._run_cancellable(
                    "Running linux-boot-prober for " + partition_key,
                    ["linux-boot-prober", partition_key],
                    use_c_locale=True,
                    output_filepath=info_os_prober_filepath,
                    logger=self.logger,
                )
                if process.returncode != 0:
                    self.logger.write(failed_message)
                    # Not considering os-prober exit code as fatal, to match Clonezilla's behavior

            filepath = os.path.join(self.dest_dir, "Info-packages.txt")
            self.ui_manager.display_status(
                msg1=_("Saving: {file}").format(file=filepath), msg2=""
            )
            # Save Debian package information
            if shutil.which("dpkg") is not None:
                rescuezilla_package_list = [
                    "rescuezilla",
                    "partclone",
                    "util-linux",
                    "gdisk",
                ]
                with open(filepath, "w", encoding="utf-8") as filehandle:
                    filehandle.write(
                        "Image was saved by these Rescuezilla-related packages:\n "
                    )
                    for pkg in rescuezilla_package_list:
                        dpkg_process = subprocess.run(
                            ["dpkg", "--status", pkg],
                            capture_output=True,
                            encoding="utf-8",
                            errors="replace",
                        )
                        if dpkg_process.returncode != 0:
                            continue
                        for line in dpkg_process.stdout.split("\n"):
                            if re.search("^Version: ", line):
                                version = line[len("Version: ") :]
                                filehandle.write(pkg + "-" + version + " ")
                    filehandle.write(
                        "\nSaved by " + self.human_readable_version + ".\n"
                    )

        # TODO: Clonezilla creates a file named "Info-saved-by-cmd.txt" file, to allow users to re-run the exact
        #  command again without going through the wizard. The proposed Rescuezilla approach to this feature is
        #  discussed here: https://github.com/rescuezilla/rescuezilla/issues/106

        filepath = os.path.join(self.dest_dir, "parts")
        self.ui_manager.display_status(
            msg1=_("Saving: {file}").format(file=filepath), msg2=""
        )
        with open(filepath, "w", encoding="utf-8") as filehandle:
            i = 0
            for partition_key in self.partitions_to_backup:
                short_partition_key = re.sub("/dev/", "", partition_key)
                to_backup_dict = self.partitions_to_backup[partition_key]
                is_swap = False
                if (
                    "filesystem" in to_backup_dict.keys()
                    and to_backup_dict["filesystem"] == "swap"
                ):
                    is_swap = True
                if (
                    "type" not in to_backup_dict.keys()
                    or "type" in to_backup_dict.keys()
                    and "extended" != to_backup_dict["type"]
                    and not is_swap
                ):
                    # Clonezilla does not write the extended partition node into the parts file,
                    # nor does it write swap partition node
                    filehandle.write("%s" % short_partition_key)
                    # Ensure no trailing space on final iteration (to match Clonezilla format exactly)
                    if i + 1 != len(self.partitions_to_backup.keys()):
                        filehandle.write(" ")
                i += 1
            # FIXME: This diverges from Clonezilla behavior. It's possible for Rescuezilla to write just a newline for
            # FIXME: eg, disk full of only swap partitions. Rescuezilla can handle restoring such images, but Clonezilla
            # FIXME: cannot (a divergence of behavior).
            filehandle.write("\n")

        filepath = os.path.join(self.dest_dir, "disk")
        self.ui_manager.display_status(
            msg1=_("Saving: {file}").format(file=filepath), msg2=""
        )
        with open(filepath, "w", encoding="utf-8") as filehandle:
            filehandle.write("%s\n" % short_selected_device_node)

        compact_parted_filepath = os.path.join(
            self.dest_dir, short_selected_device_node + "-pt.parted.compact"
        )
        self.ui_manager.display_status(
            msg1=_("Saving: {file}").format(file=compact_parted_filepath), msg2=""
        )
        # Parted drive information with human-readable "compact" units: KB/MB/GB rather than sectors.
        process, flat_command_string, failed_message = self._run_cancellable(
            "Saving " + compact_parted_filepath,
            ["parted", "--script", self.selected_drive_key, "unit", "compact", "print"],
            use_c_locale=True,
            output_filepath=compact_parted_filepath,
            logger=self.logger,
        )
        if process.returncode != 0:
            # Human-readable compact units is not that important.
            print(failed_message)
            if not self.is_cloning:
                self.ui_manager.display_error_message(summary_message=failed_message)

        # Parted drive information with standard sector units. Clonezilla doesn't output easily parsable output using
        # the --machine flag, so for maximum Clonezilla compatibility neither does Rescuezilla.
        parted_filepath = os.path.join(
            self.dest_dir, short_selected_device_node + "-pt.parted"
        )
        self.ui_manager.display_status(
            msg1=_("Saving: {file}").format(file=parted_filepath), msg2=""
        )
        parted_process, flat_command_string, failed_message = self._run_cancellable(
            "Saving " + parted_filepath,
            ["parted", "--script", self.selected_drive_key, "unit", "s", "print"],
            use_c_locale=True,
            output_filepath=parted_filepath,
            logger=self.logger,
        )
        if parted_process.returncode != 0:
            print(failed_message)
            # Clonezilla doesn't consider non-zero parted return code as fatal. Indeed, RAID md devices without a
            # partition table returns an error using parted but Clonezilla is happy to continue. Rescuezilla does the
            # same (but displays the error to the user). For cloning, the not displaying any error message is fine.
            if not self.is_cloning:
                with self.summary_message_lock:
                    self.summary_message += failed_message
                self.ui_manager.display_error_message(summary_message=failed_message)

        if os.path.isdir("/sys/firmware/efi/efivars"):
            # Save EFI NVRAM info. What we need is actually the label
            efi_nvram_filepath = os.path.join(self.dest_dir, "efi-nvram.dat")
            self.ui_manager.display_status(
                msg1=_("Saving: {file}").format(file=efi_nvram_filepath), msg2=""
            )
            process, flat_command_string, failed_message = self._run_cancellable(
                "Saving EFI NVRAM info",
                ["efibootmgr", "--verbose"],
                use_c_locale=True,
                output_filepath=efi_nvram_filepath,
                logger=self.logger,
            )
            if process.returncode != 0:
                self._note_informational_failure(process, flat_command_string)
            elif self.is_cloning:
                self.metadata_only_image_to_annotate.efi_nvram_dat_absolute_path = (
                    efi_nvram_filepath
                )

        parted_dict = Parted.parse_parted_output(parted_process.stdout)
        partition_table = parted_dict["partition_table"]

        # Save MBR for both msdos and GPT disks
        if "gpt" == partition_table or "msdos" == partition_table:
            filepath = os.path.join(self.dest_dir, short_selected_device_node + "-mbr")
            self.ui_manager.display_status(
                msg1=_("Saving: {file}").format(file=filepath), msg2=""
            )
            process, flat_command_string, failed_message = self._run_cancellable(
                "Saving " + filepath,
                [
                    "dd",
                    "if=" + self.selected_drive_key,
                    "of=" + filepath,
                    "bs=512",
                    "count=1",
                ],
                use_c_locale=False,
                logger=self.logger,
            )
            if process.returncode != 0:
                with self.summary_message_lock:
                    self.summary_message += failed_message
                self.ui_manager.completed_operation(
                    callable_fn=self.completed_backup,
                    succeeded=False,
                    message=failed_message,
                )
                return False, failed_message
            if self.is_cloning:
                self.metadata_only_image_to_annotate._mbr_absolute_path = filepath

        if "gpt" == partition_table and not self.is_cloning:
            first_gpt_filename = short_selected_device_node + "-gpt-1st"
            self.ui_manager.display_status(
                msg1=_("Saving: {file}").format(file=first_gpt_filename), msg2=""
            )
            dd_process, flat_command_string, failed_message = self._run_cancellable(
                "Saving " + first_gpt_filename,
                [
                    "dd",
                    "if=" + self.selected_drive_key,
                    "of=" + os.path.join(self.dest_dir, first_gpt_filename),
                    "bs=512",
                    "count=34",
                ],
                use_c_locale=False,
                logger=self.logger,
            )
            if dd_process.returncode != 0:
                with self.summary_message_lock:
                    self.summary_message += failed_message
                self.ui_manager.completed_operation(
                    callable_fn=self.completed_backup,
                    succeeded=False,
                    message=failed_message,
                )
                return False, failed_message

            # From Clonezilla's scripts/sbin/ocs-functions:
            # We need to get the total size of disk so that we can skip and dump the last block:
            # The output of 'parted -s /dev/sda unit s print' is like:
            # --------------------
            # Disk /dev/hda: 16777215s
            # Sector size (logical/physical): 512B/512B
            # Partition Table: gpt
            #
            # Number  Start     End        Size       File system  Name     Flags
            #  1      34s       409640s    409607s    fat32        primary  msftres
            #  2      409641s   4316406s   3906766s   ext2         primary
            #  3      4316407s  15625000s  11308594s  reiserfs     primary
            # --------------------
            # to_seek = "$((${src_disk_size_sec}-33+1))"
            to_skip = parted_dict["capacity"] - 32
            second_gpt_filename = short_selected_device_node + "-gpt-2nd"
            self.ui_manager.display_status(
                msg1=_("Saving: {file}").format(file=second_gpt_filename), msg2=""
            )
            process, flat_command_string, failed_message = self._run_cancellable(
                "Saving " + second_gpt_filename,
                [
                    "dd",
                    "if=" + self.selected_drive_key,
                    "of=" + os.path.join(self.dest_dir, second_gpt_filename),
                    "skip=" + str(to_skip),
                    "bs=512",
                    "count=33",
                ],
                use_c_locale=False,
                logger=self.logger,
            )
            if process.returncode != 0:
                with self.summary_message_lock:
                    self.summary_message += failed_message
                self.ui_manager.completed_operation(
                    callable_fn=self.completed_backup,
                    succeeded=False,
                    message=failed_message,
                )
                return False, failed_message

            # LC_ALL=C sgdisk -b $target_dir_fullpath/$(to_filename ${ihd})-gpt.gdisk /dev/$ihd | tee --append ${OCS_LOGFILE}
            gdisk_filename = short_selected_device_node + "-gpt.gdisk"
            self.ui_manager.display_status(
                msg1=_("Saving: {file}").format(file=gdisk_filename), msg2=""
            )
            process, flat_command_string, failed_message = self._run_cancellable(
                "Saving " + gdisk_filename,
                [
                    "sgdisk",
                    "--backup",
                    os.path.join(self.dest_dir, gdisk_filename),
                    self.selected_drive_key,
                ],
                use_c_locale=True,
                logger=self.logger,
            )
            if process.returncode != 0:
                with self.summary_message_lock:
                    self.summary_message += failed_message
                self.ui_manager.completed_operation(
                    callable_fn=self.completed_backup,
                    succeeded=False,
                    message=failed_message,
                )
                return False, failed_message

            sgdisk_filename = short_selected_device_node + "-gpt.sgdisk"
            self.ui_manager.display_status(
                msg1=_("Saving: {file}").format(file=sgdisk_filename), msg2=""
            )
            process, flat_command_string, failed_message = self._run_cancellable(
                "Saving " + sgdisk_filename,
                ["sgdisk", "--print", self.selected_drive_key],
                use_c_locale=True,
                output_filepath=os.path.join(self.dest_dir, sgdisk_filename),
                logger=self.logger,
            )
            if process.returncode != 0:
                with self.summary_message_lock:
                    self.summary_message += failed_message
                self.ui_manager.completed_operation(
                    callable_fn=self.completed_backup,
                    succeeded=False,
                    message=failed_message,
                )
                return False, failed_message
        elif "msdos" == partition_table:
            # image_save
            first_partition_key, first_partition_offset_bytes = (
                CombinedDriveState.get_first_partition(self.partitions_to_backup)
            )
            # Maximum hidden data to backup is 1024MB
            hidden_data_after_mbr_limit = 1024 * 1024 * 1024
            self.logger.write(
                "Detected first partition is "
                + first_partition_key
                + " at byte offset "
                + str(first_partition_offset_bytes)
                + "\n"
            )
            if first_partition_offset_bytes > hidden_data_after_mbr_limit:
                # If the post-mbr gap is too large, Clonezilla does not backup the data but instead creates a notes file
                post_mbr_gap_sector_count = 2047
                self.logger.write(
                    "Calculated very large hidden data after MBR size, so copying minimal post-MBR gap"
                )
                not_creating_hidden_data_info_filepath = os.path.join(
                    self.dest_dir,
                    short_selected_device_node + "-hidden-data-after-mbr.notes.txt",
                )
                self.ui_manager.display_status(
                    msg1=_("Saving: {file}").format(
                        file=not_creating_hidden_data_info_filepath
                    ),
                    msg2="",
                )
                with open(
                    not_creating_hidden_data_info_filepath, "w", encoding="utf-8"
                ) as filehandle:
                    try:
                        output = (
                            "The hidden data space size ("
                            + str(first_partition_offset_bytes)
                            + " bytes) is larger than the "
                            + str(hidden_data_after_mbr_limit)
                            + " byte limit. Copying minimal post-MBR gap.\n"
                        )
                        filehandle.write(output)
                    except Exception:
                        tb = traceback.format_exc()
                        traceback.print_exc()
                        error_message = (
                            _(
                                "Failed to write hidden data info file. Please confirm it is valid to create the provided file path, and try again."
                            )
                            + "\n\n"
                            + tb
                        )
                        return self.ui_manager.completed_operation(
                            callable_fn=self.completed_backup,
                            succeeded=False,
                            message=error_message,
                        )
                        return False, error_message

            else:
                first_partition_offset_sectors = int(first_partition_offset_bytes / 512)
                post_mbr_gap_sector_count = first_partition_offset_sectors - 1

            if post_mbr_gap_sector_count < 0:
                failed_message = (
                    "Rescuezilla was unable to identify the location of the first partition which indicates "
                    "the program was unable to gather information about the drive correctly. Please report "
                    "this to the Rescuezilla developer, ideally with logs."
                )
                with self.summary_message_lock:
                    self.summary_message += failed_message
                self.ui_manager.completed_operation(
                    callable_fn=self.completed_backup,
                    succeeded=False,
                    message=failed_message,
                )
                return False, failed_message

            hidden_mbr_data_filepath = os.path.join(
                self.dest_dir, short_selected_device_node + "-hidden-data-after-mbr"
            )
            self.ui_manager.display_status(
                msg1=_("Saving: {file}").format(file=hidden_mbr_data_filepath), msg2=""
            )
            process, flat_command_string, failed_message = self._run_cancellable(
                "Saving " + hidden_mbr_data_filepath,
                [
                    "dd",
                    "if=" + self.selected_drive_key,
                    "of=" + hidden_mbr_data_filepath,
                    "skip=1",
                    "bs=512",
                    "count=" + str(post_mbr_gap_sector_count),
                ],
                use_c_locale=False,
                logger=self.logger,
            )
            if process.returncode != 0:
                with self.summary_message_lock:
                    self.summary_message += failed_message
                self.ui_manager.completed_operation(
                    callable_fn=self.completed_backup,
                    succeeded=False,
                    message=failed_message,
                )
                return False, failed_message
            if self.is_cloning:
                self.metadata_only_image_to_annotate.post_mbr_gap_dict[
                    "absolute_path"
                ] = hidden_mbr_data_filepath

        else:
            self.logger.write("Partition table is: " + partition_table)

        # Parted sees drives with direct filesystem applied as loop partition table.
        if partition_table is not None and partition_table != "loop":
            sfdisk_filepath = os.path.join(
                self.dest_dir, short_selected_device_node + "-pt.sf"
            )
            self.ui_manager.display_status(
                msg1=_("Saving: {file}").format(file=sfdisk_filepath), msg2=""
            )
            process, flat_command_string, failed_message = self._run_cancellable(
                "Saving " + sfdisk_filepath,
                ["sfdisk", "--dump", self.selected_drive_key],
                output_filepath=sfdisk_filepath,
                use_c_locale=True,
                logger=self.logger,
            )
            if process.returncode != 0:
                print(failed_message)
                if not self.is_cloning:
                    with self.summary_message_lock:
                        self.summary_message += failed_message
                    # Matches Clonezilla by not considering sfdisk failure as fatal.
                    self.ui_manager.display_error_message(
                        summary_message=failed_message
                    )

        filepath = os.path.join(self.dest_dir, short_selected_device_node + "-chs.sf")
        self.ui_manager.display_status(
            msg1=_("Saving: {file}").format(file=filepath), msg2=""
        )
        process, flat_command_string, failed_message = self._run_cancellable(
            "Retrieving disk geometry with sfdisk ",
            ["sfdisk", "--show-geometry", self.selected_drive_key],
            use_c_locale=True,
            logger=self.logger,
        )
        if process.returncode != 0:
            self.logger.write(failed_message)
            with self.summary_message_lock:
                self.summary_message += (
                    "Failed to retrieve disk geometry for "
                    + self.selected_drive_key
                    + "."
                )
            self.ui_manager.completed_operation(
                callable_fn=self.completed_backup,
                succeeded=False,
                message=failed_message,
            )
            return False, failed_message
        else:
            geometry_dict = Sfdisk.parse_sfdisk_show_geometry(process.stdout)
            with open(filepath, "w", encoding="utf-8") as filehandle:
                for key in geometry_dict.keys():
                    output = key + "=" + str(geometry_dict[key])
                    self.logger.write(output)
                    filehandle.write("%s\n" % output)
            if self.is_cloning:
                self.metadata_only_image_to_annotate.sfdisk_chs_dict = geometry_dict

        if not self.is_cloning:
            # Query all Physical Volumes (PV), Volume Group (VG) and Logical Volume (LV). See unit test for a worked example.
            # TODO: In the Rescuezilla application architecture, this LVM information is best extracted during the drive
            # TODO: query step, and then integrated into the "combined drive state" dictionary. Doing it during the backup
            # TODO: process matches how Clonezilla does it, which is sufficient for now.
            # FIXME: This section is duplicated in partitions_to_restore.py.
            # Start the Logical Volume Manager (LVM). Caller raises Exception on failure
            Lvm.start_lvm2(self.logger)
            relevant_vg_name_dict = {}
            vg_state_dict = Lvm.get_volume_group_state_dict(self.logger)
            for partition_key in list(self.partitions_to_backup.keys()):
                for report_dict in vg_state_dict["report"]:
                    for vg_dict in report_dict["vg"]:
                        if "pv_name" in vg_dict.keys() and (
                            partition_key == vg_dict["pv_name"]
                            or self.selected_drive_key == vg_dict["pv_name"]
                        ):
                            if "vg_name" in vg_dict.keys():
                                vg_name = vg_dict["vg_name"]
                            else:
                                self.ui_manager.display_error_message(
                                    summary_message=_(
                                        "Could not find volume group name vg_name in {data}"
                                    ).format(data=str(vg_dict))
                                )
                                # TODO: Re-evaluate how exactly Clonezilla uses /NOT_FOUND and whether introducing it here
                                # TODO: could improve Rescuezilla/Clonezilla interoperability.
                                continue
                            if "pv_uuid" in vg_dict.keys():
                                pv_uuid = vg_dict["pv_uuid"]
                            else:
                                self.ui_manager.display_error_message(
                                    summary_message=_(
                                        "Could not find physical volume UUID pv_uuid in {data}"
                                    ).format(data=str(vg_dict))
                                )
                                continue
                            relevant_vg_name_dict[vg_name] = partition_key
                            lvm_vg_dev_list_filepath = os.path.join(
                                self.dest_dir, "lvm_vg_dev.list"
                            )
                            self.ui_manager.display_status(
                                msg1=_("Saving: {file}").format(
                                    file=lvm_vg_dev_list_filepath
                                ),
                                msg2="",
                            )
                            with open(
                                lvm_vg_dev_list_filepath, "a+", encoding="utf-8"
                            ) as filehandle:
                                if partition_key == vg_dict["pv_name"]:
                                    filehandle.write(
                                        vg_name
                                        + " "
                                        + partition_key
                                        + " "
                                        + pv_uuid
                                        + "\n"
                                    )
                                elif self.selected_drive_key == vg_dict["pv_name"]:
                                    filehandle.write(
                                        vg_name
                                        + " "
                                        + self.selected_drive_key
                                        + " "
                                        + pv_uuid
                                        + "\n"
                                    )

            lv_state_dict = Lvm.get_logical_volume_state_dict(self.logger)
            for report_dict in lv_state_dict["report"]:
                for lv_dict in report_dict["lv"]:
                    # Only consider VGs that match the partitions to backup list
                    if (
                        "vg_name" in lv_dict.keys()
                        and lv_dict["vg_name"] in relevant_vg_name_dict.keys()
                    ):
                        vg_name = lv_dict["vg_name"]
                        if "lv_path" in lv_dict.keys():
                            lv_path = lv_dict["lv_path"]
                        else:
                            self.ui_manager.display_error_message(
                                summary_message=_("Could not find lv_path name in {data}").format(
                                    data=str(lv_dict)
                                )
                            )
                            continue
                        file_command_process, flat_command_string, failed_message = (
                            self._run_cancellable(
                                "logical volume file info",
                                ["file", "--dereference", "--special-files", lv_path],
                                use_c_locale=True,
                                logger=self.logger,
                            )
                        )
                        if file_command_process.returncode != 0:
                            with self.summary_message_lock:
                                self.summary_message += failed_message
                            self.ui_manager.completed_operation(
                                callable_fn=self.completed_backup,
                                succeeded=False,
                                message=failed_message,
                            )
                            return False, failed_message

                        output = file_command_process.stdout.split(" ", maxsplit=1)[
                            1
                        ].strip()
                        lvm_logv_list_filepath = os.path.join(
                            self.dest_dir, "lvm_logv.list"
                        )
                        self.ui_manager.display_status(
                            msg1=_("Saving: {file}").format(
                                file=lvm_logv_list_filepath
                            ),
                            msg2="",
                        )
                        # Append to file
                        with open(
                            lvm_logv_list_filepath, "a+", encoding="utf-8"
                        ) as filehandle:
                            filehandle.write(lv_path + "  " + output + "\n")

                        if "lv_dm_path" in lv_dict.keys():
                            # Device mapper path, eg /dev/mapper/vgtest-lvtest
                            lv_dm_path = lv_dict["lv_dm_path"]
                        else:
                            failed_message = "Could not find lv_dm_path name in " + str(
                                lv_dict
                            )
                            self.ui_manager.completed_operation(
                                callable_fn=self.completed_backup,
                                succeeded=False,
                                message=failed_message,
                            )
                            return False, failed_message

                        if (
                            lv_dm_path in self.drive_state.keys()
                            and "partitions" in self.drive_state[lv_dm_path].keys()
                        ):
                            # Remove the partition key associated with the volume group that contains this LVM logical volume
                            # eg, /dev/sdc1 with detected filesystem, and replace it with  the logical volume filesystem.
                            # In other words, don't backup both the /dev/sdc1 device node AND the /dev/mapper node.
                            long_partition_key = relevant_vg_name_dict[
                                lv_dict["vg_name"]
                            ]
                            self.partitions_to_backup.pop(long_partition_key, None)
                            for logical_volume in self.drive_state[lv_dm_path][
                                "partitions"
                            ].keys():
                                # Use the system drive state to get the exact filesystem for this /dev/mapper/ node,
                                # as derived from multiple sources (parted, lsblk etc) like how Clonezilla does it.
                                self.partitions_to_backup[lv_path] = self.drive_state[
                                    lv_dm_path
                                ]["partitions"][logical_volume]
                                self.partitions_to_backup[lv_path]["type"] = "part"

                        lvm_vgname_filepath = os.path.join(
                            self.dest_dir, "lvm_" + vg_name + ".conf"
                        )
                        # TODO: Evaluate the Clonezilla message from 2013 message that this command won't work on NFS
                        # TODO: due to a vgcfgbackup file lock issue.
                        self.ui_manager.display_status(
                            msg1=_("Saving: {file}").format(file=lvm_vgname_filepath),
                            msg2="",
                        )
                        vgcfgbackup_process, flat_command_string, failed_message = (
                            self._run_cancellable(
                                "Saving LVM VG config " + lvm_vgname_filepath,
                                ["vgcfgbackup", "--file", lvm_vgname_filepath, vg_name],
                                use_c_locale=True,
                                logger=self.logger,
                            )
                        )
                        if vgcfgbackup_process.returncode != 0:
                            with self.summary_message_lock:
                                self.summary_message += failed_message
                            self.ui_manager.completed_operation(
                                callable_fn=self.completed_backup,
                                succeeded=False,
                                message=failed_message,
                            )
                            return False, failed_message

        filepath = os.path.join(self.dest_dir, "dev-fs.list")
        self.ui_manager.display_status(
            msg1=_("Saving: {file}").format(file=filepath), msg2=""
        )
        with open(filepath, "w", encoding="utf-8") as filehandle:
            filehandle.write("# <Device name>   <File system>\n")
            filehandle.write(
                "# The file systems detected below are a combination of several sources. The values may differ from `blkid` and `parted`.\n"
            )
            for partition_key in self.partitions_to_backup.keys():
                filesystem = self.partitions_to_backup[partition_key]["filesystem"]
                filehandle.write("%s %s\n" % (partition_key, filesystem))

        # Determine the size of each partition, and the total size. This is used for the weighted progress bar
        total_size = 0
        for partition_key in self.partitions_to_backup.keys():
            size = self.partitions_to_backup[partition_key]["size"]
            self.partitions_to_backup[partition_key]["cumulative_bytes"] = total_size
            total_size += size

        self._wait_to_copy_partitions()
        loop_result = self._backup_partitions(env=env, total_size=total_size)
        if loop_result is not None:
            return loop_result

        if self.requested_stop:
            self.ui_manager.completed_operation(
                callable_fn=self.completed_backup,
                succeeded=False,
                message=_("User requested operation to stop."),
            )
            return False, _("User requested operation to stop.")

        i += 1
        sleep(1.0)

        """
            partclone_cmd_list = ["partclone", "--logfile", "/tmp/rescuezilla_logfile.txt", "--overwrite", "/dev/"]

              if [ "$fs_p" != "dd" ]; then
    cmd_partclone="partclone.${fs_p} $PARTCLONE_SAVE_OPT -L $partclone_img_info_tmp -c -s $source_dev --output - | $compress_prog_opt"
  else
    # Some parameters for partclone.dd are not required. Here "-c" is not provided by partclone.dd when saving.
    cmd_partclone="partclone.${fs_p} $PARTCLONE_SAVE_OPT --buffer_size ${partclone_dd_bs} -L $partclone_img_info_tmp -s $source_dev --output - | $compress_prog_opt"
  fi
  case "$VOL_LIMIT" in
    [1-9]*)
       # $tgt_dir/${tgt_file}.${fs_pre}-img. is prefix, the last "." is necessary make the output file is like hda1.${fs_pre}-img.aa, hda1.${fs_pre}-img.ab. We do not add -d to make it like hda1.${fs_pre}-img.00, hda1.${fs_pre}-img.01, since it will confuse people that it looks like created by partimage (hda1.${fs_pre}-img.000, hda1.${fs_pre}-img.001)
       cmd_partclone="${cmd_partclone} | split -a $split_suf_len -b ${VOL_LIMIT}MB - $tgt_dir/$(to_filename ${tgt_file}).${fs_pre}-img.${comp_suf}. 2> $split_error"
       ;;
    *)
       cmd_partclone="${cmd_partclone} > $tgt_dir/$(to_filename ${tgt_file}).${fs_pre}-img.${comp_suf} 2> $split_error"
       ;;
  esac
  echo "Run partclone: $cmd_partclone" | tee --append ${OCS_LOGFILE}
  LC_ALL=C eval "(${cmd_partclone} && exit \${PIPESTATUS[0]})"


            cmd_partimage = "partimage $DEFAULT_PARTIMAGE_SAVE_OPT $PARTIMAGE_SAVE_OPT -B gui=no save $source_dev stdout | $compress_prog_opt"
            #case
            #"$VOL_LIMIT" in
            #[1 - 9] *)
            # "$tgt_dir/${tgt_file}." is prefix, the last "." is necessary
            # make the output file is like hda1.aa, hda1.ab.
            # We do not add -d to make it like hda1.00, hda1.01, since it will confuse people that it looks like created by partimage (hda1.000, hda1.001)
            cmd_partimage = "${cmd_partimage} | split -a $split_suf_len -b ${VOL_LIMIT}MB - $tgt_dir/${tgt_file}."
            """

        # Do checksum
        # IMG_ID=$(LC_ALL=C sha512sum $img_dir/clonezilla-img | awk -F" " '{print $1}')" >> $img_dir/Info-img-id.txt

        if not self.is_cloning:
            # v2.3.2: wait for the destination drive HERE (worker thread, with a
            # visible status) instead of inside the final umount, which runs on
            # the GTK thread and froze the window for minutes on slow USB disks.
            self._flush_destination_writes()

        # SeekZilla differential backup: link this folder to its base image.
        is_manifest_ok, manifest_message = self._finalize_rzdiff_manifest()
        if not is_manifest_ok:
            self.failed_partition_count += 1
            self._add_summary(manifest_message + "\n")
            self.ui_manager.completed_operation(
                callable_fn=self.completed_backup,
                succeeded=False,
                message=manifest_message,
            )
            return False, manifest_message

        self.ui_manager.completed_operation(
            callable_fn=self.completed_backup, succeeded=True, message=""
        )
        return True, ""

    def _backup_partitions(self, env, total_size):
        """Save every selected partition in order (v2.3.2: extracted from _do_backup_inner).

        A partition whose image fails is recorded (failed_partition_count,
        failed_partition_details, summary) and the loop CONTINUES with the next
        partition. Returns None when the loop ran to the end, or a
        (False, message) tuple when the whole backup must stop (cancel, a
        failing umount/mount check, a missing partclone; completed_operation was
        already called).
        """
        partition_number = 0
        for partition_key in self.partitions_to_backup.keys():
            if self.requested_stop:
                self.ui_manager.completed_operation(
                    callable_fn=self.completed_backup,
                    succeeded=False,
                    message=_("User requested operation to stop."),
                )
                return False, _("User requested operation to stop.")
            self.ui_manager.display_status(msg1="", msg2="")
            partition_number += 1
            total_progress_float = Utility.calculate_progress_ratio(
                current_partition_completed_percentage=0,
                current_partition_bytes=self.partitions_to_backup[partition_key][
                    "size"
                ],
                cumulative_bytes=self.partitions_to_backup[partition_key][
                    "cumulative_bytes"
                ],
                total_bytes=total_size,
                image_number=partition_number,
                num_partitions=len(self.partitions_to_backup),
            )
            self.ui_manager.update_progress_bar(fraction=total_progress_float)
            self._set_phase(
                _("Preparing to back up {partition}...").format(partition=partition_key)
            )
            is_unmounted, message = Utility.umount_warn_on_busy(
                partition_key, skip_if_not_mounted=True
            )
            if not is_unmounted:
                self.logger.write(message)
                with self.summary_message_lock:
                    self.summary_message += message + "\n"
                self.ui_manager.completed_operation(
                    callable_fn=self.completed_backup, succeeded=False, message=message
                )
                return False, message

            short_device_node = re.sub("/dev/", "", partition_key)
            short_device_node = re.sub("/", "-", short_device_node)
            filesystem = self.partitions_to_backup[partition_key]["filesystem"]

            if (
                "type" in self.partitions_to_backup[partition_key].keys()
                and "extended" in self.partitions_to_backup[partition_key]["type"]
            ):
                self.logger.write(
                    "Detected "
                    + partition_key
                    + " as extended partition. Backing up EBR"
                )
                filepath = os.path.join(self.dest_dir, short_device_node + "-ebr")
                self.ui_manager.display_status(
                    msg1=_("Saving: {file}").format(file=filepath), msg2=""
                )
                process, flat_command_string, failed_message = self._run_cancellable(
                    "Saving " + filepath,
                    [
                        "dd",
                        "if=" + partition_key,
                        "of=" + filepath,
                        "bs=512",
                        "count=1",
                    ],
                    use_c_locale=False,
                    logger=self.logger,
                )
                if process.returncode != 0:
                    with self.summary_message_lock:
                        self.summary_message += failed_message
                    self.ui_manager.completed_operation(
                        callable_fn=self.completed_backup,
                        succeeded=False,
                        message=failed_message,
                    )
                    return False, failed_message

                # TODO: Handle exit code
                if self.is_cloning:
                    self.metadata_only_image_to_annotate.ebr_dict = {
                        "short_device_node": short_device_node,
                        "absolute_path": filepath,
                    }
                continue

            if filesystem == "swap":
                filepath = os.path.join(
                    self.dest_dir, "swappt-" + short_device_node + ".info"
                )
                self.ui_manager.display_status(
                    msg1=_("Saving: {file}").format(file=filepath), msg2=""
                )
                with open(filepath, "w", encoding="utf-8") as filehandle:
                    uuid = ""
                    label = ""
                    if "uuid" in self.partitions_to_backup[partition_key].keys():
                        uuid = self.partitions_to_backup[partition_key]["uuid"]
                    if "label" in self.partitions_to_backup[partition_key].keys():
                        label = self.partitions_to_backup[partition_key]["label"]
                    filehandle.write('UUID="%s"\n' % uuid)
                    filehandle.write('LABEL="%s"\n' % label)
                    with self.summary_message_lock:
                        self.summary_message += (
                            _(
                                "Successful backup of swap partition {partition_name}"
                            ).format(partition_name=partition_key)
                            + "\n"
                        )
                    if self.is_cloning:
                        self.metadata_only_image_to_annotate.image_format_dict_dict[
                            short_device_node
                        ] = Swappt.parse_swappt_info(
                            Utility.read_file_into_string(filepath)
                        )
                        self.metadata_only_image_to_annotate.image_format_dict_dict[
                            short_device_node
                        ]["type"] = "swap"
                        self.metadata_only_image_to_annotate.image_format_dict_dict[
                            short_device_node
                        ]["prefix"] = short_device_node
                        self.metadata_only_image_to_annotate.image_format_dict_dict[
                            short_device_node
                        ]["is_lvm_logical_volume"] = False
                continue

            if filesystem == "ntfs":
                part_size_bytes = self.partitions_to_backup[partition_key].get("size", 0) or 0
                if part_size_bytes > NTFS_BOOT_RESERVED_MAX_BYTES:
                    self._log(
                        "Skipping Windows boot-reserved check for large NTFS partition "
                        + partition_key
                        + " ("
                        + str(part_size_bytes)
                        + " bytes > "
                        + str(NTFS_BOOT_RESERVED_MAX_BYTES)
                        + ")\n"
                    )
                else:
                    self._set_phase(
                        _("Checking whether {partition} is a Windows boot partition...").format(
                            partition=partition_key
                        )
                    )
                    # Create Clonezilla's NTFS boot reserved partition "sda1.info"
                    tmp_mount = "/tmp/rescuezilla.ntfs.mount"
                    with _NTFS_CHECK_MOUNT_LOCK:
                        is_success, message, is_partition_windows_boot_reserved = (
                            self.is_partition_windows_boot_reserved(partition_key, tmp_mount)
                        )
                    if not is_success:
                        with self.summary_message_lock:
                            self.summary_message += message + "\n"
                        self.ui_manager.completed_operation(
                            callable_fn=self.completed_backup,
                            succeeded=False,
                            message=message,
                        )
                        return False, message
                    if is_partition_windows_boot_reserved:
                        partition_info_filepath = os.path.join(
                            self.dest_dir, short_device_node + ".info"
                        )
                        self.ui_manager.display_status(
                            msg1=_("Saving: {file}").format(file=partition_info_filepath),
                            msg2="",
                        )
                        self.logger.write(
                            "Detected partition "
                            + partition_key
                            + " is a Windows NTFS boot reserved partition. Writing "
                            + partition_info_filepath
                        )
                        with open(
                            partition_info_filepath, "w", encoding="utf-8"
                        ) as filehandle:
                            try:
                                output = "PARTITION_TYPE=Win_boot_reserved\n"
                                filehandle.write(output)
                            except Exception:
                                tb = traceback.format_exc()
                                traceback.print_exc()
                                error_message = (
                                    _(
                                        "Failed to write NTFS boot reserve file. Please confirm it is valid to create the provided file path, and try again."
                                    )
                                    + "\n\n"
                                    + tb
                                )
                                self.ui_manager.completed_operation(
                                    callable_fn=self.completed_backup,
                                    succeeded=False,
                                    message=error_message,
                                )
                                return False, error_message

            partition_result = self._backup_partition_image(
                partition_key=partition_key,
                short_device_node=short_device_node,
                filesystem=filesystem,
                env=env,
                total_size=total_size,
                partition_number=partition_number,
            )
            if partition_result is not None:
                return partition_result

        if self.failed_partition_details:
            names = ", ".join(key for key, _reason in self.failed_partition_details)
            if self.succeeded_partition_count > 0:
                self._add_summary(
                    _(
                        "{count} partition(s) could not be saved: {partitions}. The other partitions were saved."
                    ).format(count=len(self.failed_partition_details), partitions=names)
                    + "\n"
                )
            else:
                self._add_summary(
                    _(
                        "{count} partition(s) could not be saved: {partitions}."
                    ).format(count=len(self.failed_partition_details), partitions=names)
                    + "\n"
                )
        return None

    # ------------------------------------------------------------------
    # SeekZilla Phase 3: per-partition image (full / differential)
    # ------------------------------------------------------------------

    def _reset_rzdiff_state(self):
        """Reset per-drive differential bookkeeping (called at each do_backup)."""
        self.diff_base_dir = getattr(self, "diff_base_dir", None) or None
        dest_dir = getattr(self, "dest_dir", None)
        refusal = None
        if self.diff_base_dir and dest_dir:
            base_real = os.path.realpath(self.diff_base_dir)
            dest_real = os.path.realpath(dest_dir)
            # Never overwrite the base itself; inside base_real only a direct
            # child of `<base>/snapshots/` (SeekZilla Backup-Set layout) is allowed,
            # and only when the base is a backup-set ROOT (never a snapshot such
            # as `<set>/snapshots/F-full/snapshots/X`, which nothing would find).
            allowed_snapshot_parent = os.path.join(
                base_real, BACKUP_SET_SNAPSHOTS_DIRNAME
            )
            is_valid_snapshot_child = (
                os.path.dirname(dest_real) == allowed_snapshot_parent
                and os.path.basename(dest_real) not in ("", ".", "..")
                and not is_backup_set_snapshot_dir(base_real)
            )
            if base_real == dest_real or (
                dest_real.startswith(base_real + os.sep) and not is_valid_snapshot_child
            ):
                refusal = _(
                    "Refusing differential backup: destination {destination} is inside its "
                    "base {base}. Nothing was written. Choose a backup-set folder (not a folder "
                    "inside it) as the destination and try again."
                ).format(destination=dest_dir, base=self.diff_base_dir)
                print(refusal)
                self.diff_base_dir = None
        self.rzdiff_partitions = collections.OrderedDict()
        self.rzdiff_full_partitions = collections.OrderedDict()
        # v2.4.1: {short now: short in base} when the drive was renamed since
        # the base (e.g. nvme0n1 <-> nvme1n1); None = same name. Same rule as
        # the Step 4/5 preview (backup_set.map_renamed_partitions).
        self.diff_base_part_map = None
        if self.diff_base_dir:
            self.diff_base_part_map = self._compute_diff_base_part_map()
        # The caller must FAIL the backup when this is set: the user asked
        # for a differential backup, never silently save a full one instead.
        self.rzdiff_refusal_message = refusal
        return refusal

    def _compute_diff_base_part_map(self):
        import backup_set as _bset

        drive_key = getattr(self, "selected_drive_key", None)
        drive_state = getattr(self, "drive_state", None) or {}
        live_parts = (
            (drive_state.get(drive_key) or {}).get("partitions")
            if isinstance(drive_state, dict)
            else None
        ) or {}
        try:
            rename = _bset.map_renamed_partitions(self.diff_base_dir, drive_key, live_parts)
        except Exception as exc:  # never guess a pairing
            print("Unable to pair partitions with the base: " + str(exc))
            return {"base_disk": None, "map": {}, "unmatched": {}}
        if rename is not None:
            print(
                "Differential base was taken as "
                + str(rename.get("base_disk"))
                + "; partition pairing: "
                + json.dumps(dict(rename.get("map") or {}), sort_keys=True)
                + " not paired: "
                + json.dumps(dict(rename.get("unmatched") or {}), sort_keys=True)
            )
        return rename

    def _add_summary(self, text: str):
        with self.summary_message_lock:
            self.summary_message += text

    def _pump_partclone_progress(
        self,
        p_partclone,
        partition_key,
        status_message,
        total_size,
        partition_number,
        on_cancel,
    ) -> str:
        """Read partclone's stderr until EOF, updating progress; returns the stderr text.

        On user cancel the partition's processes are terminated/reaped, then
        `on_cancel()` (partial-output cleanup) runs and _BackupCancelledError is raised.

        v2.3.2: the returned text omits partclone's repeated progress lines
        (PartcloneStderrRecorder); every line counts as progress for the stall
        watchdog, and partclone status lines such as "Calculating bitmap...
        Please wait..." are shown in the GUI (that step prints nothing else and
        can take a long time on big btrfs filesystems).
        """
        recorder = PartcloneStderrRecorder()
        self._set_phase(status_message, show=False)
        while True:
            if self.requested_stop:
                self._terminate_and_wait_partition_procs(partition_key)
                on_cancel()
                raise _BackupCancelledError()
            output = p_partclone.stderr.readline()
            if not output and p_partclone.poll() is not None:
                break
            if output:
                recorder.add(output)
                self._touch_progress()
                temp_dict = Partclone.parse_partclone_output(output)
                if "status" in temp_dict.keys():
                    self.ui_manager.update_progress_status(
                        message=status_message + "\n\n" + output.strip()
                    )
                if "completed" in temp_dict.keys():
                    part_info = self.partitions_to_backup.get(partition_key, {})
                    total_progress_float = Utility.calculate_progress_ratio(
                        current_partition_completed_percentage=temp_dict["completed"]
                        / 100.0,
                        current_partition_bytes=part_info.get("size", 0),
                        cumulative_bytes=part_info.get("cumulative_bytes", 0),
                        total_bytes=total_size,
                        image_number=partition_number,
                        num_partitions=len(self.partitions_to_backup),
                    )
                    self.ui_manager.update_progress_bar(fraction=total_progress_float)
                if "remaining" in temp_dict.keys():
                    self.ui_manager.update_progress_status(
                        message=status_message + "\n\n" + output
                    )
        return recorder.text()

    def _try_diff_partition_backup(
        self,
        partition_key,
        short_device_node,
        filesystem,
        compression_format,
        partclone_cmd_list,
        uses_partclone_fs,
        env,
        total_size,
        partition_number,
    ):
        """Attempt a differential backup of one partition against self.diff_base_dir.

        Returns (outcome, reason):
          ("diff", None)    differential image written and recorded for the manifest
          ("failed", None)  pipeline failed (already reported, outputs removed)
          ("full", reason)  not eligible / incompatible: caller runs the full pipeline
        Raises _BackupCancelledError on user cancel (partial outputs removed).
        Nothing is ever written inside the base directory.
        """
        base_dir = self.diff_base_dir
        rename = getattr(self, "diff_base_part_map", None)
        base_short = None
        if rename is not None:
            base_short = (rename.get("map") or {}).get(short_device_node)
        if rename is not None and base_short is None:
            elig = {
                "eligible": False,
                "reason": RZDIFF_REASON_NOT_PAIRED,
                "detail": str((rename.get("unmatched") or {}).get(short_device_node, "")),
            }
        else:
            elig = check_diff_eligibility(
                base_dir,
                short_device_node,
                filesystem,
                compression_format,
                is_cloning=self.is_cloning,
                uses_partclone_fs=uses_partclone_fs,
                base_short_device_node=base_short,
            )
        if not elig["eligible"]:
            notice = _(
                "Differential backup not possible for {partition} ({reason}: {detail}); "
                "saving a full image of this partition instead."
            ).format(
                partition=partition_key, reason=str(elig["reason"]), detail=str(elig["detail"])
            )
            self._log(notice + "\n")  # technical (code + detail) for the log
            self._add_summary(
                diff_full_reason_text(elig["reason"], partition_key, str(elig["detail"])) + "\n"
            )
            return "full", elig["reason"]

        meta_path, diff_seekidx_path, diff_prefix = get_rzdiff_partition_paths(
            self.dest_dir, short_device_node, filesystem, compression_format
        )
        fd, stats_json_path = tempfile.mkstemp(
            prefix="rzdiff-stats-" + short_device_node + "-", suffix=".json"
        )
        os.close(fd)

        def _cleanup():
            for failed in remove_rzdiff_partition_files(
                meta_path, diff_seekidx_path, stats_json_path, diff_prefix
            ):
                self._log("Unable to remove: " + failed)
                self._add_summary(_("Unable to remove: {path}").format(path=failed) + "\n")

        writer_cmd_list = build_diff_writer_cmd_list(
            elig["base_bhash_path"],
            meta_path,
            diff_seekidx_path,
            elig["base_header_sha256_hex"],
            compression_format,
            self.compression_dict["level"],
            stats_json_path,
        )
        split_cmd_list = [
            "split",
            "--suffix-length=2",
            "--bytes=4GB",
            "-",
            diff_prefix,
        ]
        status_message = _(
            "Differential backup of {partition_name} ({filesystem}) to {destination} (base: {base})"
        ).format(
            partition_name=partition_key,
            filesystem=filesystem,
            destination=diff_prefix,
            base=base_dir,
        )
        self.ui_manager.update_main_statusbar(message=status_message)
        self._log(status_message + "\n")
        flat_command_string = Utility.print_cli_friendly(
            "Running ", [partclone_cmd_list, writer_cmd_list, split_cmd_list]
        )
        comp_stderr_file = tempfile.TemporaryFile(mode="w+b")
        split_stderr_file = tempfile.TemporaryFile(mode="w+b")
        p_partclone = None
        partclone_stderr = ""
        comp_rc = None
        split_rc = None
        writer_stderr = ""
        split_stderr = ""
        try:
            try:
                p_partclone, p_comp, p_split = spawn_backup_pipeline(
                    partclone_cmd_list,
                    writer_cmd_list,
                    split_cmd_list,
                    env,
                    comp_stderr_file,
                    split_stderr_file,
                )
            except Exception:
                _cleanup()
                raise
            with self._proc_lock:
                self.proc["partclone_backup_" + partition_key] = p_partclone
                self.proc["compression_" + partition_key] = p_comp
                self.proc["split_" + partition_key] = p_split

            partclone_stderr = self._pump_partclone_progress(
                p_partclone,
                partition_key,
                self._shown_status(status_message, partition_key, filesystem),
                total_size,
                partition_number,
                on_cancel=_cleanup,
            )
            if p_partclone.stderr is not None:
                try:
                    p_partclone.stderr.close()
                except Exception:
                    pass
            pc_rc = p_partclone.wait()
            comp_rc = p_comp.wait()
            split_rc = p_split.wait()
            self._log(
                "Differential pipeline exit codes ("
                + partition_key
                + "): partclone="
                + str(pc_rc)
                + " diff_writer="
                + str(comp_rc)
                + " split="
                + str(split_rc)
                + "\n"
            )
            if self.requested_stop:
                self._terminate_and_wait_partition_procs(partition_key)
                _cleanup()
                raise _BackupCancelledError()
            comp_stderr_file.seek(0)
            writer_stderr = (
                comp_stderr_file.read(65536).decode("utf-8", errors="replace").strip()
            )
            split_stderr_file.seek(0)
            split_stderr = (
                split_stderr_file.read(65536).decode("utf-8", errors="replace").strip()
            )
        finally:
            for fh in (comp_stderr_file, split_stderr_file):
                try:
                    fh.close()
                except Exception:
                    pass

        if comp_rc == RZDIFF_EXIT_FALLBACK_FULL:
            # The new partition cannot be diffed against this base (resized, other
            # filesystem, other chunk geometry...). diff_writer wrote nothing, but
            # remove anything that could exist and redo it as a full image.
            self._terminate_and_wait_partition_procs(partition_key)
            _cleanup()
            notice = _(
                "Differential backup fallback for {partition}: the partition is not compatible "
                "with base image {base} ({details}). Saving a full image of this partition instead."
            ).format(
                partition=partition_key,
                base=str(base_dir),
                details=writer_stderr or "diff_writer exit code 42",
            )
            self._log(notice + "\n")  # technical details for the log
            self._add_summary(
                diff_full_reason_text(RZDIFF_REASON_FALLBACK, partition_key, writer_stderr) + "\n"
            )
            return "full", RZDIFF_REASON_FALLBACK

        if p_partclone.returncode == 0 and comp_rc == 0 and split_rc == 0:
            stats = None
            try:
                with open(stats_json_path, "r", encoding="utf-8") as fh:
                    stats = json.load(fh)
            except (OSError, ValueError) as exc:
                self._log("Unable to read differential stats " + stats_json_path + ": " + str(exc))
            try:
                os.remove(stats_json_path)
            except OSError:
                pass
            telemetry_lines = [
                line.strip()
                for line in writer_stderr.splitlines()
                if line.strip().startswith(SEEKABLE_DIFF_STATS_PREFIX)
            ]
            if not telemetry_lines and isinstance(stats, dict):
                telemetry_lines = [
                    SEEKABLE_DIFF_STATS_PREFIX + " " + json.dumps(stats, sort_keys=True)
                ]
            for line in telemetry_lines:
                self._log("Differential telemetry (" + partition_key + "): " + line + "\n")

            _bh, _df, _ds = _import_diff_modules()
            entry = _df.make_partition_entry(
                short_part=short_device_node,
                fs=filesystem,
                compression=compression_format,
                base_bhash_sha256=elig["base_bhash_sha256"],
                base_image_prefix=elig["base_image_prefix"],
                base_part=elig.get("base_short"),
            )
            entry["mode"] = "diff"
            entry["base_header_sha256"] = elig["base_header_sha256_hex"]
            if isinstance(stats, dict):
                entry["stats"] = {
                    key: stats.get(key)
                    for key in (
                        "num_chunks",
                        "changed_chunks",
                        "unchanged_chunks",
                        "empty_chunks",
                        "used_bytes",
                        "delta_bytes",
                        "compressed_bytes",
                        "saved_pct",
                    )
                }
            self.rzdiff_partitions[short_device_node] = entry
            self.succeeded_partition_count += 1
            changed_text = ""
            if isinstance(stats, dict):
                changed_text = _("({changed}/{total} changed 1 MiB chunks)").format(
                    changed=stats.get("changed_chunks"),
                    total=stats.get("num_chunks"),
                )
            self._add_summary(
                join_sentences(
                    _("Successful differential backup of partition {partition_name}").format(
                        partition_name=partition_key
                    ),
                    changed_text,
                )
                + "\n"
            )
            return "diff", None

        # Hard failure (partclone error, corrupt input, disk full ...).
        self.failed_partition_count += 1
        reason_lines = describe_pipeline_failure(
            [
                ("partclone", p_partclone.returncode),
                ("diff_writer", comp_rc),
                ("split", split_rc),
            ]
        )
        if is_no_space_error(writer_stderr, split_stderr):
            reason_lines.insert(0, no_space_reason_text())
        partition_summary = (
            join_sentences(
                _("<b>Failed to backup partition</b> {partition_name}").format(
                    partition_name=partition_key
                ),
                _("(differential)"),
            )
            + "\n"
            + "".join("  " + line + "\n" for line in reason_lines)
        )
        self._add_summary(partition_summary)
        self.at_least_one_non_fatal_error = True
        self._record_partition_failure(partition_key, reason_lines)
        extra_info = (
            "\nThe command used internally was:\n\n"
            + flat_command_string
            + "\n\n"
            + "The output of the command was: "
            + partclone_stderr
        )
        if writer_stderr:
            extra_info += "\n\n" + str(writer_cmd_list) + " stderr: " + writer_stderr
            self._log("diff_writer stderr (" + partition_key + "): " + writer_stderr)
        if split_stderr:
            extra_info += "\n\n" + str(split_cmd_list) + " stderr: " + split_stderr
            self._log("Split stderr (" + partition_key + "): " + split_stderr)
        self.ui_manager.display_error_message(summary_message=partition_summary + extra_info)
        _cleanup()
        return "failed", None

    def _backup_partition_image(
        self,
        partition_key,
        short_device_node,
        filesystem,
        env,
        total_size,
        partition_number,
    ):
        """Save one filesystem image (full, or differential when requested).

        Returns None to continue with the next partition, or a (False, message)
        tuple when the whole backup must abort (completed_operation already called).
        """
        # Clonezilla uses -q2 priority by default (partclone > partimage > dd).
        # PartImage does not appear to be maintained software, so for simplicity, Rescuezilla is using a
        # partclone > partclone.dd priority
        # [1] https://clonezilla.org/clonezilla-live/doc/01_Save_disk_image/advanced/09-advanced-param.php

        # TODO: Simplify logic
        compression_format = self.compression_dict["format"]
        compression_suffix = Utility.get_compression_suffix(compression_format)
        # TODO: Re-enable APFS support -- currently partclone Apple Filesystem is not used because it's too unstable [1]
        # [1] https://github.com/rescuezilla/rescuezilla/issues/65
        uses_partclone_fs = (
            shutil.which("partclone." + filesystem) is not None
            and filesystem != "apfs"
        )
        seekable_enabled = (
            bool(self.compression_dict.get("seekable_index", True))
            and os.environ.get("RESCUEZILLA_SEEKABLE_INDEX", "1") != "0"
            and not self.is_cloning
            and compression_format in ("gzip", "zstd")
        )
        seekidx_path = None
        bhash_path = None
        if seekable_enabled:
            seekidx_path = os.path.join(
                self.dest_dir,
                Utility.get_seekable_index_filename(short_device_node),
            )
            if uses_partclone_fs:
                # SeekZilla block-hash index: makes this image usable as a
                # differential base (partclone.<fs> streams only, never dd).
                bhash_path = os.path.join(
                    self.dest_dir, Utility.get_bhash_index_filename(short_device_node)
                )
            compression_cmd_list = Utility.get_seekable_compression_cmd_list(
                compression_format,
                self.compression_dict["level"],
                seekidx_path,
                print_stats=True,
                bhash_output_path=bhash_path,
            )
        else:
            compression_cmd_list = Utility.get_compression_cmd_list(
                compression_format, self.compression_dict["level"]
            )

        split_size = "4GB"
        # Partclone dd blocksize (16MB)
        partclone_dd_bs = "16777216"
        filepath = ""
        if uses_partclone_fs:
            partclone_cmd_list = (
                ["partclone." + filesystem]
                + Utility.get_partclone_rescue_options(self.is_rescue)
                + [
                    "--logfile",
                    self._partclone_logfile(),
                    "--clone",
                    "--source",
                    partition_key,
                    "--output",
                    "-",
                ]
            )
            filepath = os.path.join(
                self.dest_dir,
                short_device_node
                + "."
                + filesystem
                + "-ptcl-img."
                + compression_suffix
                + ".",
            )
            split_cmd_list = [
                "split",
                "--suffix-length=2",
                "--bytes=" + split_size,
                "-",
                filepath,
            ]
        elif shutil.which("partclone.dd") is not None:
            partclone_cmd_list = (
                ["partclone.dd"]
                + Utility.get_partclone_rescue_options(self.is_rescue)
                + [
                    "--buffer_size=" + partclone_dd_bs,
                    "--logfile",
                    self._partclone_logfile(),
                    "--source",
                    partition_key,
                    "--output",
                    "-",
                ]
            )
            filepath = os.path.join(
                self.dest_dir,
                short_device_node + ".dd-ptcl-img." + compression_suffix + ".",
            )
            split_cmd_list = [
                "split",
                "--suffix-length=2",
                "--bytes=" + split_size,
                "-",
                filepath,
            ]
        else:
            failed_message = "Partclone not found."
            self.ui_manager.completed_operation(
                callable_fn=self.completed_backup,
                succeeded=False,
                message=failed_message,
            )
            return False, failed_message

        if self.is_cloning:
            # FIXME: Very ugly design
            # For the cloning case, write a dummy file with the filename that can be scanned by existing Clonezilla
            # image functions
            with open(filepath + "aa", "wb") as filehandle:
                # Writes some arbitrary data to temp file so Clonezilla image functions will scan as an
                # uncompressed image.
                # FIXME: Very ugly design
                filehandle.write(b"\x0012345678DEADBEEF")
            return None

        if self.requested_stop:
            self.ui_manager.completed_operation(
                callable_fn=self.completed_backup,
                succeeded=False,
                message=_("User requested operation to stop."),
            )
            return False, _("User requested operation to stop.")

        if getattr(self, "diff_base_dir", None):
            outcome, reason = self._try_diff_partition_backup(
                partition_key=partition_key,
                short_device_node=short_device_node,
                filesystem=filesystem,
                compression_format=compression_format,
                partclone_cmd_list=partclone_cmd_list,
                uses_partclone_fs=uses_partclone_fs,
                env=env,
                total_size=total_size,
                partition_number=partition_number,
            )
            if outcome in ("diff", "failed"):
                return None
            # Not eligible / incompatible base: full image (+ .rzidx/.rzbhash) below.
            self.rzdiff_full_partitions[short_device_node] = {
                "mode": "full",
                "reason": reason,
                "fs": "dd" if not uses_partclone_fs else filesystem,
            }

        filesystem_backup_message = _(
            "Backup {partition_name} containing filesystem {filesystem} to {destination}"
        ).format(
            partition_name=partition_key,
            filesystem=filesystem,
            destination=filepath,
        )
        self.ui_manager.update_main_statusbar(message=filesystem_backup_message)
        self._log(filesystem_backup_message + "\n")

        flat_command_string = Utility.print_cli_friendly(
            "Running ", [partclone_cmd_list, compression_cmd_list, split_cmd_list]
        )
        comp_stderr_file = tempfile.TemporaryFile(mode="w+b")
        split_stderr_file = tempfile.TemporaryFile(mode="w+b")
        p_partclone = None
        p_comp = None
        p_split = None

        def _cleanup_full():
            self._remove_partition_output_files(filepath, seekidx_path, bhash_path)

        try:
            p_partclone, p_comp, p_split = spawn_backup_pipeline(
                partclone_cmd_list,
                compression_cmd_list,
                split_cmd_list,
                env,
                comp_stderr_file,
                split_stderr_file,
            )
            with self._proc_lock:
                self.proc["partclone_backup_" + partition_key] = p_partclone
                self.proc["compression_" + partition_key] = p_comp
                self.proc["split_" + partition_key] = p_split

            # Process partclone output. Partclone outputs an update every 3 seconds, so processing the data
            # on the current thread, for simplicity.
            partclone_stderr = self._pump_partclone_progress(
                p_partclone,
                partition_key,
                self._shown_status(filesystem_backup_message, partition_key, filesystem),
                total_size,
                partition_number,
                on_cancel=_cleanup_full,
            )

            if self.requested_stop:
                self._terminate_and_wait_partition_procs(partition_key)
                self._remove_partition_output_files(filepath, seekidx_path, bhash_path)
                raise _BackupCancelledError()

            if p_partclone.stderr is not None:
                try:
                    p_partclone.stderr.close()
                except Exception:
                    pass
            _rc = p_partclone.wait()
            self._log("Partclone exit code: " + str(_rc) + "\n")

            # Ensure compression (including atomic .rzidx/.rzbhash flush) and split finish cleanly
            self._set_phase(
                _(
                    "Finishing {partition}: writing the last data and the index files to the destination drive..."
                ).format(partition=partition_key)
            )
            comp_rc = p_comp.wait()
            split_rc = p_split.wait()
            self._log(
                "Pipeline exit status ("
                + partition_key
                + "): partclone="
                + describe_exit_status(_rc)
                + "; compressor="
                + describe_exit_status(comp_rc)
                + "; split="
                + describe_exit_status(split_rc)
                + "\n"
            )

            if self.requested_stop:
                self._remove_partition_output_files(filepath, seekidx_path, bhash_path)
                raise _BackupCancelledError()

            comp_stderr_file.seek(0)
            compression_stderr = (
                comp_stderr_file.read(65536).decode("utf-8", errors="replace").strip()
            )
            split_stderr_file.seek(0)
            split_stderr = (
                split_stderr_file.read(65536).decode("utf-8", errors="replace").strip()
            )
            # Record seekable_compressor --print-stats telemetry into clonezilla-img
            # only when the entire partition pipeline succeeded.
            if p_partclone.returncode == 0 and comp_rc == 0 and split_rc == 0:
                self._log_compression_telemetry(
                    partition_key, comp_rc, compression_stderr
                )
        finally:
            try:
                comp_stderr_file.close()
            except Exception:
                pass
            try:
                split_stderr_file.close()
            except Exception:
                pass

        if p_partclone.returncode != 0 or comp_rc != 0 or split_rc != 0:
            self.failed_partition_count += 1
            reason_lines = describe_pipeline_failure(
                [
                    ("partclone", p_partclone.returncode),
                    ("compressor", comp_rc),
                    ("split", split_rc),
                ]
            )
            if is_no_space_error(compression_stderr, split_stderr):
                reason_lines.insert(0, no_space_reason_text())
            partition_summary = (
                _("<b>Failed to backup partition</b> {partition_name}").format(
                    partition_name=partition_key
                )
                + "\n"
                + "".join("  " + line + "\n" for line in reason_lines)
            )
            with self.summary_message_lock:
                self.summary_message += partition_summary
            self.at_least_one_non_fatal_error = True
            self._record_partition_failure(partition_key, reason_lines)
            for stats_line in extract_seekable_compressor_stats(compression_stderr):
                self._log(
                    "Compression stats of the failed partition ("
                    + partition_key
                    + "): "
                    + stats_line
                    + "\n"
                )
            extra_info = (
                "\nThe command used internally was:\n\n"
                + flat_command_string
                + "\n\n"
                + "The output of the command was: "
                + partclone_stderr
            )
            compression_error_stderr = (
                compression_stderr
                if comp_rc != 0
                else strip_seekable_compressor_stats(compression_stderr)
            )
            if compression_error_stderr:
                extra_info += (
                    "\n\n"
                    + str(compression_cmd_list)
                    + " stderr: "
                    + compression_error_stderr
                )
                self._log(
                    "Compression stderr ("
                    + partition_key
                    + "): "
                    + compression_error_stderr
                )
            if split_stderr:
                extra_info += "\n\n" + str(split_cmd_list) + " stderr: " + split_stderr
                self._log("Split stderr (" + partition_key + "): " + split_stderr)

            # TODO: Try to backup again, but using partclone.dd
            self.ui_manager.display_error_message(
                summary_message=partition_summary + extra_info
            )
            # Delete failed partclone files (and any seek index / block-hash file)
            self._set_phase(
                _("Removing the incomplete image files of {partition}...").format(
                    partition=partition_key
                )
            )
            self._remove_partition_output_files(filepath, seekidx_path, bhash_path)
            self._log(
                "Removed the incomplete image files of "
                + partition_key
                + "; continuing with the next partition.\n"
            )
            if getattr(self, "diff_base_dir", None):
                self.rzdiff_full_partitions.pop(short_device_node, None)

        else:
            self.succeeded_partition_count += 1
            with self.summary_message_lock:
                self.summary_message += (
                    _("Successful backup of partition {partition_name}").format(
                        partition_name=partition_key
                    )
                    + "\n"
                )
        return None

    def _finalize_rzdiff_manifest(self):
        """Write Info-rzdiff-manifest.json + README-RZDIFF.txt after the partition loop.

        Returns (True, "") when nothing had to be written or writing succeeded,
        otherwise (False, error_message). Never writes inside the base folder.
        """
        base_dir = getattr(self, "diff_base_dir", None)
        if not base_dir:
            return True, ""
        diff_parts = getattr(self, "rzdiff_partitions", None) or {}
        if not diff_parts:
            notice = _(
                "Differential backup requested against {base}, but no partition could be "
                "saved differentially; this folder is a regular standalone full backup."
            ).format(base=str(base_dir))
            self._log(notice + "\n")
            self._add_summary(notice + "\n")
            return True, ""
        try:
            write_rzdiff_manifest_and_readme(
                self.dest_dir,
                base_dir,
                diff_parts,
                getattr(self, "rzdiff_full_partitions", None),
            )
        except Exception as exc:
            message = _(
                "Failed to write differential backup manifest into {path}: {error}"
            ).format(path=str(self.dest_dir), error=str(exc))
            self._log(message)
            return False, message
        notice = _(
            "Differential backup: {n} partition(s) saved as differences against base image {base}. "
            "Keep the base image folder next to this backup; both are required to restore."
        ).format(n=len(diff_parts), base=os.path.basename(os.path.normpath(base_dir)))
        self._log(notice + "\n")
        self._add_summary(notice + "\n")
        return True, ""

    # Implementation of Clonezilla "check_if_windows_boot_reserve_part" function
    def is_partition_windows_boot_reserved(
        self, partition_key, mount_point
    ) -> Tuple[bool, str, bool]:
        """
        :param partition_key: Partition to check
        :param mount_point: Location to mount
        :returns: whether the operation was a fatal error, the error message string (empty string if operation was a
                  success), and finally whether the partition is a Windows Boot Reserved partition
        """
        is_windows_reserved = False
        sync_seconds = (
            BOOT_RESERVED_CHECK_SYNC_SECONDS
            if self._group is None
            else SIMULTANEOUS_CHECK_SYNC_SECONDS
        )
        if not os.path.exists(mount_point) and not os.path.isdir(mount_point):
            os.mkdir(mount_point, 0o755)
        Utility.hack_sync_and_sleep(max_sync_seconds=sync_seconds)
        process, flat_command_string, failed_message = Utility.run(
            "Mounting NTFS filesystem "
            + partition_key
            + " to check whether filesystem is NTFS boot reserved",
            ["mount", "-o", "ro", partition_key, mount_point],
            use_c_locale=True,
            output_filepath=None,
            logger=self.logger,
        )
        if process.returncode != 0:
            # Not being able to mount the NTFS partition to check if it's NTFS boot reserved is NOT fatal in Clonezilla.
            self.ui_manager.display_error_message(summary_message=failed_message)
            print(
                "Unable to mount NTFS filesystem, assuming *not* Windows boot reserved"
            )
            # Again, not a fatal error so returning true
            return True, failed_message, is_windows_reserved
        Utility.hack_sync_and_sleep(max_sync_seconds=sync_seconds)

        boot_dir_path = os.path.join(mount_point, "Boot")
        bootmgr_path = os.path.join(mount_point, "bootmgr")
        bootsect_bak_path = os.path.join(mount_point, "BOOTSECT.BAK")

        if (
            os.path.isdir(boot_dir_path)
            and os.path.exists(bootmgr_path)
            and os.path.exists(bootsect_bak_path)
        ):
            is_windows_reserved = True

        is_unmounted, message = Utility.umount_warn_on_busy(
            partition_key, max_sync_seconds=sync_seconds
        )
        if not is_unmounted:
            # Being unable to unmount the partition that was just mounted is considered fatal.
            self.logger.write(message)
            return False, message, is_windows_reserved
        return True, "", is_windows_reserved

    def _finalize_clonezilla_img_and_id(self, dest_dir=None, write_img_id=True):
        """Close the active Logger and optionally generate Clonezilla's Info-img-id.txt checksum tag."""
        target_dir = dest_dir if dest_dir is not None else self.dest_dir
        clonezilla_img_filepath = os.path.join(target_dir, "clonezilla-img")
        info_img_id_filepath = os.path.join(target_dir, "Info-img-id.txt")
        if self.logger is not None:
            if write_img_id:
                self.logger.write(
                    "Closing the logfile "
                    + clonezilla_img_filepath
                    + " and generating a tag file for this image: "
                    + info_img_id_filepath
                )
            else:
                self.logger.write("Closing the logfile " + clonezilla_img_filepath)
            self.logger.close()
            self.logger = None

        if write_img_id and os.path.isfile(clonezilla_img_filepath):
            process, flat_command_string, failed_message = Utility.run(
                "Checksumming clonezilla-img file",
                ["sha512sum", clonezilla_img_filepath],
                use_c_locale=True,
                output_filepath=None,
                logger=None,
            )
            if process.returncode != 0:
                self.ui_manager.display_error_message(summary_message=failed_message)
            else:
                sha512sum_output = process.stdout
                split = sha512sum_output.split("  ")
                if len(split) == 2:
                    with open(info_img_id_filepath, "w", encoding="utf-8") as filehandle:
                        filehandle.write(
                            "# This checksum is only for identifying the image. Created by the command: sha512sum clonezilla-img\n"
                        )
                        filehandle.write("IMG_ID=%s" % split[0])
                        filehandle.flush()
                else:
                    self.ui_manager.display_error_message(
                        summary_message=_("Failed to output checksum file Info-img-id.txt:")
                        + " "
                        + process.stdout
                        + "\n\n"
                        + process.stderr
                    )

    def completed_backup(self, succeeded, message):
        with self.backup_in_progress_lock:
            if self._single_backup_completed:
                return
            self._single_backup_completed = True
        if succeeded and not self.is_cloning and getattr(self, "requested_stop", False):
            # A cancel that arrives after the last partition finished: report it
            # as cancelled. Info-img-id.txt is not written (the closing steps
            # after the stop request are not guaranteed), so the message must
            # match: this recovery point is incomplete.
            succeeded = False
            message = (message + "\n" if message else "") + join_sentences(
                _("User requested operation to stop."),
                _(
                    "This backup point is incomplete: it is kept, marked incomplete, and never used as a differential base."
                ),
            )
        callback_succeeded = succeeded
        try:
            self.ui_manager.update_progress_status(message="")
            self.ui_manager.remove_all_main_statusbar(context_id="backup")
            if not self.is_cloning:
                backup_timeend = datetime.now()
                duration_minutes = Utility.get_human_readable_minutes_seconds(
                    (backup_timeend - self.backup_timestart).total_seconds()
                )
                duration_message = _("Operation took {num_minutes} minutes.").format(
                    num_minutes=duration_minutes
                )
                self.ui_manager.remove_all_main_statusbar(context_id="backup")

                with self.summary_message_lock:
                    if succeeded:
                        if not self.at_least_one_non_fatal_error:
                            self.summary_message = (
                                _("Backup saved successfully.")
                                + "\n\n"
                                + self.summary_message
                                + "\n\n"
                                + message
                                + "\n"
                            )
                        else:
                            failed = self.failed_partition_count
                            self.summary_message = (
                                (
                                    _(
                                        "This backup is incomplete: {count} partition(s) could not be saved."
                                    ).format(count=failed)
                                    if failed
                                    else _("Backup succeeded with some errors:")
                                )
                                + "\n\n"
                                + self.summary_message
                                + "\n\n"
                                + message
                                + "\n"
                            )
                    else:
                        heading = _("Backup operation failed:")
                        self.summary_message = (
                            heading
                            + "\n\n"
                            + self.summary_message
                            + "\n\n"
                            + message
                            + "\n"
                        )
                        self.ui_manager.display_error_message(
                            summary_message=self.summary_message, heading=heading
                        )

                    self.summary_message += duration_message + "\n"
                    post_task_action: str = self.ui_manager.get_post_task_action()
                    if post_task_action != "DO_NOTHING":
                        if succeeded:
                            has_scheduled, msg = Utility.schedule_shutdown_reboot(
                                post_task_action
                            )
                            self.summary_message += "\n" + msg
                        else:
                            self.summary_message += "\n" + _(
                                "Shutdown/Reboot cancelled due to errors."
                            )

                # TODO: Populate summary page after umounting /mnt/backup (and closing the logger), so than umount errors
                # TODO: are displayed.
                self.populate_summary_page()

                # Clonezilla writes a file named "Info-img-id.txt" which contains a sha512sum of the clonezilla-img log file.
                # SeekZilla: like the multi-drive flow, only after EVERY partition
                # was saved and nothing was cancelled. "Succeeded with some errors"
                # (a failed partition) leaves no marker, so backup_set.py never
                # uses this folder as a differential base.
                self._finalize_clonezilla_img_and_id(
                    write_img_id=bool(succeeded)
                    and int(getattr(self, "failed_partition_count", 0) or 0) == 0
                    and not getattr(self, "requested_stop", False)
                )
            elif self.logger:
                self.logger.close()
                self.logger = None

            if not self.is_cloning:
                is_unmounted, umount_message = Utility.umount_warn_on_busy(
                    "/mnt/backup", is_lazy_umount=True
                )
                if not is_unmounted:
                    if self.logger is not None:
                        self.logger.write(umount_message)
                    else:
                        print(umount_message)
                    with self.summary_message_lock:
                        self.summary_message += umount_message + "\n"
        except Exception:
            callback_succeeded = False
            raise
        finally:
            with self.backup_in_progress_lock:
                self.backup_in_progress = False
            if not self.is_cloning:
                self.completed_backup_callback(callback_succeeded)

    def populate_summary_page(self):
        with self.summary_message_lock:
            if self.logger is not None:
                self.logger.write(
                    "Populating summary page with:\n\n" + self.summary_message
                )
            else:
                print(self.summary_message)
            text_to_display = """<b>{heading}</b>

{message}""".format(
                heading=_("Backup Summary"),
                # Some translated messages are bold elsewhere; here the tags would be shown.
                message=self.ui_manager.escape_text(
                    input=re.sub(r"</?b>", "", self.summary_message)
                ),
            )
        self.ui_manager.display_summary_text(text_to_display=text_to_display)

    def print_cli_friendly(self, message, cmd_list_list):
        self.logger.write(message + ". Running: ", end="")
        for cmd_list in cmd_list_list:
            for cmd in cmd_list:
                self.logger.write(cmd + " ", end="")
            self.logger.write(" | ", end="")
