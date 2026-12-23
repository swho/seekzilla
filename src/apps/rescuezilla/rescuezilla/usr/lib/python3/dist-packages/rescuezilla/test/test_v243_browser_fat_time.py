# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-12-23 (Community Fork): SeekZilla v2.4.3 test: the Browser
#   shows FAT file times as they are stored, whatever time zone
#   local_clock.py chose for the application (GPL-3.0-or-later).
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
import ast
import os
import time
import unittest
from datetime import datetime
from typing import Optional

FAT_FS = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "rescuezilla_browser", "fs", "fat_fs.py"
)


def load_decoder():
    """Only the one function: the Browser's other imports are not in the builder image."""
    with open(FAT_FS, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_decode_dos_datetime")
    namespace = {"datetime": datetime, "Optional": Optional}
    exec(compile(ast.Module([node], []), FAT_FS, "exec"), namespace)
    return namespace["_decode_dos_datetime"]


class FatFileTimeTest(unittest.TestCase):
    def setUp(self):
        self._tz = os.environ.get("TZ")

    def tearDown(self):
        os.environ.pop("TZ", None)
        if self._tz is not None:
            os.environ["TZ"] = self._tz
        time.tzset()

    def test_fat_time_is_shown_as_stored(self):
        decode = load_decoder()
        date = ((2026 - 1980) << 9) | (11 << 5) | 28
        for zone in ("UTC0", "CST-8", "EST5EDT,M3.2.0,M11.1.0"):  # POSIX rules: no tzdata needed
            os.environ["TZ"] = zone
            time.tzset()
            shown = datetime.fromtimestamp(decode(date, (10 << 11) | (30 << 5)))
            self.assertEqual(shown, datetime(2026, 11, 28, 10, 30), zone)


if __name__ == "__main__":
    unittest.main()
