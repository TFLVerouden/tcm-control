"""User prompt and input helpers for experiment runs."""

from pathlib import Path
from typing import Optional, TYPE_CHECKING

from tcm_control.devices.vertical_stage import DEFAULT_POLL_INTERVAL_S, DEFAULT_TIMEOUT_S, DEFAULT_TOLERANCE_MM
from tcm_utils.io_utils import prompt_input, wait_for_enter, wait_with_progress

if TYPE_CHECKING:
    from tcm_control.devices.vertical_stage import VerticalStage


def ask_start_confirmation(experiment_name: Optional[str],
                           confirm_before_starting_run: bool = True) -> None:
    """Ask the user to confirm experiment start (only Ctrl+C cancels)."""
    if not confirm_before_starting_run:
        return
    if experiment_name:
        prompt = (f"Press ENTER to start experiment \"{experiment_name}\" "
                  "or press Ctrl+C to cancel...")
    else:
        prompt = "Press ENTER to start the experiment or press Ctrl+C to cancel..."
    wait_for_enter(prompt)


def wait_or_confirm_next_run(
    *,
    next_run_number: int,
    nr_runs: int,
    multi_run_interval_s: float,
    confirm_before_starting_next_run: bool,
) -> None:
    """Handle optional inter-run waiting and user confirmation prompts."""
    if multi_run_interval_s > 0:
        wait_with_progress(
            float(multi_run_interval_s),
            label=f"Waiting before starting run {next_run_number}/{nr_runs}",
        )

    if confirm_before_starting_next_run:
        wait_for_enter(
            f"Press ENTER to continue with run {next_run_number}/{nr_runs} "
            "or press Ctrl+C to cancel..."
        )


def ask_user_for_comments(comments_path: Path) -> str:
    """Show the comments typed so far, ask for more and append them.

    The comments file is created at the start of the experiment, so it can be
    edited in a text editor during the measurement. The new comments are
    appended to the file as it is on disk when ENTER is pressed. Returns the
    full contents of the file.
    """
    # Show what was already typed into the file during the experiment
    # ("utf-8-sig" also reads files that Windows Notepad saved with a BOM)
    existing = comments_path.read_text(encoding="utf-8-sig").strip()
    if existing:
        print(f"\nComments so far in {comments_path.name}:")
        print(existing)

    # Ask for further comments. An editor that saves the file after this
    # would overwrite the appended text, so ask to save it before answering.
    extra = wait_for_enter(
        f"Save {comments_path.name} if you edited it, then type any further "
        "comments and press ENTER, or press ENTER to skip...")

    # Append on a new line, after whatever the file holds now
    if extra:
        current = comments_path.read_text(encoding="utf-8-sig")
        with open(comments_path, "a", encoding="utf-8") as f:
            if current and not current.endswith("\n"):
                f.write("\n")
            f.write(extra + "\n")
        print(f"Comments saved to {comments_path}")

    return comments_path.read_text(encoding="utf-8-sig").strip()


def set_spraytec_pos(
    lift: "VerticalStage",
    x_ruler_zero_mm: float,
    y_ruler_zero_mm: float,
    z_lift_zero_mm: float,
    x_ruler_mm: Optional[float] = None,
    y_ruler_mm: Optional[float] = None,
    spraytec_target_z_mm: Optional[float] = None,
    tolerance_mm: float = DEFAULT_TOLERANCE_MM,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
) -> tuple[float, float, float, float, float, float, float]:
    """Return Spraytec x/y/z relative to the trachea exit.

        x = x_ruler_zero - x_ruler   (the x ruler runs in the opposite direction)
        y = y_ruler - y_ruler_zero
        z = z_lift - z_lift_zero   (z_lift is the lift height)

    If the x/y ruler readings are not provided, the user is asked to read them
    off the cough machine stage rulers. If Spraytec z is not provided, the user
    is asked for the target height in mm and the lift is moved automatically.
    """
    if x_ruler_mm is None or y_ruler_mm is None:
        # Ask user to read only missing x/y values from the physical stages.
        print("Set the cough machine stage to the desired position and read off the x/y values")
        if x_ruler_mm is None:
            x_ruler_mm = prompt_input(
                "Type x from the cough machine stage ruler (along-airflow) in mm and press ENTER...",
                value_type="float",
                min_value=0.0,
                max_value=1000.0,
            )
        if y_ruler_mm is None:
            y_ruler_mm = prompt_input(
                "Type y from the cough machine stage ruler (cross-airflow) in mm and press ENTER...",
                value_type="float",
                min_value=2.0,
                max_value=200.0,
            )

    if spraytec_target_z_mm is None:
        print("Choose the Spraytec measurement height z; the lift will be moved automatically")
        spraytec_target_z_mm = prompt_input(
            "Type the target Spraytec height z in mm and press ENTER...",
            value_type="float",
        )

    # Move the lift to z_lift = z + z_lift_zero and read back the reached height
    spraytec_z_mm, z_lift_mm = lift.set_spraytec_height(
        spraytec_target_z_mm,
        z_lift_zero_mm=z_lift_zero_mm,
        tolerance_mm=tolerance_mm,
        timeout_s=timeout_s,
        poll_interval_s=poll_interval_s,
    )
    if spraytec_z_mm is None or z_lift_mm is None:
        raise RuntimeError("Failed to set Spraytec z position.")

    # Convert the ruler readings to positions relative to the trachea exit
    spraytec_x_mm = x_ruler_zero_mm - x_ruler_mm
    spraytec_y_mm = y_ruler_mm - y_ruler_zero_mm
    return (
        spraytec_x_mm,
        spraytec_y_mm,
        spraytec_z_mm,
        x_ruler_mm,
        y_ruler_mm,
        spraytec_target_z_mm,
        z_lift_mm,
    )
