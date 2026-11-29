# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-11-29 (Community Fork): SeekZilla v2.3 Recovery Point panels
#   on Restore / Verify / Image Explorer Step 2 (fake GTK, real backups,
#   real ImageFolderQuery scan, real Restore/Verify differential pipelines).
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
import datetime
import os
import re
import random
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

import backup_manager
import diff_format as df
from backup_manager import BackupManager
from utility import Utility

# Shared fixtures of the sibling test modules (works for `discover -s test`
# and for `python3 -m unittest test.test_recovery_point_ui`).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_backup_set as tbs  # noqa: E402
import test_diff_integration as tdi  # noqa: E402

BS, BPC, TB = tdi.BS, tdi.BPC, tdi.TB


def _ts(*args):
    return time.mktime(datetime.datetime(*args).timetuple())


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _images(seed=29):
    """4 different Partclone images: v1 (root) -> v2 -> v3 -> v4."""
    rng = random.Random(seed)
    used = sorted(b for b in range(TB) if rng.random() < 0.6)
    cur = {b: rng.randbytes(BS) for b in used}
    out = [tdi.build_ptcl(dict(cur), TB)]
    for chunk in (1, 2, 3):
        cur = dict(cur)
        cur[min(b for b in cur if chunk * BPC <= b < (chunk + 1) * BPC)] = rng.randbytes(BS)
        out.append(tdi.build_ptcl(dict(cur), TB))
    return out


# ----------------------------------------------------------------------
# Fake GTK pieces used on top of test_diff_integration's fake GTK
# ----------------------------------------------------------------------


class _FakeGrid(tdi._FakeWidget):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.cells = {}

    def attach(self, child, col, row, _w, _h):
        self.pack_start(child)
        self.cells[(col, row)] = child


class _FakeSizeGroup:
    def __init__(self, mode=None):
        self.mode = mode
        self.widgets = []

    def add_widget(self, widget):
        self.widgets.append(widget)


class _FakeStore:
    def __init__(self):
        self.rows = []
        self.selections = []

    def clear(self):
        # Gtk.ListStore.clear() unselects every row and emits "changed".
        self.rows = []
        for sel in self.selections:
            if sel.paths:
                sel.paths = []
                sel.emit("changed")

    def append(self, row):
        self.rows.append(list(row))

    def __len__(self):
        return len(self.rows)

    def get_iter(self, path):
        return path

    def get(self, it, col):
        return (self.rows[it][col],)


class _FakeSelection(tdi._FakeWidget):
    def __init__(self, store):
        super().__init__()
        self.store = store
        self.paths = []
        store.selections.append(self)

    def get_selected_rows(self):
        return self.store, [p for p in self.paths if p < len(self.store)]

    def select_paths(self, paths):
        self.paths = list(paths)
        self.emit("changed")

    def select_path(self, path):
        self.select_paths([path])


class RecoveryPointUiTest(unittest.TestCase):
    """Backup set made by the real BackupManager (fake partclone), scanned by the
    real ImageFolderQuery, shown by the real Handler code on fake GTK."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self._td.name)
        self.bindir = os.path.join(self.root, "bin")
        os.makedirs(self.bindir)
        self.clone_bin = tbs.FAKE_PARTCLONE_CLONE.format(python=sys.executable)
        tdi.write_executable(os.path.join(self.bindir, "partclone.ext4"), self.clone_bin)
        self.consumer_out = os.path.join(self.root, "consumer.out")
        self._env = mock.patch.dict(
            os.environ,
            {
                "PATH": self.bindir + os.pathsep + os.environ.get("PATH", ""),
                "RESCUEZILLA_SEEKABLE_INDEX": "1",
                "RZ_FAKE_CONSUMER_OUT": self.consumer_out,
            },
        )
        self._env.start()
        self.devdir = os.path.join(self.root, "dev")
        os.makedirs(self.devdir)
        self.usb = os.path.join(self.root, "usb")
        os.makedirs(self.usb)
        self.v1, self.v2, self.v3, self.v4 = _images()
        self.errors = []
        self._load_handler()

    def tearDown(self):
        self._env.stop()
        self._td.cleanup()

    # -- fixtures -------------------------------------------------------

    def _load_handler(self):
        test = self

        class _Error:
            def __init__(self, builder, message, error_heading=""):
                test.errors.append(message)

        from parser.fogproject_image import FogProjectImage
        from parser.qemu_image import QemuImage
        from parser.sfdisk import Sfdisk

        gtk = tdi._make_fake_gtk()
        gtk.Grid = _FakeGrid
        gtk.SizeGroup = _FakeSizeGroup
        gtk.SizeGroupMode = types.SimpleNamespace(HORIZONTAL="h")
        self.Handler, self.ns = tdi.load_handler_class(
            {
                "Gtk": gtk,
                "GObject": types.SimpleNamespace(markup_escape_text=lambda s: s),
                "GLib": types.SimpleNamespace(idle_add=lambda fn, *args: fn(*args)),
                "Pango": types.SimpleNamespace(
                    EllipsizeMode=types.SimpleNamespace(END="end", MIDDLE="middle", START="start"),
                    WrapMode=types.SimpleNamespace(WORD_CHAR="wc"),
                ),
                "threading": threading,
                "ErrorMessageModalPopup": _Error,
                "FogProjectImage": FogProjectImage,
                "QemuImage": QemuImage,
                "Sfdisk": Sfdisk,
            }
        )
        self.Mode, self.Page = self.ns["Mode"], self.ns["Page"]

    def _metadata(self, point_dir, when=None, notes=None):
        for fname, text in (
            ("parts", "sda1\n"),
            ("disk", "sda\n"),
            ("clonezilla-img", "log\n"),
            ("sda-pt.parted", tbs.PARTED_SECTORS),
        ):
            _write(os.path.join(point_dir, fname), text)
        with open(os.path.join(point_dir, "sda-mbr"), "wb") as fh:
            fh.write(b"\x00" * 512)  # partition table present: no partclone.info call
        if notes is not None:
            _write(os.path.join(point_dir, "rescuezilla.description.txt"), notes)
        if when is not None:
            os.utime(os.path.join(point_dir, "parts"), (_ts(*when),) * 2)

    def _backup(self, dest_dir, img, base=None, when=None, notes=None, img_id=True):
        """One real partition backup (full, or differential against `base`)."""
        self.assertIsNone(backup_manager.prepare_backup_set_snapshot_parent(dest_dir))
        os.mkdir(dest_dir)
        bm = BackupManager(tbs._Ui(), "test")
        bm.logger = tbs._ListLogger()
        bm.dest_dir = dest_dir
        bm.compression_dict = {"format": "zstd", "level": 1}
        bm.is_cloning = False
        bm.is_rescue = False
        bm.requested_stop = False
        bm.summary_message_lock = threading.Lock()
        bm.summary_message = ""
        bm.at_least_one_non_fatal_error = False
        bm.failed_partition_count = 0
        bm.succeeded_partition_count = 0
        bm.partitions_to_backup = {}
        bm.diff_base_dir = base
        bm._reset_rzdiff_state()
        self.assertEqual(bm.diff_base_dir, base)
        dev = os.path.join(self.devdir, os.path.basename(dest_dir))
        with open(dev, "wb") as fh:
            fh.write(img)
        bm.partitions_to_backup[dev] = {"size": 1, "cumulative_bytes": 0}
        self.assertIsNone(
            bm._backup_partition_image(
                partition_key=dev, short_device_node="sda1", filesystem="ext4",
                env=Utility.get_env_C_locale(), total_size=1, partition_number=1,
            )
        )
        self.assertEqual(bm.failed_partition_count, 0, bm.ui_manager.errors)
        ok, msg = bm._finalize_rzdiff_manifest()
        self.assertTrue(ok, msg)
        self._metadata(dest_dir, when=when, notes=notes)
        if img_id:
            # completed_backup() writes this marker after a successful backup.
            _write(os.path.join(dest_dir, "Info-img-id.txt"), "IMG_ID=test\n")
        return dest_dir

    def _build_set(self, name="PC1-sda"):
        """root Full (v1) -> diff (v2, base root) -> Full (v3) -> diff (v4, base that Full)."""
        root = self._backup(os.path.join(self.usb, name), self.v1, when=(2026, 11, 20, 10, 0),
                            notes="initial install")
        snaps = os.path.join(root, "snapshots")
        d1 = self._backup(os.path.join(snaps, "2026-11-25-1830-diff"), self.v2, base=root,
                          notes="before driver update")
        f2 = self._backup(os.path.join(snaps, "2026-12-01-0900-full"), self.v3)
        d2 = self._backup(os.path.join(snaps, "2026-12-05-1400-diff"), self.v4, base=f2,
                          notes="weekly")
        self.assertEqual(df.load_diff_manifest(d1)["base_image"]["relative_path"],
                         os.path.join("..", ".."))
        self.assertEqual(df.load_diff_manifest(d2)["base_image"]["relative_path"],
                         os.path.join("..", "2026-12-01-0900-full"))
        return {"root": root, "d1": d1, "f2": f2, "d2": d2}

    def _single_full(self, name):
        return self._backup(os.path.join(self.usb, name), self.v1, when=(2026, 10, 1, 9, 0))

    @staticmethod
    def key(point_dir):
        return os.path.join(point_dir, "parts") + ":sda"

    def _builder(self):
        self.store = _FakeStore()
        objects = {}
        for prefix, extra in (("restore", ()), ("verify", ("verify_step2_start_verification_label",)),
                              ("image_explorer", ())):
            box = tdi._FakeWidget()
            for wid in (prefix + "_step2_text", prefix + "_step2_thickness_box",
                        prefix + "_step2_text1", prefix + "_step2_scrolledwindow") + extra:
                objects[wid] = tdi._FakeWidget()
                objects[wid].visible = True
                box.pack_start(objects[wid])
            objects[prefix + "_step2_content_vbox"] = box
        for sel in ("restore_image_selection_treeselection", "verify_image_selection_treeselection",
                    "image_explorer_image_selection_treeselection"):
            objects[sel] = _FakeSelection(self.store)
        drives = _FakeStore()
        drives.append(["/dev/sdb", "sdb", "8 GB", "Target disk"])
        objects["restore_step3_drive_selection_treeselection"] = _FakeSelection(drives)
        objects["restore_step3_drive_selection_treeselection"].paths = [0]

        class _Builder:
            def get_object(self_inner, name):
                return objects.setdefault(name, tdi._FakeWidget())

        return _Builder(), objects

    def _handler(self, mode):
        builder, objects = self._builder()
        h = self.Handler.__new__(self.Handler)
        h.builder = builder
        h.mode = mode
        h.current_page = {
            self.Mode.RESTORE: self.Page.RESTORE_SOURCE_IMAGE_SELECTION,
            self.Mode.VERIFY: self.Page.VERIFY_SOURCE_IMAGE_SELECTION,
            self.Mode.IMAGE_EXPLORER: self.Page.IMAGE_EXPLORER_SOURCE_IMAGE_SELECTION,
        }[mode]
        h.image_source_partition_key = None
        h.drive_query = types.SimpleNamespace(
            drive_state={"/dev/sdb": {"has_raid_member_filesystem": False, "capacity": 8 << 30}}
        )
        self.calls = collections.defaultdict(list)
        calls = self.calls
        h.backup_image = types.SimpleNamespace(
            initialize_individual_partition_restore_list=lambda img, *a: calls["partition_list"].append(img)
        )
        h.restore_manager = types.SimpleNamespace(
            ui_manager=types.SimpleNamespace(update_progress_bar=lambda **k: None),
            start_restore=lambda img, *a: calls["start_restore"].append(img),
        )
        h.verify_manager = types.SimpleNamespace(
            start_verify=lambda images, cb: calls["start_verify"].append(list(images))
        )
        h.image_explorer_manager = types.SimpleNamespace(
            populate_partition_selection_table=lambda img: calls["explorer"].append(img)
        )
        h.get_rescue_state = lambda: False
        h._init_recovery_point_panels()
        # Real ImageFolderQuery, reporting to the same fake builder / list store.
        import image_folder_query as ifq_mod

        for patch in (mock.patch.object(ifq_mod.GLib, "idle_add", side_effect=lambda fn, *a: fn(*a)),
                      mock.patch.object(ifq_mod, "ErrorMessageModalPopup")):
            patch.start()
            self.addCleanup(patch.stop)
        q = ifq_mod.ImageFolderQuery.__new__(ifq_mod.ImageFolderQuery)
        q.image_dict = {}
        q.top_level_image_keys = []
        q.snapshots_by_root_key = {}
        q.ignore_folder_set = set()
        q.failed_to_read_image_dict = {}
        q.builder = builder
        q.image_list_store = self.store
        q.win = mock.MagicMock()
        q.icon_pixbufs = collections.defaultdict(lambda: None)
        q.query_path = self.usb
        q.requested_stop_lock = threading.Lock()
        q.requested_stop = False
        q.image_folder_query_in_progress = False
        q.on_scan_complete_callback = h._on_image_folder_scan_complete
        q.please_wait_popup = mock.MagicMock()
        h.image_folder_query = q
        return h, objects

    def scan(self, h):
        h.image_folder_query.scan_image_directory()
        self.assertEqual(h.image_folder_query.failed_to_read_image_dict, {})

    def select(self, objects, mode_prefix, *row_keys):
        rows = [r[0] for r in self.store.rows]
        objects[mode_prefix + "_image_selection_treeselection"].select_paths(
            [rows.index(k) for k in row_keys]
        )

    @staticmethod
    def active_key(panel):
        return [k for k, r in panel["radios"].items() if r.get_active()]

    def _restore_stream(self, image):
        """Run the real RestoreManager differential pipeline on `image`."""
        from restore_manager import RestoreManager

        tdi.write_executable(os.path.join(self.bindir, "partclone.ext4"),
                             tdi.FAKE_PARTCLONE_CONSUMER.format(python=sys.executable))
        try:
            rm = RestoreManager(tdi._RecordingUi())
            rm.logger = tdi._ListLogger()
            rm.image = image
            rm.is_cloning = False
            rm.is_rescue = False
            rm.requested_stop = False
            rm.summary_message_lock = threading.Lock()
            rm.summary_message = ""
            rm.rzdiff_failed_partitions = []
            rm.restore_mapping_dict = {
                "sda1": {"dest_key": "/dev/fake1", "estimated_size_bytes": 1, "cumulative_bytes": 0}
            }
            outcome = rm._restore_rzdiff_partition(
                image_key="sda1", dest_part={"dest_key": "/dev/fake1"},
                env=Utility.get_env_C_locale(), total_size_estimate=1, image_number=1,
                filesystem_restore_message="restore sda1",
            )
            self.assertEqual(outcome, "ok", rm.ui_manager.errors)
            with open(self.consumer_out, "rb") as fh:
                return fh.read()
        finally:
            tdi.write_executable(os.path.join(self.bindir, "partclone.ext4"), self.clone_bin)

    def _verify_stream(self, image):
        from verify_manager import VerifyManager

        vm = VerifyManager(tdi._RecordingUi())
        vm.logger = tdi._ListLogger()
        vm.summary_message_lock = threading.Lock()
        vm.summary_message = ""
        vm.requested_stop = False
        vm.rzdiff_failed_partitions = []
        tdi.write_executable(os.path.join(self.bindir, "partclone.chkimg"),
                             tdi.FAKE_PARTCLONE_CONSUMER.format(python=sys.executable))
        outcome = vm._verify_rzdiff_partition(
            image=image, partition_key="sda1", env=Utility.get_env_C_locale(),
            filesystem_verify_message="verify sda1", partition_estimated_size_bytes=1,
            cumulative_bytes=0, all_images_total_size_estimate=1, total_partition_number=1,
            all_images_num_partitions=1,
        )
        self.assertEqual(outcome, "ok", vm.ui_manager.errors)
        with open(self.consumer_out, "rb") as fh:
            return fh.read()

    def _restore_to_engine(self, h):
        """Step 2 Next -> Step 3 Next -> confirm text -> confirm callback; returns engine image."""
        self.calls.clear()
        h.current_page = self.Page.RESTORE_SOURCE_IMAGE_SELECTION
        h.next_tab(None)
        self.assertEqual(h.current_page, self.Page.RESTORE_DESTINATION_DRIVE_SELECTION, self.errors)
        h.next_tab(None)
        self.assertEqual(h.current_page, self.Page.RESTORE_DESTINATION_PARTITION_SELECTION, self.errors)
        h.partitions_to_restore = collections.OrderedDict(
            [("sda1", {"description": "ext4", "dest_key": "/dev/sdb1", "dest_description": "8 GB"})]
        )
        h.is_overwriting_partition_table = False
        h.restore_destination_drive_desc = "sdb: 8 GB"
        h.confirm_restore_configuration()
        h._restore_confirmation_callback(True)
        self.assertEqual(len(self.calls["start_restore"]), 1)
        image = self.calls["start_restore"][0]
        self.assertIs(self.calls["partition_list"][0], image)
        self.assertIs(h.selected_image, image)
        return image

    # -- tests ----------------------------------------------------------

    def test_panels_are_built_below_each_step2_table_and_start_hidden(self):
        h, objects = self._handler(self.Mode.RESTORE)
        for mode, prefix, after in (
            (self.Mode.RESTORE, "restore", None),
            (self.Mode.VERIFY, "verify", "verify_step2_start_verification_label"),
            (self.Mode.IMAGE_EXPLORER, "image_explorer", None),
        ):
            panel = h.rp_panels[mode]
            children = objects[prefix + "_step2_content_vbox"].get_children()
            index = children.index(panel["frame"])
            self.assertIs(children[index - 1], objects[prefix + "_step2_scrolledwindow"])
            if after:
                self.assertIs(children[index + 1], objects[after])
            self.assertFalse(panel["frame"].visible)
            self.assertTrue(panel["frame"].no_show_all)
        self.assertEqual(h.rp_panels[self.Mode.RESTORE]["title"].markup,
                         "<b>Recovery Point (Point-in-Time Restore)</b>")
        self.assertIsNotNone(h.rp_panels[self.Mode.VERIFY]["scope_box"])
        self.assertIsNone(h.rp_panels[self.Mode.RESTORE]["scope_box"])

    def test_restore_defaults_to_newest_and_the_chosen_point_reaches_the_engine(self):
        pts = self._build_set()
        h, objects = self._handler(self.Mode.RESTORE)
        self.scan(h)
        # One row per backup-set folder; ImageFolderQuery auto-selects it.
        self.assertEqual([r[0] for r in self.store.rows], [self.key(pts["root"])])
        panel = h.rp_panels[self.Mode.RESTORE]
        self.assertTrue(panel["frame"].visible)
        self.assertEqual(list(panel["radios"]),
                         [self.key(pts[n]) for n in ("d2", "f2", "d1", "root")])
        self.assertEqual(self.active_key(panel), [self.key(pts["d2"])])
        self.assertEqual(objects["restore_step2_text"].get_padding(), (0, 4))
        grid = panel["rows_box"].get_children()[0]
        cell = lambda c, r: grid.cells[(c, r)].text  # noqa: E731
        self.assertEqual([grid.cells[(0, r)].text for r in range(1, 5)],
                         ["2026-12-05 14:00", "2026-12-01 09:00", "2026-11-25 18:30",
                          "2026-11-20 10:00"])
        self.assertEqual([cell(1, r) for r in range(1, 5)],
                         ["[Differential]", "[Full]", "[Differential]", "[Full · Initial]"])
        self.assertEqual([cell(2, r) for r in range(1, 5)],
                         ["Base: 2026-12-01 09:00 Full", "—",
                          "Base: Initial Full (2026-11-20 10:00)", "—"])
        # Folder column: the point's own folder name only (full path in the tooltip).
        self.assertEqual([cell(4, r) for r in range(1, 5)],
                         ["2026-12-05-1400-diff", "2026-12-01-0900-full",
                          "2026-11-25-1830-diff", "folder root"])
        self.assertEqual(cell(5, 1), "weekly")
        self.assertEqual(cell(5, 4), "initial install")
        self.assertTrue(all(cell(3, r).endswith(("KB", "MB", "B")) for r in range(1, 5)))
        self.assertIn("rebuilt from its Base", panel["hint"].markup)
        # Column headers live above the scrolled list (never scrolled away) and
        # share one horizontal size group per column with that column's cells.
        header = panel["header_grid"]
        vbox = panel["scrolled"].get_parent()
        self.assertIs(header.get_parent(), vbox)
        self.assertEqual(vbox.get_children().index(header) + 1,
                         vbox.get_children().index(panel["scrolled"]))
        self.assertTrue(header.visible)
        self.assertNotIn((0, 0), grid.cells)  # no header row inside the scrolled grid
        self.assertEqual([header.cells[(c, 0)].markup for c in range(6)],
                         ["<small><b>%s</b></small>" % t for t in
                          ("Point in time", "Type", "Base", "Data", "Folder", "Notes")])
        for col, group in enumerate(panel["size_groups"]):
            self.assertEqual(group.mode, "h")
            self.assertIs(group.widgets[0], header.cells[(col, 0)])
            for r in range(1, 5):
                self.assertIn(grid.cells[(col, r)], group.widgets)

        # Default: the newest point (differential on the snapshot Full).
        image = self._restore_to_engine(h)
        self.assertEqual(h.selected_image_absolute_path, self.key(pts["d2"]))
        self.assertIs(image, h.image_folder_query.image_dict[self.key(pts["d2"])])
        fmt = image.image_format_dict_dict["sda1"]
        self.assertTrue(fmt["is_rzdiff"])
        self.assertEqual(fmt["diff_dir"], pts["d2"])
        text = objects["restore_step5_confirm_config_program_defined_text"].markup
        self.assertIn("<b>Recovery point</b> 2026-12-05 14:00 [Differential] "
                      "Base: 2026-12-01 09:00 Full · snapshots/2026-12-05-1400-diff", text)
        self.assertEqual(self._restore_stream(image), self.v4)

        # Older differential point (base = folder root).
        panel["radios"][self.key(pts["d1"])].set_active(True)
        image = self._restore_to_engine(h)
        self.assertEqual(h.selected_image_absolute_path, self.key(pts["d1"]))
        self.assertEqual(image.image_format_dict_dict["sda1"]["diff_dir"], pts["d1"])
        self.assertEqual(self._restore_stream(image), self.v2)
        self.assertNotEqual(self.v2, self.v1)

        # Full snapshot point and the folder root: standalone full images.
        for name in ("f2", "root"):
            panel["radios"][self.key(pts[name])].set_active(True)
            image = self._restore_to_engine(h)
            self.assertEqual(h.selected_image_absolute_path, self.key(pts[name]))
            fmt = image.image_format_dict_dict["sda1"]
            self.assertFalse(fmt.get("is_rzdiff", False))
            self.assertEqual(os.path.dirname(fmt["absolute_filename_glob_list"][0]), pts[name])
        self.assertIn("[Full · Initial]",
                      objects["restore_step5_confirm_config_program_defined_text"].markup)
        self.assertEqual(self.errors, [])

    def test_double_click_uses_the_selected_point(self):
        pts = self._build_set()
        h, objects = self._handler(self.Mode.RESTORE)
        self.scan(h)
        h.rp_panels[self.Mode.RESTORE]["radios"][self.key(pts["d1"])].set_active(True)
        h.row_activated_next_tab(None, 0, None)
        self.assertEqual(h.current_page, self.Page.RESTORE_DESTINATION_DRIVE_SELECTION)
        self.assertEqual(h.selected_image_absolute_path, self.key(pts["d1"]))

    def test_single_point_and_non_seekzilla_images_hide_the_panel(self):
        plain = self._single_full("2026-10-01-0900-img-rescuezilla")
        # Legacy v2.0-v2.2 flat differential folder next to its base.
        flat = self._backup(os.path.join(self.usb, "2026-10-02-0900-diff-seekzilla"), self.v2,
                            base=plain)
        # A set whose only `snapshots/` entry is not a backup point.
        lonely = self._single_full("PC9-sda")
        os.makedirs(os.path.join(lonely, "snapshots", "empty"))
        h, objects = self._handler(self.Mode.RESTORE)
        self.scan(h)
        # Non-Clonezilla image (e.g. a QEMU file) listed by the same table.
        qemu_key = os.path.join(self.usb, "disk.img")
        h.image_folder_query.image_dict[qemu_key] = types.SimpleNamespace(
            is_needs_decryption=False, image_format="QEMU_FORMAT")
        self.store.append([qemu_key] + [None] * 9)
        self.assertEqual(h.image_folder_query.snapshots_by_root_key, {})
        panel = h.rp_panels[self.Mode.RESTORE]
        for key in (self.key(plain), self.key(flat), self.key(lonely), qemu_key):
            self.select(objects, "restore", key)
            self.assertFalse(panel["frame"].visible, key)
            self.assertEqual(objects["restore_step2_text"].get_padding(), (0, 20))
            self.assertEqual(h.get_recovery_point_image_key(self.Mode.RESTORE, key), (key, None))
            h.current_page = self.Page.RESTORE_SOURCE_IMAGE_SELECTION
            h.next_tab(None)
            self.assertEqual(h.current_page, self.Page.RESTORE_DESTINATION_DRIVE_SELECTION)
            self.assertEqual(h.selected_image_absolute_path, key)
            self.assertIsNone(h.selected_recovery_point)
        # The flat differential image still goes to the engine as itself.
        self.select(objects, "restore", self.key(flat))
        image = self._restore_to_engine(h)
        self.assertEqual(image.image_format_dict_dict["sda1"]["diff_dir"], flat)
        self.assertNotIn("Recovery point",
                         objects["restore_step5_confirm_config_program_defined_text"].markup)
        self.assertEqual(self._restore_stream(image), self.v2)
        # Verify / Image Explorer: also unchanged.
        self.assertEqual(h.get_verify_image_keys([self.key(plain), self.key(flat)]),
                         ([self.key(plain), self.key(flat)], None))
        self.assertEqual(self.errors, [])

    def test_selection_change_and_rescan_refresh_the_panel(self):
        pts = self._build_set()
        other = self._single_full("Other-sda")
        h, objects = self._handler(self.Mode.RESTORE)
        self.scan(h)
        panel = h.rp_panels[self.Mode.RESTORE]
        self.assertFalse(panel["frame"].visible)  # 2 rows: nothing auto-selected
        self.select(objects, "restore", self.key(pts["root"]))
        self.assertTrue(panel["frame"].visible)
        panel["radios"][self.key(pts["d1"])].set_active(True)
        self.select(objects, "restore", self.key(pts["root"]))  # same row again: kept
        self.assertEqual(self.active_key(panel), [self.key(pts["d1"])])
        self.select(objects, "restore", self.key(other))
        self.assertFalse(panel["frame"].visible)
        self.assertEqual(panel["radios"], {})
        self.select(objects, "restore", self.key(pts["root"]))  # other folder in between: default
        self.assertEqual(self.active_key(panel), [self.key(pts["d2"])])
        panel["radios"][self.key(pts["d1"])].set_active(True)

        # Rescan after a new point was added: new objects, new default.
        d3 = self._backup(os.path.join(pts["root"], "snapshots", "2026-12-09-0800-diff"), self.v1,
                          base=pts["f2"])
        old_image = h.image_folder_query.image_dict[self.key(pts["d1"])]
        self.scan(h)
        self.assertFalse(panel["frame"].visible)  # the list was cleared: nothing selected
        self.select(objects, "restore", self.key(pts["root"]))
        self.assertEqual(len(panel["radios"]), 5)
        self.assertEqual(self.active_key(panel), [self.key(d3)])
        self.assertIsNot(panel["points"][3]["image"], old_image)

        # Rescan of a folder with this set only: ImageFolderQuery re-selects the
        # single row (same root key) and the scan-complete callback still resets
        # the stale choice to the newest point of the new scan.
        panel["radios"][self.key(pts["d1"])].set_active(True)
        shutil.rmtree(other)
        self.scan(h)
        self.assertEqual([r[0] for r in self.store.rows], [self.key(pts["root"])])
        self.assertTrue(panel["frame"].visible)
        self.assertEqual(self.active_key(panel), [self.key(d3)])
        self.assertIs(panel["points"][0]["image"], h.image_folder_query.image_dict[self.key(d3)])

        # A panel that does not show the current timeline never picks silently.
        panel["points"] = panel["points"][:2]
        h.current_page = self.Page.RESTORE_SOURCE_IMAGE_SELECTION
        h.next_tab(None)
        self.assertEqual(h.current_page, self.Page.RESTORE_SOURCE_IMAGE_SELECTION)
        self.assertIn("recovery points was refreshed", self.errors[-1])
        self.assertEqual(len(panel["radios"]), 5)  # refreshed
        h.next_tab(None)
        self.assertEqual(h.current_page, self.Page.RESTORE_DESTINATION_DRIVE_SELECTION)
        self.assertEqual(h.selected_image_absolute_path, self.key(d3))

    def test_verify_all_points_by_default_only_one_on_request_and_multi_folder(self):
        pts = self._build_set()
        other = self._single_full("Other-sda")
        h, objects = self._handler(self.Mode.VERIFY)
        self.scan(h)
        panel = h.rp_panels[self.Mode.VERIFY]
        dict_ = h.image_folder_query.image_dict
        self.select(objects, "verify", self.key(pts["root"]))
        self.assertTrue(panel["frame"].visible)
        self.assertTrue(panel["scope_radios"]["all"].get_active())
        self.assertIn("All 4 recovery points", panel["hint"].markup)

        def run_next():
            self.calls.clear()
            h.current_page = self.Page.VERIFY_SOURCE_IMAGE_SELECTION
            h.next_tab(None)
            self.assertEqual(h.current_page, self.Page.VERIFY_PROGRESS, self.errors)
            return self.calls["start_verify"][0]

        oldest_first = [dict_[self.key(pts[n])] for n in ("root", "d1", "f2", "d2")]
        images = run_next()
        self.assertEqual([id(i) for i in images], [id(i) for i in oldest_first])

        # Picking a point switches to "only the selected recovery point".
        panel["radios"][self.key(pts["d1"])].set_active(True)
        self.assertTrue(panel["scope_radios"]["one"].get_active())
        self.assertIn("Only 2026-11-25 18:30 [Differential]", panel["hint"].markup)
        images = run_next()
        self.assertEqual(len(images), 1)
        self.assertIs(images[0], dict_[self.key(pts["d1"])])
        self.assertEqual(self._verify_stream(images[0]), self.v2)
        panel["scope_radios"]["all"].set_active(True)
        self.assertEqual(len(run_next()), 4)

        # Multi-select: every point of every selected folder.
        self.select(objects, "verify", self.key(pts["root"]), self.key(other))
        self.assertTrue(panel["frame"].visible)
        self.assertFalse(panel["scrolled"].get_visible())
        self.assertFalse(panel["header_grid"].get_visible())  # headers hide with the list
        self.assertIn("2 folders selected", panel["intro"].text)
        self.assertIn("5 images", panel["intro"].text)
        images = run_next()
        self.assertEqual([id(i) for i in images],
                         [id(i) for i in oldest_first + [dict_[self.key(other)]]])
        # Only single-point folders selected: panel hidden, list unchanged.
        self.select(objects, "verify", self.key(other))
        self.assertFalse(panel["frame"].visible)
        self.assertEqual(run_next(), [dict_[self.key(other)]])
        self.assertEqual(self.errors, [])

    def test_image_explorer_defaults_to_newest_full_and_keeps_the_diff_message(self):
        pts = self._build_set()
        h, objects = self._handler(self.Mode.IMAGE_EXPLORER)
        self.scan(h)
        self.select(objects, "image_explorer", self.key(pts["root"]))
        panel = h.rp_panels[self.Mode.IMAGE_EXPLORER]
        self.assertTrue(panel["frame"].visible)
        self.assertEqual(self.active_key(panel), [self.key(pts["f2"])])  # newest is a Diff
        self.assertIn("Mounts 2026-12-01 09:00 [Full]", panel["hint"].markup)

        def run_next():
            self.calls.clear()
            h.current_page = self.Page.IMAGE_EXPLORER_SOURCE_IMAGE_SELECTION
            h.next_tab(None)
            self.assertEqual(h.current_page, self.Page.IMAGE_EXPLORER_PARTITION_MOUNT, self.errors)
            return self.calls["explorer"][0]

        image = run_next()
        self.assertIs(image, h.image_folder_query.image_dict[self.key(pts["f2"])])
        self.assertEqual(os.path.dirname(
            image.image_format_dict_dict["sda1"]["absolute_filename_glob_list"][0]), pts["f2"])
        panel["radios"][self.key(pts["root"])].set_active(True)
        self.assertEqual(os.path.dirname(
            run_next().image_format_dict_dict["sda1"]["absolute_filename_glob_list"][0]), pts["root"])
        # A differential point: inline hint, then the existing mount-time message.
        panel["radios"][self.key(pts["d1"])].set_active(True)
        self.assertIn("cannot mount a differential point", panel["hint"].markup)
        image = run_next()
        self.assertTrue(image.image_format_dict_dict["sda1"]["is_rzdiff"])
        self.assertEqual(self.errors, [])


    # -- v2.3 fix round 1 (B1): incomplete points --------------------------

    def _build_set_with_incomplete_points(self):
        pts = self._build_set()
        snaps = os.path.join(pts["root"], "snapshots")
        # interrupted runs: no completion marker
        pts["f3"] = self._backup(os.path.join(snaps, "2026-12-07-0900-full"), self.v3, img_id=False)
        pts["d3"] = self._backup(os.path.join(snaps, "2026-12-08-0900-diff"), self.v4,
                                 base=pts["f2"], img_id=False)
        return pts

    def test_regression_B1_restore_panel_flags_incomplete_points(self):
        pts = self._build_set_with_incomplete_points()
        h, objects = self._handler(self.Mode.RESTORE)
        self.scan(h)
        panel = h.rp_panels[self.Mode.RESTORE]
        self.assertEqual(list(panel["radios"]),
                         [self.key(pts[n]) for n in ("d3", "f3", "d2", "f2", "d1", "root")])
        grid = panel["rows_box"].get_children()[0]
        self.assertEqual([re.sub(r"</?b>", "", grid.cells[(1, r)].text) for r in range(1, 7)],
                         ["[Differential] [Incomplete]", "[Full] [Incomplete]", "[Differential]",
                          "[Full]", "[Differential]", "[Full · Initial]"])
        self.assertTrue(grid.cells[(1, 1)].text.startswith("<b>"))  # bold
        # default = newest COMPLETE point, which is also the one marked "(latest)"
        self.assertEqual(self.active_key(panel), [self.key(pts["d2"])])
        self.assertEqual(panel["latest_key"], self.key(pts["d2"]))
        self.assertFalse(panel["radios"][self.key(pts["d3"])].get_sensitive())
        self.assertTrue(panel["radios"][self.key(pts["f3"])].get_sensitive())
        # an incomplete Full may be chosen, with an explicit warning
        panel["radios"][self.key(pts["f3"])].set_active(True)
        self.assertIn("INCOMPLETE", panel["hint"].markup)
        self.assertIn("Only the partitions that were saved", panel["hint"].markup)
        image = self._restore_to_engine(h)
        self.assertIs(image, h.image_folder_query.image_dict[self.key(pts["f3"])])
        # the incomplete differential point can never reach the engine
        panel["selected_key"] = self.key(pts["d3"])
        h.current_page = self.Page.RESTORE_SOURCE_IMAGE_SELECTION
        h.next_tab(None)
        self.assertEqual(h.current_page, self.Page.RESTORE_SOURCE_IMAGE_SELECTION)
        self.assertIn("refreshed", self.errors[-1])
        self.assertEqual(self.active_key(panel), [self.key(pts["d2"])])

    def test_regression_B1_verify_all_and_explorer_skip_incomplete_diff_points(self):
        pts = self._build_set_with_incomplete_points()
        h, objects = self._handler(self.Mode.VERIFY)
        self.scan(h)
        panel = h.rp_panels[self.Mode.VERIFY]
        self.select(objects, "verify", self.key(pts["root"]))
        self.assertIn("All 5 recovery points", panel["hint"].markup)
        self.assertIn("1 incomplete differential point(s)", panel["hint"].markup)
        self.assertEqual(panel["latest_key"], self.key(pts["d2"]))
        self.calls.clear()
        h.current_page = self.Page.VERIFY_SOURCE_IMAGE_SELECTION
        h.next_tab(None)
        dict_ = h.image_folder_query.image_dict
        self.assertEqual([id(i) for i in self.calls["start_verify"][0]],
                         [id(dict_[self.key(pts[n])]) for n in ("root", "d1", "f2", "d2", "f3")])

        h, objects = self._handler(self.Mode.IMAGE_EXPLORER)
        self.scan(h)
        self.select(objects, "image_explorer", self.key(pts["root"]))
        panel = h.rp_panels[self.Mode.IMAGE_EXPLORER]
        self.assertEqual(self.active_key(panel), [self.key(pts["f2"])])  # newest COMPLETE Full
        self.assertEqual(panel["latest_key"], self.key(pts["d2"]))  # never an incomplete point
        self.assertIn("1 incomplete differential point(s)", panel["hint"].markup)
        self.assertFalse(panel["radios"][self.key(pts["d3"])].get_sensitive())


class RecoveryPointHelpersTest(unittest.TestCase):
    def setUp(self):
        _H, self.ns = tdi.load_handler_class({})

    def test_tags_base_text_and_defaults(self):
        ns = self.ns
        diff = {"key": "d", "kind": "diff", "base_label": "Initial Full (2026-11-20 10:00)",
                "display_time": "2026-11-25 18:30", "name": "2026-11-25-1830-diff"}
        full = {"key": "f", "kind": "full", "is_root": False, "name": "x-full"}
        root = {"key": "r", "kind": "full", "is_root": True}
        self.assertEqual(ns["recovery_point_kind_tag"](diff), "[Differential]")
        self.assertEqual(ns["recovery_point_kind_tag"](full), "[Full]")
        self.assertEqual(ns["recovery_point_kind_tag"](root), "[Full · Initial]")
        self.assertEqual(ns["recovery_point_base_text"](full), "")
        self.assertEqual(ns["recovery_point_base_text"](dict(diff, base_missing=True)),
                         "Base: Initial Full (2026-11-20 10:00) (NOT FOUND)")
        self.assertEqual(ns["recovery_point_summary"](diff),
                         "2026-11-25 18:30 [Differential] Base: Initial Full (2026-11-20 10:00)")
        self.assertEqual(ns["default_recovery_point_key"]([diff, full, root]), "d")
        self.assertEqual(ns["default_recovery_point_key"]([diff, full, root], prefer_full=True), "f")
        self.assertEqual(ns["default_recovery_point_key"]([diff], prefer_full=True), "d")
        self.assertIsNone(ns["default_recovery_point_key"]([]))
        # Base / Folder / Notes shrink (ellipsize) instead of a horizontal scrollbar.
        # Folder / Notes shrink (ellipsize) instead of a horizontal scrollbar;
        # Base (column 2) is never cut so the base time stays readable.
        self.assertEqual(sorted(ns["SEEKZILLA_RP_ELLIPSIZED_COLUMNS"]), [4, 5])
        self.assertEqual(ns["recovery_point_folder_cell_text"](full), "x-full")
        self.assertEqual(ns["recovery_point_folder_cell_text"](root), "folder root")
        self.assertEqual(ns["recovery_point_folder_text"](full), "snapshots/x-full")
        latest = ns["recovery_point_latest_key"]
        self.assertEqual(latest([dict(diff, complete=False), full, root]), "f")
        self.assertEqual(latest([diff, full]), "d")
        self.assertIsNone(latest([dict(diff, complete=False)]))

    def test_points_for_root_and_verify_expansion(self):
        ns = self.ns
        q = types.SimpleNamespace(
            image_dict={"r": 1, "d": 2, "f": 3, "lone": 4},
            snapshots_by_root_key={
                "r": [{"key": "d"}, {"key": "f"}, {"key": "gone"}, {"key": "r"}],
                "lone": [{"key": "lone"}],
            },
        )
        self.assertEqual([p["key"] for p in ns["recovery_points_for_root"](q, "r")], ["d", "f", "r"])
        self.assertEqual(ns["recovery_points_for_root"](q, "lone"), [])
        self.assertEqual(ns["recovery_points_for_root"](q, "unknown"), [])
        self.assertEqual(ns["recovery_points_for_root"](None, "r"), [])
        self.assertEqual(ns["expand_verify_image_keys"](q, ["r"]), ["r", "f", "d"])
        self.assertEqual(ns["expand_verify_image_keys"](q, ["r"], only_key="f"), ["f"])
        self.assertEqual(ns["expand_verify_image_keys"](q, ["r", "lone"], only_key="f"),
                         ["r", "f", "d", "lone"])
        with self.assertRaises(KeyError):
            ns["expand_verify_image_keys"](q, ["r"], only_key="lone")

    def test_data_bytes_counts_only_the_points_own_files(self):
        with tempfile.TemporaryDirectory() as td:
            _write(os.path.join(td, "a"), "x" * 10)
            os.makedirs(os.path.join(td, "snapshots", "s"))
            _write(os.path.join(td, "snapshots", "s", "b"), "y" * 1000)
            self.assertEqual(self.ns["recovery_point_data_bytes"](td), 10)
            self.assertIsNone(self.ns["recovery_point_data_bytes"](os.path.join(td, "missing")))
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
