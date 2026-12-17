#!/usr/bin/env python3
# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-12-17 (Community Fork, v2.4.2): local time for backup names
#   on the live USB (GPL-3.0-or-later).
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
"""Use the user's local time for backup folder names on the live USB.

The live system runs in UTC, and at boot it copies the computer's hardware
clock as it is. What the wall clock then shows depends on that hardware clock:

* it holds local time (the Windows default): the live system already shows
  local time, and adding a time zone offset would make it wrong;
* it holds UTC (the Linux default), or the clock was corrected over the
  network: the live system shows UTC, which is hours off for the user.

`apply_local_time()` therefore sets the time zone of this process only when
the system clock is known to be real UTC: after a network time sync, or when
Linux is installed on an internal drive. With both Windows and Linux installed
and no network the hardware clock cannot be told apart for certain; UTC is
assumed, as Linux keeps rewriting it. It never changes the system clock, so
file timestamps are not affected, and the name stays editable in the wizard.

The zone comes from `seekzilla_tz=<Area/City>` on the kernel command line, or
from the country of the chosen language when that country has a single zone.
"""

import os
import re
import subprocess
import time
from typing import Iterable, Optional, Tuple

ZONEINFO_DIR = "/usr/share/zoneinfo"
TIMESYNC_FLAG = "/run/systemd/timesync/synchronized"
CMDLINE_PATH = "/proc/cmdline"
_ZONE_RE = re.compile(r"^[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+){0,2}$")
_LOCALE_RE = re.compile(r"^[a-z]{2,3}_([A-Z]{2})(?:[.@].*)?$")
# Countries with several zone.tab entries but one time used by nearly everyone.
_MAIN_ZONE = {"CN": "Asia/Shanghai", "DE": "Europe/Berlin"}
_LINUX_FILESYSTEMS = {"ext2", "ext3", "ext4", "btrfs", "xfs", "f2fs", "jfs", "reiserfs", "lvm2_member", "crypto_luks", "linux_raid_member"}


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def is_valid_zone(zone: str, zoneinfo_dir: str = ZONEINFO_DIR) -> bool:
    return bool(_ZONE_RE.match(zone or "")) and os.path.isfile(os.path.join(zoneinfo_dir, zone))


def zone_from_cmdline(cmdline: str) -> str:
    zone = ""
    for token in (cmdline or "").split():
        if token.startswith("seekzilla_tz="):
            zone = token.split("=", 1)[1]  # last occurrence wins, like the kernel
    return zone


def zone_from_locale(locale_name: str, zoneinfo_dir: str = ZONEINFO_DIR) -> str:
    """Zone of the locale's country, "" when it is unknown or ambiguous."""
    m = _LOCALE_RE.match(locale_name or "")
    if not m:
        return ""
    country = m.group(1)
    if country in _MAIN_ZONE:
        return _MAIN_ZONE[country]
    zones = []
    for line in _read_text(os.path.join(zoneinfo_dir, "zone.tab")).splitlines():
        fields = line.split("\t")
        if len(fields) >= 3 and fields[0] == country:
            zones.append(fields[2].strip())
    return zones[0] if len(zones) == 1 else ""


def user_locale(environ) -> str:
    for key in ("LC_ALL", "LC_TIME", "LANG"):
        if environ.get(key):
            return environ[key]
    return ""


def has_internal_linux(lsblk_lines: Optional[Iterable[str]] = None) -> bool:
    """True when a non-USB, non-removable disk holds a Linux file system."""
    if lsblk_lines is None:
        try:
            proc = subprocess.run(
                ["lsblk", "--pairs", "--paths", "--inverse", "--output", "NAME,TYPE,TRAN,RM,FSTYPE"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                universal_newlines=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        lsblk_lines = proc.stdout.splitlines()
    # --inverse lists every partition first, directly followed by its disk.
    pending_linux = False
    for line in lsblk_lines:
        row = dict(re.findall(r'([A-Z]+)="([^"]*)"', line))
        kind = row.get("TYPE")
        if kind == "disk":
            external = row.get("TRAN") == "usb" or row.get("RM") == "1"
            own = row.get("FSTYPE", "").lower() in _LINUX_FILESYSTEMS
            if (pending_linux or own) and not external:
                return True
            pending_linux = False
        elif kind == "part":
            pending_linux = row.get("FSTYPE", "").lower() in _LINUX_FILESYSTEMS
        else:
            pending_linux = False
    return False


def choose_zone(
    environ=None,
    cmdline: Optional[str] = None,
    synchronized: Optional[bool] = None,
    internal_linux=None,
    zoneinfo_dir: str = ZONEINFO_DIR,
) -> Tuple[str, str]:
    """(zone, reason); zone is "" when the clock must be left as it is."""
    environ = os.environ if environ is None else environ
    if environ.get("TZ"):
        return "", "TZ is already set"
    cmdline = _read_text(CMDLINE_PATH) if cmdline is None else cmdline
    if "boot=casper" not in cmdline.split():
        return "", "not the live USB"
    zone = zone_from_cmdline(cmdline)
    if zone:
        if is_valid_zone(zone, zoneinfo_dir):
            return zone, "kernel command line"
        return "", "unknown time zone on the kernel command line"
    zone = zone_from_locale(user_locale(environ), zoneinfo_dir)
    if not zone or not is_valid_zone(zone, zoneinfo_dir):
        return "", "no single time zone for the language"
    if os.path.exists(TIMESYNC_FLAG) if synchronized is None else synchronized:
        return zone, "clock set over the network"
    if has_internal_linux() if internal_linux is None else internal_linux:
        return zone, "Linux installed: hardware clock is UTC"
    return "", "hardware clock probably holds local time already"


def apply_local_time() -> str:
    """Set this process's time zone if it is safe to; returns the zone or "".

    Cheap enough to call again (a network time sync may arrive later).
    Never raises.
    """
    try:
        zone, reason = choose_zone()
        if zone:
            os.environ["TZ"] = zone
            time.tzset()
        if reason != "TZ is already set":
            print("Local time: " + (zone or "unchanged") + " (" + reason + ")")
        return zone
    except Exception as exc:  # noqa: BLE001 - a wrong name is better than no backup
        print("Local time: unchanged (" + str(exc) + ")")
        return ""
