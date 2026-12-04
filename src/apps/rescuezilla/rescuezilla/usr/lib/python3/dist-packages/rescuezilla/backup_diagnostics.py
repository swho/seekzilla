# ----------------------------------------------------------------------
#   Copyright (C) 2026 Rescuezilla Seekable-Index Community Fork Contributors
#   Added 2026-12-04 (Community Fork, SeekZilla v2.3.2): evidence capture
#   for failed partitions and stalled backups (exit-status names, compact
#   partclone stderr, dmesg/memory/PSI/process snapshots, progress
#   watchdog). GPL-3.0-or-later.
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
"""Evidence capture for backup failures and stalls (no GTK import).

Everything here is best effort and bounded: every external command has a
timeout, nothing calls sync(), and failures to read a /proc file are reported
inline instead of raised. The text goes into the image folder's
`clonezilla-img` log so a failed or stalled backup can be diagnosed after the
Live system was rebooted.
"""
import collections
import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from typing import Callable, Iterable, List, Optional

# Shell-style exit codes of processes that died from a signal (`128 + n`),
# e.g. seekable_compressor maps BrokenPipe -> 141 and SIGTERM -> 143.
_SHELL_SIGNAL_OFFSET = 128


def exit_signal_number(returncode) -> int:
    """Signal number that ended a process, or 0.

    Popen reports death-by-signal as `-N`; programs that catch a signal and
    exit with the shell convention report `128 + N` (only the common
    SIGINT/SIGKILL/SIGPIPE/SIGTERM values are interpreted that way).
    """
    if returncode is None:
        return 0
    rc = int(returncode)
    if rc < 0:
        return -rc
    if rc - _SHELL_SIGNAL_OFFSET in (
        signal.SIGINT,
        signal.SIGKILL,
        signal.SIGPIPE,
        signal.SIGTERM,
    ):
        return rc - _SHELL_SIGNAL_OFFSET
    return 0


def signal_name(signum: int) -> str:
    try:
        return signal.Signals(signum).name
    except ValueError:
        return "signal %d" % signum


def describe_exit_status(returncode) -> str:
    """Technical one-liner, e.g. 'killed by SIGKILL (signal 9)' / 'exit code 1'."""
    if returncode is None:
        return "still running / not waited for"
    rc = int(returncode)
    if rc < 0:
        return "killed by %s (signal %d)" % (signal_name(-rc), -rc)
    sig = exit_signal_number(rc)
    if sig:
        return "exit code %d (= 128 + %s)" % (rc, signal_name(sig))
    return "exit code %d" % rc


# ----------------------------------------------------------------------
# partclone stderr: keep the messages, drop the progress spam
# ----------------------------------------------------------------------

_PROGRESS_LINE_RE = re.compile(r"^\s*(Elapsed:|Current block:|current block:)")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class PartcloneStderrRecorder:
    """Accumulates partclone's stderr without its 2-3 second progress lines.

    v2.3 kept the whole stderr (~1 MB for a 650 GB partition: 5400 progress
    lines) in memory, in the error dialog and in the batch summary. This keeps
    the first `head_lines` lines (header, device size, bitmap stage), every
    other non-blank line (bounded to `max_lines` total), and only the most
    recent run of progress lines (at most `progress_tail`).
    """

    def __init__(self, max_lines: int = 400, progress_tail: int = 2, head_lines: int = 50):
        max_lines = max(1, int(max_lines))
        self._head_limit = min(max(0, int(head_lines)), max_lines // 2)
        tail_limit = max(1, max_lines - self._head_limit)
        self._head: List[str] = []
        self._head_full = self._head_limit == 0
        self._tail: collections.deque = collections.deque(maxlen=tail_limit)
        self._progress_tail = min(max(0, int(progress_tail)), tail_limit)
        self._trailing_progress = 0
        self.dropped_progress_lines = 0
        self.total_lines = 0

    def add(self, line: str) -> None:
        if not line:
            return
        self.total_lines += 1
        # Real partclone emits blank lines, 80-space clearing lines, \r, and
        # ANSI cursor-up (\x1b[A) between progress updates; ignore whitespace-only
        # lines without breaking the trailing-progress run.
        cleaned = _ANSI_CSI_RE.sub("", line).replace("\r", "")
        if not cleaned.strip():
            return
        buf = self._tail if self._head_full else self._head
        if _PROGRESS_LINE_RE.match(cleaned):
            if self._trailing_progress >= self._progress_tail:
                if self._progress_tail == 0:
                    self.dropped_progress_lines += 1
                    return
                # drop the oldest progress line of the trailing run
                idx = len(buf) - self._trailing_progress
                if 0 <= idx < len(buf):
                    del buf[idx]
                self.dropped_progress_lines += 1
                self._trailing_progress = max(0, self._trailing_progress - 1)
            buf.append(cleaned)
            self._trailing_progress = min(len(buf), self._trailing_progress + 1)
        else:
            buf.append(cleaned)
            self._trailing_progress = 0
        if not self._head_full and len(self._head) >= self._head_limit:
            self._head_full = True
            self._trailing_progress = 0

    def text(self) -> str:
        body = "".join(self._head) + "".join(self._tail)
        if self.dropped_progress_lines:
            body = (
                "[%d progress lines omitted]\n" % self.dropped_progress_lines
            ) + body
        return body


# ----------------------------------------------------------------------
# System snapshot
# ----------------------------------------------------------------------

_DMESG_INTERESTING_RE = re.compile(
    r"(out of memory|oom-kill|oom_reaper|killed process|invoked oom-killer|"
    r"memory cgroup out of memory|blocked for more than|hung_task|"
    r"i/o error|buffer i/o|reset .*usb|usb .*reset|uas_|usb-storage|"
    r"disconnect|ext4-fs error|ext4-fs warning|btrfs (error|warning)|"
    r"nvme.*(timeout|reset|abort))",
    re.IGNORECASE,
)

_MEMINFO_KEYS = (
    "MemTotal",
    "MemFree",
    "MemAvailable",
    "Buffers",
    "Cached",
    "Dirty",
    "Writeback",
    "Shmem",
    "AnonPages",
    "Slab",
    "SUnreclaim",
    "SwapTotal",
    "SwapFree",
    "CommitLimit",
    "Committed_AS",
)


def _read_text(path: str, limit: int = 65536) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read(limit)
    except OSError as exc:
        return "<unreadable: %s>" % exc


def _run_capture(cmd: List[str], timeout: float = 10.0, run=subprocess.run) -> str:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    try:
        p = run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            env=env,
            encoding="utf-8",
            errors="replace",
        )
        return p.stdout or ""
    except FileNotFoundError:
        return "<%s not found>" % cmd[0]
    except subprocess.TimeoutExpired:
        return "<%s timed out after %ss>" % (" ".join(cmd), timeout)
    except Exception as exc:  # pragma: no cover - defensive
        return "<%s failed: %s>" % (" ".join(cmd), exc)


def dmesg_excerpt(text: str, tail: int = 60, interesting: int = 60) -> str:
    """Last `tail` lines plus up to `interesting` older OOM/hang/IO-error lines."""
    lines = text.splitlines()
    tail_lines = lines[-tail:] if tail else []
    older = lines[: max(0, len(lines) - len(tail_lines))]
    hits = [ln for ln in older if _DMESG_INTERESTING_RE.search(ln)][-interesting:]
    out = []
    if hits:
        out.append("-- earlier kernel messages about OOM / hangs / I/O errors --")
        out.extend(hits)
        out.append("-- last %d kernel messages --" % len(tail_lines))
    out.extend(tail_lines)
    return "\n".join(out)


def _proc_state(pid: int) -> str:
    stat = _read_text("/proc/%d/stat" % pid, 4096)
    if stat.startswith("<unreadable"):
        return "pid %d: gone (%s)" % (pid, stat)
    try:
        comm = stat[stat.index("(") + 1 : stat.rindex(")")]
        state = stat.rsplit(")", 1)[1].split()[0]
    except (ValueError, IndexError):
        comm, state = "?", "?"
    status = _read_text("/proc/%d/status" % pid, 8192)
    rss = re.search(r"^VmRSS:\s*(.*)$", status, re.MULTILINE)
    hwm = re.search(r"^VmHWM:\s*(.*)$", status, re.MULTILINE)
    wchan = _read_text("/proc/%d/wchan" % pid, 256).strip()
    # Reading /proc/<pid>/cmdline acquires the target's mmap_lock, which can
    # block indefinitely when the process is in uninterruptible sleep (D).
    if state == "D":
        cmdline = "<skipped: D state>"
    else:
        cmdline = _read_text("/proc/%d/cmdline" % pid, 1024).replace("\0", " ").strip()
    lines = [
        "pid %d (%s) state=%s wchan=%s VmRSS=%s VmHWM=%s"
        % (
            pid,
            comm,
            state,
            wchan or "-",
            rss.group(1) if rss else "-",
            hwm.group(1) if hwm else "-",
        ),
        "  cmdline: " + cmdline[:400],
    ]
    stack = _read_text("/proc/%d/stack" % pid, 4096).strip()
    if stack and not stack.startswith("<unreadable"):
        lines.append("  kernel stack:")
        lines.extend("    " + s for s in stack.splitlines()[:20])
    return "\n".join(lines)


def _d_state_processes(limit: int = 40) -> List[str]:
    out = []
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        stat = _read_text("/proc/%d/stat" % pid, 4096)
        try:
            state = stat.rsplit(")", 1)[1].split()[0]
        except (IndexError, ValueError):
            continue
        if state == "D":
            out.append(_proc_state(pid))
            if len(out) >= limit:
                break
    return out


def python_thread_stacks(max_frames: int = 12) -> str:
    """Where every thread of THIS process currently is (innermost last)."""
    names = {t.ident: t.name for t in threading.enumerate()}
    me = threading.get_ident()
    out = []
    for ident, frame in sys._current_frames().items():
        if ident == me:
            continue
        out.append("Thread %s (%s):" % (names.get(ident, "?"), ident))
        out.extend(
            "  " + ln.rstrip()
            for ln in "".join(traceback.format_stack(frame)[-max_frames:]).splitlines()
        )
    return "\n".join(out)


def collect_system_diagnostics(
    title: str,
    pids: Iterable[int] = (),
    include_threads: bool = True,
    run=subprocess.run,
) -> str:
    """Return a bounded multi-line snapshot for the log (never raises)."""
    parts = [
        "===== SeekZilla diagnostics: %s (%s) ====="
        % (title, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    ]
    try:
        meminfo = _read_text("/proc/meminfo")
        keep = [
            ln
            for ln in meminfo.splitlines()
            if ln.split(":", 1)[0] in _MEMINFO_KEYS
        ]
        parts.append("-- /proc/meminfo --\n" + "\n".join(keep))
        parts.append("-- free -m --\n" + _run_capture(["free", "-m"], run=run).rstrip())
        psi = []
        for kind in ("memory", "io", "cpu"):
            psi.append(
                "%s: %s"
                % (kind, _read_text("/proc/pressure/%s" % kind, 1024).strip().replace("\n", " | "))
            )
        parts.append("-- PSI (/proc/pressure) --\n" + "\n".join(psi))
        parts.append("-- load --\n" + _read_text("/proc/loadavg", 256).strip())
        procs = [os.getpid()] + [int(p) for p in pids if p]
        parts.append(
            "-- processes --\n" + "\n".join(_proc_state(p) for p in dict.fromkeys(procs))
        )
        d_state = _d_state_processes()
        parts.append(
            "-- processes in uninterruptible sleep (D) --\n"
            + ("\n".join(d_state) if d_state else "(none)")
        )
        dmesg = _run_capture(["dmesg", "--ctime"], timeout=10.0, run=run)
        if dmesg.startswith("dmesg: invalid option") or "unrecognized option" in dmesg:
            dmesg = _run_capture(["dmesg"], timeout=10.0, run=run)
        parts.append("-- dmesg (kernel log) --\n" + dmesg_excerpt(dmesg))
        if include_threads:
            parts.append("-- SeekZilla threads --\n" + python_thread_stacks())
    except Exception:  # pragma: no cover - never let diagnostics break a backup
        parts.append("<diagnostics failed>\n" + traceback.format_exc())
    parts.append("===== end of diagnostics =====")
    return "\n".join(parts) + "\n"


def collect_system_diagnostics_with_timeout(
    title: str,
    pids: Iterable[int] = (),
    include_threads: bool = True,
    run=subprocess.run,
    timeout: float = 15.0,
) -> str:
    """Run `collect_system_diagnostics` in a daemon thread with a hard timeout.

    Ensures a hung /proc read or kernel call can never stall the backup worker
    thread when recording a partition failure.
    """
    result: List[str] = []

    def _worker() -> None:
        result.append(
            collect_system_diagnostics(
                title, pids=pids, include_threads=include_threads, run=run
            )
        )

    t = threading.Thread(target=_worker, name="seekzilla-diag", daemon=True)
    t.start()
    t.join(max(0.0, float(timeout)))
    if result:
        return result[0]
    return (
        "===== SeekZilla diagnostics: %s (%s) =====\n"
        "<diagnostics collection timed out after %.1fs; continuing backup>\n"
        "===== end of diagnostics =====\n"
        % (title, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), float(timeout))
    )


# ----------------------------------------------------------------------
# Progress watchdog
# ----------------------------------------------------------------------

DEFAULT_STALL_SECONDS = 300.0
MAX_STALL_REPORTS = 12


def stall_seconds_from_env(default: float = DEFAULT_STALL_SECONDS) -> float:
    raw = os.environ.get("RESCUEZILLA_STALL_SECONDS", "")
    try:
        value = float(raw)
        return value if value > 0 else default
    except ValueError:
        return default


class ProgressWatchdog:
    """Calls `on_stall(phase, seconds_without_progress)` when nothing moved.

    `touch(phase)` marks progress (any partclone line, any phase change). A
    report is made after `stall_seconds` without progress and then again every
    `stall_seconds` while the stall lasts (at most `max_reports` in total).
    `on_stall` runs on the watchdog thread; exceptions are swallowed.
    """

    def __init__(
        self,
        on_stall: Callable[[str, float], None],
        stall_seconds: float = DEFAULT_STALL_SECONDS,
        check_interval: Optional[float] = None,
        max_reports: int = MAX_STALL_REPORTS,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._on_stall = on_stall
        self.stall_seconds = float(stall_seconds)
        self._interval = (
            float(check_interval)
            if check_interval
            else max(0.05, min(30.0, self.stall_seconds / 10.0))
        )
        self._max_reports = int(max_reports)
        self._clock = clock
        self._lock = threading.Lock()
        self._last = clock()
        self._last_report = None
        self._phase = ""
        self.reports = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def phase(self) -> str:
        with self._lock:
            return self._phase

    def touch(self, phase: Optional[str] = None) -> None:
        with self._lock:
            self._last = self._clock()
            self._last_report = None
            if phase is not None:
                self._phase = phase

    def seconds_since_progress(self) -> float:
        with self._lock:
            return self._clock() - self._last

    def check(self) -> bool:
        """One watchdog tick; returns True if `on_stall` was called."""
        with self._lock:
            now = self._clock()
            idle = now - self._last
            due = idle >= self.stall_seconds and (
                self._last_report is None
                or now - self._last_report >= self.stall_seconds
            )
            if not due or self.reports >= self._max_reports:
                return False
            self._last_report = now
            self.reports += 1
            phase = self._phase
        try:
            self._on_stall(phase, idle)
        except Exception:
            traceback.print_exc()
        return True

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            self.check()

    def start(self) -> "ProgressWatchdog":
        if self._thread is None:
            self.touch()
            self._thread = threading.Thread(
                target=self._run, name="seekzilla-watchdog", daemon=True
            )
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._thread = None
