"""Post-process a finished experiment again, with other processing settings.

Set the values below, run this file and select the experiment folder. The settings
replace those in the configuration in metadata.json, and the plots that are made after
an experiment (see section 6 of cough.py) are made again and replace the old ones. The
measured data and the copy of the config TOML are not changed.
"""

import json
from pathlib import Path

from tcm_control.initialise_config import OPSProcessing, SpraytecProcessing
from tcm_control.logger import write_run_metadata
from tcm_control.post_processing.metadata_summary_plots import (
    plot_film_height_contact_angle,
    plot_temperature_humidity,
)
from tcm_control.post_processing.ops_processing import (
    format_ops_name,
    plot_accumulated_ops_size_distribution,
    plot_experiment_ops_counts,
    plot_experiment_ops_size_distributions,
    plot_experiment_size_distributions,
    read_ops_edges,
)
from tcm_control.post_processing.spraytec_processing import (
    OWN_AVERAGES_DIRNAME,
    process_spraytec_experiment,
)
from tcm_utils.file_dialogs import pick_folder
from tcm_utils.io_utils import export_all_pdfs_to_pngs_in_directory

# ------------------------------------------------------------------------------
# Settings: the same as [devices.spraytec.processing] and [devices.ops.processing]
# in the config. Times are in seconds
# ------------------------------------------------------------------------------

# Spraytec samples that see the spray: obscuration (filter_obsc plots and medians)
# and volume concentration (filter_cv plots) above these values
SPRAYTEC_OBSCURATION_THRESHOLD_PERCENT = 0.02
SPRAYTEC_CV_THRESHOLD_PPM = 0.4

# Spraytec samples with a good fit: residual below this value (filter_res plots)
SPRAYTEC_RESIDUAL_THRESHOLD_PERCENT = 5.0

# Time range of the Spraytec samples in our own averages, relative to the trigger
# (negative is before it). None: no limit
SPRAYTEC_TIME_RANGE_START_S = None
SPRAYTEC_TIME_RANGE_END_S = None

# First and last part of each Spraytec measurement, for the pre- and post-cough
# values, and the number of standard deviations above the pre-cough mean at which
# the cough arrives
SPRAYTEC_PRE_COUGH_WINDOW_S = 0.5
SPRAYTEC_POST_COUGH_WINDOW_S = 0.5
SPRAYTEC_ARRIVAL_NR_STD = 5.0

# Time range of the OPS samples (1 s each, at the time they end) in the size
# distributions, relative to the trigger. None: no limit
OPS_TIME_RANGE_START_S = None
OPS_TIME_RANGE_END_S = None

# Sizes (in micrometres) above the bin edge closest to this value are greyed out in
# the OPS plots; they are still counted
OPS_DO_NOT_TRUST_ABOVE_UM = 4.0


if __name__ == "__main__":
    # --------------------------------------------------------------------------
    # 1. Select the experiment and read its metadata
    # --------------------------------------------------------------------------
    experiment_dir = pick_folder(key="reprocess_experiment_dir",
                                 title="Select experiment folder to process again")
    if experiment_dir is None:
        raise SystemExit("No experiment folder selected.")
    experiment_dir = Path(experiment_dir)
    metadata_path = experiment_dir / "metadata.json"
    if not metadata_path.exists():
        raise SystemExit(f"No metadata.json in {experiment_dir}. Select the folder of "
                         "one experiment (with run folders in it).")
    with metadata_path.open(encoding="utf-8") as file:
        metadata = json.load(file)

    # Only process the instruments that were used
    has_spraytec = bool(list(experiment_dir.glob("*/spraytec/*.csv")))
    has_ops = bool(metadata["runtime"]["devices"].get("ops"))

    # --------------------------------------------------------------------------
    # 2. Replace the processing settings in the metadata
    # --------------------------------------------------------------------------
    # Checked in the same way as the config. The processing functions below read the
    # settings from metadata.json
    new_settings = {}
    if has_spraytec:
        new_settings["spraytec"] = SpraytecProcessing(
            obscuration_threshold_percent=SPRAYTEC_OBSCURATION_THRESHOLD_PERCENT,
            cv_threshold_ppm=SPRAYTEC_CV_THRESHOLD_PPM,
            residual_threshold_percent=SPRAYTEC_RESIDUAL_THRESHOLD_PERCENT,
            time_range_start_s=SPRAYTEC_TIME_RANGE_START_S,
            time_range_end_s=SPRAYTEC_TIME_RANGE_END_S,
            pre_cough_window_s=SPRAYTEC_PRE_COUGH_WINDOW_S,
            post_cough_window_s=SPRAYTEC_POST_COUGH_WINDOW_S,
            arrival_nr_std=SPRAYTEC_ARRIVAL_NR_STD).model_dump()
    if has_ops:
        new_settings["ops"] = OPSProcessing(
            time_range_start_s=OPS_TIME_RANGE_START_S,
            time_range_end_s=OPS_TIME_RANGE_END_S,
            do_not_trust_above_um=OPS_DO_NOT_TRUST_ABOVE_UM).model_dump()

    for device, settings in new_settings.items():
        device_config = metadata["configuration"]["devices"][device]
        # Experiments from before 15 December 2026 have no processing settings yet
        old_settings = device_config.get("processing", {})
        for key, value in settings.items():
            print(f"{device} {key}: {old_settings.get(key, 'not stored')} -> {value}")
        device_config["processing"] = settings
    write_run_metadata(experiment_dir, metadata,
                       title="Metadata with new processing settings")

    # --------------------------------------------------------------------------
    # 3. Make the plots again, in the same order as after an experiment
    # --------------------------------------------------------------------------
    # Keep this the same as section 6 of cough.py when plots are added there
    plot_temperature_humidity(experiment_dir)
    if metadata["configuration"]["experiment"]["mode"] == "film":
        plot_film_height_contact_angle(experiment_dir)

    saved = []
    if has_spraytec:
        saved += process_spraytec_experiment(experiment_dir)

    if has_ops:
        # The zero measurement of each OPS and its accumulated distribution of each run
        # are plotted during the experiment, but also depend on these settings
        trust_limit = new_settings["ops"]["do_not_trust_above_um"]
        for name, edges in read_ops_edges(metadata).items():
            # There is no zero measurement if it was already done earlier that day
            zero_csv = experiment_dir / "ops" / f"{name}_zero.csv"
            if zero_csv.exists():
                plot_accumulated_ops_size_distribution(
                    zero_csv, edges, output_path=zero_csv.with_suffix(".pdf"),
                    title=f"{format_ops_name(name)} zero measurement",
                    do_not_trust_above_um=trust_limit)
            for ops_csv in experiment_dir.glob(f"*/ops/{name}.csv"):
                plot_accumulated_ops_size_distribution(
                    ops_csv, edges, output_path=ops_csv.with_name(
                        f"{name}_accumulated.pdf"),
                    processing=new_settings["ops"], do_not_trust_above_um=trust_limit)
        plot_experiment_size_distributions(experiment_dir)
        plot_experiment_ops_counts(experiment_dir)
        plot_experiment_ops_size_distributions(experiment_dir)

    # --------------------------------------------------------------------------
    # 4. Remove old plots that were not made again, and update the PNGs
    # --------------------------------------------------------------------------
    # With other settings, a selection of samples can be empty (for example no sample
    # above the threshold). Its average is then not plotted, and the old plot with the
    # old settings would be left behind. The plots of the average of the Spraytec
    # software (_scatter) do not depend on the settings, so they always stay
    if has_spraytec:
        for pdf_path in experiment_dir.glob(
                f"**/{OWN_AVERAGES_DIRNAME}/**/spraytec_*.pdf"):
            is_scatter_average = pdf_path.stem.removesuffix(
                "_log").endswith("_scatter")
            if not is_scatter_average and pdf_path.resolve() not in saved:
                pdf_path.unlink()
                (pdf_path.parent / "plot_pngs" /
                 f"{pdf_path.stem}.png").unlink(missing_ok=True)
                print(f"Removed old plot without samples: {pdf_path}")

    export_all_pdfs_to_pngs_in_directory(experiment_dir)
    print(f"Experiment processed again: {experiment_dir}")
