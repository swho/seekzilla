# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-12-17 (Community Fork): SeekZilla v2.4.2 tests: multi-threaded
#   differential writer, text size from the physical panel size, local time
#   for backup names, ISA-L build recipe (GPL-3.0-or-later).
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
import fcntl
import io
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import block_hash as bh  # noqa: E402
import diff_writer as dw  # noqa: E402
import local_clock as lc  # noqa: E402
import seekable_compressor as sc  # noqa: E402
import ui_visuals  # noqa: E402
from test_diff_engine import build_ptcl, rand_blocks  # noqa: E402
from test_display_mode import (  # noqa: E402
    XRANDR_1080P,
    XRANDR_4K_16_10_LAPTOP,
    XRANDR_4K_MONITOR,
    XRANDR_MULTI,
    XRANDR_SINGLE_MODE_4K_EDP,
    XRANDR_VMWARE,
    FakeRunner,
    sdm,
)

MiB = 1024 * 1024
REPO = Path(__file__).resolve().parents[9].parent

XRANDR_ROG_16 = """\
Screen 0: minimum 320 x 200, current 2560 x 1600, maximum 16384 x 16384
eDP-1 connected primary 2560x1600+0+0 (normal left inverted right x axis y axis) 344mm x 215mm
   2560x1600    240.00*+  60.00
"""


def flip(data, offset):
    b = bytearray(data)
    b[offset] ^= 0x01
    return bytes(b)


class _SlicedReader(io.RawIOBase):
    """read() returns at most `step` bytes, like a pipe."""

    def __init__(self, data, step):
        self._b = io.BytesIO(data)
        self._step = step

    def read(self, n=-1):
        return self._b.read(self._step if n < 0 else min(n, self._step))


class ParallelDiffWriterTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def _images(self, seed=242, tb=3000, **kw):
        rng = random.Random(seed)
        used = [i for i in range(tb) if rng.random() < 0.7]
        base = rand_blocks(rng, used, 4096, zero_every=7)
        new = dict(base)
        for i in rng.sample(used, 25):
            new[i] = rng.randbytes(4096)
        for i in rng.sample(used, 10):
            new.pop(i, None)
        for i in rng.sample(range(tb), 10):
            new.setdefault(i, rng.randbytes(4096))
        return build_ptcl(base, tb, 4096, **kw), build_ptcl(new, tb, 4096, **kw)

    def _base(self, img, chunk=65536):
        path = os.path.join(self._tmp.name, "base.rzbhash")
        bh.write_bhash_file(path, bh.build_bhash_from_stream(io.BytesIO(img), chunk))
        return path

    def _run(self, base, img, threads, step=4 * MiB):
        out = io.BytesIO()
        meta = os.path.join(self._tmp.name, f"meta{threads}")
        index = os.path.join(self._tmp.name, f"index{threads}")
        stats = dw.write_diff_stream(
            _SlicedReader(img, step), out, base_bhash_path=base, meta_output=meta,
            index_output=index, level=1, frame_size=65536, threads=2, hash_threads=threads,
        )
        self.assertEqual(stats["hash_threads"], threads)
        stats.pop("elapsed")
        stats.pop("hash_threads")
        return out.getvalue(), Path(meta).read_bytes(), Path(index).read_bytes(), stats

    def test_output_is_byte_identical_to_single_thread(self):
        for kw in ({"bpcs": 64}, {"bpcs": 7}, {"bpcs": 64, "reseed": 0}, {"checksum": False}):
            base_img, new_img = self._images(**kw)
            base = self._base(base_img)
            for step in (4093, 65536, 4 * MiB):
                with self.subTest(step=step, **kw):
                    one = self._run(base, new_img, 1, step)
                    self.assertGreater(one[3]["changed_chunks"], 0)
                    self.assertGreater(one[3]["unchanged_chunks"], 0)
                    for threads in (2, 4):
                        self.assertEqual(self._run(base, new_img, threads, step), one)

    def test_unchanged_image_writes_nothing(self):
        base_img, _new = self._images(bpcs=64)
        stats = self._run(self._base(base_img), base_img, 4)[3]
        self.assertEqual((stats["changed_chunks"], stats["delta_bytes"]), (0, 0))

    def test_corrupt_stream_fails_with_first_error_and_leaves_no_files(self):
        base_img, new_img = self._images(bpcs=64)
        base = self._base(base_img)
        start = bh.parse_partclone_header(new_img).data_start
        group = 64 * 4096 + 4
        bad = flip(flip(new_img, start + 3 * group + 100), start + 9 * group + 5)
        before = threading.active_count()
        for threads in (1, 4):
            for step in (65536, 4 * MiB):
                with self.subTest(threads=threads, step=step):
                    with self.assertRaises(bh.PartcloneStreamError) as cm:
                        self._run(base, bad, threads, step)
                    self.assertIn("checksum group 3:", str(cm.exception))
        self.assertFalse([n for n in os.listdir(self._tmp.name) if n.startswith(("meta", "index"))])
        self.assertEqual(threading.active_count(), before)

    def test_truncated_stream_fails(self):
        base_img, new_img = self._images(bpcs=64)
        base = self._base(base_img)
        for threads in (1, 4):
            with self.subTest(threads=threads), self.assertRaises(bh.PartcloneStreamError):
                self._run(base, new_img[:-5000], threads)

    def test_crc_error_before_truncation_wins(self):
        base_img, new_img = self._images(bpcs=64)
        base = self._base(base_img)
        start = bh.parse_partclone_header(new_img).data_start
        bad = flip(new_img, start + 50)[:-5000]
        for threads in (1, 4):
            with self.subTest(threads=threads), self.assertRaises(bh.PartcloneStreamError) as cm:
                self._run(base, bad, threads)
            self.assertIn("checksum group 0:", str(cm.exception))

    def test_incompatible_base_still_falls_back_to_full(self):
        base_img, _new = self._images(bpcs=64)
        other, _ = self._images(tb=3100, bpcs=64)
        out = io.BytesIO()
        with self.assertRaises(dw.FallbackFullError):
            dw.write_diff_stream(
                io.BytesIO(other), out, base_bhash_path=self._base(base_img),
                meta_output=os.path.join(self._tmp.name, "m"),
                index_output=os.path.join(self._tmp.name, "i"), hash_threads=4,
            )
        self.assertEqual(out.getvalue(), b"")

    def test_command_line_default_threads_and_corruption(self):
        base_img, new_img = self._images(bpcs=64)
        base = self._base(base_img)
        start = bh.parse_partclone_header(new_img).data_start

        def run(img, *extra):
            meta, index = (os.path.join(self._tmp.name, n) for n in ("cli-meta", "cli-index"))
            proc = subprocess.run(
                [sys.executable, "-B", dw.__file__, "--base-bhash", base, "--meta-output", meta,
                 "--index-output", index, "--level", "1", *extra],
                input=img, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
            )
            return proc, os.path.exists(meta) or os.path.exists(index)

        auto, _files = run(new_img, "--print-stats")
        one, _files = run(new_img, "--hash-threads", "1")
        self.assertEqual((auto.returncode, one.returncode), (0, 0), auto.stderr)
        self.assertIn(b"hash_threads=", auto.stderr)
        self.assertEqual(auto.stdout, one.stdout)
        for name in ("cli-meta", "cli-index"):
            os.unlink(os.path.join(self._tmp.name, name))
        bad, files = run(flip(new_img, start + 100))
        self.assertNotEqual(bad.returncode, 0)
        self.assertFalse(files)

    def test_enlarge_pipe(self):
        r, w = os.pipe()
        with os.fdopen(r, "rb") as reader, os.fdopen(w, "wb"):
            sc.enlarge_pipe(reader)
            self.assertGreaterEqual(fcntl.fcntl(r, 1032), 65536)  # F_GETPIPE_SZ
        with tempfile.TemporaryFile() as fh:
            sc.enlarge_pipe(fh)  # not a pipe: ignored
        sc.enlarge_pipe(io.BytesIO())


class TextSizeTest(unittest.TestCase):
    def _dpi(self, text, pref="1080p"):
        outputs = sdm.parse_xrandr_query(text)
        return sdm.choose_text_dpi(outputs, sdm.plan_actions(outputs, pref))

    def test_dense_laptop_panels_get_larger_text(self):
        self.assertEqual(self._dpi(XRANDR_ROG_16), 140)  # 16", 1920x1200 = 142 ppi
        self.assertEqual(self._dpi(XRANDR_4K_16_10_LAPTOP), 150)  # 14" 160 ppi, capped by the room
        self.assertEqual(self._dpi(XRANDR_SINGLE_MODE_4K_EDP), 135)  # 15.6", capped by 1080 lines

    def test_desktop_monitors_and_unknown_sizes_keep_the_default(self):
        for text in (XRANDR_4K_MONITOR, XRANDR_1080P, XRANDR_VMWARE, ""):
            self.assertIsNone(self._dpi(text))

    def test_placeholder_edid_sizes_are_ignored(self):
        for mm in ("160mm x 90mm", "340mm x 340mm", "1600mm x 900mm", "344mm x 0mm"):
            with self.subTest(mm=mm):
                self.assertIsNone(self._dpi(XRANDR_ROG_16.replace("344mm x 215mm", mm)))

    def test_small_screens_never_lose_the_layout(self):
        text = ("eDP-1 connected primary 1366x768+0+0 (normal) 256mm x 144mm\n"
                "   1366x768      60.00*+\n")
        self.assertIsNone(self._dpi(text))
        self.assertIsNone(self._dpi(XRANDR_ROG_16, "720p"))

    def test_720p_is_honoured_on_single_mode_panels(self):
        outputs = sdm.parse_xrandr_query(XRANDR_ROG_16)
        self.assertEqual(sdm.plan_actions(outputs, "720p")[0]["logical"], (1280, 800))
        self.assertEqual(sdm.plan_actions(outputs, "1080p")[0]["logical"], (1920, 1200))

    def test_rotated_panel_uses_matching_sides(self):
        text = ("eDP-1 connected primary 1200x1920+0+0 left (normal) 344mm x 215mm\n"
                "   1920x1200     60.00*+\n")
        out = sdm.parse_xrandr_query(text)[0]
        self.assertAlmostEqual(sdm.output_pixels_per_inch(out, (1200, 1920)), 141.8, delta=1)

    def test_multi_monitor_is_limited_by_the_smallest_room(self):
        dpi = self._dpi(XRANDR_MULTI)
        self.assertTrue(dpi is None or dpi <= 135)

    def test_preference(self):
        for value, want in (("off", 0), ("0", 0), ("150", 150), ("999", None), ("abc", None), ("auto", None)):
            with self.subTest(value=value):
                self.assertEqual(sdm.read_dpi_preference({"SEEKZILLA_DPI": value}, "")[0], want)
                self.assertEqual(sdm.read_dpi_preference({}, "quiet seekzilla_dpi=" + value)[0], want)
        self.assertIsNone(sdm.read_dpi_preference({}, "quiet")[0])

    def _main(self, args, text):
        with tempfile.TemporaryDirectory() as td:
            env = {"SEEKZILLA_DPI_STATE_FILE": os.path.join(td, "state"), "HOME": td,
                   "SEEKZILLA_DISPLAY_LOG": os.path.join(td, "log")}
            Path(td, ".Xresources").write_text("Xft.dpi: 100\n", encoding="utf-8")
            r = FakeRunner(text)
            with mock.patch.dict(os.environ, env):
                self.assertEqual(sdm.main(args, runner=r), 0)
            state = Path(td, "state")
            return r.changes(), state.read_text() if state.exists() else None

    def test_main_applies_resolution_then_text_size(self):
        changes, state = self._main(["--mode", "1080p", "--dpi", "auto"], XRANDR_ROG_16)
        self.assertEqual([c[0][0] for c in changes], ["xrandr", "xrdb"])
        self.assertEqual(changes[1][1], "Xft.dpi: 140\n")
        self.assertEqual(state, "Xft.dpi: 140\n")

    def test_failed_or_native_display_result_changes_nothing(self):
        for status in ("native", "failed", "no-xrandr", "xrdb"):
            with self.subTest(status=status):
                r = FakeRunner("")
                result = {"status": status, "outputs": sdm.parse_xrandr_query(XRANDR_ROG_16), "actions": []}
                self.assertIsNone(sdm.apply_text_dpi(result, None, runner=r))
                self.assertEqual(r.changes(), [])

    def test_main_off_and_explicit(self):
        changes, state = self._main(["--mode", "1080p", "--dpi", "off"], XRANDR_ROG_16)
        self.assertEqual([c[0][0] for c in changes], ["xrandr"])
        self.assertIsNone(state)
        changes, state = self._main(["--mode", "native", "--dpi", "180"], XRANDR_ROG_16)
        self.assertEqual((len(changes), state), (1, "Xft.dpi: 180\n"))

    def test_default_is_restored_on_a_later_login(self):
        with tempfile.TemporaryDirectory() as td:
            state, xres, panel = (Path(td, n) for n in ("state", "xres", "panel"))
            xres.write_text("Xft.dpi: 100\n")
            panel.write_text("Global {\n  height=41\n  iconsize=33\n}\nPlugin {\n  height=7\n}\n")
            paths = dict(dpi_state_file=str(state), xresources_path=str(xres), panel_path=str(panel))
            laptop = {"status": "noop", "outputs": sdm.parse_xrandr_query(XRANDR_ROG_16), "actions": []}
            for pref, dpi, height, icon in ((140, 140, 57, 46), (140, 140, 57, 46), (0, 100, 41, 33)):
                r = FakeRunner("")
                self.assertEqual(sdm.apply_text_dpi(laptop, pref, runner=r, **paths), dpi)
                self.assertEqual(state.read_text(), "Xft.dpi: %d\n" % dpi)
                self.assertEqual(xres.read_text(), "Xft.dpi: %d\n" % dpi)
                self.assertEqual(panel.read_text(), "Global {\n  height=%d\n  iconsize=%d\n}\n"
                                 "Plugin {\n  height=7\n}\n" % (height, icon))
            state.unlink()
            r = FakeRunner("")
            self.assertIsNone(sdm.apply_text_dpi(laptop, 0, runner=r, **paths))
            self.assertEqual(r.changes(), [])

    @unittest.skipUnless((REPO / "src/livecd").is_dir(), "needs the repository")
    def test_taskbar_constants_match_the_live_configuration(self):
        text = (REPO / "src/livecd/chroot/home/ubuntu" / sdm.PANEL_CONFIG).read_text(encoding="utf-8")
        for key, size in sdm.PANEL_SIZES.items():
            self.assertEqual(re.search(r"(?m)^\s*%s=(\d+)" % key, text).group(1), str(size))

    def test_drawn_widgets_follow_the_text_size(self):
        for dpi, want in ((96.0, 1.0), (100.0, 1.0), (140.0, 1.4), (400.0, 2.5)):
            gdk = mock.Mock()
            gdk.Screen.get_default.return_value.get_resolution.return_value = dpi
            with self.subTest(dpi=dpi), mock.patch.object(ui_visuals, "Gdk", gdk):
                self.assertAlmostEqual(ui_visuals.ui_scale(), want)
        with mock.patch.object(ui_visuals, "Gdk", None):
            self.assertEqual(ui_visuals.ui_scale(), 1.0)


LIVE = "BOOT_IMAGE=/casper/vmlinuz boot=casper quiet locale=zh_TW"
DISK_LINUX = [
    'NAME="/dev/nvme0n1p1" TYPE="part" TRAN="nvme" RM="0" FSTYPE="ntfs"',
    'NAME="/dev/nvme0n1" TYPE="disk" TRAN="nvme" RM="0" FSTYPE=""',
    'NAME="/dev/nvme0n1p3" TYPE="part" TRAN="nvme" RM="0" FSTYPE="btrfs"',
    'NAME="/dev/nvme0n1" TYPE="disk" TRAN="nvme" RM="0" FSTYPE=""',
]
USB_ONLY = [
    'NAME="/dev/sda1" TYPE="part" TRAN="" RM="0" FSTYPE="ext4"',
    'NAME="/dev/sda" TYPE="disk" TRAN="usb" RM="0" FSTYPE=""',
    'NAME="/dev/nvme0n1p1" TYPE="part" TRAN="nvme" RM="0" FSTYPE="ntfs"',
    'NAME="/dev/nvme0n1" TYPE="disk" TRAN="nvme" RM="0" FSTYPE=""',
    'NAME="/dev/loop0" TYPE="loop" TRAN="" RM="0" FSTYPE="squashfs"',
]


@unittest.skipUnless(os.path.isfile(os.path.join(lc.ZONEINFO_DIR, "zone.tab")), "needs tzdata")
class LocalTimeTest(unittest.TestCase):
    def _zone(self, env=None, cmdline=LIVE, linux=False):
        env = {"LANG": "zh_TW.UTF-8"} if env is None else env
        return lc.choose_zone(env, cmdline, linux)[0]

    def test_zone_only_when_clock_is_utc(self):
        self.assertEqual(self._zone(linux=True), "Asia/Taipei")
        # Windows-only computer: the clock shows local time already.
        self.assertEqual(self._zone(), "")

    def test_never_outside_the_live_usb_or_over_an_existing_choice(self):
        self.assertEqual(self._zone(cmdline="root=/dev/sda1 quiet", linux=True), "")
        self.assertEqual(self._zone(env={"LANG": "zh_TW.UTF-8", "TZ": "UTC"}, linux=True), "")

    def test_locales(self):
        for name, want in (("ja_JP.UTF-8", "Asia/Tokyo"), ("zh_CN.UTF-8", "Asia/Shanghai"),
                           ("de_DE.UTF-8", "Europe/Berlin"), ("en_US.UTF-8", ""), ("C.UTF-8", ""), ("", "")):
            with self.subTest(name=name):
                self.assertEqual(lc.zone_from_locale(name), want)

    def test_kernel_command_line(self):
        self.assertEqual(self._zone(cmdline=LIVE + " seekzilla_tz=America/New_York"), "America/New_York")
        for bad in ("../../etc/passwd", "Nope/City", "/etc/localtime"):
            with self.subTest(bad=bad):
                self.assertEqual(self._zone(cmdline=LIVE + " seekzilla_tz=" + bad, linux=True), "")

    def test_internal_linux_detection(self):
        self.assertTrue(lc.has_internal_linux(DISK_LINUX))
        self.assertFalse(lc.has_internal_linux(USB_ONLY))
        self.assertFalse(lc.has_internal_linux([]))

    def test_apply_changes_only_this_process(self):
        code = (
            "import datetime, sys; sys.path.insert(0, sys.argv[1]); import local_clock as lc\n"
            "lc.choose_zone = lambda: ('Asia/Taipei', 'test')\n"
            "print(datetime.datetime.now() - datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None))\n"
            "assert lc.apply_local_time() == 'Asia/Taipei'\n"
            "d = datetime.datetime.today() - datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)\n"
            "assert round(d.total_seconds() / 3600) == 8, d\n"
        )
        env = dict(os.environ, TZ="UTC", PYTHONDONTWRITEBYTECODE="1")
        proc = subprocess.run([sys.executable, "-c", code, os.path.dirname(lc.__file__)], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_apply_never_raises(self):
        with mock.patch.object(lc, "choose_zone", side_effect=RuntimeError("boom")):
            self.assertEqual(lc.apply_local_time(), "")


@unittest.skipUnless((REPO / "Makefile").is_file(), "needs the repository")
class BuildRecipeTest(unittest.TestCase):
    def test_fast_checksum_library_is_built_in_and_shipped(self):
        makefile = (REPO / "Makefile").read_text(encoding="utf-8")
        m = re.search(r"PARTCLONE_ISAL_OPT=\$\(if \$\(filter ([a-z ]+),", makefile)
        self.assertIsNotNone(m)
        self.assertIn("libisal-dev", (REPO / "Dockerfile").read_text(encoding="utf-8"))
        steps = (REPO / "src/scripts/chroot-steps-part-1.sh").read_text(encoding="utf-8")
        for codename in m.group(1).split():
            blocks = re.findall(r"^pkgs_specific_to_ubuntu\d+_" + codename + r"\w*=\((.*?)^\)", steps, re.S | re.M)
            self.assertTrue(blocks, codename)
            for block in blocks:
                self.assertIn('"libisal2"', block, codename)
                self.assertIn('"nilfs-tools"', block, codename)  # libnilfs.so.0 for partclone.nilfs2


if __name__ == "__main__":
    unittest.main()
