"""Clean up temporary files that are left behind after an experiment."""

import shutil
from pathlib import Path

from tcm_control.logger import PENDING_CONSOLE_LOGS_DIRNAME
from tcm_utils.file_dialogs import find_repo_root
from tcm_utils.io_utils import prompt_yes_no


def remove_temporary_files(temp_dirs: list[Path]) -> None:
    """Ask once whether to delete the temporary folders that contain files."""
    # Show what is in each folder; run logs (.csv) may be worth keeping
    dirs_to_delete = []
    for temp_dir in temp_dirs:
        temp_files = [path for path in temp_dir.rglob("*") if path.is_file()]
        if temp_files:
            nr_csv = sum(path.suffix == ".csv" for path in temp_files)
            print(f"Found {len(temp_files)} temporary file(s), "
                  f"of which {nr_csv} .csv, in {temp_dir}")
            dirs_to_delete.append(temp_dir)

    # Nothing to ask when no temporary files were found
    if not dirs_to_delete:
        return

    # Deleting cannot be undone, so pressing ENTER keeps the files
    if not prompt_yes_no(
        "Delete all these temporary files? (press ENTER to keep, type 'y' to delete)",
        default=False,
    ):
        print("Temporary files kept.")
        return

    # A file that is still open elsewhere cannot be deleted on Windows
    for temp_dir in dirs_to_delete:
        try:
            shutil.rmtree(temp_dir)
            print(f"Deleted {temp_dir}")
        except OSError as exc:
            print(f"Warning: Could not delete all temporary files: {exc}. "
                  f"Close any program using them and delete {temp_dir} by hand.")


if __name__ == "__main__":
    # Clean up the temporary folders of this repository without an experiment
    repo_root = find_repo_root()
    remove_temporary_files(
        [repo_root / ".temp", repo_root / PENDING_CONSOLE_LOGS_DIRNAME])
