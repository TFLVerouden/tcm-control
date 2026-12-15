"""Channel cleaning, drying and optional operator inspection."""

from contextlib import nullcontext
from pathlib import Path
import time
from typing import Optional, TYPE_CHECKING
from tcm_utils.io_utils import wait_with_progress

import cv2
import numpy as np

from tcm_control.camera_window import CameraWindow
from tcm_control.initialise_config import CameraInputs
from tcm_control.devices.cough_machine import (
    CoughMachine, MAX_PRESSURE_BAR, DEFAULT_CLEAN_PRESSURE_BAR,
    DEFAULT_CLEAN_VALVE_OPEN_DURATION_S, DEFAULT_CLEAN_CYCLE_COUNT,
    DEFAULT_CLEAN_DRYING_DURATION_S, DEFAULT_CLEAN_DRYING_VALVE_CURRENT_MA,
    DEFAULT_SETTLE_TIMEOUT_S, DEFAULT_SETTLE_AVG_WINDOW_S,
    DEFAULT_SETTLE_TOLERANCE_BAR, DEFAULT_SETTLE_POLL_INTERVAL_S,
)
from tcm_utils.io_utils import (
    beep, load_image, make_minimal_progress_bar, prompt_yes_no,
)

if TYPE_CHECKING:
    from tcm_control.devices.camera import Camera

# The LED brightness default from [devices.camera] (CameraInputs, which the
# live view's Update defaults writes), for calls that do not pass one
DEFAULT_LED_BRIGHTNESS = CameraInputs().led_brightness

# Gaussian blur kernel (px) applied to both images before the automatic
# cleaning check, so camera noise does not count as changed pixels
AUTO_APPROVE_BLUR_KSIZE = 5

# The cleaning nozzle ("Henry") is opened with a firmware timer as a backstop:
# should this script stall, the firmware closes it this long after the burst
# was meant to end. Normally the script closes it earlier itself.
CLEANING_NOZZLE_BACKSTOP_EXTRA_S = 1.0


def clean_channel(
    tcm: CoughMachine,
    *,
    wetting_duration_s: float = 0.0,
    wetting_pressure_bar: float = DEFAULT_CLEAN_PRESSURE_BAR,
    wetting_valve_current_ma: float = 14.0,
    nebuliser_fill_time_s: float = 60.0,
    nebuliser_pressure_bar: float = 0.1,
    burst_repetitions: int = DEFAULT_CLEAN_CYCLE_COUNT,
    burst_duration_s: float = DEFAULT_CLEAN_VALVE_OPEN_DURATION_S,
    burst_pressure_bar: float = DEFAULT_CLEAN_PRESSURE_BAR,
    cleaning_nozzle_enabled: bool = False,
    cleaning_nozzle_lead_s: float = 0.0,
    cleaning_nozzle_close_before_end_s: float = 0.5,
    drying_duration_s: float = DEFAULT_CLEAN_DRYING_DURATION_S,
    drying_pressure_bar: float | None = None,
    drying_valve_current_ma: float = DEFAULT_CLEAN_DRYING_VALVE_CURRENT_MA,
    settle_timeout_s: float = DEFAULT_SETTLE_TIMEOUT_S,
    settle_avg_window_s: float = DEFAULT_SETTLE_AVG_WINDOW_S,
    settle_tolerance_bar: float = DEFAULT_SETTLE_TOLERANCE_BAR,
    settle_poll_interval_s: float = DEFAULT_SETTLE_POLL_INTERVAL_S,
    echo: Optional[bool] = None,
    show_prints: bool = True,
    camera: Optional["Camera"] = None,
    brightness: float = DEFAULT_LED_BRIGHTNESS,
    redo_on_request: bool = True,
    reference_image_path: Optional[Path] = None,
    pixel_threshold: float = 20.0,
    max_changed_fraction: float = 0.0001,
) -> dict:
    """Clean and dry the channel, optionally showing images and repeating.

    With a camera, `redo_on_request` and a `reference_image_path` (the
    cleaned_channel image of the previous run), each check frame is first
    compared with the reference. Pixels whose blurred grey level differs by
    more than `pixel_threshold` count as changed; if at most
    `max_changed_fraction` of the pixels changed, the channel is approved
    without asking. Otherwise the operator is asked as usual, after the
    two-tone prompt beep.

    Returns a dict with the number of cleaning `attempts`, whether the last
    one was `auto_approved`, and the last `changed_pixel_fraction` (None
    when no comparison was made).
    """
    attempt = 0
    changed_fraction = None
    while True:
        _clean_once(
            tcm,
            wetting_duration_s=wetting_duration_s,
            wetting_pressure_bar=wetting_pressure_bar,
            wetting_valve_current_ma=wetting_valve_current_ma,
            nebuliser_fill_time_s=nebuliser_fill_time_s,
            nebuliser_pressure_bar=nebuliser_pressure_bar,
            burst_pressure_bar=burst_pressure_bar,
            burst_duration_s=burst_duration_s,
            burst_repetitions=burst_repetitions,
            cleaning_nozzle_enabled=cleaning_nozzle_enabled,
            cleaning_nozzle_lead_s=cleaning_nozzle_lead_s,
            cleaning_nozzle_close_before_end_s=cleaning_nozzle_close_before_end_s,
            drying_pressure_bar=drying_pressure_bar,
            drying_duration_s=drying_duration_s,
            drying_valve_current_ma=drying_valve_current_ma,
            settle_timeout_s=settle_timeout_s,
            settle_avg_window_s=settle_avg_window_s,
            settle_tolerance_bar=settle_tolerance_bar,
            settle_poll_interval_s=settle_poll_interval_s,
            echo=echo,
            show_prints=show_prints,
        )
        if burst_repetitions == 0 and drying_duration_s == 0:
            return {"attempts": attempt, "auto_approved": False,
                    "changed_pixel_fraction": None}
        attempt += 1
        window = "Channel cleaning check"
        if camera is not None:
            tcm.set_light(brightness)
            try:
                frame = camera.capture_frame()
            finally:
                tcm.set_light(0)

            # Automatic check: compare with the previous run's cleaned channel
            if redo_on_request and reference_image_path is not None:
                reference = load_image(Path(reference_image_path))
                ksize = (AUTO_APPROVE_BLUR_KSIZE, AUTO_APPROVE_BLUR_KSIZE)
                difference = cv2.absdiff(cv2.GaussianBlur(frame, ksize, 0),
                                         cv2.GaussianBlur(reference, ksize, 0))
                changed_fraction = float(
                    np.count_nonzero(difference > pixel_threshold) / difference.size)
                comparison = (f"{changed_fraction:.3%} of pixels changed compared with "
                              f"{Path(reference_image_path).name} "
                              f"(limit {max_changed_fraction:.3%})")
                if changed_fraction <= max_changed_fraction:
                    print(
                        f"Channel approved as clean automatically: {comparison}.")
                    return {"attempts": attempt, "auto_approved": True,
                            "changed_pixel_fraction": changed_fraction}
                print(f"Automatic cleaning check failed: {comparison}.")

            # Show the channel live in the shared camera window, with zoom, a
            # snapshot button (to the snapshots subfolder of the camera folder)
            # and the camera controls, to look closer. Changes made in the
            # controls are undone after the check, so the pictures that are
            # measured always follow the config
            check_window = CameraWindow(
                window, camera.output_dir / "snapshots", snapshot_name="channel_check")
            controls = check_window.add_controls(
                camera, tcm, led_brightness=brightness)
            status = ("Answer in the terminal" if redo_on_request
                      else "Close this window or press Esc to continue")
            check_window.show(frame, status=status)
            check_window.process_events()
            tcm.set_light(brightness)

            def show_live_frame() -> None:
                controls.apply()
                check_window.show(camera.capture_frame(), status=status)
        try:
            if redo_on_request:
                # Ask the operator for a manual check (the prompt beeps itself)
                def ask() -> bool:
                    return prompt_yes_no(
                        'Press ENTER to confirm the channel is clean '
                        'or type "n" to clean it again...',
                        default=True,
                    )
                # The window keeps showing new frames and reacting (zoom,
                # snapshot, controls) while the terminal asks
                clean = (check_window.run_while(ask, update=show_live_frame)
                         if camera is not None else ask())
            else:
                clean = True
                if camera is not None:
                    print(
                        "Close the channel cleaning check window or press Esc to continue.")
                    while check_window.open:
                        show_live_frame()
                        check_window.process_events()
                        time.sleep(0.05)
        finally:
            if camera is not None:
                # Light off and the camera back at its config settings
                check_window.close()
                try:
                    controls.restore()
                finally:
                    tcm.set_light(0)
        if clean:
            return {"attempts": attempt, "auto_approved": False,
                    "changed_pixel_fraction": changed_fraction}


def _clean_once(
    tcm: CoughMachine,
    *,
    wetting_duration_s: float = 0.0,
    wetting_pressure_bar: float = DEFAULT_CLEAN_PRESSURE_BAR,
    wetting_valve_current_ma: float = 14.0,
    nebuliser_fill_time_s: float = 60.0,
    nebuliser_pressure_bar: float = 0.1,
    burst_repetitions: int = DEFAULT_CLEAN_CYCLE_COUNT,
    burst_duration_s: float = DEFAULT_CLEAN_VALVE_OPEN_DURATION_S,
    burst_pressure_bar: float = DEFAULT_CLEAN_PRESSURE_BAR,
    cleaning_nozzle_enabled: bool = False,
    cleaning_nozzle_lead_s: float = 0.0,
    cleaning_nozzle_close_before_end_s: float = 0.5,
    drying_duration_s: float = DEFAULT_CLEAN_DRYING_DURATION_S,
    drying_pressure_bar: float | None = None,
    drying_valve_current_ma: float = DEFAULT_CLEAN_DRYING_VALVE_CURRENT_MA,
    settle_timeout_s: float = DEFAULT_SETTLE_TIMEOUT_S,
    settle_avg_window_s: float = DEFAULT_SETTLE_AVG_WINDOW_S,
    settle_tolerance_bar: float = DEFAULT_SETTLE_TOLERANCE_BAR,
    settle_poll_interval_s: float = DEFAULT_SETTLE_POLL_INTERVAL_S,
    echo: Optional[bool] = None,
    show_prints: bool = True,
) -> None:
    """Wet, burst-clean, and dry the channel, then restore prior pressure.

    The optional wetting phase fills the nebuliser and runs a low airflow
    through the channel. The air-burst phase repeats `burst_repetitions` times
    at `burst_pressure_bar`, opening the valve for `burst_duration_s` each time.

    `burst_repetitions` may be zero. In that case, bursts are skipped and
    only the optional drying phase is executed.

    With `cleaning_nozzle_enabled`, each burst also blows air through the
    cleaning nozzle ("Henry") at the front of the machine. It opens
    `cleaning_nozzle_lead_s` before the main valves and closes
    `cleaning_nozzle_close_before_end_s` before they close, so it does not blow
    droplets back into the channel.

    If `drying_duration_s` is greater than zero, a final drying phase is run at
    `drying_pressure_bar` when provided, otherwise at `burst_pressure_bar`, with
    the valve held slightly open at `drying_valve_current_ma` for the requested
    duration.

    After all cycles (or on failure), the previous pressure setpoint is
    restored automatically using `set_pressure`. When no host-side
    setpoint is known, the current sensor readback is used as the fallback
    restore target.
    """
    if burst_pressure_bar < 0 or burst_pressure_bar > MAX_PRESSURE_BAR:
        raise ValueError(
            f"pressure_bar must be between 0 and {MAX_PRESSURE_BAR} bar")
    if burst_duration_s <= 0:
        raise ValueError("valve_open_duration_s must be > 0")
    if drying_duration_s < 0:
        raise ValueError("drying_duration_s must be >= 0")
    if wetting_duration_s < 0:
        raise ValueError("wetting_duration_s must be >= 0")
    if burst_repetitions < 0:
        raise ValueError("repetitions must be >= 0")
    if cleaning_nozzle_enabled and (
        cleaning_nozzle_lead_s + burst_duration_s -
            cleaning_nozzle_close_before_end_s <= 0
    ):
        raise ValueError(
            "cleaning_nozzle_close_before_end_s must be smaller than "
            "cleaning_nozzle_lead_s + burst_duration_s, otherwise the cleaning nozzle never opens")
    if wetting_duration_s > 0 and (
        wetting_pressure_bar < 0 or wetting_pressure_bar > MAX_PRESSURE_BAR
    ):
        raise ValueError(
            f"wetting_pressure_bar must be between 0 and {MAX_PRESSURE_BAR} bar")
    if drying_pressure_bar is None:
        drying_pressure_bar = burst_pressure_bar
    elif drying_pressure_bar < 0 or drying_pressure_bar > MAX_PRESSURE_BAR:
        raise ValueError(
            f"drying_pressure_bar must be between 0 and {MAX_PRESSURE_BAR} bar")

    # Record the effective settling parameters rather than just their defaults
    tcm._cleaning_settling_settings = {
        "timeout_s": settle_timeout_s,
        "avg_window_s": (settle_timeout_s / 2 if settle_timeout_s <= settle_avg_window_s
                         else settle_avg_window_s),
        "tolerance_bar": settle_tolerance_bar,
        "poll_interval_s": settle_poll_interval_s,
    }

    # Nothing to do: no cleaning cycles requested and no drying duration set.
    if burst_repetitions == 0 and drying_duration_s == 0:
        return

    # Only wet the channel if we clean afterwards
    if wetting_duration_s > 0:
        tcm.set_pressure(
            wetting_pressure_bar,
            timeout_s=settle_timeout_s,
            avg_window_s=settle_avg_window_s,
            tolerance_bar=settle_tolerance_bar,
            poll_interval_s=settle_poll_interval_s,
            status_prefix=f"{tcm.name} wetting pressure (pressure",
            status_suffix=")",
            print_newline_on_exit=False,
            show_status=show_prints,
            echo=echo,
        )

        # Turn on the nebulisers
        tcm.set_nebuliser(True, echo=echo)
        wait_with_progress(nebuliser_fill_time_s,
                           label="Filling nebuliser tank...")

        # Open the valves to start a slow airflow through the channel
        tcm.open_solenoid(echo=echo)
        tcm.set_valve_current(wetting_valve_current_ma, echo=echo)

        # Turn on the nebuliser pressure regulator
        tcm.set_nebuliser_pressure(
            pressure_bar=nebuliser_pressure_bar, echo=echo)
        wait_with_progress(wetting_duration_s, label="Wetting the channel...")

        # Turn everything off again; this also resets the fan, so restore its speed
        fan_speed = tcm._fan_speed
        tcm.quit(echo=echo)
        tcm.set_fan_speed(fan_speed, echo=echo)

    original_setpoint_bar = tcm._target_pressure_bar
    if original_setpoint_bar is None:
        if show_prints:
            print(
                "Warning: No prior pressure setpoint known; will restore to current sensor readback.")
        original_setpoint_bar = tcm.read_pressure(echo=False)
    restore_original_setpoint = original_setpoint_bar is not None

    try:
        for cycle_idx in range(1, burst_repetitions + 1):
            tcm.set_pressure(
                burst_pressure_bar,
                timeout_s=settle_timeout_s,
                avg_window_s=settle_avg_window_s,
                tolerance_bar=settle_tolerance_bar,
                poll_interval_s=settle_poll_interval_s,
                status_prefix=(
                    f"{tcm.name} cleaning cycle {cycle_idx}/{burst_repetitions} "
                    "(pressure"
                ),
                status_suffix=")",
                show_status=show_prints,
                echo=echo,
            )

            opening_msg = f"{tcm.name} cleaning cycle {cycle_idx}/{burst_repetitions} (opening valves)"
            pressure_msg_len = len(
                f"{tcm.name} cleaning cycle {cycle_idx}/{burst_repetitions} "
                f"(pressure -.--/{burst_pressure_bar:.2f} bar)"
            )
            clear_tail = max(0, pressure_msg_len - len(opening_msg))
            if show_prints:
                print(f"\r{opening_msg}{' ' * clear_tail}", end="", flush=True)

            # Give the operator a chance to hear the beep before the burst starts
            beep()
            time.sleep(1.0)

            try:
                # Open the proportional valve fully; air flows once the solenoid opens
                tcm.set_valve_current(20, echo=echo)

                # Open the cleaning nozzle ("Henry") first, then wait the lead time.
                # Its firmware timer is only a backstop; we close it ourselves below.
                if cleaning_nozzle_enabled:
                    nozzle_opened_at = time.monotonic()
                    tcm.open_cleaning_nozzle(
                        cleaning_nozzle_lead_s + burst_duration_s + CLEANING_NOZZLE_BACKSTOP_EXTRA_S,
                        echo=echo)
                    time.sleep(max(0.0, nozzle_opened_at + cleaning_nozzle_lead_s
                                   - time.monotonic()))

                # Open the main solenoid; the burst is timed from its reply
                tcm.open_solenoid(echo=echo)
                solenoid_opened_at = time.monotonic()

                # Close the cleaning nozzle shortly before the main valves, so it
                # does not blow droplets from the front back into the channel
                if cleaning_nozzle_enabled:
                    time.sleep(max(0.0, solenoid_opened_at + burst_duration_s
                                   - cleaning_nozzle_close_before_end_s - time.monotonic()))
                    tcm.close_cleaning_nozzle(echo=echo)

                # Close the main solenoid at the end of the burst
                time.sleep(max(0.0, solenoid_opened_at +
                           burst_duration_s - time.monotonic()))
                tcm.close_solenoid(echo=echo)
            finally:
                # Make sure the cleaning nozzle is closed, also after an error
                if cleaning_nozzle_enabled:
                    tcm.close_cleaning_nozzle(echo=echo)
                tcm.set_valve_current(12, echo=echo)

        if drying_duration_s > 0:
            tcm.set_pressure(
                drying_pressure_bar,
                timeout_s=settle_timeout_s,
                avg_window_s=settle_avg_window_s,
                tolerance_bar=settle_tolerance_bar,
                poll_interval_s=settle_poll_interval_s,
                status_prefix=f"{tcm.name} drying pressure (pressure",
                status_suffix=")",
                print_newline_on_exit=False,
                show_status=show_prints,
                echo=echo,
            )
            dry_msg = (
                f"{tcm.name} drying at {drying_pressure_bar:.2f} bar "
                f"(valve {drying_valve_current_ma:.1f} mA)"
            )
            if show_prints:
                print(f"\r{dry_msg}")
            tcm.set_valve_current(drying_valve_current_ma, echo=echo)
            try:
                tcm.open_solenoid(echo=echo)
                wait_step_s = min(settle_poll_interval_s, drying_duration_s)
                progress_bar = (
                    make_minimal_progress_bar(
                        total=drying_duration_s,
                        label=f"{tcm.name} drying",
                        unit_label="s",
                        postfix_width=20,
                        leave=False,
                    )
                    if show_prints
                    else nullcontext(None)
                )
                with progress_bar as pbar:
                    elapsed_s = 0.0
                    while elapsed_s < drying_duration_s:
                        sleep_s = min(
                            wait_step_s, drying_duration_s - elapsed_s)
                        time.sleep(sleep_s)
                        elapsed_s += sleep_s

                        pressure = tcm.read_pressure(echo=False)
                        if pressure is None:
                            pressure_text = "-.-- bar"
                        else:
                            pressure_text = f"{pressure:.2f} bar"

                        if pbar is not None:
                            pbar.update(sleep_s)
                            pbar.set_postfix_str(f"pressure {pressure_text}")
                tcm.close_solenoid(echo=echo)
            finally:
                tcm.set_valve_current(12, echo=echo)
    finally:
        if restore_original_setpoint:
            tcm.set_pressure(
                original_setpoint_bar,
                timeout_s=settle_timeout_s,
                avg_window_s=settle_avg_window_s,
                tolerance_bar=settle_tolerance_bar,
                poll_interval_s=settle_poll_interval_s,
                status_prefix=f"{tcm.name} restoring pressure (pressure",
                status_suffix=")",
                show_status=show_prints,
                print_newline_on_exit=False,
                echo=echo,
            )
        if show_prints:
            print()
