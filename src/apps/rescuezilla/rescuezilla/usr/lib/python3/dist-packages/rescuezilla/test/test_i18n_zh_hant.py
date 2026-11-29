# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-11-29 (Community Fork, SeekZilla v2.3.1): regression test for
#   the Traditional Chinese (zh_Hant) translation catalog (GPL-3.0-or-later).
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
"""Every user-visible string has a zh_Hant translation with the same placeholders.

Pure Python (no xgettext / Gtk): `_("...")` and `N_("...")` string literals are
found with `ast` in every module of the package (tests excluded), and the
`translatable="yes"` elements are read from rescuezilla.glade. Each extracted
string must have a non-empty msgstr in
usr/share/locale/zh_Hant/LC_MESSAGES/rescuezilla.po whose `{field}` and `%s`
style placeholders match the msgid exactly.
"""

import ast
import collections
import os
import re
import unittest
import warnings
import xml.etree.ElementTree as ET

PACKAGE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# <app>/usr/lib/python3/dist-packages/rescuezilla -> <app>/usr
USR_DIR = os.path.normpath(os.path.join(PACKAGE_DIR, "..", "..", "..", ".."))
GLADE_PATH = os.path.join(USR_DIR, "share", "rescuezilla", "rescuezilla.glade")
ZH_HANT_PO_PATH = os.path.join(
    USR_DIR, "share", "locale", "zh_Hant", "LC_MESSAGES", "rescuezilla.po"
)

TRANSLATION_FUNCTIONS = ("_", "N_")

_PO_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}


def _po_unquote(token):
    token = token.strip()
    if not (token.startswith('"') and token.endswith('"')):
        raise ValueError("Malformed PO string: " + token)
    body = token[1:-1]
    out = []
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "\\":
            out.append(_PO_ESCAPES.get(body[i + 1], body[i + 1]))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def parse_po(path):
    """{(msgctxt, msgid): msgstr} of the active (non-obsolete, non-fuzzy) entries."""
    catalog = {}
    with open(path, "r", encoding="utf-8") as fh:
        blocks = re.split(r"\n[ \t]*\n", fh.read())
    for block in blocks:
        fields = {}
        current = None
        fuzzy = False
        obsolete = False
        for line in block.splitlines():
            if line.startswith("#~"):
                obsolete = True
                continue
            if line.startswith("#"):
                if line.startswith("#,") and "fuzzy" in line:
                    fuzzy = True
                continue
            match = re.match(r'^(msgctxt|msgid_plural|msgid|msgstr(?:\[\d+\])?)\s+(".*")\s*$', line)
            if match:
                current = match.group(1)
                fields[current] = _po_unquote(match.group(2))
            elif line.strip().startswith('"') and current is not None:
                fields[current] += _po_unquote(line)
        if obsolete or fuzzy or "msgid" not in fields or fields["msgid"] == "":
            continue
        msgstr = fields.get("msgstr", fields.get("msgstr[0]", ""))
        catalog[(fields.get("msgctxt"), fields["msgid"])] = msgstr
    return catalog


def extract_python_strings(package_dir=PACKAGE_DIR):
    """[(msgid, "file:line")] of every `_("literal")` / `N_("literal")` call."""
    found = []
    for root, dirs, files in os.walk(package_dir):
        dirs[:] = sorted(d for d in dirs if d not in ("test", "__pycache__"))
        for name in sorted(files):
            if not name.endswith(".py"):
                continue
            path = os.path.join(root, name)
            with open(path, "r", encoding="utf-8") as fh, warnings.catch_warnings():
                # Not this test's concern (e.g. an invalid escape in a shell snippet).
                warnings.simplefilter("ignore", SyntaxWarning)
                tree = ast.parse(fh.read(), filename=path)
            for node in ast.walk(tree):
                if not (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in TRANSLATION_FUNCTIONS
                    and node.args
                ):
                    continue
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value:
                    where = "{f}:{line}".format(
                        f=os.path.relpath(path, package_dir), line=node.lineno
                    )
                    found.append((arg.value, where))
    return found


def find_format_inside_translation(package_dir=PACKAGE_DIR):
    """["file:line"] of `_("...".format(...))`: formatting first means the lookup never matches."""
    found = []
    for root, dirs, files in os.walk(package_dir):
        dirs[:] = sorted(d for d in dirs if d not in ("test", "__pycache__"))
        for name in sorted(files):
            if not name.endswith(".py"):
                continue
            path = os.path.join(root, name)
            with open(path, "r", encoding="utf-8") as fh, warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                tree = ast.parse(fh.read(), filename=path)
            for node in ast.walk(tree):
                if not (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in TRANSLATION_FUNCTIONS
                    and node.args
                ):
                    continue
                arg = node.args[0]
                if (
                    isinstance(arg, ast.Call)
                    and isinstance(arg.func, ast.Attribute)
                    and arg.func.attr == "format"
                    and isinstance(arg.func.value, ast.Constant)
                    and isinstance(arg.func.value.value, str)
                ):
                    found.append(
                        "{f}:{line}".format(f=os.path.relpath(path, package_dir), line=node.lineno)
                    )
    return found


def extract_glade_strings(glade_path=GLADE_PATH):
    """[((msgctxt, msgid), "glade:<tag> <name>")] of every translatable="yes" element."""
    found = []
    for elem in ET.parse(glade_path).iter():
        if elem.get("translatable") != "yes":
            continue
        text = elem.text or ""
        if not text:
            continue
        found.append(
            ((elem.get("context"), text), "glade:<{tag} {name}>".format(tag=elem.tag, name=elem.get("name")))
        )
    return found


_BRACE_FIELD_RE = re.compile(r"\{[^{}]*\}")
_PERCENT_RE = re.compile(r"%(?:\([^)]*\))?[-#0 +]*\d*(?:\.\d+)?[sdifrxX]")


def placeholders(text):
    """Multiset of `{field[:spec]}` and `%s`-style placeholders in `text`."""
    return collections.Counter(_BRACE_FIELD_RE.findall(text) + _PERCENT_RE.findall(text))


class TestZhHantTranslations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catalog = parse_po(ZH_HANT_PO_PATH)
        cls.extracted = collections.OrderedDict()
        for msgid, where in extract_python_strings():
            cls.extracted.setdefault((None, msgid), []).append(where)
        for key, where in extract_glade_strings():
            cls.extracted.setdefault(key, []).append(where)

    def test_extraction_finds_strings(self):
        # Sanity check of the extractors themselves (both sources present).
        sources = {w.split(":", 1)[0] for wheres in self.extracted.values() for w in wheres}
        self.assertIn("glade", sources)
        self.assertIn("backup_set.py", sources)
        self.assertGreater(len(self.extracted), 300)
        self.assertIn((None, "Welcome to SeekZilla"), self.extracted)
        self.assertIn((None, "Initial Full"), self.extracted)

    def test_every_string_has_zh_hant_translation(self):
        missing = [
            "{w}: {m!r}".format(w=wheres[0], m=key[1])
            for key, wheres in self.extracted.items()
            if not self.catalog.get(key)
        ]
        self.assertEqual(
            [], missing,
            "{n} string(s) have no zh_Hant translation in {po}".format(
                n=len(missing), po=ZH_HANT_PO_PATH
            ),
        )

    def test_placeholders_match(self):
        mismatched = []
        for key, msgstr in self.catalog.items():
            if not msgstr:
                continue
            if placeholders(key[1]) != placeholders(msgstr):
                mismatched.append(
                    "{m!r}: {a} != {b}".format(
                        m=key[1][:80],
                        a=sorted(placeholders(key[1]).elements()),
                        b=sorted(placeholders(msgstr).elements()),
                    )
                )
        self.assertEqual([], mismatched)

    def test_no_format_inside_translation_call(self):
        # `_("Drive {n}".format(n=1))` looks up "Drive 1" and is never translated;
        # it must be `_("Drive {n}").format(n=1)`.
        self.assertEqual([], find_format_inside_translation())

    def test_no_half_width_colon_or_comma_next_to_chinese(self):
        # Chinese text uses full-width "：" and "，"; times (10:00), paths and
        # English fragments are not next to a Chinese character, so they pass.
        cjk = "[\u3000-\u303f\u3400-\u9fff\uff00-\uffef]"
        pattern = re.compile("(?<=" + cjk + ")[:,]|[:,](?=" + cjk + ")")
        bad = [
            "{m!r}: {s!r}".format(m=key[1][:60], s=msgstr[:80])
            for key, msgstr in self.catalog.items()
            if msgstr and pattern.search(msgstr)
        ]
        self.assertEqual([], bad)

    def test_placeholder_helper(self):
        self.assertEqual(
            placeholders("{a} / {b:.1f} %s 100"), collections.Counter(["{a}", "{b:.1f}", "%s"])
        )
        self.assertNotEqual(placeholders("{a}"), placeholders("{b}"))


if __name__ == "__main__":
    unittest.main()
