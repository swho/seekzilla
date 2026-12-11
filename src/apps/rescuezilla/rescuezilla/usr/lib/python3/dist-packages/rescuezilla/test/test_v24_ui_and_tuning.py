# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-12-07 (Community Fork): SeekZilla v2.4 unit tests for NTFS
#   boot-reserved size threshold, bhash_threads telemetry, Patreon removal,
#   SeekZilla Browser welcome button replacement, and ui_visuals. GPL-3.0-or-later.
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
import json
import os
import sys
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

import backup_manager
import seekable_compressor as sc
import ui_visuals
from backup_manager import BackupManager, NTFS_BOOT_RESERVED_MAX_BYTES
from utility import Utility

PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RES_DIR = os.path.normpath(
    os.path.join(PKG_DIR, "..", "..", "..", "..", "share", "rescuezilla")
)
GLADE_PATH = os.path.join(RES_DIR, "rescuezilla.glade")
REPO_ROOT = os.path.normpath(
    os.path.join(PKG_DIR, "..", "..", "..", "..", "..", "..", "..", "..", "..")
)
POLICIES_PATH = os.path.join(
    REPO_ROOT, "src", "livecd", "chroot", "usr", "lib", "firefox", "distribution", "policies.json"
)


class _DummyUi:
    def __getattr__(self, _name):
        return lambda *a, **k: None


class _DummyLogger:
    def __init__(self):
        self.lines = []

    def write(self, text):
        self.lines.append(text)

    def flush(self):
        pass


class EngineAndLogTuningTest(unittest.TestCase):
    def test_large_ntfs_skips_boot_reserved_check_and_logs_newline(self):
        bm = BackupManager(_DummyUi(), "test")
        bm.logger = _DummyLogger()
        bm.dest_dir = tempfile.gettempdir()
        bm.compression_dict = {"format": "zstd", "level": 3}
        bm.is_cloning = True  # stops cleanly right before running partclone
        bm.is_rescue = False
        bm.requested_stop = False
        bm.summary_message_lock = threading.Lock()
        bm.summary_message = ""
        bm.at_least_one_non_fatal_error = False
        bm.failed_partition_count = 0
        bm.succeeded_partition_count = 0
        bm.failed_partition_details = []
        bm.diff_base_dir = None
        bm.selected_drive_key = "/dev/nvme0n1"
        bm._reset_rzdiff_state()

        bm.partitions_to_backup = collections.OrderedDict(
            [
                ("/dev/nvme0n1p1", {"filesystem": "ntfs", "size": 500 * 1024**2, "cumulative_bytes": 0}),
                ("/dev/nvme0n1p2", {"filesystem": "ntfs", "size": NTFS_BOOT_RESERVED_MAX_BYTES + 4096, "cumulative_bytes": 500 * 1024**2}),
            ]
        )

        with (
            mock.patch.object(Utility, "umount_warn_on_busy", return_value=(True, "")),
            mock.patch.object(bm, "is_partition_windows_boot_reserved", return_value=(True, "", False)) as boot_chk,
            mock.patch.object(bm, "_backup_partition_image", return_value=None),
        ):
            res = bm._backup_partitions(env=Utility.get_env_C_locale(), total_size=NTFS_BOOT_RESERVED_MAX_BYTES + 10**9)

        self.assertIsNone(res)
        # Only the small NTFS partition (<= 10 GiB) triggers boot-reserved check.
        boot_chk.assert_called_once_with("/dev/nvme0n1p1", "/tmp/rescuezilla.ntfs.mount")
        log = "".join(bm.logger.lines)
        self.assertIn("Skipping Windows boot-reserved check for large NTFS partition /dev/nvme0n1p2", log)

    def test_backup_status_logs_end_with_newline_before_running(self):
        with open(backup_manager.__file__, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn('self._log(status_message + "\\n")', src)
        self.assertIn('self._log(filesystem_backup_message + "\\n")', src)

    def test_format_stats_line_includes_bhash_threads(self):
        line = sc.format_stats_line(
            {
                "fmt": "zstd",
                "level": 3,
                "backend": "libzstd",
                "workers": 16,
                "bhash_threads": 4,
                "frame_size": 4194304,
            },
            frames=10,
            in_bytes=40_000_000,
            out_bytes=10_000_000,
            elapsed=2.0,
        )
        self.assertIn("workers=16 bhash_threads=4 frame_size=4194304", line)


class DonateRemovalTest(unittest.TestCase):
    def test_glade_has_zero_visible_patreon_widgets(self):
        tree = ET.parse(GLADE_PATH)
        root = tree.getroot()
        found = 0
        for obj in root.iter("object"):
            oid = obj.attrib.get("id", "")
            if "patreon" in oid.lower():
                found += 1
                props = {p.attrib.get("name"): p.text for p in obj.findall("property")}
                self.assertEqual(props.get("visible"), "False", oid)
                self.assertEqual(props.get("no-show-all"), "True", oid)
        self.assertEqual(found, 10)

    def test_firefox_policies_has_no_patreon(self):
        with open(POLICIES_PATH, encoding="utf-8") as fh:
            data = json.loads(fh.read())
        text = json.dumps(data).lower()
        self.assertNotIn("patreon", text)

    def test_handler_set_patreon_always_hides(self):
        import handler as handler_mod

        fake_widgets = {
            wid: mock.MagicMock()
            for wid in (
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
            )
        }
        dummy = mock.MagicMock()
        dummy.builder.get_object.side_effect = fake_widgets.get
        handler_mod.Handler.set_patreon_call_to_action_visible(dummy, True)
        for wid, w in fake_widgets.items():
            w.set_no_show_all.assert_called_with(True)
            w.set_visible.assert_called_with(False)


class EnhancedBrowserIntegrationTest(unittest.TestCase):
    def test_welcome_button_label_has_no_beta(self):
        tree = ET.parse(GLADE_PATH)
        root = tree.getroot()
        btn = root.find(".//object[@id='welcome_button_image_explorer']")
        self.assertIsNotNone(btn)
        props = {p.attrib.get("name"): p.text for p in btn.findall("property")}
        self.assertEqual(props.get("label"), "Image Browser")
        self.assertNotIn("beta", (props.get("label") or "").lower())

    def test_display_image_explorer_wizard_launches_browser_without_duplicates(self):
        import handler as handler_mod

        dummy = mock.MagicMock()
        dummy._browser_proc = None
        proc_mock = mock.MagicMock()
        proc_mock.poll.return_value = None

        with (
            mock.patch("handler.os.path.exists", return_value=True),
            mock.patch("handler.subprocess.Popen", return_value=proc_mock) as popen_mock,
        ):
            handler_mod.Handler.display_image_explorer_wizard(dummy, None)
            self.assertEqual(popen_mock.call_count, 1)
            self.assertEqual(popen_mock.call_args.args[0], ["/usr/sbin/seekzilla-browser"])
            # Clicking again while still running must not spawn a second window.
            handler_mod.Handler.display_image_explorer_wizard(dummy, None)
            self.assertEqual(popen_mock.call_count, 1)

        # Fallback when /usr/sbin/seekzilla-browser is absent must also work (import sys present).
        dummy2 = mock.MagicMock()
        dummy2._browser_proc = None
        with (
            mock.patch("handler.os.path.exists", return_value=False),
            mock.patch("handler.subprocess.Popen", return_value=proc_mock) as popen_mock,
        ):
            handler_mod.Handler.display_image_explorer_wizard(dummy2, None)
            self.assertEqual(
                popen_mock.call_args.args[0], [sys.executable, "-m", "rescuezilla_browser"]
            )

    def test_welcome_png_assets_are_real_pngs(self):
        for name in (
            "button_backup.png",
            "button_restore.png",
            "button_clone.png",
            "button_verify.png",
            "button_image_explorer.png",
        ):
            path = os.path.join(RES_DIR, name)
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(8), b"\x89PNG\r\n\x1a\n", name)


class UiVisualsTest(unittest.TestCase):
    def test_mode_steps_and_diagram_nodes(self):
        self.assertEqual(len(ui_visuals.get_mode_steps("backup")), 9)
        self.assertEqual(len(ui_visuals.get_mode_steps("restore")), 7)
        self.assertEqual(len(ui_visuals.get_mode_steps("verify")), 4)
        self.assertEqual(len(ui_visuals.get_mode_steps("clone")), 7)
        self.assertEqual(len(ui_visuals.WIZARD_STEP_HEADERS), 27)
        for mode, count in (("backup", 9), ("restore", 7), ("verify", 4), ("clone", 7)):
            for idx in range(count):
                left, act, right = ui_visuals._diagram_nodes_for(mode, idx)
                self.assertTrue(left and act and right)

    def test_install_headers_graceful_without_cairo(self):
        builder = mock.MagicMock()
        with mock.patch.object(ui_visuals, "cairo", None):
            self.assertEqual(ui_visuals.install_wizard_step_headers(builder), [])
            self.assertEqual(ui_visuals.install_summary_status_icons(builder), {})
            self.assertIsNone(ui_visuals.make_inline_icon("drive"))
            self.assertIsNone(ui_visuals.StatusIconWidget().widget)

    def test_stepper_no_stray_diagonal_lines(self):
        """Regression: PangoCairo show_layout must not leak current_point into next step arc."""
        cairo_mod = ui_visuals.cairo
        if cairo_mod is None:
            self.skipTest("cairo unavailable")
        width, height = 760, 50
        for mode, step_idx in (("restore", 1), ("backup", 3), ("verify", 1), ("clone", 2)):
            surf = cairo_mod.ImageSurface(cairo_mod.FORMAT_ARGB32, width, height)
            ctx = cairo_mod.Context(surf)
            ui_visuals._draw_stepper_and_diagram(ctx, float(width), float(height), mode, step_idx)
            self.assertFalse(ctx.has_current_point(), (mode, step_idx))
            surf.flush()
            stride = surf.get_stride()
            buf = bytes(surf.get_data())
            # Strip y=29..30 between inactive step circles (bottom ~27) and label text (top ~32)
            # across x=40..stepper_w-16 (exclude divider at width-150): must equal _BG_CARD everywhere.
            bg_b, bg_g, bg_r = [
                int(round(c * 255)) for c in (ui_visuals._BG_CARD[2], ui_visuals._BG_CARD[1], ui_visuals._BG_CARD[0])
            ]
            # Find xs of inactive steps (>= step_idx + 1) and test midpoint horizontal gaps where halo never reaches
            steps = ui_visuals.get_mode_steps(mode)
            stepper_w = width - 144.0 - 12.0
            usable_w = stepper_w - 56.0
            xs = [28.0 + usable_w * i / max(1, len(steps) - 1) for i in range(len(steps))]
            for i in range(step_idx + 1, len(steps) - 1):
                mx1 = int(xs[i] + 15)
                mx2 = int(xs[i + 1] - 15)
                for y in (29, 30):
                    for x in range(mx1, mx2):
                        off = y * stride + x * 4
                        b, g, r = buf[off], buf[off + 1], buf[off + 2]
                        self.assertLessEqual(abs(b - bg_b), 2, (mode, i, x, y, (r, g, b)))
                        self.assertLessEqual(abs(g - bg_g), 2, (mode, i, x, y, (r, g, b)))
                        self.assertLessEqual(abs(r - bg_r), 2, (mode, i, x, y, (r, g, b)))

    def test_branch_bus_widget_draws_cleanly(self):
        cairo_mod = ui_visuals.cairo
        if cairo_mod is None:
            self.skipTest("cairo unavailable")
        width, height = 280, 20
        surf = cairo_mod.ImageSurface(cairo_mod.FORMAT_ARGB32, width, height)
        ctx = cairo_mod.Context(surf)
        ui_visuals._draw_branch_bus(
            ctx,
            float(width),
            float(height),
            140.0,
            [60.0, 220.0],
            active_index=1,
            active_color=(0.02, 0.59, 0.41),
        )
        self.assertFalse(ctx.has_current_point())
        surf.flush()


class FastScanAndTimelineSelectionTest(unittest.TestCase):
    def test_image_folder_query_skips_split_siblings_after_parts(self):
        import tempfile
        from image_folder_query import ImageFolderQuery

        with tempfile.TemporaryDirectory() as td:
            img_dir = os.path.join(td, "2026-12-07-img-seekzilla")
            os.makedirs(img_dir)
            with open(os.path.join(img_dir, "parts"), "w") as fh:
                fh.write("sda1\n")
            for idx in range(50):
                with open(os.path.join(img_dir, f"sda1.ext4-ptcl-img.zst.a{chr(97 + idx % 26)}{idx}"), "wb") as fh:
                    fh.write(b"x")
            with open(os.path.join(img_dir, "extra-disk.img"), "wb") as fh:
                fh.write(b"x")

            q = ImageFolderQuery.__new__(ImageFolderQuery)
            q.image_dict = {}
            q.top_level_image_keys = []
            q.snapshots_by_root_key = {}
            q.ignore_folder_set = set()
            q.failed_to_read_image_dict = {}
            q.query_path = td
            q.requested_stop_lock = __import__("threading").Lock()
            q.requested_stop = False
            q.image_folder_query_in_progress = False
            q.please_wait_popup = mock.MagicMock()

            seen_files = []
            orig_scan_file = ImageFolderQuery.scan_file

            def spy_scan_file(abs_p, rel_p):
                seen_files.append(os.path.basename(abs_p))
                return orig_scan_file(q, abs_p, rel_p)

            q.scan_file = spy_scan_file
            with (
                mock.patch("image_folder_query.GLib.idle_add"),
                mock.patch("image_folder_query.ClonezillaImage.get_clonezilla_image_dict", return_value={"k": mock.MagicMock(warning_dict={}, absolute_path=os.path.join(img_dir, "parts"))}),
                mock.patch.object(q, "_scan_backup_set_snapshots"),
            ):
                ImageFolderQuery.scan_image_directory(q)
            self.assertEqual(seen_files, ["parts"])

    def test_backup_mode_selected_image_folder_uses_fast_scan_not_image_folder_query(self):
        import handler as handler_mod
        from wizard_state import Mode

        dummy = mock.MagicMock()
        dummy.mode = Mode.BACKUP
        dummy.image_folder_query = mock.MagicMock()
        dummy._start_backup_set_fast_scan = mock.MagicMock()

        handler_mod.Handler.selected_image_folder(dummy, "/mnt/backup/my-sets", False)
        dummy._start_backup_set_fast_scan.assert_called_once_with("/mnt/backup/my-sets")
        dummy.image_folder_query.query_folder.assert_not_called()

    def test_backup_set_timeline_honors_selected_earlier_full_base(self):
        import tempfile
        import handler as handler_mod

        with tempfile.TemporaryDirectory() as td:
            f1 = os.path.join(td, "setA")
            d1 = os.path.join(f1, "snapshots", "2026-11-10-diff")
            f2 = os.path.join(f1, "snapshots", "2026-11-20-full")
            for p in (f1, d1, f2):
                os.makedirs(p)
            # Populate minimal .rzbhash on f1 so index state is complete
            with open(os.path.join(f1, "sda1.ext4-ptcl-img.zst.aa"), "wb") as fh:
                fh.write(b"z")
            with open(os.path.join(f1, "Info-bhash-sda1.rzbhash"), "wb") as fh:
                fh.write(b"bhash")

            p1 = {"path": f1, "kind": "root_full", "is_root": True, "complete": True, "display_time": "2026-11-01 10:00", "name": "setA"}
            p2 = {"path": d1, "kind": "diff", "is_root": False, "complete": True, "display_time": "2026-11-10 10:00", "name": "2026-11-10-diff"}
            p3 = {"path": f2, "kind": "full", "is_root": False, "complete": True, "display_time": "2026-11-20 10:00", "name": "2026-11-20-full"}
            entry = {
                "set_dir": f1,
                "set_name": "setA",
                "timeline": [p3, p2, p1],
                "latest_full_dir": f2,
                "latest_full_display": "2026-11-20 10:00",
                "has_complete_full": True,
                "bhash_parts": ["sda1"],
                "missing_images": [],
                "has_any_bhash": True,
                "not_indexable_reason": "",
            }
            model = handler_mod.backup_set_timeline_model(entry, "existing_diff", selected_base_dir=f1)
            bases = [b for b in model["blocks"] if b.get("is_base")]
            self.assertEqual(len(bases), 1)
            self.assertEqual(bases[0]["point"]["path"], f1)
            self.assertIn("2026-11-01", model["explanation"])

            choice = handler_mod.Handler._make_backup_set_choice("existing_diff", entry, base_dir=f1)
            self.assertEqual(choice["base_dir"], f1)
            sel = handler_mod.build_backup_set_diff_selection(["/dev/sda"], {"/dev/sda": choice}, {"/dev/sda": [entry]})
            self.assertEqual(sel["base_dirs_by_drive"]["/dev/sda"], f1)

    def test_restore_and_verify_timeline_ordering_and_click_sync(self):
        import handler as handler_mod
        from wizard_state import Mode

        # handler_mod fake/stub panel matching _rebuild_recovery_point_timeline contracts
        class _MiniWidget:
            def __init__(self, *a, **k):
                self._children = []
                self._visible = True
                self._active = False
                self._handlers = {}

            def add(self, w):
                self._children.append(w)

            def pack_start(self, w, *a):
                self._children.append(w)

            def remove(self, w):
                if w in self._children:
                    self._children.remove(w)

            def get_children(self):
                return list(self._children)

            def destroy(self):
                pass

            def set_border_width(self, *a):
                pass

            def set_markup(self, *a):
                pass

            def set_tooltip_text(self, *a):
                pass

            def set_visible(self, v):
                self._visible = bool(v)

            def show_all(self):
                pass

            def add_events(self, *a):
                pass

            def connect(self, sig, fn, *args):
                self._handlers[sig] = (fn, args)

            def trigger(self, sig="button-press-event"):
                fn, args = self._handlers[sig]
                return fn(self, None, *args)

            def get_sensitive(self):
                return True

            def set_active(self, val):
                self._active = val
                if val and "toggled" in self._handlers:
                    fn, args = self._handlers["toggled"]
                    fn(self, *args)

            def get_active(self):
                return self._active

        class _FakeStyleCtx:
            def __init__(self):
                self.classes = set()

            def add_class(self, c):
                self.classes.add(c)

            def remove_class(self, c):
                self.classes.discard(c)

        tbox = _MiniWidget()
        tscrolled = _MiniWidget()
        p_full1 = {
            "key": "/set/parts:sda",
            "dir": "/set",
            "realpath": "/set",
            "kind": "root_full",
            "display_time": "2026-11-01 10:00",
            "complete": True,
        }
        p_diff1 = {
            "key": "/set/snapshots/d1/parts:sda",
            "dir": "/set/snapshots/d1",
            "realpath": "/set/snapshots/d1",
            "kind": "diff",
            "display_time": "2026-11-08 10:00",
            "complete": True,
            "base_realpath": "/set",
        }
        r_full1 = _MiniWidget()
        r_diff1 = _MiniWidget()
        panel = {
            "timeline_box": tbox,
            "timeline_scrolled": tscrolled,
            "timeline_nodes": {},
            # points stored newest-first on panel["points"]
            "points": [p_diff1, p_full1],
            "latest_key": p_diff1["key"],
            "selected_key": p_diff1["key"],
            "radios": {p_diff1["key"]: r_diff1, p_full1["key"]: r_full1},
            "scope_radios": {"all": _MiniWidget(), "one": _MiniWidget()},
            "scope": "all",
            "hint": _MiniWidget(),
        }
        dummy = mock.MagicMock()
        dummy.rp_panels = {Mode.RESTORE: panel}
        dummy._rp_rebuilding = False
        dummy._add_css_class = lambda w, *cls: None
        dummy._on_rp_timeline_node_clicked = lambda *a: handler_mod.Handler._on_rp_timeline_node_clicked(dummy, *a)
        dummy._update_recovery_point_timeline_styles = lambda m: handler_mod.Handler._update_recovery_point_timeline_styles(dummy, m)
        dummy._update_recovery_point_hint = lambda m: None
        r_full1.connect(
            "toggled",
            lambda w, m, k: handler_mod.Handler._on_recovery_point_toggled(dummy, w, m, k),
            Mode.RESTORE,
            p_full1["key"],
        )

        with (
            mock.patch.object(handler_mod.Gtk, "Box", _MiniWidget),
            mock.patch.object(handler_mod.Gtk, "EventBox", _MiniWidget),
            mock.patch.object(handler_mod.Gtk, "Label", _MiniWidget),
            mock.patch.object(handler_mod, "recovery_point_data_bytes", return_value=1024),
        ):
            handler_mod.Handler._rebuild_recovery_point_timeline(dummy, Mode.RESTORE)

        # Chronological order: oldest (p_full1) -> newest (p_diff1)
        self.assertEqual(list(panel["timeline_nodes"].keys()), [p_full1["key"], p_diff1["key"]])
        ctxs = {}
        for k, node in panel["timeline_nodes"].items():
            ctx = _FakeStyleCtx()
            ctxs[k] = ctx
            node["event"].get_style_context = mock.MagicMock(return_value=ctx)

        # Initially p_diff1 is selected -> p_diff1 has rz-tl-selected and p_full1 has rz-tl-base-green
        handler_mod.Handler._update_recovery_point_timeline_styles(dummy, Mode.RESTORE)
        self.assertIn("rz-tl-selected", ctxs[p_diff1["key"]].classes)
        self.assertIn("rz-tl-base-green", ctxs[p_full1["key"]].classes)

        # Clicking full1 node activates r_full1 radio and updates selected_key
        panel["timeline_nodes"][p_full1["key"]]["event"].trigger("button-press-event")
        self.assertTrue(r_full1.get_active())
        self.assertEqual(panel["selected_key"], p_full1["key"])
        self.assertIn("rz-tl-selected", ctxs[p_full1["key"]].classes)
        self.assertNotIn("rz-tl-base-green", ctxs[p_full1["key"]].classes)

    def test_finish_backup_set_fast_scan_ignores_stale_generation(self):
        import handler as handler_mod

        active_popup = mock.MagicMock()
        main_win = mock.MagicMock()
        dummy = mock.MagicMock()
        dummy._bset_scan_gen = 5
        dummy._bset_fast_scan_popup = active_popup
        dummy._get_builder_object.return_value = main_win

        handler_mod.Handler._finish_backup_set_fast_scan(dummy, 4, "/mnt/backup", {})
        active_popup.destroy.assert_not_called()
        main_win.set_sensitive.assert_not_called()
        dummy._apply_backup_set_scan_result.assert_not_called()

    def test_start_backup_set_fast_scan_executes_without_missing_imports(self):
        import tempfile
        import handler as handler_mod

        with tempfile.TemporaryDirectory() as td:
            lbl = mock.MagicMock()
            main_win = mock.MagicMock()
            dummy = mock.MagicMock()
            dummy._bset_scan_gen = 0
            dummy._bset_fast_scan_popup = None
            dummy.image_folder_query = mock.MagicMock()
            dummy.drive_query = mock.MagicMock(drive_state={})
            dummy.partitions_to_backup_by_drive = {}
            dummy._get_backup_drive_keys.return_value = ["/dev/sda"]
            dummy._get_builder_object.side_effect = (
                lambda name: lbl if name == "backup_folder_label" else (main_win if name == "main_window" else None)
            )
            finished = __import__("threading").Event()
            idle_calls = []

            def fake_idle_add(fn, *args):
                idle_calls.append((fn, args))
                finished.set()

            popup_inst = mock.MagicMock()
            with (
                mock.patch.object(handler_mod, "PleaseWaitModalPopup", return_value=popup_inst),
                mock.patch.object(handler_mod.GLib, "idle_add", side_effect=fake_idle_add),
                mock.patch.object(handler_mod.backup_set, "discover_per_drive_backup_sets", return_value={"drives": {}}),
            ):
                handler_mod.Handler._start_backup_set_fast_scan(dummy, td)
                self.assertTrue(finished.wait(timeout=3.0))
            lbl.set_text.assert_called_with(td)
            self.assertEqual(dummy.image_folder_query.query_path, td)
            self.assertEqual(len(idle_calls), 1)

    def test_step4_css_specificity_order(self):
        import handler as handler_mod

        css = handler_mod.SEEKZILLA_STEP4_CSS
        for base_cls in (".rz-tl-block", ".rz-tl-rp-node"):
            for state_cls in (".rz-tl-base ", ".rz-tl-base-green", ".rz-tl-selected"):
                self.assertLess(
                    css.index(base_cls),
                    css.index(state_cls),
                    f"{state_cls} must follow {base_cls} in CSS cascade",
                )

    def test_group_timeline_by_full_base_interleaved_and_orphan(self):
        import backup_set

        f1 = {"path": "/set", "realpath": "/set", "kind": "full", "is_root": True, "display_time": "2026-12-01 10:00"}
        d1 = {"path": "/set/snapshots/d1", "realpath": "/set/snapshots/d1", "kind": "diff", "base_resolved_realpath": "/set"}
        f2 = {"path": "/set/snapshots/f2", "realpath": "/set/snapshots/f2", "kind": "full", "is_root": False}
        d2 = {"path": "/set/snapshots/d2", "realpath": "/set/snapshots/d2", "kind": "diff", "base_realpath": "/set"}
        d3 = {"path": "/set/snapshots/d3", "realpath": "/set/snapshots/d3", "kind": "diff", "base_realpath": "/set/snapshots/f2"}
        d_orphan = {"path": "/set/snapshots/do", "realpath": "/set/snapshots/do", "kind": "diff", "base_realpath": "/set/snapshots/missing"}

        groups = backup_set.group_timeline_by_full_base([f1, d1, f2, d2, d3, d_orphan])
        self.assertEqual(len(groups), 3)
        self.assertEqual(groups[0]["label"], "F1")
        self.assertIs(groups[0]["full"], f1)
        self.assertEqual(groups[0]["diffs"], [d1, d2])
        self.assertEqual(groups[1]["label"], "F2")
        self.assertIs(groups[1]["full"], f2)
        self.assertEqual(groups[1]["diffs"], [d3])
        self.assertEqual(groups[2]["label"], "?")
        self.assertIsNone(groups[2]["full"])
        self.assertEqual(groups[2]["diffs"], [d_orphan])

    @staticmethod
    def _write_fake_full(folder, parts=("sda1",), disk="sda"):
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "parts"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(parts) + "\n")
        with open(os.path.join(folder, "disk"), "w", encoding="utf-8") as fh:
            fh.write(disk + "\n")
        with open(os.path.join(folder, "Info-img-id.txt"), "w", encoding="utf-8") as fh:
            fh.write("ok\n")
        for p in parts:
            with open(os.path.join(folder, f"{p}.ext4-ptcl-img.zst.aa"), "wb") as fh:
                fh.write(b"fake-ptcl-" + p.encode())
            with open(os.path.join(folder, f"Info-bhash-{p}.rzbhash"), "wb") as fh:
                fh.write(b"BHASH")

    @staticmethod
    def _write_fake_diff(diff_dir, base_rel, base_suggested, parts=("sda1",), disk="sda"):
        import diff_format

        os.makedirs(diff_dir, exist_ok=True)
        with open(os.path.join(diff_dir, "parts"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(parts) + "\n")
        with open(os.path.join(diff_dir, "disk"), "w", encoding="utf-8") as fh:
            fh.write(disk + "\n")
        with open(os.path.join(diff_dir, "Info-img-id.txt"), "w", encoding="utf-8") as fh:
            fh.write("ok\n")
        manifest_parts = {}
        for p in parts:
            manifest_parts[p] = diff_format.make_partition_entry(
                short_part=p,
                fs="ext4",
                compression="zstd",
                base_bhash_sha256=b"\x11" * 32,
            )
            with open(os.path.join(diff_dir, f"{p}.ext4-rzdiff-img.zst.aa"), "wb") as fh:
                fh.write(b"DIFF")
            with open(os.path.join(diff_dir, diff_format.get_diff_meta_filename(p, "ext4")), "wb") as fh:
                fh.write(b"META")
        manifest = diff_format.make_manifest(
            base_relative_path=base_rel,
            base_suggested_dir_name=base_suggested,
            partitions=manifest_parts,
        )
        diff_format.write_diff_manifest(diff_dir, manifest)

    def test_render_timeline_blocks_reports_drawn_diff_row(self):
        """Step 4 sizes its scrolled window from the rows _render_timeline_blocks really drew."""
        import handler as handler_mod

        class _AnyWidget:
            def __init__(self, *a, **k):
                self._children = []

            def pack_start(self, w, *a):
                self._children.append(w)

            def get_children(self):
                return list(self._children)

            def remove(self, w):
                self._children.remove(w)

            def __getattr__(self, _name):
                return lambda *a, **k: None

        dummy = mock.MagicMock()
        dummy.diff_bhash_build_in_progress = False
        dummy._bset_delete_in_progress = False
        dummy._add_css_class = lambda w, *cls: None
        dummy._format_bytes = lambda n: f"{n} B"

        def _full(path, is_base):
            return {
                "point": {"path": path, "realpath": path, "kind": "full"},
                "is_base": is_base,
                "complete": True,
                "time_text": "2026-12-01 10:00",
                "type_text": "Full",
            }

        def _diff(path):
            return {
                "point": {"path": path, "realpath": path, "kind": "diff"},
                "complete": True,
                "time_text": "2026-12-02 10:00",
                "type_text": "Diff",
            }

        cases = [
            ("new folder", {"action": "new_full", "groups": []}, False),
            (
                "new Full in set, no Diffs",
                {"action": "existing_full", "groups": [{"label": "F1", "full": _full("/s", False), "diffs": []}]},
                False,
            ),
            (
                "existing Diffs",
                {
                    "action": "existing_full",
                    "groups": [{"label": "F1", "full": _full("/s", False), "diffs": [_diff("/s/snapshots/d1")]}],
                },
                True,
            ),
            (
                "pending Diff on the marked base",
                {"action": "existing_diff", "groups": [{"label": "F1", "full": _full("/s", True), "diffs": []}]},
                True,
            ),
            # No group is marked as base (the base path matched no point): the pending Diff is
            # still drawn, under the last Full, so the timeline has two rows.
            (
                "pending Diff, no marked base",
                {
                    "action": "existing_diff",
                    "groups": [
                        {"label": "F1", "full": _full("/s", False), "diffs": []},
                        {"label": "F2", "full": _full("/s/snapshots/f2", False), "diffs": []},
                    ],
                },
                True,
            ),
            (
                "Differential not possible",
                {
                    "action": "existing_diff",
                    "blocked": True,
                    "groups": [{"label": "F1", "full": _full("/s", False), "diffs": []}],
                },
                False,
            ),
        ]
        with (
            mock.patch.object(handler_mod.Gtk, "Box", _AnyWidget),
            mock.patch.object(handler_mod.Gtk, "EventBox", _AnyWidget),
            mock.patch.object(handler_mod.Gtk, "Label", _AnyWidget),
            mock.patch.object(handler_mod.Gtk, "Button", _AnyWidget),
            mock.patch.object(handler_mod, "ui_visuals", None),
        ):
            for name, model, want in cases:
                with self.subTest(name):
                    got = handler_mod.Handler._render_timeline_blocks(dummy, _AnyWidget(), model)
                    self.assertIs(got, want)

    def test_delete_single_diff_preserves_full_and_siblings(self):
        import tempfile
        import backup_set

        with tempfile.TemporaryDirectory() as td:
            set_dir = os.path.join(td, "2026-12-01-1000-img-seekzilla")
            self._write_fake_full(set_dir)
            d1 = os.path.join(set_dir, "snapshots", "2026-12-02-1000-diff")
            d2 = os.path.join(set_dir, "snapshots", "2026-12-03-1000-diff")
            self._write_fake_diff(d1, "../..", os.path.basename(set_dir))
            self._write_fake_diff(d2, "../..", os.path.basename(set_dir))

            plan = backup_set.plan_delete_backup_point(set_dir, d1, parent_dir=td)
            self.assertTrue(plan["allowed"], plan.get("error"))
            self.assertEqual(plan["mode"], "delete_diff")
            self.assertEqual(plan["dependent_diffs"], [])
            res = backup_set.execute_delete_backup_point(plan)
            self.assertTrue(res["ok"])
            self.assertFalse(os.path.exists(d1))
            self.assertTrue(os.path.isdir(set_dir))
            self.assertTrue(os.path.isdir(d2))

    def test_delete_snapshot_full_without_and_with_dependent_diffs(self):
        import tempfile
        import backup_set

        with tempfile.TemporaryDirectory() as td:
            set_dir = os.path.join(td, "2026-12-01-1000-img-seekzilla")
            self._write_fake_full(set_dir)
            f2 = os.path.join(set_dir, "snapshots", "2026-12-02-1000-full")
            f3 = os.path.join(set_dir, "snapshots", "2026-12-03-1000-full")
            d3 = os.path.join(set_dir, "snapshots", "2026-12-04-1000-diff")
            self._write_fake_full(f2)
            self._write_fake_full(f3)
            self._write_fake_diff(d3, "../2026-12-03-1000-full", "2026-12-03-1000-full")

            # Standalone snapshot Full with 0 dependents
            plan_f2 = backup_set.plan_delete_backup_point(set_dir, f2, parent_dir=td)
            self.assertTrue(plan_f2["allowed"])
            self.assertEqual(plan_f2["mode"], "delete_snapshot_full")
            self.assertEqual(plan_f2["dependent_diffs"], [])
            backup_set.execute_delete_backup_point(plan_f2)
            self.assertFalse(os.path.exists(f2))
            self.assertTrue(os.path.isdir(f3))
            self.assertTrue(os.path.isdir(d3))

            # Snapshot Full with 1 dependent Diff -> both removed, root kept
            plan_f3 = backup_set.plan_delete_backup_point(set_dir, f3, parent_dir=td)
            self.assertTrue(plan_f3["allowed"])
            self.assertEqual(plan_f3["mode"], "delete_snapshot_full")
            self.assertEqual([d["path"] for d in plan_f3["dependent_diffs"]], [d3])
            backup_set.execute_delete_backup_point(plan_f3)
            self.assertFalse(os.path.exists(f3))
            self.assertFalse(os.path.exists(d3))
            self.assertTrue(os.path.isdir(set_dir))
            self.assertFalse(os.path.exists(os.path.join(set_dir, "snapshots")))

    def test_delete_root_full_promotes_next_full_and_rebases_diffs(self):
        import tempfile
        import backup_set
        import diff_format

        with tempfile.TemporaryDirectory() as td:
            set_dir = os.path.join(td, "2026-12-01-1000-img-seekzilla")
            self._write_fake_full(set_dir)
            d1 = os.path.join(set_dir, "snapshots", "2026-12-02-1000-diff")
            f2 = os.path.join(set_dir, "snapshots", "2026-12-05-1200-full")
            d2 = os.path.join(set_dir, "snapshots", "2026-12-06-1500-diff")
            self._write_fake_diff(d1, "../..", os.path.basename(set_dir))
            self._write_fake_full(f2)
            self._write_fake_diff(d2, "../2026-12-05-1200-full", "2026-12-05-1200-full")

            plan = backup_set.plan_delete_backup_point(set_dir, set_dir, parent_dir=td)
            self.assertTrue(plan["allowed"], plan.get("error"))
            self.assertEqual(plan["mode"], "delete_root_promote")
            self.assertEqual(os.path.basename(plan["promote_full"]["path"]), "2026-12-05-1200-full")
            self.assertEqual([d["path"] for d in plan["dependent_diffs"]], [d1])
            self.assertEqual([d["path"] for d in plan["rebased_diffs"]], [d2])
            expected_promoted = os.path.join(td, "2026-12-05-1200-img-seekzilla")
            self.assertEqual(plan["renamed_set_dir"], expected_promoted)

            res = backup_set.execute_delete_backup_point(plan)
            self.assertTrue(res["ok"])
            self.assertEqual(res["final_set_dir"], expected_promoted)
            self.assertFalse(os.path.exists(set_dir))
            self.assertTrue(os.path.isdir(expected_promoted))
            new_d2 = os.path.join(expected_promoted, "snapshots", "2026-12-06-1500-diff")
            self.assertTrue(os.path.isdir(new_d2))
            self.assertFalse(os.path.exists(os.path.join(expected_promoted, "snapshots", "2026-12-05-1200-full")))

            rebased_manifest = diff_format.load_diff_manifest(new_d2)
            self.assertEqual(rebased_manifest["base_image"]["relative_path"], "../..")
            self.assertEqual(
                rebased_manifest["base_image"]["suggested_dir_name"],
                "2026-12-05-1200-img-seekzilla",
            )
            info = backup_set.inspect_backup_set(expected_promoted)
            self.assertIsNotNone(info)
            self.assertEqual(info["snapshot_count"], 2)
            self.assertEqual(info["full_count"], 1)
            self.assertEqual(info["diff_count"], 1)

    def test_delete_last_root_full_deletes_entire_set(self):
        import tempfile
        import backup_set

        with tempfile.TemporaryDirectory() as td:
            set_dir = os.path.join(td, "2026-12-01-1000-img-seekzilla")
            self._write_fake_full(set_dir)
            d1 = os.path.join(set_dir, "snapshots", "2026-12-02-1000-diff")
            self._write_fake_diff(d1, "../..", os.path.basename(set_dir))

            plan = backup_set.plan_delete_backup_point(set_dir, set_dir, parent_dir=td)
            self.assertTrue(plan["allowed"])
            self.assertEqual(plan["mode"], "delete_entire_set")
            res = backup_set.execute_delete_backup_point(plan)
            self.assertTrue(res["ok"])
            self.assertIsNone(res["final_set_dir"])
            self.assertFalse(os.path.exists(set_dir))

    def test_delete_rejects_symlink_and_outside_parent_dir(self):
        import tempfile
        import backup_set

        with tempfile.TemporaryDirectory() as td:
            parent_a = os.path.join(td, "a")
            parent_b = os.path.join(td, "b")
            os.makedirs(parent_a)
            os.makedirs(parent_b)
            set_dir = os.path.join(parent_a, "2026-12-01-1000-img-seekzilla")
            self._write_fake_full(set_dir)
            sym_set = os.path.join(parent_a, "2026-12-01-1000-sym-seekzilla")
            os.symlink(set_dir, sym_set)

            bad_outside = backup_set.plan_delete_backup_point(set_dir, set_dir, parent_dir=parent_b)
            self.assertFalse(bad_outside["allowed"])

            bad_sym = backup_set.plan_delete_backup_point(sym_set, sym_set, parent_dir=parent_a)
            self.assertFalse(bad_sym["allowed"])


if __name__ == "__main__":
    unittest.main()
