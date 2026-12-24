# ----------------------------------------------------------------------
#   Copyright (C) 2012 RedoBackup.org
#   Copyright (C) 2003-2025 Steven Shiau <steven _at_ clonezilla org>
#   Copyright (C) 2019-2025 Rescuezilla.com <rescuezilla@gmail.com>
#   Modified 2026-11-28 (Community Fork): SeekZilla differential (rzdiff)
#   verify via diff_synthesizer.py stream | partclone.chkimg, plus shared
#   rzdiff pipeline helpers used by restore_manager (GPL-3.0-or-later).
# ----------------------------------------------------------------------
#   This program is free software: you can redistribute it and/or modify
#   it under the terms of the GNU General Public License as published by
#   the Free Software Foundation, either version 3 of the License, or
#   (at your option) any later version.
#
#   This program is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty of
#   MERCHANTABILITY or FITNESS FOR A Ps ARTICULAR PURPOSE.  See the
#   GNU General Public License for more details.
#
#   You should have received a copy of the GNU General Public License
#   along with this program.  If not, see <http://www.gnu.org/licenses/>.
# ----------------------------------------------------------------------
import collections
import os
import subprocess
import sys
import tempfile
import threading
import traceback
from datetime import datetime

from ui_manager import UiManager
from parser.metadata_only_image import MetadataOnlyImage
from parser.sfdisk import Sfdisk
from logger import Logger
from parser.partclone import Partclone
from parser.fsarchiver_image import FsArchiverImage
from utility import Utility, _, join_sentences


# ----------------------------------------------------------------------
# SeekZilla differential (rzdiff) restore/verify pipeline helpers
# (shared with restore_manager.py)
# ----------------------------------------------------------------------

def N_(string):
    """Mark `string` for translation (extracted by xgettext -kN_); translated where it is shown."""
    return string


# diff_synthesizer.py exit codes -> human readable cause (English; translated
# by describe_rzdiff_synth_failure(), since this dict is built at import time).
RZDIFF_SYNTH_EXIT_DESCRIPTIONS = {
    1: N_("differential synthesizer error"),
    3: N_("base image mismatch (the Base image is not the one this differential backup was taken against)"),
    4: N_("base image corruption (Base image data does not match its block-hash index: bit rot or tampering)"),
    5: N_("differential backup corruption (differential metadata or delta data is damaged)"),
    141: N_("broken pipe (the consumer process exited early)"),
}


def get_diff_synthesizer_script_path() -> str:
    """Absolute path of diff_synthesizer.py next to this module (cwd-independent)."""
    return os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "diff_synthesizer.py"
    )


def build_rzdiff_synth_cmd_list(diff_dir, base_dir, short_prefix):
    """`diff_synthesizer.py stream` command writing the Partclone v0002 stream to stdout."""
    return [
        sys.executable,
        get_diff_synthesizer_script_path(),
        "stream",
        "--diff-dir",
        str(diff_dir),
        "--base-dir",
        str(base_dir),
        "--partition",
        str(short_prefix),
    ]


def resolve_rzdiff_base_dir(diff_dir):
    """Return (base_dir, None) or (None, actionable error message). Never raises."""
    try:
        import diff_format
    except Exception as exc:
        return None, _("Differential backup support is unavailable: {error}").format(error=str(exc))
    manifest = None
    try:
        manifest = diff_format.load_diff_manifest(diff_dir)
        if manifest is None:
            raise diff_format.DiffFormatError(
                "missing " + diff_format.DIFF_MANIFEST_FILENAME + " in " + str(diff_dir)
            )
        return str(diff_format.resolve_base_dir(diff_dir, manifest)), None
    except (FileNotFoundError, diff_format.DiffFormatError, OSError, ValueError) as exc:
        base_info = (manifest or {}).get("base_image") or {}
        required = (
            base_info.get("suggested_dir_name")
            or base_info.get("relative_path")
            or _("(unknown)")
        )
        message = _(
            "This is a SeekZilla differential backup. It only contains the blocks that "
            "changed since its Base image and cannot be used without it.\n"
            "Required Base image folder: {required}\n"
            "Expected location: next to the differential backup folder {diff_dir}\n"
            "Copy or mount the Base image folder there (unchanged), then try again.\n"
            "Details: {details}"
        ).format(required=required, diff_dir=diff_dir, details=str(exc))
        return None, message


def describe_rzdiff_synth_failure(returncode, stderr_text) -> str:
    """Human readable explanation of a non-zero diff_synthesizer exit."""
    cause = _(RZDIFF_SYNTH_EXIT_DESCRIPTIONS.get(
        returncode, N_("differential synthesizer failed")
    ))
    text = _("diff_synthesizer exit code {rc}: {cause}").format(rc=returncode, cause=cause)
    stderr_text = (stderr_text or "").strip()
    if stderr_text:
        text += "\n" + stderr_text
    return text


def spawn_rzdiff_pipeline(synth_cmd_list, consumer_cmd_list, env, synth_stderr_file):
    """Spawn `diff_synthesizer.py stream | <partclone consumer>`; returns (synth, consumer).

    The synthesizer gets stdin=/dev/null and writes binary to a pipe that is
    handed directly to the consumer; the parent's copy of that pipe is closed
    right after the consumer is spawned so SIGPIPE/EPIPE propagate cleanly when
    the consumer exits early.
    """
    synth_proc = subprocess.Popen(
        synth_cmd_list,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=synth_stderr_file,
        env=env,
    )
    try:
        consumer_proc = subprocess.Popen(
            consumer_cmd_list,
            stdin=synth_proc.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            encoding="utf-8",
            errors="replace",
        )
    except Exception:
        try:
            synth_proc.kill()
            synth_proc.wait(timeout=5.0)
        except Exception:
            pass
        try:
            synth_proc.stdout.close()
        except Exception:
            pass
        raise
    # Close parent's copy so the synthesizer receives SIGPIPE if the consumer exits early.
    synth_proc.stdout.close()
    return synth_proc, consumer_proc


def read_rzdiff_synth_stderr(synth_stderr_file) -> str:
    try:
        synth_stderr_file.seek(0)
        return synth_stderr_file.read(65536).decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def terminate_rzdiff_pipeline(*procs):
    for p in procs:
        if p is None:
            continue
        try:
            if p.poll() is None:
                p.terminate()
        except Exception:
            pass
    for p in procs:
        if p is None:
            continue
        try:
            p.wait(timeout=5.0)
        except Exception:
            try:
                p.kill()
                p.wait(timeout=2.0)
            except Exception:
                pass


# Signals should automatically propagate to processes called with subprocess.run().


# Rescuezilla's verify logic is loosely based on Clonezilla's "sbin/ocs-chkimg", which simply runs partclone.chkimg
# on Partclone images (after streaming decompression), and also does basic checks on the presence of various partition
# table backups.
#
# TODO: Check veracity of the LVM configuration here (rather than a basic scan during the image scan step),
# TODO: implement ocs-chkimg's basic content of the dd images.
class VerifyManager:
    def __init__(self, ui_manager: UiManager):
        self.ui_manager = ui_manager
        self.verify_in_progress_lock = threading.Lock()
        self.verify_in_progress = False
        # proc dictionary
        self.proc = collections.OrderedDict()
        self.requested_stop = False

    def is_verify_in_progress(self):
        with self.verify_in_progress_lock:
            return self.verify_in_progress

    def start_verify(
        self, image_list, completed_callback, on_separate_thread: bool = True
    ):
        self.verify_timestart = datetime.now()
        self.image_list = image_list
        self.completed_callback = completed_callback

        with self.verify_in_progress_lock:
            self.verify_in_progress = True
        if on_separate_thread:
            thread = threading.Thread(target=self.do_verify_wrapper)
            thread.daemon = True
            thread.start()
        else:
            return self.do_verify()

    # Intended to be called via event thread
    # Sending signals to process objects on its own thread. Relying on Python GIL.
    # TODO: Threading practices here need overhaul. Use threading.Lock() instead of GIL
    def cancel_verify(self):
        # Again, relying on GIL.
        self.requested_stop = True
        if len(self.proc) == 0:
            print("Nothing to cancel")
        else:
            print("Will send cancel signal to " + str(len(self.proc)) + " processes.")
            for key in self.proc.keys():
                process = self.proc[key]
                try:
                    print("Sending SIGTERM to " + str(process))
                    # Send SIGTERM
                    process.terminate()
                except Exception:
                    print("Error killing process. (Maybe already dead?)")
        with self.verify_in_progress_lock:
            self.verify_in_progress = False
        self.completed_verify(False, _("Verify cancelled by user."))

    def do_verify_wrapper(self):
        try:
            self.do_verify()
        except Exception:
            tb = traceback.format_exc()
            traceback.print_exc()
            return self.ui_manager.completed_operation(
                callable_fn=self.completed_verify,
                succeeded=False,
                message=_("Error verifying image: ") + tb,
            )

    # TODO: Ideally find ways to consolidate the overlap between this function and aspects of Restore Manager's
    # TODO: do_restore() function
    def do_verify(self):
        self.requested_stop = False

        # Clear proc dictionary
        self.proc.clear()
        self.summary_message_lock = threading.Lock()
        self.summary_message = ""
        self.rzdiff_failed_partitions = []
        env = Utility.get_env_C_locale()

        self.logger = Logger(
            "/tmp/rescuezilla.log." + datetime.now().strftime("%Y%m%dT%H%M%S") + ".txt"
        )
        self.ui_manager.update_progress_bar(fraction=0)

        # Calculate the size across all selected images
        all_images_total_size_estimate = 0
        all_images_num_partitions = 0
        for image in self.image_list:
            if not isinstance(image, FsArchiverImage):
                # Determine the size of all partition across all images. This is used for the weighted progress bar.
                all_images_total_size_estimate += image.size_bytes
                all_images_num_partitions += len(image.image_format_dict_dict.keys())

        cumulative_bytes = 0
        image_number = 0
        total_partition_number = 0
        for image in self.image_list:
            image_number += 1
            image_verify_message = _("Verifying {image_name}").format(
                image_name=image.absolute_path
            )
            self.logger.write(image_verify_message)
            self.ui_manager.display_status(
                msg1=image_verify_message, msg2=image_verify_message
            )

            if self.requested_stop:
                return self.ui_manager.completed_operation(
                    callable_fn=self.completed_verify,
                    succeeded=False,
                    message=_("User requested operation to stop."),
                )

            with self.summary_message_lock:
                self.summary_message += image.absolute_path + "\n"

            if isinstance(image, FsArchiverImage):
                with self.summary_message_lock:
                    self.summary_message += (
                        _("⚠") + " " + "Verifying FsArchiver images not yet supported\n"
                    )
                continue
            if isinstance(image, MetadataOnlyImage):
                with self.summary_message_lock:
                    self.summary_message += (
                        _("⚠") + " " + "Verifying VM images not yet supported\n"
                    )
                continue

            if image.is_needs_decryption:
                with self.summary_message_lock:
                    self.summary_message += (
                        _("⚠")
                        + " "
                        + "Verifying encrypted images not supported. Carefully decrypting on the command-line may be a temporary workaround.\n"
                    )
                continue

            if image.has_partition_table():
                mbr_path = image.get_absolute_mbr_path()
                mbr_size = int(os.stat(mbr_path).st_size)

                # Some image formats (like Clonezilla) have post MBR gap separate from the actual MBR
                post_mbr_size = 0
                if "absolute_path" in image.post_mbr_gap_dict.keys():
                    post_mbr_size += int(
                        os.stat(image.post_mbr_gap_dict["absolute_path"]).st_size
                    )

                if (mbr_size + post_mbr_size) <= 512:
                    if Sfdisk.has_dos_partition_table(image.normalized_sfdisk_dict):
                        self.summary_message += (
                            _("❌")
                            + " "
                            + _(
                                "The backup's bootloader data is shorter than expected. If the backup contained certain bootloaders like GRUB, during a restore operation Rescuezilla will try and re-install the bootloader."
                            )
                            + "\n"
                        )
                else:
                    self.summary_message += (
                        _("✔") + " " + _("MBR backup appears correct.") + "\n"
                    )
            else:
                self.summary_message += _("No partition table found.") + "\n"

            if image.normalized_sfdisk_dict["file_length"] == 0:
                self.summary_message += (
                    _("❌")
                    + " "
                    + _("Sfdisk partition table file is empty or missing.")
                    + "\n"
                )
            else:
                self.summary_message += (
                    _("✔") + " " + _("Sfdisk partition table file is present.") + "\n"
                )

            for partition_key in image.image_format_dict_dict.keys():
                total_partition_number += 1
                if self.requested_stop:
                    return self.ui_manager.completed_operation(
                        callable_fn=self.completed_verify,
                        succeeded=False,
                        message=_("User requested operation to stop."),
                    )

                if (
                    "estimated_size_bytes"
                    in image.image_format_dict_dict[partition_key].keys()
                ):
                    partition_estimated_size_bytes = image.image_format_dict_dict[
                        partition_key
                    ]["estimated_size_bytes"]
                elif (
                    "absolute_filename_glob_list"
                    in image.image_format_dict_dict[partition_key].keys()
                ):
                    # TODO: Move this to the image scanning step.
                    print("Calculating estimated size from file size")
                    partition_estimated_size_bytes = (
                        Utility.count_total_size_of_files_on_disk(
                            image.image_format_dict_dict[partition_key][
                                "absolute_filename_glob_list"
                            ],
                            "uncompressed",
                        )
                    )
                else:
                    partition_estimated_size_bytes = 0

                filesystem_verify_message = _("Partition {partition}").format(
                    partition=partition_key
                )
                self.logger.write(image_verify_message)
                self.ui_manager.display_status(
                    msg1=image_verify_message + " " + filesystem_verify_message,
                    msg2=filesystem_verify_message,
                )

                total_progress_float = Utility.calculate_progress_ratio(
                    current_partition_completed_percentage=0,
                    current_partition_bytes=partition_estimated_size_bytes,
                    cumulative_bytes=cumulative_bytes,
                    total_bytes=all_images_total_size_estimate,
                    image_number=total_partition_number,
                    num_partitions=all_images_num_partitions,
                )
                self.ui_manager.update_progress_bar(fraction=total_progress_float)

                if "type" in image.image_format_dict_dict[partition_key].keys():
                    image_type = image.image_format_dict_dict[partition_key]["type"]
                    if image_type == "swap":
                        self.summary_message += (
                            _("⚠")
                            + " "
                            + partition_key
                            + ": verifying swap partition images not yet supported.\n"
                        )
                        cumulative_bytes += partition_estimated_size_bytes
                        continue
                    if image_type == "missing":
                        self.summary_message += (
                            _("❌") + " " + partition_key + ": partition is missing.\n"
                        )
                        cumulative_bytes += partition_estimated_size_bytes
                        continue
                    if (
                        "dd" == image_type
                        or image.image_format_dict_dict[partition_key]["binary"]
                        == "partclone.dd"
                    ):
                        self.summary_message += (
                            _("⚠")
                            + " "
                            + partition_key
                            + ": verifying raw dd images not yet supported.\n"
                        )
                        cumulative_bytes += partition_estimated_size_bytes
                        continue
                    elif "partclone" == image_type and image.image_format_dict_dict[
                        partition_key
                    ].get("is_rzdiff", False):
                        # SeekZilla differential partition: synthesize the full
                        # Partclone stream from Base + differential, then chkimg it.
                        rzdiff_outcome = self._verify_rzdiff_partition(
                            image=image,
                            partition_key=partition_key,
                            env=env,
                            filesystem_verify_message=filesystem_verify_message,
                            partition_estimated_size_bytes=partition_estimated_size_bytes,
                            cumulative_bytes=cumulative_bytes,
                            all_images_total_size_estimate=all_images_total_size_estimate,
                            total_partition_number=total_partition_number,
                            all_images_num_partitions=all_images_num_partitions,
                        )
                        if rzdiff_outcome == "cancelled":
                            return self.ui_manager.completed_operation(
                                callable_fn=self.completed_verify,
                                succeeded=False,
                                message=_("User requested operation to stop."),
                            )
                        cumulative_bytes += partition_estimated_size_bytes
                        continue
                    elif "partclone" == image_type:
                        cat_cmd_list = ["cat"] + image.image_format_dict_dict[
                            partition_key
                        ]["absolute_filename_glob_list"]
                        decompression_cmd_list = Utility.get_decompression_command_list(
                            image.image_format_dict_dict[partition_key]["compression"]
                        )
                        verify_command_list = ["partclone.chkimg", "--source", "-"]
                    elif "partimage" == image_type:
                        self.summary_message += (
                            _("⚠")
                            + " "
                            + partition_key
                            + ": verifying PartImage images not yet supported.\n"
                        )
                        cumulative_bytes += partition_estimated_size_bytes
                        continue
                    elif "ntfsclone" == image_type:
                        self.summary_message += (
                            _("⚠")
                            + " "
                            + partition_key
                            + ": Verifying NTFSclone images not yet supported.\n"
                        )
                        cumulative_bytes += partition_estimated_size_bytes
                        continue
                    elif "unknown" != image_type:
                        self.summary_message += (
                            _("❌") + " " + partition_key + ": unknown image type.\n"
                        )
                        cumulative_bytes += partition_estimated_size_bytes
                        continue
                    else:
                        message = (
                            "Unhandled type" + image_type + " from " + partition_key
                        )
                        self.logger.write(message)
                        with self.summary_message_lock:
                            self.summary_message += message + "\n"
                        cumulative_bytes += partition_estimated_size_bytes
                        continue

                    flat_command_string = Utility.print_cli_friendly(
                        image_type + " command ",
                        [cat_cmd_list, decompression_cmd_list, verify_command_list],
                    )
                    verify_cat_proc_key = "cat_" + partition_key
                    self.proc[verify_cat_proc_key] = subprocess.Popen(
                        cat_cmd_list,
                        stdout=subprocess.PIPE,
                        env=env,
                        encoding="utf-8",
                        errors="replace",
                    )
                    verify_decompression_proc_key = (
                        "decompression_" + image.absolute_path + "_" + partition_key
                    )
                    self.proc[verify_decompression_proc_key] = subprocess.Popen(
                        decompression_cmd_list,
                        stdin=self.proc[verify_cat_proc_key].stdout,
                        stdout=subprocess.PIPE,
                        env=env,
                        encoding="utf-8",
                        errors="replace",
                    )

                    verify_chkimg_proc_key = (
                        image_type
                        + "_verify_"
                        + image.absolute_path
                        + "_"
                        + partition_key
                    )
                    self.proc[verify_chkimg_proc_key] = subprocess.Popen(
                        verify_command_list,
                        stdin=self.proc[verify_decompression_proc_key].stdout,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env=env,
                        encoding="utf-8",
                        errors="replace",
                    )

                    # Process partclone output. Partclone outputs an update every 3 seconds, so processing the data
                    # on the current thread, for simplicity.
                    # Poll process.stdout to show stdout live
                    proc_stdout = ""
                    proc_stderr = ""
                    while True:
                        if self.requested_stop:
                            return self.ui_manager.completed_operation(
                                callable_fn=self.completed_verify,
                                succeeded=False,
                                message=_("User requested operation to stop."),
                            )

                        output = self.proc[verify_chkimg_proc_key].stderr.readline()
                        proc_stderr += output
                        if self.proc[verify_chkimg_proc_key].poll() is not None:
                            break
                        if output and ("partclone" == image_type or "dd" == image_type):
                            temp_dict = Partclone.parse_partclone_output(output)
                            if "completed" in temp_dict.keys():
                                total_progress_float = Utility.calculate_progress_ratio(
                                    current_partition_completed_percentage=temp_dict[
                                        "completed"
                                    ]
                                    / 100.0,
                                    current_partition_bytes=partition_estimated_size_bytes,
                                    cumulative_bytes=cumulative_bytes,
                                    total_bytes=all_images_total_size_estimate,
                                    image_number=total_partition_number,
                                    num_partitions=len(
                                        image.image_format_dict_dict[
                                            partition_key
                                        ].keys()
                                    ),
                                )
                                self.ui_manager.update_progress_bar(
                                    fraction=total_progress_float
                                )
                            if "remaining" in temp_dict.keys():
                                self.ui_manager.update_progress_status(
                                    message=filesystem_verify_message + "\n\n" + output
                                )
                        elif "partimage" == image_type:
                            self.ui_manager.display_status(
                                msg1="partimage: " + filesystem_verify_message, msg2=""
                            )
                        elif "ntfsclone" == image_type:
                            self.ui_manager.display_status(
                                msg1="ntfsclone: " + filesystem_verify_message, msg2=""
                            )

                        rc = self.proc[verify_chkimg_proc_key].poll()

                    self.proc[
                        verify_cat_proc_key
                    ].stdout.close()  # Allow p1 to receive a SIGPIPE if p2 exits.
                    if "unknown" != image_type:
                        self.proc[
                            verify_decompression_proc_key
                        ].stdout.close()  # Allow p2 to receive a SIGPIPE if p3 exits.
                    stdout, stderr = self.proc[verify_chkimg_proc_key].communicate()
                    rc = self.proc[verify_chkimg_proc_key].returncode
                    proc_stdout += stdout
                    proc_stderr += stderr
                    self.logger.write(
                        "Exit output "
                        + str(rc)
                        + ": "
                        + str(proc_stdout)
                        + "stderr "
                        + str(proc_stderr)
                    )
                    if self.proc[verify_chkimg_proc_key].returncode != 0:
                        partition_summary = (
                            _("❌")
                            + " "
                            + join_sentences(
                                _("Unable to verify."),
                                _("Partition {partition_number}").format(
                                    partition_number=partition_key
                                ),
                            )
                            + "\n"
                        )
                        extra_info = (
                            "\nThe command used internally was:\n\n"
                            + flat_command_string
                            + "\n\n"
                            + "The output of the command was: "
                            + str(proc_stdout)
                            + "\n\n"
                            + str(proc_stderr)
                        )
                        decompression_stderr = self.proc[
                            verify_decompression_proc_key
                        ].stderr
                        if (
                            decompression_stderr is not None
                            and decompression_stderr != ""
                        ):
                            extra_info += (
                                "\n\n"
                                + decompression_cmd_list[0]
                                + " stderr: "
                                + decompression_stderr
                            )
                        self.ui_manager.display_error_message(
                            summary_message=partition_summary + extra_info
                        )
                        with self.summary_message_lock:
                            self.summary_message += partition_summary
                        cumulative_bytes += partition_estimated_size_bytes
                        continue
                    else:
                        self.summary_message += (
                            _("✔")
                            + _(
                                "{partition}: filesystem image successfully verified."
                            ).format(partition=partition_key)
                            + "\n"
                        )
                        cumulative_bytes += partition_estimated_size_bytes
                        continue

                cumulative_bytes += partition_estimated_size_bytes

            with self.summary_message_lock:
                self.summary_message += "\n\n"

        if self.rzdiff_failed_partitions:
            # Differential partitions that cannot be reconstructed are never
            # reported as a successful verification.
            return self.ui_manager.completed_operation(
                callable_fn=self.completed_verify,
                succeeded=False,
                message=_("Differential backup verification failed for: {partitions}").format(
                    partitions=", ".join(self.rzdiff_failed_partitions)
                ),
            )
        return self.ui_manager.completed_operation(
            callable_fn=self.completed_verify, succeeded=True, message=""
        )

    def _verify_rzdiff_partition(
        self,
        image,
        partition_key,
        env,
        filesystem_verify_message,
        partition_estimated_size_bytes,
        cumulative_bytes,
        all_images_total_size_estimate,
        total_partition_number,
        all_images_num_partitions,
    ):
        """Verify one differential partition: diff_synthesizer stream | partclone.chkimg.

        Returns "ok", "failed" (reported loudly) or "cancelled".
        """
        fmt_dict = image.image_format_dict_dict[partition_key]
        diff_dir = fmt_dict.get("diff_dir") or os.path.dirname(image.absolute_path)
        short_prefix = fmt_dict.get("prefix", partition_key)
        failed_partitions = getattr(self, "rzdiff_failed_partitions", None)
        if failed_partitions is None:
            failed_partitions = self.rzdiff_failed_partitions = []

        def _fail(details):
            partition_summary = (
                _("❌")
                + " "
                + join_sentences(
                    _("Unable to verify."),
                    _("Partition {partition_number}").format(partition_number=partition_key),
                    _("(differential backup)"),
                )
                + "\n"
            )
            self.logger.write(partition_summary + details + "\n")
            self.ui_manager.display_error_message(
                summary_message=partition_summary + "\n" + details
            )
            with self.summary_message_lock:
                self.summary_message += partition_summary + details + "\n"
            failed_partitions.append(partition_key)
            return "failed"

        base_dir, base_error = resolve_rzdiff_base_dir(diff_dir)
        if base_dir is None:
            return _fail(base_error)

        synth_cmd_list = build_rzdiff_synth_cmd_list(diff_dir, base_dir, short_prefix)
        verify_command_list = ["partclone.chkimg", "--source", "-"]
        flat_command_string = Utility.print_cli_friendly(
            "partclone (differential) command ", [synth_cmd_list, verify_command_list]
        )
        synth_key = "rzdiff_synth_" + image.absolute_path + "_" + partition_key
        chkimg_key = "partclone_verify_" + image.absolute_path + "_" + partition_key
        synth_stderr_file = tempfile.TemporaryFile(mode="w+b")
        synth_proc = None
        chkimg_proc = None
        try:
            try:
                synth_proc, chkimg_proc = spawn_rzdiff_pipeline(
                    synth_cmd_list, verify_command_list, env, synth_stderr_file
                )
            except OSError as exc:
                return _fail(
                    _("Unable to start: {command}").format(command=flat_command_string)
                    + "\n" + str(exc)
                )
            # Registered so cancel_verify() terminates the synthesizer too.
            self.proc[synth_key] = synth_proc
            self.proc[chkimg_key] = chkimg_proc

            proc_stderr = ""
            while True:
                if self.requested_stop:
                    terminate_rzdiff_pipeline(chkimg_proc, synth_proc)
                    return "cancelled"
                output = chkimg_proc.stderr.readline()
                proc_stderr += output
                if not output and chkimg_proc.poll() is not None:
                    break
                if output:
                    temp_dict = Partclone.parse_partclone_output(output)
                    if "completed" in temp_dict.keys():
                        total_progress_float = Utility.calculate_progress_ratio(
                            current_partition_completed_percentage=temp_dict["completed"]
                            / 100.0,
                            current_partition_bytes=partition_estimated_size_bytes,
                            cumulative_bytes=cumulative_bytes,
                            total_bytes=all_images_total_size_estimate,
                            image_number=total_partition_number,
                            num_partitions=all_images_num_partitions,
                        )
                        self.ui_manager.update_progress_bar(fraction=total_progress_float)
                    if "remaining" in temp_dict.keys():
                        self.ui_manager.update_progress_status(
                            message=filesystem_verify_message + "\n\n" + output
                        )
            stdout, stderr = chkimg_proc.communicate()
            proc_stderr += stderr or ""
            synth_rc = synth_proc.wait()
            chkimg_rc = chkimg_proc.returncode
            synth_stderr = read_rzdiff_synth_stderr(synth_stderr_file)
        finally:
            try:
                synth_stderr_file.close()
            except Exception:
                pass

        self.logger.write(
            "Differential verify exit codes: diff_synthesizer="
            + str(synth_rc)
            + " partclone.chkimg="
            + str(chkimg_rc)
            + "\nsynthesizer stderr: "
            + synth_stderr
            + "\npartclone.chkimg output: "
            + str(stdout)
            + str(proc_stderr)
        )
        if self.requested_stop:
            return "cancelled"
        if synth_rc != 0 or chkimg_rc != 0:
            details = ""
            if synth_rc != 0:
                details += describe_rzdiff_synth_failure(synth_rc, synth_stderr) + "\n\n"
            details += (
                _("The command used internally was:\n\n")
                + flat_command_string
                + "\n\n"
                + _("partclone.chkimg exit code {rc}").format(rc=str(chkimg_rc))
                + ": "
                + str(stdout)
                + "\n"
                + str(proc_stderr)
            )
            return _fail(details)

        with self.summary_message_lock:
            self.summary_message += (
                _("✔")
                + join_sentences(
                    _("{partition}: filesystem image successfully verified.").format(
                        partition=partition_key
                    ),
                    _("(differential, Base: {base})").format(
                        base=os.path.basename(os.path.normpath(base_dir))
                    ),
                )
                + "\n"
            )
        return "ok"

    # Intended to be called via event thread
    # Expected to run on GTK event thread
    def completed_verify(self, succeeded, message):
        verify_timeend = datetime.now()
        duration_minutes = Utility.get_human_readable_minutes_seconds(
            (verify_timeend - self.verify_timestart).total_seconds()
        )

        self.ui_manager.remove_all_main_statusbar(context_id="verify")
        with self.verify_in_progress_lock:
            self.verify_in_progress = False
        if succeeded:
            print("Success")
        else:
            with self.summary_message_lock:
                self.summary_message += message + "\n"
            self.ui_manager.display_error_message(summary_message=message)
            print("Failure")
        with self.summary_message_lock:
            self.summary_message += (
                "\n"
                + _("Operation took {num_minutes} minutes.").format(
                    num_minutes=duration_minutes
                )
                + "\n"
            )
        self.populate_summary_page()
        self.logger.close()
        self.completed_callback(succeeded)

    def populate_summary_page(self):
        with self.summary_message_lock:
            self.logger.write(
                "Populating summary page with:\n\n" + self.summary_message
            )
            text_to_display = _("""<b>{heading}</b>

{message}""").format(
                heading=_("Verification Summary"),
                message=self.ui_manager.escape_text(input=self.summary_message),
            )
        self.ui_manager.display_summary_text(text_to_display=text_to_display)
