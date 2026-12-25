# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-12-25 (Community Fork, SeekZilla v2.4.6): free space check
#   before a backup starts (GPL-3.0-or-later).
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
"""Is the destination large enough for the backup that is about to start?

The size of a backup is only known when it is finished, so everything here is an
estimate, and the reason for the estimate is always returned with it:

- Differential: from the earlier differentials against the same Full.
- Full: from the newest Full of the same drive, else from the used space.

No GTK and no translations here; nothing is ever written.
"""

import os
import re
import shutil
import struct

# How an estimate was made (the wizard turns it into a sentence).
BASIS_DIFF_TREND = "diff_trend"  # two or more earlier differentials
BASIS_DIFF_LAST = "diff_last"  # one earlier differential
BASIS_DIFF_FIRST = "diff_first"  # none: the size can not be estimated
BASIS_FULL_LAST = "full_last"  # the newest Full of this drive
BASIS_FULL_USED = "full_used"  # used space, before compression
BASIS_UNKNOWN = "unknown"

VERDICT_OK = "ok"
VERDICT_TIGHT = "tight"  # fits only if the estimate is not exceeded
VERDICT_TOO_SMALL = "too_small"  # less free space than the estimate
VERDICT_UNKNOWN = "unknown"

# An estimate from earlier backups may be exceeded by this much and still fit.
HISTORY_MARGIN = 1.15
# Compressed images of the author's own drives took 34 % to 73 % of the used
# space. Below this share a Full is very unlikely to fit.
FULL_LOWEST_SHARE = 0.4
# A first differential has no history: mention it when less than this share of
# the Full is free.
FIRST_DIFF_LOW_SHARE = 0.1
# Partitions of unknown content only matter when they are large.
SMALL_PARTITION_BYTES = 8 * 1024**3

_EXT_TYPES = ("ext2", "ext3", "ext4")


def _filesystem_type(path):
    """Filesystem type of the mount that holds `path` ("" if unknown)."""
    try:
        dev = os.stat(path).st_dev
        wanted = "%d:%d" % (os.major(dev), os.minor(dev))
        with open("/proc/self/mountinfo", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                fields = line.split()
                if len(fields) > 6 and fields[2] == wanted and "-" in fields:
                    return fields[fields.index("-") + 1]
    except (OSError, ValueError, IndexError):
        pass
    return ""


def available_bytes(path):
    """Bytes that this process can still write below `path`, or None.

    ext2/3/4 keep a reserve (5 % by default) that only root may use, and the
    backup runs as root.
    """
    while path and not os.path.isdir(path):
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent
    try:
        st = os.statvfs(path or ".")
    except OSError:
        return None
    blocks = st.f_bavail
    if os.geteuid() == 0 and _filesystem_type(path) in _EXT_TYPES:
        blocks = st.f_bfree
    return int(blocks) * int(st.f_frsize)


# ----------------------------------------------------------------------
# Used space of a partition that is not mounted (a few small reads)
# ----------------------------------------------------------------------


def _read_at(fh, offset, size):
    fh.seek(offset)
    data = fh.read(size)
    if len(data) != size:
        raise ValueError("short read")
    return data


def _used_ext(fh):
    sb = _read_at(fh, 1024, 1024)
    if sb[56:58] != b"\x53\xef":
        return None
    blocks, _reserved, free = struct.unpack_from("<III", sb, 4)
    block_size_code = struct.unpack_from("<I", sb, 24)[0]
    if block_size_code > 6:
        return None
    block_size = 1024 << block_size_code
    if struct.unpack_from("<I", sb, 96)[0] & 0x80:  # 64bit
        blocks |= struct.unpack_from("<I", sb, 0x150)[0] << 32
        free |= struct.unpack_from("<I", sb, 0x158)[0] << 32
    return (blocks - free) * block_size


def _used_btrfs(fh):
    sb = _read_at(fh, 65536, 4096)
    if sb[0x40:0x48] != b"_BHRfS_M":
        return None
    used, _root_dir, devices = struct.unpack_from("<QQQ", sb, 0x78)
    if devices > 1:  # chunks allocated on this device
        return struct.unpack_from("<Q", sb, 0xC9 + 16)[0]
    return used


def _used_xfs(fh):
    sb = _read_at(fh, 0, 512)
    if sb[:4] != b"XFSB":
        return None
    block_size, blocks = struct.unpack_from(">IQ", sb, 4)
    free = struct.unpack_from(">Q", sb, 144)[0]
    return (blocks - free) * block_size


def _ntfs_runs(record, pos, end):
    lcn = 0
    while pos < end and record[pos]:
        n_len, n_off = record[pos] & 15, record[pos] >> 4
        pos += 1
        count = int.from_bytes(record[pos : pos + n_len], "little")
        if not n_off:
            raise ValueError("sparse run")
        lcn += int.from_bytes(record[pos + n_len : pos + n_len + n_off], "little", signed=True)
        pos += n_len + n_off
        yield lcn, count


def _used_ntfs(fh):
    boot = _read_at(fh, 0, 512)
    if boot[3:11] != b"NTFS    ":
        return None
    sector, per_cluster = struct.unpack_from("<HB", boot, 11)
    cluster = sector * (per_cluster if per_cluster <= 128 else 1 << (256 - per_cluster))
    if not 512 <= cluster <= 2 << 20:
        return None
    clusters = struct.unpack_from("<Q", boot, 40)[0] * sector // cluster
    mft_lcn = struct.unpack_from("<Q", boot, 48)[0]
    size_code = struct.unpack_from("<b", boot, 64)[0]
    record_size = size_code * cluster if size_code > 0 else 1 << -size_code
    if not 512 <= record_size <= 1 << 20:
        return None
    # $Bitmap is always record 6, inside the first piece of the MFT.
    record = bytearray(_read_at(fh, mft_lcn * cluster + 6 * record_size, record_size))
    if record[:4] != b"FILE":
        return None
    usa, usa_count = struct.unpack_from("<HH", record, 4)
    if usa_count > record_size // 512 + 1:
        return None
    for i in range(1, usa_count):
        end = i * 512
        if record[end - 2 : end] != record[usa : usa + 2]:
            return None
        record[end - 2 : end] = record[usa + 2 * i : usa + 2 * i + 2]
    pos = struct.unpack_from("<H", record, 20)[0]
    while pos + 24 <= record_size:
        kind, length = struct.unpack_from("<II", record, pos)
        if kind == 0xFFFFFFFF or length < 24:
            return None
        if kind == 0x80 and record[pos + 9] == 0 and record[pos + 8] == 1:
            runs = pos + struct.unpack_from("<H", record, pos + 32)[0]
            left = (clusters + 7) // 8
            used = 0
            for lcn, count in _ntfs_runs(record, runs, pos + length):
                offset, size = lcn * cluster, min(left, count * cluster)
                left -= size
                while size > 0:
                    piece = _read_at(fh, offset, min(size, 4 << 20))
                    used += int.from_bytes(piece, "little").bit_count()
                    offset += len(piece)
                    size -= len(piece)
            # Bits after the last cluster are set and counted: under one byte.
            return used * cluster if left <= 0 else None
        pos += length
    return None


def used_bytes(device, filesystem):
    """Used space of an unmounted filesystem on `device`, or None if unknown."""
    reader = {
        "ntfs": _used_ntfs,
        "btrfs": _used_btrfs,
        "xfs": _used_xfs,
        "ext2": _used_ext,
        "ext3": _used_ext,
        "ext4": _used_ext,
    }.get(filesystem)
    if filesystem == "swap":
        return 0
    if reader is None:
        return None
    try:
        with open(device, "rb") as fh:
            used = reader(fh)
    except (OSError, ValueError, IndexError, ArithmeticError, MemoryError, struct.error):
        return None  # a damaged superblock: unknown, never an error
    return used if used is None or used >= 0 else None


def _is_saved_with_dd(filesystem):
    """partclone.dd copies the whole partition (same rule as BackupManager)."""
    return filesystem == "apfs" or shutil.which("partclone." + str(filesystem)) is None


def drive_used_bytes(partitions, reader=used_bytes, is_saved_with_dd=_is_saved_with_dd):
    """Used space of the selected `{device: info}` partitions, or None if unknown.

    A partition that can not be read counts with its whole size if it is small
    or saved with partclone.dd.
    """
    total = 0
    for device, info in (partitions or {}).items():
        size = int(info.get("size") or 0)
        if "extended" in str(info.get("type") or ""):
            continue
        used = reader(device, info.get("filesystem"))
        if used is None:
            if size > SMALL_PARTITION_BYTES and not is_saved_with_dd(info.get("filesystem")):
                return None
            used = size
        total += min(used, size) if size else used
    return total


# ----------------------------------------------------------------------
# Estimates
# ----------------------------------------------------------------------


def _is_size(value):
    return isinstance(value, (int, float)) and value > 0


def estimate_differential(points, base_dir, now):
    """Estimate the next differential against `base_dir` from a backup timeline.

    A differential holds everything that changed since the Full, so it grows
    from one to the next: the growth between the last two is continued, but the
    result is never more than twice the last one.
    """
    base_real = os.path.realpath(base_dir) if base_dir else None
    earlier, base_size = [], 0
    for p in points or []:
        if p.get("kind") == "full":
            if p.get("realpath") == base_real:
                base_size = p.get("size_bytes") or 0
        elif p.get("complete") and p.get("base_resolved_realpath") == base_real:
            earlier.append((p.get("sort_ts") or 0.0, p.get("size_bytes") or 0))
    earlier.sort()
    if not earlier:
        return {
            "basis": BASIS_DIFF_FIRST,
            "count": 0,
            "likely": 0,
            "high": int(base_size * FIRST_DIFF_LOW_SHARE),
            "known": False,
        }
    last_ts, last = earlier[-1]
    likely = last
    if len(earlier) > 1:
        prev_ts, prev = earlier[-2]
        growth = last - prev
        if growth > 0 and last_ts > prev_ts and now > last_ts:
            likely = min(2 * last, last + growth * (now - last_ts) / (last_ts - prev_ts))
    return {
        "basis": BASIS_DIFF_TREND if len(earlier) > 1 else BASIS_DIFF_LAST,
        "count": len(earlier),
        "likely": int(likely),
        "high": int(likely * HISTORY_MARGIN),
        "known": True,
    }


def estimate_full(points, used, is_compressed=True):
    """Estimate a Full from the newest Full of the drive, else from the used space."""
    fulls = [
        (p.get("sort_ts") or 0.0, p.get("size_bytes"))
        for p in points or []
        if p.get("kind") == "full" and p.get("complete") and _is_size(p.get("size_bytes"))
    ]
    if fulls:
        last = max(fulls)[1]
        return {
            "basis": BASIS_FULL_LAST,
            "count": len(fulls),
            "likely": int(last),
            "high": int(last * HISTORY_MARGIN),
            "known": True,
        }
    if used is None:
        return {"basis": BASIS_UNKNOWN, "count": 0, "likely": 0, "high": 0, "known": False}
    return {
        "basis": BASIS_FULL_USED,
        "count": 0,
        "likely": int(used * (FULL_LOWEST_SHARE if is_compressed else 1)),
        "high": int(used),
        "known": True,
    }


def deletable_points(points):
    """Points that can be deleted without touching the newest state, largest first.

    Interrupted points, and every differential except the newest one of its
    backup folder. Nothing depends on a differential. Full points are never
    suggested.
    """
    found = []
    folders_seen = set()
    for p in sorted(points or [], key=lambda p: p.get("sort_ts") or 0.0, reverse=True):
        if p.get("is_root") or not _is_size(p.get("size_bytes")):
            continue
        if not p.get("complete"):
            if p.get("kind") == "diff":
                found.append(p)
        elif p.get("kind") == "diff":
            folder = os.path.dirname(p.get("path") or "")
            if folder in folders_seen:
                found.append(p)
            folders_seen.add(folder)
    return sorted(found, key=lambda p: p["size_bytes"], reverse=True)


def _saved_partition_count(partitions):
    """Partitions that appear in the `parts` file of a backup (no swap, no extended)."""
    return sum(
        1
        for info in (partitions or {}).values()
        if info.get("filesystem") != "swap" and info.get("type") != "extended"
    )


def comparable_points(points, partitions):
    """Earlier points with as many partitions as are selected now.

    A backup of two partitions says nothing about the size of a backup of five.
    """
    count = _saved_partition_count(partitions)
    return [p for p in points or [] if not p.get("parts") or len(p["parts"]) == count]


def _is_uncompressed(point):
    return any("-ptcl-img.uncomp" in str(name) for name in point.get("entries") or ())


def check_destination(
    parent_dir, drives, now, is_compressed=True, reader=used_bytes, available=available_bytes
):
    """Free space and estimates for a backup of `drives` into `parent_dir`.

    drives: [{"drive_key", "mode": "diff"|"full", "base_dir", "points",
    "partitions"}]; `points` is the timeline of the chosen backup folder.
    Reads the partitions, so call it from a background thread.
    """
    estimates, deletable = [], []
    for drive in drives:
        points = comparable_points(drive.get("points"), drive.get("partitions"))
        if drive.get("mode") == "diff":
            estimate = estimate_differential(points, drive.get("base_dir"), now)
        else:
            # A compressed Full says nothing about an uncompressed one, and vice versa.
            points = [p for p in points if _is_uncompressed(p) != is_compressed]
            estimate = estimate_full(points, None)
            if not estimate["known"]:
                used = drive_used_bytes(drive.get("partitions"), reader=reader)
                estimate = estimate_full([], used, is_compressed=is_compressed)
        estimate["drive_key"] = drive.get("drive_key")
        estimates.append(estimate)
        deletable += deletable_points(drive.get("points"))
    result = assess(available(parent_dir), estimates)
    result["estimates"] = estimates
    result["deletable"] = sorted(deletable, key=lambda p: p["size_bytes"], reverse=True)
    return result


def assess(free, estimates):
    """Compare the free space with the estimates of all drives."""
    estimates = list(estimates)
    likely = sum(e["likely"] for e in estimates)
    high = sum(e["high"] for e in estimates)
    known = bool(estimates) and all(e["known"] for e in estimates)
    if free is None:
        verdict = VERDICT_UNKNOWN
    elif free < likely:
        verdict = VERDICT_TOO_SMALL
    elif free < high:
        verdict = VERDICT_TIGHT
    else:
        verdict = VERDICT_OK if known else VERDICT_UNKNOWN
    return {"free": free, "likely": likely, "high": high, "known": known, "verdict": verdict}


_NO_SPACE_RE = re.compile(r"No space left on device|ENOSPC|Errno 28\b|Disk quota exceeded")


def is_no_space_error(*texts):
    """True if the output of a failed command says that the destination is full."""
    return any(text and _NO_SPACE_RE.search(text) for text in texts)
