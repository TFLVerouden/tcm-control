"""Main experiment runner for the Twente Cough Machine."""

import time
from pathlib import Path
from typing import Optional

from tcm_control.devices import CoughMachine, VerticalStage, Spraytec, Camera, SyringePump, OpticalParticleSizer
from tcm_control.devices.ops import resolve_ip_address, OPS_RECORDING_S_PER_RUN
from tcm_control.devices.syringe_pump import (
    EXPECTED_PRIMING_VOLUME_ML,
    enter_syringe_content,
    log_syringe_change,
    read_syringe_content,
)
from tcm_control.devices.spraytec import warn_if_experiment_dir_name_too_long, log_laser_intensity
from tcm_control import logger
from tcm_control.initialise_config import load_experiment_config, ops_positions, resolve_tube_cleaning
from tcm_control.interrupt_handling import (
    reset_interrupt_cleanup_state,
    set_active_output_dir,
    set_active_pump,
    set_active_tcm,
)

from tcm_control.post_processing.metadata_summary_plots import (
    plot_film_height_contact_angle,
    plot_temperature_humidity,
)
from tcm_control.post_processing.run_log_processing import plot_run_log, plot_cough_machine_timing
from tcm_control.post_processing.ops_processing import (
    format_ops_name,
    plot_accumulated_ops_size_distribution,
    plot_experiment_ops_counts,
    plot_experiment_ops_size_distributions,
    plot_experiment_size_distributions,
)
from tcm_control.post_processing.spraytec_processing import process_spraytec_experiment
from tcm_control.post_processing.temporary_files import remove_temporary_files
from tcm_control.imaging import layer_preview, take_snapshot
from tcm_control.liquid_film import (
    make_liquid_film,
    measure_plate_height,
    record_film_measurement,
)
from tcm_control.ops_recording import save_ops_run_data, wait_for_ops_pre_run
from tcm_control.clean_tubes import clean_tubes
from tcm_control.clean_channel import clean_channel
from tcm_control.user_input import (
    ask_start_confirmation,
    ask_user_for_comments,
    set_spraytec_pos,
    wait_or_confirm_next_run,
)
from tcm_utils.file_dialogs import ensure_directory_path, find_repo_root
from tcm_utils.io_utils import (
    prompt_input,
    prompt_yes_no,
    wait_for_enter,
    wait_with_progress,
    beep,
    export_all_pdfs_to_pngs_in_directory,
)
from tcm_utils.time_utils import timestamp_str
from tcm_utils.io_utils import countdown_beep


def cough(config_path: Path | str | None = None) -> Optional[Path]:
    """Run a full experiment using a TOML configuration.

    Args:
        config_path: Optional TOML path. If omitted, a file picker opens.

    Returns:
        The experiment output directory path, or None when saving is disabled.
    """
    # --------------------------------------------------------------------------
    # 0) Set up logging and interrupt handling
    # --------------------------------------------------------------------------

    # Set up logger to write all terminal prints to a file when saving is
    # enabled, start in temporary location until experiment folder is created
    console_log = logger.ConsoleLogCapture(
        logger.create_pending_console_log_path())

    # Reset interrupt state for a fresh run and clear stale references.
    reset_interrupt_cleanup_state()
    set_active_tcm(None)
    set_active_pump(None)
    set_active_output_dir(None)

    print("Starting cough machine experiment, "
          "press Ctrl+C at any time to abort and safely exit")

    # --------------------------------------------------------------------------
    # 1) Load and validate config file & variables
    # --------------------------------------------------------------------------

    # Load the experiment config from the TOML file and validate it
    config = load_experiment_config(config_path)

    # Cache the selected mode for the central match/case branch below
    experiment_mode = config["experiment"]["mode"]
    save_data = config["experiment"]["save_data"]

    # Camera images go to this folder when data saving is disabled
    temp_dir = find_repo_root() / ".temp"

    record_droplet_size_spraytec = config["devices"]["spraytec"]["enabled"]
    record_droplet_size_ops = config["devices"]["ops"]["enabled"]
    if record_droplet_size_ops and not save_data:
        raise ValueError(
            "OPS recording requires an experiment output directory.")

    fan_speed = config["run"]["fan_speed_during_experiment"]

    # Cleaning settings
    cleaning_inputs = config["run"]["clean_channel"]
    wetting_inputs = cleaning_inputs["wetting"]
    burst_inputs = cleaning_inputs["air_bursts"]
    drying_inputs = cleaning_inputs["drying"]
    # Without confirmation, skip the cleaning check window too, so nothing pauses
    confirm_clean = cleaning_inputs["confirm_clean"]

    # --------------------------------------------------------------------------
    # 2) Make connection to cough machine
    # --------------------------------------------------------------------------

    # Initialise cough machine
    cough_inputs = config["run"]
    tcm = CoughMachine(debug=cough_inputs["debug_mode"])

    # Set the fan speed for the experiment (by default off, to prevent extra airflow)
    print(
        f"Setting electronics box fan speed to {fan_speed:g} during experiment")
    tcm.set_fan_speed(fan_speed)

    # Register device so interrupt cleanup can stop it
    set_active_tcm(tcm)

    # --------------------------------------------------------------------------
    # 3) Set up experiment directory and logging
    # --------------------------------------------------------------------------

    if save_data:
        # Resolve and validate the root folder where this experiment run will be stored
        series_directory = ensure_directory_path(
            config["experiment"]["series_directory"],
            key="tcm_series_directory",
            title="Select series directory",
            start=Path(__file__).resolve().parent,
        )
        if series_directory is None:
            raise SystemExit("No series directory selected.")

        latest_experiment_name = logger.latest_experiment_display_name(
            series_directory)
        experiment_prompt = "Type an experiment name"
        if latest_experiment_name is not None:
            experiment_prompt = (
                "Type an experiment name "
                f"(latest in series: {latest_experiment_name})"
            )
    else:
        # If data is not being saved, we don't need a series directory or name
        series_directory = None
        experiment_prompt = ""
        print("Data saving disabled via config setting experiment.save_data=false.")

    if save_data:
        experiment_name = config["experiment"]["name"]
        if experiment_name is None:
            prompt = experiment_prompt or "Type an experiment name"
            experiment_name = prompt_input(
                f"{prompt} and press ENTER, or press ENTER to skip...",
                value_type="string",
                allow_empty=True,
            )
    else:
        experiment_name = None
    config["experiment"]["name"] = experiment_name

    # Capture run start timestamp once and reuse it across artifacts and metadata
    time_start = timestamp_str()

    # Record the ambient conditions at launch, so they belong to time_start
    temperature_start, humidity_start = tcm.read_temperature_humidity(
        show_reading=True,
    )

    output_dir: Optional[Path] = None
    console_log_path: Optional[Path] = None
    comments_path: Optional[Path] = None
    if save_data:
        assert series_directory is not None
        assert console_log is not None
        if record_droplet_size_spraytec and experiment_name is not None:
            # Warn (but proceed) if Spraytec won't be able to display the full name
            warn_if_experiment_dir_name_too_long(time_start, experiment_name)
        # Create output directory for this experiment.
        output_dir = logger.create_experiment_dir(
            series_directory, experiment_name, start_time=time_start)
        logger.copy_experiment_config(
            experiment_dir=output_dir,
            config_path=config["experiment"]["config_file_path"],
        )
        # Register folder globally so Ctrl+C cleanup can optionally remove it
        set_active_output_dir(output_dir)

        # Move the temp console log into the experiment folder now that it exists
        console_log_path = console_log.relocate(
            logger.create_console_log_path(output_dir))
        print(f"Session console log file: {console_log_path}")

        # Create the comments file now, so comments can be typed into it
        # during the measurement (they are shown and added to at the end)
        comments_path = logger.create_comments_file(output_dir)

    else:
        # No output directory exists in non-saving mode
        set_active_output_dir(None)

    # Devices must be available to cleanup even if setup fails
    ops_devices: list[OpticalParticleSizer] = []
    pump = None
    camera = None
    vertical_stage = None
    spraytec_windows_clean: Optional[bool] = None
    ops_zero_measurement_this_round: dict[str, bool] = {}
    film_tubes_cleaned: Optional[bool] = (
        False if experiment_mode == "film" else None)
    piv_nebuliser_flushed: Optional[bool] = (
        False if experiment_mode == "piv" else None)

    # Enter the main experiment try/finally block to ensure cleanup occurs even if an error occurs
    try:

        # Persist an initial metadata snapshot in case experiment is interrupted
        if output_dir is not None:
            logger.write_run_metadata(
                output_dir, logger.build_run_metadata(
                    config, time_start=time_start, output_dir=output_dir, tcm=tcm,
                    temperature_start=temperature_start, humidity_start=humidity_start,
                    spraytec_windows_clean=spraytec_windows_clean,
                    ops_zero_measurement_this_round=ops_zero_measurement_this_round,
                    film_tubes_cleaned=film_tubes_cleaned,
                    piv_nebuliser_flushed=piv_nebuliser_flushed),
                title="Initial run metadata snapshot",)

        # ----------------------------------------------------------------------
        # 4) Set up external device connections
        # ----------------------------------------------------------------------

        # Film and PIV use the camera to image the channel in every run
        if experiment_mode in ["film", "piv"]:
            # The camera output directory is changed to the current run below
            camera_inputs = config["devices"]["camera"]
            camera_output_dir = output_dir
            if not save_data:
                camera_output_dir = temp_dir
            camera = Camera(exposure_us=camera_inputs["camera_exposure_us"],
                            output_dir=camera_output_dir,
                            roi=camera_inputs["roi"],
                            flip=camera_inputs["flip"],
                            gain_db=camera_inputs["camera_gain_db"])
            camera.open()
            # Record any camera values clamped to device limits
            camera_inputs["camera_exposure_us"] = camera.exposure_us
            camera_inputs["camera_gain_db"] = camera.gain_db

        # Connect to syringe pump in film and droplet modes
        clean_tubes_first = False
        if experiment_mode in ["film", "droplet"]:
            syringe_inputs = config["devices"]["syringe_pump"]
            pump = SyringePump(syringe_inputs["syringe_vendor_code"],
                               syringe_inputs["syringe_volume_mL"],
                               syringe_inputs["syringe_diameter_mm"],
                               syringe_inputs["syringe_gang"],
                               syringe_inputs["syringe_force_percent"])
            set_active_pump(pump)

            # The syringe content is estimated from the syringe log, which the
            # pump driver updates with every assignment. Without a log yet, ask
            # for the content; otherwise ask whether the syringe was refilled
            syringe_content_ml = read_syringe_content()
            if syringe_content_ml is None:
                syringe_content_ml = enter_syringe_content()
            else:
                refill_ml = prompt_input(
                    "Type how much was refilled in mL and press ENTER, or press "
                    "ENTER to continue without refilling (estimated syringe content: "
                    f"{syringe_content_ml:.2f} mL)...",
                    value_type="float", allow_empty=True)
                if refill_ml:
                    syringe_content_ml = log_syringe_change(refill_ml, "refill")

        # Film mode: one syringe check for the whole experiment
        if experiment_mode == "film":
            # Ask now whether to clean the tubes (that happens before the first
            # run, below), so the check includes its volume
            clean_tubes_first = config["film"]["clean_tubes"]["repetitions"] > 0 and prompt_yes_no(
                'Press ENTER to clean the tubes before starting the experiment '
                'or type "n" to skip...',
                default=True)
            if clean_tubes_first:
                # Resolve tube-cleaning settings only when cleaning is selected
                config["film"]["clean_tubes"] = resolve_tube_cleaning(
                    config["film"]["clean_tubes"])

            # Volume needed: each run infuses (priming plus layer) and withdraws
            # part of it again; the last run needs its full infusion before its
            # withdrawal. Tube cleaning infuses its layer once (its repetitions
            # withdraw and infuse the same volume)
            layer_inputs = config["film"]["layer"]
            nr_film_runs = cough_inputs["nr_runs"] + \
                (1 if cough_inputs["test_run"] else 0)
            priming_ml = (EXPECTED_PRIMING_VOLUME_ML
                          if config["film"]["prime_until_detected"] else 0.0)
            run_infusion_ml = priming_ml + layer_inputs["infuse_volume_ml"]
            run_use_ml = run_infusion_ml - layer_inputs["withdraw_volume_ml"]
            cleaning_ml = (config["film"]["clean_tubes"]["volume_ml_layer"]
                           if clean_tubes_first else 0.0)
            needed_ml = cleaning_ml + \
                (nr_film_runs - 1) * run_use_ml + run_infusion_ml
            print(f"This experiment needs about {needed_ml:.2f} mL: {nr_film_runs} "
                  f"run(s) using {run_use_ml:.2f} mL each (with {priming_ml:g} mL "
                  f"priming), the last one {run_infusion_ml:.2f} mL before its "
                  f"withdrawal, and {cleaning_ml:g} mL for tube cleaning")
            if syringe_content_ml < needed_ml:
                print(f"WARNING: The estimated syringe content ({syringe_content_ml:.2f} mL) "
                      "is less than needed.")
            wait_for_enter(
                f"Press ENTER to confirm the syringe holds more than {needed_ml:.2f} mL "
                f"(estimated: {syringe_content_ml:.2f} mL) or press Ctrl+C to cancel..."
            )

        # Set up Spraytec and position if enabled
        vertical_stage = None
        spraytec = None
        spraytec_x_mm = spraytec_y_mm = spraytec_z_mm = None
        z_lift_mm = spraytec_laser_intensity = None
        if record_droplet_size_spraytec:
            spraytec_inputs = config["devices"]["spraytec"]
            spraytec_geometry = config["geometry"]["spraytec"]
            # Vertical stage is only needed when Spraytec measurements are enabled.
            vertical_stage = VerticalStage()
            spraytec_x_mm, spraytec_y_mm, spraytec_z_mm, x_ruler_mm, y_ruler_mm, spraytec_target_z_mm, z_lift_mm = set_spraytec_pos(
                vertical_stage,
                spraytec_geometry["x_ruler_zero_mm"],
                spraytec_geometry["y_ruler_zero_mm"],
                spraytec_geometry["z_lift_zero_mm"],
                x_ruler_mm=spraytec_geometry["position"]["x_ruler_mm"],
                y_ruler_mm=spraytec_geometry["position"]["y_ruler_mm"],
                spraytec_target_z_mm=spraytec_geometry["position"]["spraytec_target_z_mm"],
            )
            # Persist resolved/manual stage inputs for traceability in metadata.
            spraytec_geometry["position"]["x_ruler_mm"] = x_ruler_mm
            spraytec_geometry["position"]["y_ruler_mm"] = y_ruler_mm
            spraytec_geometry["position"]["spraytec_target_z_mm"] = spraytec_target_z_mm

            spraytec = Spraytec(
                append_file_path=spraytec_inputs["append_file_path"],
                experiment_dir=output_dir,
            )

            spraytec_inputs["append_file_path"] = spraytec.resolve_append_file_path(
                spraytec_inputs["append_file_path"]
            )

            print("Spraytec measurement volume position (x, y, z) in mm: ",
                  round(spraytec_x_mm, 1), round(spraytec_y_mm, 1),
                  round(spraytec_z_mm, 1))
            print(
                f"Spraytec append file: {spraytec_inputs['append_file_path']}")

            if output_dir is not None:
                spraytec_inputs["ssop_file_path"] = spraytec.copy_reference_file(
                    spraytec_inputs["ssop_file_path"], file_type="ssop")

        # Connect to every OPS listed in geometry.ops (position_ops1, ...)
        ops_inputs = config["devices"]["ops"]
        if record_droplet_size_ops:
            assert ops_inputs is not None
            # The OPS stop recording after max_recording_s, so check that this
            # covers OPS_RECORDING_S_PER_RUN for every run (test run included)
            nr_recorded_runs = cough_inputs["nr_runs"] + (
                1 if experiment_mode == "film" and cough_inputs["test_run"] else 0)
            expected_recording_s = nr_recorded_runs * OPS_RECORDING_S_PER_RUN
            if ops_inputs["max_recording_s"] < expected_recording_s:
                print(f"WARNING: [devices.ops] max_recording_s is "
                      f"{ops_inputs['max_recording_s']} s, but {nr_recorded_runs} "
                      f"run(s) of about {OPS_RECORDING_S_PER_RUN / 60:g} min need "
                      f"{expected_recording_s} s. The OPS may stop recording before "
                      "the last run.")
                wait_for_enter("Press ENTER to continue anyway or press Ctrl+C to "
                               "cancel and raise max_recording_s...")

            ops_geometry = config["geometry"]["ops"]
            for ops_name, ops_position in ops_positions(ops_geometry).items():
                # Settings are shared; only the name, IP and position differ
                ops_devices.append(OpticalParticleSizer(
                    bin_boundaries_um=ops_inputs["bin_boundaries_um"],
                    alarm_threshold=ops_inputs["alarm_threshold"],
                    max_recording_s=ops_inputs["max_recording_s"],
                    refractive_index_real=ops_inputs["refractive_index_real"],
                    refractive_index_imaginary=ops_inputs["refractive_index_imaginary"],
                    shape_correction_factor=ops_inputs["shape_correction_factor"],
                    name=ops_name,
                    ip=resolve_ip_address(ops_name),
                ))
                # Ask for the position when the config leaves it empty
                ops_geometry[f"position_{ops_name.lower()}"] = ops_position or prompt_input(
                    f"Type a description of the {ops_name} position and press ENTER...",
                    value_type="string"
                )

        # Record every OPS continuously from here on, then zero-measure each
        # one in turn (a single zero filter is moved between devices).
        # This is done before the Spraytec SOP is started, so the SOP does
        # not sit waiting for a trigger during the zero measurements.
        ops_dir: Optional[Path] = None
        if ops_devices:
            assert output_dir is not None and ops_inputs is not None
            ops_dir = output_dir / "ops"

            # Start all recordings together, so every OPS covers every cough
            for ops in ops_devices:
                ops.start_recording(ops_dir)

            # Zero-measure the OPS units one by one, skipping those already done
            for ops in ops_devices:
                zero_done = prompt_yes_no(
                    f'Press ENTER to confirm a zero measurement was already done on '
                    f'{ops.name} today or type "n" to record one now...',
                    default=True)
                if zero_done:
                    ops_zero_measurement_this_round[ops.name] = False
                    continue

                # Record the zero window from the moment the filter is fitted
                wait_for_enter(f"Press ENTER to confirm the zero filter is fitted on "
                               f"{ops.name} or press Ctrl+C to cancel...")
                zero_start_s = ops.recording_s()
                wait_with_progress(
                    wait_s=ops_inputs["zero_duration_s"],
                    label=f"Recording {ops.name} zero measurement...",
                )

                # Save and plot the zero window, then free the filter for the next OPS
                prefix = ops.name.lower()
                zero_path = ops.extract_zero(
                    ops_dir / f"{prefix}_zero.csv", zero_start_s, ops_inputs["zero_duration_s"])
                plot_accumulated_ops_size_distribution(
                    zero_path, ops.corrected_bin_boundaries_um,
                    output_path=ops_dir / f"{prefix}_zero.pdf",
                    title=f"{format_ops_name(ops.name)} zero measurement",
                    warn_above_counts=ops_inputs["zero_max_counts"],
                )
                ops_zero_measurement_this_round[ops.name] = True
                wait_for_enter(f"Press ENTER to confirm the zero filter is removed "
                               f"from {ops.name} or press Ctrl+C to cancel...")

        # Start the Spraytec SOP once the OPS zero measurements are done
        if record_droplet_size_spraytec:
            # The SOP measures its background at the start, so the windows must be clean
            spraytec_windows_clean = prompt_yes_no(
                'Press ENTER to confirm the Spraytec windows are clean '
                'or type "n" if this was not checked...',
                default=True)

            spraytec_laser_intensity = prompt_input(
                f"Start Spraytec SOP {spraytec_inputs['ssop_file_path'].name}, then type "
                "the Spraytec laser intensity in % and press ENTER...",
                value_type="float", min_value=0, max_value=100)
            log_laser_intensity(time_start, spraytec_laser_intensity)

            wait_for_enter(
                "Press ENTER to confirm the Spraytec SOP is waiting for a trigger "
                "or press Ctrl+C to cancel...")

        # ----------------------------------------------------------------------
        # 5) Configure cough machine
        # ----------------------------------------------------------------------

        # Clear memory before starting the experiment
        tcm.clear_memory()

        # Load flow curve
        cough_machine_inputs = config["run"]
        tcm.load_flowcurve(
            csv_path=cough_machine_inputs["flow_curve_csv_path"],
            experiment_dir=output_dir if save_data else None,
        )
        # Store the resolved flow curve path for metadata traceability.
        cough_machine_inputs["flow_curve_csv_path"] = tcm.get_flowcurve_csv_path(
        )

        # Program the fixed pre-run wait into the cough machine controller
        tcm.set_wait_us(wait_us=cough_machine_inputs["wait_before_run_us"])

        # Set tank pressure
        tank_inputs = cough_machine_inputs["tank"]
        tcm.set_pressure(
            tank_inputs["pressure_bar"],
            timeout_s=tank_inputs["settling_time_s"],
            avg_window_s=tank_inputs["avg_window_s"],
            tolerance_bar=tank_inputs["tolerance_bar"],
            poll_interval_s=tank_inputs["poll_interval_s"],
            interm_press_diff_bar=tank_inputs["intermediate_diff_bar"],
            interm_press_time_s=tank_inputs["intermediate_time_s"],
        )
        # Record the averaging window actually used by the controller helper
        if tank_inputs["settling_time_s"] <= tank_inputs["avg_window_s"]:
            tank_inputs["avg_window_s"] = tank_inputs["settling_time_s"] / 2

        # Save resolved setup values before starting the first run
        if output_dir is not None:
            logger.write_run_metadata(output_dir, logger.build_run_metadata(
                config, time_start=time_start, output_dir=output_dir, tcm=tcm,
                temperature_start=temperature_start, humidity_start=humidity_start,
                pump=pump, camera=camera, ops=ops_devices, spraytec=spraytec,
                vertical_stage=vertical_stage,
                spraytec_x_mm=spraytec_x_mm, spraytec_y_mm=spraytec_y_mm,
                spraytec_z_mm=spraytec_z_mm, spraytec_laser_intensity=spraytec_laser_intensity,
                z_lift_mm=z_lift_mm,
                spraytec_windows_clean=spraytec_windows_clean,
                ops_zero_measurement_this_round=ops_zero_measurement_this_round,
                film_tubes_cleaned=film_tubes_cleaned,
                piv_nebuliser_flushed=piv_nebuliser_flushed,
            ))

        # Track run folders and cleaning settings shared by film and PIV modes
        run_dirs: list[Path] = []
        # The previous run's cleaned_channel image is the reference for the
        # automatic cleaning check; each cleaning's outcome goes to metadata
        previous_cleaned_image_path: Optional[Path] = None
        channel_cleaning: list[dict] = []
        # One entry per film run with priming: when and at what volume the
        # liquid was seen
        film_priming: list[dict] = []

        # Protocols for each mode
        match experiment_mode:
            case "droplet":
                # --------------------------------------------------------------
                # 6A) Droplet atomisation mode
                # --------------------------------------------------------------

                if pump is None:
                    raise RuntimeError(
                        "Droplet mode requires an initialized pump")

                # Remind the user to check this mode before relying on its data
                print(
                    "\nWARNING: Droplet mode is untested on the setup. Test whether "
                    f"the wait of {cough_inputs['wait_before_run_ms']} ms between droplet "
                    "detection and cough is right (run.wait_before_run_ms).")

                droplet_inputs = config["droplet"]
                nr_droplets_to_skip = droplet_inputs["nr_droplets_to_skip_before_recording"]

                # Make sure the syringe does not run empty during the experiment:
                # each run infuses at most max_infuse_volume_ml
                needed_ml = droplet_inputs["max_infuse_volume_ml"] * \
                    cough_inputs["nr_runs"]
                if syringe_content_ml < needed_ml:
                    print(f"WARNING: The estimated syringe content ({syringe_content_ml:.2f} mL) "
                          "is less than needed.")
                wait_for_enter(
                    f"Press ENTER to confirm the syringe holds more than {needed_ml:.2f} mL "
                    f"(estimated: {syringe_content_ml:.2f} mL) or press Ctrl+C to cancel..."
                )

                # Ask user to start the experiment
                ask_start_confirmation(experiment_name=experiment_name,
                                       confirm_before_starting_run=cough_inputs["confirm_before_starting_next_run"])

                # Execute configured number of single-cough runs
                for run_idx in range(cough_inputs["nr_runs"]):
                    # Wait between coughs if needed
                    if run_idx > 0:
                        wait_or_confirm_next_run(
                            next_run_number=(run_idx + 1),
                            nr_runs=cough_inputs["nr_runs"],
                            multi_run_interval_s=float(
                                cough_inputs["multi_run_interval_s"]),
                            confirm_before_starting_next_run=cough_inputs[
                                "confirm_before_starting_next_run"
                            ],
                        )
                    print(
                        f"\nSTARTING RUN {run_idx + 1}/{cough_inputs['nr_runs']}")

                    # Create a separate folder for each run when saving is enabled
                    run_dir = logger.create_run_dir(
                        output_dir, run_idx + 1, cough_inputs["nr_runs"])
                    if run_dir is not None:
                        run_dirs.append(run_dir)

                    # Make sure every OPS has recorded long enough for the pre-run window
                    if ops_devices:
                        assert ops_inputs is not None
                        wait_for_ops_pre_run(ops_devices, ops_inputs)

                    # Start making droplets; the pump keeps running in the background
                    if not pump.infuse(
                        volume_ml=droplet_inputs["max_infuse_volume_ml"],
                        rate_ml_min=droplet_inputs["infuse_rate_ml_min"],
                        wait_for_completion=False,
                    ):
                        raise RuntimeError(
                            "Droplet run aborted: syringe pump did not start. "
                            "Check the pump display and the syringe.")

                    # Optionally skip the first droplets. With let_drip, detection goes on
                    # until the cough is armed, so a missed droplet cannot stall the count.
                    if nr_droplets_to_skip > 0:
                        print("Skipping droplets before starting cough")
                        tcm.count_droplets(
                            nr_droplets=nr_droplets_to_skip, let_drip=True)

                    # Record the ambient conditions immediately before the cough
                    temperature, humidity = tcm.read_temperature_humidity(
                        show_reading=True,
                    )
                    if run_dir is not None:
                        logger.write_ambient_measurement(
                            run_dir, temperature, humidity)

                    # Wait for a droplet, which starts the cough, and receive the run
                    # log. The trigger is marked on every OPS at the detection.
                    saved_run_log_paths = tcm.detect_droplets_and_run(
                        nr_runs=1,
                        output_dir=(run_dir / logger.TCM_SUBDIR
                                    if run_dir is not None else None),
                        run_nr_start=(run_idx + 1),
                        save_logs=save_data,
                        separate_run_dirs=False,
                        on_detected=lambda: [ops.mark_trigger()
                                             for ops in ops_devices],
                    )

                    # Read how much was infused, then stop the motor but keep the pump
                    # connected for the next run (pump.stop() would also close the
                    # connection). The syringe log counted the full infusion target,
                    # so log the unused part back
                    infused_ml = pump.infused_volume_ml()
                    pump.clear_previous_command_state()
                    if infused_ml is None:
                        print("WARNING: Could not read the infused volume; the syringe "
                              f"log counts the full {droplet_inputs['max_infuse_volume_ml']:g} mL "
                              "for this run.")
                    else:
                        log_syringe_change(
                            droplet_inputs["max_infuse_volume_ml"] - infused_ml,
                            f"droplet run stopped after {infused_ml:.3f} mL")

                    # Plot run log
                    for run_log_path in saved_run_log_paths:
                        plot_run_log(
                            run_log_path=run_log_path,
                            experiment_dir=run_dir,
                            show=False,
                        )
                        plot_cough_machine_timing(
                            run_log_path=run_log_path,
                            experiment_dir=run_dir,
                            show=False,
                        )

                    # Wait for the post-run window, save and plot the OPS data
                    if ops_devices:
                        assert ops_inputs is not None and run_dir is not None
                        save_ops_run_data(ops_devices, ops_inputs, run_dir)

                # TODO: Without a final cleaning, the fan goes to full speed directly
                # after the last run (see step 6). Check whether this is the right
                # place to turn it on, or whether to wait a little first.

            case "film":
                # --------------------------------------------------------------
                # 6B) Film atomisation mode
                # --------------------------------------------------------------

                if camera is None or pump is None:
                    raise RuntimeError(
                        "Film mode requires an initialized camera and pump")

                # PREPARATIONS =================================================
                # Clean the tubes if chosen after connecting the pump (above)
                layer_inputs = config["film"]["layer"]
                if clean_tubes_first:
                    clean_tubes(
                        pump,
                        tcm,
                        config["film"]["clean_tubes"],
                        cleaning_inputs,
                    )
                    film_tubes_cleaned = True

                # RUNS =========================================================
                # Execute repeated runs (the syringe was checked once, above)
                for run_idx in range(-1 if cough_inputs["test_run"] else 0, cough_inputs["nr_runs"]):
                    is_test_run = run_idx == -1
                    if is_test_run:
                        print("\nSTARTING TEST RUN")
                    else:
                        print(
                            f"\nSTARTING RUN {run_idx + 1}/{cough_inputs['nr_runs']}")

                    # Create the folder for this run and direct its images there
                    if is_test_run:
                        run_dir = output_dir / "run0_test" if output_dir is not None else None
                        if run_dir is not None:
                            run_dir.mkdir()
                    else:
                        run_dir = logger.create_run_dir(
                            output_dir, run_idx + 1, cough_inputs["nr_runs"])
                    # The run log goes in the run's tcm subfolder; plots stay in run_dir
                    tcm_dir = None
                    if run_dir is not None:
                        if not is_test_run:
                            run_dirs.append(run_dir)
                        camera_output_dir = run_dir / "camera"
                        camera.output_dir = camera_output_dir
                        tcm_dir = run_dir / logger.TCM_SUBDIR

                    # Empty channel "background" picture
                    empty_channel_image_path = take_snapshot(
                        camera, tcm, filename="empty_channel",
                        brightness=camera_inputs["led_brightness"])
                    live_preview = camera_inputs["live_preview"]
                    plate_measurement = None
                    if camera_output_dir is not None or live_preview:
                        plate_measurement = measure_plate_height(
                            empty_channel_image_path, config["film"]["detection"])

                    # Make a layer, optionally showing a live preview
                    print("Making a liquid film layer...")
                    with layer_preview(
                        camera, tcm, plate_measurement,
                        camera_inputs["scale_mm_per_px"], config["film"]["detection"],
                        enabled=live_preview,
                        brightness=camera_inputs["led_brightness"],
                    ) as preview:
                        try:
                            # With priming, the infusion counts from the moment
                            # the camera sees liquid at the substrate
                            priming_result = make_liquid_film(
                                pump, camera, tcm,
                                infuse_volume_ml=layer_inputs["infuse_volume_ml"],
                                infuse_rate_ml_min=layer_inputs["infuse_rate_ml_min"],
                                withdraw_volume_ml=layer_inputs["withdraw_volume_ml"],
                                withdraw_rate_ml_min=layer_inputs["withdraw_rate_ml_min"],
                                settling_time_s=layer_inputs["film_settling_time_s"],
                                preview=preview,
                                brightness=camera_inputs["led_brightness"],
                                priming=(config["film"]["priming"]
                                         if config["film"]["prime_until_detected"] else None),
                                background_image_path=empty_channel_image_path,
                                run_dir=run_dir,
                            )
                        except BaseException:
                            try:
                                pump.stop()
                            except Exception as exc:
                                print(
                                    f"Warning: Failed to stop syringe pump: {exc}")
                            raise
                    if priming_result is not None:
                        film_priming.append(
                            {"run": "test" if is_test_run else run_idx + 1, **priming_result})

                    # Take a burst of pictures of the layer right after each
                    # other, keeping the light on in between
                    nr_film_images = config["film"]["nr_film_images"]
                    final_film_image_paths = []
                    for image_number in range(1, nr_film_images + 1):
                        final_film_image_paths.append(take_snapshot(
                            camera, tcm,
                            filename=("final_film" if nr_film_images == 1
                                      else f"final_film_{image_number}"),
                            brightness=camera_inputs["led_brightness"],
                            leave_light_on=image_number < nr_film_images))

                    # Measure the burst: means, with the spread as error
                    if run_dir is not None:
                        assert plate_measurement is not None
                        film_height_mm, film_error_mm, contact_angle_deg, contact_angle_error_deg = record_film_measurement(
                            run_dir, empty_channel_image_path, final_film_image_paths,
                            plate_measurement, camera_inputs["scale_mm_per_px"],
                            config["film"]["detection"])
                        if film_height_mm is None or contact_angle_deg is None:
                            print("Film measurement failed, check images and logs")
                        else:
                            angle_error = (f"{contact_angle_error_deg:.2f}"
                                           if contact_angle_error_deg is not None else "-")
                            print(
                                f"Film height (mm): {film_height_mm:.3f} ± {film_error_mm:.3f}; "
                                f"contact angle (deg): {contact_angle_deg:.2f} ± {angle_error}")

                    # Wait between coughs if needed
                    if run_idx == 0:
                        # Ask user to start the experiment
                        ask_start_confirmation(experiment_name=experiment_name,
                                               confirm_before_starting_run=cough_inputs["confirm_before_starting_next_run"])
                    if run_idx > 0:
                        wait_or_confirm_next_run(
                            next_run_number=(run_idx + 1),
                            nr_runs=cough_inputs["nr_runs"],
                            multi_run_interval_s=float(
                                cough_inputs["multi_run_interval_s"]),
                            confirm_before_starting_next_run=cough_inputs[
                                "confirm_before_starting_next_run"
                            ],
                        )
                    # Make sure every OPS has recorded long enough for the pre-run window
                    if ops_devices and not is_test_run:
                        assert ops_inputs is not None
                        wait_for_ops_pre_run(ops_devices, ops_inputs)

                    countdown_beep()

                    # Record the ambient conditions immediately before the cough
                    temperature, humidity = tcm.read_temperature_humidity(
                        show_reading=True,
                    )
                    if run_dir is not None:
                        logger.write_ambient_measurement(
                            run_dir, temperature, humidity)

                    # Start run, wait to finish, receive run log and extract OPS data
                    if is_test_run:
                        tcm.start_run(trigger=False)
                        tcm.wait_for_run_finished()
                        run_log_path = tcm.receive_run_log(
                            output_dir=tcm_dir,
                            save_logs=save_data,
                        )
                    elif ops_devices:
                        assert ops_inputs is not None and run_dir is not None
                        # Mark the trigger on every OPS right before the cough
                        for ops in ops_devices:
                            ops.mark_trigger()
                        tcm.start_run()
                        tcm.wait_for_run_finished()
                        run_log_path = tcm.receive_run_log(
                            output_dir=tcm_dir,
                            run_nr_start=(run_idx + 1),
                            save_logs=save_data,
                        )
                        # Wait for the post-run window, save and plot the OPS data
                        save_ops_run_data(ops_devices, ops_inputs, run_dir)
                    else:
                        run_log_path = tcm.run(
                            output_dir=tcm_dir,
                            run_nr_start=(run_idx + 1),
                            save_logs=save_data,
                        )

                    # POST-RUN =================================================
                    # Plot run log
                    if save_data and run_log_path is not None:
                        plot_run_log(
                            run_log_path=run_log_path,
                            experiment_dir=run_dir,
                            show=False,
                        )
                        plot_cough_machine_timing(
                            run_log_path=run_log_path,
                            experiment_dir=run_dir,
                            show=False,
                        )

                    # Image the channel after the run
                    take_snapshot(camera, tcm, filename="after_cough",
                                  brightness=camera_inputs["led_brightness"])

                    # Clean the channel
                    # (the fan keeps its experiment speed until the final cleaning, then
                    # runs at full speed to get rid of heat)
                    if run_idx == cough_inputs["nr_runs"] - 1:
                        tcm.set_fan_speed(CoughMachine.FAN_SPEED_MAX)
                    cleaning = clean_channel(
                        tcm,
                        camera=camera if confirm_clean else None,
                        brightness=camera_inputs["led_brightness"],
                        wetting_duration_s=wetting_inputs["wetting_duration_s"],
                        wetting_pressure_bar=wetting_inputs["wetting_pressure_bar"],
                        wetting_valve_current_ma=wetting_inputs["wetting_valve_current_ma"],
                        nebuliser_fill_time_s=wetting_inputs["nebuliser_fill_time_s"],
                        nebuliser_pressure_bar=wetting_inputs["nebuliser_pressure_bar"],
                        burst_pressure_bar=burst_inputs["burst_pressure_bar"],
                        burst_duration_s=burst_inputs["burst_duration_s"],
                        burst_repetitions=burst_inputs["burst_repetitions"],
                        cleaning_nozzle_enabled=burst_inputs["cleaning_nozzle_enabled"],
                        cleaning_nozzle_lead_s=burst_inputs["cleaning_nozzle_lead_s"],
                        cleaning_nozzle_close_before_end_s=burst_inputs[
                            "cleaning_nozzle_close_before_end_s"],
                        drying_pressure_bar=drying_inputs["drying_pressure_bar"],
                        drying_duration_s=drying_inputs["drying_duration_s"],
                        drying_valve_current_ma=drying_inputs["drying_valve_current_ma"],
                        redo_on_request=confirm_clean,
                        reference_image_path=(previous_cleaned_image_path
                                              if cleaning_inputs["auto_approve"] else None),
                        pixel_threshold=cleaning_inputs["auto_approve_pixel_threshold"],
                        max_changed_fraction=cleaning_inputs["auto_approve_max_changed_fraction"],
                    )
                    cleaning_attempts = cleaning["attempts"]

                    title = f"cleaned_channel_after_{cleaning_attempts}_attempts" if cleaning_attempts > 1 else "cleaned_channel_after_1_attempt"

                    # Image the channel after cleaning only if cycle count > 0
                    # (it becomes the reference for the next automatic check)
                    if burst_inputs["burst_repetitions"] > 0:
                        previous_cleaned_image_path = take_snapshot(
                            camera, tcm, filename=title,
                            brightness=camera_inputs["led_brightness"])
                    channel_cleaning.append(
                        {"run": "test" if is_test_run else run_idx + 1, **cleaning})

            case "piv":
                # ------------------------------------------------------------------
                # 5C) PIV mode
                # ------------------------------------------------------------------

                if camera is None:
                    raise RuntimeError(
                        "PIV mode requires an initialized camera")

                # Initialise nebuliser parameters
                nebuliser_inputs = config["piv"]["nebuliser"]
                nebuliser_pressure_bar = nebuliser_inputs["pressure_bar"]
                nebuliser_fill_time_s = nebuliser_inputs["fill_time_s"]
                nebulisers_enabled = nebuliser_inputs["nebulisers_enabled"]
                flush_inputs = nebuliser_inputs["flush"]
                if not nebulisers_enabled:
                    print("Nebulisers are disabled: running with seeding airflow only")

                # FIRST RUN
                # Ask for confirmation that the laser is turned on
                wait_for_enter(
                    "Press ENTER to confirm the PIV laser is turned on "
                    "or press Ctrl+C to cancel...")

                # Optionally flush the nebuliser system to remove leftover particles
                if prompt_yes_no(
                        'Press ENTER to flush the nebuliser system before starting '
                        'or type "n" to skip...'):
                    tcm.set_nebuliser_pressure(
                        flush_inputs["flush_pressure_bar"])
                    wait_with_progress(
                        wait_s=flush_inputs["flush_duration_s"],
                        label="Flushing nebuliser chamber...")
                    tcm.set_nebuliser_pressure(0.0)
                    piv_nebuliser_flushed = True

                # Fill the nebuliser tank (skipped when the nebulisers are disabled)
                if nebulisers_enabled:
                    tcm.set_nebuliser(True)
                    wait_with_progress(
                        wait_s=nebuliser_fill_time_s,
                        label="Filling nebuliser tank...",
                    )

                # Ask user to start the experiment
                ask_start_confirmation(experiment_name=experiment_name,
                                       confirm_before_starting_run=cough_inputs["confirm_before_starting_next_run"])

                # Execute configured number of PIV runs with pump start/stop timing
                for run_idx in range(cough_inputs["nr_runs"]):
                    # Create a separate folder for each run when saving is enabled
                    run_dir = logger.create_run_dir(
                        output_dir, run_idx + 1, cough_inputs["nr_runs"])
                    # The run log goes in the run's tcm subfolder; plots stay in run_dir
                    tcm_dir = None
                    if run_dir is not None:
                        run_dirs.append(run_dir)
                        camera.output_dir = run_dir / "camera"
                        tcm_dir = run_dir / logger.TCM_SUBDIR

                    # Empty channel "background" picture
                    take_snapshot(camera, tcm, filename="empty_channel",
                                  brightness=camera_inputs["led_brightness"])

                    # FROM SECOND RUN ONWARDS
                    if run_idx > 0:
                        # Before each run, fill the nebuliser tank again
                        if nebulisers_enabled:
                            tcm.set_nebuliser(True)
                            wait_with_progress(
                                wait_s=nebuliser_fill_time_s,
                                label="Filling nebuliser tank...",
                            )

                        # Confirm before starting next run
                        wait_or_confirm_next_run(
                            next_run_number=(run_idx + 1),
                            nr_runs=cough_inputs["nr_runs"],
                            multi_run_interval_s=float(
                                cough_inputs["multi_run_interval_s"]),
                            confirm_before_starting_next_run=cough_inputs[
                                "confirm_before_starting_next_run"
                            ],
                        )

                    # ALL RUNS
                    # Make sure every OPS has recorded long enough for the pre-run window
                    if ops_devices:
                        assert ops_inputs is not None
                        wait_for_ops_pre_run(ops_devices, ops_inputs)

                    # Start seeding air flow
                    beep()
                    print("Turning on nebuliser air flow")
                    tcm.set_nebuliser_pressure(nebuliser_pressure_bar)
                    seeding_stopped = False

                    # If an error occurs, the nebuliser will always be turned off
                    try:

                        # Optional pre-run seeding airflow lead-in time for stable nebulisation
                        if nebuliser_inputs["pre_run_start_s"] > 0:
                            print(
                                f"Waiting {nebuliser_inputs['pre_run_start_s']} s before run {run_idx + 1}/{cough_inputs['nr_runs']}"
                            )
                            time.sleep(
                                float(nebuliser_inputs["pre_run_start_s"]))

                        # Record the ambient conditions immediately before the cough
                        temperature, humidity = tcm.read_temperature_humidity(
                            show_reading=True,
                        )
                        if run_dir is not None:
                            logger.write_ambient_measurement(
                                run_dir, temperature, humidity)

                        # Mark the trigger on every OPS right before the cough
                        for ops in ops_devices:
                            ops.mark_trigger()

                        # Start the run
                        tcm.start_run()
                        tcm.wait_for_run_finished()
                        finished_time = time.monotonic()

                        # Receive the run log first: the MCU sends it directly after the
                        # run, and it would otherwise be read as the reply to the next command
                        run_log_path = tcm.receive_run_log(
                            output_dir=tcm_dir,
                            run_nr_start=(run_idx + 1),
                            save_logs=save_data,
                        )

                        # Optional post-run seeding airflow tail time after actuation finishes
                        # (counted from the end of the run, so receiving the log is included)
                        if nebuliser_inputs["post_run_finish_s"] > 0:
                            print(
                                f"Waiting {nebuliser_inputs['post_run_finish_s']} s after run {run_idx + 1}/{cough_inputs['nr_runs']}"
                            )
                            time.sleep(max(0.0, float(nebuliser_inputs["post_run_finish_s"])
                                           - (time.monotonic() - finished_time)))

                        # Turn off nebuliser
                        tcm.set_nebuliser(False)
                        print("Turning off nebuliser air flow")
                        tcm.set_nebuliser_pressure(0.0)
                        seeding_stopped = True

                        # Plot run log
                        if save_data and run_log_path is not None:
                            plot_run_log(
                                run_log_path=run_log_path,
                                experiment_dir=run_dir,
                                show=False,
                            )
                            plot_cough_machine_timing(
                                run_log_path=run_log_path,
                                experiment_dir=run_dir,
                                show=False,
                            )

                        # Wait for the post-run window, save and plot the OPS data
                        # (before flushing and cleaning, which would add particles)
                        if ops_devices:
                            assert ops_inputs is not None and run_dir is not None
                            save_ops_run_data(ops_devices, ops_inputs, run_dir)

                    finally:
                        # Always stop seeding, even if the run or waits raise an error
                        if not seeding_stopped:
                            tcm.set_nebuliser_pressure(0.0)
                            tcm.set_nebuliser(False)

                    # Image the channel after the run
                    take_snapshot(camera, tcm, filename="after_cough",
                                  brightness=camera_inputs["led_brightness"])

                    # Flush nebuliser chamber before cleaning channel
                    tcm.set_nebuliser_pressure(
                        flush_inputs["flush_pressure_bar"])
                    wait_with_progress(
                        wait_s=flush_inputs["flush_duration_s"],
                        label="Flushing nebuliser chamber...")
                    tcm.set_nebuliser_pressure(0.0)

                    # Run cleaning routine every run
                    # (the fan keeps its experiment speed until the final cleaning, then
                    # runs at full speed to get rid of heat)
                    if run_idx == cough_inputs["nr_runs"] - 1:
                        tcm.set_fan_speed(CoughMachine.FAN_SPEED_MAX)
                    cleaning = clean_channel(
                        tcm,
                        camera=camera if confirm_clean else None,
                        brightness=camera_inputs["led_brightness"],
                        wetting_duration_s=wetting_inputs["wetting_duration_s"],
                        wetting_pressure_bar=wetting_inputs["wetting_pressure_bar"],
                        wetting_valve_current_ma=wetting_inputs["wetting_valve_current_ma"],
                        nebuliser_fill_time_s=wetting_inputs["nebuliser_fill_time_s"],
                        nebuliser_pressure_bar=wetting_inputs["nebuliser_pressure_bar"],
                        burst_pressure_bar=burst_inputs["burst_pressure_bar"],
                        burst_duration_s=burst_inputs["burst_duration_s"],
                        burst_repetitions=burst_inputs["burst_repetitions"],
                        cleaning_nozzle_enabled=burst_inputs["cleaning_nozzle_enabled"],
                        cleaning_nozzle_lead_s=burst_inputs["cleaning_nozzle_lead_s"],
                        cleaning_nozzle_close_before_end_s=burst_inputs[
                            "cleaning_nozzle_close_before_end_s"],
                        drying_pressure_bar=drying_inputs["drying_pressure_bar"],
                        drying_duration_s=drying_inputs["drying_duration_s"],
                        drying_valve_current_ma=drying_inputs["drying_valve_current_ma"],
                        redo_on_request=confirm_clean,
                        reference_image_path=(previous_cleaned_image_path
                                              if cleaning_inputs["auto_approve"] else None),
                        pixel_threshold=cleaning_inputs["auto_approve_pixel_threshold"],
                        max_changed_fraction=cleaning_inputs["auto_approve_max_changed_fraction"],
                    )
                    cleaning_attempts = cleaning["attempts"]

                    # Image the channel after cleaning only if cycle count > 0
                    # (it becomes the reference for the next automatic check)
                    if burst_inputs["burst_repetitions"] > 0:
                        title = f"cleaned_channel_after_{cleaning_attempts}_attempts" if cleaning_attempts > 1 else "cleaned_channel_after_1_attempt"
                        previous_cleaned_image_path = take_snapshot(
                            camera, tcm, filename=title,
                            brightness=camera_inputs["led_brightness"])
                    channel_cleaning.append({"run": run_idx + 1, **cleaning})

        # ------------------------------------------------------------------
        # 6) Finalize run and write (meta)data
        # ------------------------------------------------------------------
        # Get rid of excess heat (droplet mode has no final cleaning to do this)
        tcm.set_fan_speed(CoughMachine.FAN_SPEED_MAX)

        # Stop the continuous OPS recordings
        if ops_dir is not None:
            for ops in ops_devices:
                ops.stop_recording()

        if save_data:
            assert output_dir is not None

            # Record temperature and humidity
            temperature_finish, humidity_finish = tcm.read_temperature_humidity(
                show_reading=True,
            )
            time_finish = timestamp_str()

            # Show the comments typed during the experiment and ask for more
            assert comments_path is not None
            comments = ask_user_for_comments(comments_path)

            # Optional Spraytec post-processing.
            spraytec_audit_path = None
            if record_droplet_size_spraytec:
                assert spraytec is not None
                wait_for_enter(
                    "Press ENTER to confirm the Spraytec has finished processing and "
                    "exporting the measurement(s) or press Ctrl+C to cancel..."
                )
                spraytec_audit_path = spraytec.save_data(
                    append_file_path=config["devices"]["spraytec"]["append_file_path"],
                    start_time=time_start,
                    debug=cough_inputs["debug_mode"],
                    offer_archive_if_large=True,
                    run_dirs=run_dirs,
                )
                # Let the user average the scattering of each run in the Spraytec
                # software and export it; the export is copied into the experiment
                spraytec.save_averages(
                    start_time=time_start,
                    append_file_path=config["devices"]["spraytec"]["append_file_path"],
                )
                # Copy the SMEA only now, so it contains the completed export and averages
                spraytec_inputs["smea_file_path"] = spraytec.copy_reference_file(
                    spraytec_inputs["smea_file_path"], file_type="smea")

            metadata = logger.build_run_metadata(
                config,
                time_start=time_start,
                time_finish=time_finish,
                output_dir=output_dir,
                temperature_start=temperature_start,
                humidity_start=humidity_start,
                temperature_finish=temperature_finish,
                humidity_finish=humidity_finish,
                comments=comments,
                tcm=tcm,
                pump=pump,
                camera=camera,
                ops=ops_devices,
                spraytec=spraytec,
                spraytec_x_mm=spraytec_x_mm,
                spraytec_y_mm=spraytec_y_mm,
                spraytec_z_mm=spraytec_z_mm,
                spraytec_audit_path=spraytec_audit_path,
                spraytec_laser_intensity=spraytec_laser_intensity,
                z_lift_mm=z_lift_mm,
                vertical_stage=vertical_stage,
                spraytec_windows_clean=spraytec_windows_clean,
                ops_zero_measurement_this_round=ops_zero_measurement_this_round,
                film_tubes_cleaned=film_tubes_cleaned,
                piv_nebuliser_flushed=piv_nebuliser_flushed,
                channel_cleaning=channel_cleaning,
                film_priming=film_priming,
            )
            # Persist full run metadata snapshot.
            logger.write_run_metadata(
                experiment_dir=output_dir, meta=metadata)

            # Make summary plots of the complete experiment (reads metadata.json)
            plot_temperature_humidity(output_dir)
            if experiment_mode == "film":
                plot_film_height_contact_angle(output_dir)

            # Process the Spraytec exports of all runs (adds the Spraytec settings to
            # metadata.json). A failure must not stop the fan reset below, and can be
            # redone by running post_processing/spraytec_processing.py
            if record_droplet_size_spraytec:
                try:
                    process_spraytec_experiment(output_dir)
                except Exception as exc:
                    print(f"WARNING: Spraytec processing failed: {exc}. Run "
                          "post_processing/spraytec_processing.py on this "
                          "experiment folder to try again.")

            # Compare the size distributions of all OPS units (and the Spraytec,
            # after its processing above) in each run folder. Like the Spraytec
            # processing, a failure must not stop the fan reset below
            if record_droplet_size_ops:
                try:
                    plot_experiment_size_distributions(output_dir)
                except Exception as exc:
                    print(f"WARNING: Size distribution comparison failed: {exc}. "
                          "Run post_processing/ops_processing.py on this "
                          "experiment folder to try again.")
                # The OPS counts in time of all runs together
                try:
                    plot_experiment_ops_counts(output_dir)
                except Exception as exc:
                    print(f"WARNING: OPS counts plot of all runs failed: {exc}. "
                          "Run post_processing/ops_processing.py on this "
                          "experiment folder to try again.")
                # The counts per bin of all OPS units and runs together
                try:
                    plot_experiment_ops_size_distributions(output_dir)
                except Exception as exc:
                    print(f"WARNING: OPS size distributions of all runs failed: {exc}. "
                          "Run post_processing/ops_processing.py on this "
                          "experiment folder to try again.")

            # Export all pdfs as pngs for convenience
            export_all_pdfs_to_pngs_in_directory(output_dir)

            print("Experiment completed, all data saved to ", output_dir)
            print("Exiting.")
        else:
            print("Experiment completed.")
            if not save_data:
                print("No data was saved (experiment.save_data=false).")
            print("Exiting.")

        # Reset the fan to original speed
        tcm.set_fan_speed(CoughMachine.FAN_SPEED_DEFAULT)

    finally:
        # Release every device and the console log even if one release fails.
        # The cough machine stays open: interrupt cleanup still needs it.
        try:
            for ops in ops_devices:
                try:
                    ops.close()
                except Exception as exc:
                    print(f"Warning: Failed to release {ops.name}: {exc}")

            if camera is not None:
                try:
                    camera.close()
                except Exception as exc:
                    print(f"Warning: Failed to release camera: {exc}")

            if vertical_stage is not None:
                try:
                    vertical_stage.close(ignore_exceptions=True)
                except Exception as exc:
                    print(f"Warning: Failed to release vertical stage: {exc}")

            if pump is not None:
                try:
                    # stop() halts the motor, then closes the serial port
                    pump.stop()
                except Exception as exc:
                    print(f"Warning: Failed to release syringe pump: {exc}")
        finally:
            console_log.close()

    # ------------------------------------------------------------------
    # 7) Clear interrupt-handling references and return
    # ------------------------------------------------------------------

    # When not saving data, remove the temporary console log file to avoid cluttering the working directory
    if not save_data and console_log is not None:
        console_log.remove()

    # Clear registered devices after a normal, successful run.
    set_active_tcm(None)
    set_active_pump(None)
    set_active_output_dir(None)

    # Offer to delete temporary images and leftover logs, also from earlier
    # experiments (the console log of this one has been moved or removed above)
    remove_temporary_files(
        [temp_dir, find_repo_root() / logger.PENDING_CONSOLE_LOGS_DIRNAME])

    # Return output directory
    return output_dir
