from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any

# This script assumes an editable install. Install once from repo root: `pip install -e .`

from tcm_control.devices.spraytec import AUDIT_FILENAME, EXPERIMENT_SPRAYTEC_SUBDIR
from tcm_utils.file_dialogs import pick_folder
from tcm_utils.io_utils import open_with_retry, prompt_input, prompt_yes_no


METADATA_GLOB = "*metadata.json"
# The Spraytec averages file is named after the experiment folder
AVERAGES_SUFFIX = "_averages.csv"
# Experiment folders are named YYMMDD_HHMMSS_<experiment name>
TIMESTAMP_PREFIX = re.compile(r"^\d{6}_\d{6}(_|$)")
INVALID_FOLDER_CHARS = re.compile(r"[<>:\"/\\|?*\x00]")


def is_valid_folder_name(name: str) -> tuple[bool, str | None]:
    """Validate folder name using conservative cross-platform rules."""
    if name == "":
        return False, "Folder name cannot be empty."
    if name in {".", ".."}:
        return False, "Folder name cannot be '.' or '..'."
    if INVALID_FOLDER_CHARS.search(name):
        return False, (
            "Folder name contains invalid characters. Avoid any of: "
            "<>:\"/\\|?*"
        )
    if name.endswith(" ") or name.endswith("."):
        return False, "Folder name cannot end with a space or dot."
    return True, None


def _replace_path_segment(path_text: str, old_name: str, new_name: str) -> str:
    """Replace one path segment name while preserving separators.

    Also replaces it in the file name of the Spraytec averages (<name>_averages.csv).
    """
    pattern = re.compile(
        rf"(^|[\\/]){re.escape(old_name)}"
        rf"(?=([\\/]|{re.escape(AVERAGES_SUFFIX)}$|$))")
    return pattern.sub(rf"\g<1>{new_name}", path_text)


def _find_string_occurrences(payload: Any, needle: str, prefix: str = "") -> list[str]:
    """Collect JSON paths where a string contains ``needle``."""
    hits: list[str] = []

    if isinstance(payload, dict):
        for key, value in payload.items():
            child_prefix = f"{prefix}.{key}" if prefix else str(key)
            hits.extend(_find_string_occurrences(value, needle, child_prefix))
        return hits

    if isinstance(payload, list):
        for idx, value in enumerate(payload):
            child_prefix = f"{prefix}[{idx}]"
            hits.extend(_find_string_occurrences(value, needle, child_prefix))
        return hits

    if isinstance(payload, str) and needle in payload:
        hits.append(prefix or "<root>")

    return hits


def update_metadata_known_fields(
        metadata_path: Path,
        *,
        old_folder_name: str,
        new_folder_name: str,
        experiment_name: str | None,
        update_experiment_name: bool,
) -> tuple[bool, list[str], int]:
    """Update the fields that always follow the folder name, and the Spraytec audit file.

    These are ``runtime.output_dir``, the Spraytec averages file and, with
    ``update_experiment_name``, ``configuration.experiment.name``. Returns whether
    the metadata changed, the other fields that still contain the old folder name,
    and the number of updated audit rows.
    """
    with metadata_path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)

    # Metadata from before the configuration/runtime layout has none of these fields
    configuration = payload.get("configuration") or {}
    runtime = payload.get("runtime") or {}
    changed = False

    # Output directory
    old_output_dir = runtime.get("output_dir")
    new_output_dir = old_output_dir
    if old_output_dir:
        new_output_dir = _replace_path_segment(
            old_output_dir, old_folder_name, new_folder_name)
        if new_output_dir != old_output_dir:
            runtime["output_dir"] = new_output_dir
            changed = True

    # Experiment name, which is the folder name without the timestamp
    experiment = configuration.get("experiment") or {}
    if (update_experiment_name and "name" in experiment
            and experiment["name"] != experiment_name):
        experiment["name"] = experiment_name
        changed = True

    # Spraytec averages file, which is renamed together with the folder
    spraytec = (runtime.get("devices") or {}).get("spraytec") or {}
    for section, key in (
        (spraytec, "averages_copy_path"),
        (spraytec.get("processing") or {}, "scatter_averages_csv"),
    ):
        if section.get(key):
            updated = _replace_path_segment(
                section[key], old_folder_name, new_folder_name)
            if updated != section[key]:
                section[key] = updated
                changed = True

    if changed:
        with metadata_path.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)

    # Spraytec audit file, which is in the same folder as the append file
    audit_rows = 0
    append_file_path = ((configuration.get("devices") or {}).get(
        "spraytec") or {}).get("append_file_path")
    if append_file_path and new_output_dir != old_output_dir:
        audit_rows = update_spraytec_audit(
            Path(append_file_path).parent / AUDIT_FILENAME,
            old_output_dir, new_output_dir)

    # Report any other fields with the old folder name
    updated_fields = {
        "runtime.output_dir",
        "configuration.experiment.name",
        "runtime.devices.spraytec.averages_copy_path",
        "runtime.devices.spraytec.processing.scatter_averages_csv",
    }
    other_hits = [hit for hit in _find_string_occurrences(payload, old_folder_name)
                  if hit not in updated_fields]

    return changed, other_hits, audit_rows


def update_spraytec_audit(audit_path: Path, old_dir: str, new_dir: str) -> int:
    """Update the paths of one experiment in the Spraytec audit file.

    The audit file is shared by all experiments, so only paths inside ``old_dir``
    are changed. Returns the number of updated rows.
    """
    if not audit_path.exists():
        print(f"WARNING: Spraytec audit file not found, so not updated: {audit_path}")
        return 0

    with open_with_retry(audit_path, "r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        fieldnames = reader.fieldnames
        rows = list(reader)

    updated_rows = 0
    for row in rows:
        row_changed = False
        for column in ("experiment_dir", "experiment_csv"):
            path_text = row.get(column) or ""
            # The separator prevents matching folders that only start with the same name
            if path_text == old_dir or path_text.startswith((old_dir + "\\", old_dir + "/")):
                row[column] = new_dir + path_text[len(old_dir):]
                row_changed = True
        updated_rows += row_changed

    if updated_rows > 0:
        with open_with_retry(audit_path, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    return updated_rows


def _replace_folder_name_in_payload_strings(
        payload: Any,
        *,
        old_folder_name: str,
        new_folder_name: str,
) -> tuple[Any, int]:
    """Recursively replace folder name in all string values."""
    if isinstance(payload, dict):
        total_replacements = 0
        updated_dict: dict[str, Any] = {}
        for key, value in payload.items():
            updated_value, replacements = _replace_folder_name_in_payload_strings(
                value,
                old_folder_name=old_folder_name,
                new_folder_name=new_folder_name,
            )
            updated_dict[key] = updated_value
            total_replacements += replacements
        return updated_dict, total_replacements

    if isinstance(payload, list):
        total_replacements = 0
        updated_list: list[Any] = []
        for value in payload:
            updated_value, replacements = _replace_folder_name_in_payload_strings(
                value,
                old_folder_name=old_folder_name,
                new_folder_name=new_folder_name,
            )
            updated_list.append(updated_value)
            total_replacements += replacements
        return updated_list, total_replacements

    if isinstance(payload, str):
        updated = _replace_path_segment(
            payload,
            old_name=old_folder_name,
            new_name=new_folder_name,
        )
        if updated != payload:
            return updated, 1

    return payload, 0


def update_additional_folder_references(
        metadata_path: Path,
        *,
        old_folder_name: str,
        new_folder_name: str,
) -> int:
    """Update all remaining folder-name references in one metadata JSON file."""
    with metadata_path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)

    updated_payload, replacements = _replace_folder_name_in_payload_strings(
        payload,
        old_folder_name=old_folder_name,
        new_folder_name=new_folder_name,
    )
    if replacements > 0:
        with metadata_path.open("w", encoding="utf-8") as fh:
            json.dump(updated_payload, fh, indent=2)

    return replacements


def main() -> int:
    selected = pick_folder(
        key="rename_experiment_folder_selected_dir",
        title="Select experiment folder to rename",
        start=Path(__file__).resolve().parent,
    )
    if not selected:
        print("No folder selected.")
        return 1

    source_folder = Path(selected).expanduser().resolve()
    if not source_folder.exists() or not source_folder.is_dir():
        raise FileNotFoundError(
            f"Selected folder does not exist: {source_folder}")

    suggested_name = source_folder.name
    while True:
        new_name = prompt_input(
            f"Enter new folder name [{suggested_name}]: ",
            value_type="string",
            allow_empty=True,
        )
        candidate_name = (
            suggested_name if new_name is None or str(
                new_name).strip() == "" else str(new_name).strip()
        )

        valid, message = is_valid_folder_name(candidate_name)
        if not valid:
            print(f"Invalid folder name: {message}")
            continue

        if candidate_name == source_folder.name:
            print("New folder name is the same as the current name. Nothing to do.")
            return 0

        target_folder = source_folder.with_name(candidate_name)
        if target_folder.exists():
            print(f"Target folder already exists: {target_folder}")
            continue

        break

    confirm = prompt_yes_no(
        (
            f"Rename folder '{source_folder.name}' to '{target_folder.name}' "
            "and update the metadata and Spraytec files? (press ENTER to rename, type 'n' to cancel)"
        ),
        default=True,
    )
    if not confirm:
        print("Cancelled by user.")
        return 1

    source_folder.rename(target_folder)
    print(f"Renamed folder:\n  from: {source_folder}\n  to:   {target_folder}")

    # Rename the Spraytec averages file, which is named after the folder
    averages_dir = target_folder / EXPERIMENT_SPRAYTEC_SUBDIR
    old_averages_path = averages_dir / f"{source_folder.name}{AVERAGES_SUFFIX}"
    if old_averages_path.exists():
        new_averages_path = averages_dir / f"{target_folder.name}{AVERAGES_SUFFIX}"
        old_averages_path.rename(new_averages_path)
        print(f"Renamed Spraytec averages file to {new_averages_path.name}")

    metadata_paths = sorted(target_folder.rglob(METADATA_GLOB))
    if not metadata_paths:
        print("No metadata JSON files found. Rename complete.")
        return 0

    changed_count = 0
    audit_row_count = 0
    experiment_name = TIMESTAMP_PREFIX.sub("", target_folder.name) or None
    unexpected_occurrences: dict[Path, list[str]] = {}

    for metadata_path in metadata_paths:
        changed, unexpected_hits, audit_rows = update_metadata_known_fields(
            metadata_path,
            old_folder_name=source_folder.name,
            new_folder_name=target_folder.name,
            experiment_name=experiment_name,
            # Experiments in subfolders (when renaming a series folder) keep their name
            update_experiment_name=metadata_path == target_folder / "metadata.json",
        )
        audit_row_count += audit_rows
        if changed:
            changed_count += 1
        if unexpected_hits:
            unexpected_occurrences[metadata_path] = unexpected_hits

    print(
        f"Checked {len(metadata_paths)} metadata JSON file(s); "
        f"updated {changed_count} file(s)."
    )
    print(f"Updated {audit_row_count} row(s) in the Spraytec audit file.")

    if unexpected_occurrences:
        print("Found old folder name in additional JSON fields:")
        for path, json_paths in unexpected_occurrences.items():
            locations = ", ".join(json_paths)
            print(f"  - {path}: {locations}")

        update_additional = prompt_yes_no(
            (
                "Also update these additional JSON field references now? "
                "(press ENTER to update, type 'n' to skip)"
            ),
            default=True,
        )
        if update_additional:
            updated_files = 0
            updated_references = 0
            for metadata_path in unexpected_occurrences:
                replacements = update_additional_folder_references(
                    metadata_path,
                    old_folder_name=source_folder.name,
                    new_folder_name=target_folder.name,
                )
                if replacements > 0:
                    updated_files += 1
                    updated_references += replacements

            print(
                "Updated additional references in "
                f"{updated_files} metadata JSON file(s) "
                f"({updated_references} replacement(s))."
            )
        else:
            print("Skipped updating additional JSON references.")
    else:
        print("No other references to the old folder name found.")

    # Final confirmation that the new folder name still passes validation.
    valid, message = is_valid_folder_name(target_folder.name)
    if valid:
        print(f"Final folder name validation passed: '{target_folder.name}'")
    else:
        print(f"Final folder name validation warning: {message}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
