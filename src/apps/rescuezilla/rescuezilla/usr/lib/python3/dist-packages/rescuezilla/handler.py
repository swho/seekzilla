# ----------------------------------------------------------------------
#   Copyright (C) 2012 RedoBackup.org
#   Copyright (C) 2003-2025 Steven Shiau <steven _at_ clonezilla org>
#   Copyright (C) 2019-2025 Rescuezilla.com <rescuezilla@gmail.com>
#   Modified 2026-11-27 (Community Fork): Added multi-disk backup checkbox
#   selection, per-drive destination folder naming, and batch backup execution
#   wiring (GPL-3.0-or-later).
#   Modified 2026-11-28 (Community Fork): zstd (level 3) is now the default
#   GUI compression format (GPL-3.0-or-later).
#   Modified 2026-11-28 (Community Fork): SeekZilla differential backup
#   selection (base image discovery, Browse..., confirmation text) and
#   "-img-seekzilla" / "-diff-seekzilla" default folder names
#   (GPL-3.0-or-later).
#   Modified 2026-11-28 (Community Fork): SeekZilla v2.2 moves the Backup
#   Mode & Differential Base selection to Step 4, adds the per-partition
#   Diff/Full preview, Needs-.rzbhash base discovery (incl. blkdev.list
#   drift matching) and the in-app background "Build Base Index (.rzbhash)"
#   builder (GPL-3.0-or-later).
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
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime

import backup_set
import block_hash
import free_space
from backup_manager import MAX_DRIVES_AT_ONCE, BackupManager
from gtk_ui_manager import GtkUiManager
from clone_manager import CloneManager
from image_explorer_manager import ImageExplorerManager
from mount_local_path import MountLocalPath
from mount_network_path import MountNetworkPath
from parser.fogproject_image import FogProjectImage
from parser.metadata_only_image import MetadataOnlyImage
from parser.qemu_image import QemuImage
from restore_manager import RestoreManager
import ui_visuals
from verify_manager import VerifyManager

from partitions_to_restore import PartitionsToRestore
from drive_query import DriveQuery
from image_folder_query import ImageFolderQuery
from parser.sfdisk import Sfdisk
from utility import (
    ErrorMessageModalPopup,
    BrowseSelectionPopup,
    PleaseWaitModalPopup,
    Utility,
    AreYouSureModalPopup,
    _,
    join_sentences,
)
from wizard_state import (
    Mode,
    Page,
    MOUNT_DIR,
    IMAGE_EXPLORER_DIR,
    NETWORK_UI_WIDGET_MODES,
    RESCUEZILLA_MOUNT_TMP_DIR,
)

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, GObject, GLib, Pango  # noqa: E402

# SeekZilla default backup folder suffixes (full / differential)
SEEKZILLA_FULL_FOLDER_SUFFIX = "-img-seekzilla"
SEEKZILLA_DIFF_FOLDER_SUFFIX = "-diff-seekzilla"


def discover_compatible_base_images(
    parent_dir, drive_keys, drive_state, include_needs_bhash=False
):
    """Find full SeekZilla images in `parent_dir` usable as a differential base.

    Pure logic (stdlib only, no GTK): scans the immediate subdirectories of
    `parent_dir` for full backups that contain at least one
    `Info-bhash-*.rzbhash` and are NOT differential backups themselves (no
    `Info-rzdiff-manifest.json`).

    - One selected drive: every folder whose `disk` file lists the drive, whose
      name ends with `-<drive>`, or whose `.rzbhash` partitions belong to the
      drive is a candidate.
    - Several selected drives: sibling folders of a multi-drive backup
      (`<name>-<drive>`, e.g. `2026-11-27-1606-img-rescuezilla-nvme0n1` and
      `...-nvme1n1`) are grouped by their common name, or by their timestamp
      prefix / `disk` file when the names were changed.

    Returns a list of dicts (complete matches first, then newest first) with
    keys: label, name, base_dir, base_dirs_by_drive, missing_drives,
    matched_partitions, is_multi_drive, mtime.

    `include_needs_bhash=True` (SeekZilla v2.2 Step 4 UI) additionally:
    - offers full Rescuezilla / Clonezilla backups whose Partclone images
      (`<part>.<fs>-ptcl-img.<zst|gz|uncomp>.aa`) have no `.rzbhash` yet (a
      present but structurally invalid `.rzbhash` counts as missing);
    - matches a drive whose device name changed since the base was taken
      (e.g. nvme0n1 <-> nvme1n1 swap) through `blkdev.list` MODEL + SIZE vs
      `drive_state[dk]["model"]` / `["capacity"]`, only when exactly one
      drive of `drive_state` matches (`device_name_drifted` is set);
    - adds ready, has_any_bhash, needs_bhash, fully_indexed,
      missing_bhash_by_drive ({dk: [(base_dir, [PtclImageSet, ...])]}),
      missing_bhash_count, missing_bhash_bytes, device_name_drifted,
      drifted_drives ({dk: base drive name}), base_parts_by_drive;
    - labels candidates `<name>  [Ready]` / `<name>  [Needs .rzbhash index]`
      (multi-drive: `<name>  (<found>/<total> drives · Ready)`) and sorts
      Ready candidates first.
    With the default `include_needs_bhash=False` the behaviour is unchanged.
    """
    import collections as _collections
    import os as _os
    import re as _re

    manifest_name = "Info-rzdiff-manifest.json"
    bhash_prefix = "Info-bhash-"
    bhash_suffix = ".rzbhash"
    ts_re = _re.compile(r"^(\d{4}-\d{2}-\d{2}-\d{4})")
    needs_mode = bool(include_needs_bhash)
    _bh = None
    if needs_mode:
        try:
            import block_hash as _bh
        except ImportError:
            from rescuezilla import block_hash as _bh  # type: ignore[no-redef]

    def _norm_model(text):
        return " ".join(str(text or "").replace("\\x20", " ").split()).lower()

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

    def _strip_parted_model(norm_text):
        """Strip `parted` transport prefix/suffix (e.g. `ATA ... (scsi)`, `... (nvme)`)."""
        s = _norm_model(norm_text)
        s = _re.sub(
            r"\s*\((?:scsi|nvme|virtblk|sd/mmc|loop|dm|md|xen|ide|file|virtio)\)$",
            "",
            s,
        ).strip()
        if s in _GENERIC_MODELS:
            return ""
        s = _re.sub(r"^(?:ata|nvme|scsi|usb|virtio)\s+", "", s).strip()
        return "" if s in _GENERIC_MODELS else s

    def _parse_lsblk_size(tok):
        m = _re.match(r"^([0-9]+(?:[.,][0-9]+)?)([BKMGTPEZ]?)(?:i?B)?$", str(tok).strip())
        if not m:
            return None
        num_str = m.group(1)
        has_decimal = ("." in num_str) or ("," in num_str)
        unit = 1024 ** "BKMGTPEZ".index(m.group(2) or "B")
        return float(num_str.replace(",", ".")) * unit, unit, has_decimal

    def _size_tolerance(info):
        # Integer lsblk sizes (e.g. "8G", "120G", "1T") can round by up to 0.5*unit;
        # single-decimal sizes (e.g. "931.5G", "1.8T") round by up to 0.05*unit.
        factor = 0.06 if info.get("has_decimal") else 0.51
        return factor * info["unit"] + 1

    def _read_blkdev_list(path):
        """First `disk` row of Clonezilla/Rescuezilla `blkdev.list` (lsblk table)."""
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                lines = fh.read().splitlines()
        except OSError:
            return None
        if not lines:
            return None
        hdr = lines[0]
        model_off = hdr.find("MODEL")
        model_end = None
        if model_off >= 0:
            after_model = hdr[model_off + len("MODEL") :]
            m_next = _re.search(r"\s+([A-Z0-9_:-]+)", after_model)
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
            return {
                "kname": toks[0],
                "size": parsed[0] if parsed else None,
                "unit": parsed[1] if parsed else None,
                "has_decimal": parsed[2] if parsed else False,
                "model": _norm_model(model),
            }
        return None

    def _read_parted_model(folder_path, entries, disks):
        """Read `Model: ...` from `<disk>-pt.parted` (matches CombinedDriveState's parted model)."""
        candidates = []
        for d in disks:
            fname = d + "-pt.parted"
            if fname in entries:
                candidates.append(fname)
        for e in sorted(entries):
            if e.endswith("-pt.parted") and e not in candidates:
                candidates.append(e)
        for fname in candidates:
            try:
                with open(_os.path.join(folder_path, fname), "r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if line.startswith("Model:"):
                            return _norm_model(line.split(":", 1)[1])
            except OSError:
                continue
        return ""

    def _read_blkid_uuids(folder_path, entries, disks, known_parts):
        """Filesystem UUIDs from `blkid.list` filtered strictly to THIS backup's drive."""
        if "blkid.list" not in entries:
            return set()
        uuids = set()
        disk_set = set(disks or ())
        part_set = set(known_parts or ())
        line_re = _re.compile(r"^(/dev/\S+?):\s*(.*)$")
        uuid_re = _re.compile(r'(?:^|\s)UUID="([^"]+)"')
        try:
            with open(_os.path.join(folder_path, "blkid.list"), "r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    m = line_re.match(raw.strip())
                    if not m:
                        continue
                    pshort = _short_partition(m.group(1))
                    belongs = pshort in part_set
                    if not belongs and disk_set:
                        for d in disk_set:
                            if pshort == d or (
                                pshort.startswith(d)
                                and len(pshort) > len(d)
                                and pshort[len(d)] in "0123456789p"
                            ):
                                belongs = True
                                break
                    if not belongs:
                        continue
                    um = uuid_re.search(m.group(2))
                    if um and um.group(1).strip():
                        uuids.add(um.group(1).strip().lower())
        except OSError:
            return set()
        return uuids

    def _live_drive_uuids(dinfo):
        out = set()
        if not isinstance(dinfo, dict):
            return out
        for pinfo in (dinfo.get("partitions") or {}).values():
            if isinstance(pinfo, dict):
                u = str(pinfo.get("uuid") or "").strip().lower()
                if u:
                    out.add(u)
        return out

    def _drive_capacity(info):
        try:
            return float(int(str(info.get("capacity")).strip()))
        except (TypeError, ValueError, AttributeError):
            return None

    def _short_drive(dk):
        short = _re.sub(r"^/dev/", "", str(dk).strip())
        short = _re.sub(r"[^A-Za-z0-9._-]+", "_", short).strip("._-")
        return short or "disk"

    def _short_partition(pk):
        return _re.sub("/", "-", _re.sub(r"^/dev/", "", str(pk).strip()))

    if isinstance(drive_keys, str):
        keys = [drive_keys]
    else:
        keys = list(drive_keys or [])
    if not parent_dir or not keys or not _os.path.isdir(parent_dir):
        return []

    shorts = _collections.OrderedDict((dk, _short_drive(dk)) for dk in keys)
    part_shorts = {}
    for dk in keys:
        parts = {}
        if isinstance(drive_state, dict) and isinstance(drive_state.get(dk), dict):
            parts = drive_state[dk].get("partitions") or {}
        part_shorts[dk] = {_short_partition(pk) for pk in parts}

    try:
        names = sorted(_os.listdir(parent_dir))
    except OSError:
        return []
    folders = []
    for name in names:
        path = _os.path.join(parent_dir, name)
        if not _os.path.isdir(path):
            continue
        try:
            entries = set(_os.listdir(path))
        except OSError:
            continue
        if manifest_name in entries or any(
            e.endswith("-rzdiff.meta") or "-rzdiff-img." in e for e in entries
        ):
            continue  # differential (or partial differential) backups are never used as a base
        bhash_parts = sorted(
            e[len(bhash_prefix) : -len(bhash_suffix)]
            for e in entries
            if e.startswith(bhash_prefix)
            and e.endswith(bhash_suffix)
            and len(e) > len(bhash_prefix) + len(bhash_suffix)
        )
        status = None
        if needs_mode:
            try:
                status = _bh.inspect_base_dir_bhash_status(path)
            except Exception:
                status = None
            if not bhash_parts and not (status and status["ptcl_parts"]):
                continue
        elif not bhash_parts:
            continue
        disks = []
        if "disk" in entries:
            try:
                with open(_os.path.join(path, "disk"), "r", encoding="utf-8", errors="replace") as fh:
                    disks = [_short_drive(d) for d in fh.read().split()]
            except OSError:
                disks = []
        try:
            mtime = _os.path.getmtime(path)
        except OSError:
            mtime = 0.0
        folder = {"name": name, "path": path, "bhash_parts": bhash_parts, "disks": disks, "mtime": mtime}
        if needs_mode:
            ptcl_parts = list(status["ptcl_parts"]) if status else []
            folder["ptcl_parts"] = ptcl_parts
            folder["missing_images"] = list(status["missing_images"]) if status else []
            folder["missing_bytes"] = int(status["total_missing_compressed_bytes"]) if status else 0
            folder["has_any_bhash"] = (
                bool(status["bhash_parts"]) if ptcl_parts else bool(bhash_parts)
            )
            folder["blkdev"] = (
                _read_blkdev_list(_os.path.join(path, "blkdev.list"))
                if "blkdev.list" in entries
                else None
            )
            folder["parted_model"] = _read_parted_model(path, entries, disks)
            folder["uuids"] = _read_blkid_uuids(
                path, entries, disks, set(bhash_parts) | set(ptcl_parts)
            )
        folders.append(folder)

    all_drives = drive_state if isinstance(drive_state, dict) else {}

    def _uuid_status(folder, dk):
        """True if partition UUIDs overlap, False if both sides have UUIDs with 0 overlap, else None."""
        bu = folder.get("uuids") if needs_mode else None
        if not bu:
            return None
        lu = _live_drive_uuids(all_drives.get(dk))
        if not lu:
            return None
        return bool(lu & bu)

    def _models_match(drive_model, folder):
        """Compare CombinedDriveState model (from parted or lsblk) against backup hardware metadata.

        Returns True (compatible), False (genuinely different non-generic model),
        or None (inconclusive — missing or generic placeholder like 'NVMe Device (nvme)').
        """
        dm = _norm_model(drive_model)
        if not dm:
            return None
        pm = folder.get("parted_model") or ""
        lm = (folder.get("blkdev") or {}).get("model") or ""
        if pm and dm == pm:
            return True
        if lm and dm == lm:
            return True
        dm_core = _strip_parted_model(dm)
        if not dm_core:
            return None
        refs = [r for r in (_strip_parted_model(lm), _strip_parted_model(pm)) if r]
        if not refs:
            return None
        for ref in refs:
            if dm_core == ref:
                return True
            # parted truncates SCSI/ATA inquiry strings (e.g. "vmware virtual s"
            # vs lsblk's "vmware virtual sata hard drive"): accept >=8-char prefix match.
            shorter, longer = (dm_core, ref) if len(dm_core) <= len(ref) else (ref, dm_core)
            if len(shorter) >= 8 and longer.startswith(shorter):
                return True
        return False

    def _blkdev_contradicts(folder, dk):
        """True when UUID or hardware metadata definitely describes a different physical disk."""
        if needs_mode and _uuid_status(folder, dk) is False:
            return True
        info = folder.get("blkdev") if needs_mode else None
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
        return _models_match(dinfo.get("model"), folder) is False

    def _suffix_match(folder, dk):
        if not folder["name"].endswith("-" + shorts[dk]):
            return False
        return not _blkdev_contradicts(folder, dk)

    def _known_parts(folder):
        if needs_mode:
            return set(folder["bhash_parts"]) | set(folder["ptcl_parts"])
        return set(folder["bhash_parts"])

    def _content_match(folder, dk):
        if _blkdev_contradicts(folder, dk):
            return False
        if shorts[dk] in folder["disks"]:
            return True
        if not folder["disks"]:
            return bool(part_shorts[dk] & _known_parts(folder))
        return False

    def _matched_partitions(folder, dk):
        return sorted(part_shorts[dk] & set(folder["bhash_parts"]))

    # Hardware drift fallback (needs mode only): blkdev.list / parted MODEL + SIZE.
    def _blkdev_match(folder):
        """The single selected drive matching the folder's blkdev.list/parted metadata, else None."""
        info = folder.get("blkdev") if needs_mode else None
        if not info or info["size"] is None:
            return None
        if not info["model"] and not folder.get("parted_model"):
            return None
        tolerance = _size_tolerance(info)
        hits = []
        for dk, dinfo in all_drives.items():
            if not isinstance(dinfo, dict):
                continue
            cap = _drive_capacity(dinfo)
            if cap is None or abs(cap - info["size"]) > tolerance:
                continue
            if _models_match(dinfo.get("model"), folder) is True:
                hits.append(dk)
        if len(hits) != 1 or hits[0] not in shorts:
            return None
        return hits[0]

    def _base_drive_name(folder):
        info = folder.get("blkdev")
        if info and info.get("kname"):
            return info["kname"]
        if len(folder["disks"]) == 1:
            return folder["disks"][0]
        return None

    def _is_drifted(folder, dk):
        if _suffix_match(folder, dk) or (
            not _blkdev_contradicts(folder, dk) and shorts[dk] in folder["disks"]
        ):
            return False
        base_name = _base_drive_name(folder)
        return base_name is not None and base_name != shorts[dk]

    def _decorate(candidate, folder_by_drive):
        """needs-mode readiness fields + label for one candidate."""
        missing_by_drive = _collections.OrderedDict()
        count = 0
        nbytes = 0
        any_bhash = False
        drifted = _collections.OrderedDict()
        base_parts = {}
        for dk, folder in folder_by_drive.items():
            is_drifted = _is_drifted(folder, dk)
            if is_drifted:
                drifted[dk] = _base_drive_name(folder)
            else:
                any_bhash = any_bhash or folder["has_any_bhash"]
                if folder["missing_images"]:
                    missing_by_drive[dk] = [(folder["path"], list(folder["missing_images"]))]
                    count += len(folder["missing_images"])
                    nbytes += folder["missing_bytes"]
            base_parts[dk] = sorted(_known_parts(folder))
        all_drifted = bool(drifted) and len(drifted) == len(folder_by_drive)
        needs = bool(missing_by_drive)
        candidate.update(
            {
                "has_any_bhash": any_bhash,
                "needs_bhash": needs,
                "fully_indexed": (not needs) and (not all_drifted),
                "ready": any_bhash and not needs and not all_drifted,
                "missing_bhash_by_drive": dict(missing_by_drive),
                "missing_bhash_count": count,
                "missing_bhash_bytes": nbytes,
                "device_name_drifted": bool(drifted),
                "all_drifted": all_drifted,
                "drifted_drives": dict(drifted),
                "base_parts_by_drive": base_parts,
            }
        )
        if all_drifted:
            if candidate["is_multi_drive"]:
                candidate["label"] = _("{name}  ({found}/{total} drives · Device name changed)").format(
                    name=candidate["name"],
                    found=len(candidate["base_dirs_by_drive"]),
                    total=len(keys),
                )
            else:
                dk_only, old_name = next(iter(drifted.items()))
                candidate["label"] = _("{name}  [Device name changed: {old} -> {new}]").format(
                    name=candidate["name"],
                    old=old_name or "?",
                    new=shorts[dk_only],
                )
        elif candidate["is_multi_drive"]:
            label = (
                _("{name}  ({found}/{total} drives · Ready)")
                if candidate["ready"]
                else _("{name}  ({found}/{total} drives · Index not built)")
            )
            candidate["label"] = label.format(
                name=candidate["name"],
                found=len(candidate["base_dirs_by_drive"]),
                total=len(keys),
            )
        else:
            label = _("{name}  [Ready]") if candidate["ready"] else _("{name}  [Index not built]")
            candidate["label"] = label.format(name=candidate["name"])
        return candidate

    def _needs_sort_key(c):
        return (bool(c.get("all_drifted")), not c["ready"], len(c["missing_drives"]), -c["mtime"], c["name"])

    results = []
    if len(keys) == 1:
        dk = keys[0]
        for folder in folders:
            if not (_suffix_match(folder, dk) or _content_match(folder, dk)):
                if not (needs_mode and _blkdev_match(folder) == dk):
                    continue
            candidate = {
                "label": folder["name"],
                "name": folder["name"],
                "base_dir": folder["path"],
                "base_dirs_by_drive": {dk: folder["path"]},
                "missing_drives": [],
                "matched_partitions": {dk: _matched_partitions(folder, dk)},
                "is_multi_drive": False,
                "mtime": folder["mtime"],
            }
            if needs_mode:
                _decorate(candidate, {dk: folder})
            results.append(candidate)
        if needs_mode:
            results.sort(key=_needs_sort_key)
        else:
            results.sort(key=lambda c: (-c["mtime"], c["name"]))
        return results

    # Multi-drive: group sibling folders.
    groups = _collections.OrderedDict()
    used = set()
    for folder in folders:  # pass 1: "<name>-<drive>" siblings
        for dk in keys:
            if _suffix_match(folder, dk):
                gkey = folder["name"][: -(len(shorts[dk]) + 1)]
                group = groups.setdefault(gkey, _collections.OrderedDict())
                if dk not in group:
                    group[dk] = folder
                    used.add(folder["path"])
                break
    def _place(folder, dk):
        """Group a renamed / drifted folder by its timestamp prefix (True if placed)."""
        m = ts_re.match(folder["name"])
        ts = m.group(1) if m else None
        target = None
        if ts is not None:
            for gkey, group in groups.items():
                if gkey.startswith(ts) and dk not in group:
                    target = gkey
                    break
        if target is None:
            target = ts if ts is not None else folder["name"]
        group = groups.setdefault(target, _collections.OrderedDict())
        if dk not in group:
            group[dk] = folder
            used.add(folder["path"])
            return True
        return False

    for folder in folders:  # pass 2: renamed siblings matched by disk file / partitions
        if folder["path"] in used:
            continue
        for dk in keys:
            if not _content_match(folder, dk):
                continue
            if _place(folder, dk):
                break

    if needs_mode:  # pass 3: device names drifted, matched by blkdev.list model + size
        for folder in folders:
            if folder["path"] in used:
                continue
            dk = _blkdev_match(folder)
            if dk is not None:
                _place(folder, dk)

    total = len(keys)
    for gkey, group in groups.items():
        by_drive = _collections.OrderedDict(
            (dk, group[dk]["path"]) for dk in keys if dk in group
        )
        if not by_drive:
            continue
        missing = [dk for dk in keys if dk not in group]
        candidate = {
            "label": _("{name} ({found}/{total} drives)").format(
                name=gkey, found=len(by_drive), total=total
            ),
            "name": gkey,
            "base_dir": next(iter(by_drive.values())),
            "base_dirs_by_drive": dict(by_drive),
            "missing_drives": missing,
            "matched_partitions": {
                dk: _matched_partitions(group[dk], dk) for dk in by_drive
            },
            "is_multi_drive": True,
            "mtime": max(group[dk]["mtime"] for dk in by_drive),
        }
        if needs_mode:
            _decorate(candidate, _collections.OrderedDict((dk, group[dk]) for dk in by_drive))
        results.append(candidate)
    if needs_mode:
        results.sort(key=_needs_sort_key)
    else:
        results.sort(key=lambda c: (len(c["missing_drives"]), -c["mtime"], c["name"]))
    return results


def build_differential_partition_preview(drive_keys, partitions_to_backup_by_drive, candidate):
    """Per-drive / per-partition Diff vs Full preview for the Step 4 UI (pure logic).

    For every selected drive `dk` and partition `pk`
    (`partitions_to_backup_by_drive[dk][pk]` is the drive_state partition dict,
    whose "filesystem" is used) decide:
      - "full": no base for the drive / partclone.dd (or other non-Partclone)
        partition / partition not in the base;
      - "diff": the base has `Info-bhash-<short_part>.rzbhash`;
      - "pending_bhash": the base has the Partclone image but no (valid)
        `.rzbhash` yet (Build Base Index makes it "diff"; otherwise it is saved
        as full).
    Every partition entry also carries a stable `outcome` key (see
    partition_outcome_text(); "changes" or one of the "full_*" reasons) and
    `reason`, its translated plain wording.
    `omitted_base_parts` lists partitions present in the base that are not
    selected in Step 2.

    Returns {"drives": [...], "diff_count", "full_count", "pending_bhash_count",
    "omitted_base_parts": {dk: [...]}, "summary_text"} (summary_text: the
    plain per-partition plan shown on Step 7).
    """
    import os as _os
    import re as _re

    ptcl_re = _re.compile(
        r"^(?P<part>[^/\\]+?)\.(?P<fs>[^./\\]+)-ptcl-img\.(?P<comp>[A-Za-z0-9]+)\.aa$"
    )
    indexable_comps = ("zst", "gz", "uncomp")
    raw_fs = ("dd", "raw", "unknown", "", "none")
    bhash_prefix = "Info-bhash-"
    bhash_suffix = ".rzbhash"

    def _short_drive(dk):
        short = _re.sub(r"^/dev/", "", str(dk).strip())
        short = _re.sub(r"[^A-Za-z0-9._-]+", "_", short).strip("._-")
        return short or "disk"

    def _short_partition(pk):
        return _re.sub("/", "-", _re.sub(r"^/dev/", "", str(pk).strip()))

    def _fs_family(name):
        f = str(name or "").strip().lower()
        if f in ("fat12", "fat16", "fat32", "vfat", "fat"):
            return "fat"
        if f in ("ext2", "ext3", "ext4", "extfs"):
            return "ext"
        if f in ("hfs+", "hfsplus", "hfsp"):
            return "hfsp"
        return f

    parts_by_drive = partitions_to_backup_by_drive or {}
    if isinstance(drive_keys, str):
        keys = [drive_keys]
    else:
        keys = list(drive_keys or [])
    for dk in parts_by_drive:
        if dk not in keys:
            keys.append(dk)
    cand = candidate if isinstance(candidate, dict) else {}
    base_dirs = dict(cand.get("base_dirs_by_drive") or {})
    drifted = dict(cand.get("drifted_drives") or {})

    pending_by_drive = {}
    for dk, items in (cand.get("missing_bhash_by_drive") or {}).items():
        shorts = set()
        for item in items or []:
            try:
                _base_dir, images = item
            except (TypeError, ValueError):
                continue
            for img in images or []:
                sp = getattr(img, "short_part", None)
                if sp is None and isinstance(img, dict):
                    sp = img.get("short_part")
                if sp:
                    shorts.add(sp)
        pending_by_drive[dk] = shorts

    scanned = {}

    def _scan(base_dir):
        if base_dir not in scanned:
            bhash, images = set(), {}
            try:
                entries = sorted(_os.listdir(base_dir))
            except OSError:
                entries = []
            for e in entries:
                if (
                    e.startswith(bhash_prefix)
                    and e.endswith(bhash_suffix)
                    and len(e) > len(bhash_prefix) + len(bhash_suffix)
                ):
                    bhash.add(e[len(bhash_prefix) : -len(bhash_suffix)])
                m = ptcl_re.match(e)
                if m:
                    images.setdefault(m.group("part"), (m.group("fs"), m.group("comp")))
            scanned[base_dir] = (bhash, images)
        return scanned[base_dir]

    drives = []
    counts = {"diff": 0, "full": 0, "pending_bhash": 0}
    omitted_by_drive = {}
    lines = []
    for dk in keys:
        parts = parts_by_drive.get(dk) or {}
        base_dir = base_dirs.get(dk)
        bhash, images = _scan(base_dir) if base_dir else (set(), {})
        pending = pending_by_drive.get(dk, set())
        # v2.4.1: base taken under another drive name -> {now: in base}
        # (same rule as BackupManager; None = same name).
        rename = (
            backup_set.map_renamed_partitions(base_dir, dk, parts)
            if (base_dir and dk not in drifted)
            else None
        )
        entries = []
        # Base partitions that correspond to a selected partition (same name,
        # or the same partition number on a renamed drive).
        counterpart_shorts = set()
        for pk, pinfo in parts.items():
            short = _short_partition(pk)
            bshort = backup_set.base_partition_name(rename, short)
            counterpart_shorts.add(
                short if rename is None else (rename.get("by_number") or {}).get(short)
            )
            info = pinfo if isinstance(pinfo, dict) else {}
            fs = str(info.get("filesystem") or "").strip().lower()
            is_extended = "extended" in str(info.get("type") or "")
            if not base_dir:
                mode, outcome = "full", "full_no_base"
            elif dk in drifted:
                mode, outcome = "full", "full_drive_renamed"
            elif bshort is None:
                mode, outcome = "full", "full_not_paired"
            elif fs in raw_fs:
                mode, outcome = "full", "full_not_indexable"  # partclone.dd
            elif fs == "swap" or is_extended:
                mode, outcome = "full", "full_not_indexable"  # not a Partclone filesystem
            elif (
                bshort in images
                and fs
                and images[bshort][0] != "dd"
                and _fs_family(fs) != _fs_family(images[bshort][0])
            ):
                mode, outcome = "full", "full_fs_changed"
            elif bshort in pending and bshort in images:
                mode, outcome = "pending_bhash", "full_no_index"
            elif bshort in bhash:
                mode, outcome = "diff", "changes"
            elif bshort in images:
                base_fs, comp = images[bshort]
                if base_fs == "dd":
                    mode, outcome = "full", "full_not_indexable"  # base used partclone.dd
                elif comp in indexable_comps:
                    mode, outcome = "pending_bhash", "full_no_index"
                else:
                    mode, outcome = "full", "full_not_indexable"  # bzip2 / lz4 / xz ...
            else:
                mode, outcome = "full", "full_not_in_base"
            counts[mode] += 1
            entries.append(
                {
                    "partition": pk,
                    "short_part": short,
                    "filesystem": fs,
                    "mode": mode,
                    # Stable key (see partition_outcome_text) + its plain wording.
                    "outcome": outcome,
                    "reason": partition_outcome_text(outcome),
                    "old_filesystem": images[bshort][0] if bshort in images else "",
                    # Name of this partition inside the base (differs only
                    # when the drive was renamed since the base backup).
                    "base_short_part": bshort,
                }
            )
        omitted = sorted((set(bhash) | set(images)) - counterpart_shorts) if base_dir else []
        omitted_by_drive[dk] = omitted
        drives.append(
            {
                "drive": dk,
                "short_drive": _short_drive(dk),
                "base_dir": base_dir,
                "partitions": entries,
                "omitted_base_parts": omitted,
                "device_name_drifted": dk in drifted,
                "base_drive_name": drifted.get(dk) or (rename or {}).get("base_disk"),
                "renamed_pairs": dict((rename or {}).get("map") or {}),
            }
        )

        if base_dir:
            lines.append(
                _("{drive}: base backup {base}").format(
                    drive=_short_drive(dk),
                    base=_os.path.basename(_os.path.normpath(base_dir)),
                )
            )
        else:
            lines.append(
                _("{drive}: no base backup (every partition is saved as a full copy)").format(
                    drive=_short_drive(dk)
                )
            )
        if dk in drifted:
            lines.append(
                "  "
                + _(
                    "The drive name changed (base: {old}, now: {new}): every partition is saved as a full copy."
                ).format(old=drifted.get(dk) or "?", new=_short_drive(dk))
            )
        elif rename is not None:
            lines.append(
                "  "
                + _(
                    "The drive name changed (base: {old}, now: {new}). Partitions were matched by partition number and partition ID; a partition that does not match is saved as a full copy."
                ).format(old=rename.get("base_disk") or "?", new=_short_drive(dk))
            )
        for text in partition_plan_lines(
            [dict(e, details=e["filesystem"]) for e in entries]
        ):
            lines.append("  " + text)
        if omitted:
            lines.append(
                "  "
                + _(
                    "In the base backup but not selected (not saved this time): {parts}"
                ).format(parts=", ".join(omitted))
            )
    if counts["pending_bhash"]:
        lines.append(
            _(
                "Partitions without an index are saved as a full copy. To save only their changes, go back to Step 4 and build the index first."
            )
        )
    return {
        "drives": drives,
        "diff_count": counts["diff"],
        "full_count": counts["full"],
        "pending_bhash_count": counts["pending_bhash"],
        "omitted_base_parts": omitted_by_drive,
        "summary_text": "\n".join(lines),
    }


# ----------------------------------------------------------------------
# SeekZilla v2.3: per-drive Backup-Set helpers for Backup Step 4/5/7
# (pure logic, no GTK; the matching itself lives in backup_set.py)
# ----------------------------------------------------------------------


def backup_set_base_label(entry):
    """Plain name of the Full point a differential would use as base (Step 7, errors)."""
    if not isinstance(entry, dict):
        return "?"
    if "latest_full_dir" in entry and not entry.get("latest_full_dir"):
        return _("no complete Full backup")
    disp = entry.get("latest_full_display") or "?"
    if entry.get("latest_full_is_root", True):
        return _("the Full backup of {date} (folder root)").format(date=disp)
    return _("the Full backup of {date} (snapshots/{name})").format(
        date=disp, name=str(entry.get("latest_full_name") or "?")
    )


# Stable per-partition outcome keys -> plain wording (Step 4 card, Step 7).
def partition_outcome_text(outcome):
    """Plain wording of one per-partition outcome key."""
    texts = {
        "changes": _("only the changes are saved"),
        "full_not_in_base": _("full copy: not in the base backup"),
        "full_no_index": _("full copy: the base has no index for it yet"),
        "full_not_indexable": _("full copy: this backup format cannot be indexed"),
        "full_new_folder": _("full copy (new folder)"),
        "full_new_point": _("full copy (new Full point)"),
        "full_fs_changed": _("full copy: the file system changed since the base backup"),
        "full_drive_renamed": _("full copy: the drive name changed since the base backup"),
        "full_not_paired": _(
            "full copy: the drive name changed and this partition could not be confirmed as the same one"
        ),
        "full_no_base": _("full copy: no base backup for this drive"),
    }
    return texts.get(outcome, _("full copy"))


def partition_plan_lines(rows):
    """Plain per-partition lines for rows [{"short_part", "details", "outcome"}].

    One line when every partition (2 or more) has the same outcome, otherwise
    one line per partition. `details` (label / file system / size) is optional.
    """
    rows = list(rows or [])
    if not rows:
        return [_("No partition of this drive is selected.")]
    outcomes = {r.get("outcome") for r in rows}
    if len(rows) >= 2 and len(outcomes) == 1:
        return [
            _("All {count} partitions: {outcome}.").format(
                count=len(rows), outcome=partition_outcome_text(rows[0].get("outcome"))
            )
        ]
    lines = []
    for r in rows:
        text = partition_outcome_text(r.get("outcome"))
        if r.get("details"):
            lines.append(
                _("{partition} ({details}): {outcome}").format(
                    partition=r.get("short_part") or "?", details=r["details"], outcome=text
                )
            )
        else:
            lines.append(
                _("{partition}: {outcome}").format(
                    partition=r.get("short_part") or "?", outcome=text
                )
            )
    return lines


def _partition_details(pinfo):
    """`Windows, ntfs, 300.0GB` from a drive_state partition dict (data only)."""
    info = pinfo if isinstance(pinfo, dict) else {}
    bits = []
    label = str(info.get("label") or "").strip()
    if label:
        bits.append(label)
    fs = str(info.get("filesystem") or "").strip()
    if fs:
        bits.append(fs)
    size = info.get("size")
    if size not in (None, ""):
        try:
            bits.append(Utility.human_readable_filesize(int(size)))
        except Exception:
            pass
    return ", ".join(bits)


def _short_partition_key(pk):
    return re.sub("/", "-", re.sub(r"^/dev/", "", str(pk).strip()))


def backup_set_entry_for_base(entry, base_dir=None):
    """Return `entry` projected onto `base_dir` (if different from latest_full_dir).

    When the user selects an earlier complete Full point on the Step 4
    timeline as differential base, re-evaluate `.rzbhash` status and display
    time for that Full point (cached per base path on `entry`).
    """
    entry = entry if isinstance(entry, dict) else {}
    if not base_dir or not entry:
        return entry
    norm_base = os.path.normpath(str(base_dir))
    latest_norm = os.path.normpath(str(entry.get("latest_full_dir") or ""))
    if not norm_base or norm_base == latest_norm:
        return entry
    point = None
    for p in entry.get("timeline") or []:
        if (
            os.path.normpath(str(p.get("path") or "")) == norm_base
            and p.get("kind") in ("full", "root_full")
            and p.get("complete", True) is not False
        ):
            point = p
            break
    if point is None:
        return entry
    cache = entry.setdefault("_base_status_cache", {})
    if norm_base not in cache:
        bh = globals().get("block_hash")
        status = (
            bh.inspect_base_dir_bhash_status(norm_base)
            if bh is not None and os.path.isdir(norm_base)
            else None
        )
        bhash_parts = list((status or {}).get("bhash_parts") or ())
        ptcl_parts = list((status or {}).get("ptcl_parts") or ())
        missing_images = list((status or {}).get("missing_images") or ())
        missing_bytes = int((status or {}).get("total_missing_compressed_bytes") or 0)
        not_idx = ""
        if status is not None and not bhash_parts and not missing_images:
            not_idx = entry.get("not_indexable_reason") or _(
                "no Partclone image that can be indexed"
            )
        known_parts = sorted(set(bhash_parts) | set(ptcl_parts))
        old_cand = entry.get("preview_candidate") or {}
        old_drives = list((old_cand.get("base_dirs_by_drive") or {}).keys())
        cand_dirs = {dk: norm_base for dk in old_drives} if old_drives else {}
        cand_parts = {dk: known_parts for dk in old_drives} if old_drives else {}
        new_cand = dict(old_cand)
        if cand_dirs:
            new_cand["base_dirs_by_drive"] = cand_dirs
            new_cand["base_dir"] = norm_base
            new_cand["base_parts_by_drive"] = cand_parts
        projected = dict(entry)
        projected.update(
            {
                "latest_full_dir": point.get("path") or norm_base,
                "latest_full_display": point.get("display_time") or entry.get("latest_full_display") or "?",
                "latest_full_is_root": bool(point.get("is_root")),
                "bhash_parts": bhash_parts,
                "missing_images": missing_images,
                "missing_bhash_bytes": missing_bytes,
                "has_any_bhash": bool(bhash_parts),
                "not_indexable_reason": not_idx,
                "known_parts": known_parts or list(entry.get("known_parts") or ()),
                "preview_candidate": new_cand if old_cand else entry.get("preview_candidate"),
            }
        )
        cache[norm_base] = projected
    return cache[norm_base]


def backup_set_index_state(entry):
    """Index (.rzbhash) state of a backup-set folder's differential base.

    Returns {"state", "done", "total", "missing_bytes"} where state is one of
    "complete", "none", "partial" (e.g. index building was cancelled half-way:
    the finished partitions keep their index), "not_indexable", "no_full"
    (no complete Full point) or "drifted" (device name changed).
    """
    entry = entry if isinstance(entry, dict) else {}
    done = len(set(entry.get("bhash_parts") or ()))
    missing = len(entry.get("missing_images") or ())
    result = {
        "done": done,
        "total": done + missing,
        "missing_bytes": int(entry.get("missing_bhash_bytes") or 0),
    }
    if entry.get("drifted"):
        state = "drifted"
    elif entry.get("has_complete_full") is False:
        state = "no_full"
    elif entry.get("not_indexable_reason"):
        state = "not_indexable"
    elif missing == 0 and done > 0:
        state = "complete"
    elif done == 0:
        state = "none"
    else:
        state = "partial"
    result["state"] = state
    return result


def backup_set_status_tags(entry, is_latest=False):
    """Small independent status tags of a backup-set folder row.

    Returns [(text, style, tooltip)]; style is one of "latest", "info",
    "good", "warn", "bad" (CSS class rz-tag-<style>). File names such as
    .rzbhash only appear in tooltips.
    """
    entry = entry if isinstance(entry, dict) else {}
    tags = []
    if is_latest:
        tags.append(
            (_("Latest"), "latest", _("The backup folder of this drive with the newest backup."))
        )
    points = int(entry.get("snapshot_count") or 1)
    tags.append((_("Recovery points: {count}").format(count=points), "info", ""))
    index = backup_set_index_state(entry)
    index_tip = _(
        "The index (Info-bhash-<partition>.rzbhash files next to the Full backup) lets a differential backup save only the changes."
    )
    state = index["state"]
    if state == "drifted":
        tags.append(
            (
                _("Full only: drive name changed"),
                "bad",
                _("Saved when this drive was named {old}; it is now {new}.").format(
                    old=entry.get("base_drive_name") or "?",
                    new=re.sub(r"^/dev/", "", str(entry.get("drive_key") or "?")),
                ),
            )
        )
    elif state == "no_full":
        tags.append(
            (
                _("Full only: no complete Full backup"),
                "bad",
                entry.get("not_ready_reason") or "",
            )
        )
    elif state == "not_indexable":
        tags.append(
            (
                _("Full only: cannot be indexed"),
                "bad",
                entry.get("not_indexable_reason") or "",
            )
        )
    elif state == "complete":
        tags.append((_("Index: complete"), "good", index_tip))
    elif state == "none":
        tags.append((_("Index: not built"), "warn", index_tip))
    else:
        tags.append(
            (
                _("Index: incomplete ({done}/{total})").format(
                    done=index["done"], total=index["total"]
                ),
                "warn",
                index_tip,
            )
        )
    if entry.get("renamed") and state != "drifted":
        tags.append(
            (
                _("Drive renamed: partitions matched"),
                "info",
                _(
                    "Saved when this drive was named {old}; it is now {new}. Partitions are matched by partition number and partition ID; a partition that does not match is saved as a full copy."
                ).format(
                    old=entry.get("base_drive_name") or "?",
                    new=re.sub(r"^/dev/", "", str(entry.get("drive_key") or "?")),
                ),
            )
        )
    incomplete = int(entry.get("incomplete_count") or 0)
    if incomplete:
        tags.append(
            (
                _("Interrupted backups: {count}").format(count=incomplete),
                "warn",
                _("Interrupted or failed backups are never used as a base."),
            )
        )
    return tags


def backup_set_point_type_text(point):
    """Type line of a timeline block: Full / Differential / Full (initial) (+ incomplete)."""
    point = point if isinstance(point, dict) else {}
    complete = point.get("complete") is not False
    if point.get("kind") == "diff":
        return _("Differential") if complete else _("Differential (incomplete)")
    if point.get("is_root"):
        return _("Full (initial)") if complete else _("Full (initial, incomplete)")
    return _("Full") if complete else _("Full (incomplete)")


def _timeline_datetime(point):
    text = str((point or {}).get("display_time") or "")
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M")
    except ValueError:
        pass
    try:
        ts = float((point or {}).get("sort_ts") or 0)
        return datetime.fromtimestamp(ts) if ts > 0 else None
    except (OverflowError, OSError, ValueError):
        return None


def backup_set_summary_line(entry):
    """One-line summary of a folder that is not selected: newest backup and its type."""
    entry = entry if isinstance(entry, dict) else {}
    points = list(entry.get("timeline") or [])
    if not points:
        return ""
    newest = points[0]
    return _("Newest backup: {time} ({type})").format(
        time=newest.get("display_time") or "?", type=backup_set_point_type_text(newest)
    )


def backup_set_timeline_model(
    entry, action, max_points=4, now=None, selected_base_dir=None
):
    """Blocks of the Step 4 card timeline for the selected option (oldest -> newest).

    `action`: "new_full" (entry ignored: only this backup), "existing_full" or
    "existing_diff". At most `max_points` existing points are shown (for a
    differential the base is always among them); hidden older points become
    one "older" block on the left, hidden points between the base and the
    newer shown points one "gap" block. The last block is always this backup.

    Block dict keys: "kind" ("point" / "older" / "gap" / "this"), "time_text",
    "type_text", "is_base", "complete", "count" (older / gap), "point".
    Returns {"blocks", "explanation", "base", "blocked"}.
    """
    entry = entry if isinstance(entry, dict) else {}
    now = now or datetime.today()
    model = {
        "action": action,
        "blocks": [],
        "groups": [],
        "explanation": "",
        "base": None,
        "blocked": False,
    }
    if action not in ("existing_full", "existing_diff") or not entry:
        model["blocks"] = [
            {
                "kind": "this",
                "time_text": _("This backup"),
                "type_text": _("Full, new folder"),
                "is_base": False,
                "complete": True,
            }
        ]
        model["explanation"] = _(
            "This backup creates a new backup folder with a Full backup; later differential backups can be based on it."
        )
        return model
    points = list(reversed(list(entry.get("timeline") or [])))  # oldest first
    base_idx = None
    eff_entry = (
        backup_set_entry_for_base(entry, selected_base_dir)
        if action == "existing_diff" and selected_base_dir
        else entry
    )
    index_state = backup_set_index_state(eff_entry)["state"]
    blocked = action == "existing_diff" and index_state in ("drifted", "no_full", "not_indexable")
    target_base = (
        selected_base_dir
        or eff_entry.get("latest_full_dir")
        or entry.get("latest_full_dir")
    )
    if action == "existing_diff" and not blocked and target_base:
        base_norm = os.path.normpath(target_base)
        for i, p in enumerate(points):
            if (
                os.path.normpath(str(p.get("path") or "")) == base_norm
                and p.get("kind") in ("full", "root_full")
                and p.get("complete", True) is not False
            ):
                base_idx = i
                break
        if base_idx is None and entry.get("latest_full_dir"):
            fallback_norm = os.path.normpath(entry["latest_full_dir"])
            for i, p in enumerate(points):
                if os.path.normpath(str(p.get("path") or "")) == fallback_norm:
                    base_idx = i
                    break
    limit = max(1, int(max_points))
    n = len(points)
    if n <= limit:
        shown = set(range(n))
    elif base_idx is None or base_idx >= n - limit:
        shown = set(range(n - limit, n))
    else:
        shown = {base_idx} | set(range(n - (limit - 1), n))
    dts = [_timeline_datetime(points[i]) for i in sorted(shown)]
    years = {d.year for d in dts if d is not None} | {now.year}
    with_year = len(years) > 1
    blocks = []
    hidden = 0
    for i, p in enumerate(points):
        if i not in shown:
            hidden += 1
            continue
        if hidden:
            first = not blocks
            blocks.append(
                {
                    "kind": "older" if first else "gap",
                    "time_text": (
                        _("+{count} older") if first else _("+{count} more")
                    ).format(count=hidden),
                    "type_text": "",
                    "count": hidden,
                    "is_base": False,
                    "complete": True,
                }
            )
            hidden = 0
        dt = _timeline_datetime(p)
        if dt is None:
            time_text = str(p.get("display_time") or p.get("name") or "?")
        else:
            time_text = dt.strftime("%Y-%m-%d %H:%M" if with_year else "%m-%d %H:%M")
        blocks.append(
            {
                "kind": "point",
                "time_text": time_text,
                "type_text": backup_set_point_type_text(p),
                "is_base": i == base_idx,
                "complete": p.get("complete") is not False,
                "point": p,
            }
        )
    if action == "existing_diff":
        this_type = _("Differential (not possible)") if blocked else _("Differential")
    else:
        this_type = _("Full")
    blocks.append(
        {
            "kind": "this",
            "time_text": _("This backup"),
            "type_text": this_type,
            "is_base": False,
            "complete": True,
        }
    )
    model["blocks"] = blocks
    model["blocked"] = blocked
    all_dts = [_timeline_datetime(p) for p in points]
    all_years = {d.year for d in all_dts if d is not None} | {now.year}
    all_with_year = len(all_years) > 1
    base_full_pt = points[base_idx] if base_idx is not None else None
    for grp in backup_set.group_timeline_by_full_base(points):
        fpt = grp.get("full")
        g_item = {
            "index": grp.get("index"),
            "label": grp.get("label") or "?",
            "full": None,
            "diffs": [],
        }
        if fpt is not None:
            fdt = _timeline_datetime(fpt)
            ft_txt = (
                fdt.strftime("%Y-%m-%d %H:%M" if all_with_year else "%m-%d %H:%M")
                if fdt is not None
                else str(fpt.get("display_time") or fpt.get("name") or "?")
            )
            g_item["full"] = {
                "point": fpt,
                "time_text": ft_txt,
                "type_text": backup_set_point_type_text(fpt),
                "is_base": fpt is base_full_pt,
                "complete": fpt.get("complete") is not False,
            }
        for dpt in grp.get("diffs") or []:
            ddt = _timeline_datetime(dpt)
            dt_txt = (
                ddt.strftime("%Y-%m-%d %H:%M" if all_with_year else "%m-%d %H:%M")
                if ddt is not None
                else str(dpt.get("display_time") or dpt.get("name") or "?")
            )
            g_item["diffs"].append(
                {
                    "point": dpt,
                    "time_text": dt_txt,
                    "type_text": backup_set_point_type_text(dpt),
                    "complete": dpt.get("complete") is not False,
                }
            )
        model["groups"].append(g_item)
    if action == "existing_full":
        model["explanation"] = _(
            "This backup is a new Full point; later differential backups will be based on it."
        )
    elif not blocked:
        base = points[base_idx] if base_idx is not None else None
        model["base"] = base
        model["explanation"] = _(
            "This backup saves only the changes since the Full backup of {date}."
        ).format(date=(base or {}).get("display_time") or entry.get("latest_full_display") or "?")
    return model


def backup_set_blocked_text(entry, drive_key):
    """Why Differential into this folder is impossible ("" when it is possible)."""
    entry = entry if isinstance(entry, dict) else {}
    state = backup_set_index_state(entry)["state"]
    if state == "drifted":
        return _(
            "Only the changes cannot be saved into this folder: it was made when this drive had another device name ({old}, now {new}). Choose Full or New backup folder."
        ).format(
            old=entry.get("base_drive_name") or "?",
            new=re.sub(r"^/dev/", "", str(drive_key)),
        )
    if state == "no_full":
        return _(
            "Only the changes cannot be saved into this folder: {reason}. Choose Full or New backup folder."
        ).format(reason=entry.get("not_ready_reason") or _("no complete Full backup"))
    if state == "not_indexable":
        return _(
            "Only the changes cannot be saved into this folder: {reason}. Choose Full or New backup folder."
        ).format(reason=entry.get("not_indexable_reason") or "?")
    return ""


def backup_set_index_notice(entry, format_bytes=None):
    """Card notice for a Differential choice whose base index is missing ("" otherwise).

    Returns (text, is_blocking): a base without any index blocks Next; a
    partly indexed base (e.g. cancelled half-way) is allowed, the partitions
    without an index are then saved as a full copy.
    """
    index = backup_set_index_state(entry)
    fmt = format_bytes or (lambda n: str(n) + " B")
    if index["state"] == "none" and (entry or {}).get("missing_images"):
        return (
            _(
                "To save only changes, the index of the base must be built first ({size} to read). Or choose Full / New backup folder."
            ).format(size=fmt(index["missing_bytes"])),
            True,
        )
    if index["state"] == "none":
        return (
            _(
                "The base has no index, so only the changes cannot be saved. Choose Full / New backup folder."
            ),
            True,
        )
    if index["state"] == "partial":
        return (
            _(
                "Index incomplete: {done} of {total} partitions are indexed. Partitions without an index are saved as a full copy this time ({size}); click Continue Building Index… to finish it."
            ).format(done=index["done"], total=index["total"], size=fmt(index["missing_bytes"])),
            False,
        )
    return "", False


def backup_set_partition_plan(
    drive_key, action, entry, parts, parent_dir="", base_dir=None
):
    """What happens to every selected partition of one drive (Step 4 card).

    Returns {"rows": [{"partition", "short_part", "details", "outcome"}],
    "lines": [...plain lines...], "omitted": [...], "saved_to": str}.
    """
    parts = parts or {}
    entry = backup_set_entry_for_base(entry, base_dir) if isinstance(entry, dict) else None
    rows = []
    omitted = []
    if action == "existing_diff" and entry is not None:
        cand = entry.get("preview_candidate")
        if base_dir and isinstance(cand, dict):
            # Ensure per-drive preview uses exact selected base_dir even for legacy entry dicts
            cand = dict(cand)
            cand_dirs = dict(cand.get("base_dirs_by_drive") or {})
            cand_dirs[drive_key] = base_dir
            cand["base_dirs_by_drive"] = cand_dirs
            cand["base_dir"] = base_dir
        preview = build_differential_partition_preview(
            [drive_key], {drive_key: parts}, cand
        )
        drive = next((d for d in preview["drives"] if d["drive"] == drive_key), None)
        by_part = {e["partition"]: e for e in (drive or {}).get("partitions") or []}
        omitted = list((drive or {}).get("omitted_base_parts") or [])
        for pk, pinfo in parts.items():
            e = by_part.get(pk) or {}
            rows.append(
                {
                    "partition": pk,
                    "short_part": e.get("short_part") or _short_partition_key(pk),
                    "details": _partition_details(pinfo),
                    "outcome": e.get("outcome") or "full_no_base",
                }
            )
    else:
        outcome = "full_new_point" if action == "existing_full" else "full_new_folder"
        for pk, pinfo in parts.items():
            rows.append(
                {
                    "partition": pk,
                    "short_part": _short_partition_key(pk),
                    "details": _partition_details(pinfo),
                    "outcome": outcome,
                }
            )
    lines = partition_plan_lines(rows)
    if omitted:
        lines.append(
            _("In the base backup but not selected (not saved this time): {parts}").format(
                parts=", ".join(omitted)
            )
        )
    if action in ("existing_diff", "existing_full") and entry is not None:
        saved_to = _("Saved to: {folder}/snapshots/ (the name is chosen on the next step)").format(
            folder=entry.get("set_name") or "?"
        )
    else:
        saved_to = _(
            "Saved to: a new folder in {parent} (the name is chosen on the next step)"
        ).format(parent=parent_dir or "?")
    return {"rows": rows, "lines": lines, "omitted": omitted, "saved_to": saved_to}


def backup_set_batch_row(needs):
    """Batch "build all" row above the Step 4 cards.

    `needs`: [(drive_key, index_state)] of the drives whose chosen
    differential base still misses index files ("none" or "partial").
    Returns {"visible", "lines", "button"}: one line per state, and
    "Finish All Indexes…" when every base is only partly indexed.
    """
    not_built = [dk for dk, state in needs or [] if state != "partial"]
    incomplete = [dk for dk, state in needs or [] if state == "partial"]
    lines = []
    if not_built:
        lines.append(_("Index not built: {drives}").format(drives=", ".join(not_built)))
    if incomplete:
        lines.append(_("Index incomplete: {drives}").format(drives=", ".join(incomplete)))
    if incomplete and not not_built:
        button = _("Finish All Indexes…")
    else:
        button = _("Build All Missing Indexes…")
    return {"visible": bool(lines), "lines": lines, "button": button}


def bhash_build_cancel_summary(work, built, skipped=(), errors=(), index_state="partial"):
    """Short explanation after Build Index was cancelled.

    `work`: [(drive_key, base_dir, PtclImageSet)] that was requested;
    `built` / `skipped`: short partition names; `errors`: "part: error" texts;
    `index_state`: backup_set_index_state() of the base(s) AFTER the re-scan.
    "partial": the finished partitions keep their index (each file is written
    atomically) and Continue Building Index… indexes the rest; until then the
    rest is saved as a full copy. "none": nothing was kept, the card shows
    Build Index… again and Differential stays blocked.
    """
    built = list(built or [])
    finished = set(built) | set(skipped or ())
    failed = {str(e).split(":", 1)[0] for e in (errors or ())}
    left = []
    for _dk, _base, img in work or []:
        part = getattr(img, "short_part", None) or "?"
        if part not in finished and part not in failed and part not in left:
            left.append(part)
    if index_state == "none":
        text = _(
            "No partition finished indexing, so no index was kept. To save only the changes, click Build Index… again, or choose Full or New backup folder."
        )
    else:
        none = _("none")
        text = _(
            "Finished (index kept): {done}\nNot finished: {left}\n\nYou can continue later: click Continue Building Index…. Until then, partitions without an index are saved as a full copy."
        ).format(done=", ".join(built) or none, left=", ".join(left) or none)
    return {
        "title": _("Index building was cancelled"),
        "text": text,
        "done": built,
        "left": left,
        "index_state": index_state,
    }


def backup_set_choice_description(choice, entry=None, indexed=False):
    """Plain description of a per-drive Step 4 choice (used by Step 7)."""
    action = (choice or {}).get("action", "new_full")
    eff_entry = (
        backup_set_entry_for_base(entry, (choice or {}).get("base_dir"))
        if action == "existing_diff" and entry is not None
        else entry
    )
    name = (eff_entry or {}).get("set_name") or os.path.basename(
        os.path.normpath(str((choice or {}).get("set_dir") or "?"))
    )
    if action == "existing_diff":
        return _(
            "Differential backup into the existing folder {name}: only the changes since {base} are saved."
        ).format(name=name, base=backup_set_base_label(eff_entry))
    if action == "existing_full":
        return _(
            "New Full point in the existing folder {name} (its earlier backups are kept)."
        ).format(name=name)
    if indexed:
        return _("New backup folder with a Full backup (with seekable index and block-hash index).")
    return _("New backup folder with a Full backup.")


def free_space_status_text(result, format_bytes):
    """Free space, estimate and advice for Step 7 (plain text; `result` as returned
    by free_space.check_destination(), None when the check did not finish)."""
    if result is None or result["free"] is None:
        return _("The free space of the destination drive could not be determined.")
    estimates = result["estimates"]
    parts = [_("Free space on the destination drive: {free}.").format(free=format_bytes(result["free"]))]
    is_range = any(e["basis"] == free_space.BASIS_FULL_USED for e in estimates)
    if result["known"]:
        if is_range and result["likely"] < result["high"]:
            parts.append(
                _(
                    "Estimated size of this backup: {low} to {high}, depending on how well the data compresses."
                ).format(low=format_bytes(result["likely"]), high=format_bytes(result["high"]))
            )
        else:
            parts.append(
                _("Estimated size of this backup: about {size}, judging by the earlier backups.").format(
                    size=format_bytes(result["likely"])
                )
            )
    elif result["likely"] > 0:
        parts.append(
            _(
                "Estimated size of this backup: more than {size}; the size of at least one drive cannot be estimated."
            ).format(size=format_bytes(result["likely"]))
        )
    elif any(e["basis"] == free_space.BASIS_DIFF_FIRST for e in estimates):
        parts.append(
            _(
                "The size of a first differential backup cannot be estimated: it holds everything that changed since the Full backup."
            )
        )
    else:
        parts.append(_("The size of this backup cannot be estimated."))
    return join_sentences(*parts)


def free_space_warning_text(result, format_bytes):
    """What to do when the backup may not fit ("" = no warning)."""
    verdict = (result or {}).get("verdict")
    if verdict == free_space.VERDICT_TOO_SMALL:
        text = _("The free space is probably not enough for this backup.")
    elif verdict == free_space.VERDICT_TIGHT:
        text = _("The free space may not be enough for this backup.")
    else:
        return ""
    points = result.get("deletable") or []
    if points:
        text += "\n" + _(
            "To free space, go back to Step 4 and delete older backup points that you no longer need, for example: {points}"
        ).format(
            points=_(", ").join(
                _("{name} ({size})").format(name=p["name"], size=format_bytes(p["size_bytes"]))
                for p in points[:3]
            )
        )
    return text


def find_backup_set_entry(entries, set_dir):
    """The entry of `entries` (per-drive backup_sets list) whose set_dir is `set_dir`."""
    if not set_dir:
        return None
    norm = os.path.normpath(set_dir)
    for entry in entries or []:
        if os.path.normpath(entry.get("set_dir") or "") == norm:
            return entry
    return None


SEEKZILLA_BSET_CARDS_MIN_HEIGHT = 140
# Backup Step 4 card timeline: existing points shown at most (older ones collapse).
SEEKZILLA_TIMELINE_MAX_POINTS = 4
# Backup Step 4 timeline blocks and status tags (fixed light colours: the Live
# ISO uses the light Adwaita theme). Base classes appear first so state classes
# (.rz-tl-selected, .rz-tl-base, .rz-tl-base-green) override cleanly in GTK CSS.
SEEKZILLA_STEP4_CSS = """
.rz-tag { padding: 0 6px; border-radius: 8px; font-size: smaller;
          background-color: #e5e7eb; color: #1f2937; }
.rz-tag-latest { background-color: #dbeafe; color: #1e3a8a; }
.rz-tag-good { background-color: #dcfce7; color: #14532d; }
.rz-tag-warn { background-color: #fef3c7; color: #78350f; }
.rz-tag-bad { background-color: #fee2e2; color: #7f1d1d; }
.rz-tl-group { border: 1px solid #cbd5e1; border-radius: 6px;
               background-color: #f8fafc; padding: 3px 5px; }
.rz-tl-group-this { border: 1.5px dashed #c2410c; border-radius: 6px;
                    background-color: #fff7ed; padding: 3px 5px; }
.rz-tl-block { border: 1px solid #94a3b8; border-radius: 4px;
               background-color: #ffffff; color: #0f172a; }
.rz-tl-rp-node { border: 1px solid #cbd5e1; border-radius: 5px;
                 background-color: #ffffff; color: #0f172a; }
.rz-tl-clickable { border-width: 1.5px; }
.rz-tl-base { border: 2px solid #1d4ed8; background-color: #e0e7ff; color: #1e3a8a; }
.rz-tl-base-green { border: 2px solid #059669; background-color: #dcfce7; color: #14532d; }
.rz-tl-selected { border: 2px solid #0284c7; background-color: #e0f2fe; color: #0c4a6e; }
.rz-tl-incomplete { border-style: dashed; background-color: #f1f5f9; color: #94a3b8; }
.rz-tl-older { border-style: dotted; background-color: #ffffff; color: #475569; }
.rz-tl-this { border: 2px dashed #c2410c; background-color: #fff7ed; color: #7c2d12; }
.rz-tl-arrow { color: #64748b; }
.rz-tl-divider { color: #64748b; font-weight: bold; padding: 0 2px; }
.rz-tl-del-btn { padding: 0 3px; min-height: 16px; min-width: 16px;
                 border-radius: 3px; color: #64748b; border: none; background: transparent; }
.rz-tl-del-btn:hover { background-color: #fee2e2; color: #b91c1c; }
"""
# Recovery point grid: column -> (minimum width in characters, ellipsize mode)
# for the columns that shrink first (4 = Folder, 5 = Notes); Base must stay readable.
SEEKZILLA_RP_ELLIPSIZED_COLUMNS = {4: (10, "START"), 5: (6, "END")}  # Base (2) is never cut


def backup_set_diff_disabled_reason(entry):
    """Why the Differential radio of a folder can never be used ("" = selectable).

    No complete Full point, or a base that cannot be indexed. A base that
    only needs Build Index (.rzbhash) stays selectable; a drifted folder
    stays selectable and is refused on Next (it names the drive change).
    """
    entry = entry if isinstance(entry, dict) else {}
    if entry.get("has_complete_full") is False:
        return entry.get("not_ready_reason") or _("no complete Full backup")
    if entry.get("not_indexable_reason") and not entry.get("drifted"):
        return entry.get("not_indexable_reason")
    return ""


class BackupSetSelectionError(ValueError):
    """A Step 4 choice no longer matches the scanned backup-set folders."""


def validate_backup_set_choices(drive_keys, choices, entries_by_drive, destination_problem=None):
    """Return an actionable error message for the first unusable choice, else None."""
    if destination_problem:
        return destination_problem.get("message") or str(destination_problem)
    used_sets = {}
    for dk in list(drive_keys or []):
        choice = (choices or {}).get(dk) or {"action": "new_full"}
        if choice.get("action", "new_full") == "new_full" or not choice.get("set_dir"):
            continue
        norm = os.path.realpath(choice["set_dir"])
        if norm in used_sets:
            return _(
                "{a} and {b} both chose the backup folder {folder}.\n\nEach backup folder "
                "holds one drive: choose a different folder or New backup folder for one of them."
            ).format(a=used_sets[norm], b=dk, folder=choice["set_dir"])
        used_sets[norm] = dk
    for dk in list(drive_keys or []):
        choice = (choices or {}).get(dk) or {"action": "new_full"}
        action = choice.get("action", "new_full")
        if action == "new_full":
            continue
        entry = find_backup_set_entry((entries_by_drive or {}).get(dk), choice.get("set_dir"))
        if entry is None or not os.path.isdir(entry.get("set_dir") or ""):
            return _(
                "{dk}: the selected backup folder is no longer available:\n{folder}\n\n"
                "Choose New backup folder, or click Browse to rescan the destination."
            ).format(dk=dk, folder=choice.get("set_dir"))
        if action != "existing_diff":
            continue
        if entry.get("drifted"):
            return _(
                "{dk}: the backup folder {name} was saved when this drive had a different "
                "device name ({old} -> {new}).\n\nSaving only the changes needs at least one "
                "partition that matches the base backup (same partition number and partition "
                "ID); none matched. Choose Full or New backup folder for this drive."
            ).format(
                dk=dk,
                name=entry.get("set_name"),
                old=entry.get("base_drive_name") or "?",
                new=re.sub(r"^/dev/", "", str(dk)),
            )
        eff = backup_set_entry_for_base(entry, choice.get("base_dir"))
        if eff.get("has_complete_full") is False:
            return _(
                "{dk}: only the changes cannot be saved into {name}: {reason}.\n\n"
                "An interrupted or failed backup is never used as a base. Choose Full "
                "(a new Full point in this folder) or New backup folder for this drive."
            ).format(dk=dk, name=eff.get("set_name"), reason=eff.get("not_ready_reason") or "?")
        if eff.get("not_indexable_reason"):
            return _(
                "{dk}: only the changes cannot be saved into {name}: {reason}.\n\n"
                "Choose Full (a new Full point in this folder) or New backup folder "
                "for this drive."
            ).format(dk=dk, name=eff.get("set_name"), reason=eff.get("not_indexable_reason"))
        if not eff.get("has_any_bhash"):
            return _(
                "{dk}: to save only the changes into {name}, the index of its base "
                "({base}) must be built first.\n\nClick Build Index… next to the folder "
                "(your backup files are only read, never changed), or choose Full or New "
                "backup folder for this drive."
            ).format(dk=dk, name=eff.get("set_name"), base=backup_set_base_label(eff))
    return None


def build_backup_set_diff_selection(drive_keys, choices, entries_by_drive):
    """Candidate-style dict (for build_differential_partition_preview) or None.

    Only drives with an `existing_diff` choice get a base (the backup set's
    newest Full point); every other drive is listed in `missing_drives` and
    is backed up as full.
    """
    keys = list(drive_keys or [])
    base_dirs = collections.OrderedDict()
    base_parts = {}
    missing_bhash = {}
    for dk in keys:
        choice = (choices or {}).get(dk) or {}
        if choice.get("action") != "existing_diff":
            continue
        entry = find_backup_set_entry((entries_by_drive or {}).get(dk), choice.get("set_dir"))
        if entry is None:
            # Never silently turn a Differential choice into a full backup
            # (its destination is still named ...-diff).
            raise BackupSetSelectionError(
                _(
                    "{dk}: the backup folder chosen for the differential backup is no longer "
                    "listed:\n{folder}\n\nGo back to Step 4, click Browse to rescan the "
                    "destination and choose again."
                ).format(dk=dk, folder=choice.get("set_dir"))
            )
        base_dir = choice.get("base_dir") or entry.get("latest_full_dir")
        if not base_dir:
            raise BackupSetSelectionError(
                _("{dk}: {name} has no complete Full backup to use as the base.").format(
                    dk=dk, name=entry.get("set_name")
                )
            )
        base_dirs[dk] = base_dir
        if os.path.normpath(base_dir or "") == os.path.normpath(
            entry.get("latest_full_dir") or ""
        ):
            known_parts = list(entry.get("known_parts") or [])
            missing = list(entry.get("missing_images") or [])
        else:
            # Defensive: a base other than the scanned newest Full point.
            status = block_hash.inspect_base_dir_bhash_status(base_dir)
            known_parts = sorted(set(status["ptcl_parts"]) | set(status["bhash_parts"]))
            missing = list(status["missing_images"])
        base_parts[dk] = known_parts
        if missing:
            missing_bhash[dk] = [(base_dir, missing)]
    if not base_dirs:
        return None
    return {
        "base_dirs_by_drive": base_dirs,
        "base_dir": next(iter(base_dirs.values())),
        "missing_drives": [dk for dk in keys if dk not in base_dirs],
        "drifted_drives": {},
        "base_parts_by_drive": base_parts,
        "missing_bhash_by_drive": missing_bhash,
    }


# ----------------------------------------------------------------------
# SeekZilla v2.3: Recovery Point (point-in-time) helpers for the Restore /
# Verify / Image Explorer Step 2 panels. Pure functions (no GTK).
#
# ImageFolderQuery lists ONE row per backup-set folder (its root key). The
# folder's timeline is `image_folder_query.snapshots_by_root_key[root_key]`
# (newest first; every point dict carries the `key` of its own image, which
# is registered in `image_folder_query.image_dict` but not listed as a row).
# ----------------------------------------------------------------------


def recovery_points_for_root(image_folder_query, root_key):
    """Timeline of the backup-set folder listed as `root_key` (newest first).

    Returns [] when the folder has a single point (legacy / upstream image,
    non-SeekZilla format): the Step 2 behaviour is then unchanged. Points whose
    image is not in `image_dict` are skipped (they could not be restored).
    """
    if image_folder_query is None or root_key is None:
        return []
    timelines = getattr(image_folder_query, "snapshots_by_root_key", None) or {}
    image_dict = getattr(image_folder_query, "image_dict", None) or {}
    points = [
        p
        for p in (timelines.get(root_key) or [])
        if isinstance(p, dict) and p.get("key") in image_dict
    ]
    if len(points) <= 1:
        return []
    return points


def find_recovery_point(points, key):
    for point in points or []:
        if point.get("key") == key:
            return point
    return None


def recovery_point_is_complete(point):
    """False for a point of an interrupted / failed backup (see backup_set.py)."""
    return (point or {}).get("complete") is not False


def recovery_point_is_selectable(point):
    """An incomplete differential point cannot be rebuilt: never selectable.

    An incomplete Full point stays selectable (its saved partitions can still
    be restored); the hint then warns that partitions are missing.
    """
    return recovery_point_is_complete(point) or (point or {}).get("kind") != "diff"


def default_recovery_point_key(points, prefer_full=False):
    """Newest COMPLETE point; for Image Explorer the newest complete Full point
    (it cannot mount a Diff). Falls back to the newest selectable point."""
    if not points:
        return None
    candidates = [p for p in points if not prefer_full or p.get("kind") != "diff"]
    for point in candidates:
        if recovery_point_is_complete(point):
            return point.get("key")
    for point in candidates + list(points):
        if recovery_point_is_selectable(point):
            return point.get("key")
    return points[0].get("key")


def recovery_point_latest_key(points):
    """Key of the newest COMPLETE point (shown as "(latest)"), or None."""
    for point in points or []:
        if recovery_point_is_complete(point):
            return point.get("key")
    return None


def incomplete_diff_point_count(points):
    return sum(
        1 for p in points or [] if p.get("kind") == "diff" and not recovery_point_is_complete(p)
    )


def recovery_point_kind_tag(point):
    complete = recovery_point_is_complete(point)
    if (point or {}).get("kind") == "diff":
        return _("[Differential]") if complete else _("[Differential] [Incomplete]")
    if (point or {}).get("is_root"):
        return _("[Full · Initial]") if complete else _("[Full · Initial] [Incomplete]")
    return _("[Full]") if complete else _("[Full] [Incomplete]")


def recovery_point_base_text(point):
    """`Base: ...` for a differential point, "" for a full point."""
    if (point or {}).get("kind") != "diff":
        return ""
    label = point.get("base_label") or "?"
    if point.get("base_missing"):
        return _("Base: {base} (NOT FOUND)").format(base=label)
    return _("Base: {base}").format(base=label)


def recovery_point_folder_text(point):
    if (point or {}).get("is_root"):
        return _("folder root")
    return "snapshots/" + str((point or {}).get("name") or "?")


def recovery_point_folder_cell_text(point):
    """Short Folder cell of the panel: the point's own folder name (full path in tooltip)."""
    if (point or {}).get("is_root"):
        return _("folder root")
    return str((point or {}).get("name") or "?")


def recovery_point_data_bytes(point_dir):
    """Bytes of the files stored directly in the point's folder (stat only)."""
    total = 0
    try:
        with os.scandir(point_dir) as entries:
            for entry in entries:
                try:
                    if entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except (OSError, TypeError):
        return None
    return total


def recovery_point_summary(point):
    """One line: `2026-12-05 14:00 [Differential] Base: 2026-12-01 09:00 Full`."""
    bits = [str((point or {}).get("display_time") or "?"), recovery_point_kind_tag(point)]
    base = recovery_point_base_text(point)
    if base:
        bits.append(base)
    return " ".join(bits)


def expand_verify_image_keys(image_folder_query, root_keys, only_key=None):
    """Image keys Verify checks for the selected Step 2 rows.

    Every point of a multi-point backup-set folder is verified (oldest first,
    so a Base is checked before the differential points built on it), unless
    exactly one folder is selected and `only_key` names one of its points.
    """
    keys = []
    root_keys = list(root_keys or [])
    for root_key in root_keys:
        points = recovery_points_for_root(image_folder_query, root_key)
        if not points:
            keys.append(root_key)
        elif len(root_keys) == 1 and only_key is not None:
            if find_recovery_point(points, only_key) is None:
                raise KeyError(only_key)
            keys.append(only_key)
        else:
            # An incomplete differential point cannot be rebuilt: skipped
            # (the panel hint says how many).
            keys.extend(
                p["key"] for p in reversed(points) if recovery_point_is_selectable(p)
            )
    seen = set()
    return [k for k in keys if not (k in seen or seen.add(k))]


class Handler:
    """As an event driven application, this handler is where most of the application logic is done.
    The widgets in the GTKBuilder (.glade) XML file are configured with the function names defined in this file (eg,
    when a button is clicked).

    Thread-safety note: All functions (other than the constructor) are expected to be called via the GTK event loop.
    Do long-running operations in a separate Python thread and update the UI by queueing a function to run on the GTK
    event loop up using GLib.idle_add(). Please note, these Python threads created by the threading module are subject
    to the CPython GIL (Global Interpreter Lock) which can be leveraged for some limited threadsafety guarantees.
    If/when the GIL is leveraged for the threadsafety guarantees, this will be clearly commented.

    Documentation/API reference:
    For developers with some knowledge of other UI frameworks but less experience with Python/PyGTK specifically, here is
    a gentle reference/tutorial with good examples: https://python-gtk-3-tutorial.readthedocs.io/en/latest/
    Generic GTK3 API documentation https://developer.gnome.org/gtk3/stable/
    PyGTK-specific API documentation https://developer.gnome.org/pygtk/stable/class-gtknotebook.html
    """

    def __init__(self, builder, human_readable_version: str):
        # The GTKBuilder is used to retrieve any arbitrary GTK widgets using "id" attributes in the GTKBuilder
        # (.glade) XML file
        self.builder = builder
        self.save_partition_list_store = self.builder.get_object("save_partition_list")
        self.drive_list_store = self.builder.get_object("drive_list")
        self.mount_partition_list_store = self.builder.get_object(
            "mount_partition_list"
        )
        self.image_list_store = self.builder.get_object("image_list")
        self.human_readable_version = human_readable_version

        self.has_prior_summary_page = False
        self.main_statusbar = self.builder.get_object("main_statusbar")
        self.mode = Mode.BACKUP
        self.current_page = Page.WELCOME
        self.drive_query = DriveQuery(
            self.builder,
            self.drive_list_store,
            self.save_partition_list_store,
            self.mount_partition_list_store,
        )
        self.image_folder_query = ImageFolderQuery(self.builder, self.image_list_store)

        self.partition_selection_list = self.builder.get_object(
            "partition_selection_list"
        )
        self.backup_image = PartitionsToRestore(self.builder)
        self.image_explorer_partition_selection_list = self.builder.get_object(
            "image_explorer_partition_selection_list"
        )
        self.set_support_information_linkbutton_visible(False)
        self.set_patreon_call_to_action_visible(False)
        self._browser_proc = None
        self._install_backup_step4_css()
        self._wizard_step_headers = ui_visuals.install_wizard_step_headers(self.builder)
        self._summary_status_icons = ui_visuals.install_summary_status_icons(self.builder)
        # TODO: Remove the need to set this variable to None
        self.selected_drive_key = None
        self.selected_drive_keys = []
        self.active_backup_drive_keys = []
        self.selected_drives_meta = collections.OrderedDict()
        self.partitions_to_backup_by_drive = collections.OrderedDict()
        self.dest_dirs_by_drive = collections.OrderedDict()
        # Ensuring toggle button is ticked and consistency of the user-interface elements that are associated with this
        # checkbox.

        # Initialize perform action option
        self.post_operation_action_list = self.builder.get_object(
            "post_operation_action_list"
        )
        self.post_operation_action_list.append(["DO_NOTHING", _("Do nothing")])
        self.post_operation_action_list.append(["SHUTDOWN", _("Shutdown")])
        self.post_operation_action_list.append(["REBOOT", _("Reboot")])

        # Initialize compression tool option
        self.compression_tool_list = self.builder.get_object("compression_tool_list")
        # Community Fork v1.1: zstd (level 3) is the GUI default (faster & smaller
        # than gzip); gzip remains available for maximum legacy compatibility.
        self.compression_tool_list.append(
            ["zstd", _("zstandard") + " " + "(" + _("default") + ")"]
        )
        self.compression_tool_list.append(["gzip", _("gzip")])
        self.compression_tool_list.append(["bzip2", _("bzip2")])
        self.compression_tool_list.append(
            ["uncompressed", _("Uncompressed (Suitable for use with Image Explorer)")]
        )
        compression_format_combobox = self.builder.get_object(
            "backup_step6_compression_format_combobox"
        )
        compression_format_combobox.set_active(0)
        self.compression_tool_changed(compression_format_combobox)

        # SeekZilla v2.2: Backup Mode & Differential Base selection on Step 4
        # (destination folder), refreshed whenever the folder scan completes.
        self._init_differential_backup_ui()
        # SeekZilla v2.3: Recovery Point panels on Restore / Verify / Image
        # Explorer Step 2 (only shown for multi-point backup-set folders).
        self._init_recovery_point_panels()
        if hasattr(self.image_folder_query, "set_on_scan_complete_callback"):
            self.image_folder_query.set_on_scan_complete_callback(
                self._on_image_folder_scan_complete
            )

        backup_ui_manager = GtkUiManager(
            builder=builder,
            main_statusbar=self.builder.get_object("main_statusbar"),
            main_statusbar_context_id="backup",
            progress_bars=[self.builder.get_object("backup_progress")],
            progress_statuses=[self.builder.get_object("backup_progress_status")],
            post_task_action_combobox=self.builder.get_object(
                "backup_step8_perform_action_combobox"
            ),
            summary_program_defined_texts=[
                self.builder.get_object("backup_step9_summary_program_defined_text")
            ],
        )
        self.backup_manager = BackupManager(
            ui_manager=backup_ui_manager,
            human_readable_version=self.human_readable_version,
        )
        restore_ui_manager = GtkUiManager(
            builder=builder,
            main_statusbar=self.builder.get_object("main_statusbar"),
            main_statusbar_context_id="restore",
            progress_bars=[
                self.builder.get_object("restore_progress"),
                self.builder.get_object("clone_progress"),
            ],
            progress_statuses=[
                self.builder.get_object("restore_progress_status"),
                self.builder.get_object("clone_progress_status"),
            ],
            post_task_action_combobox=self.builder.get_object(
                "restore_step6_perform_action_combobox"
            ),
            summary_program_defined_texts=[
                self.builder.get_object("restore_step7_summary_program_defined_text")
            ],
        )
        self.restore_manager = RestoreManager(ui_manager=restore_ui_manager)
        verify_ui_manager = GtkUiManager(
            builder=builder,
            main_statusbar=self.builder.get_object("main_statusbar"),
            main_statusbar_context_id="verify",
            progress_bars=[self.builder.get_object("verify_progress")],
            progress_statuses=[self.builder.get_object("verify_progress_status")],
            post_task_action_combobox=None,
            summary_program_defined_texts=[
                self.builder.get_object("verify_step4_summary_program_defined_text")
            ],
        )
        self.verify_manager = VerifyManager(ui_manager=verify_ui_manager)
        clone_ui_manager = GtkUiManager(
            builder=builder,
            main_statusbar=self.builder.get_object("main_statusbar"),
            main_statusbar_context_id="clone",
            progress_bars=[
                self.builder.get_object("restore_progress"),
                self.builder.get_object("clone_progress"),
            ],
            progress_statuses=[
                self.builder.get_object("restore_progress_status"),
                self.builder.get_object("clone_progress_status"),
            ],
            post_task_action_combobox=self.builder.get_object(
                "clone_step6_perform_action_combobox"
            ),
            summary_program_defined_texts=[
                self.builder.get_object("clone_step7_summary_program_defined_text"),
                self.builder.get_object("restore_step7_summary_program_defined_text"),
            ],
        )
        self.clone_manager = CloneManager(
            ui_manager=clone_ui_manager,
            backup_manager=self.backup_manager,
            restore_manager=self.restore_manager,
        )
        # FIXME: Remove need to passing the support info / patreon visibility functions for improved abstraction
        self.image_explorer_manager = ImageExplorerManager(
            builder,
            self.image_explorer_partition_selection_list,
            self.set_support_information_linkbutton_visible,
            self.set_patreon_call_to_action_visible,
        )

        # Add network protocols combobox model
        self.network_share_protocol_list = self.builder.get_object(
            "network_share_protocol_list"
        )
        self.network_share_protocol_list.append(
            ["SMB", _("Windows shared folder (SMB/CIFS, Samba)")]
        )
        # No need to translate "SSH" strings (unless the description string is expanded upon)
        self.network_share_protocol_list.append(["SSH", "SSH"])
        self.network_share_protocol_list.append(["NFS", "NFS"])

        # Manage all network protocol UI widgets
        self.network_protocol_widget_dict = {
            "network_protocol_combobox": {},
            "frame_local": {},
            "frame_network": {},
            "network_use_local_radiobutton": {},
            "network_server_label": {},
            "network_server": {},
            "network_username_label": {},
            "network_username": {},
            "network_remote_path_label": {},
            "network_remote_path": {},
            "network_password_label": {},
            "network_password": {},
            "network_domain_label": {},
            "network_domain": {},
            "network_version_label": {},
            "network_version_combobox": {},
            "network_ssh_idfile": {},
            "network_ssh_idfile_box": {},
            "network_ssh_idfile_label": {},
            "network_port_label": {},
            "network_port": {},
        }
        for mode in NETWORK_UI_WIDGET_MODES:
            for prefix in self.network_protocol_widget_dict.keys():
                id = mode.name.lower() + "_" + prefix
                object = self.builder.get_object(id)
                if object is None:
                    raise ValueError("Could not find: " + id)
                self.network_protocol_widget_dict[prefix][mode] = object

        self.mount_partition_selection_treeselection_id_dict = {
            Mode.BACKUP: "backup_mount_partition_selection_treeselection",
            Mode.RESTORE: "restore_mount_partition_selection_treeselection",
            Mode.VERIFY: "verify_mount_partition_selection_treeselection",
            Mode.IMAGE_EXPLORER: "image_explorer_mount_partition_selection_treeselection",
        }

        self.larger_to_smaller_details_msg = _(
            "The source partition table's final partition ({source}: {source_size} bytes) must refer to a region completely within the destination disk ({destination_size} bytes)."
        )
        self.larger_to_smaller_info_msg = _(
            "Rescuezilla cannot yet automatically shrink partitions to restore from large disks to smaller disks. The final partition currently must always completely reside within the destination disk.\n\nCurrently the only way to restore to disks smaller than original is to first use GParted Partition Editor to shrink the final partition of the original disk before making a new backup image. Please read the following instructions for more information:\n\n{url}"
        ).format(
            url="https://github.com/rescuezilla/rescuezilla/wiki/HOWTO:-Restoring-to-a-smaller-disk.-Eg,-1000GB-HDD-to-500GB-SSD"
        )
        self.source_contains_raid_member_msg = _(
            "Source drive cannot containing RAID member filesystem. The RAID device may be available as as eg, /dev/md0 or /dev/md127."
        )

        self.rescue_checkbutton_dict = {
            Mode.BACKUP: self.builder.get_object("backup_step7_rescue_checkbutton"),
            Mode.RESTORE: self.builder.get_object("restore_step5_rescue_checkbutton"),
            Mode.CLONE: self.builder.get_object("clone_step5_rescue_checkbutton"),
        }

        self.rescue_warning_label_dict = {
            Mode.BACKUP: self.builder.get_object("backup_step7_rescue_warning_label"),
            Mode.RESTORE: self.builder.get_object("restore_step5_rescue_warning_label"),
            Mode.CLONE: self.builder.get_object("clone_step5_rescue_warning_label"),
        }

        self.requested_shutdown_lock = threading.Lock()
        self.requested_shutdown = False
        self.display_welcome_page()

    # Suggest the user read the frequently asked questions, then potentially proceed to the support forum.
    def set_support_information_linkbutton_visible(self, is_visible):
        self.builder.get_object("welcome_support_linkbutton").set_visible(is_visible)
        self.builder.get_object("backup_step9_support_linkbutton").set_visible(
            is_visible
        )
        self.builder.get_object("restore_step7_support_linkbutton").set_visible(
            is_visible
        )
        self.builder.get_object("verify_step4_support_linkbutton").set_visible(
            is_visible
        )
        self.builder.get_object("clone_step7_support_linkbutton").set_visible(
            is_visible
        )
        self.builder.get_object("image_explorer_step3_support_linkbutton").set_visible(
            is_visible
        )

    # Donation / Patreon call-to-action removed in SeekZilla v2.4: keep all
    # widgets permanently hidden regardless of `is_visible`.
    def set_patreon_call_to_action_visible(self, is_visible):
        for widget_id in (
            "welcome_patreon_linkbutton",
            "backup_step8_patreon_linkbutton",
            "backup_step9_patreon_linkbutton",
            "restore_step6_patreon_linkbutton",
            "restore_step7_patreon_linkbutton",
            "verify_step3_patreon_linkbutton",
            "verify_step4_patreon_linkbutton",
            "clone_step6_patreon_linkbutton",
            "clone_step7_patreon_linkbutton",
            "image_explorer_step3_patreon_linkbutton",
        ):
            obj = self.builder.get_object(widget_id)
            if obj is not None:
                obj.set_no_show_all(True)
                obj.set_visible(False)

    def display_welcome_page(self):
        self.current_page = Page.WELCOME

        self.main_statusbar.push(
            self.main_statusbar.get_context_id("version"), self.human_readable_version
        )
        self.selected_drive_key = None
        self.selected_drive_keys = []
        self.active_backup_drive_keys = []
        self.selected_drives_meta = collections.OrderedDict()
        self.partitions_to_backup_by_drive = collections.OrderedDict()
        self.dest_dirs_by_drive = collections.OrderedDict()

        self.builder.get_object("mode_tabs").set_current_page(0)
        # Disable the forward/previous navigation buttons on the welcome page
        self.builder.get_object("button_next").set_sensitive(False)
        if self.has_prior_summary_page:
            self.builder.get_object("button_back").set_sensitive(True)
        else:
            self.builder.get_object("button_back").set_sensitive(False)

        # TODO: Find more efficient way to do this
        network_protocol_combobox_list = []
        # Re-initialize the image selection network protocol
        for mode in NETWORK_UI_WIDGET_MODES:
            self.network_protocol_widget_dict["network_use_local_radiobutton"][
                mode
            ].set_active(True)
            network_protocol_combobox_list.append(
                self.network_protocol_widget_dict["network_protocol_combobox"][mode]
            )
        # Reset all comboboxes
        for network_protocol_combobox in network_protocol_combobox_list:
            network_protocol_combobox.set_active(0)
            network_protocol_combobox.set_active_iter(
                network_protocol_combobox.get_active_iter()
            )
            self.network_protocol_combobox_changed(network_protocol_combobox)

        # Post action comboboxes don't have signal handlers so no need to trigger anything
        self.builder.get_object("backup_step8_perform_action_combobox").set_active(0)
        self.builder.get_object("restore_step6_perform_action_combobox").set_active(0)
        self.builder.get_object("clone_step6_perform_action_combobox").set_active(0)

    def display_backup_wizard(self, button):
        self.mode = Mode.BACKUP
        self.selected_drive_key = None
        self.selected_drive_keys = []
        self.active_backup_drive_keys = []
        self.selected_drives_meta = collections.OrderedDict()
        self.partitions_to_backup_by_drive = collections.OrderedDict()
        self.dest_dirs_by_drive = collections.OrderedDict()
        self._reset_differential_backup_selection()
        self.drive_list_store.clear()
        self.drive_query.start_query(self._display_error_message_callback)
        self.main_statusbar.pop(self.main_statusbar.get_context_id("version"))
        self.current_page = Page.BACKUP_SOURCE_DRIVE_SELECTION
        self.builder.get_object("mode_tabs").set_current_page(1)
        self.builder.get_object("backup_tabs").set_current_page(0)
        # Re-enable the forward/previous navigation buttons
        self.builder.get_object("button_back").set_sensitive(True)
        self.builder.get_object("button_next").set_sensitive(True)
        # Remove access to any summary pages from prior operations
        self.has_prior_summary_page = False

    def display_restore_wizard(self, button):
        self.mode = Mode.RESTORE
        self.drive_query.start_query(self._display_error_message_callback)
        self.main_statusbar.pop(self.main_statusbar.get_context_id("version"))
        self.current_page = Page.RESTORE_SOURCE_LOCATION_SELECTION
        self.builder.get_object("mode_tabs").set_current_page(2)
        self.builder.get_object("restore_tabs").set_current_page(0)
        # Re-enable the forward/previous navigation buttons
        self.builder.get_object("button_back").set_sensitive(True)
        self.builder.get_object("button_next").set_sensitive(True)
        # Remove access to any summary pages from prior operations
        self.has_prior_summary_page = False

    def display_verify_wizard(self, button):
        self.mode = Mode.VERIFY
        self.drive_query.start_query(self._display_error_message_callback)
        self.main_statusbar.pop(self.main_statusbar.get_context_id("version"))
        self.current_page = Page.VERIFY_SOURCE_LOCATION_SELECTION
        self.builder.get_object("mode_tabs").set_current_page(3)
        self.builder.get_object("verify_tabs").set_current_page(0)
        # Re-enable the forward/previous navigation buttons
        self.builder.get_object("button_back").set_sensitive(True)
        self.builder.get_object("button_next").set_sensitive(True)
        # Remove access to any summary pages from prior operations
        self.has_prior_summary_page = False

    def display_clone_wizard(self, button):
        self.mode = Mode.CLONE
        self.main_statusbar.pop(self.main_statusbar.get_context_id("version"))
        self.builder.get_object("mode_tabs").set_current_page(4)
        self.builder.get_object("clone_tabs").set_current_page(0)
        self.current_page = Page.CLONE_INTRODUCTION
        # Re-enable the forward/previous navigation buttons
        self.builder.get_object("button_back").set_sensitive(True)
        self.builder.get_object("button_next").set_sensitive(True)
        # Remove access to any summary pages from prior operations
        self.has_prior_summary_page = False
        self.builder.get_object("button_mount").set_sensitive(False)
        self.builder.get_object("button_open_file_manager").set_sensitive(False)
        self.image_explorer_manager.set_parts_of_image_explorer_page_sensitive(True)
        self.is_partition_mounted = False

    def display_image_explorer_wizard(self, button):
        # SeekZilla v2.4: Welcome screen's Image Browser button launches the
        # enhanced read-only PyQt6 SeekZilla Browser instead of the legacy
        # Image Explorer (beta) wizard.
        proc = getattr(self, "_browser_proc", None)
        if proc is not None and proc.poll() is None:
            return
        cmd = (
            ["/usr/sbin/seekzilla-browser"]
            if os.path.exists("/usr/sbin/seekzilla-browser")
            else [sys.executable, "-m", "rescuezilla_browser"]
        )
        env = dict(os.environ)
        if os.geteuid() == 0 and not env.get("XDG_RUNTIME_DIR"):
            rt = "/tmp/runtime-root"
            os.makedirs(rt, mode=0o700, exist_ok=True)
            env["XDG_RUNTIME_DIR"] = rt
        try:
            self._browser_proc = subprocess.Popen(cmd, env=env)
        except Exception as exc:
            ErrorMessageModalPopup(
                self.builder,
                _("Failed to launch SeekZilla Browser: {error}").format(error=str(exc)),
            )

    def _display_error_message_callback(self, is_success, message):
        if not is_success:
            ErrorMessageModalPopup(self.builder, message)
            self.display_welcome_page()

    # Convenience function to get the model and iterators using a TreeSelection.
    # In other words, selecting one or more rows from a table.
    #
    # Returns
    # list_store: GTK ListStore
    # iters: List of iterators
    def get_rows(self, id):
        treeselection = self.builder.get_object(id)
        iters = []
        list_store, tree_path_list = treeselection.get_selected_rows()
        if len(list_store) == 0 or len(tree_path_list) == 0:
            return list_store, iters
        for tree_path in tree_path_list:
            iters += [list_store.get_iter(tree_path)]
        return list_store, iters

    def next_tab(self, button):
        try:
            print(
                "Currently mode="
                + str(self.mode)
                + " on page "
                + str(self.current_page)
            )
            if self.mode == Mode.BACKUP:
                if self.current_page == Page.BACKUP_SOURCE_DRIVE_SELECTION:
                    checked_rows = []
                    if self.drive_list_store.get_n_columns() > 6:
                        for row in self.drive_list_store:
                            if row[6]:
                                checked_rows.append((row[0], row[1], row[2], row[3]))
                    # Backwards-compatible fallback: if user didn't tick any checkbox,
                    # accept a highlighted single row just like upstream Rescuezilla.
                    if len(checked_rows) == 0:
                        list_store, iters = self.get_rows(
                            "backup_drive_selection_treeselection"
                        )
                        if len(iters) > 0:
                            checked_rows.append(
                                (
                                    list_store.get(iters[0], 0)[0],
                                    list_store.get(iters[0], 1)[0],
                                    list_store.get(iters[0], 2)[0],
                                    list_store.get(iters[0], 3)[0],
                                )
                            )
                    if len(checked_rows) == 0:
                        ErrorMessageModalPopup(
                            self.builder,
                            _(
                                "No source drive selected. Please select source "
                                "drive to backup"
                            ),
                        )
                    else:
                        selected_keys = []
                        selected_meta = collections.OrderedDict()
                        for key, drive_num, drive_cap, drive_model in checked_rows:
                            if self.drive_query.drive_state[key][
                                "has_raid_member_filesystem"
                            ]:
                                ErrorMessageModalPopup(
                                    self.builder,
                                    self.source_contains_raid_member_msg
                                    + f"\n\n({key})",
                                )
                                return
                            elif (
                                "partitions"
                                not in self.drive_query.drive_state[key].keys()
                            ):
                                ErrorMessageModalPopup(
                                    self.builder,
                                    _(
                                        "({drive}) Backup of drives without a partition table *and* no filesystem is not yet supported by current version of Rescuezilla.\n\nSupport for this will be added in a future version."
                                    ).format(drive=key),
                                )
                                return
                            selected_keys.append(key)
                            selected_meta[key] = {
                                "number": drive_num,
                                "capacity": drive_cap,
                                "model": drive_model,
                            }

                        self.selected_drive_keys = selected_keys
                        self.selected_drives_meta = selected_meta
                        self.selected_drive_key = selected_keys[0]
                        print(
                            "User selected drive(s): "
                            + ", ".join(self.selected_drive_keys)
                        )
                        self.drive_query.populate_partition_selection_table(
                            self.selected_drive_keys
                        )

                        first_meta = selected_meta[self.selected_drive_key]
                        self.selected_drive_enduser_friendly_drive_number = first_meta[
                            "number"
                        ]
                        self.selected_drive_capacity = first_meta["capacity"]
                        # FIXME: May be None for devices like /dev/md127
                        self.selected_drive_model = first_meta["model"]

                        self.current_page = Page.BACKUP_SOURCE_PARTITION_SELECTION
                        self.builder.get_object("backup_tabs").set_current_page(1)
                elif self.current_page == Page.BACKUP_SOURCE_PARTITION_SELECTION:
                    partition_list_store = self.builder.get_object(
                        "save_partition_list"
                    )
                    self.partitions_to_backup_by_drive = collections.OrderedDict()
                    has_atleast_one = False
                    has_parent_col = partition_list_store.get_n_columns() > 3
                    for row in partition_list_store:
                        print("row is " + str(row))
                        if row[1]:
                            parent_drive = (
                                row[3]
                                if has_parent_col and row[3]
                                else self.selected_drive_key
                            )
                            if parent_drive not in self.partitions_to_backup_by_drive:
                                self.partitions_to_backup_by_drive[parent_drive] = (
                                    collections.OrderedDict()
                                )
                            part_dict = self.drive_query.drive_state[parent_drive][
                                "partitions"
                            ][row[0]]
                            part_dict["description"] = row[2]
                            self.partitions_to_backup_by_drive[parent_drive][row[0]] = (
                                part_dict
                            )
                            has_atleast_one = True
                    if not has_atleast_one:
                        ErrorMessageModalPopup(self.builder, _("Nothing selected!"))
                    else:
                        active_drive_keys = list(
                            self.partitions_to_backup_by_drive.keys()
                        )
                        self.active_backup_drive_keys = active_drive_keys
                        self.selected_drive_key = active_drive_keys[0]
                        self.partitions_to_backup = self.partitions_to_backup_by_drive[
                            self.selected_drive_key
                        ]
                        first_meta = self.selected_drives_meta[self.selected_drive_key]
                        self.selected_drive_enduser_friendly_drive_number = first_meta[
                            "number"
                        ]
                        self.selected_drive_capacity = first_meta["capacity"]
                        self.selected_drive_model = first_meta["model"]
                        self.drive_query.populate_mount_partition_table(
                            ignore_drive_keys=self.active_backup_drive_keys
                        )
                        self.current_page = Page.BACKUP_DESTINATION_LOCATION_SELECTION
                        self.builder.get_object("backup_tabs").set_current_page(2)
                elif self.current_page == Page.BACKUP_DESTINATION_LOCATION_SELECTION:
                    selected_partition_key, self.destination_partition_description = (
                        self.handle_mount_local_or_remote()
                    )
                elif self.current_page == Page.BACKUP_DESTINATION_FOLDER:
                    if getattr(self, "_bset_delete_in_progress", False):
                        ErrorMessageModalPopup(
                            self.builder,
                            _(
                                "A backup point deletion is currently in progress. Please wait for it to finish."
                            ),
                        )
                        return
                    # SeekZilla v2.3: every drive picks New Folder / existing
                    # folder Differential / existing folder Full on its own card.
                    choices, choice_error = self.get_backup_set_choices()
                    if choice_error is not None:
                        ErrorMessageModalPopup(self.builder, choice_error)
                    else:
                        try:
                            diff_selection = build_backup_set_diff_selection(
                                self._get_backup_drive_keys(),
                                choices,
                                self.bset_entries_by_drive,
                            )
                        except BackupSetSelectionError as exc:
                            diff_selection = None
                            choice_error = str(exc)
                            ErrorMessageModalPopup(self.builder, choice_error)
                    if choice_error is None:
                        self.bset_confirmed_choices = choices
                        self.diff_selection = diff_selection
                        self.backup_destination_plan = None
                        self.builder.get_object("backup_name").set_text(
                            self.get_backup_step5_default_name()
                        )
                        self._update_backup_step5_preview()
                        self.current_page = Page.BACKUP_IMAGE_NAME_SELECTION
                        self.builder.get_object("backup_tabs").set_current_page(4)
                elif self.current_page == Page.BACKUP_IMAGE_NAME_SELECTION:
                    selected_directory = self._get_backup_parent_dir()
                    folder_name = self.builder.get_object("backup_name").get_text()
                    # Defence in depth (Step 4 refuses it too): never save a
                    # backup inside a backup folder or its snapshots/.
                    dest_problem = backup_set.destination_problem(selected_directory)
                    if dest_problem is not None:
                        plan, plan_error = None, dest_problem["message"]
                    else:
                        plan, plan_error = self.get_backup_destination_plan(folder_name)
                    if plan_error is not None:
                        ErrorMessageModalPopup(self.builder, plan_error)
                    elif plan["existing_conflicts"]:
                        # TODO: Find best wording, then add to translation files
                        ErrorMessageModalPopup(
                            self.builder,
                            _("There already exists a folder with the same name: {folder}\n\nPlease select a different name for the backup image.").format(
                                folder=", ".join(plan["existing_conflicts"])
                            ),
                        )
                    else:
                        planned_dest_dirs = plan["dest_dirs_by_drive"]
                        # Exactly the bases validated / resolved by the destination
                        # plan; index status and partition lists follow that base.
                        plan_choices = collections.OrderedDict()
                        for dk, choice in (self.bset_confirmed_choices or {}).items():
                            choice = dict(choice)
                            if dk in plan["diff_base_dirs_by_drive"]:
                                choice["base_dir"] = plan["diff_base_dirs_by_drive"][dk]
                            plan_choices[dk] = choice
                        try:
                            new_diff_selection = build_backup_set_diff_selection(
                                self._get_backup_drive_keys(),
                                plan_choices,
                                self.bset_entries_by_drive,
                            )
                        except BackupSetSelectionError as exc:
                            # Nothing below is applied: stay on Step 5.
                            ErrorMessageModalPopup(self.builder, str(exc))
                            return
                        print("User selected: " + str(list(planned_dest_dirs.values())))
                        self.backup_destination_plan = plan
                        # Always a real destination (first drive); every consumer
                        # reads dest_dirs_by_drive[dk] first, this is only a fallback.
                        self.dest_dir = next(iter(planned_dest_dirs.values()))
                        self.dest_dirs_by_drive = planned_dest_dirs
                        self.diff_selection = new_diff_selection
                        self.backup_parent_dir = selected_directory
                        self.backup_folder_name = folder_name
                        self.backup_notes = self.builder.get_object(
                            "backup_notes"
                        ).get_text()
                        self.current_page = Page.BACKUP_COMPRESSION_CUSTOMIZATION
                        self.builder.get_object("backup_tabs").set_current_page(5)
                        # The differential bases were chosen on Step 4; only warn here
                        # when the chosen compression cannot produce a diff image.
                        self._update_diff_compression_warning()
                elif self.current_page == Page.BACKUP_COMPRESSION_CUSTOMIZATION:
                    # Backup mode + base were validated on Step 4 and the folder
                    # name was proposed accordingly on Step 5 (never renamed here).
                    self.compression_dict = self.get_compression_dict()
                    self.confirm_backup_configuration()
                    self.current_page = Page.BACKUP_CONFIRM_CONFIGURATION
                    self.builder.get_object("backup_tabs").set_current_page(6)
                    self._start_free_space_check()
                elif self.current_page == Page.BACKUP_CONFIRM_CONFIGURATION:
                    if self._is_free_space_check_running():
                        return
                    if not self._confirm_low_free_space():
                        return
                    self.current_page = Page.BACKUP_PROGRESS
                    self.builder.get_object("backup_tabs").set_current_page(7)
                    self.backup_manager.ui_manager.update_progress_bar(fraction=0)
                    is_rescue = self.get_rescue_state()
                    diff_selection = getattr(self, "diff_selection", None)
                    diff_base_dirs_by_drive = None
                    if diff_selection is not None:
                        drifted_set = set(diff_selection.get("drifted_drives") or ())
                        diff_base_dirs_by_drive = {
                            dk: path
                            for dk, path in (
                                diff_selection.get("base_dirs_by_drive") or {}
                            ).items()
                            if dk not in drifted_set
                        }
                    if len(self.active_backup_drive_keys) > 1:
                        backup_jobs = [
                            (
                                dk,
                                self.partitions_to_backup_by_drive[dk],
                                self.dest_dirs_by_drive[dk],
                            )
                            for dk in self.active_backup_drive_keys
                        ]
                        self.backup_manager.start_multi_drive_backup(
                            backup_jobs=backup_jobs,
                            drive_state=self.drive_query.drive_state,
                            backup_notes=self.backup_notes,
                            compression_dict=self.compression_dict,
                            is_rescue=is_rescue,
                            completed_backup_callback=self._on_operation_completed_callback,
                            diff_base_dirs_by_drive=diff_base_dirs_by_drive,
                            simultaneous=self.is_simultaneous_backup_selected(),
                        )
                    else:
                        # SeekZilla v2.3: only a drive whose Step 4 card chose
                        # Differential has a base (never a fallback base).
                        diff_base_dir = (diff_base_dirs_by_drive or {}).get(
                            self.selected_drive_key
                        )
                        self.backup_manager.start_backup(
                            self.selected_drive_key,
                            self.partitions_to_backup,
                            self.drive_query.drive_state,
                            self.dest_dirs_by_drive.get(
                                self.selected_drive_key, self.dest_dir
                            ),
                            self.backup_notes,
                            self.compression_dict,
                            is_rescue,
                            self._on_operation_completed_callback,
                            diff_base_dir=diff_base_dir,
                        )
                    # Disable back/next button until the restore completes
                    self.builder.get_object("button_next").set_sensitive(False)
                    self.builder.get_object("button_back").set_sensitive(False)
                    # On success, display the Patreon call-to-action.
                    self.set_patreon_call_to_action_visible(True)
                elif self.current_page == Page.BACKUP_PROGRESS:
                    self.current_page = Page.BACKUP_SUMMARY_SCREEN
                    self.builder.get_object("backup_tabs").set_current_page(8)
                    self.builder.get_object("button_next").set_sensitive(True)
                    self.builder.get_object("button_back").set_sensitive(False)
                elif self.current_page == Page.BACKUP_SUMMARY_SCREEN:
                    self.has_prior_summary_page = True
                    self.display_welcome_page()
                else:
                    print("Unexpected page " + str(self.current_page))
            elif self.mode == Mode.RESTORE:
                if self.current_page == Page.RESTORE_SOURCE_LOCATION_SELECTION:
                    self.image_source_partition_key, description = (
                        self.handle_mount_local_or_remote()
                    )
                elif self.current_page == Page.RESTORE_SOURCE_IMAGE_SELECTION:
                    list_store, iters = self.get_rows(
                        "restore_image_selection_treeselection"
                    )
                    if len(iters) == 0:
                        ErrorMessageModalPopup(self.builder, _("No image selected"))
                    else:
                        # SeekZilla v2.3: a multi-point backup-set folder is
                        # restored from the recovery point chosen on Step 2
                        # (its own image object: Full, or Differential + Base).
                        point_key, point_error = self.get_recovery_point_image_key(
                            Mode.RESTORE, list_store.get(iters[0], 0)[0]
                        )
                        if point_error is not None:
                            ErrorMessageModalPopup(self.builder, point_error)
                            return
                        self.selected_image_absolute_path = point_key
                        self.selected_recovery_point = self.get_selected_recovery_point(
                            Mode.RESTORE, point_key
                        )
                        print("User image: " + self.selected_image_absolute_path)
                        image = self.image_folder_query.image_dict[
                            self.selected_image_absolute_path
                        ]
                        if image.is_needs_decryption:
                            ErrorMessageModalPopup(
                                self.builder,
                                _("Ecryptfs encrypted images are not supported by current version of Rescuezilla.\n\nSupport for ecryptfs will be improved in a future version.\n\nHowever, as a temporary workaround, it is possible to carefully use the mount command line utility to decrypt the image, and then point Rescuezilla to this ecryptfs mount point and then use Rescuezilla to restore the image as normal."),
                            )
                        else:
                            if isinstance(image, FogProjectImage):
                                ErrorMessageModalPopup(
                                    self.builder,
                                    _("WARNING: Support for restoring images from FOG Project is still EXPERIMENTAL and NOT RECOMMENDED.\n\nWindows MBR and GPT disks will restore and boot fine.\n\nLinux environments using GRUB will restore fine BUT after booting GRUB they won't boot further. It looks like FOG might be modifying unique UUID identifiers etc.\n\nCompatibility with FOG Project images will be improved in a future version."),
                                )
                                # Not returning here to allow user to continue.
                            self.current_page = Page.RESTORE_DESTINATION_DRIVE_SELECTION
                            self.builder.get_object("restore_tabs").set_current_page(2)
                elif self.current_page == Page.RESTORE_DESTINATION_DRIVE_SELECTION:
                    list_store, iters = self.get_rows(
                        "restore_step3_drive_selection_treeselection"
                    )
                    if len(iters) == 0:
                        ErrorMessageModalPopup(
                            self.builder, _("Please select destination drive to mount")
                        )
                    else:
                        key = list_store.get(iters[0], 0)[0]
                        if self.drive_query.drive_state[key][
                            "has_raid_member_filesystem"
                        ]:
                            ErrorMessageModalPopup(
                                self.builder,
                                _("Warning: Destination drive has a RAID member filesystem. Please make sure you understanding implications of this before continuing."),
                            )
                        self.restore_destination_drive = key
                        if (
                            self.image_source_partition_key is not None
                            and self.image_source_partition_key.startswith(
                                self.restore_destination_drive
                            )
                        ):
                            # TODO: Handle this situation more effectively than "startswith" on the device nodes.
                            ErrorMessageModalPopup(
                                self.builder,
                                _("Destination device cannot be the same as source image device."),
                            )
                            return
                        # Set a nice description like "sdc: 8.00 GB (TOSHIBA USB DRV)
                        self.restore_destination_drive_desc = (
                            list_store.get(iters[0], 1)[0]
                            + ": "
                            + list_store.get(iters[0], 2)[0]
                        )
                        drive_model = list_store.get(iters[0], 3)[0]
                        if drive_model is not None:
                            # Some devices, such as RAID devices /dev/md127 don't set the drive model field.
                            self.restore_destination_drive_desc += (
                                " (" + drive_model + ")"
                            )
                        print(
                            "User selected destination drive: "
                            + self.restore_destination_drive
                        )
                        self.selected_image = self.image_folder_query.image_dict[
                            self.selected_image_absolute_path
                        ]
                        drive_dict = self.drive_query.drive_state[
                            self.restore_destination_drive
                        ]
                        # TODO: Compare self.selected_image.size_bytes to drive_dict["capacity"] in bytes
                        try:
                            self.backup_image.initialize_individual_partition_restore_list(
                                self.selected_image,
                                self.restore_destination_drive,
                                self.restore_destination_drive_desc,
                                drive_dict,
                            )
                        except Exception:
                            tb = traceback.format_exc()
                            traceback.print_exc()
                            ErrorMessageModalPopup(
                                self.builder,
                                _("Unable to initialize partition restore list:\n\n{error}").format(error=tb),
                            )
                        self.current_page = Page.RESTORE_DESTINATION_PARTITION_SELECTION
                        self.builder.get_object("restore_tabs").set_current_page(3)
                elif self.current_page == Page.RESTORE_DESTINATION_PARTITION_SELECTION:
                    self.is_overwriting_partition_table = self.builder.get_object(
                        "restore_overwrite_partition_table_checkbutton"
                    ).get_active()
                    self.partitions_to_restore = collections.OrderedDict()
                    has_atleast_one = False
                    for row in self.partition_selection_list:
                        print("row is " + str(row))
                        if row[1]:
                            image_key = row[0]
                            self.partitions_to_restore[image_key] = {
                                "description": row[2],
                                "dest_key": row[3],
                                "dest_description": row[4],
                            }
                            print(
                                "Added "
                                + image_key
                                + " "
                                + str(self.partitions_to_restore[image_key])
                            )
                            has_atleast_one = True
                    if not has_atleast_one:
                        ErrorMessageModalPopup(
                            self.builder, _("Please select partitions to restore!")
                        )
                    else:
                        last_image_partition_key, last_image_partition_final_byte = (
                            Sfdisk.get_highest_offset_partition(
                                self.selected_image.normalized_sfdisk_dict
                            )
                        )
                        destination_capacity_bytes = self.drive_query.drive_state[
                            self.restore_destination_drive
                        ]["capacity"]
                        # Rough check if restoring to a smaller disk. Note: For GPT disks the secondary GPT backup
                        # should mean the final partition should be a few bytes smaller than the capacity on GPT disks
                        if (
                            self.is_overwriting_partition_table
                            and last_image_partition_final_byte
                            > destination_capacity_bytes
                        ):
                            details = self.larger_to_smaller_details_msg.format(
                                source=last_image_partition_key,
                                source_size=last_image_partition_final_byte,
                                destination_size=destination_capacity_bytes,
                            )
                            ErrorMessageModalPopup(
                                self.builder,
                                details + "\n\n" + self.larger_to_smaller_info_msg,
                            )
                        else:
                            self.confirm_restore_configuration()
                            self.current_page = Page.RESTORE_CONFIRM_CONFIGURATION
                            self.builder.get_object("restore_tabs").set_current_page(4)
                elif self.current_page == Page.RESTORE_CONFIRM_CONFIGURATION:
                    # Disable back/next button until the restore completes
                    self.builder.get_object("button_next").set_sensitive(False)
                    self.builder.get_object("button_back").set_sensitive(False)
                    AreYouSureModalPopup(
                        self.builder,
                        _(
                            "Are you sure you want to restore the backup to {destination_drive}? Doing so will permanently overwrite data on this drive!"
                        ).format(destination_drive=self.restore_destination_drive),
                        self._restore_confirmation_callback,
                    )
                elif self.current_page == Page.RESTORE_PROGRESS:
                    self.current_page = Page.RESTORE_SUMMARY_SCREEN
                    self.builder.get_object("restore_tabs").set_current_page(6)
                    self.builder.get_object("button_back").set_sensitive(False)
                    self.builder.get_object("button_next").set_sensitive(True)
                elif self.current_page == Page.RESTORE_SUMMARY_SCREEN:
                    self.has_prior_summary_page = True
                    self.display_welcome_page()
                else:
                    print("Unexpected page " + str(self.current_page))
            elif self.mode == Mode.VERIFY:
                if self.current_page == Page.VERIFY_SOURCE_LOCATION_SELECTION:
                    image_source_partition_key, description = (
                        self.handle_mount_local_or_remote()
                    )
                elif self.current_page == Page.VERIFY_SOURCE_IMAGE_SELECTION:
                    list_store, iters = self.get_rows(
                        "verify_image_selection_treeselection"
                    )
                    if len(iters) == 0:
                        ErrorMessageModalPopup(self.builder, _("No image selected"))
                    else:
                        image_list = []
                        is_needs_decryption = False
                        # SeekZilla v2.3: multi-point backup-set folders expand
                        # to all their recovery points (or the one chosen).
                        verify_keys, point_error = self.get_verify_image_keys(
                            [list_store.get(iterator, 0)[0] for iterator in iters]
                        )
                        if point_error is not None:
                            ErrorMessageModalPopup(self.builder, point_error)
                            return
                        # Gather images for multiple selection case
                        for image_absolute_path in verify_keys:
                            print("User image: " + image_absolute_path)
                            image = self.image_folder_query.image_dict[
                                image_absolute_path
                            ]
                            image_list += [image]
                            is_needs_decryption = (
                                is_needs_decryption & image.is_needs_decryption
                            )
                        if is_needs_decryption:
                            ErrorMessageModalPopup(
                                self.builder,
                                _("Ecryptfs encrypted images are not supported by current version of Rescuezilla.\n\nSupport for ecryptfs will be improved in a future version.\n\nHowever, as a temporary workaround, it is possible to carefully use the mount command line utility to decrypt the image, and then point Rescuezilla to this ecryptfs mount point and then use Rescuezilla to restore the image as normal."),
                            )
                        else:
                            self.current_page = Page.VERIFY_PROGRESS
                            self.builder.get_object("verify_tabs").set_current_page(2)
                            self.builder.get_object("button_back").set_sensitive(False)
                            self.builder.get_object("button_next").set_sensitive(False)
                            self.verify_manager.start_verify(
                                image_list, self._on_operation_completed_callback
                            )
                elif self.current_page == Page.VERIFY_PROGRESS:
                    self.current_page = Page.VERIFY_SUMMARY_SCREEN
                    self.builder.get_object("verify_tabs").set_current_page(3)
                    self.builder.get_object("button_back").set_sensitive(True)
                    self.builder.get_object("button_next").set_sensitive(True)
                elif self.current_page == Page.VERIFY_SUMMARY_SCREEN:
                    self.has_prior_summary_page = True
                    self.display_welcome_page()
                else:
                    print("Unexpected page " + str(self.current_page))
            elif self.mode == Mode.CLONE:
                if self.current_page == Page.CLONE_INTRODUCTION:
                    self.drive_query.start_query(self._display_error_message_callback)
                    self.current_page = Page.CLONE_SOURCE_DRIVE_SELECTION
                    self.builder.get_object("clone_tabs").set_current_page(1)
                elif self.current_page == Page.CLONE_SOURCE_DRIVE_SELECTION:
                    list_store, iters = self.get_rows(
                        "clone_source_drive_selection_treeselection"
                    )
                    if len(iters) == 0:
                        ErrorMessageModalPopup(
                            self.builder,
                            _(
                                "No source drive selected. Please select source drive to clone"
                            ),
                        )
                    else:
                        # Get first column (which is hidden/invisible) containing the drive shortdevname (eg, 'sda')
                        key = list_store.get(iters[0], 0)[0]
                        if self.drive_query.drive_state[key][
                            "has_raid_member_filesystem"
                        ]:
                            ErrorMessageModalPopup(
                                self.builder,
                                _("Backup of RAID member drives is not allowed. Choose another drive such as /dev/md0 or /dev/md127."),
                            )
                            return
                        elif (
                            "partitions" not in self.drive_query.drive_state[key].keys()
                        ):
                            ErrorMessageModalPopup(
                                self.builder,
                                _("Clone of drives without a partition table *and* no filesystem is not yet supported by current version of Rescuezilla.\n\nSupport for this will be added in a future version."),
                            )
                            return
                        self.clone_source_drive_key = key
                        print(
                            "User selected source drive: " + self.clone_source_drive_key
                        )
                        self.source_drive_enduser_friendly_drive_number = (
                            list_store.get(iters[0], 1)[0]
                        )
                        self.source_drive_capacity = list_store.get(iters[0], 2)[0]
                        # FIXME: May be None for devices like /dev/md127
                        self.source_drive_model = list_store.get(iters[0], 3)[0]
                        # Make metaimage
                        # FIXME: Do on separate thread, with please wait popup. Like eg, mounting paths
                        print(
                            "Creating MetadataOnlyImage (currently temporarily done on UI thread). This may take a moment..."
                        )
                        self.source_drive_metadata_only_image = MetadataOnlyImage(
                            self.clone_source_drive_key
                        )
                        if len(self.source_drive_metadata_only_image.warning_dict) > 0:
                            error_msg = ""
                            for value in self.source_drive_metadata_only_image.warning_dict.values():
                                error_msg += value + "\n"
                            ErrorMessageModalPopup(
                                self.builder,
                                _("Unable to process {source}:").format(
                                    source=self.clone_source_drive_key
                                )
                                + "\n\n"
                                + error_msg,
                            )
                        else:
                            self.current_page = Page.CLONE_DESTINATION_DRIVE_SELECTION
                            self.builder.get_object("clone_tabs").set_current_page(2)
                elif self.current_page == Page.CLONE_DESTINATION_DRIVE_SELECTION:
                    list_store, iters = self.get_rows(
                        "clone_step3_destination_drive_selection_treeselection"
                    )
                    if len(iters) == 0:
                        ErrorMessageModalPopup(
                            self.builder,
                            _(
                                "No destination drive selected. Please select destination drive to overwrite"
                            ),
                        )
                    else:
                        self.clone_destination_drive = list_store.get(iters[0], 0)[0]
                        if self.clone_source_drive_key == self.clone_destination_drive:
                            ErrorMessageModalPopup(
                                self.builder,
                                _("Destination device cannot be the same as source device."),
                            )
                            return
                        # Set a nice description like "sdc: 8.00 GB (TOSHIBA USB DRV)
                        self.clone_destination_drive_desc = (
                            list_store.get(iters[0], 1)[0]
                            + ": "
                            + list_store.get(iters[0], 2)[0]
                        )
                        drive_model = list_store.get(iters[0], 3)[0]
                        if drive_model is not None:
                            # Some devices, such as RAID devices /dev/md127 don't set the drive model field.
                            self.clone_destination_drive_desc += (
                                " (" + drive_model + ")"
                            )
                        print(
                            "User selected destination drive: "
                            + self.clone_destination_drive
                        )
                        drive_dict = self.drive_query.drive_state[
                            self.clone_destination_drive
                        ]
                        # TODO: Compare source / destination size in bytes
                        try:
                            self.backup_image.initialize_individual_partition_restore_list(
                                self.source_drive_metadata_only_image,
                                self.clone_destination_drive,
                                self.clone_destination_drive_desc,
                                drive_dict,
                            )
                        except Exception:
                            tb = traceback.format_exc()
                            traceback.print_exc()
                            ErrorMessageModalPopup(
                                self.builder,
                                _("Unable to initialize partition list:\n\n{error}").format(error=tb),
                            )
                            return
                        self.current_page = Page.CLONE_PARTITIONS_TO_CLONE_SELECTION
                        self.builder.get_object("clone_tabs").set_current_page(3)
                elif self.current_page == Page.CLONE_PARTITIONS_TO_CLONE_SELECTION:
                    self.is_overwriting_partition_table = self.builder.get_object(
                        "clone_overwrite_partition_table_checkbutton"
                    ).get_active()
                    self.partitions_to_clone = collections.OrderedDict()
                    has_atleast_one = False
                    for row in self.partition_selection_list:
                        print("row is " + str(row))
                        if row[1]:
                            image_key = row[0]
                            self.partitions_to_clone[image_key] = {
                                "description": row[2],
                                "dest_key": row[3],
                                "dest_description": row[4],
                            }
                            print(
                                "Added "
                                + image_key
                                + " "
                                + str(self.partitions_to_clone[image_key])
                            )
                            has_atleast_one = True
                    if not has_atleast_one:
                        ErrorMessageModalPopup(
                            self.builder, _("Please select partitions to clone!")
                        )
                    else:
                        last_image_partition_key, last_image_partition_final_byte = (
                            Sfdisk.get_highest_offset_partition(
                                self.source_drive_metadata_only_image.normalized_sfdisk_dict
                            )
                        )
                        destination_capacity_bytes = self.drive_query.drive_state[
                            self.clone_destination_drive
                        ]["capacity"]
                        # Rough check if restoring to a smaller disk. Note: For GPT disks the secondary GPT backup
                        # should mean the final partition should be a few bytes smaller than the capacity on GPT disks
                        if (
                            self.is_overwriting_partition_table
                            and last_image_partition_final_byte
                            > destination_capacity_bytes
                        ):
                            details = self.larger_to_smaller_details_msg.format(
                                source=last_image_partition_key,
                                source_size=last_image_partition_final_byte,
                                destination_size=destination_capacity_bytes,
                            )
                            ErrorMessageModalPopup(
                                self.builder,
                                details + "\n\n" + self.larger_to_smaller_info_msg,
                            )
                        else:
                            self.confirm_clone_configuration()
                            self.current_page = Page.CLONE_CONFIRM_CONFIGURATION
                            self.builder.get_object("clone_tabs").set_current_page(4)
                elif self.current_page == Page.CLONE_CONFIRM_CONFIGURATION:
                    # Disable back/next button until the clone completes
                    self.builder.get_object("button_next").set_sensitive(False)
                    self.builder.get_object("button_back").set_sensitive(False)
                    AreYouSureModalPopup(
                        self.builder,
                        _(
                            "Are you sure you want to clone the drive to {destination_drive}? Doing so will permanently overwrite data on this drive!"
                        ).format(destination_drive=self.clone_destination_drive),
                        self._clone_confirmation_callback,
                    )
                elif self.current_page == Page.CLONE_PROGRESS:
                    self.current_page = Page.CLONE_SUMMARY_SCREEN
                    self.builder.get_object("clone_tabs").set_current_page(6)
                    self.builder.get_object("button_back").set_sensitive(False)
                    self.builder.get_object("button_next").set_sensitive(True)
                elif self.current_page == Page.CLONE_SUMMARY_SCREEN:
                    self.has_prior_summary_page = True
                    self.display_welcome_page()
                else:
                    print("Unexpected page " + str(self.current_page))
            elif self.mode == Mode.IMAGE_EXPLORER:
                if self.current_page == Page.IMAGE_EXPLORER_SOURCE_LOCATION_SELECTION:
                    image_source_partition_key, description = (
                        self.handle_mount_local_or_remote()
                    )
                elif self.current_page == Page.IMAGE_EXPLORER_SOURCE_IMAGE_SELECTION:
                    list_store, iters = self.get_rows(
                        "image_explorer_image_selection_treeselection"
                    )
                    if len(iters) == 0:
                        ErrorMessageModalPopup(self.builder, _("No image selected"))
                    else:
                        # SeekZilla v2.3: mount the recovery point chosen on
                        # Step 2 (default: the newest Full point).
                        point_key, point_error = self.get_recovery_point_image_key(
                            Mode.IMAGE_EXPLORER, list_store.get(iters[0], 0)[0]
                        )
                        if point_error is not None:
                            ErrorMessageModalPopup(self.builder, point_error)
                            return
                        self.selected_image_absolute_path = point_key
                        print("User image: " + self.selected_image_absolute_path)
                        image = self.image_folder_query.image_dict[
                            self.selected_image_absolute_path
                        ]
                        if image.image_format == "FSARCHIVER_FORMAT":
                            ErrorMessageModalPopup(
                                self.builder,
                                _("FSArchiver images cannot be mounted with Image Explorer with the current version of Rescuezilla. But FSArchiver images CAN be restored with the current version of Rescuezilla.\n\nSupport for exploring FSArchiver images may be added in a future version."),
                            )
                        elif image.is_needs_decryption:
                            ErrorMessageModalPopup(
                                self.builder,
                                _("Ecryptfs encrypted images are not supported by current version of Rescuezilla.\n\nSupport for ecryptfs will be improved in a future version.\n\nHowever, as a temporary workaround, it is possible to carefully use the mount command line utility to decrypt the image, and then point Rescuezilla to this ecryptfs mount point and then use Rescuezilla to access the image as normal."),
                            )
                        else:
                            self.current_page = Page.IMAGE_EXPLORER_PARTITION_MOUNT
                            self.builder.get_object(
                                "image_explorer_tabs"
                            ).set_current_page(2)
                            # Temporarily disable the next button until the user has successfully mounted a partition.
                            # This indicate pressing 'Next' is NOT the way to mount the partition.
                            self.builder.get_object("button_next").set_sensitive(False)
                            try:
                                self.image_explorer_manager.populate_partition_selection_table(
                                    image
                                )
                            except Exception:
                                tb = traceback.format_exc()
                                traceback.print_exc()
                                ErrorMessageModalPopup(
                                    self.builder, _("Unable to process image {error}").format(error=tb)
                                )
                elif self.current_page == Page.IMAGE_EXPLORER_PARTITION_MOUNT:
                    self.has_prior_summary_page = True
                    self.display_welcome_page()
                else:
                    print("Unexpected page " + str(self.current_page))
            else:
                print("Unexpected mode " + str(self.mode))
            print(
                " Moving to mode="
                + str(self.mode)
                + " on page "
                + str(self.current_page)
            )
        except Exception:
            tb = traceback.format_exc()
            traceback.print_exc()
            ErrorMessageModalPopup(self.builder, tb)

    def prev_tab(self, button):
        try:
            print(
                "Currently mode="
                + str(self.mode)
                + " on page "
                + str(self.current_page)
            )
            if self.mode == Mode.BACKUP:
                if self.current_page == Page.WELCOME:
                    print("Previous backup summary page")
                    self.builder.get_object("mode_tabs").set_current_page(1)
                    self.builder.get_object("backup_tabs").set_current_page(8)
                    self.current_page = Page.BACKUP_SUMMARY_SCREEN
                    self.builder.get_object("button_back").set_sensitive(False)
                    self.builder.get_object("button_next").set_sensitive(True)
                elif self.current_page == Page.BACKUP_SOURCE_DRIVE_SELECTION:
                    self.current_page = Page.WELCOME
                    self.display_welcome_page()
                elif self.current_page == Page.BACKUP_SOURCE_PARTITION_SELECTION:
                    self.current_page = Page.BACKUP_SOURCE_DRIVE_SELECTION
                    self.builder.get_object("backup_tabs").set_current_page(0)
                elif self.current_page == Page.BACKUP_DESTINATION_LOCATION_SELECTION:
                    self.current_page = Page.BACKUP_SOURCE_PARTITION_SELECTION
                    self.builder.get_object("backup_tabs").set_current_page(1)
                elif self.current_page == Page.BACKUP_DESTINATION_FOLDER:
                    self.current_page = Page.BACKUP_DESTINATION_LOCATION_SELECTION
                    self.builder.get_object("backup_tabs").set_current_page(2)
                elif self.current_page == Page.BACKUP_IMAGE_NAME_SELECTION:
                    self.current_page = Page.BACKUP_DESTINATION_FOLDER
                    self.builder.get_object("backup_tabs").set_current_page(3)
                elif self.current_page == Page.BACKUP_COMPRESSION_CUSTOMIZATION:
                    self.current_page = Page.BACKUP_IMAGE_NAME_SELECTION
                    self.builder.get_object("backup_tabs").set_current_page(4)
                elif self.current_page == Page.BACKUP_CONFIRM_CONFIGURATION:
                    self._stop_free_space_check()
                    self.current_page = Page.BACKUP_COMPRESSION_CUSTOMIZATION
                    self.builder.get_object("backup_tabs").set_current_page(5)
                elif self.current_page == Page.BACKUP_PROGRESS:
                    self.current_page = Page.BACKUP_CONFIRM_CONFIGURATION
                    self.builder.get_object("backup_tabs").set_current_page(6)
                elif self.current_page == Page.BACKUP_SUMMARY_SCREEN:
                    self.current_page = Page.BACKUP_PROGRESS
                    self.builder.get_object("backup_tabs").set_current_page(7)
                else:
                    print("Unexpected page " + str(self.current_page))
            elif self.mode == Mode.RESTORE:
                if self.current_page == Page.WELCOME:
                    print("Previous restore summary page")
                    self.builder.get_object("mode_tabs").set_current_page(2)
                    self.builder.get_object("restore_tabs").set_current_page(6)
                    self.current_page = Page.RESTORE_SUMMARY_SCREEN
                    self.builder.get_object("button_back").set_sensitive(False)
                    self.builder.get_object("button_next").set_sensitive(True)
                elif self.current_page == Page.RESTORE_SOURCE_LOCATION_SELECTION:
                    self.current_page = Page.WELCOME
                    self.display_welcome_page()
                elif self.current_page == Page.BACKUP_SOURCE_PARTITION_SELECTION:
                    self.builder.get_object("mode_tabs").set_current_page(0)
                elif self.current_page == Page.RESTORE_SOURCE_IMAGE_SELECTION:
                    self.current_page = Page.RESTORE_SOURCE_LOCATION_SELECTION
                    self.builder.get_object("restore_tabs").set_current_page(0)
                elif self.current_page == Page.RESTORE_DESTINATION_DRIVE_SELECTION:
                    self.current_page = Page.RESTORE_SOURCE_IMAGE_SELECTION
                    self.builder.get_object("restore_tabs").set_current_page(1)
                elif self.current_page == Page.RESTORE_DESTINATION_PARTITION_SELECTION:
                    self.current_page = Page.RESTORE_DESTINATION_DRIVE_SELECTION
                    self.builder.get_object("restore_tabs").set_current_page(2)
                elif self.current_page == Page.RESTORE_CONFIRM_CONFIGURATION:
                    self.current_page = Page.RESTORE_DESTINATION_PARTITION_SELECTION
                    self.builder.get_object("restore_tabs").set_current_page(3)
                elif self.current_page == Page.RESTORE_PROGRESS:
                    self.current_page = Page.RESTORE_CONFIRM_CONFIGURATION
                    self.builder.get_object("restore_tabs").set_current_page(4)
                elif self.current_page == Page.RESTORE_SUMMARY_SCREEN:
                    self.current_page = Page.RESTORE_PROGRESS
                    self.builder.get_object("restore_tabs").set_current_page(5)
                else:
                    print("Unexpected page " + str(self.current_page))
            elif self.mode == Mode.VERIFY:
                if self.current_page == Page.WELCOME:
                    print("Previous verify summary page")
                    self.builder.get_object("mode_tabs").set_current_page(3)
                    self.current_page = Page.VERIFY_SUMMARY_SCREEN
                    self.builder.get_object("verify_tabs").set_current_page(3)
                    self.builder.get_object("button_back").set_sensitive(True)
                    self.builder.get_object("button_next").set_sensitive(True)
                elif self.current_page == Page.VERIFY_SOURCE_LOCATION_SELECTION:
                    self.current_page = Page.WELCOME
                    self.display_welcome_page()
                elif self.current_page == Page.VERIFY_SOURCE_IMAGE_SELECTION:
                    self.current_page = Page.VERIFY_SOURCE_LOCATION_SELECTION
                    self.builder.get_object("verify_tabs").set_current_page(0)
                elif self.current_page == Page.VERIFY_PROGRESS:
                    self.current_page = Page.VERIFY_SOURCE_IMAGE_SELECTION
                    self.builder.get_object("verify_tabs").set_current_page(1)
                elif self.current_page == Page.VERIFY_SUMMARY_SCREEN:
                    self.current_page = Page.VERIFY_SOURCE_IMAGE_SELECTION
                    self.builder.get_object("verify_tabs").set_current_page(1)
                else:
                    print("Unexpected page " + str(self.current_page))
            elif self.mode == Mode.CLONE:
                if self.current_page == Page.WELCOME:
                    print("Previous clone summary page")
                    self.builder.get_object("mode_tabs").set_current_page(4)
                    self.builder.get_object("clone_tabs").set_current_page(6)
                    self.current_page = Page.CLONE_SUMMARY_SCREEN
                    self.builder.get_object("button_back").set_sensitive(False)
                    self.builder.get_object("button_next").set_sensitive(True)
                elif self.current_page == Page.CLONE_INTRODUCTION:
                    self.current_page = Page.WELCOME
                    self.display_welcome_page()
                elif self.current_page == Page.CLONE_SOURCE_DRIVE_SELECTION:
                    self.current_page = Page.CLONE_INTRODUCTION
                    self.builder.get_object("clone_tabs").set_current_page(0)
                elif self.current_page == Page.CLONE_DESTINATION_DRIVE_SELECTION:
                    self.current_page = Page.CLONE_SOURCE_DRIVE_SELECTION
                    self.builder.get_object("clone_tabs").set_current_page(1)
                elif self.current_page == Page.CLONE_PARTITIONS_TO_CLONE_SELECTION:
                    self.current_page = Page.CLONE_DESTINATION_DRIVE_SELECTION
                    self.builder.get_object("clone_tabs").set_current_page(2)
                elif self.current_page == Page.CLONE_CONFIRM_CONFIGURATION:
                    self.current_page = Page.CLONE_PARTITIONS_TO_CLONE_SELECTION
                    self.builder.get_object("clone_tabs").set_current_page(3)
                elif self.current_page == Page.CLONE_PROGRESS:
                    self.current_page = Page.CLONE_CONFIRM_CONFIGURATION
                    self.builder.get_object("clone_tabs").set_current_page(4)
                elif self.current_page == Page.CLONE_SUMMARY_SCREEN:
                    self.current_page = Page.CLONE_PROGRESS
                    self.builder.get_object("clone_tabs").set_current_page(5)
                else:
                    print("Unexpected page " + str(self.current_page))
            elif self.mode == Mode.IMAGE_EXPLORER:
                if self.current_page == Page.WELCOME:
                    print("Previous image explorer summary page")
                    self.builder.get_object("mode_tabs").set_current_page(5)
                    self.current_page = Page.IMAGE_EXPLORER_PARTITION_MOUNT
                    self.builder.get_object("image_explorer_tabs").set_current_page(2)
                    self.builder.get_object("button_back").set_sensitive(True)
                    self.builder.get_object("button_next").set_sensitive(True)
                elif self.current_page == Page.IMAGE_EXPLORER_SOURCE_LOCATION_SELECTION:
                    self.current_page = Page.WELCOME
                    self.display_welcome_page()
                elif self.current_page == Page.IMAGE_EXPLORER_SOURCE_IMAGE_SELECTION:
                    self.current_page = Page.IMAGE_EXPLORER_SOURCE_LOCATION_SELECTION
                    self.builder.get_object("image_explorer_tabs").set_current_page(0)
                elif self.current_page == Page.IMAGE_EXPLORER_PARTITION_MOUNT:
                    self.current_page = Page.IMAGE_EXPLORER_SOURCE_IMAGE_SELECTION
                    self.builder.get_object("image_explorer_tabs").set_current_page(1)
                else:
                    print("Unexpected page " + str(self.current_page))
            else:
                print("Unexpected mode " + str(self.mode))
            print(
                "Moving to mode="
                + str(self.mode)
                + " on page "
                + str(self.current_page)
            )
        except Exception:
            tb = traceback.format_exc()
            traceback.print_exc()
            ErrorMessageModalPopup(self.builder, tb)

    def _post_mount_callback(self, is_success, error_message, mounted_path=None):
        if not is_success or mounted_path is None:
            ErrorMessageModalPopup(self.builder, error_message)
        else:
            if self.mode == Mode.BACKUP:
                self.current_page = Page.BACKUP_DESTINATION_FOLDER
                self.builder.get_object("backup_tabs").set_current_page(3)
                self.selected_image_folder(mounted_path, False)
            elif self.mode == Mode.RESTORE:
                self.current_page = Page.RESTORE_SOURCE_IMAGE_SELECTION
                self.builder.get_object("restore_tabs").set_current_page(1)
                self.selected_image_folder(mounted_path, True)
            elif self.mode == Mode.VERIFY:
                self.current_page = Page.VERIFY_SOURCE_IMAGE_SELECTION
                self.builder.get_object("verify_tabs").set_current_page(1)
                self.selected_image_folder(mounted_path, True)
            elif self.mode == Mode.IMAGE_EXPLORER:
                self.current_page = Page.IMAGE_EXPLORER_SOURCE_IMAGE_SELECTION
                self.builder.get_object("image_explorer_tabs").set_current_page(1)
                self.selected_image_folder(mounted_path, True)

    # Called via AreYouSure prompt
    def _restore_confirmation_callback(self, is_affirmative):
        if is_affirmative:
            self.current_page = Page.RESTORE_PROGRESS
            self.builder.get_object("restore_tabs").set_current_page(5)
            is_rescue = self.get_rescue_state()
            if not isinstance(self.selected_image, QemuImage):
                self.restore_manager.ui_manager.update_progress_bar(fraction=0)
                self.restore_manager.start_restore(
                    self.selected_image,
                    self.restore_destination_drive,
                    self.partitions_to_restore,
                    self.is_overwriting_partition_table,
                    is_rescue,
                    self._on_operation_completed_callback,
                )
            else:
                self.restore_manager.ui_manager.update_progress_bar(fraction=0)
                self.clone_manager.start_clone(
                    image=self.selected_image,
                    clone_destination_drive=self.restore_destination_drive,
                    clone_mapping_dict=self.partitions_to_restore,
                    drive_state=self.drive_query.drive_state,
                    is_overwriting_partition_table=self.is_overwriting_partition_table,
                    is_rescue=is_rescue,
                    completed_callback=self._on_operation_completed_callback,
                )
            # Display the Patreon call-to-action.
            self.set_patreon_call_to_action_visible(True)
        else:
            self.builder.get_object("button_back").set_sensitive(True)
            self.builder.get_object("button_next").set_sensitive(True)

    def _clone_confirmation_callback(self, is_affirmative):
        if is_affirmative:
            self.current_page = Page.CLONE_PROGRESS
            self.builder.get_object("clone_tabs").set_current_page(5)
            is_rescue = self.get_rescue_state()
            self.clone_manager.start_clone(
                image=self.source_drive_metadata_only_image,
                clone_destination_drive=self.clone_destination_drive,
                clone_mapping_dict=self.partitions_to_clone,
                drive_state=self.drive_query.drive_state,
                is_overwriting_partition_table=self.is_overwriting_partition_table,
                is_rescue=is_rescue,
                completed_callback=self._on_operation_completed_callback,
            )
            # Display the Patreon call-to-action.
            self.set_patreon_call_to_action_visible(True)
        else:
            self.builder.get_object("button_back").set_sensitive(True)
            self.builder.get_object("button_next").set_sensitive(True)

    def _on_operation_completed_callback(self, is_success):
        mode_names = {
            Mode.BACKUP: "backup",
            Mode.RESTORE: "restore",
            Mode.VERIFY: "verify",
            Mode.CLONE: "clone",
        }
        badge = (getattr(self, "_summary_status_icons", None) or {}).get(
            mode_names.get(self.mode, "")
        )
        if badge is not None:
            if not is_success:
                badge.set_status("failure")
            elif self.mode == Mode.BACKUP and (
                getattr(self.backup_manager, "failed_partition_count", 0) > 0
                or getattr(self.backup_manager, "at_least_one_non_fatal_error", False)
            ):
                badge.set_status("partial")
            else:
                badge.set_status("success")
        if is_success:
            self.set_support_information_linkbutton_visible(False)
            self.set_patreon_call_to_action_visible(True)
        else:
            self.set_support_information_linkbutton_visible(True)
            self.set_patreon_call_to_action_visible(False)
        self.next_tab(None)

    def row_activated_next_tab(self, treeview, path, view_column):
        # Callback for double click (row-activate).
        self.next_tab(None)
        # Not using index = path.get_indices()[0], as the next button could also be used not double-click.

    def backup_drive_toggled(self, cellrendertoggle, path):
        print("Backup drive toggled: " + str(path))
        iterator = self.drive_list_store.get_iter(path)
        state = self.drive_list_store.get(iterator, 6)[0]
        self.drive_list_store.set_value(iterator, 6, not state)

    def row_activated_backup_drive_toggle(self, treeview, path, view_column):
        # If the user double-clicked directly on the checkbox column, the
        # CellRendererToggle 'toggled' signal already handled it; avoid toggling twice.
        if view_column is not None and any(
            isinstance(cell, Gtk.CellRendererToggle) for cell in view_column.get_cells()
        ):
            return
        iterator = self.drive_list_store.get_iter(path)
        state = self.drive_list_store.get(iterator, 6)[0]
        self.drive_list_store.set_value(iterator, 6, not state)

    def save_partition_toggled(self, cellrendertoggle, path):
        print("Backup partition oggled: " + str(path))
        iterator = self.save_partition_list_store.get_iter(path)
        # Get the first column
        state = self.save_partition_list_store.get(iterator, 1)[0]
        # invert toggle
        self.save_partition_list_store.set_value(iterator, 1, not state)

    # Callback for double click (row-activate) on backup mode partitions to backup toggle
    # TODO: Directly call save_partition_toggled from above, to reduce duplication
    def row_activated_backup_partition_toggle(self, treeview, path, view_column):
        list_store, iters = self.get_rows("backup_partitions_treeselection")
        state = list_store.get(iters[0], 1)[0]
        list_store.set_value(iters[0], 1, not state)

    def exit_app(self):
        print("Exiting Rescuezilla.")
        try:
            returncode, failed_message = ImageExplorerManager._do_unmount(
                IMAGE_EXPLORER_DIR, is_deassociate_qemu_nbd_device=False
            )
            if not returncode:
                print(failed_message)

            returncode, failed_message = ImageExplorerManager._do_unmount(
                RESCUEZILLA_MOUNT_TMP_DIR, is_deassociate_qemu_nbd_device=False
            )
            if not returncode:
                print(failed_message)

            # Launch subprocess to unmount target directory. Subprocess is detached so it doesn't block Rescuezilla's
            # shutdown.
            subprocess.Popen(["umount", MOUNT_DIR])
        except Exception:
            traceback.format_exc()
            traceback.print_exc()
        Gtk.main_quit()

    def _cancel_current_operations(self, is_affirmative):
        if is_affirmative:
            with self.requested_shutdown_lock:
                self.requested_shutdown = True
            print("Cancelling current operations.")
            if self.image_folder_query.is_image_folder_query_in_progress():
                self.image_folder_query.cancel_image_folder_query()
            self._cancel_backup_set_fast_scan()
            if self.clone_manager.is_clone_in_progress():
                self.clone_manager.cancel_clone()
            if self.restore_manager.is_restore_in_progress():
                self.restore_manager.cancel_restore()
            if self.backup_manager.is_backup_in_progress():
                self.backup_manager.cancel_backup()
            if self.verify_manager.is_verify_in_progress():
                self.verify_manager.cancel_verify()
            if self.image_explorer_manager.is_image_explorer_in_progress():
                self.image_explorer_manager.cancel_image_explorer()

    # Main window receives close signal
    def main_window_delete_event(self, widget, event):
        print("Received Rescuezilla shutdown request")
        has_already_requested_shutdown = False
        with self.requested_shutdown_lock:
            has_already_requested_shutdown = self.requested_shutdown

        if not has_already_requested_shutdown and (
            self.backup_manager.is_backup_in_progress()
            or self.restore_manager.is_restore_in_progress()
            or self.verify_manager.is_verify_in_progress()
            or self.clone_manager.is_clone_in_progress()
        ):
            print("An operation is in progress. Do you wish to cancel?")
            AreYouSureModalPopup(
                self.builder,
                _("An operation is in progress. Do you wish to cancel?"),
                self._cancel_current_operations,
            )
        else:
            self.exit_app()
        # Return True to prevent the window closing from this signal, and instead rely on the dialog box callback.
        # ("True to stop other handlers from being invoked for the event. False to propagate the event further.")
        return True

    def initialize_smb_cifs_version_selection_combobox(self, mode):
        """
        Configure SMB/CIFS network drop-down.
        """
        # Create a new model
        # For some reason, trying to reuse an associated model of combobox doesn't work.
        network_share_protocol_version_list = Gtk.ListStore(str, str)
        # Descriptions adapted from: https://manpages.ubuntu.com/manpages/focal/man8/mount.cifs.8.html
        network_share_protocol_version_list.append(
            [
                "default",
                _("default (Negotiate highest SMB2+ supported by client and server)"),
            ]
        )
        network_share_protocol_version_list.append(
            ["1.0", _("1.0 (The classic CIFS/SMBv1 protocol)")]
        )
        network_share_protocol_version_list.append(
            ["2.0", _("2.0 (Introduced in Vista SP1, Windows Server 2008)")]
        )
        network_share_protocol_version_list.append(
            ["2.1", _("2.1 (Introduced in Windows 7, Windows Server 2008R2)")]
        )
        network_share_protocol_version_list.append(
            ["3", _("3 (The SMBv3.0 protocol version and above)")]
        )
        network_share_protocol_version_list.append(
            ["3.0", _("3.0 (Introduced in Windows 8, Windows Server 2012)")]
        )
        network_share_protocol_version_list.append(
            ["3.0.2", _("3.0.2 (Introduced in Windows 8.1, Windows Server 2012R2)")]
        )
        network_share_protocol_version_list.append(
            ["3.1.1", _("3.1.1 (Introduced in Windows 10, Windows Server 2016)")]
        )
        self.network_protocol_widget_dict["network_version_combobox"][mode].set_model(
            network_share_protocol_version_list
        )
        # Initialize the network version dropdown menu
        self.network_protocol_widget_dict["network_version_combobox"][mode].set_active(
            0
        )

    def initialize_nfs_version_selection_combobox(self, mode):
        """
        Configure SMB/CIFS network drop-down.
        """
        # Create a new model
        # For some reason, trying to reuse an associated model of combobox doesn't work.
        network_share_protocol_version_list = Gtk.ListStore(str, str)
        network_share_protocol_version_list.append(
            [
                "unspecified",
                _(
                    "Unspecified (Tries NFS v4.2 first, then negotiates with server down until finds a supported version)"
                ),
            ]
        )
        network_share_protocol_version_list.append(["3", _("NFSv3")])
        network_share_protocol_version_list.append(["4", _("NFSv4")])
        self.network_protocol_widget_dict["network_version_combobox"][mode].set_model(
            network_share_protocol_version_list
        )
        # Initialize the network version dropdown menu
        self.network_protocol_widget_dict["network_version_combobox"][mode].set_active(
            0
        )

    def network_protocol_combobox_changed(self, combobox):
        # Shows and hides certain fields depending on the protocol.
        # Shows different label text depending on the protocol (eg, "Remote path" for SSH and "Exported path" for NFS).
        # Also whether a field is displayed depends on the network protocol.
        network_protocol_key = Utility.get_combobox_key(combobox)
        if network_protocol_key == "SMB":
            for mode in NETWORK_UI_WIDGET_MODES:
                self.initialize_smb_cifs_version_selection_combobox(mode)
                self.network_protocol_widget_dict["network_server_label"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_server_label"][
                    mode
                ].set_text(_("{label}:").format(label=_("Share location (UNC path)")) + " ")
                self.network_protocol_widget_dict["network_server"][mode].set_visible(
                    True
                )
                self.network_protocol_widget_dict["network_username_label"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_username_label"][
                    mode
                ].set_text(_("Username"))
                self.network_protocol_widget_dict["network_username"][mode].set_visible(
                    True
                )
                self.network_protocol_widget_dict["network_remote_path_label"][
                    mode
                ].set_visible(False)
                self.network_protocol_widget_dict["network_remote_path"][
                    mode
                ].set_visible(False)
                self.network_protocol_widget_dict["network_password_label"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_password_label"][
                    mode
                ].set_text(_("Password"))
                self.network_protocol_widget_dict["network_password"][mode].set_visible(
                    True
                )
                self.network_protocol_widget_dict["network_domain_label"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_domain_label"][
                    mode
                ].set_text(_("Domain"))
                self.network_protocol_widget_dict["network_domain"][mode].set_visible(
                    True
                )
                self.network_protocol_widget_dict["network_version_label"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_version_label"][
                    mode
                ].set_text(_("Version"))
                self.network_protocol_widget_dict["network_version_combobox"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_ssh_idfile_label"][
                    mode
                ].set_visible(False)
                self.network_protocol_widget_dict["network_ssh_idfile_box"][
                    mode
                ].set_visible(False)
                self.network_protocol_widget_dict["network_port_label"][
                    mode
                ].set_visible(False)
                self.network_protocol_widget_dict["network_port_label"][mode].set_text(
                    _("Port")
                )
                self.network_protocol_widget_dict["network_port"][mode].set_visible(
                    False
                )
        elif network_protocol_key == "SSH":
            for mode in NETWORK_UI_WIDGET_MODES:
                self.network_protocol_widget_dict["network_server_label"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_server_label"][
                    mode
                ].set_text(_("{label}:").format(label=_("Server")) + " ")
                self.network_protocol_widget_dict["network_server"][mode].set_visible(
                    True
                )
                self.network_protocol_widget_dict["network_username_label"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_username_label"][
                    mode
                ].set_text(_("{label}:").format(label=_("Username")) + " ")
                self.network_protocol_widget_dict["network_username"][mode].set_visible(
                    True
                )
                self.network_protocol_widget_dict["network_remote_path_label"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_remote_path_label"][
                    mode
                ].set_text(_("Remote path"))
                self.network_protocol_widget_dict["network_remote_path"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_password_label"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_password_label"][
                    mode
                ].set_text(_("Password"))
                self.network_protocol_widget_dict["network_password"][mode].set_visible(
                    True
                )
                self.network_protocol_widget_dict["network_domain_label"][
                    mode
                ].set_visible(False)
                self.network_protocol_widget_dict["network_domain"][mode].set_visible(
                    False
                )
                self.network_protocol_widget_dict["network_version_label"][
                    mode
                ].set_visible(False)
                self.network_protocol_widget_dict["network_version_combobox"][
                    mode
                ].set_visible(False)
                self.network_protocol_widget_dict["network_ssh_idfile_label"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_ssh_idfile_label"][
                    mode
                ].set_text(_("Identity File"))
                self.network_protocol_widget_dict["network_ssh_idfile_box"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_port_label"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_port_label"][mode].set_text(
                    _("Port")
                )
                self.network_protocol_widget_dict["network_port"][mode].set_visible(
                    True
                )
        elif network_protocol_key == "NFS":
            for mode in NETWORK_UI_WIDGET_MODES:
                self.initialize_nfs_version_selection_combobox(mode)
                self.network_protocol_widget_dict["network_server_label"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_server_label"][
                    mode
                ].set_text(_("{label}:").format(label=_("Server")) + " ")
                self.network_protocol_widget_dict["network_server"][mode].set_visible(
                    True
                )
                self.network_protocol_widget_dict["network_username_label"][
                    mode
                ].set_visible(False)
                self.network_protocol_widget_dict["network_username"][mode].set_visible(
                    False
                )
                self.network_protocol_widget_dict["network_remote_path_label"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_remote_path_label"][
                    mode
                ].set_text(_("{label}:").format(label=_("Exported path")) + " ")
                self.network_protocol_widget_dict["network_remote_path"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_password_label"][
                    mode
                ].set_visible(False)
                self.network_protocol_widget_dict["network_password"][mode].set_visible(
                    False
                )
                self.network_protocol_widget_dict["network_domain_label"][
                    mode
                ].set_visible(False)
                self.network_protocol_widget_dict["network_domain"][mode].set_visible(
                    False
                )
                self.network_protocol_widget_dict["network_version_label"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_version_label"][
                    mode
                ].set_text(_("Version"))
                self.network_protocol_widget_dict["network_version_combobox"][
                    mode
                ].set_visible(True)
                self.network_protocol_widget_dict["network_ssh_idfile_label"][
                    mode
                ].set_visible(False)
                self.network_protocol_widget_dict["network_ssh_idfile_box"][
                    mode
                ].set_visible(False)
                self.network_protocol_widget_dict["network_port_label"][
                    mode
                ].set_visible(False)
                self.network_protocol_widget_dict["network_port_label"][mode].set_text(
                    _("Port")
                )
                self.network_protocol_widget_dict["network_port"][mode].set_visible(
                    False
                )
        else:
            raise ValueError("Unknown network protocol")
        return

    def select_ssh_idfile(self, button):
        BrowseSelectionPopup(
            self.builder,
            callback=self.selected_ssh_idfile,
            default_directory="/",
            is_allow_selecting_folder_outside_mount=True,
            select_file=True,
        )
        return

    def selected_ssh_idfile(self, text, is_allow_selecting_folder_outside_mount):
        print("Received SSH ID file path" + text)
        for mode in NETWORK_UI_WIDGET_MODES:
            self.network_protocol_widget_dict["network_ssh_idfile"][mode].set_text(text)

    def compression_tool_changed(self, combobox):
        compression_level_scale = self.builder.get_object(
            "backup_step6_compression_level_scale"
        )
        # "The step size is used when the user clicks the gtk.Scrollbar arrows or moves gtk.Scale via the arrow keys.
        # The page size is used for example when moving via Page Up or Page Down keys."
        compression_level_scale.set_increments(step=1, page=5)

        compression_level_box = self.builder.get_object(
            "backup_step6_compression_level_selection_box"
        )
        tree_iter = combobox.get_active_iter()
        range = (0, 0)
        default_value = 0
        if tree_iter is not None:
            model = combobox.get_model()
            (compression_key,) = model[tree_iter][:1]
            if compression_key == "uncompressed":
                compression_level_box.set_visible(False)

            elif compression_key == "gzip":
                compression_level_box.set_visible(True)
                # Like gzip binary, the pigz multithreaded gzip arguments typically takes compression levels 1-9,
                # though pigz can actually take 0 (no compression) and 11 ("-11 gives a few percent better
                # compression at a severe cost in execution time").
                range = (0, 9)
                # Default compression for pigz is 6
                default_value = 6
            elif compression_key == "zstd":
                compression_level_box.set_visible(True)
                # As with zstd command-line utility, hiding high compression levels 20+ (maximum 22) by default as it
                # "a lot more memory. Note that decompression will also require more memory when using these levels"
                range = (1, 19)
                # Default compression for zstd is 3
                default_value = 3
            elif compression_key == "bzip2":
                compression_level_box.set_visible(True)
                range = (1, 9)
                # Default compression for bzip2 is 9
                default_value = 9

        compression_level_scale.clear_marks()
        compression_level_scale.set_range(range[0], range[1])
        compression_level_scale.set_value(default_value)
        compression_level_scale.add_mark(range[0], Gtk.PositionType.TOP, _("Fastest"))
        compression_level_scale.add_mark(range[1], Gtk.PositionType.TOP, _("Best"))
        return

    def get_compression_dict(self):
        compression_dict = {}

        compression_level_combobox = self.builder.get_object(
            "backup_step6_compression_format_combobox"
        )
        tree_iter = compression_level_combobox.get_active_iter()
        compression_key = ""
        if tree_iter is not None:
            model = compression_level_combobox.get_model()
            (compression_key,) = model[tree_iter][:1]

        if compression_key == "":
            raise ValueError("Compression not specified")

        compression_level_scale = self.builder.get_object(
            "backup_step6_compression_level_scale"
        )
        level = int(compression_level_scale.get_value())

        compression_dict = {"format": compression_key, "level": level}

        return compression_dict

    def get_rescue_state(self):
        return self.rescue_checkbutton_dict[self.mode].get_active()

    def rescue_toggle(self, toggle_button):
        self.rescue_warning_label_dict[self.mode].set_visible(
            toggle_button.get_active()
        )

    # GtkToggleButton handler for switching the image location selection between local folder, and network share.
    def image_location_toggle(self, toggle_button):
        is_local_active = self.network_protocol_widget_dict[
            "network_use_local_radiobutton"
        ][self.mode].get_active()
        for mode in NETWORK_UI_WIDGET_MODES:
            self.network_protocol_widget_dict["frame_local"][mode].set_visible(
                is_local_active
            )
            self.network_protocol_widget_dict["frame_network"][mode].set_visible(
                not is_local_active
            )
        return

    def handle_mount_local_or_remote(self):
        selected_partition_key = None
        partition_description = None
        if self.network_protocol_widget_dict["network_use_local_radiobutton"][
            self.mode
        ].get_active():
            list_store, iters = self.get_rows(
                self.mount_partition_selection_treeselection_id_dict[self.mode]
            )
            if len(iters) == 0:
                ErrorMessageModalPopup(self.builder, _("Please select drive to mount"))
            else:
                # Get first column (which is hidden/invisible) containing the drive shortdevname (eg, 'sda')
                selected_partition_key = list_store.get(iters[0], 0)[0]
                partition_description = list_store.get(iters[0], 3)[0]
                print("User selected partition: " + selected_partition_key)
                # Callback determines whether wizard proceeds
                MountLocalPath(
                    self.builder,
                    self._post_mount_callback,
                    selected_partition_key,
                    MOUNT_DIR,
                )
        else:
            partition_description = "network share"
            MountNetworkPath(
                self.builder,
                self._post_mount_callback,
                self.mode,
                self.network_protocol_widget_dict,
                MOUNT_DIR,
            )
        return selected_partition_key, partition_description

    def restore_partition_toggled(self, cell_render_toggle, path):
        iterator = self.partition_selection_list.get_iter(path)
        new_state = not self.partition_selection_list.get(iterator, 1)[0]
        self.backup_image.toggle_restore_of_row(iterator, new_state)

    # Same function for restore case, but with clear function name.
    # TODO: Rename the original function to remove need for this alias.
    def clone_partition_toggled(self, cell_render_toggle, path):
        self.restore_partition_toggled(cell_render_toggle, path)

    # Callback for double click (row-activate) on restore partition mapping toggle
    # TODO: Directly call restore_partition_toggled from above, to reduce duplication
    def row_activated_restore_partition_toggle(self, treeview, path, view_column):
        list_store, iters = self.get_rows(
            "restore_step4_image_partition_treeview_treeselection"
        )
        new_state = not list_store.get(iters[0], 1)[0]
        self.backup_image.toggle_restore_of_row(iters[0], new_state)

    # Callback for double click (row-activate) on restore partition mapping toggle
    # TODO: Directly call restore_partition_toggled from above, to reduce duplication
    def row_activated_clone_partition_toggle(self, treeview, path, view_column):
        list_store, iters = self.get_rows(
            "clone_step4_image_partition_treeview_treeselection"
        )
        new_state = not list_store.get(iters[0], 1)[0]
        self.backup_image.toggle_restore_of_row(iters[0], new_state)

    def destination_partition_node_changed(
        self, cell_renderer_combo, path, cell_render_combo_iter
    ):
        # Retrieve the selected string from the CellRendererCombo combo widget.
        cell_render_model = cell_renderer_combo.get_property("model")
        key = cell_render_model.get_value(cell_render_combo_iter, 0)
        enduser_friendly_string = cell_render_model.get_value(cell_render_combo_iter, 1)
        self.backup_image.change_combo_box(path, key, enduser_friendly_string)

    def overwrite_partition_table_toggle(self, toggle_button):
        self.backup_image.overwrite_partition_table_toggle(toggle_button.get_active())

    def show_hidden_devices_toggle(self, toggle_button):
        new_state = toggle_button.get_active()
        # Ensure all the similar toggle buttons in the application are consistent.
        # FIXME: Not ideal from an abstraction perspective
        self.builder.get_object("backup_step1_show_hidden_devices").set_active(
            new_state
        )
        self.builder.get_object("backup_step3_show_hidden_devices").set_active(
            new_state
        )
        self.builder.get_object("restore_step1_show_hidden_devices").set_active(
            new_state
        )
        self.builder.get_object("restore_step3_show_hidden_devices").set_active(
            new_state
        )
        self.builder.get_object("clone_step2_show_hidden_devices").set_active(new_state)
        self.builder.get_object("clone_step3_show_hidden_devices").set_active(new_state)
        self.drive_query.set_show_hidden_information(new_state)
        # Refresh the tables.
        # FIXME: Not ideal from an abstraction perspective
        if self.selected_drive_keys:
            self.drive_query.populate_partition_selection_table(
                self.selected_drive_keys
            )
            self.drive_query.populate_mount_partition_table(
                ignore_drive_keys=self.selected_drive_keys
            )
        elif self.selected_drive_key is not None:
            self.drive_query.populate_partition_selection_table(self.selected_drive_key)
            self.drive_query.populate_mount_partition_table(
                ignore_drive_key=self.selected_drive_key
            )
        self.drive_query.populate_drive_selection_table()

    def open_url_as_non_root(self, button):
        uri = button.get_uri()
        target_user = "ubuntu"
        is_success, failed_message = Utility.open_url_as_user(target_user, uri)
        if not is_success:
            ErrorMessageModalPopup.display_nonfatal_warning_message(
                self.builder, failed_message
            )

    def select_image_folder(self, button):
        BrowseSelectionPopup(
            self.builder,
            callback=self.selected_image_folder,
            default_directory=MOUNT_DIR,
            is_allow_selecting_folder_outside_mount=True,
        )
        return

    def select_image_explorer_image_folder(self, button):
        BrowseSelectionPopup(
            self.builder,
            callback=self.selected_image_folder,
            default_directory="/",
            is_allow_selecting_folder_outside_mount=True,
        )
        return

    def selected_image_folder(self, text, is_allow_selecting_folder_outside_mount):
        print("Received path " + text)
        if not is_allow_selecting_folder_outside_mount and MOUNT_DIR not in text:
            ErrorMessageModalPopup(
                self.builder,
                _("You must select a folder inside {location}").format(
                    location=MOUNT_DIR
                )
                + "\n"
                + _("Please select a different folder."),
            )
        else:
            if self.mode == Mode.BACKUP:
                self._start_backup_set_fast_scan(text)
            else:
                self.image_folder_query.query_folder(text)

    # ------------------------------------------------------------------
    # SeekZilla v2.3: Recovery Point panels (Restore / Verify / Image
    # Explorer Step 2). Built programmatically below each Step 2 image table
    # (no Glade edits); hidden unless exactly one multi-point backup-set
    # folder is selected (Verify: also for a multi-folder selection).
    # ------------------------------------------------------------------

    def _recovery_point_panel_specs(self):
        return [
            (
                Mode.RESTORE,
                {
                    "page": "restore_step2_vbox1",
                    "frame": "restore_step2_frame",
                    "container": "restore_step2_content_vbox",
                    "after": "restore_step2_scrolledwindow",
                    "treeselection": "restore_image_selection_treeselection",
                    "labels": ("restore_step2_text", "restore_step2_text1"),
                    "title": _("Recovery Point (Point-in-Time Restore)"),
                },
            ),
            (
                Mode.VERIFY,
                {
                    "page": "verify_step2_vbox1",
                    "frame": "verify_step2_frame",
                    "container": "verify_step2_content_vbox",
                    "after": "verify_step2_scrolledwindow",
                    "treeselection": "verify_image_selection_treeselection",
                    "labels": (
                        "verify_step2_text",
                        "verify_step2_text1",
                        "verify_step2_start_verification_label",
                    ),
                    "title": _("Recovery Points (Verify)"),
                },
            ),
            (
                Mode.IMAGE_EXPLORER,
                {
                    "page": "image_explorer_step2_vbox1",
                    "frame": "image_explorer_step2_frame",
                    "container": "image_explorer_step2_content_vbox",
                    "after": "image_explorer_step2_scrolledwindow",
                    "treeselection": "image_explorer_image_selection_treeselection",
                    "labels": ("image_explorer_step2_text", "image_explorer_step2_text1"),
                    "title": _("Recovery Point (Image Explorer)"),
                },
            ),
        ]

    def _init_recovery_point_panels(self):
        self.rp_panels = {}
        self.selected_recovery_point = None
        self._rp_rebuilding = False
        for mode, spec in self._recovery_point_panel_specs():
            try:
                panel = self._build_recovery_point_panel(mode, spec)
            except Exception:
                traceback.print_exc()
                panel = None
            if panel is not None:
                self.rp_panels[mode] = panel

    def _build_recovery_point_panel(self, mode, spec):
        container = self._get_builder_object(spec["container"])
        if container is None or not hasattr(container, "pack_start"):
            return None
        esc = GObject.markup_escape_text
        frame = Gtk.Frame()
        title = Gtk.Label()
        title.set_markup("<b>" + esc(spec["title"]) + "</b>")
        frame.set_label_widget(title)
        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        vbox.set_border_width(6)

        intro = Gtk.Label()
        intro.set_xalign(0.0)
        intro.set_line_wrap(True)
        intro.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        vbox.pack_start(intro, False, False, 0)

        scope_box = None
        scope_radios = collections.OrderedDict()
        if mode == Mode.VERIFY:
            scope_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
            radio_all = Gtk.RadioButton.new_with_label_from_widget(
                None, _("Verify all recovery points in this folder (default)")
            )
            radio_one = Gtk.RadioButton.new_with_label_from_widget(
                radio_all, _("Verify only the selected recovery point")
            )
            scope_box.pack_start(radio_all, False, False, 0)
            scope_box.pack_start(radio_one, False, False, 0)
            scope_radios["all"] = radio_all
            scope_radios["one"] = radio_one
            radio_all.connect("toggled", self._on_recovery_point_scope_toggled, mode, "all")
            radio_one.connect("toggled", self._on_recovery_point_scope_toggled, mode, "one")
            vbox.pack_start(scope_box, False, False, 0)

        rp_timeline_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        rp_timeline_box.set_border_width(2)
        rp_timeline_scrolled = Gtk.ScrolledWindow()
        rp_timeline_scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        rp_timeline_scrolled.set_shadow_type(Gtk.ShadowType.NONE)
        rp_timeline_scrolled.set_min_content_height(64)
        rp_timeline_scrolled.set_max_content_height(132)
        rp_timeline_scrolled.set_propagate_natural_height(True)
        rp_timeline_scrolled.set_no_show_all(True)
        rp_timeline_scrolled.add(rp_timeline_box)
        vbox.pack_start(rp_timeline_scrolled, False, False, 2)

        rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        rows_box.set_border_width(4)
        viewport = Gtk.Viewport()
        viewport.set_shadow_type(Gtk.ShadowType.NONE)
        viewport.add(rows_box)
        scrolled = Gtk.ScrolledWindow()
        # Never a horizontal scrollbar: the Base / Folder / Notes columns are
        # ellipsized (full text in their tooltips) and share the free width.
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_shadow_type(Gtk.ShadowType.IN)
        # Up to ~6 points visible; longer timelines scroll inside the panel.
        scrolled.set_min_content_height(112)
        scrolled.set_max_content_height(180)
        scrolled.set_propagate_natural_height(True)
        scrolled.set_overlay_scrolling(False)
        scrolled.add(viewport)
        # Column headers sit ABOVE the scrolled list (never scrolled away);
        # one horizontal size group per column keeps them aligned with the rows.
        header_grid, size_groups = self._build_recovery_point_headers()
        vbox.pack_start(header_grid, False, False, 0)
        vbox.pack_start(scrolled, False, False, 0)

        hint = Gtk.Label()
        hint.set_xalign(0.0)
        hint.set_line_wrap(True)
        hint.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        vbox.pack_start(hint, False, False, 0)

        frame.add(vbox)
        frame.set_margin_start(30)
        frame.set_margin_end(30)
        frame.set_margin_bottom(6)
        container.pack_start(frame, False, False, 0)
        anchor = self._get_builder_object(spec["after"])
        children = container.get_children()
        if anchor is not None and anchor in children:
            container.reorder_child(frame, children.index(anchor) + 1)
        vbox.show_all()
        frame.set_no_show_all(True)
        frame.set_visible(False)

        panel = {
            "mode": mode,
            "spec": spec,
            "frame": frame,
            "title": title,
            "intro": intro,
            "scope_box": scope_box,
            "scope_radios": scope_radios,
            "scope": "all",
            "timeline_scrolled": rp_timeline_scrolled,
            "timeline_box": rp_timeline_box,
            "timeline_nodes": collections.OrderedDict(),
            "timeline_buses": [],
            "scrolled": scrolled,
            "rows_box": rows_box,
            "header_grid": header_grid,
            "size_groups": size_groups,
            "hint": hint,
            "radios": collections.OrderedDict(),
            "root_key": None,
            "root_keys": [],
            "points": [],
            "selected_key": None,
            "label_padding": {},
        }
        treeselection = self._get_builder_object(spec["treeselection"])
        if treeselection is not None and hasattr(treeselection, "connect"):
            treeselection.connect(
                "changed", lambda _sel, m=mode: self.refresh_recovery_point_panel(m)
            )
        self._init_recovery_point_fit(panel)
        # Keep the selected point visible whenever the list's page size or
        # content height changes (first display, the 720p fit shrinking the
        # list, a window resize). Real GTK only.
        if hasattr(scrolled, "get_vadjustment"):
            try:
                scrolled.get_vadjustment().connect(
                    "changed", lambda _adj, m=mode: self._queue_recovery_point_scroll(m)
                )
            except Exception:
                traceback.print_exc()
        return panel

    def _build_recovery_point_headers(self):
        """(header Gtk.Grid, [Gtk.SizeGroup per column]) of a recovery point panel.

        The headers are not inside the scrolled list, so scrolling to the
        selected point can never hide them. Each column's header and cells share
        a horizontal size group, and the header grid is kept exactly as wide as
        the rows grid (see _sync_recovery_point_header), so the columns line up.
        """
        esc = GObject.markup_escape_text
        header = Gtk.Grid()
        header.set_column_spacing(12)
        # rows_box border (4) + the ScrolledWindow's IN shadow (1)
        header.set_margin_start(5)
        headers = (
            _("Point in time"), _("Type"), _("Base"), _("Data"), _("Folder"), _("Notes"),
        )
        groups = []
        has_groups = hasattr(Gtk, "SizeGroup") and hasattr(Gtk, "SizeGroupMode")
        for col, text in enumerate(headers):
            head = Gtk.Label()
            head.set_markup("<small><b>" + esc(text) + "</b></small>")
            head.set_xalign(0.0)
            if col == 0:
                head.set_margin_start(24)
            if col in SEEKZILLA_RP_ELLIPSIZED_COLUMNS:
                head.set_ellipsize(Pango.EllipsizeMode.END)
            if col == 5:
                head.set_hexpand(True)
            header.attach(head, col, 0, 1, 1)
            group = None
            if has_groups:
                try:
                    group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
                    group.add_widget(head)
                except Exception:
                    traceback.print_exc()
                    group = None
            groups.append(group)
        return header, groups

    @staticmethod
    def _rp_size_group_add(panel, col, widget):
        groups = panel.get("size_groups") or []
        group = groups[col] if col < len(groups) else None
        if group is not None:
            try:
                group.add_widget(widget)
            except Exception:
                traceback.print_exc()

    def _queue_recovery_point_header_sync(self, mode, grid):
        panel = (getattr(self, "rp_panels", None) or {}).get(mode)
        if panel and not panel.get("header_sync_pending"):
            panel["header_sync_pending"] = True
            GLib.idle_add(self._sync_recovery_point_header, mode, grid)

    def _sync_recovery_point_header(self, mode, grid):
        """Make the header grid exactly as wide as the rows grid (real GTK only).

        The rows grid is narrower by the list's vertical scrollbar when it is
        shown; with the same width (and the same size groups) both grids give
        every column the same width.
        """
        panel = (getattr(self, "rp_panels", None) or {}).get(mode)
        if not panel:
            return False
        panel["header_sync_pending"] = False
        header = panel.get("header_grid")
        try:
            rows_width = grid.get_allocated_width()
            header_width = header.get_allocated_width()
            if rows_width <= 1 or header_width <= 1 or not grid.get_mapped():
                return False
            margin_end = max(0, header_width + header.get_margin_end() - rows_width)
            if abs(margin_end - header.get_margin_end()) > 1:
                header.set_margin_end(margin_end)
        except Exception:
            traceback.print_exc()
        return False

    def _init_recovery_point_fit(self, panel):
        """Keep the Step 2 table AND the panel inside the visible viewport (1280x720).

        The wizard pages sit in one vertically scrolling viewport whose height is
        the tallest page of every mode (Restore Step 4 / Clone need ~520 px), and
        the Step 2 image table expands into all of it, so at 720p the panel would
        start below the fold. While the panel is visible the Step 2 frame and its
        table stop expanding and get heights that fit the visible part; when it is
        hidden the Glade packing is restored unchanged. Skipped without real GTK
        widgets (headless tests).
        """
        panel["fit"] = None
        panel["fit_pending"] = False
        spec = panel["spec"]
        main_vbox = self._get_builder_object("main_vbox")
        page = self._get_builder_object(spec["page"])
        frame = self._get_builder_object(spec["frame"])
        content = self._get_builder_object(spec["container"])
        table = self._get_builder_object(spec["after"])
        if None in (main_vbox, page, frame, content, table):
            return
        if not hasattr(main_vbox, "get_allocated_height"):
            return
        viewport = main_vbox.get_parent()
        main_scrolled = viewport.get_parent() if viewport is not None else None
        if main_scrolled is None or not hasattr(main_scrolled, "get_allocated_height"):
            return
        try:
            panel["fit"] = {
                "main_scrolled": main_scrolled,
                "page": page,
                "frame": frame,
                "content": content,
                "table": table,
                "frame_expand": page.child_get_property(frame, "expand"),
                "table_expand": content.child_get_property(table, "expand"),
                "table_min_content": table.get_min_content_height(),
                "list_min_content": panel["scrolled"].get_min_content_height(),
                "list_max_content": panel["scrolled"].get_max_content_height(),
                # (widget, margin side, original, compact value while the panel is shown)
                "margins": [
                    (content, "top", content.get_margin_top(), 4),
                    (content, "bottom", content.get_margin_bottom(), 4),
                    (frame, "bottom", frame.get_margin_bottom(), 4),
                ],
            }
            main_scrolled.connect("size-allocate", self._queue_recovery_point_fit, panel)
            page.connect("size-allocate", self._queue_recovery_point_fit, panel)
        except Exception:
            traceback.print_exc()
            panel["fit"] = None

    def _apply_recovery_point_layout(self, panel, visible):
        fit = panel.get("fit")
        if fit is None:
            return
        try:
            fit["page"].child_set_property(
                fit["frame"], "expand", False if visible else fit["frame_expand"]
            )
            fit["content"].child_set_property(
                fit["table"], "expand", False if visible else fit["table_expand"]
            )
            for widget, side, original, compact in fit["margins"]:
                getattr(widget, "set_margin_" + side)(compact if visible else original)
            if not visible:
                fit["table"].set_min_content_height(fit["table_min_content"])
                panel["scrolled"].set_max_content_height(fit["list_max_content"])
                panel["scrolled"].set_min_content_height(fit["list_min_content"])
        except Exception:
            traceback.print_exc()
        if visible:
            self._queue_recovery_point_fit(None, None, panel)

    def _queue_recovery_point_fit(self, _widget, _alloc, panel):
        if panel.get("fit") is not None and not panel.get("fit_pending"):
            panel["fit_pending"] = True
            GLib.idle_add(self._fit_recovery_point_panel, panel)

    def _fit_recovery_point_panel(self, panel):
        panel["fit_pending"] = False
        fit = panel.get("fit")
        if fit is None or not panel["frame"].get_visible():
            return False
        try:
            page, table, lst = fit["page"], fit["table"], panel["scrolled"]
            width = page.get_allocated_width()
            if not page.get_mapped() or width <= 1:
                return False
            banner = self._get_builder_object("banner_image_eventbox")
            banner_h = banner.get_allocated_height() if banner is not None else 0
            visible = fit["main_scrolled"].get_allocated_height() - banner_h - 6
            page_min = page.get_preferred_height_for_width(width)[0]
            table_cur = max(table.get_min_content_height(), 0)
            list_cur = max(lst.get_min_content_height(), 0)
            # Height of everything except the two scrollable content areas.
            others = page_min - table_cur - list_cur
            room = visible - others
            rows_natural = panel["rows_box"].get_preferred_height_for_width(
                max(1, lst.get_allocated_width())
            )[1]
            # Recovery points first (up to the configured maximum), the image
            # table keeps at least ~2-3 rows; below that both shrink to a floor.
            list_target = min(rows_natural, fit["list_max_content"], max(48, room - 88))
            table_target = max(52, room - list_target)
            if abs(list_target - list_cur) > 2:
                # GTK requires min <= max at every step.
                if list_target < list_cur:
                    lst.set_min_content_height(list_target)
                    lst.set_max_content_height(list_target)
                else:
                    lst.set_max_content_height(list_target)
                    lst.set_min_content_height(list_target)
            if abs(table_target - table_cur) > 2:
                table.set_min_content_height(table_target)
            # A short table must still show the selected backup-set row.
            sel = self._get_builder_object(panel["spec"]["treeselection"])
            if sel is not None and hasattr(sel, "get_tree_view"):
                _model, paths = sel.get_selected_rows()
                if paths:
                    sel.get_tree_view().scroll_to_cell(paths[0], None, False, 0.0, 0.0)
        except Exception:
            traceback.print_exc()
        return False

    def _get_selected_image_row_keys(self, treeselection_id):
        try:
            list_store, iters = self.get_rows(treeselection_id)
            return [list_store.get(it, 0)[0] for it in iters]
        except Exception:
            traceback.print_exc()
            return []

    def refresh_recovery_point_panels(self, preserve_selection=True):
        for mode in list((getattr(self, "rp_panels", None) or {}).keys()):
            self.refresh_recovery_point_panel(mode, preserve_selection=preserve_selection)

    def refresh_recovery_point_panel(self, mode, preserve_selection=True):
        """Show / rebuild / hide the panel of `mode` for its current Step 2 selection."""
        panel = (getattr(self, "rp_panels", None) or {}).get(mode)
        if panel is None:
            return
        ifq = getattr(self, "image_folder_query", None)
        root_keys = self._get_selected_image_row_keys(panel["spec"]["treeselection"])
        if len(root_keys) == 1:
            points = recovery_points_for_root(ifq, root_keys[0])
            if points:
                same_root = preserve_selection and panel["root_key"] == root_keys[0]
                keys = [p["key"] for p in points]
                selected = panel["selected_key"] if same_root else None
                if selected not in keys or not recovery_point_is_selectable(
                    find_recovery_point(points, selected)
                ):
                    selected = default_recovery_point_key(
                        points, prefer_full=(mode == Mode.IMAGE_EXPLORER)
                    )
                if not same_root:
                    panel["scope"] = "all"
                panel.update(
                    root_key=root_keys[0], root_keys=list(root_keys),
                    points=points, selected_key=selected,
                )
                self._rebuild_recovery_point_rows(mode)
                self._set_recovery_point_panel_visible(panel, True)
                return
        elif len(root_keys) > 1 and mode == Mode.VERIFY:
            multi = [k for k in root_keys if recovery_points_for_root(ifq, k)]
            if multi:
                panel.update(root_key=None, root_keys=list(root_keys), points=[],
                             selected_key=None, scope="all")
                self._rebuild_recovery_point_rows(mode)
                self._set_recovery_point_panel_visible(panel, True)
                return
        panel.update(root_key=None, root_keys=list(root_keys), points=[], selected_key=None,
                     scope="all")
        self._rebuild_recovery_point_rows(mode)
        self._set_recovery_point_panel_visible(panel, False)

    def _set_recovery_point_panel_visible(self, panel, visible):
        panel["frame"].set_visible(bool(visible))
        self._apply_recovery_point_layout(panel, bool(visible))
        # Step 2 labels keep their 20 px padding unless the panel needs the room
        # (1280x720): the legacy layout is then exactly as before.
        for name in panel["spec"].get("labels") or ():
            label = self._get_builder_object(name)
            if label is None or not hasattr(label, "set_padding"):
                continue
            try:
                original = panel["label_padding"].get(name)
                if original is None:
                    original = panel["label_padding"][name] = tuple(label.get_padding())
                label.set_padding(original[0], 4 if visible else original[1])
            except Exception:
                traceback.print_exc()

    def _rebuild_recovery_point_rows(self, mode):
        panel = self.rp_panels[mode]
        esc = GObject.markup_escape_text
        box = panel["rows_box"]
        for child in list(box.get_children()):
            box.remove(child)
            child.destroy()
        panel["radios"] = collections.OrderedDict()
        points = panel["points"]
        ifq = getattr(self, "image_folder_query", None)
        if not points:
            multi = [k for k in panel["root_keys"] if recovery_points_for_root(ifq, k)]
            if mode == Mode.VERIFY and len(panel["root_keys"]) > 1 and multi:
                total = len(expand_verify_image_keys(ifq, panel["root_keys"]))
                panel["intro"].set_text(
                    _(
                        "{folders} folders selected ({multi} with several recovery points): every recovery point inside each selected folder is verified ({total} images, oldest first)."
                    ).format(folders=len(panel["root_keys"]), multi=len(multi), total=total)
                )
                if panel["scope_box"] is not None:
                    panel["scope_box"].set_visible(False)
                if panel.get("timeline_scrolled") is not None:
                    panel["timeline_scrolled"].set_visible(False)
                panel["scrolled"].set_visible(False)
                panel["header_grid"].set_visible(False)
                panel["hint"].set_visible(False)
            elif panel.get("timeline_scrolled") is not None:
                panel["timeline_scrolled"].set_visible(False)
            return
        intros = {
            Mode.RESTORE: _(
                "This backup-set folder contains {count} recovery points (newest first). Choose the point in time to restore:"
            ),
            Mode.VERIFY: _(
                "This backup-set folder contains {count} recovery points (newest first)."
            ),
            Mode.IMAGE_EXPLORER: _(
                "This backup-set folder contains {count} recovery points (newest first). Choose a Full point to mount:"
            ),
        }
        panel["intro"].set_text(intros[mode].format(count=len(points)))
        if panel["scope_box"] is not None:
            panel["scope_box"].set_visible(True)
        panel["scrolled"].set_visible(True)
        panel["header_grid"].set_visible(True)

        grid = Gtk.Grid()
        grid.set_column_spacing(12)
        grid.set_row_spacing(1)
        # "(latest)" marks the newest COMPLETE point (the Restore default),
        # never an interrupted one.
        panel["latest_key"] = recovery_point_latest_key(points)
        self._rp_rebuilding = True
        try:
            group = None
            for row, point in enumerate(points, start=1):
                time_text = str(point.get("display_time") or "?")
                radio = Gtk.RadioButton.new_with_label_from_widget(group, time_text)
                group = group or radio
                child = radio.get_child() if hasattr(radio, "get_child") else None
                if child is not None and hasattr(child, "set_markup"):
                    child.set_markup(
                        "<b>" + esc(time_text) + "</b>"
                        + (
                            " <small>(" + esc(_("latest")) + ")</small>"
                            if point.get("key") == panel["latest_key"]
                            else ""
                        )
                    )
                tooltip = point.get("dir") or ""
                if not recovery_point_is_complete(point):
                    tooltip += "\n" + _("Incomplete: {reason}").format(
                        reason=point.get("incomplete_reason") or "?"
                    )
                radio.set_tooltip_text(tooltip)
                # An incomplete differential point cannot be rebuilt at all.
                radio.set_sensitive(recovery_point_is_selectable(point))
                size = recovery_point_data_bytes(point.get("dir"))
                cells = [
                    recovery_point_kind_tag(point),
                    recovery_point_base_text(point) or "—",
                    (Utility.human_readable_filesize(size) if size is not None else "?"),
                    recovery_point_folder_cell_text(point),
                    point.get("notes") or "",
                ]
                grid.attach(radio, 0, row, 1, 1)
                self._rp_size_group_add(panel, 0, radio)
                for col, text in enumerate(cells, start=1):
                    cell = Gtk.Label()
                    cell.set_tooltip_text(point.get("dir") or text if col == 4 else text)
                    if (col == 2 and point.get("base_missing")) or (
                        col == 1 and not recovery_point_is_complete(point)
                    ):
                        cell.set_markup("<b>" + esc(text) + "</b>")
                    else:
                        cell.set_text(text)
                    cell.set_xalign(0.0)
                    # Base / Folder / Notes give way first on narrow windows or
                    # wide fonts (Live ISO): ellipsized, never wider than the panel.
                    if col in SEEKZILLA_RP_ELLIPSIZED_COLUMNS:
                        min_chars, mode_name = SEEKZILLA_RP_ELLIPSIZED_COLUMNS[col]
                        cell.set_ellipsize(getattr(Pango.EllipsizeMode, mode_name))
                        cell.set_width_chars(min_chars)
                    if col == 5:
                        cell.set_hexpand(True)
                    attach_widget = cell
                    ui_mod = globals().get("ui_visuals")
                    if col == 1 and ui_mod is not None:
                        if not recovery_point_is_complete(point):
                            icon_kind = "warning"
                        elif point.get("kind") == "diff":
                            icon_kind = "point_diff"
                        elif point.get("kind") == "root_full":
                            icon_kind = "point_initial"
                        else:
                            icon_kind = "point_full"
                        rp_icon = ui_mod.make_inline_icon(icon_kind, 16)
                        if rp_icon is not None:
                            cell_box = Gtk.Box(
                                orientation=Gtk.Orientation.HORIZONTAL, spacing=4
                            )
                            cell_box.pack_start(rp_icon, False, False, 0)
                            cell_box.pack_start(cell, False, False, 0)
                            attach_widget = cell_box
                    grid.attach(attach_widget, col, row, 1, 1)
                    self._rp_size_group_add(panel, col, attach_widget)
                panel["radios"][point["key"]] = radio
                radio.connect("toggled", self._on_recovery_point_toggled, mode, point["key"])
            selected = panel["radios"].get(panel["selected_key"])
            if selected is not None:
                selected.set_active(True)
            scope_radio = (panel["scope_radios"] or {}).get(panel["scope"])
            if scope_radio is not None:
                scope_radio.set_active(True)
        finally:
            self._rp_rebuilding = False
        box.pack_start(grid, False, False, 0)
        grid.show_all()
        self._rebuild_recovery_point_timeline(mode)
        self._update_recovery_point_hint(mode)
        # The new rows are not allocated yet: scroll once they are (and again
        # after every later allocation, e.g. a window resize).
        if hasattr(grid, "get_allocated_height"):
            try:
                grid.connect("size-allocate", lambda *_a, m=mode: self._queue_recovery_point_scroll(m))
                grid.connect(
                    "size-allocate",
                    lambda g, _alloc, m=mode: self._queue_recovery_point_header_sync(m, g),
                )
            except Exception:
                traceback.print_exc()
        self._queue_recovery_point_scroll(mode)

    def _queue_recovery_point_scroll(self, mode):
        panel = (getattr(self, "rp_panels", None) or {}).get(mode)
        if not panel or panel.get("scroll_pending"):
            return
        panel["scroll_pending"] = True
        try:
            GLib.idle_add(self._scroll_recovery_point_into_view, mode)
        except Exception:
            panel["scroll_pending"] = False
            traceback.print_exc()

    def _scroll_recovery_point_into_view(self, mode):
        """Scroll the point list so the selected row is visible (real GTK only).

        Does nothing until the selected row has a real allocation: running
        before that (right after a rebuild, or before the 720p fit shrinks
        the list) used to judge the row visible and never scroll.
        """
        panel = (getattr(self, "rp_panels", None) or {}).get(mode)
        if not panel:
            return False
        panel["scroll_pending"] = False
        radio = (panel.get("radios") or {}).get(panel.get("selected_key"))
        scrolled = panel.get("scrolled")
        if radio is None or scrolled is None or not hasattr(scrolled, "get_vadjustment"):
            return False
        try:
            viewport = scrolled.get_child()
            coords = radio.translate_coordinates(viewport.get_child(), 0, 0)
            if coords is None:
                return False
            y = coords[1]
            height = radio.get_allocated_height()
            if height <= 1 or y < 0 or not radio.get_mapped():
                return False  # not allocated yet: "size-allocate" queues us again
            adj = scrolled.get_vadjustment()
            top, page = adj.get_value(), adj.get_page_size()
            if y + height <= page:
                # The selected row fits on the first page: always show the top
                # of the list (an offset left over from a smaller, earlier fit
                # would otherwise stay).
                if top != 0:
                    adj.set_value(0)
            elif top <= y and y + height <= top + page:
                pass  # the whole selected row is visible: never move the list
            elif y < top:
                adj.set_value(max(0, y - 2))
            else:
                adj.set_value(min(adj.get_upper() - page, y + height - page + 2))
        except Exception:
            traceback.print_exc()
        return False

    def _rebuild_recovery_point_timeline(self, mode):
        """Render 2-row Full-anchored branching timeline (no Diff->Diff chaining) above Step 2 rows."""
        panel = (getattr(self, "rp_panels", None) or {}).get(mode)
        if not panel:
            return
        tbox = panel.get("timeline_box")
        tscrolled = panel.get("timeline_scrolled")
        if tbox is None:
            return
        esc = GObject.markup_escape_text
        for child in list(tbox.get_children()):
            tbox.remove(child)
            child.destroy()
        panel["timeline_nodes"] = collections.OrderedDict()
        panel["timeline_buses"] = []
        points = list(reversed(list(panel.get("points") or [])))  # oldest -> newest
        if not points:
            if tscrolled is not None:
                tscrolled.set_visible(False)
            return
        ui_mod = globals().get("ui_visuals")
        groups = backup_set.group_timeline_by_full_base(points)

        def _make_rp_node(point, grp_label, is_full_role):
            key = point.get("key")
            event = Gtk.EventBox()
            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            inner.set_border_width(2)
            selectable = recovery_point_is_selectable(point)
            self._add_css_class(event, "rz-tl-rp-node")
            if not recovery_point_is_complete(point):
                self._add_css_class(event, "rz-tl-incomplete")
            elif selectable:
                self._add_css_class(event, "rz-tl-clickable")

            top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
            if ui_mod is not None:
                if not recovery_point_is_complete(point):
                    ikind = "warning"
                elif point.get("kind") == "diff":
                    ikind = "point_diff"
                elif point.get("kind") == "root_full" or point.get("is_root"):
                    ikind = "point_initial"
                else:
                    ikind = "point_full"
                ic = ui_mod.make_inline_icon(ikind, 14)
                if ic is not None:
                    top_row.pack_start(ic, False, False, 0)
            disp = str(point.get("display_time") or "?")
            latest_tag = " ★" if key == panel.get("latest_key") else ""
            prefix = (grp_label + " · ") if (is_full_role and grp_label and grp_label != "?") else ""
            time_lbl = Gtk.Label()
            time_lbl.set_markup("<small><b>" + esc(prefix + disp + latest_tag) + "</b></small>")
            top_row.pack_start(time_lbl, False, False, 0)
            inner.pack_start(top_row, False, False, 0)

            size = recovery_point_data_bytes(point.get("dir"))
            size_txt = Utility.human_readable_filesize(size) if size is not None else "?"
            sub_txt = recovery_point_kind_tag(point)
            if (not is_full_role) and grp_label and grp_label != "?":
                sub_txt += " · " + _("Base {label}").format(label=grp_label)
            sub_txt += " · " + size_txt
            sub_lbl = Gtk.Label()
            sub_lbl.set_markup("<small>" + esc(sub_txt) + "</small>")
            inner.pack_start(sub_lbl, False, False, 0)

            tip = point.get("dir") or ""
            if point.get("kind") == "diff":
                tip += "\n" + _("Base: {base}").format(base=recovery_point_base_text(point) or "?")
            if not recovery_point_is_complete(point):
                tip += "\n" + _("Incomplete: {reason}").format(
                    reason=point.get("incomplete_reason") or "?"
                )
            elif selectable:
                tip += "\n" + _("Click to select this recovery point")
            event.set_tooltip_text(tip)
            event.add(inner)
            if selectable and hasattr(event, "connect"):
                try:
                    from gi.repository import Gdk

                    if hasattr(event, "add_events"):
                        event.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
                except Exception:
                    pass
                event.connect("button-press-event", self._on_rp_timeline_node_clicked, mode, key)
            panel["timeline_nodes"][key] = {"event": event, "point": point}
            return event

        for gidx, grp in enumerate(groups):
            if gidx:
                div = Gtk.Label(label="▸")
                self._add_css_class(div, "rz-tl-divider")
                tbox.pack_start(div, False, False, 0)

            grp_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            self._add_css_class(grp_box, "rz-tl-group")

            fpt = grp.get("full")
            dpts = list(grp.get("diffs") or [])
            full_event = None
            if fpt is not None:
                full_event = _make_rp_node(fpt, grp.get("label"), is_full_role=True)
                full_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
                if hasattr(full_row, "set_halign") and hasattr(Gtk, "Align"):
                    full_row.set_halign(Gtk.Align.CENTER)
                full_row.pack_start(full_event, False, False, 0)
                grp_box.pack_start(full_row, False, False, 0)

            if dpts:
                diff_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                if hasattr(diff_row, "set_halign") and hasattr(Gtk, "Align"):
                    diff_row.set_halign(Gtk.Align.CENTER)
                child_events = []
                child_keys = []
                for dpt in dpts:
                    dev = _make_rp_node(dpt, grp.get("label"), is_full_role=False)
                    child_events.append(dev)
                    child_keys.append(dpt.get("key"))
                    diff_row.pack_start(dev, False, False, 0)

                if ui_mod is not None and full_event is not None:
                    bus_da, bus_state = ui_mod.make_branch_bus_widget(
                        full_event,
                        child_events,
                        active_index=None,
                        active_color=(0.02, 0.59, 0.41),
                    )
                    if bus_da is not None:
                        grp_box.pack_start(bus_da, False, False, 0)
                        panel["timeline_buses"].append((bus_da, bus_state, child_keys))
                grp_box.pack_start(diff_row, False, False, 0)

            tbox.pack_start(grp_box, False, False, 0)

        tbox.show_all()
        if tscrolled is not None:
            tscrolled.set_visible(True)
        self._update_recovery_point_timeline_styles(mode)

    def _update_recovery_point_timeline_styles(self, mode):
        panel = (getattr(self, "rp_panels", None) or {}).get(mode)
        if not panel:
            return
        nodes = panel.get("timeline_nodes") or {}
        if not nodes:
            return
        sel_key = panel.get("selected_key")
        sel_point = find_recovery_point(panel.get("points"), sel_key)
        base_real = None
        if sel_point and sel_point.get("kind") == "diff":
            bdir = sel_point.get("base_realpath") or sel_point.get("base_resolved_realpath")
            if bdir:
                base_real = os.path.normpath(bdir)
        for key, item in nodes.items():
            ev = item["event"]
            pt = item["point"]
            try:
                ctx = ev.get_style_context()
            except AttributeError:
                continue
            ctx.remove_class("rz-tl-selected")
            ctx.remove_class("rz-tl-base")
            ctx.remove_class("rz-tl-base-green")
            if key == sel_key:
                ctx.add_class("rz-tl-selected")
            elif base_real and os.path.normpath(str(pt.get("realpath") or pt.get("dir") or "")) == base_real:
                ctx.add_class("rz-tl-base-green")

        for bus_da, bus_state, child_keys in panel.get("timeline_buses") or []:
            bus_state["active_index"] = child_keys.index(sel_key) if sel_key in child_keys else None
            if hasattr(bus_da, "queue_draw"):
                bus_da.queue_draw()

    def _on_rp_timeline_node_clicked(self, _widget, _event, mode, key):
        panel = (getattr(self, "rp_panels", None) or {}).get(mode)
        if not panel:
            return False
        radio = (panel.get("radios") or {}).get(key)
        if radio is not None and getattr(radio, "get_sensitive", lambda: True)():
            radio.set_active(True)
        return True

    def _on_recovery_point_toggled(self, radio, mode, key):
        if getattr(self, "_rp_rebuilding", False) or not radio.get_active():
            return
        panel = self.rp_panels.get(mode)
        if panel is None:
            return
        panel["selected_key"] = key
        if mode == Mode.VERIFY and panel["scope"] != "one":
            # Picking a single point means "verify only this one".
            one = panel["scope_radios"].get("one")
            if one is not None:
                one.set_active(True)
        self._update_recovery_point_timeline_styles(mode)
        self._update_recovery_point_hint(mode)

    def _on_recovery_point_scope_toggled(self, radio, mode, scope):
        if getattr(self, "_rp_rebuilding", False) or not radio.get_active():
            return
        panel = self.rp_panels.get(mode)
        if panel is None:
            return
        panel["scope"] = scope
        self._update_recovery_point_hint(mode)

    def _update_recovery_point_hint(self, mode):
        panel = self.rp_panels[mode]
        esc = GObject.markup_escape_text
        hint = panel["hint"]
        point = find_recovery_point(panel["points"], panel["selected_key"])
        if point is None:
            hint.set_text("")
            hint.set_visible(False)
            return
        is_diff = point.get("kind") == "diff"
        skipped = incomplete_diff_point_count(panel["points"])
        skipped_text = ""
        if skipped:
            skipped_text = _(
                "{n} incomplete differential point(s) (interrupted backups) cannot be used and are skipped."
            ).format(n=skipped)
        if not recovery_point_is_selectable(point):
            text = "<b>" + esc(_(
                "This differential point is incomplete ({reason}) and cannot be used. Choose another point."
            ).format(reason=point.get("incomplete_reason") or "?")) + "</b>"
        elif mode == Mode.RESTORE and not recovery_point_is_complete(point):
            text = "<b>" + esc(_(
                "Warning: this Full point is INCOMPLETE ({reason}). Only the partitions that were saved can be restored; choose a complete point to restore the whole drive."
            ).format(reason=point.get("incomplete_reason") or "?")) + "</b>"
        elif mode == Mode.RESTORE:
            if is_diff and point.get("base_missing"):
                text = "<b>" + esc(_(
                    "The Base of this differential point was not found: restoring it will fail. Choose another point or copy the Base folder back."
                )) + "</b>"
            elif is_diff:
                text = esc(_(
                    "Restores {point}: rebuilt from its Base plus the differential data."
                ).format(point=recovery_point_summary(point)))
            else:
                text = esc(_("Restores {point} (standalone full image).").format(
                    point=recovery_point_summary(point)))
        elif mode == Mode.VERIFY:
            if panel["scope"] == "one":
                text = esc(_("Only {point} will be verified.").format(
                    point=recovery_point_summary(point)))
            else:
                text = esc(join_sentences(_(
                    "All {count} recovery points of this folder will be verified (oldest first)."
                ).format(count=len(panel["points"]) - skipped), skipped_text))
        else:
            if is_diff:
                text = "<b>" + esc(_(
                    "Image Explorer cannot mount a differential point directly (it needs its Base). Choose a [Full] point to mount it."
                )) + "</b>"
            else:
                text = esc(join_sentences(
                    _("Mounts {point}.").format(point=recovery_point_summary(point)), skipped_text
                ))
                if not recovery_point_is_complete(point):
                    text = "<b>" + esc(_(
                        "Warning: this Full point is INCOMPLETE ({reason}); some partitions are missing."
                    ).format(reason=point.get("incomplete_reason") or "?")) + "</b>"
        # Warnings are bold; plain explanations are small.
        hint.set_markup(text if text.startswith("<b>") else "<small>" + text + "</small>")
        hint.set_visible(True)

    def get_selected_recovery_point(self, mode, key):
        panel = (getattr(self, "rp_panels", None) or {}).get(mode)
        if panel is None:
            return None
        return find_recovery_point(panel["points"], key)

    def get_recovery_point_image_key(self, mode, root_key):
        """(image key to use, error) for the Step 2 row `root_key`.

        A folder with a single point (legacy / upstream image) returns
        `root_key` unchanged. For a multi-point backup set the key of the point
        chosen on the panel is returned; when the panel does not show this
        folder's current timeline (should not happen: it follows the selection
        and every rescan), it is refreshed and an error asks the user to check
        the selection instead of silently using another point.
        """
        points = recovery_points_for_root(getattr(self, "image_folder_query", None), root_key)
        panel = (getattr(self, "rp_panels", None) or {}).get(mode)
        if not points or panel is None:
            return root_key, None
        keys = [p["key"] for p in points]
        if (
            panel["root_key"] != root_key
            or [p["key"] for p in panel["points"]] != keys
            or panel["selected_key"] not in keys
            or not recovery_point_is_selectable(find_recovery_point(points, panel["selected_key"]))
        ):
            self.refresh_recovery_point_panel(mode, preserve_selection=False)
            return None, _(
                "The list of recovery points was refreshed. Check the selected recovery point, then press Next again."
            )
        return panel["selected_key"], None

    def get_verify_image_keys(self, root_keys):
        """(image keys to verify, error) for the selected Verify Step 2 rows."""
        ifq = getattr(self, "image_folder_query", None)
        root_keys = list(root_keys or [])
        panel = (getattr(self, "rp_panels", None) or {}).get(Mode.VERIFY)
        only_key = None
        if (
            len(root_keys) == 1
            and panel is not None
            and panel["scope"] == "one"
            and recovery_points_for_root(ifq, root_keys[0])
        ):
            only_key, error = self.get_recovery_point_image_key(Mode.VERIFY, root_keys[0])
            if error is not None:
                return [], error
        return expand_verify_image_keys(ifq, root_keys, only_key=only_key), None

    # ------------------------------------------------------------------
    # SeekZilla v2.2: Backup Mode & Differential Base (Step 4)
    # ------------------------------------------------------------------

    def _get_builder_object(self, name):
        try:
            return self.builder.get_object(name)
        except Exception:
            return None

    @staticmethod
    def _insert_before_widget(container, widget, anchor):
        """Move `widget` (already packed in `container`) right above `anchor`."""
        if anchor is None or anchor.get_parent() is not container:
            return
        children = container.get_children()
        if anchor in children:
            container.reorder_child(widget, children.index(anchor))

    def _init_differential_backup_ui(self):
        """Build the SeekZilla v2.3 per-drive Backup-Set cards on Backup Step 4.

        Built programmatically inside `backup_step4_contentvbox` (no Glade edits
        / widget IDs change), right below the destination folder row. The old
        read-only image table of Step 4 (`backup_step4_text2`, the parent
        ScrolledWindow of `backup_step4_destination_folder_image_files_treeview`
        and `backup_step4_when_ready_label`) is hidden; the shared `image_list`
        model and the Restore / Verify / Image Explorer tables are untouched.
        Silently skipped when the container is absent (minimal test builders).
        """
        self.diff_selection = None
        self.diff_compression_warning_label = None
        self.diff_bhash_build_in_progress = False
        self._bset_delete_in_progress = False
        self.bset_scan = None
        self.bset_entries_by_drive = collections.OrderedDict()
        self.bset_choices = collections.OrderedDict()
        self.bset_confirmed_choices = None
        self.bset_cards = collections.OrderedDict()
        self.bset_section = None
        self.bset_cards_box = None
        self.bset_scrolled = None
        self.bset_batch_box = None
        self.bset_batch_label = None
        self.bset_batch_button = None
        self.bset_status_label = None
        self.bset_dest_problem_label = None
        self._bset_status_text = ""
        self.bset_footer_label = None
        self.backup_destination_plan = None
        self.backup_step5_preview_label = None
        self._bset_rebuilding = False
        self._bset_last_parent_dir = None
        self._bset_user_choice_drives = set()
        self._bset_scan_gen = 0
        self._bset_fast_scan_popup = None
        self._legacy_step4_tree_scrolled = None
        self._init_diff_compression_warning_label()
        self._init_simultaneous_option()
        self._init_free_space_label()
        self._init_backup_step5_preview()
        container = self._get_builder_object("backup_step4_contentvbox")
        if container is None or not hasattr(container, "pack_start"):
            return
        try:
            section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)

            # Batch "build all" row: only shown while >= 1 drive uses a
            # differential base that is missing .rzbhash index files.
            batch_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            batch_box.set_no_show_all(True)
            batch_label = Gtk.Label()
            batch_label.set_xalign(0.0)
            batch_label.set_line_wrap(True)
            batch_label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            batch_button = Gtk.Button(label=_("Build All Missing Indexes…"))
            batch_button.set_tooltip_text(
                _(
                    "Read the differential base of every drive (read-only) and create its missing index files (Info-bhash-<partition>.rzbhash)."
                )
            )
            batch_box.pack_start(batch_label, True, True, 0)
            batch_box.pack_start(batch_button, False, False, 0)
            batch_label.show()
            batch_button.show()

            status_label = Gtk.Label()
            status_label.set_xalign(0.0)
            status_label.set_line_wrap(True)
            status_label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            status_label.set_no_show_all(True)

            # Shown when the destination folder is (inside) a backup folder.
            dest_problem_label = Gtk.Label()
            dest_problem_label.set_xalign(0.0)
            dest_problem_label.set_line_wrap(True)
            dest_problem_label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            dest_problem_label.set_no_show_all(True)

            # One card per selected drive inside a vertically scrollable area:
            # never wider than the window (labels wrap / ellipsize).
            cards_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            cards_box.set_border_width(4)
            viewport = Gtk.Viewport()
            viewport.set_shadow_type(Gtk.ShadowType.NONE)
            viewport.add(cards_box)
            scrolled = Gtk.ScrolledWindow()
            scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scrolled.set_shadow_type(Gtk.ShadowType.IN)
            scrolled.set_min_content_height(SEEKZILLA_BSET_CARDS_MIN_HEIGHT)
            scrolled.set_vexpand(True)
            # A permanent scrollbar makes "more drives below" obvious at 720p.
            scrolled.set_overlay_scrolling(False)
            scrolled.add(viewport)

            footer = Gtk.Label()
            footer.set_xalign(0.0)
            footer.set_line_wrap(True)
            footer.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)

            section.pack_start(dest_problem_label, False, False, 0)
            section.pack_start(batch_box, False, False, 0)
            section.pack_start(status_label, False, False, 0)
            section.pack_start(scrolled, True, True, 0)
            section.pack_start(footer, False, False, 0)
            container.pack_start(section, True, True, 2)
            self._insert_before_widget(
                container, section, self._get_builder_object("backup_step4_text2")
            )
            batch_button.connect("clicked", self._on_build_all_missing_indexes_clicked)
            section.show_all()
            self.bset_section = section
            self.bset_cards_box = cards_box
            self.bset_scrolled = scrolled
            self.bset_batch_box = batch_box
            self.bset_batch_label = batch_label
            self.bset_batch_button = batch_button
            self.bset_status_label = status_label
            self.bset_dest_problem_label = dest_problem_label
            self.bset_footer_label = footer
            self._hide_legacy_backup_step4_table(container)
            self._compact_backup_step4_labels()
            self._init_backup_step4_fit_to_viewport()
            self._install_backup_step4_css()
            self._rebuild_backup_set_cards()
        except Exception:
            traceback.print_exc()
            self.bset_section = None
            self.bset_cards_box = None
            self.bset_scrolled = None
            self.bset_batch_box = None
            self.bset_batch_label = None
            self.bset_batch_button = None
            self.bset_status_label = None
            self.bset_footer_label = None

    def _init_backup_step4_fit_to_viewport(self):
        """Keep the whole Step 4 frame inside the visible part of the main window.

        The wizard pages live in a vertically scrolling viewport whose height is
        the tallest page of ANY mode (Restore / Clone already need ~520 px), so
        at 1280x720 an expanding Step 4 would push its footer below the fold.
        Instead the Step 4 frame keeps its natural height and the card list gets
        exactly the remaining visible height (it scrolls internally). Skipped
        when the real GTK widgets are not available (headless tests).
        """
        self._bset_main_scrolled = None
        self._bset_fit_pending = False
        main_vbox = self._get_builder_object("main_vbox")
        page = self._get_builder_object("backup_step4_vbox")
        frame = self._get_builder_object("backup_step4_frame")
        if main_vbox is None or page is None or frame is None:
            return
        if not hasattr(main_vbox, "get_allocated_height"):
            return
        viewport = main_vbox.get_parent()
        main_scrolled = viewport.get_parent() if viewport is not None else None
        if main_scrolled is None or not hasattr(main_scrolled, "get_allocated_height"):
            return
        try:
            page.child_set_property(frame, "expand", False)
            self.bset_section.get_parent().child_set_property(
                self.bset_section, "expand", False
            )
            self.bset_scrolled.set_vexpand(False)
            self._bset_main_scrolled = main_scrolled
            main_scrolled.connect("size-allocate", self._queue_backup_step4_fit)
            page.connect("size-allocate", self._queue_backup_step4_fit)
        except Exception:
            traceback.print_exc()
            self._bset_main_scrolled = None

    def _queue_backup_step4_fit(self, *_args):
        if not getattr(self, "_bset_fit_pending", False):
            self._bset_fit_pending = True
            GLib.idle_add(self._fit_backup_step4_cards)

    def _fit_backup_step4_cards(self):
        self._bset_fit_pending = False
        main_scrolled = getattr(self, "_bset_main_scrolled", None)
        scrolled = getattr(self, "bset_scrolled", None)
        page = self._get_builder_object("backup_step4_vbox")
        banner = self._get_builder_object("banner_image_eventbox")
        if main_scrolled is None or scrolled is None or page is None:
            return False
        try:
            width = page.get_allocated_width()
            if not page.get_mapped() or width <= 1:
                # Hidden page (e.g. the window was resized on another step):
                # drop the old height so it cannot keep the whole wizard tall;
                # the next size-allocate of the visible page fits it again.
                if scrolled.get_min_content_height() > SEEKZILLA_BSET_CARDS_MIN_HEIGHT:
                    scrolled.set_min_content_height(SEEKZILLA_BSET_CARDS_MIN_HEIGHT)
                return False
            visible = main_scrolled.get_allocated_height()
            banner_h = banner.get_allocated_height() if banner is not None else 0
            page_min, _page_nat = page.get_preferred_height_for_width(width)
            cards_min, _cards_nat = scrolled.get_preferred_height_for_width(
                max(1, scrolled.get_allocated_width())
            )
            current = scrolled.get_min_content_height()
            # Space used by everything except the card list's content area.
            others = page_min - cards_min
            border = max(0, cards_min - max(current, 0))
            target = max(110, visible - banner_h - others - border - 6)
            if abs(target - current) > 2:
                scrolled.set_min_content_height(target)
        except Exception:
            traceback.print_exc()
        return False

    def _hide_legacy_backup_step4_table(self, container):
        """Hide the old read-only Step 4 image table (Backup Step 4 widgets only)."""
        widgets = [
            self._get_builder_object("backup_step4_text2"),
            self._get_builder_object("backup_step4_when_ready_label"),
        ]
        treeview = self._get_builder_object(
            "backup_step4_destination_folder_image_files_treeview"
        )
        if treeview is not None and hasattr(treeview, "get_parent"):
            tree_scrolled = treeview.get_parent()
            # Only the ScrolledWindow directly packed in Step 4's content box.
            if tree_scrolled is not None and tree_scrolled.get_parent() is container:
                self._legacy_step4_tree_scrolled = tree_scrolled
                widgets.append(tree_scrolled)
        for widget in widgets:
            if widget is None or not hasattr(widget, "set_visible"):
                continue
            try:
                widget.set_no_show_all(True)
                widget.set_visible(False)
            except Exception:
                traceback.print_exc()

    def _compact_backup_step4_labels(self):
        """Reduce the 20 px vertical padding and 15 px margins on Step 4 (fits 1280x720)."""
        for lid in ("backup_step4_text", "backup_step4_text1"):
            label = self._get_builder_object(lid)
            if label is not None and hasattr(label, "set_padding"):
                try:
                    xpad, _ypad = label.get_padding()
                    label.set_padding(xpad, 2)
                except Exception:
                    traceback.print_exc()
        cbox = self._get_builder_object("backup_step4_contentvbox")
        if cbox is not None and hasattr(cbox, "set_spacing"):
            try:
                cbox.set_spacing(2)
            except Exception:
                traceback.print_exc()
        for name in (
            "backup_step4_vbox",
            "backup_step4_frame",
            "backup_step4_contentvbox",
        ):
            widget = self._get_builder_object(name)
            if widget is not None and hasattr(widget, "set_margin_bottom"):
                try:
                    widget.set_margin_bottom(4)
                except Exception:
                    traceback.print_exc()

    def _init_backup_step5_preview(self):
        """Step 5: live per-drive destination preview below the `backup_name` entry."""
        container = self._get_builder_object("backup_step5_content_vbox")
        if container is None or not hasattr(container, "pack_start"):
            return
        try:
            label = Gtk.Label()
            label.set_xalign(0.0)
            label.set_yalign(0.0)
            label.set_line_wrap(True)
            label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            label.set_selectable(True)
            label.set_margin_start(4)
            label.set_margin_top(4)
            label.set_margin_bottom(8)
            container.pack_start(label, False, False, 0)
            self._insert_before_widget(
                container, label, self._get_builder_object("backup_step5_text1")
            )
            label.show()
            self.backup_step5_preview_label = label
            entry = self._get_builder_object("backup_name")
            if entry is not None and hasattr(entry, "connect"):
                entry.connect("changed", lambda _entry: self._update_backup_step5_preview())
        except Exception:
            traceback.print_exc()
            self.backup_step5_preview_label = None

    def _init_diff_compression_warning_label(self):
        """Step 6 hint: differential backups need zstd or gzip compression."""
        container = self._get_builder_object("backup_step7_content_vbox2")
        if container is None or not hasattr(container, "pack_start"):
            return
        try:
            label = Gtk.Label()
            label.set_xalign(0.0)
            label.set_line_wrap(True)
            label.set_markup(
                "<b>"
                + GObject.markup_escape_text(
                    _(
                        "Differential Backup was selected on Step 4, but it requires zstd or gzip compression. With this compression format every partition is saved as a full image."
                    )
                )
                + "</b>"
            )
            label.set_no_show_all(True)
            container.pack_start(label, False, False, 6)
            self._insert_before_widget(
                container, label, self._get_builder_object("backup_step6_when_ready_label")
            )
            label.hide()
            self.diff_compression_warning_label = label
            combobox = self._get_builder_object("backup_step6_compression_format_combobox")
            if combobox is not None and hasattr(combobox, "connect"):
                combobox.connect(
                    "changed", lambda _combo: self._update_diff_compression_warning()
                )
        except Exception:
            traceback.print_exc()
            self.diff_compression_warning_label = None

    # ------------------------------------------------------------------
    # v2.4.6: back up several drives at the same time (Step 6, off by default)
    # ------------------------------------------------------------------

    def _init_simultaneous_option(self):
        self.simultaneous_checkbutton = None
        self.simultaneous_label = None
        container = self._get_builder_object("backup_step7_content_vbox2")
        if container is None or not hasattr(container, "pack_start"):
            return
        try:
            anchor = self._get_builder_object("backup_step6_when_ready_label")
            button = Gtk.CheckButton(label=_("Back up these drives at the same time"))
            button.set_halign(Gtk.Align.START)
            label = Gtk.Label()
            label.set_xalign(0.0)
            label.set_line_wrap(True)
            label.set_margin_start(24)
            for widget, padding in ((button, 6), (label, 0)):
                widget.set_no_show_all(True)
                container.pack_start(widget, False, False, padding)
                self._insert_before_widget(container, widget, anchor)
                widget.hide()
            self.simultaneous_checkbutton = button
            self.simultaneous_label = label
        except Exception:
            traceback.print_exc()

    def _compact_label(self, name, is_compact):
        """Smaller space above and below a label, so that the page fits on 1280x720."""
        label = self._get_builder_object(name)
        if label is not None and hasattr(label, "get_padding"):
            label.set_padding(label.get_padding()[0], 4 if is_compact else 20)

    def is_simultaneous_backup_selected(self):
        button = getattr(self, "simultaneous_checkbutton", None)
        return bool(
            button is not None
            and len(self._get_backup_drive_keys()) > 1
            and button.get_active()
        )

    def _has_full_drive(self):
        """True if at least one drive of this backup is saved in full."""
        selection = getattr(self, "diff_selection", None) or {}
        bases = selection.get("base_dirs_by_drive") or {}
        if self._get_selected_compression_format() not in ("zstd", "gzip"):
            return True
        return any(dk not in bases for dk in self._get_backup_drive_keys())

    def _update_simultaneous_option(self):
        button = getattr(self, "simultaneous_checkbutton", None)
        if button is None:
            return
        count = len(self._get_backup_drive_keys())
        button.set_visible(count > 1)
        self.simultaneous_label.set_visible(count > 1)
        self._compact_label("backup_step6_when_ready_label", count > 1)
        if count < 2:
            return
        esc = GObject.markup_escape_text
        lines = [
            esc(
                _(
                    "Only worth it for differential backups with few changes, which spend most of the time reading. A Full backup or many changes do not get faster, because every drive writes to the same destination drive."
                )
            ),
            join_sentences(
                "<b>" + esc(_("Risks:")) + "</b>",
                esc(
                    _(
                        "the source drives get hotter, more memory is used, and if the backup is cancelled or interrupted, the backups of all these drives are incomplete instead of just one."
                    )
                ),
            ),
        ]
        if count > MAX_DRIVES_AT_ONCE:
            lines.append(
                esc(_("At most {n} drives are copied at a time.").format(n=MAX_DRIVES_AT_ONCE))
            )
        if self._has_full_drive():
            lines.append(
                "<b>"
                + esc(
                    _(
                        "This time at least one drive is saved in full, so this will probably not be faster."
                    )
                )
                + "</b>"
            )
        self.simultaneous_label.set_markup("\n".join(lines))

    def get_drive_order_markup(self):
        """Step 7 line: one drive after the other / at the same time ("" for one drive)."""
        if len(self._get_backup_drive_keys()) < 2:
            return ""
        esc = GObject.markup_escape_text
        return join_sentences(
            "<b>" + esc(_("Order:")) + "</b>",
            esc(
                _("the drives are backed up at the same time")
                if self.is_simultaneous_backup_selected()
                else _("one drive after the other")
            ),
        )

    # ------------------------------------------------------------------
    # v2.4.6: free space check (Step 7)
    # ------------------------------------------------------------------

    # A drive that does not answer must not block the wizard.
    FREE_SPACE_CHECK_TIMEOUT_SECONDS = 20

    def _init_free_space_label(self):
        self.free_space_label = None
        self.free_space_result = None
        self._free_space_check_id = 0
        self._free_space_check_running = False
        self._free_space_accepted = False
        container = self._get_builder_object("backup_step7_content_vbox")
        if container is None or not hasattr(container, "pack_start"):
            return
        try:
            label = Gtk.Label()
            label.set_line_wrap(True)
            label.set_justify(Gtk.Justification.CENTER)
            label.set_margin_start(30)
            label.set_margin_end(30)
            container.pack_start(label, False, False, 6)
            self._insert_before_widget(
                container, label, self._get_builder_object("backup_step7_rescue_checkbutton")
            )
            label.show()
            self.free_space_label = label
            for name in ("backup_step7_text2", "backup_step7_start_backup_label"):
                self._compact_label(name, True)
        except Exception:
            traceback.print_exc()

    def _free_space_check_input(self):
        """What free_space.check_destination() needs, gathered on the GTK thread."""
        choices = getattr(self, "bset_confirmed_choices", None) or {}
        entries = getattr(self, "bset_entries_by_drive", None) or {}
        bases = (getattr(self, "diff_selection", None) or {}).get("base_dirs_by_drive") or {}
        compression_format = (self.compression_dict or {}).get("format")
        drives = []
        for dk in self._get_backup_drive_keys():
            choice = choices.get(dk) or {}
            is_diff = dk in bases and compression_format in ("zstd", "gzip")
            if choice.get("action") in ("existing_diff", "existing_full"):
                chosen = find_backup_set_entry(entries.get(dk), choice.get("set_dir"))
                timelines = [chosen or {}]
            else:  # a new folder: every earlier backup of this drive tells its size
                timelines = entries.get(dk) or []
            points = [p for entry in timelines for p in entry.get("timeline") or []]
            drives.append(
                {
                    "drive_key": dk,
                    "mode": "diff" if is_diff else "full",
                    "base_dir": bases.get(dk),
                    "points": points,
                    "partitions": dict(self.partitions_to_backup_by_drive.get(dk) or {}),
                }
            )
        return drives, compression_format not in ("none", "uncompressed")

    def _start_free_space_check(self):
        self._free_space_check_id += 1
        check_id = self._free_space_check_id
        self.free_space_result = None
        self._free_space_accepted = False
        if self.free_space_label is None:
            return
        try:
            drives, is_compressed = self._free_space_check_input()
        except Exception:
            traceback.print_exc()
            self._show_free_space_result(None)
            return
        parent_dir = self._get_backup_parent_dir()
        self._free_space_check_running = True
        self.free_space_label.set_text(_("Checking the free space of the destination drive..."))
        self.builder.get_object("button_next").set_sensitive(False)

        def _worker():
            try:
                result = free_space.check_destination(
                    parent_dir, drives, time.time(), is_compressed=is_compressed
                )
                print("Free space check: " + str({k: v for k, v in result.items() if k != "deletable"}))
            except Exception:
                traceback.print_exc()
                result = None
            GLib.idle_add(self._on_free_space_result, check_id, result)

        threading.Thread(target=_worker, daemon=True).start()
        GLib.timeout_add_seconds(
            self.FREE_SPACE_CHECK_TIMEOUT_SECONDS, self._on_free_space_result, check_id, None
        )

    def _on_free_space_result(self, check_id, result):
        """GTK thread: the result, or None when it takes too long. Only the first counts."""
        if check_id == self._free_space_check_id and self._free_space_check_running:
            self._free_space_check_running = False
            self._show_free_space_result(result)
            button = self.builder.get_object("button_next")
            button.set_sensitive(True)
            # Disabling "Next" moved the keyboard focus into the text above, which selects it.
            if hasattr(button, "grab_focus"):
                button.grab_focus()
                self.builder.get_object(
                    "backup_step7_confirm_config_program_defined_text"
                ).select_region(0, 0)
        return False

    def _show_free_space_result(self, result):
        self.free_space_result = result
        text = GObject.markup_escape_text(free_space_status_text(result, self._format_bytes))
        warning = free_space_warning_text(result, self._format_bytes)
        if warning:
            text += "\n<b>" + GObject.markup_escape_text(warning) + "</b>"
        self.free_space_label.set_markup(text)

    def _is_free_space_check_running(self):
        return bool(getattr(self, "_free_space_check_running", False))

    def _stop_free_space_check(self):
        """The user leaves Step 7: a result that is still to come is ignored."""
        self._free_space_check_id += 1
        if self._free_space_check_running:
            self._free_space_check_running = False
            self.builder.get_object("button_next").set_sensitive(True)

    def _confirm_low_free_space(self):
        """True if the backup can start now; else asks, and "Yes" starts it."""
        warning = free_space_warning_text(self.free_space_result, self._format_bytes)
        if not warning or self._free_space_accepted:
            return True
        AreYouSureModalPopup(
            self.builder,
            free_space_status_text(self.free_space_result, self._format_bytes)
            + "\n\n"
            + warning
            + "\n\n"
            + _(
                "If the drive becomes full, the partitions that do not fit are not saved and this backup is incomplete."
            )
            + "\n\n"
            + _("Start the backup anyway?"),
            self._on_low_free_space_answer,
        )
        return False

    def _on_low_free_space_answer(self, is_affirmative):
        if is_affirmative and self.current_page == Page.BACKUP_CONFIRM_CONFIGURATION:
            self._free_space_accepted = True
            self.next_tab(None)

    def _get_selected_compression_format(self):
        combobox = self._get_builder_object("backup_step6_compression_format_combobox")
        if combobox is None:
            return None
        try:
            tree_iter = combobox.get_active_iter()
            if tree_iter is None:
                return None
            return combobox.get_model()[tree_iter][0]
        except Exception:
            return None

    def _update_diff_compression_warning(self):
        self._update_simultaneous_option()
        label = getattr(self, "diff_compression_warning_label", None)
        if label is None:
            return
        fmt = self._get_selected_compression_format()
        label.set_visible(
            getattr(self, "diff_selection", None) is not None
            and fmt is not None
            and fmt not in ("zstd", "gzip")
        )

    def get_default_backup_folder_suffix(self, is_differential):
        return SEEKZILLA_DIFF_FOLDER_SUFFIX if is_differential else SEEKZILLA_FULL_FOLDER_SUFFIX

    def _on_image_folder_scan_complete(self):
        """ImageFolderQuery finished scanning (GTK main thread)."""
        if self.mode == Mode.BACKUP:
            self.refresh_differential_base_images()
        # A rescan replaces every image object: rebuild the Step 2 recovery
        # point panels from the new timeline (default = newest point again).
        self.refresh_recovery_point_panels(preserve_selection=False)

    def _reset_differential_backup_selection(self):
        self.diff_selection = None
        if getattr(self, "simultaneous_checkbutton", None) is not None:
            # Never carried over from an earlier backup.
            self.simultaneous_checkbutton.set_active(False)
        self.bset_scan = None
        self.bset_entries_by_drive = collections.OrderedDict()
        self.bset_choices = collections.OrderedDict()
        self.bset_confirmed_choices = None
        self.backup_destination_plan = None
        self._bset_last_parent_dir = None
        self._bset_user_choice_drives = set()
        self._bset_status_text = ""
        status = getattr(self, "bset_status_label", None)
        if status is not None:
            status.set_text("")
            status.set_visible(False)
        self._rebuild_backup_set_cards()
        self._update_diff_compression_warning()

    def _get_backup_drive_keys(self):
        keys = list(getattr(self, "active_backup_drive_keys", None) or [])
        if not keys and getattr(self, "selected_drive_key", None):
            keys = [self.selected_drive_key]
        return keys

    def _get_backup_parent_dir(self):
        # Step 4 shows (and lets the user change) the destination folder in
        # backup_folder_label: it is authoritative over an older Step 5 value.
        label = self._get_builder_object("backup_folder_label")
        text = label.get_text() if label is not None else ""
        if text:
            return text
        return getattr(self, "backup_parent_dir", None) or ""

    @staticmethod
    def _make_backup_set_choice(action, entry, base_dir=None):
        if action == "new_full" or entry is None:
            return {"action": "new_full", "set_dir": None}
        choice = {"action": action, "set_dir": entry.get("set_dir")}
        if action == "existing_diff":
            # Explicit clicked Full base if valid in timeline; else newest Full point.
            chosen_base = entry.get("latest_full_dir")
            if base_dir:
                norm = os.path.normpath(str(base_dir))
                for p in entry.get("timeline") or []:
                    if (
                        os.path.normpath(str(p.get("path") or "")) == norm
                        and p.get("kind") in ("full", "root_full")
                        and p.get("complete", True) is not False
                    ):
                        chosen_base = p.get("path") or base_dir
                        break
            choice["base_dir"] = chosen_base
        return choice

    def refresh_backup_set_cards(self, preserve_selection=True):
        """Re-scan the destination folder and rebuild the per-drive cards.

        Within the same destination folder every drive keeps its current action
        and folder when that folder is still offered (e.g. after Build Index
        turned it from Needs .rzbhash into Ready). After switching to another
        folder only the choices the user made explicitly are kept (when still
        possible); every other drive gets the scan's default: Differential into
        the newest matching folder, or New Folder when nothing matches.
        """
        parent_dir = self._get_backup_parent_dir()
        keys = self._get_backup_drive_keys()
        drive_state = getattr(getattr(self, "drive_query", None), "drive_state", None) or {}
        parts_by_drive = getattr(self, "partitions_to_backup_by_drive", None) or None
        try:
            scan = backup_set.discover_per_drive_backup_sets(
                parent_dir, keys, drive_state, parts_by_drive
            )
        except Exception:
            traceback.print_exc()
            scan = {"drives": {}, "other_backups_count": 0, "legacy_flat_diff_count": 0}
        self._apply_backup_set_scan_result(parent_dir, scan, preserve_selection=preserve_selection)

    def _apply_backup_set_scan_result(self, parent_dir, scan, preserve_selection=True):
        prev_parent = getattr(self, "_bset_last_parent_dir", None)
        same_parent = prev_parent is not None and os.path.normpath(
            prev_parent or "."
        ) == os.path.normpath(parent_dir or ".")
        user_drives = getattr(self, "_bset_user_choice_drives", None) or set()
        previous = dict(getattr(self, "bset_choices", None) or {}) if preserve_selection else {}
        keys = self._get_backup_drive_keys()
        self.bset_scan = scan
        self._bset_last_parent_dir = parent_dir
        drives = scan.get("drives") or {}
        entries_by_drive = collections.OrderedDict()
        choices = collections.OrderedDict()
        for dk in keys:
            dinfo = drives.get(dk) or {}
            entries = list(dinfo.get("backup_sets") or [])
            entries_by_drive[dk] = entries
            choice = None
            prev = previous.get(dk) if (same_parent or dk in user_drives) else None
            if prev:
                if prev.get("action") == "new_full":
                    choice = self._make_backup_set_choice("new_full", None)
                else:
                    entry = find_backup_set_entry(entries, prev.get("set_dir"))
                    if entry is not None:
                        prev_base = prev.get("base_dir")
                        eff_entry = (
                            backup_set_entry_for_base(entry, prev_base)
                            if prev.get("action") == "existing_diff" and prev_base
                            else entry
                        )
                        if not (
                            prev.get("action") == "existing_diff"
                            and backup_set_diff_disabled_reason(eff_entry)
                        ):
                            choice = self._make_backup_set_choice(
                                prev.get("action"), entry, base_dir=prev_base
                            )
            if choice is None:
                default = dinfo.get("default_choice") or {}
                entry = find_backup_set_entry(entries, default.get("set_dir"))
                if default.get("action") in ("existing_diff", "existing_full") and entry:
                    choice = self._make_backup_set_choice(default["action"], entry)
                else:
                    choice = self._make_backup_set_choice("new_full", None)
            choices[dk] = choice
        self.bset_entries_by_drive = entries_by_drive
        self.bset_choices = choices
        self._rebuild_backup_set_cards()

    def _cancel_backup_set_fast_scan(self):
        self._bset_scan_gen = getattr(self, "_bset_scan_gen", 0) + 1
        popup = getattr(self, "_bset_fast_scan_popup", None)
        if popup is not None:
            self._bset_fast_scan_popup = None
            try:
                popup.destroy()
            except Exception:
                pass
        win = self._get_builder_object("main_window")
        if win is not None and hasattr(win, "set_sensitive"):
            win.set_sensitive(True)

    def _start_backup_set_fast_scan(self, path):
        """Lightweight Step 4 destination scan (never spawns slow ImageFolderQuery)."""
        self._cancel_backup_set_fast_scan()
        ifq = getattr(self, "image_folder_query", None)
        if ifq is not None:
            ifq.query_path = path
        lbl = self._get_builder_object("backup_folder_label")
        if lbl is not None and hasattr(lbl, "set_text"):
            lbl.set_text(path)
        self._bset_scan_gen = getattr(self, "_bset_scan_gen", 0) + 1
        gen = self._bset_scan_gen
        keys = self._get_backup_drive_keys()
        drive_state = getattr(getattr(self, "drive_query", None), "drive_state", None) or {}
        parts_by_drive = getattr(self, "partitions_to_backup_by_drive", None) or None

        win = self._get_builder_object("main_window")
        popup = None
        if (
            win is not None
            and hasattr(Gtk, "Dialog")
            and getattr(type(Gtk), "__name__", "") != "SimpleNamespace"
        ):
            try:
                win.set_sensitive(False)
                popup = PleaseWaitModalPopup(
                    self.builder,
                    title=_("Please wait…"),
                    message=_("Scanning backup folders…"),
                    on_close_callback=self._cancel_backup_set_fast_scan,
                )
                self._bset_fast_scan_popup = popup
                popup.show()
            except Exception:
                traceback.print_exc()
                popup = None
                self._bset_fast_scan_popup = None
                if hasattr(win, "set_sensitive"):
                    win.set_sensitive(True)

        def _worker():
            try:
                scan = backup_set.discover_per_drive_backup_sets(
                    path, keys, drive_state, parts_by_drive
                )
            except Exception:
                traceback.print_exc()
                scan = {"drives": {}, "other_backups_count": 0, "legacy_flat_diff_count": 0}
            GLib.idle_add(self._finish_backup_set_fast_scan, gen, path, scan)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()

    def _finish_backup_set_fast_scan(self, gen, path, scan):
        if gen != getattr(self, "_bset_scan_gen", 0):
            return False
        popup = getattr(self, "_bset_fast_scan_popup", None)
        if popup is not None:
            self._bset_fast_scan_popup = None
            try:
                popup.destroy()
            except Exception:
                pass
        win = self._get_builder_object("main_window")
        if win is not None and hasattr(win, "set_sensitive"):
            win.set_sensitive(True)
        self._apply_backup_set_scan_result(path, scan, preserve_selection=True)
        return False

    def refresh_differential_base_images(self, preserve_selection=True):
        """Backwards-compatible name used by the folder scan callback."""
        self.refresh_backup_set_cards(preserve_selection=preserve_selection)

    def _rebuild_backup_set_cards(self):
        box = getattr(self, "bset_cards_box", None)
        self.bset_cards = collections.OrderedDict()
        if box is None:
            self._update_backup_set_widgets()
            return
        # Guard first: destroying the old radios must never write bset_choices.
        self._bset_rebuilding = True
        try:
            for child in list(box.get_children()):
                box.remove(child)
                child.destroy()
            keys = self._get_backup_drive_keys()
            for index, dk in enumerate(keys, start=1):
                card = self._build_backup_set_card(index, dk)
                box.pack_start(card["frame"], False, False, 0)
                self.bset_cards[dk] = card
            if not keys:
                placeholder = Gtk.Label(
                    label=_("Select the source drive(s) to back up on Step 1 first.")
                )
                placeholder.set_xalign(0.0)
                box.pack_start(placeholder, False, False, 0)
            box.show_all()
        finally:
            self._bset_rebuilding = False
        self._update_backup_set_widgets()

    @staticmethod
    def _add_css_class(widget, *names):
        """Add CSS classes (real GTK only; the fake test widgets have no style context)."""
        try:
            context = widget.get_style_context()
        except AttributeError:
            return
        for name in names:
            if name:
                context.add_class(name)

    def _install_backup_step4_css(self):
        """Timeline blocks and status tags (installed once per screen; real GTK only)."""
        if getattr(Handler, "_bset_css_installed", False) or not hasattr(Gtk, "CssProvider"):
            return
        try:
            from gi.repository import Gdk

            provider = Gtk.CssProvider()
            provider.load_from_data(SEEKZILLA_STEP4_CSS.encode("utf-8"))
            Gtk.StyleContext.add_provider_for_screen(
                Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
            Handler._bset_css_installed = True
        except Exception:
            traceback.print_exc()

    def _build_backup_set_card(self, index, dk):
        """One Gtk.Frame per source drive: its options (own radio group) + timeline."""
        esc = GObject.markup_escape_text
        entries = (self.bset_entries_by_drive or {}).get(dk) or []
        choice = (self.bset_choices or {}).get(dk) or {"action": "new_full", "set_dir": None}
        meta = (getattr(self, "selected_drives_meta", None) or {}).get(dk) or {}
        parts = (getattr(self, "partitions_to_backup_by_drive", None) or {}).get(dk) or {}
        title_bits = [_("Drive {index}: {drive}").format(index=index, drive=dk)]
        for key in ("model", "capacity"):
            if meta.get(key):
                title_bits.append(str(meta[key]))
        title_bits.append(_("Partitions selected: {count}").format(count=len(parts)))

        frame = Gtk.Frame()
        title = Gtk.Label()
        title.set_markup("<b>" + esc(" · ".join(title_bits)) + "</b>")
        title.set_ellipsize(Pango.EllipsizeMode.END)
        ui_mod = globals().get("ui_visuals")
        drive_icon = ui_mod.make_inline_icon("drive", 16) if ui_mod is not None else None
        if drive_icon is not None:
            title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            title_box.pack_start(drive_icon, False, False, 0)
            title_box.pack_start(title, False, False, 0)
            frame.set_label_widget(title_box)
        else:
            frame.set_label_widget(title)
        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        vbox.set_border_width(6)

        radios = collections.OrderedDict()
        build_buttons = collections.OrderedDict()
        tag_boxes = collections.OrderedDict()
        tag_texts = collections.OrderedDict()
        summary_labels = collections.OrderedDict()
        diff_disabled = set()

        radio_new = Gtk.RadioButton.new_with_label_from_widget(
            None, _("New backup folder (full backup)")
        )
        radio_new.set_tooltip_text(
            _("Create a new backup folder with a Full backup of this drive.")
        )
        new_icon = ui_mod.make_inline_icon("new_full", 16) if ui_mod is not None else None
        if new_icon is not None:
            new_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            new_row.pack_start(radio_new, False, False, 0)
            new_row.pack_start(new_icon, False, False, 0)
            vbox.pack_start(new_row, False, False, 0)
        else:
            vbox.pack_start(radio_new, False, False, 0)
        radios[("new_full", None)] = radio_new
        radio_new.connect("toggled", self._on_backup_set_radio_toggled, dk, "new_full", None)

        if not entries:
            empty = Gtk.Label()
            empty.set_markup(
                "<i>"
                + esc(
                    _(
                        "No existing backup folder of this drive was found in the destination folder."
                    )
                )
                + "</i>"
            )
            empty.set_xalign(0.0)
            empty.set_line_wrap(True)
            empty.set_margin_start(24)
            vbox.pack_start(empty, False, False, 0)

        latest_marked = False
        for entry in entries:
            set_dir = entry.get("set_dir")
            is_latest = not latest_marked and not entry.get("drifted")
            latest_marked = latest_marked or is_latest
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            row.set_margin_top(3)
            name_label = Gtk.Label()
            name_label.set_markup("<b>" + esc(entry.get("set_name") or "?") + "</b>")
            name_label.set_xalign(0.0)
            name_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            name_label.set_margin_start(6)
            name_label.set_tooltip_text(set_dir or "")
            tags_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            texts = []
            for text, style, tip in backup_set_status_tags(entry, is_latest=is_latest):
                pill = Gtk.Label(label=text)
                pill.set_tooltip_text(tip or text)
                self._add_css_class(pill, "rz-tag", "rz-tag-" + style)
                tags_box.pack_start(pill, False, False, 0)
                texts.append(text)
            radio_diff = Gtk.RadioButton.new_with_label_from_widget(
                radio_new, _("Differential")
            )
            radio_diff.set_tooltip_text(
                _("Save only the changes since {base} into snapshots/ of this folder.").format(
                    base=backup_set_base_label(entry)
                )
            )
            diff_reason = backup_set_diff_disabled_reason(entry)
            if diff_reason:
                radio_diff.set_tooltip_text(
                    _("Only the changes cannot be saved into this folder: {reason}. Choose Full or New backup folder.").format(
                        reason=diff_reason
                    )
                )
            radio_full = Gtk.RadioButton.new_with_label_from_widget(radio_new, _("Full"))
            radio_full.set_tooltip_text(
                _("Add a new Full point to snapshots/ of this folder (its earlier backups are kept).")
            )
            index_state = backup_set_index_state(entry)["state"]
            button = Gtk.Button(
                label=_("Continue Building Index…")
                if index_state == "partial"
                else _("Build Index…")
            )
            button.set_tooltip_text(
                _(
                    "Read {base} (read-only) and create its missing index files (Info-bhash-<partition>.rzbhash)."
                ).format(base=backup_set_base_label(entry))
            )
            button.set_no_show_all(True)
            # [icon] [name] [tags ......] [Build Index…] (o) Differential (o) Full
            row_icon = (
                ui_mod.make_inline_icon("warning" if diff_reason else "diff", 16)
                if ui_mod is not None
                else None
            )
            if row_icon is not None:
                row.pack_start(row_icon, False, False, 0)
            row.pack_start(name_label, False, True, 0)
            row.pack_start(tags_box, True, True, 0)
            row.pack_start(button, False, False, 0)
            row.pack_start(radio_diff, False, False, 0)
            row.pack_start(radio_full, False, False, 0)
            button.connect("clicked", self._on_build_set_index_clicked, dk, set_dir)
            vbox.pack_start(row, False, False, 0)

            summary = Gtk.Label()
            summary.set_markup("<small>" + esc(backup_set_summary_line(entry)) + "</small>")
            summary.set_xalign(0.0)
            summary.set_ellipsize(Pango.EllipsizeMode.END)
            summary.set_margin_start(28)
            summary.set_no_show_all(True)
            vbox.pack_start(summary, False, False, 0)

            radios[("existing_diff", set_dir)] = radio_diff
            radios[("existing_full", set_dir)] = radio_full
            if diff_reason:
                diff_disabled.add(set_dir)
            build_buttons[set_dir] = button
            tag_boxes[set_dir] = tags_box
            tag_texts[set_dir] = texts
            summary_labels[set_dir] = summary
            radio_diff.connect(
                "toggled", self._on_backup_set_radio_toggled, dk, "existing_diff", set_dir
            )
            radio_full.connect(
                "toggled", self._on_backup_set_radio_toggled, dk, "existing_full", set_dir
            )

        # Timeline of the selected option + what happens to each partition.
        timeline_title = Gtk.Label()
        timeline_title.set_xalign(0.0)
        timeline_title.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        timeline_title.set_margin_top(2)
        vbox.pack_start(timeline_title, False, False, 0)
        timeline_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        timeline_box.set_margin_start(6)
        timeline_scrolled = None
        if hasattr(Gtk, "ScrolledWindow"):
            timeline_scrolled = Gtk.ScrolledWindow()
            timeline_scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
            timeline_scrolled.set_shadow_type(Gtk.ShadowType.NONE)
            if hasattr(timeline_scrolled, "set_min_content_height"):
                timeline_scrolled.set_min_content_height(108)
            if hasattr(timeline_scrolled, "set_max_content_height"):
                timeline_scrolled.set_max_content_height(132)
            if hasattr(timeline_scrolled, "set_propagate_natural_height"):
                timeline_scrolled.set_propagate_natural_height(True)
            timeline_scrolled.add(timeline_box)
            vbox.pack_start(timeline_scrolled, False, False, 0)
        else:
            vbox.pack_start(timeline_box, False, False, 0)
        plan_label = Gtk.Label()
        plan_label.set_xalign(0.0)
        plan_label.set_line_wrap(True)
        plan_label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        plan_label.set_margin_top(2)
        plan_label.set_margin_start(6)
        vbox.pack_start(plan_label, False, False, 0)
        frame.add(vbox)

        selected = radios.get((choice.get("action"), choice.get("set_dir")))
        if selected is None:
            selected = radio_new
        selected.set_active(True)
        return {
            "frame": frame,
            "title": title,
            "radios": radios,
            "build_buttons": build_buttons,
            "tag_boxes": tag_boxes,
            "tag_texts": tag_texts,
            "summary_labels": summary_labels,
            "timeline_title": timeline_title,
            "timeline_scrolled": timeline_scrolled,
            "timeline_box": timeline_box,
            "timeline_model": None,
            "plan_label": plan_label,
            # set_dirs whose Differential radio can never be used (not indexable)
            "diff_disabled": diff_disabled,
        }

    def _on_backup_set_radio_toggled(self, radio, dk, action, set_dir):
        if getattr(self, "_bset_rebuilding", False) or not radio.get_active():
            return
        if action == "new_full":
            choice = self._make_backup_set_choice("new_full", None)
        else:
            entry = find_backup_set_entry((self.bset_entries_by_drive or {}).get(dk), set_dir)
            if entry is None:
                return
            choice = self._make_backup_set_choice(action, entry)
        self.bset_choices[dk] = choice
        self._bset_user_choice_drives.add(dk)
        self._update_backup_set_widgets()

    def _backup_set_card_view(self, dk):
        """(timeline model or None, title text, plan markup) of one card (pure UI text)."""
        esc = GObject.markup_escape_text
        choice = (self.bset_choices or {}).get(dk) or {"action": "new_full"}
        action = choice.get("action", "new_full")
        parts = (getattr(self, "partitions_to_backup_by_drive", None) or {}).get(dk) or {}
        if (getattr(self, "bset_scan", None) or {}).get("destination_problem"):
            return None, "", "<b>" + esc(
                _("Nothing can be saved in this destination folder (see the message above).")
            ) + "</b>"
        entry = None
        if action != "new_full":
            entry = find_backup_set_entry(
                (self.bset_entries_by_drive or {}).get(dk), choice.get("set_dir")
            )
        if entry is None:
            action = "new_full"
        selected_base_dir = choice.get("base_dir")
        eff_entry = (
            backup_set_entry_for_base(entry, selected_base_dir)
            if action == "existing_diff" and entry is not None
            else entry
        )
        model = backup_set_timeline_model(
            entry,
            action,
            max_points=64,
            selected_base_dir=selected_base_dir if action == "existing_diff" else None,
        )
        if action == "new_full":
            title = _("Timeline: new backup folder")
        else:
            title = _("Timeline of {folder}").format(folder=entry.get("set_name") or "?")
            full_cnt = sum(
                1
                for p in (entry.get("timeline") or [])
                if p.get("kind") in ("full", "root_full") and p.get("complete", True) is not False
            )
            if full_cnt >= 2:
                title += " " + _("(click a Full point to switch base; click × to delete)")
            else:
                title += " " + _("(click × to delete a point)")
        lines = []
        blocked = backup_set_blocked_text(eff_entry, dk) if action == "existing_diff" else ""
        if blocked:
            lines.append("<b>" + esc(blocked) + "</b>")
        else:
            notice, blocking = "", False
            if action == "existing_diff":
                notice, blocking = backup_set_index_notice(eff_entry, self._format_bytes)
            if blocking:
                # Next is refused until the index exists: say that first.
                lines.append("<b>" + esc(notice) + "</b>")
                lines.append(
                    esc(
                        _(
                            "Once the index is built, this backup saves only the changes since the Full backup of {date}."
                        ).format(
                            date=(model.get("base") or {}).get("display_time")
                            or eff_entry.get("latest_full_display")
                            or "?"
                        )
                    )
                )
            else:
                # A partly indexed base: its notice is the key information of
                # the card, so it comes first (like the blocking notice above).
                if notice:
                    lines.append(esc(notice))
                lines.append(esc(model["explanation"]))
            try:
                plan = backup_set_partition_plan(
                    dk,
                    action,
                    entry,
                    parts,
                    parent_dir=self._get_backup_parent_dir(),
                    base_dir=selected_base_dir if action == "existing_diff" else None,
                )
            except Exception:
                traceback.print_exc()
                plan = None
            if plan is not None:
                lines.extend("• " + esc(line) for line in plan["lines"])
                lines.append("<small>" + esc(plan["saved_to"]) + "</small>")
        return model, title, "\n".join(lines)

    def _backup_set_plan_markup(self, dk):
        """Text below the timeline of a card (explanation, index notice, partitions)."""
        return self._backup_set_card_view(dk)[2]

    def _on_backup_timeline_node_clicked(self, _widget, _event, dk, entry, point):
        """Select a Full point on the Step 4 timeline as the differential base."""
        if getattr(self, "diff_bhash_build_in_progress", False) or getattr(
            self, "_bset_delete_in_progress", False
        ):
            return False
        if not entry or not point or point.get("complete", True) is False:
            return False
        card = (getattr(self, "bset_cards", None) or {}).get(dk)
        set_dir = entry.get("set_dir")
        if card and set_dir in card.get("diff_disabled", ()):
            return False
        target_base = None
        if point.get("kind") in ("full", "root_full"):
            target_base = point.get("path")
        elif point.get("kind") == "diff":
            breal = point.get("base_resolved_realpath")
            if breal:
                bnorm = os.path.normpath(breal)
                for p in entry.get("timeline") or []:
                    if (
                        os.path.normpath(str(p.get("realpath") or p.get("path") or "")) == bnorm
                        and p.get("kind") in ("full", "root_full")
                        and p.get("complete", True) is not False
                    ):
                        target_base = p.get("path")
                        break
        if not target_base:
            return False
        self.bset_choices[dk] = self._make_backup_set_choice(
            "existing_diff", entry, base_dir=target_base
        )
        self._bset_user_choice_drives.add(dk)
        radio = (card or {}).get("radios", {}).get(("existing_diff", set_dir))
        if radio is not None and not radio.get_active():
            self._bset_rebuilding = True
            try:
                radio.set_active(True)
            finally:
                self._bset_rebuilding = False
        self._update_backup_set_widgets()
        return True

    def _on_backup_timeline_diff_clicked(self, _widget, _event, dk, entry, point):
        """Explain 1-hop rule when user clicks a Differential card in Backup Step 4."""
        if getattr(self, "diff_bhash_build_in_progress", False) or getattr(
            self, "_bset_delete_in_progress", False
        ):
            return False
        disp = str((point or {}).get("display_time") or (point or {}).get("name") or "?")
        self._bset_status_text = _(
            "1-hop differential rule: a Differential backup cannot be based on another Differential ({date}). Click a Full point above to switch base, or click × to delete it."
        ).format(date=disp)
        self._update_backup_set_widgets()
        return True

    def _on_backup_timeline_delete_clicked(self, _button, dk, entry, point):
        """Validate, confirm, and delete a single Diff or Full block from Backup Step 4."""
        if getattr(self, "diff_bhash_build_in_progress", False) or getattr(
            self, "_bset_delete_in_progress", False
        ):
            return
        if not entry or not point:
            return
        plan = backup_set.plan_delete_backup_point(
            entry.get("set_dir") or "",
            point.get("path") or "",
            parent_dir=self._get_backup_parent_dir(),
        )
        if not plan.get("allowed"):
            ErrorMessageModalPopup(
                self.builder, plan.get("error") or _("Cannot delete this backup point.")
            )
            return
        mode = plan["mode"]
        tgt = plan["target"]
        deps = plan.get("dependent_diffs") or []
        size_txt = self._format_bytes(plan.get("total_reclaim_bytes") or 0)
        tgt_disp = tgt.get("display_time") or tgt.get("name") or "?"
        set_name = entry.get("set_name") or os.path.basename(plan["set_dir"])

        if mode == "delete_diff":
            heading = _("Delete this Differential backup point?")
            body = _(
                "Point to delete: {date} [Differential]\nIn folder: {folder}\nSpace freed: {size}\n\nNo other backup point depends on this Differential snapshot."
            ).format(date=tgt_disp, folder=set_name, size=size_txt)
        elif mode == "delete_snapshot_full":
            heading = _("Delete this Full backup point?")
            if deps:
                dep_lines = "\n".join(
                    "  • {d} [Differential]".format(d=d.get("display_time") or d.get("name") or "?")
                    for d in deps
                )
                body = _(
                    "Full point to delete: {date}\nThe following {count} Differential snapshot(s) depend directly on it and will also be deleted:\n{deps}\nTotal space freed: {size}"
                ).format(date=tgt_disp, count=len(deps), deps=dep_lines, size=size_txt)
            else:
                body = _(
                    "Full point to delete: {date}\nIn folder: {folder}\nSpace freed: {size}\n\nNo Differential snapshot depends on it."
                ).format(date=tgt_disp, folder=set_name, size=size_txt)
        elif mode == "delete_root_promote":
            prom = plan["promote_full"]
            prom_disp = prom.get("display_time") or prom.get("name") or "?"
            heading = _("Delete the Initial Full and promote the next Full?")
            dep_note = (
                _(
                    "\nThe following {count} Differential snapshot(s) based on it will also be deleted:\n{deps}"
                ).format(
                    count=len(deps),
                    deps="\n".join(
                        "  • {d}".format(d=d.get("display_time") or d.get("name") or "?")
                        for d in deps
                    ),
                )
                if deps
                else ""
            )
            body = _(
                "Initial Full to delete: {date}{dep_note}\nNext complete Full ({prom}) and its Differential snapshots will be preserved and promoted to become the new root of the backup folder.\nSpace freed: {size}"
            ).format(date=tgt_disp, dep_note=dep_note, prom=prom_disp, size=size_txt)
        else:
            heading = _("Delete the entire backup folder?")
            body = _(
                "{date} is the only complete Full backup in {folder}.\nDeleting it will permanently delete the entire backup folder and all {count} snapshot(s) inside it.\nTotal space freed: {size}"
            ).format(
                date=tgt_disp,
                folder=set_name,
                count=max(0, len(deps)),
                size=size_txt,
            )

        dialog = Gtk.MessageDialog(
            transient_for=self._get_builder_object("main_window"),
            modal=True,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.CANCEL,
            text=heading,
        )
        dialog.add_button(_("Delete"), Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        dialog.format_secondary_text(body + "\n\n" + _("This cannot be undone."))
        try:
            response = dialog.run()
        finally:
            dialog.destroy()
        if response == Gtk.ResponseType.OK:
            self._start_backup_point_delete(dk, plan)

    def _start_backup_point_delete(self, dk, plan):
        self._bset_delete_in_progress = True
        self._bset_status_text = _("Deleting selected backup point…")
        self._update_backup_set_widgets()

        def _worker():
            result, err = None, None
            try:
                result = backup_set.execute_delete_backup_point(plan)
            except Exception as exc:
                traceback.print_exc()
                err = str(exc)
            GLib.idle_add(self._finish_backup_point_delete, dk, plan, result, err)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()

    def _finish_backup_point_delete(self, dk, plan, result, error):
        self._bset_delete_in_progress = False
        if error:
            self._bset_status_text = _("Delete failed: {err}").format(err=error)
            ErrorMessageModalPopup(
                self.builder, _("Could not delete backup point: {err}").format(err=error)
            )
            self._update_backup_set_widgets()
            return False

        reclaimed = self._format_bytes((result or {}).get("reclaimed_bytes") or 0)
        mode = (result or {}).get("mode")
        if mode == "delete_root_promote" and (result or {}).get("final_set_dir"):
            final_dir = result["final_set_dir"]
            ch = (self.bset_choices or {}).get(dk)
            if ch and ch.get("set_dir") and os.path.normpath(ch["set_dir"]) == os.path.normpath(plan["set_dir"]):
                ch["set_dir"] = final_dir
                if ch.get("base_dir") and os.path.normpath(ch["base_dir"]) == os.path.normpath(
                    plan["target"]["path"]
                ):
                    ch["base_dir"] = final_dir
                elif ch.get("base_dir") and os.path.normpath(ch["base_dir"]) == os.path.normpath(
                    plan["promote_full"]["path"]
                ):
                    ch["base_dir"] = final_dir
        elif mode == "delete_entire_set":
            ch = (self.bset_choices or {}).get(dk)
            if ch and ch.get("set_dir") and os.path.normpath(ch["set_dir"]) == os.path.normpath(plan["set_dir"]):
                self.bset_choices[dk] = {"action": "new_full", "set_dir": None, "base_dir": None}
        else:
            ch = (self.bset_choices or {}).get(dk)
            if ch and ch.get("base_dir") and os.path.normpath(ch["base_dir"]) == os.path.normpath(
                plan["target"]["path"]
            ):
                ch["base_dir"] = None

        self._bset_status_text = _("Deleted backup point (freed {size}).").format(size=reclaimed)
        parent = self._get_backup_parent_dir()
        if parent:
            self._start_backup_set_fast_scan(parent)
        else:
            self._update_backup_set_widgets()
        return False

    def _render_timeline_blocks(self, box, model, dk=None, entry=None):
        """Draw the 2-row Full-anchored branching timeline into `box` (no Diff->Diff arrows).

        Returns True when a second (Differential) row was drawn, so the caller can size
        the scrolled window from what is really on screen.
        """
        esc = GObject.markup_escape_text
        for child in list(box.get_children()):
            box.remove(child)
            child.destroy()
        if not model:
            return False
        ui_mod = globals().get("ui_visuals")
        busy = bool(getattr(self, "diff_bhash_build_in_progress", False)) or bool(
            getattr(self, "_bset_delete_in_progress", False)
        )
        action = model.get("action")
        groups = list(model.get("groups") or [])
        blocked = bool(model.get("blocked"))

        def _attach_button_press(ev, cb, *args):
            if hasattr(ev, "connect"):
                try:
                    from gi.repository import Gdk

                    if hasattr(ev, "add_events"):
                        ev.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
                except Exception:
                    pass
                ev.connect("button-press-event", cb, *args)

        def _make_card_box(classes, top_txt, sub_txt, badge_txt=None, point=None, click_cb=None, del_point=None, tip_txt=""):
            wrap = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
            self._add_css_class(wrap, *classes)
            ev = Gtk.EventBox()
            if hasattr(ev, "set_visible_window"):
                ev.set_visible_window(False)
            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            inner.set_border_width(2)
            top = Gtk.Label()
            top.set_markup("<small><b>" + esc(top_txt) + "</b></small>")
            inner.pack_start(top, False, False, 0)
            if sub_txt:
                sub = Gtk.Label()
                sub.set_markup("<small>" + esc(sub_txt) + "</small>")
                inner.pack_start(sub, False, False, 0)
            if badge_txt:
                bl = Gtk.Label()
                bl.set_markup("<small><b>" + esc(badge_txt) + "</b></small>")
                inner.pack_start(bl, False, False, 0)
            ev.add(inner)
            if tip_txt:
                wrap.set_tooltip_text(tip_txt)
            if click_cb is not None and point is not None:
                _attach_button_press(ev, click_cb, dk, entry, point)
            wrap.pack_start(ev, True, True, 0)
            if del_point is not None and dk is not None and entry is not None:
                del_btn = Gtk.Button(label="×")
                if hasattr(del_btn, "set_relief") and hasattr(Gtk, "ReliefStyle"):
                    del_btn.set_relief(Gtk.ReliefStyle.NONE)
                if hasattr(del_btn, "set_can_focus"):
                    del_btn.set_can_focus(False)
                if hasattr(del_btn, "set_valign") and hasattr(Gtk, "Align"):
                    del_btn.set_valign(Gtk.Align.START)
                self._add_css_class(del_btn, "rz-tl-del-btn")
                del_btn.set_tooltip_text(_("Delete this backup point from disk…"))
                del_btn.set_sensitive(not busy)
                del_btn.connect("clicked", self._on_backup_timeline_delete_clicked, dk, entry, del_point)
                wrap.pack_start(del_btn, False, False, 0)
            return wrap

        if action == "new_full" or not groups:
            grp_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            self._add_css_class(grp_box, "rz-tl-group-this")
            card = _make_card_box(
                ["rz-tl-block", "rz-tl-this"],
                "● F1 · " + _("This backup"),
                _("Full, new folder"),
            )
            grp_box.pack_start(card, False, False, 0)
            box.pack_start(grp_box, False, False, 0)
            box.show_all()
            return False

        has_base_group = any((g.get("full") or {}).get("is_base") for g in groups)
        drew_diff_row = False
        for gidx, grp in enumerate(groups):
            if gidx:
                div = Gtk.Label(label="▸")
                self._add_css_class(div, "rz-tl-divider")
                box.pack_start(div, False, False, 0)

            grp_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            self._add_css_class(grp_box, "rz-tl-group")

            f_item = grp.get("full")
            g_label = grp.get("label") or "?"
            full_widget = None
            is_active_base = bool(f_item and f_item.get("is_base"))

            if f_item is not None:
                fpt = f_item["point"]
                f_complete = bool(f_item.get("complete", True))
                can_click_full = (
                    dk is not None
                    and entry is not None
                    and f_complete
                    and not entry.get("not_indexable_reason")
                )
                classes = ["rz-tl-block"]
                if is_active_base:
                    classes.append("rz-tl-base")
                elif not f_complete:
                    classes.append("rz-tl-incomplete")
                elif can_click_full:
                    classes.append("rz-tl-clickable")
                f_size = (
                    self._format_bytes(fpt["size_bytes"])
                    if fpt.get("size_bytes") is not None
                    else ""
                )
                sub_parts = [f_item.get("type_text") or ""]
                if f_size:
                    sub_parts.append(f_size)
                f_tip = fpt.get("path") or ""
                if not f_complete and fpt.get("incomplete_reason"):
                    f_tip += "\n" + _("Incomplete: {reason}").format(reason=fpt["incomplete_reason"])
                elif can_click_full:
                    f_tip += "\n" + _("Click to use this Full point as the Differential base")
                full_widget = _make_card_box(
                    classes,
                    "● "
                    + g_label
                    + " · "
                    + f_item["time_text"]
                    + (" [" + _("Base") + "]" if is_active_base else ""),
                    " · ".join(p for p in sub_parts if p),
                    badge_txt=None,
                    point=fpt,
                    click_cb=self._on_backup_timeline_node_clicked if can_click_full else None,
                    del_point=fpt,
                    tip_txt=f_tip,
                )
                full_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
                if hasattr(full_row, "set_halign") and hasattr(Gtk, "Align"):
                    full_row.set_halign(Gtk.Align.CENTER)
                full_row.pack_start(full_widget, False, False, 0)
                grp_box.pack_start(full_row, False, False, 0)

            d_items = list(grp.get("diffs") or [])
            show_pending_here = (
                action == "existing_diff"
                and not blocked
                and (is_active_base or (not has_base_group and gidx == len(groups) - 1))
            )

            if d_items or show_pending_here:
                diff_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                if hasattr(diff_row, "set_halign") and hasattr(Gtk, "Align"):
                    diff_row.set_halign(Gtk.Align.CENTER)
                child_widgets = []
                pending_idx = None
                for d_item in d_items:
                    dpt = d_item["point"]
                    d_complete = bool(d_item.get("complete", True))
                    d_classes = ["rz-tl-block"]
                    if not d_complete:
                        d_classes.append("rz-tl-incomplete")
                    elif dk is not None and entry is not None:
                        d_classes.append("rz-tl-clickable")
                    d_size = (
                        self._format_bytes(dpt["size_bytes"])
                        if dpt.get("size_bytes") is not None
                        else ""
                    )
                    d_sub_parts = [d_item.get("type_text") or _("Diff")]
                    if g_label != "?":
                        d_sub_parts.append(_("Base {label}").format(label=g_label))
                    if d_size:
                        d_sub_parts.append(d_size)
                    d_tip = dpt.get("path") or ""
                    if not d_complete and dpt.get("incomplete_reason"):
                        d_tip += "\n" + _("Incomplete: {reason}").format(
                            reason=dpt["incomplete_reason"]
                        )
                    else:
                        d_tip += "\n" + _(
                            "1-hop differential of {label} (click × to delete this point)"
                        ).format(label=g_label)
                    dw = _make_card_box(
                        d_classes,
                        "▲ " + d_item["time_text"],
                        " · ".join(p for p in d_sub_parts if p),
                        point=dpt,
                        click_cb=self._on_backup_timeline_diff_clicked if (dk is not None and entry is not None) else None,
                        del_point=dpt,
                        tip_txt=d_tip,
                    )
                    child_widgets.append(dw)
                    diff_row.pack_start(dw, False, False, 0)

                if show_pending_here:
                    pending_idx = len(child_widgets)
                    pw = _make_card_box(
                        ["rz-tl-block", "rz-tl-this"],
                        "◌ " + _("This backup"),
                        _("Differential · Base {label}").format(label=g_label),
                    )
                    child_widgets.append(pw)
                    diff_row.pack_start(pw, False, False, 0)

                if ui_mod is not None and full_widget is not None:
                    bus_da, _bus_state = ui_mod.make_branch_bus_widget(
                        full_widget,
                        child_widgets,
                        active_index=pending_idx,
                        active_color=(0.76, 0.25, 0.05),
                    )
                    if bus_da is not None:
                        grp_box.pack_start(bus_da, False, False, 0)
                grp_box.pack_start(diff_row, False, False, 0)
                drew_diff_row = True

            box.pack_start(grp_box, False, False, 0)

        if action == "existing_full" or (action == "existing_diff" and blocked):
            div = Gtk.Label(label="▸")
            self._add_css_class(div, "rz-tl-divider")
            box.pack_start(div, False, False, 0)
            p_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            self._add_css_class(p_box, "rz-tl-group-this")
            next_idx = sum(1 for g in groups if g.get("full") is not None) + 1
            if action == "existing_diff" and blocked:
                top_t = "◌ " + _("This backup")
                sub_t = _("Differential (not possible)")
            else:
                top_t = "● F{n} · ".format(n=next_idx) + _("This backup")
                sub_t = _("Full (new standalone base)")
            p_card = _make_card_box(["rz-tl-block", "rz-tl-this"], top_t, sub_t)
            p_box.pack_start(p_card, False, False, 0)
            box.pack_start(p_box, False, False, 0)

        box.show_all()
        return drew_diff_row

    def _update_backup_set_widgets(self):
        esc = GObject.markup_escape_text
        building = bool(getattr(self, "diff_bhash_build_in_progress", False)) or bool(
            getattr(self, "_bset_delete_in_progress", False)
        )
        needs_drives = []
        for dk, card in (getattr(self, "bset_cards", None) or {}).items():
            entries = (self.bset_entries_by_drive or {}).get(dk) or []
            choice = (self.bset_choices or {}).get(dk) or {}
            for set_dir, button in card["build_buttons"].items():
                entry = find_backup_set_entry(entries, set_dir)
                eff = (
                    backup_set_entry_for_base(entry, choice.get("base_dir"))
                    if choice.get("action") == "existing_diff"
                    and choice.get("set_dir") == set_dir
                    and choice.get("base_dir")
                    else entry
                )
                show = bool(eff and eff.get("missing_images") and not eff.get("drifted"))
                button.set_visible(show)
                button.set_sensitive(show and not building)
            for (action, set_dir), radio in card["radios"].items():
                disabled = action == "existing_diff" and set_dir in card.get("diff_disabled", ())
                radio.set_sensitive(not building and not disabled)
            # Not selected folders: one summary line; the selected one has the timeline.
            selected_dir = choice.get("set_dir") if choice.get("action") != "new_full" else None
            for set_dir, summary in (card.get("summary_labels") or {}).items():
                summary.set_visible(set_dir != selected_dir)
            model, title, markup = self._backup_set_card_view(dk)
            active_entry = find_backup_set_entry(entries, selected_dir) if selected_dir else None
            card["timeline_model"] = model
            card["timeline_title"].set_markup("<small><b>" + esc(title) + "</b></small>")
            card["timeline_title"].set_visible(bool(model))
            drew_two_rows = self._render_timeline_blocks(card["timeline_box"], model, dk=dk, entry=active_entry)
            card["timeline_box"].set_visible(bool(model))
            if card.get("timeline_scrolled") is not None:
                tsc = card["timeline_scrolled"]
                # Size from what _render_timeline_blocks really drew (a Differential row,
                # including the pending "This backup" Diff), not from a second copy of its rules.
                has_two_rows = bool(model) and drew_two_rows is True
                if hasattr(tsc, "set_min_content_height") and hasattr(tsc, "set_max_content_height"):
                    if has_two_rows:
                        tsc.set_max_content_height(132)
                        tsc.set_min_content_height(108)
                    else:
                        tsc.set_min_content_height(54)
                        tsc.set_max_content_height(74)
                tsc.set_visible(bool(model))
            card["plan_label"].set_markup(markup)
            if choice.get("action") == "existing_diff":
                entry = backup_set_entry_for_base(
                    find_backup_set_entry(entries, choice.get("set_dir")),
                    choice.get("base_dir"),
                )
                if entry and entry.get("missing_images") and not entry.get("drifted"):
                    needs_drives.append((dk, backup_set_index_state(entry)["state"]))
        batch = backup_set_batch_row(needs_drives)
        status_text = getattr(self, "_bset_status_text", "") or ""
        batch_box = getattr(self, "bset_batch_box", None)
        if batch_box is not None:
            batch_box.set_visible(batch["visible"])
            if self.bset_batch_label is not None:
                # One row: the index state per drive, plus the last build result
                # (the separate status line is hidden meanwhile, saves a row at 734 px).
                markup = "\n".join("<b>" + esc(line) + "</b>" for line in batch["lines"])
                if status_text:
                    # Own line: glued to the bold index line it read as one sentence.
                    markup += "\n<small>" + esc(status_text) + "</small>"
                self.bset_batch_label.set_markup(markup)
            if self.bset_batch_button is not None:
                self.bset_batch_button.set_label(batch["button"])
                self.bset_batch_button.set_sensitive(batch["visible"] and not building)
        status = getattr(self, "bset_status_label", None)
        if status is not None:
            if status_text:
                status.set_text(status_text)
            status.set_visible(bool(status_text) and not (batch_box is not None and batch["visible"]))
        problem_label = getattr(self, "bset_dest_problem_label", None)
        if problem_label is not None:
            problem = (getattr(self, "bset_scan", None) or {}).get("destination_problem")
            if problem:
                problem_label.set_markup("<b>" + esc(problem.get("message") or "") + "</b>")
            problem_label.set_visible(bool(problem))
        footer = getattr(self, "bset_footer_label", None)
        if footer is not None:
            scan = getattr(self, "bset_scan", None) or {}
            text = _(
                "By default each drive saves only its changes into its newest backup folder (a new backup folder when none matches). Folders are matched to each drive by partition UUID, drive name and model/size."
            )
            other = int(scan.get("other_backups_count") or 0)
            if other:
                text = join_sentences(text, _(
                    "Backup folders of other computers or drives are not listed: {count}."
                ).format(count=other))
            legacy = int(scan.get("legacy_flat_diff_count") or 0)
            if legacy:
                text = join_sentences(text, _(
                    "Older v2.0-v2.2 differential folders stay restorable from Restore / Verify: {count}."
                ).format(count=legacy))
            footer.set_markup("<small>" + esc(text) + "</small>")

    def get_backup_set_choices(self):
        """Return (OrderedDict[drive_key -> choice], None) or (None, error_message)."""
        keys = self._get_backup_drive_keys()
        current = getattr(self, "bset_choices", None) or {}
        choices = collections.OrderedDict()
        for dk in keys:
            choices[dk] = dict(current.get(dk) or {"action": "new_full", "set_dir": None})
        error = validate_backup_set_choices(
            keys,
            choices,
            getattr(self, "bset_entries_by_drive", None) or {},
            destination_problem=(getattr(self, "bset_scan", None) or {}).get("destination_problem"),
        )
        if error is not None:
            return None, error
        return choices, None

    def get_differential_backup_selection(self):
        """Return (diff_selection_or_None, error_message_or_None) for the Step 4 cards.

        None when no drive uses Differential; otherwise a candidate-style dict
        whose `base_dirs_by_drive` only contains the Differential drives.
        """
        choices, error = self.get_backup_set_choices()
        if error is not None:
            return None, error
        try:
            return (
                build_backup_set_diff_selection(
                    self._get_backup_drive_keys(), choices, self.bset_entries_by_drive
                ),
                None,
            )
        except BackupSetSelectionError as exc:
            return None, str(exc)

    def get_differential_partition_preview(self, candidate=None):
        """build_differential_partition_preview() for the drives that have a base."""
        if candidate is None:
            candidate = getattr(self, "diff_selection", None)
        base_drives = list(((candidate or {}).get("base_dirs_by_drive") or {}).keys())
        parts_by_drive = getattr(self, "partitions_to_backup_by_drive", None) or {}
        return build_differential_partition_preview(
            base_drives,
            {dk: parts_by_drive.get(dk) or {} for dk in base_drives},
            candidate,
        )

    @staticmethod
    def _format_bytes(num_bytes):
        try:
            return Utility.human_readable_filesize(int(num_bytes))
        except Exception:
            return str(num_bytes) + " B"

    # ------------------------------------------------------------------
    # Live "Build Base Index (.rzbhash)..." (background thread)
    # ------------------------------------------------------------------

    @staticmethod
    def collect_missing_bhash_work(candidate):
        """Ordered, de-duplicated [(drive_key, base_dir, PtclImageSet), ...]."""
        work = []
        seen = set()
        for dk, items in ((candidate or {}).get("missing_bhash_by_drive") or {}).items():
            for base_dir, images in items or []:
                for img in images or []:
                    key = (os.path.normpath(base_dir), img.short_part)
                    if key in seen:
                        continue
                    seen.add(key)
                    work.append((dk, base_dir, img))
        return work

    def _backup_set_missing_work(self, targets):
        """[(drive_key, backup_set_entry), ...] -> collect_missing_bhash_work() list."""
        merged = {"missing_bhash_by_drive": collections.OrderedDict()}
        for dk, entry in targets:
            if not entry or entry.get("drifted") or not entry.get("missing_images"):
                continue
            merged["missing_bhash_by_drive"].setdefault(dk, []).append(
                (entry.get("latest_full_dir"), list(entry["missing_images"]))
            )
        return self.collect_missing_bhash_work(merged)

    def _on_build_set_index_clicked(self, button, dk, set_dir):
        """Inline per-folder button: index that folder's active Full point."""
        entry = find_backup_set_entry((self.bset_entries_by_drive or {}).get(dk), set_dir)
        choice = (getattr(self, "bset_choices", None) or {}).get(dk) or {}
        if choice.get("action") == "existing_diff" and choice.get("set_dir") == set_dir and choice.get("base_dir"):
            entry = backup_set_entry_for_base(entry, choice.get("base_dir"))
        self._confirm_and_start_bhash_build(self._backup_set_missing_work([(dk, entry)]))

    def _on_build_all_missing_indexes_clicked(self, button):
        """Batch button: index every differential base chosen on the cards."""
        targets = []
        for dk, choice in (self.bset_choices or {}).items():
            if (choice or {}).get("action") == "existing_diff":
                entry = find_backup_set_entry(
                    (self.bset_entries_by_drive or {}).get(dk), choice.get("set_dir")
                )
                entry = backup_set_entry_for_base(entry, choice.get("base_dir"))
                targets.append((dk, entry))
        self._confirm_and_start_bhash_build(self._backup_set_missing_work(targets))

    def _on_build_base_index_clicked(self, button):
        """Backwards-compatible name: same as the batch button."""
        self._on_build_all_missing_indexes_clicked(button)

    def _confirm_and_start_bhash_build(self, work):
        if getattr(self, "diff_bhash_build_in_progress", False) or getattr(
            self, "_bset_delete_in_progress", False
        ):
            return
        if not work:
            self._update_backup_set_widgets()
            return
        base_dirs = []
        for _dk, base_dir, _img in work:
            if base_dir not in base_dirs:
                base_dirs.append(base_dir)
        read_only = [d for d in base_dirs if not os.access(d, os.W_OK | os.X_OK)]
        if read_only:
            ErrorMessageModalPopup(
                self.builder,
                _(
                    "Cannot build the index: the base backup folder is read-only (or not writable):\n\n{folders}\n\nNothing was changed. Choose Full or New backup folder, or a base backup on a writable drive."
                ).format(folders="\n".join(read_only)),
            )
            return
        total_bytes = 0
        for _dk, _base_dir, img in work:
            for path in img.split_paths:
                try:
                    total_bytes += os.path.getsize(path)
                except OSError:
                    pass
        message = _(
            "Partitions to index: {parts}\nBackup data to read: {size}\nIn:\n{folders}\n\nYour backup files are only read, never changed; only small index files (Info-bhash-<partition>.rzbhash) are added. You can cancel at any time: finished partitions keep their index."
        ).format(
            parts=", ".join(img.short_part for _dk, _b, img in work),
            size=self._format_bytes(total_bytes),
            folders="\n".join(base_dirs),
        )
        dialog = Gtk.MessageDialog(
            transient_for=self._get_builder_object("main_window"),
            modal=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.OK_CANCEL,
            text=_("Build the index of the base backup?"),
        )
        dialog.format_secondary_text(message)
        try:
            response = dialog.run()
        finally:
            dialog.destroy()
        if response != Gtk.ResponseType.OK:
            return
        self._start_bhash_build(work, total_bytes)

    def _start_bhash_build(self, work, total_bytes):
        cancel_event = threading.Event()
        state = {
            "work": work,
            "total_bytes": max(int(total_bytes), 1),
            "done_before": 0,
            "start": time.monotonic(),
            "cancel_event": cancel_event,
            "built": [],
            "skipped": [],
            "errors": [],
            "cancelled": False,
            # Every card's choice, restored after the re-scan (Needs -> Ready).
            "choices": collections.OrderedDict(
                (dk, dict(choice))
                for dk, choice in (getattr(self, "bset_choices", None) or {}).items()
            ),
        }
        dialog = Gtk.Dialog(
            title=_("Building the index of the base backup"),
            transient_for=self._get_builder_object("main_window"),
            modal=True,
        )
        dialog.set_default_size(560, -1)
        dialog.set_deletable(False)
        cancel_button = dialog.add_button(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL)
        box = dialog.get_content_area()
        box.set_spacing(8)
        box.set_border_width(12)
        part_label = Gtk.Label(label=_("Preparing…"))
        part_label.set_xalign(0.0)
        part_label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        progress_bar = Gtk.ProgressBar()
        progress_bar.set_show_text(True)
        stats_label = Gtk.Label(label="")
        stats_label.set_xalign(0.0)
        note_label = Gtk.Label(
            label=_("Original backup files are only read, never modified.")
        )
        note_label.set_xalign(0.0)
        for widget in (part_label, progress_bar, stats_label, note_label):
            box.pack_start(widget, False, False, 0)
        state.update(
            dialog=dialog,
            part_label=part_label,
            progress_bar=progress_bar,
            stats_label=stats_label,
            cancel_button=cancel_button,
        )

        def _request_cancel(*_args):
            if not cancel_event.is_set():
                cancel_event.set()
                part_label.set_text(_("Cancelling… (finishing the current block)"))
                cancel_button.set_sensitive(False)
            return True  # keep the dialog until the worker has stopped

        dialog.connect("response", _request_cancel)
        dialog.connect("delete-event", _request_cancel)
        dialog.show_all()
        self._diff_bhash_build_state = state
        self.diff_bhash_build_in_progress = True
        self._update_backup_set_widgets()
        thread = threading.Thread(
            target=self._bhash_build_worker, args=(state,), name="rzbhash-build"
        )
        thread.daemon = True
        state["thread"] = thread
        thread.start()

    def _bhash_build_worker(self, state):
        """Background thread: never touches GTK, only queues GLib.idle_add updates."""
        work = state["work"]
        cancel_event = state["cancel_event"]
        total = len(work)
        try:
            for i, (_dk, base_dir, img) in enumerate(work, start=1):
                if cancel_event.is_set():
                    state["cancelled"] = True
                    break
                title = "[{i}/{n}] {part} ({fs})".format(
                    i=i, n=total, part=img.short_part, fs=img.fs
                )
                part_bytes = 0
                for path in img.split_paths:
                    try:
                        part_bytes += os.path.getsize(path)
                    except OSError:
                        pass
                base_done = state["done_before"]
                GLib.idle_add(self._bhash_build_progress_ui, state, title, 0, base_done)
                out_path = os.path.join(base_dir, block_hash.bhash_index_filename(img.short_part))
                seekidx = os.path.join(base_dir, "Info-seekidx-" + img.short_part + ".rzidx")

                def _progress(done, _total, _decompressed, _title=title, _base=base_done):
                    GLib.idle_add(self._bhash_build_progress_ui, state, _title, int(done), _base)

                try:
                    idx = block_hash.build_bhash_from_splits(
                        img.split_paths,
                        img.compression,
                        out_path,
                        seekidx_path=seekidx if os.path.isfile(seekidx) else None,
                        progress_cb=_progress,
                        cancel_event=cancel_event,
                    )
                except block_hash.BhashBuildCancelledError:
                    state["cancelled"] = True
                    break
                except Exception as exc:
                    traceback.print_exc()
                    state["errors"].append("{part}: {err}".format(part=img.short_part, err=exc))
                else:
                    if idx is None:
                        state["skipped"].append(img.short_part)
                    else:
                        state["built"].append(img.short_part)
                state["done_before"] = base_done + part_bytes
        except Exception as exc:
            traceback.print_exc()
            state["errors"].append(str(exc))
        finally:
            # Always close the dialog / re-enable the UI, whatever happened.
            GLib.idle_add(self._on_bhash_build_finished, state)

    def _bhash_build_progress_ui(self, state, title, current_done, done_before=0):
        """GTK main thread: refresh the progress dialog."""
        if state.get("finished"):
            return False
        done = int(done_before) + max(0, int(current_done))
        total = state["total_bytes"]
        fraction = min(1.0, done / float(total))
        elapsed = max(time.monotonic() - state["start"], 1e-6)
        rate = done / elapsed
        if not state["cancel_event"].is_set():
            state["part_label"].set_text(title)
        state["progress_bar"].set_fraction(fraction)
        state["progress_bar"].set_text("{:.0f}%".format(fraction * 100.0))
        eta = (total - done) / rate if rate > 0 else 0
        state["stats_label"].set_text(
            _("{done} / {total} read · {rate:.1f} MB/s · ETA {eta}").format(
                done=self._format_bytes(done),
                total=self._format_bytes(total),
                rate=rate / 1e6,
                eta="{:d}:{:02d}".format(int(eta) // 60, int(eta) % 60),
            )
        )
        return False

    def _on_bhash_build_finished(self, state):
        """GTK main thread: close the dialog, re-scan, keep every card's choice."""
        state["finished"] = True
        self.diff_bhash_build_in_progress = False
        dialog = state.get("dialog")
        if dialog is not None:
            dialog.destroy()
        saved = state.get("choices")
        if saved:
            self.bset_choices = collections.OrderedDict(
                (dk, dict(choice)) for dk, choice in saved.items()
            )
        # Same destination folder: the choices are kept and the cards now show Ready.
        self.refresh_backup_set_cards(preserve_selection=True)
        none = _("none")
        sentences = [
            _("Index built for: {parts}.").format(parts=", ".join(state["built"]) or none)
        ]
        if state["skipped"]:
            sentences.append(
                _("Could not be indexed (not Partclone v0002): {parts}.").format(
                    parts=", ".join(state["skipped"])
                )
            )
        cancel_info = None
        if state["cancelled"]:
            cancel_info = bhash_build_cancel_summary(
                state["work"],
                state["built"],
                state["skipped"],
                state["errors"],
                index_state=self._bhash_work_index_state(state["work"]),
            )
            sentences.append(
                _("Index building was cancelled; not finished: {parts}.").format(
                    parts=", ".join(cancel_info["left"]) or none
                )
            )
        summary = join_sentences(*sentences)
        if state["errors"]:
            ErrorMessageModalPopup(
                self.builder,
                _("{summary}\n\nErrors (these partitions are saved as a full copy):\n{errors}").format(
                    summary=summary, errors="\n".join(state["errors"])
                ),
            )
        elif cancel_info is not None:
            self._show_bhash_cancel_summary(cancel_info)
        self._bset_status_text = summary
        status = getattr(self, "bset_status_label", None)
        if status is not None:
            status.set_text(summary)
        self._update_backup_set_widgets()  # status line or batch row (whichever is shown)
        return False

    def _bhash_work_index_state(self, work):
        """Index state of the base(s) of `work` after the re-scan.

        "partial" as soon as one base kept a partial index (its card then shows
        Continue Building Index…), "none" when no base has any index, else the
        state of the first base found.
        """
        states = []
        for dk, base_dir, _img in work or []:
            norm = os.path.normpath(base_dir or "")
            for entry in (getattr(self, "bset_entries_by_drive", None) or {}).get(dk) or []:
                eff = backup_set_entry_for_base(entry, base_dir)
                if os.path.normpath(eff.get("latest_full_dir") or "") == norm:
                    states.append(backup_set_index_state(eff)["state"])
                    break
        if "partial" in states:
            return "partial"
        if states and all(state == "none" for state in states):
            return "none"
        return states[0] if states else "partial"

    def _show_bhash_cancel_summary(self, info):
        """Short non-blocking note after Build Index was cancelled (what is kept / left)."""
        try:
            dialog = Gtk.MessageDialog(
                transient_for=self._get_builder_object("main_window"),
                modal=True,
                message_type=Gtk.MessageType.INFO,
                buttons=Gtk.ButtonsType.OK,
                text=info["title"],
            )
            dialog.format_secondary_text(info["text"])
            dialog.connect("response", lambda d, *_a: d.destroy())
            dialog.show()
            self._bhash_cancel_dialog = dialog
        except Exception:
            traceback.print_exc()

    # ------------------------------------------------------------------
    # SeekZilla v2.3: Backup Step 5 naming + live destination preview
    # ------------------------------------------------------------------

    def _get_step5_choices(self):
        keys = self._get_backup_drive_keys()
        source = getattr(self, "bset_confirmed_choices", None) or getattr(
            self, "bset_choices", None
        ) or {}
        return keys, collections.OrderedDict(
            (dk, dict(source.get(dk) or {"action": "new_full", "set_dir": None}))
            for dk in keys
        )

    def get_backup_step5_default_name(self, timestamp_str=None):
        if timestamp_str is None:
            timestamp_str = datetime.today().strftime("%Y-%m-%d-%H%M")
        _keys, choices = self._get_step5_choices()
        return backup_set.default_step5_name(choices, timestamp_str)

    def get_backup_destination_plan(self, folder_name=None):
        """backup_set.plan_backup_destinations() for the Step 4 choices: (plan, error)."""
        if folder_name is None:
            entry = self._get_builder_object("backup_name")
            folder_name = entry.get_text() if entry is not None else ""
        keys, choices = self._get_step5_choices()
        try:
            return backup_set.plan_backup_destinations(
                self._get_backup_parent_dir(), folder_name, keys, choices
            )
        except Exception as exc:
            traceback.print_exc()
            return None, str(exc)

    def _update_backup_step5_preview(self):
        label = getattr(self, "backup_step5_preview_label", None)
        if label is None:
            return
        esc = GObject.markup_escape_text
        plan, error = self.get_backup_destination_plan()
        lines = [
            "<b>"
            + esc(_("Destination preview"))
            + "</b> "
            + esc(_("(updates as you type):"))
        ]
        if error is not None:
            lines.append("<b>" + esc(error) + "</b>")
        else:
            tags = {
                "new_full": _("New backup folder"),
                "existing_full": _("Full"),
                "existing_diff": _("Differential"),
            }
            conflicts = {os.path.normpath(p) for p in plan["existing_conflicts"]}
            for dk, dest in plan["dest_dirs_by_drive"].items():
                line = "{dk} [{tag}] → {dest}".format(
                    dk=dk, tag=tags.get(plan["modes_by_drive"].get(dk), "?"), dest=dest
                )
                if os.path.normpath(dest) in conflicts:
                    line += "   " + _("(already exists)")
                lines.append("<tt>" + esc(line) + "</tt>")
            for dk, base in plan["diff_base_dirs_by_drive"].items():
                lines.append(
                    "<small>"
                    + esc(
                        _("{dk}: only the changes since this base backup are saved: {base}").format(
                            dk=dk, base=base
                        )
                    )
                    + "</small>"
                )
            if conflicts:
                lines.append(
                    "<b>"
                    + esc(
                        _(
                            "A destination folder with this name already exists: please choose a different name."
                        )
                    )
                    + "</b>"
                )
        label.set_markup("\n".join(lines))

    def _backup_choice_lines(self, indexed=False):
        """[(drive_key, description)] of the confirmed Step 4 choices (Step 7)."""
        choices = getattr(self, "bset_confirmed_choices", None)
        if not choices:
            return []
        lines = []
        for dk in self._get_backup_drive_keys():
            choice = choices.get(dk) or {"action": "new_full"}
            entry = find_backup_set_entry(
                (getattr(self, "bset_entries_by_drive", None) or {}).get(dk),
                choice.get("set_dir"),
            )
            lines.append((dk, backup_set_choice_description(choice, entry, indexed=indexed)))
        return lines

    def get_backup_mode_markup(self):
        """Pango markup describing every drive's backup mode (Backup Step 7)."""
        esc = GObject.markup_escape_text
        heading = esc(_("Backup Mode:"))
        selection = getattr(self, "diff_selection", None)
        compression_format = (getattr(self, "compression_dict", None) or {}).get("format")
        indexed = compression_format in ("zstd", "gzip")
        choice_lines = self._backup_choice_lines(indexed=indexed)
        if choice_lines:
            if len(choice_lines) == 1:
                # join_sentences: "Label: value" in English, no space after the
                # full-width colon in Chinese.
                text = join_sentences("<b>" + heading + "</b>", esc(choice_lines[0][1]))
            else:
                text = "<b>" + heading + "</b>\n" + "\n".join(
                    "    " + esc(_("{drive}: {description}").format(drive=dk, description=desc))
                    for dk, desc in choice_lines
                )
        elif selection is None:
            mode = _("Full (Seekable Index + 1 MiB Block-Hash)") if indexed else _("Full")
            return join_sentences("<b>" + heading + "</b>", esc(mode))
        else:
            base_dirs = selection.get("base_dirs_by_drive") or {}
            base_names = [
                (dk + ": " if len(base_dirs) > 1 else "")
                + os.path.basename(os.path.normpath(path))
                for dk, path in base_dirs.items()
            ]
            text = join_sentences(
                "<b>" + heading + "</b>",
                esc(_("Differential (Base: {base})").format(base=", ".join(base_names))),
            )
        if selection is None:
            return text
        if not indexed:
            text += "\n" + esc(
                _(
                    "Saving only the changes requires zstd or gzip compression; every partition is saved as a full copy."
                )
            )
            return text
        try:
            preview = self.get_differential_partition_preview(selection)
        except Exception:
            traceback.print_exc()
            preview = None
        if preview is not None:
            text += (
                "\n<b>"
                + esc(_("What is saved for each partition (differential drives):"))
                + "</b>\n"
                + esc(preview["summary_text"])
            )
        return text

    def confirm_backup_configuration(self):
        description = GObject.markup_escape_text(self.destination_partition_description)
        compression_string = (
            "<b>"
            + _("Compression format: ")
            + "</b>"
            + self.compression_dict["format"]
            + ", "
            + _("Compression level: ")
            + str(self.compression_dict["level"])
        )
        compression_string += "\n" + self.get_backup_mode_markup()
        drive_order = self.get_drive_order_markup()
        if drive_order:
            compression_string += "\n" + drive_order
        source_drive_heading = GObject.markup_escape_text(_("Source drive"))
        backup_partitions_heading = GObject.markup_escape_text(
            _("Backing up the following partition(s)")
        )
        # The colon is translatable too (Chinese uses a full-width colon).
        backup_partitions_line = _("{label}:").format(
            label="<b>" + backup_partitions_heading + "</b>"
        )

        active_drives = self.active_backup_drive_keys or self.selected_drive_keys
        if len(active_drives) > 1:
            sections = []
            total = len(active_drives)
            for idx, dk in enumerate(active_drives, start=1):
                meta = self.selected_drives_meta.get(dk, {})
                number = GObject.markup_escape_text(meta.get("number", dk) or dk)
                size = GObject.markup_escape_text(meta.get("capacity", "") or "")
                raw_model = meta.get("model")
                model = (
                    "" if raw_model is None else GObject.markup_escape_text(raw_model)
                )
                drive_parts = self.partitions_to_backup_by_drive.get(dk, {})
                part_lines = ""
                for pkey, pval in drive_parts.items():
                    part_lines += (
                        "    "
                        + GObject.markup_escape_text(pkey)
                        + ":  "
                        + GObject.markup_escape_text(pval["description"])
                        + "\n"
                    )
                dest_line = GObject.markup_escape_text(
                    _(
                        "The backup image will be written into folder {dest_dir} on {description}"
                    ).format(
                        dest_dir=self.dest_dirs_by_drive.get(dk, self.dest_dir),
                        description=self.destination_partition_description,
                    )
                )
                sections.append(
                    f"<b>[{idx}/{total}] {source_drive_heading}</b> {number} [{size}] ({model})\n"
                    f"{backup_partitions_line}\n"
                    f"{part_lines}"
                    f"<b>{dest_line}</b>"
                )
            text_to_display = (
                "\n" + "\n\n".join(sections) + f"\n\n{compression_string}\n"
            )
        else:
            number = GObject.markup_escape_text(
                self.selected_drive_enduser_friendly_drive_number
            )
            _device = GObject.markup_escape_text(self.selected_drive_key)
            size = GObject.markup_escape_text(self.selected_drive_capacity)
            if self.selected_drive_model is None:
                model = ""
            else:
                model = GObject.markup_escape_text(self.selected_drive_model)
            partition_list_string = ""
            for key in self.partitions_to_backup.keys():
                partition_list_string += (
                    "    "
                    + GObject.markup_escape_text(key)
                    + ":  "
                    + GObject.markup_escape_text(
                        self.partitions_to_backup[key]["description"]
                    )
                    + "\n"
                )
            target_dir = self.dest_dirs_by_drive.get(
                self.selected_drive_key, self.dest_dir
            )
            backup_image_destination_heading = GObject.markup_escape_text(
                _(
                    "The backup image will be written into folder {dest_dir} on {description}"
                ).format(dest_dir=target_dir, description=description)
            )

            text_to_display = f"""
<b>{source_drive_heading}</b> {number} [{size}] ({model})

{backup_partitions_line}
{partition_list_string}

{compression_string}

<b>{backup_image_destination_heading}</b>
"""
        self.builder.get_object(
            "backup_step7_confirm_config_program_defined_text"
        ).set_markup(text_to_display)

    def confirm_restore_configuration(self):
        # number = GObject.markup_escape_text(self.selected_drive_enduser_friendly_drive_number)

        is_overwriting_base_destination = False
        print("Partitions to restore is " + str(self.partitions_to_restore))
        source_image_absolute_path = self.selected_image_absolute_path
        destination_drive_description = self.restore_destination_drive_desc
        restore_partition_list_string = ""
        for key in self.partitions_to_restore.keys():
            image_part_description = GObject.markup_escape_text(
                self.partitions_to_restore[key]["description"]
            )
            dest_key = GObject.markup_escape_text(
                self.partitions_to_restore[key]["dest_key"]
            )
            if Utility.is_base_device_node(dest_key):
                is_overwriting_base_destination = True
            dest_description = GObject.markup_escape_text(
                self.partitions_to_restore[key]["dest_description"]
            )
            restore_partition_list_string += (
                "    "
                + GObject.markup_escape_text(key)
                + " ("
                + image_part_description
                + ")  ---->  "
                + dest_key
                + " ("
                + dest_description
                + ")\n"
            )
        restore_partition_list_string += "\n"

        if self.is_overwriting_partition_table or is_overwriting_base_destination:
            overwriting_partition_table_string = (
                "<b>" + _("WILL BE OVERWRITING PARTITION TABLE") + "</b>"
            )
        else:
            overwriting_partition_table_string = _(
                "Will <b>NOT</b> be overwriting partition table"
            )

        source_image_heading = _("Source image")
        destination_drive_msg = _("Destination drive")
        restoring_following_partition_msg = _("Restoring the following partitions")
        restoring_following_partition_line = _("{label}:").format(
            label="<b>" + restoring_following_partition_msg + "</b>"
        )

        # SeekZilla v2.3: name the recovery point of a multi-point backup set.
        recovery_point_line = ""
        point = getattr(self, "selected_recovery_point", None)
        if point is not None and point.get("key") == self.selected_image_absolute_path:
            recovery_point_line = (
                "\n<b>"
                + _("Recovery point")
                + "</b> "
                + GObject.markup_escape_text(
                    recovery_point_summary(point)
                    + " · "
                    + recovery_point_folder_text(point)
                )
            )
        text_to_display = f"""
<b>{source_image_heading}</b> {source_image_absolute_path}{recovery_point_line}
<b>{destination_drive_msg}</b> {destination_drive_description}

{restoring_following_partition_line}
{restore_partition_list_string}

{overwriting_partition_table_string}
"""
        self.builder.get_object(
            "restore_step5_confirm_config_program_defined_text"
        ).set_markup(text_to_display)

    def confirm_clone_configuration(self):
        print("Partitions to clone is " + str(self.partitions_to_clone))
        is_overwriting_base_destination = False
        source_image_absolute_path = self.source_drive_metadata_only_image.absolute_path
        destination_drive_description = self.clone_destination_drive_desc
        clone_partition_list_string = ""
        for key in self.partitions_to_clone.keys():
            image_part_description = GObject.markup_escape_text(
                self.partitions_to_clone[key]["description"]
            )
            dest_key = GObject.markup_escape_text(
                self.partitions_to_clone[key]["dest_key"]
            )
            if Utility.is_base_device_node(dest_key):
                is_overwriting_base_destination = True
            dest_description = GObject.markup_escape_text(
                self.partitions_to_clone[key]["dest_description"]
            )
            clone_partition_list_string += (
                "    "
                + GObject.markup_escape_text(key)
                + " ("
                + image_part_description
                + ")  ---->  "
                + dest_key
                + " ("
                + dest_description
                + ")\n"
            )
        clone_partition_list_string += "\n"

        if self.is_overwriting_partition_table or is_overwriting_base_destination:
            overwriting_partition_table_string = (
                "<b>" + _("WILL BE OVERWRITING PARTITION TABLE") + "</b>"
            )
        else:
            overwriting_partition_table_string = _(
                "Will <b>NOT</b> be overwriting partition table"
            )

        source_image_heading = _("Source drive")
        destination_drive_msg = _("Destination drive")
        restoring_following_partition_msg = _("Cloning the following partitions")
        restoring_following_partition_line = _("{label}:").format(
            label="<b>" + restoring_following_partition_msg + "</b>"
        )

        text_to_display = f"""
<b>{source_image_heading}</b> {source_image_absolute_path}
<b>{destination_drive_msg}</b> {destination_drive_description}

{restoring_following_partition_line}
{clone_partition_list_string}

{overwriting_partition_table_string}
"""
        self.builder.get_object(
            "clone_step5_confirm_config_program_defined_text"
        ).set_markup(text_to_display)

    def find_network_share(self, button):
        # FIXME: Overhaul network share handling.
        ErrorMessageModalPopup(
            self.builder,
            _("Search network function is disabled and will be re-introduced in the next version.\n\nPlease enter the network details manually."),
        )

    def partition_selection_changed(self, treeselection):
        self.builder.get_object("button_mount").set_sensitive(True)

    def open_file_manager(self, button):
        if shutil.which("xdg-open") is None:
            ErrorMessageModalPopup(
                self.builder,
                _(
                    "Cannot launch file manager using xdg-open. "
                    "Please manually navigate to the following path using a file manager: {path}"
                ).format(path=IMAGE_EXPLORER_DIR),
            )
        else:
            target_user = "ubuntu"
            if not Utility.is_user_valid(target_user):
                print(target_user + " does not exist, using root")
                target_user = "root"
            is_success, failed_message = Utility.open_app_as_target_user(
                target_user, ["xdg-open", IMAGE_EXPLORER_DIR]
            )
            if not is_success:
                ErrorMessageModalPopup(self.builder, failed_message)

    # Callback for double click (row-activate).
    def row_activated_partition_selected(self, treeview, path, view_column):
        self.mount_partition(button=None)

    # Called via AreYouSure prompt
    def _mount_partition_confirmation_callback(self, is_affirmative):
        if is_affirmative:
            list_store, iters = self.get_rows(
                "image_explorer_image_partition_treeselection"
            )
            selected_partition_key = list_store.get(iters[0], 0)[0]
            self.image_explorer_manager.mount_partition(selected_partition_key)

    def mount_partition(self, button):
        list_store, iters = self.get_rows(
            "image_explorer_image_partition_treeselection"
        )
        selected_partition_key = list_store.get(iters[0], 0)[0]

        error_message = ""
        compression = self.image_explorer_manager.get_partition_compression(
            selected_partition_key
        )
        image_type = self.image_explorer_manager.get_partition_type(
            selected_partition_key
        )
        if image_type == "swap":
            error_message += _("Swap partitions cannot be mounted.") + "\n"
        elif image_type == "missing":
            # This shouldn't be printed because missing partitions should being filtered out.
            error_message += (
                _("There are no saved image associated with this partition {key}.").format(
                    key=selected_partition_key
                )
                + "\n\n"
                + _(
                    "This may occur if Clonezilla was originally unable to backup this partition."
                )
                + "\n"
            )
        if compression is None:
            error_message += _("Could not extract image compression.") + "\n"
        if error_message != "":
            ErrorMessageModalPopup(self.builder, error_message)
            return

        # Don't show reminder when unmounting or if the image is uncompressed.
        if (
            not self.image_explorer_manager.get_mounted_state()
            and not compression == "uncompressed"
        ):
            AreYouSureModalPopup(
                self.builder,
                _(
                    "Reminder: Mounting large gzipped-compressed images WILL be UNUSABLY slow.\n\ngzip is the default compression format used by Clonezilla and Rescuezilla. If Rescuezilla doesn't cleanly unmount the image being explored a reboot may be required.\n\nIf you want the best experience with very large images with this BETA feature, it is highly recommended you make an image WITHOUT COMPRESSION.\n\nAre you sure you want to continue?"
                ),
                self._mount_partition_confirmation_callback,
            )
        else:
            # Unmounting doesn't need an AreYouSure popup.
            self._mount_partition_confirmation_callback(True)
