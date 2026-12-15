"""OPS steps around a cough, shared by the experiment modes."""

from pathlib import Path
from typing import Any

from tcm_control.devices import OpticalParticleSizer
from tcm_control.post_processing.ops_processing import (
    OPS_DIRNAME,
    plot_accumulated_ops_size_distribution,
    plot_ops_counts_in_time,
)
from tcm_utils.io_utils import wait_with_progress


def wait_for_ops_pre_run(
    ops_devices: list[OpticalParticleSizer],
    ops_inputs: dict[str, Any],
) -> None:
    """Make sure every OPS has recorded long enough for the pre-run window."""
    wait_with_progress(
        wait_s=ops_inputs["pre_run_s"] - min(
            ops.recording_s() for ops in ops_devices),
        label="Recording OPS before cough...",
    )
    for ops in ops_devices:
        ops.check_recording()


def save_ops_run_data(
    ops_devices: list[OpticalParticleSizer],
    ops_inputs: dict[str, Any],
    run_dir: Path,
) -> None:
    """Wait for the post-run window, then save and plot the OPS data of this run."""
    wait_with_progress(
        wait_s=ops_inputs["post_run_s"] - min(
            ops.since_trigger_s() for ops in ops_devices),
        label="Recording OPS after cough...",
    )
    # Save and plot each OPS's data around the trigger in the run's ops subfolder
    run_ops_dir = run_dir / OPS_DIRNAME
    run_ops_dir.mkdir(exist_ok=True)
    ops_paths = []
    for ops in ops_devices:
        prefix = ops.name.lower()
        ops_path = ops.extract_around_trigger(
            run_ops_dir / f"{prefix}.csv",
            ops_inputs["pre_run_s"], ops_inputs["post_run_s"])
        plot_accumulated_ops_size_distribution(
            ops_path, ops.corrected_bin_boundaries_um,
            output_path=run_ops_dir / f"{prefix}_accumulated.pdf",
            processing=ops_inputs["processing"],
            do_not_trust_above_um=ops_inputs["processing"]["do_not_trust_above_um"])
        ops_paths.append(ops_path)
    # Plot the total counts of all OPS units in time in one figure, in the run
    # folder itself (like size_distributions.pdf, made after the experiment)
    plot_ops_counts_in_time(ops_paths, output_dir=run_dir)
