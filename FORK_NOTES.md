# Fork Notice & GPL-3.0-or-later Compliance

This repository is an **unofficial derivative fork** of **Rescuezilla**
(<https://github.com/rescuezilla/rescuezilla>), originally created and maintained
by Shasheen Ediriweera / Rescuezilla.com and contributors, derived from Redo Backup
and Recovery and Clonezilla.

This fork is **not affiliated with, endorsed by, or supported by** the official
Rescuezilla project.

## License

In full compliance with the upstream **GNU General Public License v3.0 or later
(`GPL-3.0-or-later`)**:

- The complete upstream `LICENSE` file and all original copyright headers in
  source files and `debian/copyright` are preserved verbatim.
- All modifications and newly added files in this fork are released under the
  same **GNU General Public License v3.0 or later**.
- Every modified file carries a prominent modification notice with date per
  GPLv3 Section 5(a).
- If you build or distribute modified binary packages (`.deb`) or Live ISOs
  from this fork, GPLv3 requires making the corresponding complete source code
  available under GPLv3 (keeping your GitHub fork public satisfies this).

## Summary of Modifications (`feature/seekable-index`)

1. **Added `seekable_compressor.py`** (`src/apps/rescuezilla/rescuezilla/usr/lib/python3/dist-packages/rescuezilla/seekable_compressor.py`):
   - Parallel multi-frame compressor supporting `gzip` (RFC 1952 concatenated
     independent members) and `zstd` (RFC 8878 concatenated independent frames
     with per-frame 32-bit XXH64 content checksums enabled to match stock `zstd`),
     defaulting to **1 MiB** uncompressed frames for `gzip` and **4 MiB** for
     `zstd` with RAM-aware bounded concurrency.
   - Uses native zero-subprocess zstd compression in priority order: Python 3.14+
     `compression.zstd` -> `python3-zstandard` -> **`libzstd.so.1` via `ctypes`**
     (thread-local `ZSTD_CCtx` + `ZSTD_compress2` with `ZSTD_c_checksumFlag=1`,
     GIL-free; active out of the box on Ubuntu 24.04 Noble's Python 3.12 +
     `libzstd1`) -> `zstd` CLI fallback.
   - Atomically generates `Info-seekidx-<partition>.rzidx` (binary format
     `RZSKIDX1` with trailing IEEE CRC32; ~16 MiB per 1 TiB uncompressed).
   - Output streams remain 100% standard `.gz` / `.zst` files fully compatible
     with stock Rescuezilla, Clonezilla, `gzip -d`, `pigz -d`, and `zstd -d`.
2. **Updated `utility.py` and `backup_manager.py`**:
   - Generates `Info-seekidx-<part>.rzidx` alongside split partition images
     during `gzip` and `zstd` backups (enabled by default; disable via
     `RESCUEZILLA_SEEKABLE_INDEX=0` or `compression_dict["seekable_index"] = False`).
   - Uses the `Info-*` naming convention so upstream Rescuezilla / Clonezilla
     split globs (`*-ptcl-img.*`) ignore the index file during restore.
   - Fixes an upstream 3-process pipe deadlock by closing parent copies of
     `p_partclone.stdout` and `p_comp.stdout` immediately after spawning downstream
     consumers, captures compression and `split` stderr via `TemporaryFile`,
     checks all pipeline exit codes, and removes partial `.rzidx`/split artifacts
     using `glob.escape`.
   - Adds cancellable metadata subprocess execution (`_run_cancellable`, session
     group SIGTERM + `/var/lib/os-prober/mount` / detached `grub-mount` cleanup)
     and pre-`Popen` / post-wait cancellation checks so both metadata-stage and
     partition-stage cancellations terminate cleanly with zero orphan processes.
3. **Added multi-disk backup selection (`rescuezilla.glade`, `drive_query.py`, `handler.py`, `backup_manager.py`, `cli/args.py`, `rescuezilla.py`)**:
   - Adds a checkbox column (`Backup`) to the Backup Step 1 drive list (without affecting Restore or Clone drive selection tables), with fallback support for single-row highlight selection and a double-click guard on the checkbox column.
   - Displays all selected drives' partitions in Step 2 (prefixed with `[<drive>]` when multiple drives are selected) and excludes all selected source drives from the Step 3 destination list.
   - Preserves the exact base folder name when 1 drive is selected; when 2+ drives are selected, sequentially backs up each drive into its own standalone, upstream-compatible folder named `<base_name>-<drive>` (e.g., `2026-11-27-2015-img-rescuezilla-nvme0n1`, `...-nvme1n1`), generating independent `clonezilla-img`, `Info-img-id.txt` (omitted on failed/cancelled drives), and `Info-seekidx-*.rzidx` per drive, marking any drive with partition failures as failed, keeping `/mnt/backup` mounted across the batch, and scheduling any post-task shutdown/reboot only once after all drives succeed.
   - Extends `rescuezillapy backup --source` (`action="extend"`, `nargs="+"`) to accept multiple drives (`--source /dev/sda --source /dev/sdb --destination ...` or `--source /dev/sda /dev/sdb --destination ...`), normalizing and deduplicating sources and validating `--partitions` before creating directories.
4. **Added unit & pipeline tests** (`test/test_seekable_compressor.py`, `test/test_multi_drive_backup.py`):
   - Verifies gzip & zstd multi-frame compression, multi-threaded `libzstd.so.1` backend & RFC 8878 XXH64 checksum bit, stock `gzip -d` / `zstd -d` compatibility, O(1) random frame seeking, CRC32 validation, the 3-process `partclone -> seekable_compressor -> split` pipeline, Clonezilla glob non-collision, multi-disk naming/deduplication/partition validation, batch execution/partial failure/cancellation, immediate metadata cancellation, `glob.escape`, and Glade XML schema (with class-level fail-closed host shutdown/umount safety guards).
5. **v1.1 performance & UX (2026-11-28)**:
   - **Multi-core**: worker count = all CPUs in `sched_getaffinity`, capped by `MemAvailable` accounting for both in-flight frame buffers (`8 × frame_size`) and per-worker compressor context state (measured Ubuntu 24.04 Noble `libzstd1 1.5.5` RSS across levels 1–19, removing the old hard cap of 8 while preventing high-level zstd OOM on low-RAM Live USB systems); in-flight queue `min(2×workers, workers+16)` bounded to `max(2, ≤ ½ MemAvailable)`.
   - **gzip backend**: native `libdeflate.so.0` via `ctypes` (thread-local RAII compressor, GIL-free, levels clamped to 0–12; explicitly declared in `debian/control` `Depends:`), with clean fallback to Python `zlib` when it is missing or fails.
   - **Frame size**: 4 MiB default for `zstd`, 1 MiB for `gzip` (single source of truth in `default_frame_size_for_format()`). The `.rzidx` format is unchanged and records the frame size in its header.
   - **GUI default**: `zstd` level 3 is now index 0 / default in the compression combobox (`cli/args.py` CLI default unchanged). **Compatibility note**: upstream Rescuezilla's built-in legacy Image Explorer only opens `gzip`, `xz`, and `uncompressed` images; use `rescuezilla-browser` for O(1) instant browsing of `zstd` backups, or select `gzip` in Step 6 if legacy built-in Image Explorer or pre-2020 Clonezilla compatibility is required.
   - **Telemetry**: `seekable_compressor.py --print-stats` writes one `[seekable_compressor] fmt=… backend=… workers=… ratio=…% in_MBps=…` line; `backup_manager.py` logs it into `clonezilla-img` only when the full partition pipeline succeeds, and strips benign `[seekable_compressor]` lines when reporting a `partclone`/`split` failure (`comp_rc == 0`) while still reporting full stderr on `comp_rc != 0`.
   - **os-prober cancel (L1)**: final `pkill -KILL grub-mount` now runs before the final `umount -l`; the final umount also checks `/proc/self/mounts`, because `os.path.ismount()` returns False on a dead FUSE mount (`ENOTCONN`).
   - The 3-process spawn moved into `spawn_backup_pipeline()` so the early-close/no-deadlock behaviour has its own unit tests.

7. **v2.0 SeekZilla branding & Hybrid Block-Level Differential Backup (2026-11-28, tag `2.7.0-seekzilla-v2.0`)**:
   - **Rebranding (`SeekZilla` / 瞬尋救援龍)**:
     - Full Midnight Navy (`#0F172A`) + Electric Cyan (`#38BDF8`) + Emerald (`#34D399`) vector identity across GRUB boot menu (`boot_menu_background.png`, `theme.txt`, `grub.cfg`, `EFI/ubuntu/grub.cfg`, `zh_Hant.po`, `zh.po`), Plymouth boot splash (`rescuezilla_logo.png`, 16-color indexed `rescuezilla_logo16.png`, `rescuezilla-logo.script`), Live Desktop wallpaper (`rescuezilla_blue.png`), GTK3 app banner (`banner.png`, `#banner` CSS `#0F172A`), icons (`icon.png`, `rescuezilla.svg`), `.desktop`, Glade (`SeekZilla (Based on Rescuezilla)`, `Welcome to SeekZilla`), Openbox auto-maximize (`title="SeekZilla*"`), ISO Volume ID (`SeekZilla`), and `autorun.inf`. Full GPLv3 attribution (`Based on Rescuezilla (GPLv3)`) preserved throughout.
   - **1 MiB Block-Hash Sidecar (`block_hash.py`, `.rzbhash`)**:
     - Full Base backups remain **100% stock Rescuezilla / Clonezilla compatible** while atomically emitting `Info-bhash-<part>.rzbhash` (`RZBHASH1` 68-byte header + per-chunk SHA-256 digests + 32-byte file SHA-256 trailer; ~32 MiB per 1 TiB) in parallel with `seekable_compressor.py` (`--bhash-output`) in a single streaming pass.
     - Includes offline retroactive sidecar generator (`block_hash.py build-from-image`) so existing full backups (e.g., v1.0 / v1.1 images) can be indexed read-only and used as a differential Base without re-backing up.
   - **Depth-1 Hybrid Differential Backup (`diff_format.py`, `diff_writer.py`, `diff_synthesizer.py`)**:
     - Compares incoming Partclone v0002 chunks against the Base `.rzbhash` in a single pass and writes ONLY changed 1 MiB LBA chunks (`<part>.<fs>-rzdiff-img.<zst|gz>.aa..`, `<part>.<fs>-rzdiff.meta` (`RZDMETA1`, zstd-compressed with 512 MiB bounded decode & write guard), `Info-seekidx-<part>.rzdiff.rzidx`, `Info-rzdiff-manifest.json`, `README-RZDIFF.txt`).
     - Base folders are strictly read-only and never modified. Incompatible geometry (partition resize/reformat, `partclone.dd`, missing `.rzbhash`, or worst-case metadata > 512 MiB) triggers clean exit `42` (`FallbackFullError`) BEFORE writing stdout, automatically falling back to a full partition backup.
     - Direct restore & verify (`restore_manager.py`, `verify_manager.py`, `clonezilla_image.py`) stream `diff_synthesizer.py stream` directly into `partclone.<fs>` / `partclone.chkimg`, verifying Base `.rzbhash`, Partclone header SHA-256, and every Base chunk's SHA-256 fail-closed (exit `3` mismatch / `4` base corruption / `5` diff corruption).
     - `diff_synthesizer.py merge` flattens Base + Diff atomically into a standalone stock-compatible full image (skipping symlinks/FIFOs via `lstat`+`O_NOFOLLOW`, fsyncing files & parent dir).
     - GTK3 Backup Step 7 (`handler.py`) discovers compatible Base images (including multi-drive sibling sets, skipping diff/partial-diff folders) and offers a clean Differential Backup toggle with `-diff-seekzilla` default naming.

8. **v2.1 4K / HiDPI Live USB Display Readability (2026-11-28, tag `2.7.0-seekzilla-v2.1`)**:
   - **Live Desktop Auto-Resolution (`src/livecd/chroot/usr/local/bin/seekzilla-set-display-mode`, `.xprofile`, `/etc/X11/Xsession.d/35seekzilla-hidpi`)**:
     - Runs synchronously at the top of `~/.xprofile` (`>/dev/null 2>&1 || true`) before desktop/panel/SeekZilla launch, leaving `<= 1920×1200` (1080p, 720p, VMware 1280×800) and ultrawide 1080p-height (`2560×1080`, `3840×1080`) displays untouched.
     - Automatically caps 4K (`3840×2160`), 4K+ (`3840×2400`), 5K, and >1080p displays with a 3-tier fail-safe strategy:
       - **Tier 1 (Hardware mode)**: aspect-aware selection (`1920×1080` for 16:9, `1920×1200` for 16:10, `2560×1080` for 21:9, `3840×1080` for 32:9, or `1280×720` when overridden via `seekzilla_display=720p`), preserving mirrored/cloned outputs and non-overlapping multi-monitor `--pos`.
       - **Tier 2 (Single-mode 4K eDP panel fallback)**: `xrandr --scale 0.5x0.5` (2× integer magnification to `1920×1080` logical screen).
       - **Tier 3 (Fixed framebuffer / `efifb` / `vesa` fallback)**: `xrdb -merge` `Xft.dpi: 192` (`>= 3000px` wide) or `144` (`>= 2400px`) plus a per-user `0600` state file re-applied by `/etc/X11/Xsession.d/35seekzilla-hidpi` after `lightdm-session` merges `~/.Xresources` (immune to squashfs root-owned `~/.Xresources` races).
     - Override via kernel cmdline `seekzilla_display=native|720p|1080p` or env `SEEKZILLA_DISPLAY_MODE`; always exits `0` in runtime mode so login can never break.
   - **GRUB 4K Readability (`grub.cfg`, `boot_menu_background.png`)**:
     - Updated `set gfxmode=1280x720,1024x768,1920x1080,800x600,auto` and re-rendered `boot_menu_background.png` at native `1280×720` (16:9) with a centered 4:3 crop-safe hero zone.
   - **Companion `SeekZilla Browser`**: added GUI retroactive `Info-bhash-<part>.rzbhash` builder (`bhash_builder.py`, `BuildBhashWorker`, `BhashBuildDialog`, bit-for-bit verified against `block_hash.py` and real VM backups; **217 / 217 tests** passing).

9. **v2.2 Unified Step 4 Backup Mode UX, Per-Partition Plan & Live In-App `.rzbhash` Builder (2026-11-28, tag `2.7.0-seekzilla-v2.2`)**:
   - **Step 4 Unified Full / Differential Selector (`handler.py`, `image_folder_query.py`)**:
     - Moves **Backup Mode & Differential Base** directly onto Step 4 (`backup_step4_contentvbox`), auto-refreshing via `ImageFolderQuery.set_on_scan_complete_callback()` whenever the destination folder finishes scanning.
     - Surfaces existing full Rescuezilla / Clonezilla / SeekZilla backups that do **not** yet have `.rzbhash` sidecars (`[Needs .rzbhash index]`) alongside `[Ready]` bases, and detects kernel device-name drift via `blkdev.list` `MODEL`+`SIZE` and `<disk>-pt.parted` `Model:` (reconciling `parted` transport decorations/16-char SCSI truncation and integer `lsblk` size rounding against `CombinedDriveState`, vetoing wrong-disk suffix matches on `nvme0n1 <-> nvme1n1` swaps, and explicitly marking drifted bases `[Device name changed: old -> new]` instead of falsely marking them Ready or offering unusable indexing).
     - Displays a live **Per-Partition Plan** (`build_differential_partition_preview()`) showing exactly which partitions will be `DIFF`, `FULL` (not in base, `partclone.dd`, filesystem changed, missing drive base, or drifted device), `NEEDS INDEX`, and any base partitions omitted from the Step 2 selection.
     - Step 5 directly proposes `-diff-seekzilla` or `-img-seekzilla` based on the Step 4 choice; Step 6 stays pure compression settings with a warning if a non-`zstd`/`gzip` format is picked for a differential backup; Step 7 confirms the per-partition plan.
     - Step 4 keeps the existing-images table spacious (`expand=True`, `min_content_height=100`) in Full mode while hiding the Differential base combobox row; switching to Differential mode collapses the static greyed-out table so the active base dropdown (`Other folder...` + `Build Base Index (.rzbhash)...`) and per-partition preview expand cleanly across both `1920×1080` and `1280×720`.
   - **Live In-App Multi-Core `.rzbhash` Index Builder (`block_hash.py`, `handler.py`)**:
     - Adds a **`Build Base Index (.rzbhash)...`** button right inside Step 4 with a confirmation dialog, background worker thread (`GLib.idle_add` UI updates only), live progress/MB/s/ETA, and clean `Cancel` (`BhashBuildCancelledError`, zero partial/temp files left behind).
     - Exploits `.rzidx` independent frames via bounded multi-core native decompression (`libdeflate` / `libzstd`, `max_workers <= 8`, window `<= 2×workers`, 64 MiB frame cap) while verifying every Partclone CRC32, opening original split files strictly `O_RDONLY | O_CLOEXEC` with escaping-symlink/non-regular-file rejection (`_validate_split_paths`), and writing sidecars atomically via `tempfile.mkstemp` (`O_CREAT | O_EXCL`) + `fsync` + `os.replace`.

   - **Step 3 Re-entry Busy-Mount Fix (`mount_local_path.py`)**:
     - Reuses an already-mounted healthy read-write partition directly at `/mnt/backup` (`findmnt --mountpoint`, direct partition match, `rw` option verified, `os.listdir` health check) instead of needlessly calling `umount /mnt/backup` when returning from Step 4 -> Step 3 -> Next on the same destination partition, preventing spurious `target is busy` errors from desktop/FUSE watchers.

10. **v2.3 Unified Backup-Set Folders & Point-in-Time Restore (2026-11-29, tag `2.7.0-seekzilla-v2.3`)**:
   - **On-disk layout (`backup_set.py`, `backup_manager.py`)**:
     - A backup-set folder's **root is the first full backup** (an ordinary Clonezilla-format image folder). Later recovery points of the same drive are added inside it as `snapshots/<YYYY-MM-DD-HHMM>-diff/` (differential) or `snapshots/<YYYY-MM-DD-HHMM>-full/` (new standalone full point). Nothing else in the root is modified, except that `snapshots/` is created on demand and `Info-bhash-*.rzbhash` files are written there when the user builds a missing index.
     - Differential manifests store a relative base path (`../..` for the root, `../<ts>-full` for a snapshot Full), so moving or renaming the **whole** set keeps every point restorable.
     - The base of a new differential is the **newest complete Full point** of the set (the root or a `snapshots/*-full`), never a differential point and never an incomplete or truncated point (see safety rules).
     - `snapshots` must be a real directory: a symlink or regular file named `snapshots` is refused (never followed) when scanning, planning, and writing. A point never owns a nested `snapshots/`.
   - **Compatibility**:
     - Upstream Rescuezilla / Clonezilla see the set root as a normal image and do not scan `snapshots/`; upstream's image scan only looks at the search folder and its direct sub-folders, so `snapshots/<point>/parts` (third level) is not listed (established by reading upstream `image_folder_query.py`, not by running upstream). Exception: if `snapshots/` itself is chosen as the search folder, upstream lists every point, and differential points cannot be restored there.
     - SeekZilla v2.0–v2.2 flat `*-diff-seekzilla` folders and plain upstream images keep their previous scan / restore behaviour (one row each, no recovery point panel).
   - **Backup Step 4: one card per source drive (`handler.py`)**:
     - Each selected drive gets its own card: `New Folder (Full Backup)` plus every backup-set folder of **this drive** found in the destination (matched by filesystem UUIDs from `blkid.list` filtered to this disk, the `disk` file, and `blkdev.list` / `<disk>-pt.parted` model and size; the folder-name `-<disk>` suffix is only used when the `disk` file names no disk), each with `Differential` / `Full` radios, a status tag (e.g. `[Latest · 3 points · 3/3 parts · Ready]`), a timeline line, an inline `Build Index (.rzbhash)...` button when the base can be indexed, and a per-drive plan line.
     - **Default**: Differential into the newest matching folder where a differential is actually possible (device name not drifted, a complete Full point exists, the base is indexable or can be indexed, at least one selected partition overlaps, and the folder holds a single disk); otherwise New Folder. Folders of other computers / drives are filtered out and counted in the footer.
     - Next is refused with a drive-specific message for: a vanished folder, a drifted device name, a folder without a complete Full point, a non-indexable base, a missing `.rzbhash` (with the Build Index hint), two drives choosing the same folder, or a destination inside a backup set.
   - **Step 5 naming and live path preview**: default name `<ts>-img-seekzilla` (all new folders), `<ts>-diff` (all differential), `<ts>-full` (all existing-folder Full), or `<ts>` (mixed). A live preview shows every drive's exact destination and differential base, computed by `backup_set.plan_backup_destinations()` (the same plan the engine receives). With **two or more drives in one backup, every new folder gets `-<disk>`** (also when only one of them is a new folder); a single drive keeps the exact name, as in v2.2. Existing destinations (including dangling symlinks) and duplicate destinations (compared by `realpath`) are refused.
   - **Restore / Verify / Image Explorer Step 2 recovery point panel (`handler.py`, `image_folder_query.py`)**: the image list keeps **one row per backup-set folder** (Description tag `[N points]`); selecting it shows the folder's points newest first with Point in time, Type (`[Differential]` / `[Full]` / `[Full · Initial]`, plus `[Incomplete]`), Base, Data, Folder, and Notes. Restore defaults to the newest complete point (marked `(latest)`); Verify checks every usable point oldest first (incomplete differential points are skipped and counted in the hint) or only the chosen one; Image Explorer defaults to the newest complete Full point. The chosen point's own image object is passed to the existing restore / verify / explorer engines.
   - **Safety rules**:
     - **Incomplete points**: SeekZilla now writes `Info-img-id.txt` only after a fully successful drive backup (no failed partition, not cancelled) in both the single-drive and multi-drive flows. A point inside `snapshots/` is incomplete without that file; a point holding differential data also needs a manifest accepted by the restore engine; a full point needs an image for every partition in `parts`. The root (which may come from upstream tools that write `Info-img-id.txt` at other times) is only incomplete when a partition in `parts` has no image of any kind (swap `swappt-*.info`, extended `*-ebr`, LVM physical volumes, and encrypted images are not counted as missing). Incomplete points stay listed as `(incomplete)` / `[Incomplete]`, are never used as a base, incomplete differential points cannot be selected for restore / verify / mount, and an incomplete Full point can be selected with an explicit warning that only the saved partitions can be restored. A folder without any complete Full point is marked `No complete Full · Full only`: its Differential radio is disabled, while Full (a new point in `snapshots/`) stays allowed.
     - **Destination inside a backup set**: a destination that is an image folder, its `snapshots/`, or anything below is refused on Step 4 (message naming the parent folder to choose instead), again on Step 5, and by `plan_backup_destinations()`. Both the literal path and its real location are checked, so a symbolic link into a backup set (e.g. `link -> <set>/snapshots`) is refused too, and a symbolic link to a point inside a set is never listed as a backup set of its own.
     - **Refused base fails the backup**: when the engine refuses a differential base (destination inside the base), the backup now fails before creating anything and shows the reason, instead of silently saving a full backup.
     - **Truncated base**: before a Full point is used as base, each partition's `.rzidx` `total_compressed` is compared with the total size of its split files; a mismatch marks the point incomplete and the next complete Full point is used.
     - **Non-indexable legacy backups** (bzip2 / lz4 / xz Partclone images, partclone.dd, ntfsclone): shown as `Not indexable · Full only`, never the default, Differential disabled, no Build Index button.
   - **Known limitations**:
     - Computers deployed from the same master image, or a disk cloned as a whole, share filesystem UUIDs, so their backup sets are treated as sets of the same disk (another computer's set can even become the default Differential target). This version does not compare disk serial numbers or host UUIDs.
     - The completeness of the set root can only be judged by comparing `parts` with the image files present; roots written by older versions (and by upstream tools) have no reliable completion marker. A root written by an older SeekZilla single-drive backup in which a partition failed is now shown as `No complete Full · Full only`. An upstream / Clonezilla root that lists a partition whose image uses a naming scheme not recognised by `parser/clonezilla_image.py` would also be shown as incomplete (Clonezilla `ocs-sr` itself was not available to check).
     - Images without a `.rzidx` seek index (and images whose `.rzidx` is unreadable) cannot be checked for truncation; a truncated base of that kind is only detected at restore time (fail-closed).
     - A single-drive backup in which a partition failed still reports "Backup succeeded with some errors" (unchanged), but the new point is incomplete and is never used as a base.
     - A cancel requested after the last partition already finished is reported as cancelled (not successful); the point is kept but marked incomplete, because the closing steps after a stop request are not guaranteed.
     - The timeline is ordered by the timestamp in each point's folder name; a user-typed older timestamp makes that point sort as older.
     - Moving a single point out of its set breaks that point's link to its base; only moving / renaming the whole set is supported.
     - An ordinary folder that happens to contain files named `parts` and `disk` (or another image marker) is treated as an image folder and cannot be used as a destination or contain one.
     - The destination scan runs synchronously on the GTK main thread; its duration on a large, cold USB HDD has not been measured.
     - Upstream Rescuezilla / Clonezilla restoring a v2.3 set root, and Clonezilla `ocs-sr` in general, were not tested.
11. **v2.3.1 Per-Drive Step 4 Timeline & Traditional Chinese by Default (2026-11-29, tag `2.7.0-seekzilla-v2.3.1`)** — follow-up to testing v2.3 from USB on real hardware:
   - **Backup Step 4 cards (`handler.py`)**: each drive card draws a left-to-right timeline of the selected backup folder (existing points, the base marked, a "This backup" block at the right end, older points collapsed into "+N older"). Status tags are in plain words (Latest, number of recovery points, Index: complete / not built / incomplete n/m, Full only: reason). The per-partition plan says in words what happens to each partition, replacing `N DIFF · N FULL · N waiting for .rzbhash`; Step 7 uses the same wording.
   - **Interrupted index builds**: `.rzbhash` files are written per partition, so cancelling keeps the finished ones (unchanged since v2.2). The card now says so ("Index incomplete: n of m partitions are indexed…", button "Continue Building Index…", the partitions without an index are listed as saved in full), and the cancel dialog lists finished and unfinished partitions, or says that no index was kept when none finished. The batch row tells "Index not built" from "Index incomplete" ("Finish All Indexes…"). Backup behaviour is unchanged from v2.3: a review compared the engine inputs of both versions on 3,000 random inputs and found no difference.
   - **Recovery point panels**: the column header sits above the scrolled list and stays aligned with the columns; the list scrolls only when the selected row is not fully visible.
   - **Traditional Chinese**:
     - The boot menu defaults to 中文(繁體) (`zh_Hant-item`, kernel `locale=zh_TW`).
     - `src/apps/common.app.mk` copies the zh_Hant catalogue to `zh_TW`, `zh_HK` and `zh_MO` (real `.mo` files, no directory symlink). Before, both Python gettext and glibc fell back from `zh_TW` to the Simplified Chinese `zh` catalogue, so choosing 中文(繁體) showed Simplified Chinese (upstream issue).
     - Every SeekZilla interface string is wrapped in `_()` and translated into Taiwan Traditional Chinese (641 messages; existing translations normalised: 分割區, 上一步／下一步 >, full-width punctuation). Sentences shown together are joined through a translatable template (`utility.join_sentences`), so Chinese has no stray spaces.
     - `test/test_i18n_zh_hant.py` fails when a string has no Traditional Chinese translation, placeholders differ, `_()` wraps a `.format()` call, or a half-width colon / comma sits next to Chinese text.
   - **Backup summary** explains each "saved as a full copy" reason in plain words; the reason codes are still stored in the manifest.
   - **Known limitations (in addition to v2.3's)**:
     - At the Live ISO's `1280×800`, the Step 4 card area is short; with two drives the second card's per-partition lines need scrolling.
     - Shrinking the window to `1024×600` hides part of the Image Explorer panel's default row behind the button bar.
     - The Restore image list's Description column has a fixed width (upstream) and truncates tags such as `[6 points]`; the banner is an image, so its text stays English.
12. **v2.4 Enhanced Image Browser, Visual Wizard Diagrams, Donate Removal & Engine Tuning (2026-12-07, tag `2.7.0-seekzilla-v2.4`)**:
   - **Bundled `SeekZilla Browser` (`rescuezilla_browser`, `/usr/sbin/seekzilla-browser`)**:
     - Replaces the Welcome screen's `Image Explorer (beta)` button with **Image Browser** (`映像瀏覽器`), launching the read-only PyQt6 `SeekZilla Browser` (supports `Info-seekidx-*.rzidx` `gzip`/`zstd`, differential backups, NTFS / Btrfs / FAT32 tree browsing, and integrity-checked selective file recovery without kernel mounts).
     - Added `_zstd_compat.py` so `rescuezilla_browser` runs natively on Ubuntu 24.04 Noble's Python 3.12 (`ctypes` wrapping `libzstd.so.1`) as well as Python 3.14, plus read-only partition mount/unmount helpers and `1280×800` screen geometry clamping.
     - Third-party dependency notices for Live ISO bundling: `dissect.ntfs` (and `dissect.cstruct` / `dissect.util`) are licensed under **AGPL-3.0-or-later** (<https://github.com/fox-it/dissect.ntfs>); `rapidgzip` is dual-licensed **MIT / Apache-2.0** (<https://github.com/mxmlnkn/rapidgzip>).
   - **Visual UI Enhancements (`ui_visuals.py`, 5 new 128×128 Welcome PNG icons)**:
     - Added cohesive dark-navy/cyan/emerald welcome icons and Cairo vector step-progress bars, step illustration diagrams, status badges, and inline card/recovery-point icons across Backup, Restore, Verify, and Clone wizards.
   - **Donation Removal**: hid and disabled all Patreon call-to-action linkbuttons in `rescuezilla.glade` / `handler.py` and removed Patreon homepage/bookmark entries from Firefox `policies.json`.
   - **Backup Engine & Log Tuning**: skip unnecessary `Windows boot reserved` read-only mount/umount on NTFS partitions larger than 10 GiB (`NTFS_BOOT_RESERVED_MAX_BYTES`), include `bhash_threads` in `[seekable_compressor]` telemetry, and ensure `Running . Running:` starts on its own line in `clonezilla-img`.
13. **v2.4.1 Renamed NVMe drives (2026-12-11, tag `2.7.0-seekzilla-v2.4.1`)**: Linux may swap `nvme0n1` and `nvme1n1` between boots; a differential now pairs each partition with the base partition of the same number when its PARTUUID and file-system UUID both match, and saves any partition that cannot be confirmed in full.
14. **v2.4.2 Backup speed, readable text, local time (2026-12-17, tag `2.7.0-seekzilla-v2.4.2`)**:
   - **Speed**: partclone is built with `--enable-isal` (Intel ISA-L hardware CRC32; image format and checksums unchanged) and the Live ISO ships `libisal2`. The differential writer checks and compares on up to 4 threads (`diff_writer.py --hash-threads`, `1` = previous mode); the output is byte-identical for any thread count. The pipe from partclone is enlarged to 1 MiB.
   - **Fix**: `partclone.nilfs2` could not start on the Live ISO (missing `libnilfs.so.0`); `nilfs-tools` is now installed, and the build fails if any partclone tool lacks a shared library.
   - **Text size**: after the resolution is chosen, `seekzilla-set-display-mode` raises `Xft.dpi` to the panel's real pixel density (from EDID), limited so that the wizard keeps the room of a 1280×800 screen; unknown or implausible panel sizes keep the default 100. The Cairo-drawn step header, badges and icons and the taskbar scale too. Override: kernel parameter `seekzilla_dpi=<96..240>|off` or `SEEKZILLA_DPI`. `seekzilla_display=720p` now also works on panels with a single 2560-wide mode.
   - **Local time**: the Live USB runs in UTC, so default backup names were hours off. `local_clock.py` sets the time zone of the application only (never the system clock) from the language's country, when Linux is installed on an internal drive (the hardware clock then normally holds UTC; on a Windows-only computer it holds local time and nothing changes). Override: `seekzilla_tz=<Area/City>`. Countries with several time zones (e.g. `en_US`) keep the previous behaviour unless the override is used.
15. **v2.4.3 Browser follow-up to v2.4.2 (2026-12-23, tag `2.7.0-seekzilla-v2.4.3`)** (`rescuezilla_browser` only):
   - **Window size**: opening a partition of a differential backup put a long one-line caption in the main window and widened it to 1355 logical pixels, past the edge of a 1920-wide laptop panel at the v2.4.2 text size (and of a 1280x800 screen before that). The caption and the selection summary now wrap. Long file names in the scan and recovery progress windows are shortened in the middle (full path in the tooltip). The path-mode selector and the "source disk" column are no longer cut off, and the timeline scrolls to the selected backup.
   - **FAT file times**: FAT stores local wall time, but the Browser read it as UTC. After v2.4.2 set the application's time zone, FAT times were shown, and restored, hours off. They are now read in the local zone. NTFS and Btrfs store UTC and were not affected.
   - **Scan progress**: the running total shown while selected files are counted was wrong above 2 GiB (32-bit signal argument); the final total was correct.
16. **v2.4.4 Faster selective recovery from hard disks (2026-12-23, tag `2.7.0-seekzilla-v2.4.4`)** (`rescuezilla_browser` only). Only the order of reads changes; every CRC32 / SHA-256 / size check stays as it was:
   - **NTFS scan**: folders are listed level by level, with the MFT records and index clusters of one level read in disk order. **NTFS sort**: the MFT records of all selected files are read in one pass; a strict parser (`parse_plain_file`) handles ordinary records and leaves anything special or damaged to the previous dissect-based path.
   - **Copy (all file systems that know their source ranges; NTFS today)**: a thread (`_SourceReadAhead`) reads the compressed data that will be needed next into the page cache in disk order, as a hint only. Files in several fragments are restored where the disk passes their last fragment; the earlier fragments are kept in memory (at most 512 MiB and 1/8 of the free memory).
   - **Speed and remaining time** in the progress window are measured from the start of the copy phase.
   - Measured on a real differential backup on a USB hard disk, cold cache, 109,548 files / 21.4 GB to an NVMe drive: scan 59 s -> 47 s, recovery 335 s -> 171 s; both results are identical file by file (SHA-256, size, mode, time). FAT and Btrfs still use the previous read order.
   - The built-in default source folder no longer contains a path of the development machine.

## Current Verification Status

- **Verified (`v2.4.4`, tag `2.7.0-seekzilla-v2.4.4` on `feature/seekable-index`)**:
  - Ubuntu 24.04 Noble Docker (`Python 3.12`): 478 tests passing (2 skipped); SeekZilla Browser suite: 256 tests passing; `ruff --select F` 0 errors.
  - Independent read-only review (Gemini 4 Hydrogen Medium): no blocker. Confirmed and fixed with regression tests: attribute offsets pointing into the attribute header were not refused by the fast MFT parser. Found while checking the report: large sparse / compressed files were read ahead in one piece.
  - Real differential backup on a USB hard disk, 109,548 files / 21,431,961,912 bytes, old and new code: same names, sizes, times, modes and SHA-256 for every file. The fast parser and the full parser agreed on all 109,538 ordinary records of that folder and on 42,124 of the `Windows` folder (the rest use the full parser).
  - VMware, integration-test ISO of commit `f317d2d6` (package files identical to the commit): real NTFS volumes written by ntfs-3g with 512 B / 4 KiB / 64 KiB clusters and with 4 KiB sectors (4 KiB MFT records), including files in up to 175 fragments, compressed, sparse and hard-linked files; full and differential backups with the real `partclone.ntfs`; every restored file matched in content, size and time, also while folders were browsed and a selection was counted on the same partition. The v2.4.1 - v2.4.3 VM checks were run again and passed.
  - Not covered: FAT and Btrfs speed (unchanged code path), restoring to a slow destination, volumes written by Windows itself other than the real backup above.
- **Verified (`v2.3.1`, tag `2.7.0-seekzilla-v2.3.1` on `feature/seekable-index`)**:
  - Ubuntu 24.04 Noble Docker (`Python 3.12`): **367 / 367 tests passing**; `ruff` 0 errors; `msgfmt -c` on the zh_Hant catalogue: 641 translated messages.
  - Independent read-only review of the v2.3.1 diff: engine inputs identical to v2.3 on 3,000 random inputs, AST scans for translated strings used in logic, mutation checks (18 of 20 caught; the 2 survivors do not change behaviour). Every should-fix item was fixed.
  - Host rendering of the real glade + `Handler` under a private Xvfb display, in English and in Traditional Chinese (Noto Sans CJK TC), at `1920×1080` and `1280×734`, with automatic checks for horizontal scrolling, window growth, and recovery point header visibility and alignment.
  - On a Live ISO built from commit `ebe58ffd` (integration-test build with SSH, booted in a VMware VM with the default boot entry, which gave `locale=zh_TW` and `LANG=zh_TW.UTF-8`; the package files in the ISO matched the commit file by file and the four Traditional Chinese catalogues were identical):
    - The welcome screen and the wizard were in Traditional Chinese (glade and Python strings), with no Simplified Chinese.
    - Step 4 showed the timeline cards for two real disks.
    - Index build cancelled before any partition finished: no index kept, card "索引：尚未建立", Next refused for Differential. Cancelled after one partition: "索引：未完成（1/2）" and "繼續建立索引…"; the following differential saved the indexed partition as differences and the other in full (summary in plain words), the point restored with matching hashes, and "繼續建立索引…" finished the index.
    - Recovery point headers stayed visible and aligned in Restore, Verify and Image Explorer after resizing and rescanning.
    - Regression: Full → Differential → Full → Differential restored with matching hashes and Verify passed; a destination inside a backup set was refused; a late cancel was reported as cancelled with consistent text.
  - The last code commit `1a8d6286` (two display-only fixes: no space after the Step 7 "備份模式：" label, and the index build result on its own line under the batch row) was checked with the unit tests and host rendering only, not in the VM.
  - Not covered: a late cancel triggered from the GUI, mounting in Image Explorer, booting with zh_HK / zh_MO, keyboard navigation.
- **Release ISO (`v2.3.1`)**: built from the `2.7.0-seekzilla-v2.3.1` tag after this file was written; its checks are not recorded here.

- **Verified (`v2.3`, tag `2.7.0-seekzilla-v2.3` on `feature/seekable-index`)**:
  - Ubuntu 24.04 Noble Docker (`Python 3.12`): **341 / 341 tests passing** (incl. `test_backup_set.py` backup-set discovery / timeline / plan / incomplete-point / truncated-base / destination-inside-set / engine refusal tests built with the real `BackupManager` and fake `partclone`, `test_recovery_point_ui.py` Restore / Verify / Image Explorer panel tests that rebuild points through the real restore and verify pipelines, and the Step 4 / 5 / 7 card workflow tests), `ruff check --select F` 0 errors.
  - Three independent read-only reviews (logic layer, Backup UI, and a review of the fixes that fed about 30 existing backup layouts through the new rules) with reproduction experiments; every blocking / should-fix item they reported, except cloned-disk UUID matching (see Known limitations), was fixed with a regression test; in mutation checks (each fix removed in a scratch copy) the new tests failed for 26 of 27 mutants, the survivor being a redundant second Step 5 check that the destination plan also enforces.
  - Real GTK3 rendering of the real `rescuezilla.glade` + `Handler` under a private Xvfb display on the host (`1920×1080` and `1280×666`): Backup Step 4 cards (default, incomplete points, destination inside a set), Step 5 path preview, Restore Step 2 recovery point panel (including `[Incomplete]` points); checked for clipping at 720p.
- **Verified on a Live ISO built from commit `a9d15dd5` (integration-test build with SSH, booted in a VMware VM; real `partclone`, real GTK; the package files inside the ISO were compared file by file with the commit and are identical)**:
  - Full → Differential → second Full → second Differential into one backup-set folder; the second differential's manifest base was the second Full. All four points were restored out of order and each partition's content hash matched the state recorded at backup time; Verify passed for every point.
  - From the wizard: a real two-drive differential landed in each drive's `<set>/snapshots/<name>-diff` with the correct base, and a non-default recovery point chosen on Restore Step 2 was restored with matching hashes.
  - A backup into `snapshots/` cancelled midway was shown as incomplete and not used as the next differential base; a cancel that arrived after the last partition had finished was reported as cancelled (not as success); a destination inside a backup set, chosen directly or through a symbolic link, was refused on Step 4 and Step 5 and nothing was created; a copied set with different UUIDs was filtered out.
  - Recovery point panels (Restore / Verify / Image Explorer) at the Live ISO's `1280×800` screen: the selected row is visible (also after a rescan and after resizing the window), the Base column is not truncated, there is no horizontal scrollbar, Back / Next are fully visible.
  - A backup written by the ISO's older package was indexed (`.rzbhash` added, image files untouched), used as a differential base, and both points restored with matching hashes.
  - Known cosmetic issue: when the window is manually shrunk to `1024×600`, the default row of the Image Explorer panel is clipped by about 3 px at the bottom of the list.
  - Not covered: a late cancel triggered through the GUI, keyboard navigation inside the panels, a real power loss or cable pull, restoring a `v2.3` set root with upstream Rescuezilla / Clonezilla.
- **Release ISO (`v2.3`)**: built from the `2.7.0-seekzilla-v2.3` tag after this file was written; its checks are not recorded here.
- **Verified (`v2.2.2`, tag `2.7.0-seekzilla-v2.2.2`)**:
  - **Automated unit & integration suites**:
    - Ubuntu 24.04 Noble Docker (`Python 3.12`): **224 / 224 tests passing** (incl. `test_mount_local_path.py` rw-reuse/ro/different-device/subvol/dead-FUSE tests, real `parted`-decorated/truncated model & integer-size regression test, parallel `.rzidx` `.rzbhash` builder bit-for-bit & cancel tests, `Needs .rzbhash` discovery & `nvme0n1 <-> nvme1n1` swap veto, 3-vs-4 / 4-vs-3 / fs-change / drifted per-partition preview, Step 4 live build & folder-switch workflow, symlink/FIFO security tests, 57 `test_display_mode.py` tests, and all upstream tests), `ruff check --select F` 0 errors, `sh -n` 0 errors, `msgfmt -c` 0 errors, `xmllint` & `desktop-file-validate` clean.
    - **Real VMware Live ISO GTK3 Step 1→Step 5 E2E** (real Ubuntu 24.04 Live kernel, real `lsblk` + `parted` `ATA VMware Virtual S (scsi)` `CombinedDriveState`, real `ImageFolderQuery`, real unindexed 381 MB 2-drive v1.1 backups `v11-zstd-sda` + `v11-zstd-sdb` on `/mnt/backup`): verified Step 4 auto-discovered `v11-zstd (2/2 drives · Needs .rzbhash index)`, live in-app `Build Base Index (.rzbhash)...` built all 5 `.rzbhash` files with original split files 100% unmodified (mtime + SHA-256), auto-flipped dropdown to `2/2 drives · Ready` (`5 differential · 1 full`), and advanced to Step 5 proposing `-diff-seekzilla`.
    - Real GTK3 Xvfb Visual QA at **`1920×1020`** (1080p) and **`1280×666`** (720p): verified spacious existing-images table in Full mode and expanded multi-drive preview + `Build Base Index (.rzbhash)...` button in Differential mode.
    - Companion `SeekZilla Browser` (`rescuezilla-browser`): **217 / 217 tests passing** (incl. retroactive `.rzbhash` builder bit-for-bit cross-repo tests against `block_hash.py` & real VM `SeekZilla` Base backups, `ForkInteropTest`, and 16-thread concurrent `LayeredPartitionDevice` stress test), `ruff check --select F` 0 errors.
  - **Real VMware Workstation Live ISO v2.0 E2E (`Ubuntu 24.04 Noble`, real `partclone.vfat` / `partclone.btrfs` / `partclone.ntfs` / `partclone.restore` / `partclone.chkimg` / GTK3 / Openbox)**:
    - Live X11 boot verified auto-maximized `SeekZilla (Based on Rescuezilla)` (`1280×800`), Midnight Navy banner, icons, and GTK3 differential backup controls; GRUB boot screen verified via live QEMU framebuffer capture.
    - Disk 2 (`vfat` + `btrfs`) Full Base -> live V2 add/modify/delete mutations -> Differential backup (`494,511 B` = **`8.8%`** of `5,636,384 B` Base; Base folder verified 100% unmodified file-by-file mtime + SHA-256).
    - Real `VerifyManager` (`diff_synthesizer.py stream | partclone.chkimg`) PASSED on both partitions; negative 1-bit Base bit-rot test failed closed with exit `4` (`BaseCorruptionError`).
    - Real `diff_synthesizer.py stream | partclone.restore` onto fresh loopback devices passed `btrfs check --readonly` (`no error found`) and matched **100% file-by-file SHA-256** against V2 state (`sdb1` VFAT: 6 files; `sdb2` Btrfs: 7 files).
    - Real `diff_synthesizer.py merge` produced a standalone stock-compatible full image passing `cat | zstd -d | partclone.chkimg` on both partitions.
    - Real `partclone.ntfs` + `ntfs-3g` loopback E2E (Full Base -> V2 mutation -> Diff -> `partclone.chkimg` -> `partclone.restore`) matched **100% file-by-file SHA-256** against V2 state.
    - Host-side `SeekZilla Browser` opened real VM-produced Full Base (`0.002s–0.004s`), Differential (`0.002s–0.003s`, `[差異]` badge), and Merged (`0.001s–0.003s`) backups and recovered all files with **100% SHA-256 match** (V1 for Base, V2 for Diff & Merged).
  - **Prior v1.1 / v1.0 verified benchmarks & audits**:
    - Ubuntu 24.04 Noble (6-core Docker, 64 MiB ELF corpus): `libdeflate gzip -6` **727.3 MB/s** (**3.84×** vs `zlib1g`), `libzstd zstd -3` 4 MiB **1,745.6 MB/s** (**9.21×**).
    - Bare-metal 2-disk 2.271 TiB -> 1.153 TiB multi-disk audit: 0 bad frames across 496 sampled frames; all 8 browseable partitions opened in `0.000s–0.543s`; retroactive `block_hash.py build-from-image` tested read-only on real bare-metal NTFS split image (`0.052s`).
    - Clean no-SSH Release ISO verified: `filesystem.manifest` contains `0` `openssh-server`, ISO9660 Volume ID `SeekZilla`, `libdeflate0` & `libzstd1` preinstalled.
- **Not yet verified**: UEFI Secure Boot on physical firmware, stock Clonezilla `ocs-sr` restore (only `rescuezillapy` / `partclone.restore` / `partclone.chkimg` / stock `gzip -d` / `zstd -d` were tested), and manual mouse-click execution of an end-to-end GTK differential backup run.
