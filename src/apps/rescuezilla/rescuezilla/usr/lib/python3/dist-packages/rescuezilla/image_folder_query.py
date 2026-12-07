# ----------------------------------------------------------------------
#   Copyright (C) 2012 RedoBackup.org
#   Copyright (C) 2003-2025 Steven Shiau <steven _at_ clonezilla org>
#   Copyright (C) 2019-2025 Rescuezilla.com <rescuezilla@gmail.com>
#   Modified 2026-11-28 (Community Fork): SeekZilla v2.2 scan-complete
#   callback (set_on_scan_complete_callback) used by the Step 4 Backup Mode
#   & Differential Base UI (GPL-3.0-or-later).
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
import threading
import traceback
from os.path import join, isfile, isdir
from typing import Dict

from parser.apart_gtk_image import ApartGtkImage
from parser.fogproject_image import FogProjectImage
from parser.foxclone_image import FoxcloneImage
from parser.fsarchiver_image import FsArchiverImage
from parser.redorescue_image import RedoRescueImage
from parser.qemu_image import QemuImage
from parser.clonezilla_image import ClonezillaImage
from parser.redobackup_legacy_image import RedoBackupLegacyImage
from utility import PleaseWaitModalPopup, ErrorMessageModalPopup, _, join_sentences
from wizard_state import MOUNT_DIR

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, GdkPixbuf  # noqa: E402


class ImageFolderQuery:
    def __init__(self, builder, image_list_store):
        self.image_dict = {}
        self.top_level_image_keys = []
        self.snapshots_by_root_key = {}
        self.ignore_folder_set = set()
        # Relying on CPython GIL to communicate between threads.
        self.failed_to_read_image_dict = {}
        self.builder = builder
        self.image_list_store = image_list_store
        self.win = self.builder.get_object("main_window")
        self.icon_pixbufs = {
            "RESCUEZILLA_1.0.5_FORMAT": self.builder.get_object("rescuezilla_icon")
            .get_pixbuf()
            .scale_simple(32, 32, GdkPixbuf.InterpType.BILINEAR),
            "REDOBACKUP_0.9.2_FORMAT": self.builder.get_object("redobackup_v092_icon")
            .get_pixbuf()
            .scale_simple(32, 32, GdkPixbuf.InterpType.BILINEAR),
            "REDOBACKUP_0.9.3_1.0.4_FORMAT": self.builder.get_object(
                "redobackup_v093_to_v104_icon"
            )
            .get_pixbuf()
            .scale_simple(32, 32, GdkPixbuf.InterpType.BILINEAR),
            "CLONEZILLA_FORMAT": self.builder.get_object("clonezilla_icon")
            .get_pixbuf()
            .scale_simple(32, 32, GdkPixbuf.InterpType.BILINEAR),
            "QEMU_FORMAT": self.builder.get_object("qemu_nbd_placeholder_icon")
            .get_pixbuf()
            .scale_simple(32, 32, GdkPixbuf.InterpType.BILINEAR),
            "FOGPROJECT_FORMAT": self.builder.get_object("fogproject_icon")
            .get_pixbuf()
            .scale_simple(32, 32, GdkPixbuf.InterpType.BILINEAR),
            "REDORESCUE_FORMAT": self.builder.get_object("redorescue_placeholder_icon")
            .get_pixbuf()
            .scale_simple(32, 32, GdkPixbuf.InterpType.BILINEAR),
            "FOXCLONE_FORMAT": self.builder.get_object("foxclone_icon")
            .get_pixbuf()
            .scale_simple(32, 32, GdkPixbuf.InterpType.BILINEAR),
            "FSARCHIVER_FORMAT": self.builder.get_object("fsarchiver_placeholder_icon")
            .get_pixbuf()
            .scale_simple(32, 32, GdkPixbuf.InterpType.BILINEAR),
            "APART_GTK_FORMAT": self.builder.get_object("apart_gtk_icon")
            .get_pixbuf()
            .scale_simple(32, 32, GdkPixbuf.InterpType.BILINEAR),
            "warning": self.builder.get_object("warning_icon")
            .get_pixbuf()
            .scale_simple(32, 32, GdkPixbuf.InterpType.BILINEAR),
            "padlock": self.builder.get_object("padlock_icon")
            .get_pixbuf()
            .scale_simple(32, 32, GdkPixbuf.InterpType.BILINEAR),
        }
        self.backup_label = self.builder.get_object("backup_folder_label")
        self.restore_label = self.builder.get_object("restore_folder_label")
        self.verify_label = self.builder.get_object("verify_folder_label")
        self.image_explorer_folder_label = self.builder.get_object(
            "image_explorer_folder_label"
        )
        self.query_path = MOUNT_DIR
        self.requested_stop_lock = threading.Lock()
        self.requested_stop = False
        self.image_folder_query_in_progress = False
        self.on_scan_complete_callback = None

    def set_on_scan_complete_callback(self, callback):
        """`callback()` runs on the GTK main thread after every folder scan
        (at the end of _populate_image_list_table, after the please-wait popup
        is destroyed). Pass None to remove it."""
        self.on_scan_complete_callback = callback

    def is_stop_requested(self):
        with self.requested_stop_lock:
            return self.requested_stop

    def is_image_folder_query_in_progress(self):
        return self.image_folder_query_in_progress

    def cancel_image_folder_query(self):
        with self.requested_stop_lock:
            self.requested_stop = True
        return

    def query_folder(self, path):
        with self.requested_stop_lock:
            self.requested_stop = False
        self.query_path = path
        self.image_list_store.clear()
        print("Starting scan of provided path " + self.query_path)
        self.backup_label.set_text(self.query_path)
        self.restore_label.set_text(self.query_path)
        self.verify_label.set_text(self.query_path)
        self.image_explorer_folder_label.set_text(self.query_path)
        self.image_list_store.clear()
        self.failed_to_read_image_dict.clear()
        self.win.set_sensitive(False)
        self.please_wait_popup = PleaseWaitModalPopup(
            self.builder,
            title=_("Please wait…"),
            message=_("Scanning folder for backup images…")
            + "\n\n"
            + _(
                "Close this popup to cancel scanning the selected folder and subfolders."
            ),
            on_close_callback=self.cancel_image_folder_query,
        )
        self.please_wait_popup.show()
        thread = threading.Thread(target=self.scan_image_directory)
        thread.daemon = True
        thread.start()

    def _populate_image_list_table(self):
        print(
            "Populating image list table. Image dict is length: "
            + str(len(self.image_dict))
        )
        self.image_list_store.clear()
        traceback_messages = ""
        keys_to_display = (
            list(self.top_level_image_keys)
            if self.top_level_image_keys
            else list(self.image_dict.keys())
        )
        for key in keys_to_display:
            if key not in self.image_dict:
                continue
            try:
                image = self.image_dict[key]
                format = image.image_format

                if len(image.warning_dict.keys()) > 0:
                    warning_icon = self.icon_pixbufs["warning"]
                else:
                    warning_icon = None

                if image.is_needs_decryption:
                    lock_icon = self.icon_pixbufs["padlock"]
                else:
                    lock_icon = None
                points = self.snapshots_by_root_key.get(key) or []
                display_timestamp = str(image.last_modified_timestamp)
                display_notes = image.user_notes
                if len(points) > 1:
                    latest = points[0]
                    if latest.get("display_time"):
                        display_timestamp = latest["display_time"]
                    # Short: the Description column is a fixed 100 px (Glade);
                    # the time of the newest point is in "Last modified" and
                    # the full timeline in the Recovery Point panel below.
                    tag = _("[{count} points]").format(count=len(points))
                    display_notes = (
                        (tag + " " + display_notes).strip() if display_notes else tag
                    )
                self.image_list_store.append(
                    [
                        key,
                        format,
                        warning_icon,
                        lock_icon,
                        self.icon_pixbufs[format],
                        image.enduser_filename,
                        image.enduser_readable_size,
                        display_timestamp,
                        display_notes,
                        image.get_enduser_friendly_partition_description(),
                    ]
                )
            except Exception:
                tb = traceback.format_exc()
                traceback_messages += image.enduser_filename + ":\n" + tb + "\n\n"

        # Highlight first image if there is only 1 image.
        if len(keys_to_display) == 1:
            self.builder.get_object(
                "restore_image_selection_treeselection"
            ).select_path(0)

        if len(self.failed_to_read_image_dict.keys()) > 0:
            for key in self.failed_to_read_image_dict.keys():
                traceback_messages += (
                    key + ": " + self.failed_to_read_image_dict[key] + "\n\n"
                )

        if len(traceback_messages) > 0:
            ErrorMessageModalPopup(
                self.builder,
                str(traceback_messages),
                error_heading=_("Error processing the following images:"),
            )
        self.please_wait_popup.destroy()
        callback = getattr(self, "on_scan_complete_callback", None)
        if callback is not None:
            try:
                callback()
            except Exception:
                traceback.print_exc()
        # GLib.idle_add: run once
        return False

    def scan_file(self, absolute_path, enduser_filename):
        print("Scan file " + absolute_path)
        is_image = False
        try:
            temp_image_dict = {}
            dirname = os.path.dirname(absolute_path)
            if isfile(absolute_path) and dirname not in self.ignore_folder_set:
                head, filename = os.path.split(absolute_path)
                # Identify Clonezilla images by presence of a file named "parts". Cannot use "clonezilla-img" or
                # "dev-fs.list" because these files were not created by in earlier Clonezilla versions. Cannot use
                # "disk" as Clonezilla's 'saveparts' function does not create it. But both 'savedisk' and 'saveparts'
                # always creates a file named 'parts' across every version of Clonezilla tested.
                error_suffix = ""
                # Ignore [/mnt/backup/]/bin/parts and [/mnt/backup/]/sbin/parts
                if (
                    filename == "parts"
                    and not filename == "bin"
                    and not filename == "sbin"
                ):
                    print("Found Clonezilla image " + filename)
                    GLib.idle_add(
                        self.please_wait_popup.set_secondary_label_text,
                        _("Scanning: {filename}").format(filename=absolute_path),
                    )
                    temp_image_dict = ClonezillaImage.get_clonezilla_image_dict(
                        absolute_path, enduser_filename
                    )
                    error_suffix = join_sentences(
                        _(
                            "This can happen when loading images which Clonezilla was unable to completely backup."
                        ),
                        _("Any other filesystems within the image should be restorable as normal."),
                    )
                    # Only 1 Clonezilla image per folder, so consider the image scanned
                    self.ignore_folder_set.add(os.path.abspath(dirname))
                    is_image = True
                elif absolute_path.endswith(".backup"):
                    # The legacy Redo Backup and Recovery v0.9.3-v1.0.4 format was adapted and extended Foxclone, so
                    # care is taken here to delineate the image formats by a simple heuristic: the existence of Foxclone's MBR backup.
                    foxclone_mbr = absolute_path.split(".backup")[0] + ".grub"
                    if os.path.exists(foxclone_mbr):
                        print("Found a Foxclone image " + filename)
                        GLib.idle_add(
                            self.please_wait_popup.set_secondary_label_text,
                            _("Scanning: {filename}").format(filename=absolute_path),
                        )
                        temp_image_dict = {
                            absolute_path: FoxcloneImage(
                                absolute_path, enduser_filename, filename
                            )
                        }
                        error_suffix = _(
                            "Any other filesystems within the image should be restorable as normal."
                        )
                        is_image = True
                    else:
                        print(
                            "Found a legacy Redo Backup / Rescuezilla v1.0.5 image "
                            + filename
                        )
                        GLib.idle_add(
                            self.please_wait_popup.set_secondary_label_text,
                            _("Scanning: {filename}").format(filename=absolute_path),
                        )
                        temp_image_dict = {
                            absolute_path: RedoBackupLegacyImage(
                                absolute_path, enduser_filename, filename
                            )
                        }
                        error_suffix = _(
                            "Any other filesystems within the image should be restorable as normal."
                        )
                        is_image = True
                elif absolute_path.endswith(".redo"):
                    # The Redo Rescue format's metadata is a JSON file ending in .redo. Unfortunately this conflicts
                    # with the legacy Redo Backup and Recovery 0.9.2 format, which also uses a metadata file ending in
                    # .redo, so care is taken here to delineate the image formats by a simple heuristic: whether or not
                    # the file is valid JSON.
                    if RedoRescueImage.is_valid_json(absolute_path):
                        # ".redo" is used for Redo Rescue format and Redo Backup and Recovery 0.9.2 format
                        print("Found Redo Rescue image " + filename)
                        GLib.idle_add(
                            self.please_wait_popup.set_secondary_label_text,
                            _("Scanning: {filename}").format(filename=absolute_path),
                        )
                        temp_image_dict = {
                            absolute_path: RedoRescueImage(
                                absolute_path, enduser_filename, filename
                            )
                        }
                        error_suffix = _(
                            "Any other filesystems within the image should be restorable as normal."
                        )
                        is_image = True
                    else:
                        print(
                            "Found a legacy Redo Backup and Recovery v0.9.2 image "
                            + filename
                        )
                        GLib.idle_add(
                            self.please_wait_popup.set_secondary_label_text,
                            _("Scanning: {filename}").format(filename=absolute_path),
                        )
                        temp_image_dict = {
                            absolute_path: RedoBackupLegacyImage(
                                absolute_path, enduser_filename, filename
                            )
                        }
                        error_suffix = _(
                            "Any other filesystems within the image should be restorable as normal."
                        )
                        is_image = True
                elif absolute_path.endswith(
                    ".partitions"
                ) and not absolute_path.endswith(".minimum.partitions"):
                    print("Found FOG Project image " + filename)
                    GLib.idle_add(
                        self.please_wait_popup.set_secondary_label_text,
                        _("Scanning: {filename}").format(filename=absolute_path),
                    )
                    temp_image_dict = {
                        absolute_path: FogProjectImage(
                            absolute_path, enduser_filename, filename
                        )
                    }
                    error_suffix = _(
                        "Any other filesystems within the image should be restorable as normal."
                    )
                    is_image = True
                elif absolute_path.endswith(".fsa"):
                    print("Found FSArchiver image " + filename)
                    GLib.idle_add(
                        self.please_wait_popup.set_secondary_label_text,
                        _("Scanning: {filename}").format(filename=absolute_path),
                    )
                    temp_image_dict = {
                        absolute_path: FsArchiverImage(
                            absolute_path, enduser_filename, filename
                        )
                    }
                    error_suffix = ""
                    is_image = True
                elif ".apt." in absolute_path:
                    # Apart GTK images within a single folder are combined into one ApartGTKImage instance, so ensure
                    # the folder hasn't already been scanned.
                    print(
                        "Found Apart GTK image "
                        + filename
                        + " (will include other images in the same folder)"
                    )
                    GLib.idle_add(
                        self.please_wait_popup.set_secondary_label_text,
                        _("Scanning: {filename}").format(filename=absolute_path),
                    )
                    temp_image_dict = {absolute_path: ApartGtkImage(absolute_path)}
                    error_suffix = _(
                        "Any other filesystems within the image should be restorable as normal."
                    )
                    # Only 1 Apart GTK image per folder (which may contain a huge number of images, often of the
                    # same partition). Need to add image to the ignore fodler set to prevent double scanning
                    self.ignore_folder_set.add(dirname)
                    is_image = True
                # If haven't found an image for this file, try scanning for QemuImages. Due to slow scan, do not look
                # in subfolders
                else:
                    is_qemu_candidate, extension = QemuImage.is_supported_extension(
                        filename
                    )
                    if is_qemu_candidate:
                        # TODO: Considering skipping raw images, for speedup.
                        # is_raw = QemuImage.does_file_extension_refer_to_raw_image(extension)
                        if QemuImage.has_conflict_img_format_in_same_folder(
                            absolute_path, extension
                        ):
                            print(
                                "Not considering "
                                + filename
                                + " as QemuImage as found exiting image it probably belongs to"
                            )
                        else:
                            print(
                                "Found an extension that should be compatible with qemu-nbd: "
                                + filename
                            )
                            timeout_seconds = 10
                            GLib.idle_add(
                                self.please_wait_popup.set_secondary_label_text,
                                join_sentences(
                                    _("Scanning: {filename}").format(filename=absolute_path),
                                    _("({timeout_seconds} second timeout)").format(
                                        timeout_seconds=timeout_seconds
                                    ),
                                ),
                            )
                            qemu_img = QemuImage(
                                absolute_path, enduser_filename, timeout_seconds
                            )
                            if qemu_img.has_initialized:
                                temp_image_dict = {absolute_path: qemu_img}

                                error_suffix = _(
                                    "Support for virtual machine images is still experimental."
                                )
                                is_image = True
                if is_image:
                    image_warning_message = ""
                    for key in temp_image_dict.keys():
                        for warning_dict_key in temp_image_dict[
                            key
                        ].warning_dict.keys():
                            image_warning_message += (
                                "    "
                                + warning_dict_key
                                + ": "
                                + temp_image_dict[key].warning_dict[warning_dict_key]
                                + "\n"
                            )
                    if len(image_warning_message) > 0:
                        self.failed_to_read_image_dict[absolute_path] = (
                            _(
                                "Unable to fully process the image associated with the following partitions:"
                            )
                            + "\n"
                            + image_warning_message
                            + error_suffix
                        )
                for key in temp_image_dict.keys():
                    self.image_dict[key] = temp_image_dict[key]
                    if key not in self.top_level_image_keys:
                        self.top_level_image_keys.append(key)
        except Exception:
            print("Failed to read: " + absolute_path)
            tb = traceback.format_exc()
            self.failed_to_read_image_dict[enduser_filename] = tb
            traceback.print_exc()
        return is_image

    def _scan_backup_set_snapshots(self, root_dir, root_folder_name, root_keys):
        """Scan `<root_dir>/snapshots/*/` for SeekZilla point-in-time recovery snapshots."""
        import backup_set as _bs

        # A symlinked `snapshots` (e.g. pointing at the parent folder) is ignored.
        snap_root = _bs.snapshots_root(root_dir)
        if snap_root is None:
            return
        # Only Clonezilla-format roots stored directly in `root_dir` own snapshots
        # (never a QEMU/other image file that happens to sit beside them).
        root_parts = os.path.normpath(join(root_dir, "parts"))
        root_keys = [
            k
            for k in root_keys
            if isinstance(self.image_dict.get(k), ClonezillaImage)
            and os.path.normpath(self.image_dict[k].absolute_path) == root_parts
        ]
        if not root_keys:
            return
        try:
            snap_names = sorted(os.listdir(snap_root))
        except OSError:
            return

        # Collect snapshot ClonezillaImage objects grouped by short disk node
        snap_images_by_disk = {}
        all_snap_entries = []
        for sname in snap_names:
            if self.is_stop_requested():
                break
            sdir = join(snap_root, sname)
            if not isdir(sdir) or os.path.islink(sdir):
                continue
            sparts = join(sdir, "parts")
            if not isfile(sparts):
                continue
            enduser_snap_name = root_folder_name + " / " + sname
            try:
                GLib.idle_add(
                    self.please_wait_popup.set_secondary_label_text,
                    _("Scanning snapshot: {filename}").format(filename=enduser_snap_name),
                )
                snap_dict = ClonezillaImage.get_clonezilla_image_dict(
                    sparts, enduser_snap_name
                )
            except Exception:
                traceback.print_exc()
                continue
            for skey, simg in snap_dict.items():
                self.image_dict[skey] = simg
                disk_node = getattr(simg, "short_disk_device_node", None)
                snap_images_by_disk.setdefault(disk_node, []).append((skey, simg, sdir, sname))
                all_snap_entries.append((skey, simg, sdir, sname))

        if not all_snap_entries:
            return

        def _make_point_entry(img_key, img_obj, img_dir, folder_name, is_root):
            sort_ts, disp_time = _bs._dir_timestamp_and_display(img_dir, folder_name)
            is_diff = bool(getattr(img_obj, "is_rzdiff_image", False))
            raw_notes = ""
            notes_path = join(img_dir, "rescuezilla.description.txt")
            if isfile(notes_path):
                try:
                    with open(notes_path, "r", encoding="utf-8", errors="replace") as fh:
                        raw_notes = " ".join(fh.read().strip().split())
                except OSError:
                    raw_notes = ""
            base_real = None
            base_suggested = None
            if is_diff and isinstance(getattr(img_obj, "rzdiff_manifest", None), dict):
                binfo = img_obj.rzdiff_manifest.get("base_image") or {}
                rel = binfo.get("relative_path")
                base_suggested = binfo.get("suggested_dir_name")
                if rel:
                    cand = os.path.normpath(join(img_dir, rel))
                    if isdir(cand):
                        base_real = os.path.realpath(cand)
                if base_real is None and base_suggested:
                    cand = os.path.normpath(join(os.path.dirname(img_dir), base_suggested))
                    if isdir(cand):
                        base_real = os.path.realpath(cand)
            # Interrupted / failed points stay listed but are flagged (one
            # listdir per point; same rules as the Backup Step 4 scan).
            try:
                complete, incomplete_reason = _bs.check_point_completeness(
                    img_dir, is_root=is_root
                )
            except Exception:
                traceback.print_exc()
                complete, incomplete_reason = True, ""
            return {
                "key": img_key,
                "image": img_obj,
                "dir": img_dir,
                "complete": complete,
                "incomplete_reason": incomplete_reason,
                "realpath": os.path.realpath(img_dir),
                "name": folder_name,
                "kind": "diff" if is_diff else "full",
                "is_root": is_root,
                "sort_ts": sort_ts,
                "display_time": disp_time or str(getattr(img_obj, "last_modified_timestamp", "")),
                "size_str": str(getattr(img_obj, "enduser_readable_size", "")),
                "notes": raw_notes,
                "has_warnings": bool(getattr(img_obj, "warning_dict", None)),
                "base_realpath": base_real,
                "base_suggested": base_suggested,
                "base_label": _("Initial Full") if is_root else _("Standalone Full"),
                "base_missing": False,
            }

        for rkey in root_keys:
            rimg = self.image_dict.get(rkey)
            if rimg is None:
                continue
            rdisk = getattr(rimg, "short_disk_device_node", None)
            matching_snaps = (
                snap_images_by_disk.get(rdisk, [])
                if len(root_keys) > 1
                else all_snap_entries
            )
            if not matching_snaps:
                continue
            points = [
                _make_point_entry(rkey, rimg, root_dir, root_folder_name, is_root=True)
            ]
            for skey, simg, sdir, sname in matching_snaps:
                points.append(
                    _make_point_entry(skey, simg, sdir, sname, is_root=False)
                )
            points.sort(key=_bs.timeline_sort_key, reverse=True)
            by_real = {p["realpath"]: p for p in points}
            for p in points:
                if p["kind"] == "diff":
                    breal = p.get("base_realpath")
                    bpt = by_real.get(breal) if breal else None
                    if bpt is not None:
                        p["base_label"] = (
                            _("Initial Full ({t})").format(t=bpt["display_time"])
                            if bpt["is_root"] and bpt["display_time"]
                            else (_("Initial Full") if bpt["is_root"] else (
                                _("{t} Full").format(t=bpt["display_time"])
                                if bpt["display_time"]
                                else bpt["name"]
                            ))
                        )
                        p["base_missing"] = False
                    else:
                        p["base_label"] = p.get("base_suggested") or "?"
                        p["base_missing"] = breal is None
            self.snapshots_by_root_key[rkey] = points

    def scan_image_directory(self):
        self.image_dict.clear()
        self.top_level_image_keys.clear()
        self.snapshots_by_root_key.clear()
        self.ignore_folder_set.clear()
        self.failed_to_read_image_dict.clear()
        exception_tracebacks: Dict[str, str] = {}
        query_root_keys = []
        try:
            # list files and directories
            root_entries = os.listdir(self.query_path)
            if "parts" in root_entries and isfile(join(self.query_path, "parts")):
                # Prioritize `parts` so the Clonezilla folder skip fires before any sibling split/img files.
                root_entries = ["parts"] + [e for e in root_entries if e != "parts"]
            abs_query_norm = os.path.abspath(self.query_path)
            for filename in root_entries:
                if self.is_stop_requested():
                    break
                abs_base_scan_path = os.path.abspath(join(self.query_path, filename))
                print("Scanning " + abs_base_scan_path)
                if isfile(abs_base_scan_path):
                    if abs_query_norm in self.ignore_folder_set:
                        continue
                    print("Scanning file " + abs_base_scan_path)
                    keys_before_file = len(self.top_level_image_keys)
                    self.scan_file(abs_base_scan_path, filename)
                    query_root_keys += self.top_level_image_keys[keys_before_file:]
                elif isdir(abs_base_scan_path):
                    GLib.idle_add(
                        self.please_wait_popup.set_secondary_label_text,
                        _("Scanning: {filename}").format(filename=abs_base_scan_path),
                    )
                    # List the subdirectory (1 level deep)
                    subdir_list = []
                    try:
                        subdir_list = os.listdir(abs_base_scan_path)
                    except Exception:
                        # Typically Permission denied error
                        exception_tracebacks[abs_base_scan_path] = (
                            traceback.format_exc()
                        )

                    keys_before = len(self.top_level_image_keys)
                    if "parts" in subdir_list and isfile(join(abs_base_scan_path, "parts")):
                        parts_abs = join(abs_base_scan_path, "parts")
                        try:
                            self.scan_file(parts_abs, os.path.join(filename, "parts"))
                        except Exception:
                            exception_tracebacks[parts_abs] = traceback.format_exc()
                    if abs_base_scan_path not in self.ignore_folder_set:
                        for subdir_filename in subdir_list:
                            if self.is_stop_requested() or abs_base_scan_path in self.ignore_folder_set:
                                break
                            absolute_path = join(abs_base_scan_path, subdir_filename)
                            enduser_filename = os.path.join(filename, subdir_filename)
                            if isfile(absolute_path):
                                print("Scanning subdir file " + absolute_path)
                                try:
                                    self.scan_file(absolute_path, enduser_filename)
                                except Exception:
                                    exception_tracebacks[absolute_path] = (
                                        traceback.format_exc()
                                    )
                    new_root_keys = self.top_level_image_keys[keys_before:]
                    if new_root_keys and not self.is_stop_requested():
                        try:
                            self._scan_backup_set_snapshots(
                                abs_base_scan_path, filename, new_root_keys
                            )
                        except Exception:
                            traceback.print_exc()
            # The selected folder may itself be a Backup-Set root (user browsed
            # into it): its `snapshots/*/` are then 2 levels deep, so scan them too.
            if query_root_keys and not self.is_stop_requested():
                try:
                    abs_query = os.path.abspath(self.query_path)
                    self._scan_backup_set_snapshots(
                        abs_query,
                        os.path.basename(os.path.normpath(abs_query)),
                        query_root_keys,
                    )
                except Exception:
                    traceback.print_exc()
        except Exception:
            exception_tracebacks[self.query_path] = traceback.format_exc()
        if len(exception_tracebacks) > 0:
            formatted_exceptions = ImageFolderQuery.prettify_tracebacks(
                exception_tracebacks
            )
            GLib.idle_add(
                ErrorMessageModalPopup.display_nonfatal_warning_message,
                self.builder,
                _("Failed to scan for images:") + "\n\n" + formatted_exceptions,
            )
        # Relying on CPython GIL to access the self.image_dict
        GLib.idle_add(self._populate_image_list_table)

    @staticmethod
    def prettify_tracebacks(exception_traceback: Dict[str, str]) -> str:
        readable_msg = ""
        for filename in exception_traceback.keys():
            readable_msg += f"{filename}: {exception_traceback[filename]}\n\n"
        return readable_msg
