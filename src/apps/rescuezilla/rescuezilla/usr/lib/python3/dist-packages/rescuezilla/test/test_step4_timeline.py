# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-11-29 (Community Fork): SeekZilla v2.3.1 Backup Step 4 card
#   timeline, index state, per-partition outcomes and the cancelled index
#   build note (pure helpers of handler.py + the fake-GTK Step 4 workflow).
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
import sys
import types
import unittest
from unittest import mock

import backup_manager
import block_hash as bh
import utility

# Shared fixtures of the sibling test module (works for `discover -s test`
# and for `python3 -m unittest test.test_step4_timeline`).
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_diff_integration as tdi  # noqa: E402

NOW = datetime.datetime(2026, 11, 29, 14, 0)


def _point(when, kind="full", is_root=False, complete=True, path=None):
    return {
        "display_time": when,
        "kind": kind,
        "is_root": is_root,
        "complete": complete,
        "path": path or "/b/set/snapshots/" + when.replace(" ", "-").replace(":", ""),
        "name": when,
    }


def _entry(points, latest_full_path, **extra):
    """backup_set-like entry; `points` oldest first (the scan lists newest first)."""
    entry = {
        "set_dir": "/b/set",
        "set_name": "set",
        "timeline": list(reversed(points)),
        "snapshot_count": len(points),
        "latest_full_dir": latest_full_path,
        "latest_full_display": next(
            (p["display_time"] for p in points if p["path"] == latest_full_path), ""
        ),
        "latest_full_is_root": latest_full_path == "/b/set",
        "has_complete_full": latest_full_path is not None,
        "bhash_parts": ["sda1"],
        "missing_images": [],
        "has_any_bhash": True,
        "not_indexable_reason": "",
    }
    entry.update(extra)
    return entry


class TimelineModelTest(unittest.TestCase):
    def setUp(self):
        _cls, self.ns = tdi.load_handler_class({})
        self.model = lambda *a, **k: self.ns["backup_set_timeline_model"](*a, now=NOW, **k)

    @staticmethod
    def _shape(model):
        return [
            (b["kind"], b["time_text"], b["type_text"], b["is_base"]) for b in model["blocks"]
        ]

    def test_new_folder_shows_only_this_backup(self):
        for entry in (None, _entry([_point("2026-11-01 10:00", is_root=True, path="/b/set")], "/b/set")):
            m = self.model(entry, "new_full")
            self.assertEqual(self._shape(m), [("this", "This backup", "Full, new folder", False)])
            self.assertIn("creates a new backup folder", m["explanation"])

    def test_differential_marks_the_base_and_adds_this_backup_last(self):
        pts = [
            _point("2026-11-20 10:00", is_root=True, path="/b/set"),
            _point("2026-11-25 18:30", kind="diff"),
            _point("2026-11-28 21:00", kind="diff"),
        ]
        m = self.model(_entry(pts, "/b/set"), "existing_diff")
        self.assertEqual(self._shape(m), [
            ("point", "11-20 10:00", "Full (initial)", True),
            ("point", "11-25 18:30", "Differential", False),
            ("point", "11-28 21:00", "Differential", False),
            ("this", "This backup", "Differential", False),
        ])
        self.assertIs(m["base"], pts[0])
        self.assertFalse(m["blocked"])
        self.assertEqual(
            m["explanation"],
            "This backup saves only the changes since the Full backup of 2026-11-20 10:00.",
        )

    def test_full_into_existing_folder_has_no_base(self):
        pts = [_point("2026-11-20 10:00", is_root=True, path="/b/set"),
               _point("2026-11-25 18:30", kind="diff")]
        m = self.model(_entry(pts, "/b/set"), "existing_full")
        self.assertFalse(any(b["is_base"] for b in m["blocks"]))
        self.assertEqual(m["blocks"][-1]["type_text"], "Full")
        self.assertEqual(
            m["explanation"],
            "This backup is a new Full point; later differential backups will be based on it.",
        )

    def test_year_is_shown_only_when_the_timeline_spans_years(self):
        pts = [_point("2025-12-30 10:00", is_root=True, path="/b/set"),
               _point("2026-01-05 18:30", kind="diff")]
        m = self.model(_entry(pts, "/b/set"), "existing_diff")
        self.assertEqual([b["time_text"] for b in m["blocks"][:2]],
                         ["2025-12-30 10:00", "2026-01-05 18:30"])
        # Same year as this backup: no year.
        pts = [_point("2026-01-05 18:30", is_root=True, path="/b/set")]
        m = self.model(_entry(pts, "/b/set"), "existing_diff")
        self.assertEqual(m["blocks"][0]["time_text"], "01-05 18:30")
        # A point of last year with this backup now: years everywhere.
        pts = [_point("2025-11-05 18:30", is_root=True, path="/b/set")]
        m = self.model(_entry(pts, "/b/set"), "existing_diff")
        self.assertEqual(m["blocks"][0]["time_text"], "2025-11-05 18:30")

    def test_incomplete_points_are_flagged(self):
        pts = [
            _point("2026-11-20 10:00", is_root=True, path="/b/set"),
            _point("2026-11-27 08:00", complete=False),
            _point("2026-11-28 08:00", kind="diff", complete=False),
        ]
        m = self.model(_entry(pts, "/b/set"), "existing_diff")
        self.assertEqual([(b["type_text"], b["complete"]) for b in m["blocks"][:3]], [
            ("Full (initial)", True),
            ("Full (incomplete)", False),
            ("Differential (incomplete)", False),
        ])
        self.assertTrue(m["blocks"][0]["is_base"])

    def test_many_points_collapse_and_keep_the_base(self):
        # root, diff, FULL(base), diff, diff, diff (oldest first)
        base = "/b/set/snapshots/2026-09-01-0900-full"
        pts = [
            _point("2026-08-02 09:00", is_root=True, path="/b/set"),
            _point("2026-08-15 12:00", kind="diff"),
            _point("2026-09-01 09:00", path=base),
            _point("2026-09-10 12:00", kind="diff"),
            _point("2026-09-20 12:00", kind="diff"),
            _point("2026-10-01 12:00", kind="diff"),
        ]
        m = self.model(_entry(pts, base), "existing_diff", max_points=4)
        self.assertEqual(self._shape(m), [
            ("older", "+2 older", "", False),
            ("point", "09-01 09:00", "Full", True),
            ("point", "09-10 12:00", "Differential", False),
            ("point", "09-20 12:00", "Differential", False),
            ("point", "10-01 12:00", "Differential", False),
            ("this", "This backup", "Differential", False),
        ])
        self.assertEqual(m["blocks"][0]["count"], 2)
        # Base older than the 3 newest points: it stays, a gap block sits after it.
        pts.append(_point("2026-10-10 12:00", kind="diff"))
        m = self.model(_entry(pts, base), "existing_diff", max_points=4)
        self.assertEqual([(b["kind"], b.get("count")) for b in m["blocks"]], [
            ("older", 2), ("point", None), ("gap", 1), ("point", None), ("point", None),
            ("point", None), ("this", None),
        ])
        self.assertEqual(m["blocks"][2]["time_text"], "+1 more")
        self.assertTrue(m["blocks"][1]["is_base"])
        self.assertEqual(sum(1 for b in m["blocks"] if b["kind"] == "point"), 4)
        # Full: no base, just the newest 4.
        m = self.model(_entry(pts, base), "existing_full", max_points=4)
        self.assertEqual([b["kind"] for b in m["blocks"]],
                         ["older", "point", "point", "point", "point", "this"])
        self.assertEqual(m["blocks"][0]["count"], 3)
        self.assertEqual(m["blocks"][1]["time_text"], "09-10 12:00")

    def test_blocked_differential_has_no_base_and_says_so(self):
        pts = [_point("2026-11-20 10:00", is_root=True, path="/b/set")]
        for extra, words in (
            ({"drifted": True, "base_drive_name": "sdb"}, "another device name (sdb, now sda)"),
            ({"has_complete_full": False, "latest_full_dir": None,
              "not_ready_reason": "No complete Full point in this folder (x)"}, "No complete Full point"),
            ({"not_indexable_reason": "lz4 compression cannot be indexed"}, "lz4 compression"),
        ):
            entry = _entry(pts, "/b/set", **extra)
            m = self.model(entry, "existing_diff")
            self.assertTrue(m["blocked"], extra)
            self.assertFalse(any(b["is_base"] for b in m["blocks"]), extra)
            self.assertEqual(m["blocks"][-1]["type_text"], "Differential (not possible)")
            text = self.ns["backup_set_blocked_text"](entry, "/dev/sda")
            self.assertIn("Only the changes cannot be saved into this folder", text)
            self.assertIn(words, text)
        self.assertEqual(self.ns["backup_set_blocked_text"](_entry(pts, "/b/set"), "/dev/sda"), "")


class IndexStateTest(unittest.TestCase):
    def setUp(self):
        _cls, self.ns = tdi.load_handler_class({})
        self.state = self.ns["backup_set_index_state"]
        self.notice = self.ns["backup_set_index_notice"]
        self.base = {"has_complete_full": True, "not_indexable_reason": "",
                     "missing_bhash_bytes": 3 * 1024 ** 3}

    def test_classification(self):
        cases = [
            (dict(self.base, bhash_parts=["a", "b"], missing_images=[]), ("complete", 2, 2)),
            (dict(self.base, bhash_parts=[], missing_images=[1, 2]), ("none", 0, 2)),
            (dict(self.base, bhash_parts=["a"], missing_images=[1]), ("partial", 1, 2)),
            (dict(self.base, bhash_parts=[], missing_images=[], not_indexable_reason="dd"),
             ("not_indexable", 0, 0)),
            (dict(self.base, has_complete_full=False, bhash_parts=["a"], missing_images=[]),
             ("no_full", 1, 1)),
            (dict(self.base, drifted=True, bhash_parts=["a"], missing_images=[]),
             ("drifted", 1, 1)),
            # No index and nothing to index (normally not_indexable is set): never "complete".
            (dict(self.base, bhash_parts=[], missing_images=[]), ("none", 0, 0)),
        ]
        for entry, (state, done, total) in cases:
            got = self.state(entry)
            self.assertEqual((got["state"], got["done"], got["total"]), (state, done, total), entry)

    def test_notice_texts(self):
        fmt = lambda n: "%dGB" % (n // 1024 ** 3)  # noqa: E731
        text, blocking = self.notice(dict(self.base, bhash_parts=[], missing_images=[1, 2]), fmt)
        self.assertTrue(blocking)
        self.assertEqual(text, "To save only changes, the index of the base must be built first "
                               "(3GB to read). Or choose Full / New backup folder.")
        text, blocking = self.notice(dict(self.base, bhash_parts=["a"], missing_images=[1]), fmt)
        self.assertFalse(blocking)
        self.assertEqual(text, "Index incomplete: 1 of 2 partitions are indexed. Partitions without "
                               "an index are saved as a full copy this time (3GB); click Continue "
                               "Building Index… to finish it.")
        self.assertEqual(self.notice(dict(self.base, bhash_parts=["a"], missing_images=[]), fmt),
                         ("", False))


class PartitionOutcomeTest(unittest.TestCase):
    def setUp(self):
        _cls, self.ns = tdi.load_handler_class({})

    def test_outcome_wording(self):
        text = self.ns["partition_outcome_text"]
        self.assertEqual(text("changes"), "only the changes are saved")
        self.assertEqual(text("full_not_in_base"), "full copy: not in the base backup")
        self.assertEqual(text("full_no_index"), "full copy: the base has no index for it yet")
        self.assertEqual(text("full_not_indexable"), "full copy: this backup format cannot be indexed")
        self.assertEqual(text("full_new_folder"), "full copy (new folder)")
        self.assertEqual(text("full_new_point"), "full copy (new Full point)")
        for key in ("full_fs_changed", "full_drive_renamed", "full_no_base", "anything"):
            self.assertTrue(text(key).startswith("full copy"), key)

    def test_one_line_when_uniform_else_one_line_per_partition(self):
        lines = self.ns["partition_plan_lines"]
        rows = [{"short_part": "sda1", "details": "ntfs", "outcome": "changes"},
                {"short_part": "sda2", "details": "", "outcome": "changes"}]
        self.assertEqual(lines(rows), ["All 2 partitions: only the changes are saved."])
        rows[1]["outcome"] = "full_not_in_base"
        self.assertEqual(lines(rows), ["sda1 (ntfs): only the changes are saved",
                                       "sda2: full copy: not in the base backup"])
        self.assertEqual(lines(rows[:1]), ["sda1 (ntfs): only the changes are saved"])
        self.assertEqual(lines([]), ["No partition of this drive is selected."])

    def test_partition_plan_for_every_action(self):
        plan = self.ns["backup_set_partition_plan"]
        parts = collections.OrderedDict([
            ("/dev/sda1", {"filesystem": "ntfs", "label": "Windows", "size": 2 * 1024 ** 3}),
            ("/dev/sda2", {"filesystem": "ext4"}),
        ])
        new = plan("/dev/sda", "new_full", None, parts, parent_dir="/mnt/backup")
        self.assertEqual([r["outcome"] for r in new["rows"]], ["full_new_folder"] * 2)
        self.assertEqual(new["lines"], ["All 2 partitions: full copy (new folder)."])
        self.assertEqual(new["saved_to"], "Saved to: a new folder in /mnt/backup "
                                          "(the name is chosen on the next step)")
        entry = {"set_name": "PC1", "preview_candidate": None}
        full = plan("/dev/sda", "existing_full", entry, parts)
        self.assertEqual([r["outcome"] for r in full["rows"]], ["full_new_point"] * 2)
        self.assertEqual(full["saved_to"],
                         "Saved to: PC1/snapshots/ (the name is chosen on the next step)")
        self.assertTrue(full["rows"][0]["details"].startswith("Windows, ntfs, 2"))

    def test_partition_plan_differential_uses_the_base_status(self):
        import tempfile

        plan = self.ns["backup_set_partition_plan"]
        with tempfile.TemporaryDirectory() as base:
            for p in ("sda1", "sda2", "sda4"):
                open(os.path.join(base, p + ".ntfs-ptcl-img.zst.aa"), "wb").close()
            open(os.path.join(base, bh.bhash_index_filename("sda1")), "wb").close()
            parts = collections.OrderedDict(
                ("/dev/" + p, {"filesystem": "ntfs"}) for p in ("sda1", "sda2", "sda3"))
            entry = {"set_name": "PC1", "preview_candidate": {"base_dirs_by_drive": {"/dev/sda": base}}}
            res = plan("/dev/sda", "existing_diff", entry, parts)
        self.assertEqual([(r["short_part"], r["outcome"]) for r in res["rows"]], [
            ("sda1", "changes"), ("sda2", "full_no_index"), ("sda3", "full_not_in_base"),
        ])
        self.assertEqual(res["lines"], [
            "sda1 (ntfs): only the changes are saved",
            "sda2 (ntfs): full copy: the base has no index for it yet",
            "sda3 (ntfs): full copy: not in the base backup",
            "In the base backup but not selected (not saved this time): sda4",
        ])


class CancelSummaryTest(unittest.TestCase):
    def setUp(self):
        _cls, self.ns = tdi.load_handler_class({})

    def test_lists_kept_and_unfinished_partitions(self):
        img = lambda p: types.SimpleNamespace(short_part=p)  # noqa: E731
        work = [("/dev/sda", "/b", img("sda1")), ("/dev/sda", "/b", img("sda2")),
                ("/dev/sdb", "/c", img("sdb1")), ("/dev/sdb", "/c", img("sdb2"))]
        info = self.ns["bhash_build_cancel_summary"](work, ["sda1"], ["sdb2"], ["sdb1: boom"])
        self.assertEqual(info["title"], "Index building was cancelled")
        self.assertEqual(info["done"], ["sda1"])
        self.assertEqual(info["left"], ["sda2"])
        self.assertIn("Finished (index kept): sda1\nNot finished: sda2", info["text"])
        self.assertIn("Continue Building Index…", info["text"])
        self.assertIn("saved as a full copy", info["text"])
        info = self.ns["bhash_build_cancel_summary"](work[:1], [], [], [])
        self.assertIn("Finished (index kept): none\nNot finished: sda1", info["text"])
        # After the re-scan nothing is indexed: no "Continue", no empty kept list.
        info = self.ns["bhash_build_cancel_summary"](work, [], [], [], index_state="none")
        self.assertEqual(info["text"], tdi.NO_INDEX_KEPT_TEXT)
        self.assertEqual(info["left"], ["sda1", "sda2", "sdb1", "sdb2"])
        info = self.ns["bhash_build_cancel_summary"](work, ["sda1"], [], [], index_state="partial")
        self.assertIn("Continue Building Index…", info["text"])


class JoinSentencesTest(unittest.TestCase):
    def test_english_keeps_one_space_and_skips_empty_parts(self):
        join = utility.join_sentences
        self.assertEqual(join("First.", "Second."), "First. Second.")
        self.assertEqual(join("A.", "", None, "B.", "(1/3 changed)"), "A. B. (1/3 changed)")
        self.assertEqual(join("", "Only."), "Only.")
        self.assertEqual(join(), "")
        self.assertEqual(join("Braces {x} stay.", "{y}"), "Braces {x} stay. {y}")

    def test_a_translation_without_spaces_glues_the_sentences(self):
        fake_zh = {"{first} {second}": "{first}{second}"}
        with mock.patch.object(utility, "_", lambda s: fake_zh.get(s, s)):
            self.assertEqual(utility.join_sentences("已停止操作。", "此備份未完成。"),
                             "已停止操作。此備份未完成。")
            self.assertEqual(utility.join_sentences("分割區 sda1 差異備份成功", "（1/3 個區塊有變更）"),
                             "分割區 sda1 差異備份成功（1/3 個區塊有變更）")

    def test_handler_and_backup_manager_use_it_for_sentence_joins(self):
        # Footer sentences and the build summary go through join_sentences (template
        # "{first} {second}"), so a translation can drop the space.
        _cls, ns = tdi.load_handler_class(
            {"GObject": types.SimpleNamespace(markup_escape_text=lambda s: s)})
        calls = []
        ns["join_sentences"] = lambda *parts: calls.append(parts) or "|".join(p for p in parts if p)
        h = ns["Handler"].__new__(ns["Handler"])
        h.bset_scan = {"other_backups_count": 2, "legacy_flat_diff_count": 1}
        h.bset_cards, h.bset_entries_by_drive, h.bset_choices = {}, {}, {}
        h.bset_batch_box = h.bset_batch_label = h.bset_batch_button = None
        h.bset_dest_problem_label = h.bset_status_label = None
        h.bset_footer_label = tdi._FakeWidget()
        h._update_backup_set_widgets()
        self.assertEqual(h.bset_footer_label.text.count("|"), 2)
        self.assertNotIn(". Backup folders", h.bset_footer_label.text)


class DiffFullReasonTextTest(unittest.TestCase):
    def test_every_manifest_code_has_a_plain_sentence(self):
        codes = [v for k, v in vars(backup_manager).items() if k.startswith("RZDIFF_REASON_")]
        self.assertGreaterEqual(len(codes), 10)
        unknown = backup_manager.diff_full_reason_text("no_such_code", "sda9", "tech detail")
        self.assertIn("(tech detail)", unknown)
        for code in codes:
            text = backup_manager.diff_full_reason_text(code, "/dev/sdb2", "detail-xyz")
            self.assertTrue(text.startswith("/dev/sdb2: "), (code, text))
            if "_" in code:  # snake_case codes ("cloning" is also a plain word)
                self.assertNotIn(code, text)
            self.assertNotIn("detail-xyz", text)  # a specific sentence, not the fallback
            self.assertNotIn(".rzbhash", text)
        self.assertEqual(
            backup_manager.diff_full_reason_text("missing_base_bhash", "sdb2"),
            "sdb2: the base has no index for this partition, so it was saved as a full copy.",
        )


class BatchRowTest(unittest.TestCase):
    def setUp(self):
        _cls, self.ns = tdi.load_handler_class({})
        self.row = self.ns["backup_set_batch_row"]

    def test_not_built_incomplete_and_both(self):
        self.assertEqual(self.row([]), {"visible": False, "lines": [],
                                        "button": "Build All Missing Indexes…"})
        self.assertEqual(self.row([("/dev/sda", "none")]),
                         {"visible": True, "lines": ["Index not built: /dev/sda"],
                          "button": "Build All Missing Indexes…"})
        self.assertEqual(self.row([("/dev/sda", "partial"), ("/dev/sdb", "partial")]),
                         {"visible": True, "lines": ["Index incomplete: /dev/sda, /dev/sdb"],
                          "button": "Finish All Indexes…"})
        self.assertEqual(self.row([("/dev/sda", "partial"), ("/dev/sdb", "none")]),
                         {"visible": True,
                          "lines": ["Index not built: /dev/sdb", "Index incomplete: /dev/sda"],
                          "button": "Build All Missing Indexes…"})


class PartialIndexWorkflowTest(unittest.TestCase):
    """Fake-GTK Step 4: an index build cancelled half-way leaves a partly indexed base."""

    PART = tdi.Step4HandlerWorkflowTest.PART
    setUp = tdi.Step4HandlerWorkflowTest.setUp
    tearDown = tdi.Step4HandlerWorkflowTest.tearDown
    _builder = tdi.Step4HandlerWorkflowTest._builder
    _handler = tdi.Step4HandlerWorkflowTest._handler
    _drain_idle = tdi.Step4HandlerWorkflowTest._drain_idle
    _active = staticmethod(tdi.Step4HandlerWorkflowTest._active)

    def _add_second_partition(self):
        # sda2: an indexable (zstd) image of the base without an index yet.
        with open(os.path.join(self.base, "sda2.ntfs-ptcl-img.zst.aa"), "wb") as fh:
            fh.write(b"y" * 2048)

    def _parts(self):
        return collections.OrderedDict([("/dev/sda", collections.OrderedDict(
            [("/dev/sda1", {"filesystem": "ntfs"}), ("/dev/sda2", {"filesystem": "ntfs"})]))])

    def test_cancel_during_the_first_partition_keeps_nothing(self):
        self._add_second_partition()
        h, objects = self._handler(parts_by_drive=self._parts())
        h._on_image_folder_scan_complete()
        card = h.bset_cards["/dev/sda"]
        calls = []

        def cancel_mid_partition(*args, **kwargs):
            calls.append(args[0][0])
            kwargs["cancel_event"].set()  # the user pressed Cancel during sda1
            raise bh.BhashBuildCancelledError("cancelled")

        with mock.patch.object(bh, "build_bhash_from_splits", side_effect=cancel_mid_partition):
            card["build_buttons"][self.base].emit("clicked")
            state = h._diff_bhash_build_state
            tdi._DeferredThread.instances[0].run()
            self._drain_idle()
        self.assertEqual(len(calls), 1)
        self.assertTrue(state["cancelled"])
        self.assertEqual(state["built"], [])
        for part in ("sda1", "sda2"):
            self.assertFalse(os.path.exists(os.path.join(self.base, bh.bhash_index_filename(part))))
        note = h._bhash_cancel_dialog
        self.assertEqual(note.kwargs["text"], "Index building was cancelled")
        self.assertEqual(note.secondary, tdi.NO_INDEX_KEPT_TEXT)
        self.assertNotIn("Finished (index kept)", note.secondary)
        # The card and Next agree with the note.
        card = h.bset_cards["/dev/sda"]
        self.assertEqual(self._active(card), [("existing_diff", self.base)])
        self.assertIn("Index: not built", card["tag_texts"][self.base])
        self.assertEqual(card["build_buttons"][self.base].text, "Build Index…")
        # Batch row: "not built" wording, the usual button, the result on the same row.
        self.assertTrue(h.bset_batch_box.visible)
        self.assertTrue(h.bset_batch_label.text.startswith("<b>Index not built: /dev/sda</b>\n<small>"))
        self.assertIn("Index building was cancelled; not finished: sda1, sda2.", h.bset_batch_label.text)
        self.assertEqual(h.bset_batch_button.text, "Build All Missing Indexes…")
        self.assertFalse(h.bset_status_label.visible)  # merged into the batch row
        h.next_tab(None)
        self.assertEqual(h.current_page, self.ns["Page"].BACKUP_DESTINATION_FOLDER)
        self.assertIn("Build Index…", self.errors[-1])

    def test_cancel_after_the_first_partition_then_continue(self):
        self._add_second_partition()
        h, objects = self._handler(parts_by_drive=self._parts())
        h._on_image_folder_scan_complete()
        card = h.bset_cards["/dev/sda"]
        self.assertIn("Index: not built", card["tag_texts"][self.base])
        real_build = bh.build_bhash_from_splits
        calls = []

        def build_then_cancel(*args, **kwargs):
            calls.append(args[0][0])
            result = real_build(*args, **kwargs)
            kwargs["cancel_event"].set()  # the user pressed Cancel during sda1
            return result

        with mock.patch.object(bh, "build_bhash_from_splits", side_effect=build_then_cancel):
            card["build_buttons"][self.base].emit("clicked")
            state = h._diff_bhash_build_state
            tdi._DeferredThread.instances[0].run()
            self._drain_idle()
        self.assertEqual(len(calls), 1)
        self.assertTrue(state["cancelled"])
        self.assertEqual(state["built"], [self.PART])
        # Finished partition kept, the other one left; the note says so.
        self.assertTrue(os.path.isfile(os.path.join(self.base, bh.bhash_index_filename("sda1"))))
        self.assertFalse(os.path.exists(os.path.join(self.base, bh.bhash_index_filename("sda2"))))
        note = h._bhash_cancel_dialog
        self.assertIn("Finished (index kept): sda1\nNot finished: sda2", note.secondary)
        self.assertIn("Continue Building Index…", note.secondary)
        self.assertIn("not finished: sda2", h.bset_status_label.text)
        # Batch row: "incomplete" wording and "Finish All Indexes…"; the build
        # result sits on the same row (the status line is hidden).
        # The build result is on its own line under the bold index line.
        self.assertTrue(h.bset_batch_label.text.startswith("<b>Index incomplete: /dev/sda</b>\n<small>"))
        self.assertIn("Index built for: sda1. Index building was cancelled; not finished: sda2.",
                      h.bset_batch_label.text)
        self.assertEqual(h.bset_batch_button.text, "Finish All Indexes…")
        self.assertFalse(h.bset_status_label.visible)
        # The card now shows the partial state in plain words.
        card = h.bset_cards["/dev/sda"]
        self.assertEqual(self._active(card), [("existing_diff", self.base)])  # choice kept
        self.assertIn("Index: incomplete (1/2)", card["tag_texts"][self.base])
        button = card["build_buttons"][self.base]
        self.assertTrue(button.visible)
        self.assertEqual(button.text, "Continue Building Index…")
        plan = card["plan_label"].text
        self.assertIn("Index incomplete: 1 of 2 partitions are indexed.", plan)
        # The partial-index notice is the first line below the timeline.
        self.assertTrue(plan.split("\n")[0].startswith("Index incomplete: 1 of 2"), plan)
        self.assertIn("This backup saves only the changes since", plan.split("\n")[1])
        self.assertIn("click Continue Building Index… to finish it", plan)
        self.assertIn("sda1 (ntfs): only the changes are saved", plan)
        self.assertIn("sda2 (ntfs): full copy: the base has no index for it yet", plan)
        for text in [button.text] + card["tag_texts"][self.base]:
            self.assertNotIn(".rzbhash", text)
        # Behaviour unchanged: Next is allowed, sda2 is saved as a full copy.
        h.next_tab(None)
        self.assertEqual(self.errors, [])
        self.assertEqual(h.current_page, self.ns["Page"].BACKUP_IMAGE_NAME_SELECTION)
        preview = h.get_differential_partition_preview()
        modes = {p["short_part"]: p["outcome"] for d in preview["drives"] for p in d["partitions"]}
        self.assertEqual(modes, {"sda1": "changes", "sda2": "full_no_index"})


if __name__ == "__main__":
    unittest.main()
