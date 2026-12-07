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
import subprocess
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


if __name__ == "__main__":
    unittest.main()
