# ----------------------------------------------------------------------
#   Copyright (C) 2019-2025 Rescuezilla.com <rescuezilla@gmail.com>
#   Modified 2026-12-25 (Community Fork, SeekZilla v2.4.6): separate log for
#   each drive while several drives are backed up at the same time.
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
import contextlib
import os
import sys
import threading


class Logger:
    # Logger to help debugging.
    #
    # Class based on answer: https://stackoverflow.com/a/24583265/4745097
    def __init__(self, output_filepath, capture_stdout=True):
        """capture_stdout=False: everything printed keeps going to sys.stdout.

        Several loggers can only be open at the same time in that mode
        (SeekZilla v2.4.6, see ThreadOutputRouter).
        """
        # Threading note: This class is expected to be called on both GTK event thread
        # and other threads. Whilst I believe stdout and file write operations have threading
        # guarantees internally, a threading.lock is used just in case this is not true.
        #
        # TODO: Evaluate whether this threading.Lock() is required.
        self.logger_lock = threading.Lock()
        self.captures_stdout = bool(capture_stdout)
        self.stdout = sys.stdout
        # backslashreplace: a file or folder name that isn't valid UTF-8 reaches Python holding surrogate escapes,
        # which a strict encoder refuses. A log message must never fail an operation.
        self.file = open(
            output_filepath, "a", 10, encoding="utf-8", errors="backslashreplace"
        )
        if self.captures_stdout:
            sys.stdout = self

    def __del__(self):
        self.close()

    def __exit__(self, *args):
        self.close()

    def write(self, message):
        with self.logger_lock:
            if self.stdout is not None:
                try:
                    self.stdout.write(message)
                except UnicodeEncodeError:
                    self.stdout.write(Logger._encodable(message))
            try:
                self.file.write(message)
                # SeekZilla v2.3.2: hand every message to the kernel at once.
                # The text layer otherwise keeps up to 8 KiB in this process,
                # so a stalled backup followed by a reboot loses exactly the
                # lines that show where it stopped. (No fsync: that could
                # block on a slow USB drive.)
                self.file.flush()
            except Exception:
                # Not print(): sys.stdout is this object, and its lock is already held.
                if self.stdout is not None:
                    self.stdout.write(
                        "Could not write log message to file: "
                        + Logger._encodable(message)
                    )

    @staticmethod
    def _encodable(message):
        return message.encode("ascii", errors="backslashreplace").decode("ascii")

    def close(self):
        with self.logger_lock:
            if self.stdout is not None:
                if self.captures_stdout:
                    sys.stdout = self.stdout
                self.stdout = None

            if self.file is not None:
                self.file.close()
                self.file = None

    def flush(self):
        with self.logger_lock:
            self.stdout.flush()
            self.file.flush()
            os.fsync(self.file.fileno())


class ThreadOutputRouter:
    """Sends what a thread prints to the log file of that thread (SeekZilla v2.4.6).

    A Logger normally replaces sys.stdout, so only one can be open: with two
    drives backed up at the same time, both logs would hold a mix of both
    drives. While this router is installed, each worker thread registers its own
    Logger; everything else is printed as usual.
    """

    def __init__(self):
        self.stdout = sys.stdout
        self._loggers = {}
        self._local = threading.local()

    def install(self):
        self.stdout = sys.stdout
        sys.stdout = self
        return self

    def uninstall(self):
        if sys.stdout is self:
            sys.stdout = self.stdout

    def open_logger(self, output_filepath):
        """Open a Logger for the calling thread."""
        logger = Logger(output_filepath, capture_stdout=False)
        # Not the router itself: write() would come back here without end.
        logger.stdout = self.stdout
        self._loggers[threading.get_ident()] = logger
        return logger

    @contextlib.contextmanager
    def not_logged(self):
        """What this thread prints inside `with` does not go into its log file."""
        previous = getattr(self._local, "not_logged", False)
        self._local.not_logged = True
        try:
            yield
        finally:
            self._local.not_logged = previous

    def release_logger(self):
        self._loggers.pop(threading.get_ident(), None)

    def write(self, message):
        logger = self._loggers.get(threading.get_ident())
        if (
            logger is not None
            and logger.file is not None
            and not getattr(self._local, "not_logged", False)
        ):
            logger.write(message)
        else:
            self.stdout.write(message)

    def flush(self):
        try:
            self.stdout.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self.stdout, name)
