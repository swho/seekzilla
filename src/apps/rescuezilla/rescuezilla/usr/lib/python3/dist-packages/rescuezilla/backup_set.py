# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Derived from Rescuezilla (Copyright (C) 2019-2025 Rescuezilla.com)
#   Added 2026-11-29 (Community Fork): SeekZilla unified Backup-Set folder
#   discovery, per-drive matching (with blkid.list UUID isolation), snapshot
#   timeline resolution, and destination path planning (GPL-3.0-or-later).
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
"""Pure-Python helpers for SeekZilla unified Backup-Set folders.

On-disk layout (100% compatible with upstream Rescuezilla and Clonezilla):

    <parent_dir>/
      <backup_set_name>/                 <-- Root directory IS the initial Full backup
        parts, disk, blkid.list, blkdev.list, <disk>-pt.parted, ...
        <part>.<fs>-ptcl-img.<comp>.aa   + .rzidx + .rzbhash
        snapshots/                       <-- Subsequent Full & Differential points
          2026-11-25-1830-diff/          (Info-rzdiff-manifest.json -> "../..")
          2026-12-01-0900-full/          (standalone Full snapshot + .rzidx + .rzbhash)
          2026-12-05-1400-diff/          (Info-rzdiff-manifest.json -> "../2026-12-01-0900-full")

Because upstream Rescuezilla/Clonezilla only scan 1 directory level deep, they
see the initial full backup at the root without being disturbed by `snapshots/`.
Moving or renaming `<backup_set_name>/` keeps the full timeline intact because
every differential manifest stores a relative path (`../..` or `../<full_snap>`).
"""

import collections
import datetime
import json
import os
import re
import shutil
# User-visible reason / error texts are translated with the "rescuezilla" text
# domain (gettext.textdomain() is set by rescuezilla.py; identity otherwise).
from gettext import gettext as _

try:
    import block_hash as _bh
except ImportError:  # pragma: no cover - package-relative import fallback
    from rescuezilla import block_hash as _bh  # type: ignore[no-redef]
try:
    import diff_format as _df
except ImportError:  # pragma: no cover - package-relative import fallback
    from rescuezilla import diff_format as _df  # type: ignore[no-redef]

SNAPSHOTS_DIRNAME = "snapshots"
# Written by SeekZilla only after a fully successful backup of the drive
# (every partition imaged, not cancelled): the completion marker of every
# point inside `snapshots/` (all of them are created by SeekZilla v2.3+).
INFO_IMG_ID_FILENAME = "Info-img-id.txt"
SNAPSHOT_FULL_SUFFIX = "-full"
SNAPSHOT_DIFF_SUFFIX = "-diff"
SEEKZILLA_FULL_FOLDER_SUFFIX = "-img-seekzilla"
SEEKZILLA_DIFF_FOLDER_SUFFIX = "-diff-seekzilla"
DIFF_MANIFEST_FILENAME = "Info-rzdiff-manifest.json"

_TS_PREFIX_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})-(\d{2})(\d{2})(?:-(\d{2}))?")
_BLKID_LINE_RE = re.compile(r"^(/dev/\S+?):\s*(.*)$")
_BLKID_UUID_RE = re.compile(r'(?:^|\s)UUID="([^"]+)"')
_GENERIC_MODELS = frozenset(
    {
        "",
        "nvme device",
        "nvme",
        "device",
        "disk",
        "generic",
        "unknown",
        "linux device-mapper (linear)",
        "linux device-mapper (crypt)",
        "linux device-mapper (multipath)",
    }
)


def short_drive_name(drive_key: str) -> str:
    short = re.sub(r"^/dev/", "", str(drive_key or "").strip())
    short = re.sub(r"[^A-Za-z0-9._-]+", "_", short).strip("._-")
    return short or "disk"


def short_partition_name(part_key: str) -> str:
    return re.sub("/", "-", re.sub(r"^/dev/", "", str(part_key or "").strip()))


def _norm_model(text) -> str:
    return " ".join(str(text or "").replace("\\x20", " ").split()).lower()


def _strip_parted_model(norm_text: str) -> str:
    """Strip `parted` transport prefix/suffix (e.g. `ATA ... (scsi)`, `... (nvme)`)."""
    s = _norm_model(norm_text)
    s = re.sub(
        r"\s*\((?:scsi|nvme|virtblk|sd/mmc|loop|dm|md|xen|ide|file|virtio)\)$",
        "",
        s,
    ).strip()
    if s in _GENERIC_MODELS:
        return ""
    s = re.sub(r"^(?:ata|nvme|scsi|usb|virtio)\s+", "", s).strip()
    return "" if s in _GENERIC_MODELS else s


def _parse_lsblk_size(tok):
    m = re.match(r"^([0-9]+(?:[.,][0-9]+)?)([BKMGTPEZ]?)(?:i?B)?$", str(tok).strip())
    if not m:
        return None
    num_str = m.group(1)
    has_decimal = ("." in num_str) or ("," in num_str)
    unit = 1024 ** "BKMGTPEZ".index(m.group(2) or "B")
    return float(num_str.replace(",", ".")) * unit, unit, has_decimal


def _size_tolerance(info: dict) -> float:
    factor = 0.06 if info.get("has_decimal") else 0.51
    return factor * info["unit"] + 1


def read_blkdev_list(path: str):
    """Parse first `disk` row of Clonezilla/Rescuezilla `blkdev.list`."""
    rows = read_blkdev_list_rows(path)
    return rows[0] if rows else None


def read_blkdev_list_rows(path: str):
    """Parse every `disk` row of `blkdev.list` (Clonezilla multi-disk savedisk lists several)."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    if not lines:
        return []
    rows = []
    hdr = lines[0]
    model_off = hdr.find("MODEL")
    model_end = None
    if model_off >= 0:
        after_model = hdr[model_off + len("MODEL") :]
        m_next = re.search(r"\s+([A-Z0-9_:-]+)", after_model)
        if m_next:
            model_end = model_off + len("MODEL") + m_next.start(1)
    for line in lines[1:]:
        toks = line.split()
        if len(toks) < 4 or toks[3] != "disk":
            continue
        parsed = _parse_lsblk_size(toks[2])
        model = ""
        if model_off >= 0 and len(line) > model_off:
            model = (
                line[model_off:model_end].strip()
                if model_end is not None
                else line[model_off:].strip()
            )
        rows.append(
            {
                "kname": toks[0],
                "size": parsed[0] if parsed else None,
                "unit": parsed[1] if parsed else None,
                "has_decimal": parsed[2] if parsed else False,
                "model": _norm_model(model),
            }
        )
    return rows


def read_parted_model(folder_path: str, entries, disks) -> str:
    """Read `Model: ...` from `<disk>-pt.parted`."""
    candidates = []
    for d in disks or ():
        fname = d + "-pt.parted"
        if fname in entries:
            candidates.append(fname)
    for e in sorted(entries):
        if e.endswith("-pt.parted") and e not in candidates:
            candidates.append(e)
    for fname in candidates:
        try:
            with open(
                os.path.join(folder_path, fname), "r", encoding="utf-8", errors="replace"
            ) as fh:
                for line in fh:
                    if line.startswith("Model:"):
                        return _norm_model(line.split(":", 1)[1])
        except OSError:
            continue
    return ""


def is_partition_of_disk(part_short: str, disk_short: str) -> bool:
    """Kernel naming: `sda` -> `sda1`; `nvme0n1`/`mmcblk0`/`loop0` -> `nvme0n1p1`.

    A disk whose name ends in a digit always uses a `p` separator, so `nvme0n10`
    (another namespace) is NOT a partition of `nvme0n1`.
    """
    p = str(part_short or "")
    d = str(disk_short or "")
    if not d or not p.startswith(d) or len(p) == len(d):
        return False
    rest = p[len(d) :]
    if d[-1].isdigit():
        return bool(re.fullmatch(r"p\d+", rest))
    return bool(re.fullmatch(r"\d+", rest))


def read_blkid_uuids(folder_path: str, entries, disks, known_parts) -> set:
    """Filesystem UUIDs from `blkid.list` filtered strictly to THIS backup's drive."""
    if "blkid.list" not in entries:
        return set()
    uuids = set()
    disk_set = set(disks or ())
    part_set = set(known_parts or ())
    try:
        with open(
            os.path.join(folder_path, "blkid.list"), "r", encoding="utf-8", errors="replace"
        ) as fh:
            for raw in fh:
                m = _BLKID_LINE_RE.match(raw.strip())
                if not m:
                    continue
                pshort = short_partition_name(m.group(1))
                belongs = pshort in part_set
                if not belongs and disk_set:
                    for d in disk_set:
                        if pshort == d or is_partition_of_disk(pshort, d):
                            belongs = True
                            break
                if not belongs:
                    continue
                um = _BLKID_UUID_RE.search(m.group(2))
                if um and um.group(1).strip():
                    uuids.add(um.group(1).strip().lower())
    except OSError:
        return set()
    return uuids


def live_drive_uuids(dinfo) -> set:
    out = set()
    if not isinstance(dinfo, dict):
        return out
    for pinfo in (dinfo.get("partitions") or {}).values():
        if isinstance(pinfo, dict):
            u = str(pinfo.get("uuid") or "").strip().lower()
            if u:
                out.add(u)
    return out



# ----------------------------------------------------------------------
# v2.4.1: differential backup when the kernel renamed the drive
# (e.g. nvme0n1 <-> nvme1n1 swap between boots). Partitions are paired by
# partition number AND partition ID (PARTUUID) AND file-system UUID; any
# partition that cannot be confirmed is saved as a full copy.
# ----------------------------------------------------------------------
_BLKID_KV_RE = re.compile(r'(?:^|\s)([A-Z_]+)="([^"]*)"')

RENAME_MATCH_NOT_A_PARTITION = "not_a_partition"
RENAME_MATCH_NOT_IN_BASE = "not_in_base"
RENAME_MATCH_NO_PARTITION_ID = "no_partition_id"
RENAME_MATCH_PARTITION_ID_DIFFERS = "partition_id_differs"
RENAME_MATCH_FS_ID_DIFFERS = "filesystem_id_differs"
RENAME_MATCH_BASE_DISK_UNKNOWN = "base_disk_unknown"


def base_dir_disk_names(base_dir) -> list:
    """Short disk names a Full point was taken from (its `disk` file); [] if unknown."""
    try:
        with open(os.path.join(base_dir, "disk"), "r", encoding="utf-8", errors="replace") as fh:
            names = fh.read().split()
    except (OSError, TypeError):
        return []
    return [short_drive_name(n) for n in names]


def read_base_partition_ids(base_dir) -> dict:
    """{short_partition: {"uuid": str, "partuuid": str}} from a Full point's `blkid.list`.

    Values are lower-case; a missing key is "". Read-only.
    """
    out = {}
    try:
        with open(os.path.join(base_dir, "blkid.list"), "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except (OSError, TypeError):
        return out
    for raw in lines:
        m = _BLKID_LINE_RE.match(raw.strip())
        if not m:
            continue
        kv = {k: v for k, v in _BLKID_KV_RE.findall(" " + m.group(2))}
        out[short_partition_name(m.group(1))] = {
            "uuid": kv.get("UUID", "").strip().lower(),
            "partuuid": kv.get("PARTUUID", "").strip().lower(),
        }
    return out


def _partition_number(part_short, disk_short):
    if not is_partition_of_disk(part_short, disk_short):
        return None
    m = re.search(r"(\d+)$", part_short)
    return int(m.group(1)) if m else None


def _partition_short_for(disk_short, number):
    sep = "p" if str(disk_short)[-1:].isdigit() else ""
    return str(disk_short) + sep + str(int(number))


def map_renamed_partitions(base_dir, live_disk, live_partitions):
    """Pair this drive's partitions with the partitions of a base Full point.

    `live_disk`: drive key now (e.g. "/dev/nvme0n1"); anything that is not
    a `/dev/` path keeps the by-name behaviour (returns None).
    `live_partitions`: {partition_key: partition_info} of the live drive
    (partition_info from drive_state: "uuid", "partuuid").

    Returns None when the base was taken under the same drive name, or when
    the base does not say which single disk it holds (partition-only images,
    multi-disk images that include this name): partition names are then used
    as they are, exactly as before v2.4.1. Otherwise returns
    {"base_disk": str|None, "map": {live_short: base_short},
     "unmatched": {live_short: RENAME_MATCH_*}}.

    A partition is mapped only when ALL of these hold:
      * the same partition number exists in the base,
      * both sides have a partition ID (PARTUUID) and the IDs are equal,
      * the file-system UUIDs are equal (or neither side has one).
    """
    if not str(live_disk or "").startswith("/dev/"):
        # Not a kernel block device (image file, test fixture): by name only.
        return None
    live_short = short_drive_name(live_disk)
    names = base_dir_disk_names(base_dir) if base_dir else []
    if not names or live_short in names:
        return None
    base_disk = names[0] if len(names) == 1 else None
    result = {
        "base_disk": base_disk,
        "map": collections.OrderedDict(),
        "unmatched": collections.OrderedDict(),
        # {short now: same-number partition name in the base} (paired or not)
        "by_number": collections.OrderedDict(),
    }
    shorts = []
    for pk, pinfo in (live_partitions or {}).items():
        shorts.append((short_partition_name(pk), pinfo if isinstance(pinfo, dict) else {}))
    if base_disk is None:
        # A multi-disk image that does not contain this drive name: which of
        # its disks is this one cannot be told from partition IDs alone here.
        for short, _info in shorts:
            result["unmatched"][short] = RENAME_MATCH_BASE_DISK_UNKNOWN
        return result
    base_ids = read_base_partition_ids(base_dir)
    for short, info in shorts:
        number = _partition_number(short, live_short)
        if number is None:
            result["unmatched"][short] = RENAME_MATCH_NOT_A_PARTITION
            continue
        base_short = _partition_short_for(base_disk, number)
        result["by_number"][short] = base_short
        ids = base_ids.get(base_short)
        if ids is None:
            result["unmatched"][short] = RENAME_MATCH_NOT_IN_BASE
            continue
        live_partuuid = str(info.get("partuuid") or "").strip().lower()
        live_uuid = str(info.get("uuid") or "").strip().lower()
        if not ids["partuuid"] or not live_partuuid:
            result["unmatched"][short] = RENAME_MATCH_NO_PARTITION_ID
        elif ids["partuuid"] != live_partuuid:
            result["unmatched"][short] = RENAME_MATCH_PARTITION_ID_DIFFERS
        elif (ids["uuid"] or live_uuid) and ids["uuid"] != live_uuid:
            result["unmatched"][short] = RENAME_MATCH_FS_ID_DIFFERS
        else:
            result["map"][short] = base_short
    return result


def base_partition_name(rename, live_short):
    """Base partition name for `live_short` (None = cannot be paired)."""
    if rename is None:
        return live_short
    return (rename.get("map") or {}).get(live_short)


def _drive_capacity(info):
    try:
        return float(int(str(info.get("capacity")).strip()))
    except (TypeError, ValueError, AttributeError):
        return None


def _models_match(drive_model, blkdev_info, parted_model):
    """Compare live `drive_state` model against `blkdev.list` + `<disk>-pt.parted`."""
    dm_raw = _norm_model(drive_model)
    dm_core = _strip_parted_model(dm_raw)
    if not dm_core:
        return None
    refs = []
    if parted_model:
        pm_core = _strip_parted_model(parted_model)
        if pm_core:
            refs.append(pm_core)
    if blkdev_info and blkdev_info.get("model"):
        bm_core = _strip_parted_model(blkdev_info["model"])
        if bm_core and bm_core not in refs:
            refs.append(bm_core)
    if not refs:
        return None
    for ref in refs:
        if dm_core == ref:
            return True
        shorter, longer = (dm_core, ref) if len(dm_core) <= len(ref) else (ref, dm_core)
        if len(shorter) >= 8 and longer.startswith(shorter):
            return True
    return False


def parse_timestamp_from_name(name: str):
    """Return (epoch_seconds, 'YYYY-MM-DD HH:MM') if `name` starts with YYYY-MM-DD-HHMM."""
    m = _TS_PREFIX_RE.match(str(name or ""))
    if not m:
        return None, None
    try:
        yr, mo, dy, hr, mn = (int(m.group(i)) for i in range(1, 6))
        sc = int(m.group(6)) if m.group(6) else 0
        dt = datetime.datetime(yr, mo, dy, hr, mn, sc)
        return dt.timestamp(), "{:04d}-{:02d}-{:02d} {:02d}:{:02d}".format(
            yr, mo, dy, hr, mn
        )
    except ValueError:
        return None, None


def _dir_timestamp_and_display(dir_path: str, folder_name: str):
    """Return (sort_ts, display_time_str) from folder name prefix or parts/dir mtime."""
    parts_path = os.path.join(dir_path, "parts")
    try:
        mtime = (
            os.path.getmtime(parts_path)
            if os.path.isfile(parts_path)
            else os.path.getmtime(dir_path)
        )
    except OSError:
        mtime = 0.0
    name_ts, name_disp = parse_timestamp_from_name(folder_name)
    if name_ts is not None:
        return name_ts, name_disp
    if mtime > 0:
        try:
            disp = datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")
        except (OSError, OverflowError, ValueError):
            disp = ""
        return mtime, disp
    return 0.0, ""


def _dir_files_size_bytes(dir_path: str, entries=None) -> int:
    total = 0
    if entries is None:
        try:
            entries = os.listdir(dir_path)
        except OSError:
            return 0
    for name in entries:
        full = os.path.join(dir_path, name)
        try:
            st = os.lstat(full)
            if os.path.isfile(full) and not os.path.islink(full):
                total += st.st_size
        except OSError:
            continue
    return total


def _read_notes(dir_path: str, entries) -> str:
    if "rescuezilla.description.txt" not in entries:
        return ""
    try:
        with open(
            os.path.join(dir_path, "rescuezilla.description.txt"),
            "r",
            encoding="utf-8",
            errors="replace",
        ) as fh:
            return " ".join(fh.read().strip().split())
    except OSError:
        return ""


def _read_diff_manifest_raw(dir_path: str):
    path = os.path.join(dir_path, DIFF_MANIFEST_FILENAME)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _read_disks_and_parts(dir_path: str, entries):
    disks = []
    if "disk" in entries:
        try:
            with open(os.path.join(dir_path, "disk"), "r", encoding="utf-8", errors="replace") as fh:
                disks = fh.read().split()
        except OSError:
            pass
    parts = []
    if "parts" in entries:
        try:
            with open(os.path.join(dir_path, "parts"), "r", encoding="utf-8", errors="replace") as fh:
                parts = fh.read().split()
        except OSError:
            pass
    return disks, parts


def _lvm_pv_listed(dir_path: str, entries, part: str) -> bool:
    """True when `lvm_vg_dev.list` names `/dev/<part>` as an LVM physical volume."""
    if "lvm_vg_dev.list" not in entries:
        return False
    try:
        with open(
            os.path.join(dir_path, "lvm_vg_dev.list"), "r", encoding="utf-8", errors="replace"
        ) as fh:
            text = fh.read()
    except OSError:
        # Unreadable: cannot prove the partition is missing (prefer "complete").
        return True
    return re.search(r"/dev/" + re.escape(part) + r"(?![A-Za-z0-9])", text) is not None


def partition_has_image(dir_path: str, entries, part: str) -> bool:
    """True when partition `part` (from `parts`) has ANY kind of saved data.

    Mirrors `parser/clonezilla_image.py` (`scan_backup_image` + the LVM / swap
    handling): Partclone `<p>.<fs>-ptcl-img.*`, `<p>.dd-img.*`,
    `<p>.ntfs-img.*`, partimage `<p>.aa`, SeekZilla `<p>.<fs>-rzdiff-img.*`,
    or (images that never exist for these partitions) a swap
    `swappt-<p>.info`, an extended partition `<p>-ebr`, or an LVM physical
    volume listed in `lvm_vg_dev.list` (its data is in `<vg>-<lv>.*` images).
    Deliberately lenient: anything image-like starting with `<p>.` counts.
    """
    short = str(part or "").replace("/", "-")
    if not short:
        return True
    names = set(entries)
    if "swappt-" + short + ".info" in names or short + "-ebr" in names:
        return True
    prefix = short + "."
    for name in names:
        if not name.startswith(prefix):
            continue
        rest = name[len(prefix):]
        if "-img" in rest:
            return True
        # partimage split `<p>.aa`; NOT `<p>.info`, the marker Rescuezilla
        # writes for a Windows boot-reserved partition BEFORE imaging it.
        if re.fullmatch(r"[A-Za-z]{2,}", rest) and rest.lower() != "info":
            return True
    return _lvm_pv_listed(dir_path, entries, short)


def check_point_completeness(dir_path: str, entries=None, is_root=False):
    """(complete, reason) for one backup point (set root or `snapshots/<point>`).

    `snapshots/<point>` (always written by SeekZilla v2.3+): requires
    `Info-img-id.txt` (written only after a fully successful backup). A point
    holding differential data needs a manifest the restore engine accepts;
    a full point needs an image for every partition listed in `parts`.
    A `-diff` named point without any differential data and WITH the marker
    is the documented "no partition could be saved differentially" outcome,
    i.e. a regular standalone full: it is checked like a full point.

    The set root (may come from upstream Rescuezilla / Clonezilla, which write
    `Info-img-id.txt` at other times) is only incomplete when a partition of
    `parts` has no image of any format (see `partition_has_image`). Encrypted
    (eCryptfs) images cannot be inspected and are reported complete.
    """
    if entries is None:
        try:
            entries = os.listdir(dir_path)
        except OSError:
            return False, _("Folder cannot be read")
    if "ecryptfs.info" in entries:
        return True, ""
    if not is_root and INFO_IMG_ID_FILENAME not in entries:
        return False, _("Backup did not finish (no {filename})").format(
            filename=INFO_IMG_ID_FILENAME
        )
    if not is_root and _bh.is_differential_backup_dir_entries(entries):
        try:
            manifest = _df.load_diff_manifest(dir_path)
        except Exception:  # DiffFormatError, OSError, ...
            manifest = None
            reason = _("Differential manifest is unreadable")
        else:
            reason = _("Differential manifest is missing")
        if manifest is None:
            return False, reason
        return True, ""
    _disks, parts = _read_disks_and_parts(dir_path, entries)
    missing = [p for p in parts if not partition_has_image(dir_path, entries, p)]
    if missing:
        return False, _("No image for partition(s) {partitions}").format(
            partitions=", ".join(missing)
        )
    return True, ""


def truncated_image_problem(dir_path: str):
    """Reason text when a Partclone image is shorter / longer than its `.rzidx` says.

    Compares `.rzidx` `total_compressed` with the total size of the split
    files (the check `SeekableSplitStream` makes at restore time). Images
    without a readable seek index cannot be checked and are not reported.
    Cost: a few stat calls plus one small read per partition.
    """
    try:
        images = _bh.find_ptcl_images(dir_path, include_dd=True)
    except OSError:
        return None
    sc = None
    for img in images:
        seekidx = os.path.join(dir_path, "Info-seekidx-" + img.short_part + ".rzidx")
        if not os.path.isfile(seekidx) or not img.split_paths:
            continue
        if sc is None:
            sc = _bh._import_seekable_compressor()
        try:
            with open(seekidx, "rb") as fh:
                info = sc.parse_seekidx_bytes(fh.read())
            actual = sum(os.path.getsize(p) for p in img.split_paths)
        except (OSError, ValueError):
            continue
        if info["total_compressed"] != actual:
            return _(
                "Image of partition {p} is damaged or truncated ({a} bytes on disk, "
                "{e} bytes expected)"
            ).format(p=img.short_part, a=actual, e=info["total_compressed"])
    return None


def _not_indexable_reason(dir_path: str, entries):
    """Short reason why a full point has no partition a .rzbhash can be built for."""
    kinds = []
    for name in sorted(entries):
        parsed = _bh.parse_ptcl_split_name(name)
        if parsed is not None:
            _part, fs, comp = parsed
            if fs == "dd":
                label = _("partclone.dd images")
            elif comp in _bh.COMPRESSION_SUFFIX_TO_FORMAT:
                continue
            else:
                label = _("{compression} compression").format(compression=comp)
        elif re.search(r"\.dd-img\.aa$", name):
            label = _("dd images")
        elif re.search(r"\.ntfs-img\.aa$", name):
            label = _("ntfsclone images")
        else:
            continue
        if label not in kinds:
            kinds.append(label)
    if not kinds:
        return _("no Partclone image that can be indexed")
    return _("{kinds} cannot be indexed (zstd / gzip / uncompressed Partclone only)").format(
        kinds=", ".join(kinds)
    )


def is_valid_backup_point_dir(dir_path: str, is_root=False):
    """Inspect a single backup folder (root or snapshot). Returns info dict or None."""
    try:
        entries = os.listdir(dir_path)
    except OSError:
        return None
    is_diff = _bh.is_differential_backup_dir_entries(entries)
    has_parts = "parts" in entries and os.path.isfile(os.path.join(dir_path, "parts"))
    status = None
    if not is_diff:
        # Cheap pre-check (no extra listdir/open) for unrelated folders on a
        # large USB disk: a full point needs `parts` or a Partclone image name
        # (every `.rzbhash` counted by block_hash also needs its Partclone image).
        if not has_parts and not any(
            _bh.parse_ptcl_split_name(e) is not None for e in entries
        ):
            return None
        status = _bh.inspect_base_dir_bhash_status(dir_path)
        has_bhash = bool(status["bhash_parts"])
        has_ptcl = bool(status["ptcl_parts"])
        if not has_parts and not has_bhash and not has_ptcl:
            return None
    else:
        if not has_parts and DIFF_MANIFEST_FILENAME not in entries:
            return None
    folder_name = os.path.basename(os.path.normpath(dir_path))
    sort_ts, display_time = _dir_timestamp_and_display(dir_path, folder_name)
    disks, parts = _read_disks_and_parts(dir_path, entries)
    manifest = _read_diff_manifest_raw(dir_path) if is_diff else None
    base_rel = None
    base_suggested = None
    base_resolved = None
    if isinstance(manifest, dict):
        # A corrupt / hand-edited manifest must never break the scan.
        binfo = manifest.get("base_image")
        if not isinstance(binfo, dict):
            binfo = {}
        base_rel = binfo.get("relative_path")
        base_suggested = binfo.get("suggested_dir_name")
        if not isinstance(base_rel, str) or "\x00" in base_rel:
            base_rel = None
        if (
            not isinstance(base_suggested, str)
            or not base_suggested
            or base_suggested in (".", "..")
            or "/" in base_suggested
            or "\x00" in base_suggested
        ):
            base_suggested = None
        if base_rel:
            cand = os.path.normpath(os.path.join(dir_path, base_rel))
            if os.path.isdir(cand):
                base_resolved = os.path.realpath(cand)
        if base_resolved is None and base_suggested:
            cand = os.path.normpath(os.path.join(os.path.dirname(dir_path), base_suggested))
            if os.path.isdir(cand):
                base_resolved = os.path.realpath(cand)
    complete, incomplete_reason = check_point_completeness(dir_path, entries, is_root=is_root)
    return {
        "path": dir_path,
        "realpath": os.path.realpath(dir_path),
        "name": folder_name,
        "kind": "diff" if is_diff else "full",
        "is_root": bool(is_root),
        # False for an interrupted / failed point: never a differential base.
        "complete": complete,
        "incomplete_reason": incomplete_reason,
        "entries": entries,
        "disks": disks,
        "parts": parts,
        "sort_ts": sort_ts,
        "display_time": display_time,
        "size_bytes": _dir_files_size_bytes(dir_path, entries),
        "notes": _read_notes(dir_path, entries),
        "bhash_status": status,
        "manifest": manifest,
        "base_relative_path": base_rel,
        "base_suggested_dir_name": base_suggested,
        "base_resolved_realpath": base_resolved,
        # True when this full point holds >=1 indexable Partclone image
        # (a point without any cannot serve as a differential base).
        "has_ptcl_images": bool(status and status["ptcl_parts"]),
    }


def snapshots_root(set_dir: str):
    """`<set_dir>/snapshots` when it is a real directory (never a symlink), else None."""
    if not set_dir:
        return None
    path = os.path.join(set_dir, SNAPSHOTS_DIRNAME)
    if os.path.islink(path) or not os.path.isdir(path):
        return None
    return path


def timeline_sort_key(point):
    """Sort key (use with reverse=True) giving the timeline newest first.

    The root is the Initial Full by construction (snapshots are only ever added
    after it), so it always sorts last: a root without a timestamp in its name
    is dated by `parts` mtime, which becomes "now" after the set is copied to
    another disk without preserving mtimes, while snapshots keep their names.
    """
    return (0 if point.get("is_root") else 1, point.get("sort_ts") or 0.0, point.get("name") or "")


def inspect_backup_set(set_dir: str):
    """Inspect a top-level backup-set folder and any snapshots under `<set_dir>/snapshots/`.

    Returns a dict describing the backup set, its full timeline (newest first),
    its `latest_full` point (used as base for the next differential backup), and
    hardware/UUID identity metadata; or None if `set_dir` is not a full backup set.
    """
    if not set_dir or not os.path.isdir(set_dir):
        return None
    root_info = is_valid_backup_point_dir(set_dir, is_root=True)
    if root_info is None or root_info["kind"] != "full":
        return None

    points = [root_info]
    snap_root = snapshots_root(set_dir)
    if snap_root is not None:
        try:
            snap_names = sorted(os.listdir(snap_root))
        except OSError:
            snap_names = []
        for sname in snap_names:
            spath = os.path.join(snap_root, sname)
            if not os.path.isdir(spath) or os.path.islink(spath):
                continue
            sinfo = is_valid_backup_point_dir(spath)
            if sinfo is not None:
                points.append(sinfo)

    points.sort(key=timeline_sort_key, reverse=True)

    # Index points by realpath so diff entries get a friendly `base_label`.
    by_real = {p["realpath"]: p for p in points}
    for p in points:
        if p["kind"] == "diff":
            breal = p.get("base_resolved_realpath")
            bpt = by_real.get(breal) if breal else None
            if bpt is not None:
                if bpt["is_root"]:
                    p["base_label"] = (
                        _("Initial Full ({t})").format(t=bpt["display_time"])
                        if bpt["display_time"]
                        else _("Initial Full")
                    )
                else:
                    p["base_label"] = (
                        _("{t} Full").format(t=bpt["display_time"])
                        if bpt["display_time"]
                        else bpt["name"]
                    )
                p["base_missing"] = False
            else:
                p["base_label"] = p.get("base_suggested_dir_name") or p.get("base_relative_path") or "?"
                p["base_missing"] = breal is None
        else:
            p["base_label"] = _("Initial Full") if p["is_root"] else _("Standalone Full")
            p["base_missing"] = False

    # Newest Full point inside this backup set (used as base for next Differential).
    # A snapshot "full" point without any Partclone image (e.g. a differential
    # backup interrupted before its first partition, which only has metadata)
    # is never picked as base; the root always remains the final fallback.
    # An incomplete point (interrupted / failed backup) is never a base, and
    # neither is a point whose image does not match its seek index (only the
    # candidate actually chosen is read, newest first). Without any complete
    # Full point the set is listed but not `ready` (`not_ready_reason`).
    full_points = [p for p in points if p["kind"] == "full"]
    base_candidates = [
        p for p in full_points if p["complete"] and (p["is_root"] or p["has_ptcl_images"])
    ]
    latest_full = None
    for cand in base_candidates:
        problem = truncated_image_problem(cand["path"])
        if problem:
            cand["complete"] = False
            cand["incomplete_reason"] = problem
            continue
        latest_full = cand
        break
    not_ready_reason = ""
    if latest_full is None:
        worst = next((p for p in full_points if not p["complete"]), root_info)
        not_ready_reason = _("No complete Full point in this folder ({r})").format(
            r=worst.get("incomplete_reason") or _("incomplete")
        )
    # Identity / matching metadata always comes from a real point (root fallback).
    meta_point = latest_full or root_info
    status = meta_point["bhash_status"] or _bh.inspect_base_dir_bhash_status(meta_point["path"])

    # Hardware & UUID metadata from latest_full, falling back to root.
    def _meta_source(check_fn):
        val = check_fn(meta_point)
        if val:
            return val
        if meta_point is not root_info:
            return check_fn(root_info)
        return val

    disks = _meta_source(lambda pt: pt["disks"])
    bhash_parts = list(status["bhash_parts"])
    ptcl_parts = list(status["ptcl_parts"])
    known_parts = sorted(set(bhash_parts) | set(ptcl_parts) | set(meta_point["parts"]))
    blkdev_rows = _meta_source(
        lambda pt: read_blkdev_list_rows(os.path.join(pt["path"], "blkdev.list"))
        if "blkdev.list" in pt["entries"]
        else []
    ) or []
    blkdev = blkdev_rows[0] if blkdev_rows else None
    parted_model = _meta_source(
        lambda pt: read_parted_model(pt["path"], pt["entries"], pt["disks"] or disks)
    )
    blkid_uuids = _meta_source(
        lambda pt: read_blkid_uuids(pt["path"], pt["entries"], pt["disks"] or disks, known_parts)
    )

    has_complete_full = latest_full is not None
    # Index building only makes sense for a usable base.
    missing_images = list(status["missing_images"]) if has_complete_full else []
    has_any_bhash = bool(bhash_parts) and has_complete_full
    needs_bhash = bool(missing_images)
    # A complete base whose images can never get a .rzbhash (bzip2/lz4/xz,
    # partclone.dd, ntfsclone, ...): Full only, no "Build Index" possible.
    not_indexable_reason = ""
    if has_complete_full and not bhash_parts and not missing_images:
        not_indexable_reason = _not_indexable_reason(meta_point["path"], meta_point["entries"])
    latest_activity_ts = points[0]["sort_ts"] if points else root_info["sort_ts"]
    latest_activity_display = points[0]["display_time"] if points else root_info["display_time"]

    return {
        "set_dir": set_dir,
        "set_name": os.path.basename(os.path.normpath(set_dir)),
        "root_info": root_info,
        "timeline": points,
        "snapshot_count": len(points),
        "full_count": len(full_points),
        "diff_count": len(points) - len(full_points),
        "latest_activity_ts": latest_activity_ts,
        "latest_activity_display": latest_activity_display,
        # None when the folder has no complete Full point (see not_ready_reason).
        "latest_full_dir": latest_full["path"] if latest_full else None,
        "latest_full_name": latest_full["name"] if latest_full else None,
        "latest_full_is_root": latest_full["is_root"] if latest_full else False,
        "latest_full_display": latest_full["display_time"] if latest_full else "",
        "has_complete_full": has_complete_full,
        "not_ready_reason": not_ready_reason,
        "not_indexable_reason": not_indexable_reason,
        "incomplete_count": sum(1 for p in points if not p["complete"]),
        "disks": list(disks or ()),
        "parts": list(meta_point["parts"] or root_info["parts"]),
        "bhash_parts": bhash_parts,
        "ptcl_parts": ptcl_parts,
        "known_parts": known_parts,
        "missing_images": missing_images,
        "missing_bhash_count": len(missing_images),
        "missing_bhash_bytes": int(status["total_missing_compressed_bytes"]),
        "has_any_bhash": has_any_bhash,
        "needs_bhash": needs_bhash,
        "fully_indexed": not needs_bhash,
        "ready": has_complete_full and has_any_bhash and not needs_bhash,
        "blkdev": blkdev,
        "blkdev_rows": list(blkdev_rows),
        "parted_model": parted_model,
        "blkid_uuids": blkid_uuids,
    }


_IMAGE_FOLDER_MARKERS = ("disk", "clonezilla-img", INFO_IMG_ID_FILENAME, "dev-fs.list", "blkdev.list")


def _looks_like_image_folder(path: str) -> bool:
    """A Clonezilla / Rescuezilla / SeekZilla image folder (root, snapshot or flat diff)."""
    if not os.path.isfile(os.path.join(path, "parts")):
        return False
    return any(os.path.exists(os.path.join(path, m)) for m in _IMAGE_FOLDER_MARKERS)


def destination_problem(parent_dir: str):
    """None, or a dict when `parent_dir` is an image folder or lies inside one.

    That covers a backup-set root, its `snapshots/`, any `snapshots/<point>`
    and deeper. A new backup saved there would either be invisible to every
    scan or (inside `snapshots/`) become a "recovery point" of that set and
    replace its disk / UUID identity. Returns
    {"message", "set_dir" (outermost image folder), "suggested_parent"}.
    """
    if not parent_dir:
        return None
    path = os.path.normpath(os.path.abspath(parent_dir))
    outermost = _outermost_image_folder(path)
    via = ""
    if outermost is None:
        # Same check on the REAL location: a symbolic link (e.g. `link ->
        # <set>/snapshots`) must not smuggle a backup into a backup set.
        real = os.path.realpath(path)
        if real != path:
            outermost = _outermost_image_folder(real)
            if outermost is not None:
                via = real
                path_for_msg = path
    if outermost is None:
        return None
    suggested = os.path.dirname(outermost)
    # Whole sentences (not fragments) so that every case translates naturally.
    if via:
        path = path_for_msg
        template = _(
            "The destination folder {p} is inside the backup folder {s} (through a "
            "symbolic link to {via}). A backup saved here would be mixed into that backup "
            "folder (or be invisible to Restore). Click Browse and choose the folder that "
            "contains it instead: {sug}"
        )
    elif outermost == path:
        template = _(
            "The destination folder {p} is itself the backup folder {s}. A backup saved "
            "here would be mixed into that backup folder (or be invisible to Restore). "
            "Click Browse and choose the folder that contains it instead: {sug}"
        )
    else:
        template = _(
            "The destination folder {p} is inside the backup folder {s}. A backup saved "
            "here would be mixed into that backup folder (or be invisible to Restore). "
            "Click Browse and choose the folder that contains it instead: {sug}"
        )
    message = template.format(p=path, s=outermost, via=via, sug=suggested)
    return {"message": message, "set_dir": outermost, "suggested_parent": suggested}


def _outermost_image_folder(path):
    """Outermost image folder among `path` and its ancestors (literal walk), or None."""
    outermost = None
    cur = path
    while True:
        try:
            if _looks_like_image_folder(cur):
                outermost = cur
        except OSError:
            pass
        nxt = os.path.dirname(cur)
        if nxt == cur:
            break
        cur = nxt
    return outermost


def discover_per_drive_backup_sets(
    parent_dir: str,
    drive_keys,
    drive_state: dict,
    partitions_to_backup_by_drive=None,
):
    """Scan `parent_dir` and match backup-set folders independently per selected drive.

    Returns dict:
        {
            "drives": OrderedDict[drive_key -> {
                "drive_key": dk,
                "short_drive": short,
                "backup_sets": [set_entry, ...],   # newest active usable set first
                "default_choice": {"action": "existing_diff"|"new_full", "set_dir": ...},
            }],
            "other_backups_count": int,            # valid full backup sets belonging to other PCs/drives
            "legacy_flat_diff_count": int,         # top-level legacy v2.0-v2.2 flat diff dirs
        }
    """
    keys = [drive_keys] if isinstance(drive_keys, str) else list(drive_keys or [])
    all_drives = drive_state or {}
    shorts = {dk: short_drive_name(dk) for dk in keys}
    part_shorts = {}
    for dk in keys:
        selected_parts = (partitions_to_backup_by_drive or {}).get(dk)
        if selected_parts:
            part_shorts[dk] = {short_partition_name(pk) for pk in selected_parts.keys()}
        else:
            parts = (all_drives.get(dk) or {}).get("partitions") or {}
            part_shorts[dk] = {short_partition_name(pk) for pk in parts.keys()}
    live_uuids = {dk: live_drive_uuids(all_drives.get(dk)) for dk in keys}
    live_parts = {}
    for dk in keys:
        drive_parts = (all_drives.get(dk) or {}).get("partitions") or {}
        live_parts[dk] = collections.OrderedDict(
            (pk, pinfo)
            for pk, pinfo in drive_parts.items()
            if short_partition_name(pk) in part_shorts[dk]
        )

    result_drives = collections.OrderedDict()
    for dk in keys:
        result_drives[dk] = {
            "drive_key": dk,
            "short_drive": shorts[dk],
            "backup_sets": [],
            "default_choice": {"action": "new_full", "set_dir": None},
        }
    if not parent_dir or not keys or not os.path.isdir(parent_dir):
        return {
            "drives": result_drives,
            "other_backups_count": 0,
            "legacy_flat_diff_count": 0,
            "destination_problem": None,
        }
    # Destination inside a backup set (its root, snapshots/, a point ...):
    # nothing is offered; Step 4 shows the message and refuses Next.
    dest_problem = destination_problem(parent_dir)
    if dest_problem is not None:
        return {
            "drives": result_drives,
            "other_backups_count": 0,
            "legacy_flat_diff_count": 0,
            "destination_problem": dest_problem,
        }

    try:
        names = sorted(os.listdir(parent_dir))
    except OSError:
        return {
            "drives": result_drives,
            "other_backups_count": 0,
            "legacy_flat_diff_count": 0,
            "destination_problem": None,
        }

    scanned_sets = []
    legacy_flat_diffs = []
    for name in names:
        path = os.path.join(parent_dir, name)
        if not os.path.isdir(path):
            continue
        if os.path.islink(path) and destination_problem(
            os.path.dirname(os.path.realpath(path))
        ) is not None:
            # A symbolic link to a point inside another backup set (e.g. to
            # `<set>/snapshots/<ts>-full`) is never a backup set of its own.
            continue
        try:
            entries = os.listdir(path)
        except OSError:
            continue
        if _bh.is_differential_backup_dir_entries(entries):
            legacy_flat_diffs.append((name, path))
            continue
        try:
            bset = inspect_backup_set(path)
        except Exception:  # one damaged folder must never hide all the others
            bset = None
        if bset is not None:
            scanned_sets.append(bset)

    # Also attach any legacy flat sibling diffs (from SeekZilla v2.0-v2.2) under
    # their parent backup set so the user can see them clearly in Step 4.
    legacy_diffs_by_base_real = collections.defaultdict(list)
    for dname, dpath in legacy_flat_diffs:
        try:
            dinfo = is_valid_backup_point_dir(dpath)
        except Exception:
            dinfo = None
        if dinfo and dinfo.get("base_resolved_realpath"):
            legacy_diffs_by_base_real[dinfo["base_resolved_realpath"]].append(dinfo)
    for bset in scanned_sets:
        root_real = bset["root_info"]["realpath"]
        bset["legacy_sibling_diffs"] = sorted(
            legacy_diffs_by_base_real.get(root_real, []),
            key=lambda p: (p["sort_ts"], p["name"]),
            reverse=True,
        )

    def _uuid_status(bset, dk):
        fu = bset.get("blkid_uuids") or set()
        du = live_uuids.get(dk) or set()
        if not fu or not du:
            return None
        return bool(fu & du)

    def _hardware_ref(bset, dk):
        """(blkdev row, parted model) describing the disk `dk` inside `bset`.

        Multi-disk images (Clonezilla savedisk `sda sdb`) list several rows:
        compare against the row of this very disk, never against the first one.
        """
        rows = bset.get("blkdev_rows") or []
        if len(rows) <= 1 and len(bset.get("disks") or ()) <= 1:
            return bset.get("blkdev"), bset.get("parted_model")
        short = shorts[dk]
        row = next((r for r in rows if r.get("kname") == short), None)
        if row is None:
            return None, ""
        pmodel = ""
        fname = short + "-pt.parted"
        for folder in (bset.get("latest_full_dir"), bset.get("set_dir")):
            if folder and os.path.isfile(os.path.join(folder, fname)):
                pmodel = read_parted_model(folder, [fname], [short])
                break
        return row, pmodel

    def _blkdev_contradicts(bset, dk):
        if _uuid_status(bset, dk) is False:
            return True
        info, parted_model = _hardware_ref(bset, dk)
        if not info or info["size"] is None:
            return False
        dinfo = all_drives.get(dk)
        if not isinstance(dinfo, dict):
            return False
        cap = _drive_capacity(dinfo)
        if cap is None:
            return False
        if abs(cap - info["size"]) > _size_tolerance(info):
            return True
        return _models_match(dinfo.get("model"), info, parted_model) is False

    def _base_drive_name(bset):
        info = bset.get("blkdev")
        if info and info.get("kname"):
            return info["kname"]
        if len(bset["disks"]) == 1:
            return bset["disks"][0]
        return None

    def _blkdev_drift_match(bset):
        """Unique selected drive matching hardware/UUID when device node drifted."""
        # Prefer UUID match if unique.
        uuid_hits = [dk for dk in keys if _uuid_status(bset, dk) is True]
        if len(uuid_hits) == 1:
            return uuid_hits[0]
        info = bset.get("blkdev")
        if not info or info["size"] is None:
            return None
        if not info["model"] and not bset.get("parted_model"):
            return None
        tolerance = _size_tolerance(info)
        hits = []
        for dk, dinfo in all_drives.items():
            if not isinstance(dinfo, dict):
                continue
            cap = _drive_capacity(dinfo)
            if cap is None or abs(cap - info["size"]) > tolerance:
                continue
            if _models_match(dinfo.get("model"), info, bset.get("parted_model")) is True:
                hits.append(dk)
        if len(hits) != 1 or hits[0] not in shorts:
            return None
        return hits[0]

    matched_set_dirs = set()
    for dk in keys:
        short = shorts[dk]
        drive_entries = []
        for bset in scanned_sets:
            contradicts = _blkdev_contradicts(bset, dk)
            # The `disk` file is authoritative; the folder name suffix (which
            # the user may have typed or renamed) is only a fallback when the
            # folder does not say which disk it holds.
            direct_match = (
                not contradicts
                and (
                    short in bset["disks"]
                    or (
                        not bset["disks"]
                        and (
                            bset["set_name"].endswith("-" + short)
                            or bool(part_shorts[dk] & set(bset["known_parts"]))
                        )
                    )
                )
            )
            drifted = False
            if not direct_match:
                if contradicts:
                    continue
                drift_dk = _blkdev_drift_match(bset)
                if drift_dk != dk:
                    continue
                bname = _base_drive_name(bset)
                drifted = bname is not None and bname != short
            matched_set_dirs.add(bset["set_dir"])
            entry = dict(bset)
            entry["drive_key"] = dk
            entry["drifted"] = drifted  # recomputed below once partitions are paired
            entry["base_drive_name"] = _base_drive_name(bset)
            entry["uuid_match"] = _uuid_status(bset, dk)
            # v2.4.1: the newest Full point may have been taken under another
            # drive name (kernel renamed the drive): pair partitions by number
            # + partition ID + file-system UUID (None = same name, no pairing).
            rename = (
                map_renamed_partitions(bset["latest_full_dir"], dk, live_parts[dk])
                if bset["latest_full_dir"]
                else None
            )
            entry["rename_match"] = rename
            bhash_set = set(bset["bhash_parts"])
            known_set = set(bset["known_parts"])
            entry["matched_partitions"] = sorted(
                p for p in part_shorts[dk] if base_partition_name(rename, p) in bhash_set
            )
            entry["overlap_parts"] = sorted(
                p for p in part_shorts[dk] if base_partition_name(rename, p) in known_set
            )
            entry["overlap_count"] = len(entry["overlap_parts"])
            entry["selected_part_count"] = len(part_shorts[dk])
            entry["multi_disk"] = len(bset["disks"] or ()) > 1
            # Why "Differential" cannot be used for this drive ("" = possible,
            # possibly after building the missing .rzbhash index files).
            # `drifted` now means: the drive name changed AND no partition of
            # the newest Full point could be confirmed (Full only). A renamed
            # drive whose partitions pair up is a normal differential target
            # (`renamed` is only shown as information).
            if rename is not None:
                blocked_by_rename = not rename["map"]
            else:
                # Same name as the newest Full point, or a base that does not
                # say which disk it holds (old by-name behaviour).
                blocked_by_rename = drifted and short not in base_dir_disk_names(
                    bset["latest_full_dir"] or ""
                )
            entry["drifted"] = blocked_by_rename
            entry["renamed"] = bool(drifted or rename is not None)
            if rename is not None and rename.get("base_disk"):
                entry["base_drive_name"] = rename["base_disk"]
            if blocked_by_rename:
                entry["diff_blocker"] = _("device name changed")
            elif not bset["has_complete_full"]:
                entry["diff_blocker"] = bset["not_ready_reason"]
            elif bset["not_indexable_reason"]:
                entry["diff_blocker"] = bset["not_indexable_reason"]
            else:
                entry["diff_blocker"] = ""
            # Compatibility candidate dict usable by build_differential_partition_preview()
            entry["preview_candidate"] = {
                "base_dirs_by_drive": {dk: bset["latest_full_dir"]},
                "missing_drives": [],
                "drifted_drives": (
                    {dk: entry["base_drive_name"]} if blocked_by_rename else {}
                ),
                "base_parts_by_drive": {dk: list(bset["known_parts"])},
                "missing_bhash_by_drive": (
                    {dk: [(bset["latest_full_dir"], list(bset["missing_images"]))]}
                    if bset["missing_images"]
                    else {}
                ),
            }
            drive_entries.append(entry)

        # Sort: non-drifted first, then UUID-confirmed / overlapping partitions,
        # then newest activity timestamp descending.
        drive_entries.sort(
            key=lambda e: (
                0 if not e["drifted"] else 1,
                0 if e["overlap_count"] > 0 else 1,
                -(e["latest_activity_ts"] or 0.0),
                e["set_name"],
            )
        )
        result_drives[dk]["backup_sets"] = drive_entries
        # Default candidates: Differential must be possible (not drifted, a
        # complete Full point, indexable), the folder shares partitions with
        # this drive, and it holds only this disk (a multi-disk Clonezilla
        # image would otherwise be the default of several cards at once).
        usable = [
            e
            for e in drive_entries
            if not e["diff_blocker"] and e["overlap_count"] > 0 and not e["multi_disk"]
        ]
        if usable:
            # Default: newest matching backup-set folder in Differential mode!
            result_drives[dk]["default_choice"] = {
                "action": "existing_diff",
                "set_dir": usable[0]["set_dir"],
                # Newest Full point of that set (root or snapshots/*-full).
                "base_dir": usable[0]["latest_full_dir"],
            }
        else:
            result_drives[dk]["default_choice"] = {
                "action": "new_full",
                "set_dir": None,
            }

    other_count = sum(1 for b in scanned_sets if b["set_dir"] not in matched_set_dirs)
    return {
        "drives": result_drives,
        "other_backups_count": other_count,
        "legacy_flat_diff_count": len(legacy_flat_diffs),
        "destination_problem": None,
    }


def _sanitize_snapshot_stem(name: str) -> str:
    stem = str(name or "").strip()
    for suf in (SEEKZILLA_FULL_FOLDER_SUFFIX, SEEKZILLA_DIFF_FOLDER_SUFFIX):
        if stem.endswith(suf) and len(stem) > len(suf):
            stem = stem[: -len(suf)]
            break
    return stem


def _new_full_folder_name(name: str) -> str:
    """`ts-diff` / `ts-full` / `ts` -> `ts-img-seekzilla` (never `ts-diff-img-seekzilla`)."""
    stem = str(name or "")
    for suf in (SNAPSHOT_DIFF_SUFFIX, SNAPSHOT_FULL_SUFFIX):
        if stem.endswith(suf) and len(stem) > len(suf):
            stem = stem[: -len(suf)]
            break
    if not stem.endswith(SEEKZILLA_FULL_FOLDER_SUFFIX):
        stem += SEEKZILLA_FULL_FOLDER_SUFFIX
    return stem


def _snapshots_dir_error(set_dir: str):
    """Error text when `<set_dir>/snapshots` exists but is a symlink / not a directory."""
    path = os.path.join(set_dir, SNAPSHOTS_DIRNAME)
    if os.path.lexists(path) and (os.path.islink(path) or not os.path.isdir(path)):
        return _(
            "Refusing to write into {path}: it is a symbolic link or not a folder."
        ).format(path=path)
    return None


def resolve_diff_base_dir(set_dir: str, base_dir=None):
    """(base_dir, error) for a differential point inside backup set `set_dir`.

    Without `base_dir` the newest usable Full point of the set is used (root or
    `snapshots/*-full`). An explicit `base_dir` must be the set root or a direct
    `snapshots/<name>` child of it, and must not be a differential folder.
    """
    info = inspect_backup_set(set_dir)
    if info is None:
        return None, _("Selected folder is not a full backup: {path}").format(path=str(set_dir))
    if not info["has_complete_full"]:
        return None, _(
            "Differential backup into {path} is not possible: {reason}. "
            "Choose Full (new full point in this folder) or New backup folder."
        ).format(path=str(set_dir), reason=info["not_ready_reason"])
    if not base_dir:
        return info["latest_full_dir"], None
    if not os.path.isdir(base_dir):
        return None, _("Differential base folder does not exist: {path}").format(
            path=str(base_dir)
        )
    set_real = os.path.realpath(set_dir)
    base_real = os.path.realpath(base_dir)
    snap_real = os.path.join(set_real, SNAPSHOTS_DIRNAME)
    inside = base_real == set_real or (
        os.path.dirname(base_real) == snap_real
        and _snapshots_dir_error(set_dir) is None
    )
    if not inside:
        return None, _(
            "Differential base folder {base} is not a Full point of backup folder {path}"
        ).format(base=str(base_dir), path=str(set_dir))
    try:
        entries = os.listdir(base_dir)
    except OSError as exc:
        return None, _("Cannot read differential base folder {base}: {error}").format(
            base=str(base_dir), error=str(exc)
        )
    if _bh.is_differential_backup_dir_entries(entries):
        return None, _(
            "Differential base folder {base} is itself a differential backup; "
            "choose a Full point."
        ).format(base=str(base_dir))
    if os.path.realpath(base_dir) != os.path.realpath(info["latest_full_dir"]):
        # Not the scanned candidate: check it the same way (completeness +
        # image size against its seek index).
        point = next(
            (p for p in info["timeline"] if p["realpath"] == base_real), None
        )
        if point is None or not point["complete"]:
            return None, _(
                "Differential base folder {base} is an incomplete backup ({reason}); "
                "choose a complete Full point."
            ).format(
                base=str(base_dir),
                reason=str(
                    (point or {}).get("incomplete_reason")
                    or _("not a recovery point of this folder")
                ),
            )
        problem = truncated_image_problem(base_dir)
        if problem:
            return None, _("Differential base folder {base} cannot be used: {problem}").format(
                base=str(base_dir), problem=problem
            )
    return base_dir, None


def backup_set_dir_error(set_dir: str):
    """Error text unless `set_dir` is a real backup-set ROOT (never a snapshot / inside one)."""
    if not set_dir or not os.path.isdir(set_dir):
        return _("Selected backup folder does not exist: {path}").format(path=str(set_dir))
    path = os.path.normpath(os.path.abspath(set_dir))
    parent_problem = destination_problem(os.path.dirname(path))
    if parent_problem is None:
        # `set_dir` may itself be a symbolic link to a point inside a set.
        parent_problem = destination_problem(os.path.dirname(os.path.realpath(path)))
    if parent_problem is not None:
        return _(
            "Selected backup folder {path} is inside the backup folder {set_dir} "
            "(a recovery point, not a backup-set folder)."
        ).format(path=path, set_dir=parent_problem["set_dir"])
    if inspect_backup_set(path) is None:
        return _("Selected folder is not a full backup folder: {path}").format(path=path)
    return None


def default_step5_name(per_drive_choices: dict, timestamp_str: str) -> str:
    """Default Step 5 folder/snapshot name matching the selected Step 4 actions."""
    actions = {
        (c or {}).get("action", "new_full") for c in (per_drive_choices or {}).values()
    }
    if not actions or actions == {"new_full"}:
        return timestamp_str + SEEKZILLA_FULL_FOLDER_SUFFIX
    if actions == {"existing_diff"}:
        return timestamp_str + SNAPSHOT_DIFF_SUFFIX
    if actions == {"existing_full"}:
        return timestamp_str + SNAPSHOT_FULL_SUFFIX
    # Mixed (e.g. Drive 1 existing_diff + Drive 2 existing_full or new_full)
    return timestamp_str


def plan_backup_destinations(
    parent_dir: str,
    folder_name: str,
    drive_keys,
    per_drive_choices: dict,
):
    """Compute exact per-drive destination paths and diff base dirs.

    Returns (plan_dict, error_message_or_None).
    `plan_dict` contains:
        - `dest_dirs_by_drive`: OrderedDict[dk -> dest_dir]
        - `diff_base_dirs_by_drive`: OrderedDict[dk -> latest_full_dir]  (only existing_diff drives)
        - `modes_by_drive`: OrderedDict[dk -> "new_full"|"existing_full"|"existing_diff"]
        - `set_dirs_by_drive`: OrderedDict[dk -> set_dir_or_None]
        - `existing_conflicts`: list of destination paths that already exist
    """
    keys = list(drive_keys or [])
    raw_name = str(folder_name or "").strip()
    if (
        not raw_name
        or raw_name in (".", "..")
        or "/" in raw_name
        or "\\" in raw_name
        or "\x00" in raw_name
        or os.path.basename(raw_name) != raw_name
    ):
        return None, _("Please enter a valid folder / snapshot name (no slashes or '..').")

    dest_dirs = collections.OrderedDict()
    diff_bases = collections.OrderedDict()
    modes = collections.OrderedDict()
    set_dirs = collections.OrderedDict()

    new_full_drives = [
        dk
        for dk in keys
        if ((per_drive_choices or {}).get(dk) or {}).get("action", "new_full")
        == "new_full"
    ]
    # Never plan a backup inside an image folder (set root, its snapshots/ or
    # a point): see destination_problem().
    if parent_dir:
        problem = destination_problem(parent_dir)
        if problem is not None:
            return None, problem["message"]

    for dk in keys:
        choice = (per_drive_choices or {}).get(dk) or {"action": "new_full"}
        action = choice.get("action", "new_full")
        modes[dk] = action
        set_dir = choice.get("set_dir")
        set_dirs[dk] = set_dir
        short = short_drive_name(dk)

        if action == "new_full":
            if not parent_dir:
                return None, _("Please select a destination folder first.")
            if len(keys) > 1:
                # Same rule as v2.2 compute_backup_dest_dirs(): a backup of two
                # or more drives names EVERY new folder `<name>-<drive>`, even
                # when only one drive gets a new folder.
                base_clean = raw_name
                if len(new_full_drives) < len(keys) or base_clean.endswith(
                    (SNAPSHOT_DIFF_SUFFIX, SNAPSHOT_FULL_SUFFIX)
                ):
                    # Mixed mode / `ts-diff` -> `ts-img-seekzilla-sda`
                    # (never `ts-diff-img-seekzilla`).
                    base_clean = _new_full_folder_name(base_clean)
                dest = os.path.join(parent_dir, base_clean + "-" + short)
            else:
                # Single drive: the user's exact name (upstream behaviour).
                dest = os.path.join(parent_dir, raw_name)
            dest_dirs[dk] = dest
        elif action == "existing_full":
            set_err = backup_set_dir_error(set_dir)
            if set_err:
                return None, set_err
            snap_err = _snapshots_dir_error(set_dir)
            if snap_err:
                return None, snap_err
            stem = _sanitize_snapshot_stem(raw_name)
            if stem.endswith(SNAPSHOT_DIFF_SUFFIX):
                stem = stem[: -len(SNAPSHOT_DIFF_SUFFIX)]
            snap_name = (
                stem if stem.endswith(SNAPSHOT_FULL_SUFFIX) else stem + SNAPSHOT_FULL_SUFFIX
            )
            dest_dirs[dk] = os.path.join(set_dir, SNAPSHOTS_DIRNAME, snap_name)
        elif action == "existing_diff":
            set_err = backup_set_dir_error(set_dir)
            if set_err:
                return None, set_err
            snap_err = _snapshots_dir_error(set_dir)
            if snap_err:
                return None, snap_err
            # Default base = newest Full point of the set (NOT always the root).
            base_dir, base_err = resolve_diff_base_dir(set_dir, choice.get("base_dir"))
            if base_err:
                return None, base_err
            stem = _sanitize_snapshot_stem(raw_name)
            if stem.endswith(SNAPSHOT_FULL_SUFFIX):
                stem = stem[: -len(SNAPSHOT_FULL_SUFFIX)]
            snap_name = (
                stem if stem.endswith(SNAPSHOT_DIFF_SUFFIX) else stem + SNAPSHOT_DIFF_SUFFIX
            )
            dest_dirs[dk] = os.path.join(set_dir, SNAPSHOTS_DIRNAME, snap_name)
            diff_bases[dk] = base_dir
        else:
            return None, _("Unknown backup action: {action}").format(action=str(action))

    # Check for duplicate target paths across drives.
    seen_norm = {}
    for dk, d in dest_dirs.items():
        # realpath: two spellings (symlinks) of the same folder are the same target.
        nd = os.path.realpath(d)
        if nd in seen_norm:
            return (
                None,
                _("Two drives ({a} and {b}) cannot write to the same destination folder: {path}").format(
                    a=seen_norm[nd], b=dk, path=d
                ),
            )
        seen_norm[nd] = dk

    # lexists: a dangling symlink is a conflict too (os.mkdir would fail on it).
    conflicts = [d for d in dest_dirs.values() if os.path.lexists(d)]
    return {
        "dest_dirs_by_drive": dest_dirs,
        "diff_base_dirs_by_drive": diff_bases,
        "modes_by_drive": modes,
        "set_dirs_by_drive": set_dirs,
        "existing_conflicts": conflicts,
    }, None


def _point_norm_paths(point) -> list:
    paths = []
    for key in ("realpath", "path", "dir"):
        val = (point or {}).get(key)
        if val:
            norm = os.path.normpath(str(val))
            if norm not in paths:
                paths.append(norm)
    return paths


def group_timeline_by_full_base(points):
    """Group chronological points into Full-base clusters without Diff->Diff chaining.

    Returns [{"index": 1, "label": "F1", "full": full_pt, "diffs": [...]}, ...].
    Orphan diffs whose base Full is absent are collected in a trailing
    {"index": None, "label": "?", "full": None, "diffs": [...]}.
    """
    groups = []
    by_norm = {}
    pts = list(points or [])
    for pt in pts:
        if (pt or {}).get("kind") in ("full", "root_full"):
            idx = len(groups) + 1
            grp = {"index": idx, "label": "F" + str(idx), "full": pt, "diffs": []}
            groups.append(grp)
            for norm in _point_norm_paths(pt):
                by_norm[norm] = grp
    orphan_diffs = []
    for pt in pts:
        if (pt or {}).get("kind") in ("full", "root_full"):
            continue
        base_cand = (
            (pt or {}).get("base_resolved_realpath")
            or (pt or {}).get("base_realpath")
            or (pt or {}).get("base_dir")
            or ""
        )
        grp = by_norm.get(os.path.normpath(str(base_cand))) if base_cand else None
        if grp is not None:
            grp["diffs"].append(pt)
        else:
            orphan_diffs.append(pt)
    if orphan_diffs:
        groups.append({"index": None, "label": "?", "full": None, "diffs": orphan_diffs})
    return groups


def _check_safe_dir_path(path: str, label: str):
    if not path or "\x00" in str(path):
        return _("Invalid {label} path.").format(label=label)
    norm = os.path.normpath(str(path))
    if os.path.islink(norm):
        return _("{label} is a symbolic link and cannot be modified: {path}").format(
            label=label, path=path
        )
    if not os.path.isdir(norm):
        return _("{label} folder no longer exists: {path}").format(label=label, path=path)
    return ""


def _compute_promoted_set_dir(set_dir: str, promote_name: str):
    """Replace leading YYYY-MM-DD-HHMM prefix of `set_dir` with `promote_name`'s timestamp if safe."""
    set_norm = os.path.normpath(set_dir)
    set_name = os.path.basename(set_norm)
    m_set = _TS_PREFIX_RE.match(set_name)
    m_prom = _TS_PREFIX_RE.match(str(promote_name or ""))
    if not m_set or not m_prom:
        return None
    new_name = m_prom.group(0) + set_name[m_set.end() :]
    if not new_name or new_name == set_name:
        return None
    candidate = os.path.join(os.path.dirname(set_norm), new_name)
    if os.path.lexists(candidate):
        return None
    return candidate


def plan_delete_backup_point(set_dir: str, point_path: str, parent_dir: str = None) -> dict:
    """Re-inspect disk state and build a validated deletion plan for one backup point."""
    def _deny(msg: str) -> dict:
        return {
            "allowed": False,
            "error": msg,
            "mode": None,
            "set_dir": set_dir,
            "parent_dir": parent_dir,
            "target": None,
            "dependent_diffs": [],
            "promote_full": None,
            "rebased_diffs": [],
            "renamed_set_dir": None,
            "total_reclaim_bytes": 0,
        }

    err = _check_safe_dir_path(set_dir, _("backup folder"))
    if err:
        return _deny(err)
    err = _check_safe_dir_path(point_path, _("backup point"))
    if err:
        return _deny(err)

    set_norm = os.path.normpath(set_dir)
    set_real = os.path.realpath(set_norm)
    pt_real = os.path.realpath(os.path.normpath(point_path))

    if set_real == "/" or os.path.ismount(set_norm) or os.path.ismount(set_real):
        return _deny(_("Cannot delete a mount point or root directory: {path}").format(path=set_dir))

    if parent_dir:
        perr = _check_safe_dir_path(parent_dir, _("destination folder"))
        if perr:
            return _deny(perr)
        parent_real = os.path.realpath(os.path.normpath(parent_dir))
        if set_real == parent_real or os.path.dirname(set_real) != parent_real:
            return _deny(
                _("Backup folder {folder} is outside the selected destination {parent}.").format(
                    folder=set_dir, parent=parent_dir
                )
            )

    info = inspect_backup_set(set_norm)
    if info is None:
        return _deny(_("Folder is not a valid SeekZilla backup set: {path}").format(path=set_dir))

    target = next((p for p in info["timeline"] if p.get("realpath") == pt_real), None)
    if target is None:
        return _deny(
            _("Selected backup point {point} was not found in {folder}.").format(
                point=point_path, folder=set_dir
            )
        )

    if not target["is_root"]:
        snap_root = snapshots_root(set_norm)
        if snap_root is None or os.path.dirname(pt_real) != os.path.realpath(snap_root):
            return _deny(
                _("Snapshot {point} does not reside directly inside snapshots/ of {folder}.").format(
                    point=point_path, folder=set_dir
                )
            )

    if not os.access(set_norm, os.W_OK) or not os.access(
        os.path.dirname(os.path.realpath(target["path"])), os.W_OK
    ):
        return _deny(_("Destination is read-only; cannot delete {path}.").format(path=target["path"]))

    dependent_diffs = []
    promote_full = None
    rebased_diffs = []
    renamed_set_dir = None

    if target["kind"] == "diff":
        mode = "delete_diff"
    elif not target["is_root"]:
        mode = "delete_snapshot_full"
        dependent_diffs = [
            p
            for p in info["timeline"]
            if p["kind"] == "diff" and p.get("base_resolved_realpath") == target["realpath"]
        ]
    else:
        surviving = [
            p
            for p in info["timeline"]
            if p["kind"] == "full"
            and not p["is_root"]
            and p.get("complete")
            and p.get("has_ptcl_images")
            and not truncated_image_problem(p["path"])
        ]
        surviving.sort(key=timeline_sort_key)
        if surviving:
            mode = "delete_root_promote"
            promote_full = surviving[0]
            dependent_diffs = [
                p
                for p in info["timeline"]
                if p["kind"] == "diff" and p.get("base_resolved_realpath") == target["realpath"]
            ]
            rebased_diffs = [
                p
                for p in info["timeline"]
                if p["kind"] == "diff" and p.get("base_resolved_realpath") == promote_full["realpath"]
            ]
            if not os.access(promote_full["path"], os.W_OK):
                return _deny(
                    _("Cannot promote read-only snapshot {path}.").format(path=promote_full["path"])
                )
            for rdiff in rebased_diffs:
                if not os.access(rdiff["path"], os.W_OK):
                    return _deny(
                        _("Cannot update read-only differential manifest in {path}.").format(
                            path=rdiff["path"]
                        )
                    )
            renamed_set_dir = _compute_promoted_set_dir(set_norm, promote_full["name"])
        else:
            mode = "delete_entire_set"
            if not os.access(os.path.dirname(set_real), os.W_OK):
                return _deny(
                    _("Parent folder is read-only; cannot remove {path}.").format(path=set_norm)
                )
            dependent_diffs = [p for p in info["timeline"] if not p["is_root"]]

    for dep in dependent_diffs:
        if os.path.islink(os.path.normpath(dep["path"])):
            return _deny(_("Refusing to delete symbolic link: {path}").format(path=dep["path"]))
        if not os.access(dep["path"], os.W_OK):
            return _deny(_("Destination is read-only; cannot delete {path}.").format(path=dep["path"]))

    reclaim = int(target.get("size_bytes") or 0) + sum(
        int(d.get("size_bytes") or 0) for d in dependent_diffs
    )
    return {
        "allowed": True,
        "error": "",
        "mode": mode,
        "set_dir": set_norm,
        "parent_dir": os.path.normpath(parent_dir) if parent_dir else None,
        "target": target,
        "dependent_diffs": dependent_diffs,
        "promote_full": promote_full,
        "rebased_diffs": rebased_diffs,
        "renamed_set_dir": renamed_set_dir,
        "total_reclaim_bytes": reclaim,
    }


def _cleanup_empty_snapshots_dir(set_dir: str) -> None:
    snap_root = snapshots_root(set_dir)
    if snap_root is not None:
        try:
            if not os.listdir(snap_root):
                os.rmdir(snap_root)
        except OSError:
            pass


def execute_delete_backup_point(plan: dict) -> dict:
    """Execute a validated deletion plan created by `plan_delete_backup_point`."""
    if not isinstance(plan, dict) or not plan.get("allowed"):
        raise ValueError((plan or {}).get("error") or _("Deletion is not allowed."))

    mode = plan["mode"]
    set_dir = os.path.normpath(plan["set_dir"])
    parent_dir = plan.get("parent_dir")
    target = plan["target"]
    dependent_diffs = list(plan.get("dependent_diffs") or [])

    if os.path.islink(set_dir) or not os.path.isdir(set_dir):
        raise ValueError(_("Invalid backup folder: {path}").format(path=set_dir))
    if parent_dir:
        parent_real = os.path.realpath(parent_dir)
        set_real = os.path.realpath(set_dir)
        if set_real == parent_real or os.path.dirname(set_real) != parent_real:
            raise ValueError(_("Backup folder escaped destination directory."))

    def _safe_rmtree(dpath: str) -> None:
        norm = os.path.normpath(dpath)
        if os.path.islink(norm):
            raise ValueError(_("Refusing to delete symbolic link: {path}").format(path=norm))
        if os.path.isdir(norm):
            shutil.rmtree(norm)

    if mode == "delete_diff":
        _safe_rmtree(target["path"])
        _cleanup_empty_snapshots_dir(set_dir)
        return {
            "ok": True,
            "mode": mode,
            "final_set_dir": set_dir,
            "reclaimed_bytes": int(plan.get("total_reclaim_bytes") or 0),
        }

    if mode == "delete_snapshot_full":
        for dep in dependent_diffs:
            _safe_rmtree(dep["path"])
        _safe_rmtree(target["path"])
        _cleanup_empty_snapshots_dir(set_dir)
        return {
            "ok": True,
            "mode": mode,
            "final_set_dir": set_dir,
            "reclaimed_bytes": int(plan.get("total_reclaim_bytes") or 0),
        }

    if mode == "delete_entire_set":
        _safe_rmtree(set_dir)
        return {
            "ok": True,
            "mode": mode,
            "final_set_dir": None,
            "reclaimed_bytes": int(plan.get("total_reclaim_bytes") or 0),
        }

    if mode == "delete_root_promote":
        promote_full = plan["promote_full"]
        promote_path = os.path.normpath(promote_full["path"])
        rebased_diffs = list(plan.get("rebased_diffs") or [])
        renamed_set_dir = plan.get("renamed_set_dir")
        if os.path.islink(promote_path) or not os.path.isdir(promote_path):
            raise ValueError(_("Promotion source folder is invalid: {path}").format(path=promote_path))

        # 1. Remove diffs dependent on the deleted root Full first.
        for dep in dependent_diffs:
            _safe_rmtree(dep["path"])

        # 2. Stage old root files into an isolated hidden trash dir inside `set_dir`.
        trash_name = f".rz-delete-trash-{os.getpid()}"
        trash_dir = os.path.join(set_dir, trash_name)
        idx = 0
        while os.path.lexists(trash_dir):
            idx += 1
            trash_name = f".rz-delete-trash-{os.getpid()}-{idx}"
            trash_dir = os.path.join(set_dir, trash_name)
        os.makedirs(trash_dir, exist_ok=False)

        staged_entries = []
        moved_from_promote = []
        try:
            for name in sorted(os.listdir(set_dir)):
                if name in (SNAPSHOTS_DIRNAME, trash_name):
                    continue
                os.rename(os.path.join(set_dir, name), os.path.join(trash_dir, name))
                staged_entries.append(name)

            # 3. Promote next oldest complete Full's files into `set_dir`.
            for name in sorted(os.listdir(promote_path)):
                if name == SNAPSHOTS_DIRNAME:
                    continue
                dst = os.path.join(set_dir, name)
                if os.path.lexists(dst):
                    raise FileExistsError(_("Collision while promoting {name}").format(name=name))
                os.rename(os.path.join(promote_path, name), dst)
                moved_from_promote.append(name)
        except Exception:
            for name in moved_from_promote:
                src_p = os.path.join(set_dir, name)
                dst_p = os.path.join(promote_path, name)
                if os.path.lexists(src_p) and not os.path.lexists(dst_p):
                    try:
                        os.rename(src_p, dst_p)
                    except OSError:
                        pass
            for name in staged_entries:
                src_t = os.path.join(trash_dir, name)
                dst_r = os.path.join(set_dir, name)
                if os.path.lexists(src_t) and not os.path.lexists(dst_r):
                    try:
                        os.rename(src_t, dst_r)
                    except OSError:
                        pass
            try:
                if os.path.isdir(trash_dir) and not os.listdir(trash_dir):
                    os.rmdir(trash_dir)
            except OSError:
                pass
            raise

        final_set_dir = (
            renamed_set_dir
            if (renamed_set_dir and not os.path.lexists(renamed_set_dir))
            else set_dir
        )
        final_set_name = os.path.basename(os.path.normpath(final_set_dir))

        # 4. Rebase manifests of diffs belonging to `promote_full` BEFORE deleting trash.
        for d in rebased_diffs:
            manifest = _df.load_diff_manifest(d["path"])
            if isinstance(manifest, dict):
                manifest.setdefault("base_image", {})
                manifest["base_image"]["relative_path"] = "../.."
                manifest["base_image"]["suggested_dir_name"] = final_set_name
                _df.write_diff_manifest(d["path"], manifest)

        # 5. Clean empty promoted snapshot folder, empty snapshots/, trash, and rename root.
        try:
            if not os.listdir(promote_path):
                os.rmdir(promote_path)
        except OSError:
            pass
        _cleanup_empty_snapshots_dir(set_dir)
        _safe_rmtree(trash_dir)
        if final_set_dir != set_dir and not os.path.lexists(final_set_dir):
            os.rename(set_dir, final_set_dir)

        return {
            "ok": True,
            "mode": mode,
            "final_set_dir": final_set_dir,
            "reclaimed_bytes": int(plan.get("total_reclaim_bytes") or 0),
        }

    raise ValueError(_("Unknown deletion mode: {mode}").format(mode=str(mode)))
