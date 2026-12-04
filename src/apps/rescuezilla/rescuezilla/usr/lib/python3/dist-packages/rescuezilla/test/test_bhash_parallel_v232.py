# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-12-04 (Community Fork): SeekZilla v2.3.2 tests for the
#   parallel `.rzbhash` CRC32/SHA-256 mode of StreamingBlockHashFeed and
#   seekable_compressor --bhash-threads: byte-identical output, same errors
#   (GPL-3.0-or-later).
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
import random
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import block_hash as bh  # noqa: E402
import seekable_compressor as sc  # noqa: E402
from test_diff_engine import (  # noqa: E402
    PKG_DIR,
    build_ptcl,
    rand_blocks,
    ref_digests,
    run_py,
)

MiB = 1024 * 1024


def feed_with(data, step, chunk, workers):
    feed = bh.StreamingBlockHashFeed(chunk_size=chunk, hash_workers=workers)
    try:
        for i in range(0, len(data), step):
            feed.feed(data[i : i + step])
        return feed.finish()
    finally:
        feed.close()


def flip(data, offset):
    b = bytearray(data)
    b[offset] ^= 0x01
    return bytes(b)


class ParallelFeedTest(unittest.TestCase):
    def test_identical_digests_matrix(self):
        rng = random.Random(232)
        cases = [(512, 1003, 4096), (4096, 1500, 65536), (4096, 3000, MiB), (16384, 78, MiB)]
        for block_size, tb, chunk in cases:
            for mode in (bh.BM_BIT, bh.BM_BYTE, bh.BM_NONE):
                for checksum, reseed in ((True, 1), (True, 0), (False, 1)):
                    for step in (4093, 65536, 4 * MiB):
                        with self.subTest(bs=block_size, tb=tb, mode=mode, cs=checksum,
                                          reseed=reseed, step=step):
                            idxs = (list(range(tb)) if mode == bh.BM_NONE
                                    else [i for i in range(tb) if rng.random() < 0.6])
                            blocks = rand_blocks(rng, idxs, block_size, zero_every=5)
                            img = build_ptcl(blocks, tb, block_size, bitmap_mode=mode,
                                             checksum=checksum, bpcs=7, reseed=reseed)
                            ref = ref_digests(blocks, tb, block_size, chunk)
                            seq = feed_with(img, step, chunk, 1)
                            par = feed_with(img, step, chunk, 4)
                            self.assertEqual(seq.digests, ref)
                            self.assertEqual(par.digests, ref)
                            self.assertEqual(par.serialize(), seq.serialize())

    def _img(self, seed=5, tb=2000):
        rng = random.Random(seed)
        blocks = rand_blocks(rng, [i for i in range(tb) if rng.random() < 0.7], 4096)
        return build_ptcl(blocks, tb, 4096, bpcs=64), blocks, tb

    def _first_data_offset(self, img):
        h = bh.parse_partclone_header(img)
        return h.data_start

    def test_crc_error_same_message_as_sequential(self):
        img, _b, _tb = self._img()
        start = self._first_data_offset(img)
        group = 64 * 4096 + 4
        # corrupt group 3 AND group 9: both modes must report group 3 first
        bad = flip(flip(img, start + 3 * group + 100), start + 9 * group + 5)
        msgs = []
        for workers in (1, 4):
            with self.assertRaises(bh.PartcloneStreamError) as cm:
                feed_with(bad, 65536, MiB, workers)
            msgs.append(str(cm.exception))
        self.assertIn("checksum group 3", msgs[0])
        self.assertEqual(msgs[0], msgs[1])

    def test_crc_error_across_batches_reports_first_group(self):
        # M6: corrupt two groups in separate feed() calls (step == group size)
        # so they land in distinct worker tasks; group 1 must still be reported first.
        img, _b, _tb = self._img(seed=11)
        start = self._first_data_offset(img)
        group = 64 * 4096 + 4
        bad = flip(flip(img, start + 1 * group + 17), start + 10 * group + 23)
        for workers in (2, 4):
            with self.subTest(workers=workers), self.assertRaises(bh.PartcloneStreamError) as cm:
                feed_with(bad, group, MiB, workers)
            self.assertIn("checksum group 1", str(cm.exception))

    def test_crc_error_in_last_group_raised_by_finish(self):
        img, _b, _tb = self._img(seed=6)
        bad = flip(img, len(img) - 10)  # inside the last data group
        for workers in (1, 4):
            with self.subTest(workers=workers), self.assertRaises(bh.PartcloneStreamError):
                feed_with(bad, 4 * MiB, MiB, workers)

    def test_crc_error_beats_later_truncation(self):
        img, _b, _tb = self._img(seed=7)
        start = self._first_data_offset(img)
        bad = flip(img, start + 10)[: len(img) - 5000]
        with self.assertRaises(bh.PartcloneStreamError) as cm:
            feed_with(bad, 65536, MiB, 4)
        self.assertIn("checksum group 0", str(cm.exception))

    def test_truncation_and_trailing_bytes(self):
        img, _b, _tb = self._img(seed=8)
        for workers in (1, 4):
            with self.subTest(workers=workers):
                with self.assertRaises(bh.PartcloneStreamError) as cm:
                    feed_with(img[:-3], 65536, MiB, workers)
                self.assertIn("truncated", str(cm.exception))
                with self.assertRaises(bh.PartcloneStreamError) as cm:
                    feed_with(img + b"xx", 65536, MiB, workers)
                self.assertIn("trailing bytes", str(cm.exception))

    def test_non_partclone_passthrough_and_pool_closed(self):
        before = {t.name for t in threading.enumerate()}
        self.assertIsNone(feed_with(os.urandom(300000), 65536, MiB, 4))
        img, _b, _tb = self._img(seed=9)
        feed_with(img, 65536, MiB, 4)
        leaked = [t.name for t in threading.enumerate()
                  if t.name.startswith("rzbhash-hash") and t.name not in before]
        self.assertEqual(leaked, [])

    def test_mutable_input_buffers_are_copied(self):
        img, blocks, tb = self._img(seed=10)
        feed = bh.StreamingBlockHashFeed(chunk_size=MiB, hash_workers=3)
        buf = bytearray(65536)
        for i in range(0, len(img), 65536):
            piece = img[i : i + 65536]
            buf[: len(piece)] = piece
            feed.feed(memoryview(buf)[: len(piece)])  # caller reuses its buffer
        self.assertEqual(feed.finish().digests, ref_digests(blocks, tb, 4096, MiB))

    def test_default_bhash_threads(self):
        self.assertEqual(sc.default_bhash_threads(1), 1)
        self.assertEqual(sc.default_bhash_threads(4), 1)
        self.assertEqual(sc.default_bhash_threads(8), 2)
        self.assertEqual(sc.default_bhash_threads(16), 4)
        self.assertEqual(sc.default_bhash_threads(32), 4)


class CompressorBhashThreadsTest(unittest.TestCase):
    def test_same_rzbhash_for_1_and_4_threads(self):
        rng = random.Random(41)
        tb = 3000
        blocks = rand_blocks(rng, [i for i in range(tb) if rng.random() < 0.7], 4096, zero_every=4)
        img = build_ptcl(blocks, tb, 4096, bpcs=64, fs=b"NTFS")
        script = os.path.join(PKG_DIR, "seekable_compressor.py")
        outs = []
        with tempfile.TemporaryDirectory() as td:
            for threads in ("1", "4"):
                idx = os.path.join(td, "i%s.rzidx" % threads)
                bhp = os.path.join(td, "b%s.rzbhash" % threads)
                proc = run_py(
                    [script, "--format", "zstd", "--level", "1", "--frame-size", "65536",
                     "--threads", "2", "--index-output", idx, "--bhash-output", bhp,
                     "--bhash-threads", threads],
                    input=img,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                with open(bhp, "rb") as fh:
                    outs.append(fh.read())
            self.assertEqual(outs[0], outs[1])
            self.assertEqual(bh.load_bhash_file(os.path.join(td, "b4.rzbhash")).digests,
                             ref_digests(blocks, tb, 4096, MiB))
            # A corrupt stream still fails and leaves no index.
            bad = flip(img, bh.parse_partclone_header(img).data_start + 7)
            bhp = os.path.join(td, "bad.rzbhash")
            proc = run_py(
                [script, "--format", "zstd", "--level", "1", "--frame-size", "65536",
                 "--bhash-output", bhp, "--bhash-threads", "4"],
                input=bad,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn(b"CRC32 mismatch", proc.stderr)
            self.assertFalse(os.path.exists(bhp))

    def test_bhash_threads_option_honored(self):
        # M14: verify compress_stream actually wires bhash_threads into stats and
        # StreamingBlockHashFeed(hash_workers=...).
        import io
        from unittest import mock

        rng = random.Random(42)
        tb = 100
        blocks = rand_blocks(rng, [i for i in range(tb) if i % 2 == 0], 4096)
        img = build_ptcl(blocks, tb, 4096, bpcs=64, fs=b"EXTFS")
        seen_workers = []
        orig_feed = bh.StreamingBlockHashFeed

        def spy_feed(*args, **kwargs):
            seen_workers.append(kwargs.get("hash_workers"))
            return orig_feed(*args, **kwargs)

        with tempfile.TemporaryDirectory() as td:
            bhp = os.path.join(td, "t.rzbhash")
            stats = {}
            with mock.patch.object(bh, "StreamingBlockHashFeed", side_effect=spy_feed):
                sc.compress_stream(
                    io.BytesIO(img),
                    io.BytesIO(),
                    fmt="zstd",
                    level=1,
                    frame_size=65536,
                    threads=2,
                    stats=stats,
                    bhash_output_path=bhp,
                    bhash_threads=3,
                )
            self.assertEqual(stats.get("bhash_threads"), 3)
            self.assertEqual(seen_workers, [3])


if __name__ == "__main__":
    unittest.main()
