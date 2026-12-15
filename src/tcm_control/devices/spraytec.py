from __future__ import annotations

"""Parse, cache, and export Spraytec measurements from append files.

This module handles four main tasks:
1) Resolve and optionally archive the rolling Spraytec append file.
2) Parse append-file rows into logical measurement blocks.
3) Persist parsing state in an audit CSV for idempotent processing.
4) Save per-measurement CSV files to a local redundancy folder and
    optionally copy them into an experiment folder.
"""

import argparse
import csv
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from tcm_utils.io_utils import (
    pick_file,
    make_minimal_progress_bar,
    open_with_retry,
    prompt_yes_no,
    wait_for_enter,
)
from tcm_utils.time_utils import timestamp_str
from pathlib import Path

from tcm_control.logger import create_labeled_csv_filename


# =============================================================================
# Constants
# =============================================================================

# File and folder names used beside the append file.
AUDIT_FILENAME = "spraytec_parsing_audit.csv"
REDUNDANCY_DIRNAME = "spraytec_individual_measurements"
ARCHIVE_DIRNAME = "archive"
AVERAGES_DIRNAME = "averages"   # where the Spraytec software exports scatter averages
EXPERIMENT_SPRAYTEC_SUBDIR = "spraytec"
SPRAYTEC_APPEND_FILE = "SPRAYTEC_APPEND_FILE.txt"
DEFAULT_APPEND_MAX_FILE_SIZE_BYTES = 500 * 1024 * 1024
SMEA_WARNING_SIZE_BYTES = 100_000_000

# Spraytec software cannot handle experiment directory names longer than this.
SPRAYTEC_MAX_DIR_NAME_LENGTH = 24

# Warn when the laser intensity is more than this many percentage points below
# any previously logged measurement.
LASER_INTENSITY_DROP_THRESHOLD = 0.5
LASER_INTENSITY_LOG = Path(__file__).resolve().parents[3] / \
    ".config" / "spraytec_laser_intensity.csv"
LASER_INTENSITY_COLUMNS = ["datetime", "laser_intensity_percent"]


def log_laser_intensity(start_time: str, intensity: float,
                        log_path: Path = LASER_INTENSITY_LOG) -> None:
    """Append the intensity to the (untracked) log and warn on a drop.

    Each CSV row holds the experiment start time and the intensity (%).
    """
    is_new = not log_path.exists()
    previous: list[tuple[str, float]] = []
    if not is_new:
        with open_with_retry(log_path, newline="", encoding="utf-8") as f:
            previous = [(row["datetime"], float(row["laser_intensity_percent"]))
                        for row in csv.DictReader(f)]

    # Only the most recent measurement that is too far above this one
    for prev_time, prev_value in reversed(previous):
        if intensity < prev_value - LASER_INTENSITY_DROP_THRESHOLD:
            print(
                f"WARNING: Spraytec laser intensity {intensity}% is more than "
                f"{LASER_INTENSITY_DROP_THRESHOLD}% below the {prev_value}% "
                f"measured for experiment started at {prev_time}."
            )
            break

    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open_with_retry(log_path, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if is_new:
            writer.writerow(LASER_INTENSITY_COLUMNS)
        writer.writerow([start_time, intensity])


def warn_if_experiment_dir_name_too_long(
        start_time: str,
        experiment_name: str) -> None:
    """Warn when the resulting folder name exceeds Spraytec's name limit."""
    dir_name = f"{start_time}_{experiment_name}"
    if len(dir_name) <= SPRAYTEC_MAX_DIR_NAME_LENGTH:
        return

    truncated_name = dir_name[:SPRAYTEC_MAX_DIR_NAME_LENGTH]
    print(
        f"WARNING: Experiment directory name '{dir_name}' is "
        f"{len(dir_name)} characters long, exceeding the "
        f"{SPRAYTEC_MAX_DIR_NAME_LENGTH}-character limit supported by the "
        "Spraytec software. When entering the folder name in Spraytec, use "
        f"this truncated version instead: '{truncated_name}'"
    )


class Spraytec:
    """Stateful Spraytec helper storing append parsing and export configuration."""

    def __init__(
        self,
        append_file_path: str | Path | None = None,
        experiment_dir: str | Path | None = None,
        max_append_file_size_bytes: int = DEFAULT_APPEND_MAX_FILE_SIZE_BYTES,
        offer_archive_if_large: bool = True,
    ):
        # Persist default workflow inputs so subsequent method calls can omit
        # repeated arguments (append file path, output directory, archive policy).
        self.append_file_path = (
            Path(append_file_path) if append_file_path is not None else None
        )
        self.experiment_dir = (
            Path(experiment_dir).resolve() if experiment_dir is not None else None
        )
        self.max_append_file_size_bytes = max_append_file_size_bytes
        self.offer_archive_if_large = offer_archive_if_large

        # Runtime state populated by listing/saving operations.
        # These fields allow callers to inspect outcomes after each step.
        self.audit_path: Path | None = None
        self.last_listed_runs: list[dict[str, str]] = []
        self.ssop_copy_path: Path | None = None
        self.smea_copy_path: Path | None = None
        self.averages_source_path: Path | None = None
        self.averages_copy_path: Path | None = None

    def metadata(self) -> dict:
        """Return the append-file handling settings used by this helper."""
        return {
            "settings": {
                "max_append_file_size_bytes": self.max_append_file_size_bytes,
                "offer_archive_if_large": self.offer_archive_if_large,
            },
            "ssop_copy_path": self.ssop_copy_path,
            "smea_copy_path": self.smea_copy_path,
            "averages_source_path": self.averages_source_path,
            "averages_copy_path": self.averages_copy_path,
        }

    def save_averages(
        self,
        start_time: str,
        append_file_path: str | Path | None = None,
    ) -> Path | None:
        """Let the user export the scatter-data averages, and copy them as CSV.

        The Spraytec software averages the scattering of each run between its
        trigger marks and fits a size distribution to it. The user exports these
        averages as text into the ``averages`` folder beside the append file. The
        newest .txt file saved there after the experiment started is copied to
        ``<experiment>/spraytec/<experiment name>_averages.csv`` (as UTF-8). Returns
        the copy, or None when the user skips this step.
        """
        if self.experiment_dir is None:
            raise ValueError(
                "An experiment directory is required to save the Spraytec averages.")

        # ------------------------------------------------------------
        # 1. Ask the user to average and export in the Spraytec software
        # ------------------------------------------------------------
        append_path = self.resolve_append_file_path(append_file_path)
        averages_dir = append_path.parent / AVERAGES_DIRNAME
        averages_dir.mkdir(parents=True, exist_ok=True)
        print(
            "\nAverage the scattering data in the Spraytec software:\n"
            "- Open the most recent .psh in the current .smea file.\n"
            "- Click \"Edit\" > \"Advanced Average...\", and in the dialogue box select "
            "\"All\", \"Average between Marks or Timed Intervals\", \"Average scatter "
            "data\" and tick \"Concentration-weighted average\".\n"
            "- Then select \"Average between trigger marks\" and click \"Finish\".\n"
            "- Export these averages using \"File\" > \"Export...\".\n"
            "- In the dialogue, select \"Text\" and \"All\", and press \"OK\" (in the "
            "\"Configure...\" dialogue, all parameters should already be added).\n"
            f"- Save the data to {averages_dir}"
        )

        # ------------------------------------------------------------
        # 2. Find the export: a .txt file saved after the experiment started
        # ------------------------------------------------------------
        start_dt = _parse_start_time(start_time)
        while True:
            wait_for_enter("Press ENTER to confirm the averages are saved "
                           "or press Ctrl+C to cancel...")
            new_files = sorted(
                (path for path in averages_dir.glob("*.txt")
                 if start_dt is None
                 or datetime.fromtimestamp(path.stat().st_mtime) > start_dt),
                key=lambda path: path.stat().st_mtime)
            if new_files:
                break
            print(f"No .txt file was saved in {averages_dir} after the experiment "
                  "started.")
            if not prompt_yes_no(
                    'Press ENTER to look again or type "n" to skip the averages '
                    '(the Spraytec processing then leaves out the scatter-averaged '
                    'results)...', default=True):
                return None
        source = new_files[-1]
        if len(new_files) > 1:
            print(f"WARNING: {len(new_files)} .txt files were saved in {averages_dir} "
                  f"after the experiment started; using the newest, {source.name}.")

        # ------------------------------------------------------------
        # 3. Copy it as a UTF-8 CSV into the experiment's spraytec folder
        # ------------------------------------------------------------
        # The export is already comma-separated, but in the Windows encoding (the
        # micro sign in '%N < 10µ' would otherwise be a broken character)
        destination_dir = self.experiment_dir / EXPERIMENT_SPRAYTEC_SUBDIR
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = destination_dir / f"{self.experiment_dir.name}_averages.csv"
        if destination.exists():
            raise FileExistsError(
                f"Spraytec averages file already exists: {destination}")
        destination.write_text(source.read_text(encoding="cp1252"), encoding="utf-8")
        self.averages_source_path = source
        self.averages_copy_path = destination
        print(f"Spraytec averages {source.name} copied to {destination}")
        return destination

    def copy_reference_file(
        self, file_path: str | Path | None, *, file_type: Literal["ssop", "smea"]
    ) -> Path:
        """Select and copy a Spraytec reference file, returning its source path."""
        if self.experiment_dir is None:
            raise ValueError(
                "An experiment directory is required to copy Spraytec files.")
        if not file_path:
            file_path = pick_file(
                key=f"spraytec_{file_type}_file",
                title=f"Select Spraytec {file_type.upper()} file",
                filetypes=[
                    (f"{file_type.upper()} files", f"*.{file_type}"),
                    ("All files", "*.*"),
                ],
            )
            if file_path is None:
                raise ValueError(
                    f"No Spraytec {file_type.upper()} file selected.")

        source = Path(file_path).resolve()
        if not source.is_file():
            raise FileNotFoundError(
                f"Spraytec {file_type.upper()} file not found: {source}")
        destination_dir = self.experiment_dir / EXPERIMENT_SPRAYTEC_SUBDIR
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = destination_dir / source.name
        if destination.exists():
            raise FileExistsError(
                f"Spraytec destination file already exists: {destination}")

        if file_type == "smea":
            size = source.stat().st_size
            if size > SMEA_WARNING_SIZE_BYTES:
                print(
                    f"WARNING: Spraytec SMEA file is large ({size / 1_000_000:.1f} MB); copying may take some time.")
            with source.open("rb") as src, destination.open("xb") as dst:
                with make_minimal_progress_bar(
                    total=size, label="Copying Spraytec SMEA", unit_label="bytes"
                ) as progress:
                    while chunk := src.read(1024 * 1024):
                        dst.write(chunk)
                        progress.update(len(chunk))
            shutil.copystat(source, destination)
            self.smea_copy_path = destination
        else:
            shutil.copy2(source, destination)
            self.ssop_copy_path = destination
        print(f"Spraytec {file_type.upper()} file copied to {destination}")
        return source

    def resolve_append_file_path(
        self,
        append_file_path: str | Path | None = None,
    ) -> Path:
        """Resolve and store append-file path for subsequent operations."""
        # Prefer explicit argument when provided, otherwise fall back to the
        # instance default configured at construction time.
        candidate = (
            append_file_path if append_file_path is not None else self.append_file_path
        )

        # If no path is supplied, ask the user to pick the current Spraytec append file.
        if candidate is None:
            selected_path = pick_file(
                key="spraytec_append_file",
                title="Select Spraytec append file",
                filetypes=[
                    ("Text files", "*.txt"),
                    ("CSV files", "*.csv"),
                    ("All files", "*.*"),
                ],
            )
            if selected_path is None:
                raise ValueError("No Spraytec append file selected.")
            resolved_path = Path(selected_path)
        else:
            # Normalize any string/Path-like input to a Path instance.
            resolved_path = Path(candidate)

        # Fail early when the configured file does not exist.
        if not resolved_path.exists():
            raise FileNotFoundError(
                f"Spraytec append file not found: {resolved_path}"
            )

        self.append_file_path = resolved_path
        return resolved_path

    def archive_append_file(self, append_file_path: str | Path | None = None) -> Path:
        """Archive append file and create a fresh empty append file."""
        # Resolve source file and ensure the archive target folder exists.
        append_path = self.resolve_append_file_path(append_file_path)
        archive_dir = append_path.parent / ARCHIVE_DIRNAME
        archive_dir.mkdir(parents=True, exist_ok=True)

        # Prefix the original filename with an archive timestamp, avoiding collisions.
        archived_name = f"archived_{timestamp_str()}_{append_path.name}"
        archive_target = _next_available_path(archive_dir / archived_name)
        shutil.move(str(append_path), str(archive_target))

        new_append_path = append_path.parent / SPRAYTEC_APPEND_FILE
        with open(new_append_path, "w", encoding="utf-8", newline=""):
            pass

        self.append_file_path = new_append_path
        return archive_target

    def list_runs(self, append_file_path: str | Path | None = None) -> list[dict[str, str]]:
        """Refresh audit rows and store latest list/audit path in instance state."""
        append_path = self.resolve_append_file_path(append_file_path)
        _header, blocks = _build_blocks(append_path)

        audit_path = append_path.parent / AUDIT_FILENAME
        previous_rows = _load_audit_rows(audit_path)

        rows: list[dict[str, str]] = []
        for block in blocks:
            previous = previous_rows.get(block.block_id)
            rows.append(_block_to_audit_row(block, previous=previous))

        _write_audit_rows(audit_path, rows)

        self.last_listed_runs = rows
        self.audit_path = audit_path
        return rows

    def save_data(
        self,
        append_file_path: str | Path | None = None,
        experiment_dir: str | Path | None = None,
        start_time: str | None = None,
        debug: bool = False,
        max_append_file_size_bytes: int | None = None,
        offer_archive_if_large: bool | None = None,
        ask_retry_on_permission_error: bool = True,
        min_rows_per_block: int = 1,
        run_dirs: list[Path] | None = None,
    ) -> Path:
        """Extract new measurements and update stored audit state.

        When ``ask_retry_on_permission_error`` is True, this method catches
        ``PermissionError`` (for example when the Spraytec append file is still
        locked by the exporter), prompts the user to retry, and loops until
        success or user cancellation.

        If run_dirs is provided, match new measurements chronologically to the
        runs only when their counts agree; otherwise save them as unmatched.
        """
        # Step 1: Resolve effective append file and update per-call overrides.
        resolved_append_path = self.resolve_append_file_path(append_file_path)
        print(
            f"Gathering Spraytec data from append file: {resolved_append_path}")
        if experiment_dir is not None:
            self.experiment_dir = Path(experiment_dir).resolve()

        if max_append_file_size_bytes is not None:
            self.max_append_file_size_bytes = max_append_file_size_bytes
        if offer_archive_if_large is not None:
            self.offer_archive_if_large = offer_archive_if_large

        # Step 2: Run extraction in a retry loop to handle temporary file locks.
        default_audit_path = resolved_append_path.parent / AUDIT_FILENAME
        while True:
            try:
                # 2a) Resolve file size/archive policy and parse append blocks.
                append_path = resolved_append_path
                append_file_size_bytes = append_path.stat().st_size
                should_offer_archive = (
                    self.offer_archive_if_large
                    and self.max_append_file_size_bytes > 0
                    and append_file_size_bytes > self.max_append_file_size_bytes
                )

                # Reading a large append file takes a while, before any progress shows
                print(f"Spraytec: reading the append file "
                      f"({append_file_size_bytes / 1_000_000:.1f} MB)...")
                header_row, blocks = _build_blocks(append_path)
                print(f"Spraytec: found {len(blocks)} measurement(s) in the append file.")
                blocks = _apply_min_rows_filter(
                    blocks=blocks,
                    min_rows_per_block=max(1, int(min_rows_per_block)),
                    debug=debug,
                )

                # 2b) Prepare audit/cache/output paths and optional start-time filter.
                audit_path = append_path.parent / AUDIT_FILENAME
                redundancy_dir = append_path.parent / REDUNDANCY_DIRNAME
                audit_file_created = not audit_path.exists()
                previous_rows = _load_audit_rows(audit_path)

                start_dt = _parse_start_time(start_time)
                experiment_path = (
                    self.experiment_dir / EXPERIMENT_SPRAYTEC_SUBDIR
                    if self.experiment_dir is not None
                    else None
                )
                if experiment_path is not None and run_dirs is None:
                    experiment_path.mkdir(parents=True, exist_ok=True)

                # Assign a complete batch by measurement time, never by file order
                # TODO: Check whether this works, otherwise simplify to match file order
                run_paths_by_block: dict[str, Path] = {}
                if run_dirs is not None:
                    if self.experiment_dir is None:
                        raise ValueError(
                            "An experiment directory is required to assign Spraytec runs.")
                    eligible = [
                        block for block in blocks
                        if start_dt is None or (
                            block.timestamp_dt is not None and block.timestamp_dt > start_dt
                        )
                    ]
                    previously_copied = any(
                        previous_rows.get(block.block_id, {}).get(
                            "copied_to_experiment") == "1"
                        for block in eligible
                    )
                    times = [block.timestamp_dt for block in eligible]
                    if (len(eligible) == len(run_dirs) and not previously_copied
                            and None not in times and len(set(times)) == len(times)):
                        ordered = sorted(
                            eligible, key=lambda block: block.timestamp_dt or datetime.min)
                        run_paths_by_block = {
                            block.block_id: Path(run_dir).resolve(
                            ) / EXPERIMENT_SPRAYTEC_SUBDIR
                            for block, run_dir in zip(ordered, run_dirs)
                        }
                        # Show which measurement goes to which run
                        for block, run_dir in zip(ordered, run_dirs):
                            print(f"Spraytec: measurement of {block.timestamp_raw} "
                                  f"({len(block.rows)} samples) -> {Path(run_dir).name}")
                    else:
                        print(
                            f"WARNING: Cannot match {len(eligible)} Spraytec measurement(s) "
                            f"to {len(run_dirs)} run(s) unambiguously; new measurements "
                            "will be saved in spraytec_unmatched."
                        )

                # 2c) Initialize counters/state for per-block processing.
                audit_rows: list[dict[str, str]] = []
                extracted_count = 0
                copied_count = 0
                older_unprocessed_count = 0
                first_experiment_csv: Path | None = None
                first_experiment_timestamp: str | None = None
                first_experiment_row: dict[str, str] | None = None

                # Count historical blocks that are before start time and still uncopied.
                for block in blocks:
                    if start_dt is None or block.timestamp_dt is None:
                        continue
                    if block.timestamp_dt <= start_dt:
                        previous = previous_rows.get(block.block_id)
                        copied = previous is not None and previous.get(
                            "copied_to_experiment") == "1"
                        if not copied:
                            older_unprocessed_count += 1

                # 2d) Process all blocks and persist/copy only new measurements.
                with make_minimal_progress_bar(
                    total=len(blocks),
                    label="Spraytec: saving new measurements",
                    unit_label="blocks",
                ) as pbar:
                    for block in blocks:
                        previous = previous_rows.get(block.block_id)
                        row = _block_to_audit_row(block, previous=previous)

                        is_after_start = (
                            start_dt is None
                            or (block.timestamp_dt is not None and block.timestamp_dt > start_dt)
                        )
                        already_copied = row.get("copied_to_experiment") == "1"

                        if is_after_start and not already_copied:
                            # Always save parsed measurement in local redundancy cache first.
                            redundancy_dir.mkdir(parents=True, exist_ok=True)
                            timestamp_label = timestamp_str(
                                block.timestamp_dt,
                                include_us=True,
                            )
                            local_filename = f"spraytec_{timestamp_label}.csv"
                            local_path = _next_available_path(
                                redundancy_dir / local_filename)

                            _write_block_csv(
                                block, local_path, fallback_header=header_row)
                            extracted_count += 1

                            row["cached_saved"] = "1"
                            row["cached_csv"] = str(local_path)

                            # Use the matched run folder or a single unmatched folder
                            target_path = experiment_path
                            if run_dirs is not None:
                                assert self.experiment_dir is not None
                                target_path = run_paths_by_block.get(
                                    block.block_id, self.experiment_dir / "spraytec_unmatched"
                                )
                            should_copy_to_experiment = target_path is not None
                            if should_copy_to_experiment:
                                assert target_path is not None
                                target_path.mkdir(parents=True, exist_ok=True)
                                next_copy_index = copied_count + 1

                                # If this becomes a multi-file batch, rename first copied file to
                                # label 1 so copied files are consistently numbered 1..N.
                                if (
                                    next_copy_index == 2
                                    and run_dirs is None
                                    and first_experiment_csv is not None
                                    and first_experiment_timestamp is not None
                                    and first_experiment_row is not None
                                ):
                                    first_labeled_filename = create_labeled_csv_filename(
                                        prefix="spraytec",
                                        label=1,
                                        timestamp=first_experiment_timestamp,
                                    )
                                    first_labeled_path = _next_available_path(
                                        target_path / first_labeled_filename
                                    )
                                    first_experiment_csv.rename(
                                        first_labeled_path)
                                    first_experiment_csv = first_labeled_path
                                    first_experiment_row["experiment_csv"] = str(
                                        first_labeled_path
                                    )

                                label = next_copy_index if run_dirs is None and next_copy_index > 1 else None
                                experiment_filename = create_labeled_csv_filename(
                                    prefix="spraytec",
                                    label=label,
                                    timestamp=timestamp_label,
                                )
                                experiment_csv = _next_available_path(
                                    target_path / experiment_filename
                                )
                                shutil.copy2(local_path, experiment_csv)
                                copied_count += 1

                                row["copied_to_experiment"] = "1"
                                row["experiment_dir"] = str(target_path)
                                row["experiment_csv"] = str(experiment_csv)
                                row["copied_at"] = datetime.now().isoformat(
                                    timespec="seconds"
                                )

                                # Keep first copied file state for potential retroactive label.
                                if copied_count == 1:
                                    first_experiment_csv = experiment_csv
                                    first_experiment_timestamp = timestamp_label
                                    first_experiment_row = row

                        audit_rows.append(row)
                        pbar.update(1)

                # 2e) Persist audit and print run summary.
                _write_audit_rows(audit_path, audit_rows)

                if audit_file_created:
                    print(f"Spraytec: created new audit file at {audit_path}")

                if older_unprocessed_count > 0:
                    print(
                        "Spraytec warning: "
                        f"{older_unprocessed_count} measurement(s) before start time are still unprocessed."
                    )

                if not debug:
                    if experiment_path is None:
                        print(
                            f"Spraytec: extracted {extracted_count} file(s) to {redundancy_dir}."
                        )
                    elif run_dirs is None:
                        print(
                            f"Spraytec: extracted {extracted_count} file(s) to {redundancy_dir}; "
                            f"copied {copied_count} to {experiment_path}."
                        )
                    else:
                        print(
                            f"Spraytec: extracted {extracted_count} file(s) to {redundancy_dir}; "
                            f"copied {copied_count} to run or unmatched folders."
                        )
                else:
                    print(
                        "Spraytec debug: "
                        f"detected={len(blocks)}, extracted={extracted_count}, copied={copied_count}, "
                        f"audit={audit_path}"
                    )

                # 2f) Optionally archive oversized append files after successful processing.
                if should_offer_archive:
                    max_size_mb = self.max_append_file_size_bytes / \
                        (1024 * 1024)
                    current_size_mb = append_file_size_bytes / (1024 * 1024)
                    archive_now = prompt_yes_no(
                        "Spraytec append file is large "
                        f"({current_size_mb:.1f} MB > {max_size_mb:.1f} MB). "
                        'Press ENTER to archive it now or type "n" to keep it...',
                        default=True,
                    )
                    if archive_now:
                        archived_path = self.archive_append_file(append_path)
                        print(
                            f"Spraytec: append file archived to {archived_path}")

                break
            except PermissionError as err:
                if not ask_retry_on_permission_error:
                    raise

                print(
                    "Spraytec append file is currently in use; "
                    "wait for Spraytec to finish exporting, then retry."
                )
                if debug:
                    print(f"Spraytec debug: {err}")

                retry_now = prompt_yes_no(
                    'Press ENTER to retry parsing the Spraytec append file '
                    'or type "n" to skip saving...',
                    default=True,
                )
                if retry_now:
                    continue

                print(
                    "Spraytec save skipped; export manually from Spraytec software"
                )
                self.audit_path = default_audit_path
                return default_audit_path

        self.audit_path = audit_path

        return audit_path


@dataclass
class SpraytecBlock:
    """Container for one parsed measurement block in the append file."""
    measurement_idx: int
    block_id: str
    start_line: int
    end_line: int
    timestamp_raw: str
    timestamp_dt: datetime | None
    lot_value: str
    header_mode: str
    header_row: list[str]
    rows: list[list[str]]


# =============================================================================
# Helpers used by append parsing/saving
# =============================================================================


def _row_is_header(row: list[str]) -> bool:
    """Detect the canonical Spraytec data header row."""
    if len(row) < 2:
        return False
    return row[0].strip() == "Date-Time" and row[1].strip() == "Material"


def _parse_spraytec_datetime(value: str) -> datetime | None:
    """Parse a Spraytec timestamp field, returning None for non-data rows."""
    clean_value = value.strip()
    if not clean_value:
        return None

    dt_formats = (
        "%d %b %Y %H:%M:%S.%f",
        "%d %b %Y %H:%M:%S",
    )
    for dt_format in dt_formats:
        try:
            return datetime.strptime(clean_value, dt_format)
        except ValueError:
            continue
    return None


def _parse_start_time(value: str | int | float | None) -> datetime | None:
    """Parse the run start time across accepted formats."""
    if value is None:
        return None

    clean_value = str(value).strip()
    if not clean_value:
        return None

    formats = (
        "%y%m%d_%H%M%S",
        "%Y%m%d_%H%M%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%d %b %Y %H:%M:%S.%f",
        "%d %b %Y %H:%M:%S",
    )
    for dt_format in formats:
        try:
            return datetime.strptime(clean_value, dt_format)
        except ValueError:
            continue

    raise ValueError(
        "Unsupported start_time format. Use yyMMdd_HHmmss, YYYYmmdd_HHMMSS, "
        "YYYY-mm-dd HH:MM:SS, or Spraytec datetime format."
    )


def _parse_lot_value(value: str) -> float | None:
    """Convert the Lot Value column to float when possible."""
    clean_value = value.strip()
    if not clean_value or clean_value == "---":
        return None
    try:
        return float(clean_value)
    except ValueError:
        return None


def _measurement_id(start_line: int, timestamp_raw: str, lot_value: str) -> str:
    """Build a stable block identifier used by the audit CSV."""
    return f"L{start_line}|T{timestamp_raw.strip()}|V{lot_value.strip()}"


def _apply_min_rows_filter(
    blocks: list[SpraytecBlock],
    min_rows_per_block: int,
    debug: bool = False,
) -> list[SpraytecBlock]:
    """Optionally drop short blocks after explicit user confirmation."""
    if min_rows_per_block <= 1:
        return blocks

    short_blocks = [block for block in blocks if len(
        block.rows) < min_rows_per_block]
    if not short_blocks:
        return blocks

    should_reject = prompt_yes_no(
        "Spraytec: found "
        f"{len(short_blocks)} block(s) with fewer than {min_rows_per_block} row(s). "
        'Press ENTER to reject these short outputs or type "n" to keep them...',
        default=True,
    )
    if not should_reject:
        return blocks

    kept_blocks = [block for block in blocks if len(
        block.rows) >= min_rows_per_block]
    for idx, block in enumerate(kept_blocks, start=1):
        block.measurement_idx = idx

    if debug:
        print(
            "Spraytec debug: rejected "
            f"{len(short_blocks)} short block(s) with min_rows_per_block={min_rows_per_block}."
        )

    return kept_blocks
# =============================================================================
# Append parsing + audit persistence helpers
# =============================================================================


def _next_available_path(path: Path) -> Path:
    """Return path or first free suffixed variant (_2, _3, ...)."""
    if not path.exists():
        return path

    stem = path.stem
    suffix = path.suffix
    parent = path.parent

    counter = 2
    while True:
        candidate = parent / f"{stem}_{counter}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def _load_audit_rows(audit_path: Path) -> dict[str, dict[str, str]]:
    """Load existing audit rows keyed by block_id."""
    if not audit_path.exists():
        return {}

    with open_with_retry(audit_path, "r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = [row for row in reader if row.get("block_id")]
    return {row["block_id"]: row for row in rows}


def _write_audit_rows(audit_path: Path, rows: list[dict[str, str]]) -> None:
    """Rewrite the full audit CSV with a fixed schema."""
    fieldnames = [
        "block_id",
        "measurement_idx",
        "start_line",
        "end_line",
        "timestamp_raw",
        "timestamp_iso",
        "lot_value",
        "header_mode",
        "rows_count",
        "cached_saved",
        "cached_csv",
        "copied_to_experiment",
        "experiment_dir",
        "experiment_csv",
        "copied_at",
    ]

    with open_with_retry(audit_path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def _write_block_csv(block: SpraytecBlock, file_path: Path, fallback_header: list[str]) -> None:
    """Write one parsed measurement block to CSV."""
    # Prefer the block-specific header, but fall back to the top header if needed.
    header_row = block.header_row or fallback_header
    with open(file_path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header_row)
        writer.writerows(block.rows)


def _block_to_audit_row(
        block: SpraytecBlock,
        previous: dict[str, str] | None = None,
) -> dict[str, str]:
    """Map a parsed block to one audit row, preserving prior status fields."""
    # Initialize deterministic block metadata and empty processing status values.
    row = {
        "block_id": block.block_id,
        "measurement_idx": str(block.measurement_idx),
        "start_line": str(block.start_line),
        "end_line": str(block.end_line),
        "timestamp_raw": block.timestamp_raw,
        "timestamp_iso": block.timestamp_dt.isoformat() if block.timestamp_dt is not None else "",
        "lot_value": block.lot_value,
        "header_mode": block.header_mode,
        "rows_count": str(len(block.rows)),
        "cached_saved": "0",
        "cached_csv": "",
        "copied_to_experiment": "0",
        "experiment_dir": "",
        "experiment_csv": "",
        "copied_at": "",
    }

    # Carry over prior processing state to make repeated runs idempotent.
    if previous is not None:
        row["cached_saved"] = previous.get("cached_saved", row["cached_saved"])
        row["cached_csv"] = previous.get("cached_csv", row["cached_csv"])
        row["copied_to_experiment"] = previous.get(
            "copied_to_experiment", row["copied_to_experiment"]
        )
        row["experiment_dir"] = previous.get(
            "experiment_dir", row["experiment_dir"])
        row["experiment_csv"] = previous.get(
            "experiment_csv", row["experiment_csv"])
        row["copied_at"] = previous.get("copied_at", row["copied_at"])

    return row


def _build_blocks(append_path: Path) -> tuple[list[str], list[SpraytecBlock]]:
    """Parse append file into measurement blocks and return (header, blocks)."""
    # top_header: first explicit data header encountered in the file.
    # active_header: most recently seen header, used for following rows.
    # lot_value_col: optional index of "Lot Value" when present.
    top_header: list[str] | None = None
    active_header: list[str] | None = None
    lot_value_col: int | None = None

    blocks: list[SpraytecBlock] = []
    current_block: SpraytecBlock | None = None

    should_start_after_header = False
    previous_lot_value: float | None = None

    # Read the append file row-by-row to detect boundaries between measurements.
    with open(append_path, "r", encoding="utf-8", errors="replace", newline="") as handle:
        reader = csv.reader(handle)
        for line_no, row in enumerate(reader, start=1):
            if not row:
                continue

            # Header rows reset per-section parsing state.
            if _row_is_header(row):
                if top_header is None:
                    top_header = row
                active_header = row
                should_start_after_header = True
                previous_lot_value = None
                try:
                    lot_value_col = active_header.index("Lot Value")
                except ValueError:
                    lot_value_col = None
                continue

            if active_header is None:
                continue

            # Only rows with a parseable timestamp are considered data rows.
            timestamp_raw = row[0].strip() if row else ""
            timestamp_dt = _parse_spraytec_datetime(timestamp_raw)
            if timestamp_dt is None:
                continue

            lot_value = ""
            if lot_value_col is not None and lot_value_col < len(row):
                lot_value = row[lot_value_col].strip()
            lot_numeric = _parse_lot_value(lot_value)

            starts_new_block = False
            header_mode = "inherited"

            # Start a new block when:
            # 1) we have no current block yet,
            # 2) a fresh header was seen,
            # 3) lot value increases (fallback split heuristic).
            if current_block is None:
                starts_new_block = True
                header_mode = "explicit" if should_start_after_header else "inherited"
            elif should_start_after_header:
                starts_new_block = True
                header_mode = "explicit"
            elif (
                    lot_numeric is not None
                    and previous_lot_value is not None
                    and lot_numeric > previous_lot_value
            ):
                starts_new_block = True
                header_mode = "lot-increase"

            if starts_new_block:
                if current_block is not None:
                    blocks.append(current_block)

                block_id = _measurement_id(line_no, timestamp_raw, lot_value)
                current_block = SpraytecBlock(
                    measurement_idx=len(blocks) + 1,
                    block_id=block_id,
                    start_line=line_no,
                    end_line=line_no,
                    timestamp_raw=timestamp_raw,
                    timestamp_dt=timestamp_dt,
                    lot_value=lot_value,
                    header_mode=header_mode,
                    header_row=active_header,
                    rows=[],
                )

            if current_block is None:
                continue

            current_block.rows.append(row)
            current_block.end_line = line_no
            should_start_after_header = False

            if lot_numeric is not None:
                previous_lot_value = lot_numeric

    if current_block is not None:
        blocks.append(current_block)

    if top_header is None:
        raise ValueError("Could not find Spraytec header row in append file.")

    return top_header, blocks


if __name__ == "__main__":
    # Manual test of save_data(): run on a copy of the append file in a temp
    # folder so the real audit file and redundancy folder are left untouched.
    parser = argparse.ArgumentParser(
        description="Run Spraytec.save_data() on a copy of an append file in a temp folder."
    )
    parser.add_argument(
        "append_file",
        nargs="?",
        default=None,
        help="Path to Spraytec append file. If omitted, file dialog opens.",
    )
    args = parser.parse_args()

    spraytec = Spraytec()
    source_path = spraytec.resolve_append_file_path(args.append_file)

    temp_dir = Path(tempfile.mkdtemp(prefix="spraytec_save_data_test_"))
    temp_append_path = temp_dir / source_path.name
    shutil.copy2(source_path, temp_append_path)

    audit_path = spraytec.save_data(
        append_file_path=temp_append_path,
        experiment_dir=temp_dir / "experiment",
        offer_archive_if_large=False,
    )
    print(f"Test output folder: {temp_dir}")
    print(f"Audit file: {audit_path}")
