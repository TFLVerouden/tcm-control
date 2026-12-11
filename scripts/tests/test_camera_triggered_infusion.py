"""Proof of concept: let the camera tell the pump when the liquid arrives.

The liquid level in the tubes leading to the substrate is unknown, so the same
infusion volume does not always give the same layer. The idea is to infuse
slowly until the camera sees liquid appear, stop the pump, and only then run the
normal layer protocol (infuse, settle, withdraw).

Choose a test with TEST below. Run them in this order:

1. "camera_speed": how long the camera takes to open and how many frames per
   second the detection loop gets, with and without the live view.
2. "pump_response": no camera. Infuses for a few seconds while polling the
   pump's infused volume, then stops. Shows how long the pump takes to start
   and stop. Note: this is the motor's own count, not the liquid; tube
   compliance or air bubbles can keep liquid moving after the motor stops.
   Test 3 shows that.
3. "detect_and_stop": infuse slowly until the camera sees a change, stop the
   pump at once, then keep watching. Shows the detection delay and whether the
   droplet keeps growing after the stop.
4. "film": test 3 followed by the normal layer protocol, then a film height
   measurement.

Every test saves its data (CSV, plot, images) in a timestamped subfolder of
OUTPUT_DIR. Tests 3 and 4 also save the frames around the stop in frames/
and, at the end of the script, turn them into detection.mp4.
"""

import re
import time
from collections import deque
from pathlib import Path

import cv2
import matplotlib.pyplot as plt
import numpy as np
import tifffile

from tcm_control.camera_window import CameraWindow, to_uint8
from tcm_control.devices import Camera, CoughMachine, SyringePump
from tcm_control.devices.camera import resolve_roi
from tcm_control.devices.syringe_pump import CMD_SET_IRATE, CMD_SET_TVOLUME
from tcm_control.initialise_config import CameraInputs, FilmDetection
from tcm_control.liquid_film import (make_liquid_film, measure_film_properties,
                                     measure_plate_height)
from tcm_utils.file_dialogs import pick_folder
from tcm_utils.io_utils import wait_for_enter
from tcm_utils.plot_style import set_grid, use_tcm_poster_style
from tcm_utils.time_utils import timestamp_str
from tcm_utils.video_maker import make_video

# ------------------------------------------------------------------------------
# Settings
# ------------------------------------------------------------------------------

# Which test to run: "camera_speed", "pump_response", "detect_and_stop", "film"
TEST = "detect_and_stop"

# Folder for the results; None opens a folder picker
OUTPUT_DIR = "C:\\Data\\Tests\\261210_camera_triggered_infusion"

# Camera, light and film detection: the config defaults, as set with
# "Update defaults" in scripts/camera_live_view.py. Change a value here with,
# for example, CAMERA["led_brightness"] = 0.1
CAMERA = CameraInputs().model_dump()
DETECTION = FilmDetection().model_dump()
# Always hand out the newest frame instead of the oldest one in the camera's
# buffer, so a slow loop does not look at frames from the past
USE_RECENT_FRAME = True
SHOW_LIVE = True

# Syringe (same as tcm_config_film.toml)
SYRINGE_VENDOR_CODE = "hm2"
SYRINGE_VOLUME_ML = 100.0
SYRINGE_DIAMETER_MM = 32.573
SYRINGE_GANG = 1
SYRINGE_FORCE_PERCENT = 100

# Test 1: number of frames to time, without and with the live view
NR_SPEED_FRAMES = 200

# Test 2: infuse at this rate for this long, then keep polling after the stop
PUMP_TEST_RATE_ML_MIN = 2.0
PUMP_TEST_RUN_S = 5.0
PUMP_TEST_WATCH_AFTER_STOP_S = 2.0
# Delay between sending a pump command and reading its reply (the driver
# default is 0.2 s); shorter gives more volume samples per second
PUMP_POLL_DELAY_S = 0.1

# Tests 3 and 4: slow "priming" infusion until the liquid is seen
PRIME_RATE_ML_MIN = 1.0
# The pump stops by itself at this volume if nothing is seen
PRIME_MAX_VOLUME_ML = 3.0
# Part of the camera image (after the camera ROI) to watch: (y_start, y_end,
# x_start, x_end); an end of 0 means the full extent, negative values count
# from the far edge, as for the other ROIs
DETECTION_ROI = (0, 0, 0, 0)
# Same change measure as the automatic clean-channel check: blur both images,
# count pixels whose grey level changed by more than PIXEL_THRESHOLD
BLUR_KSIZE = 5
PIXEL_THRESHOLD = 20
# Liquid counts as seen when this fraction of the ROI changed, in this many
# frames in a row
MIN_CHANGED_FRACTION = 0.001
CONSECUTIVE_FRAMES = 2
# Time to measure the image noise before the pump starts
BASELINE_S = 1.0
# Time to keep watching after the stop
WATCH_AFTER_STOP_S = 5.0
# Save every frame from FRAMES_BEFORE_STOP_S before the stop until the end of
# the watch as numbered TIFFs in frames/ (about 0.5 MB each, so ~200 MB for
# 2 s + 5 s). The number in each filename is the "frame" column of
# changed_fraction.csv
SAVE_FRAMES = True
FRAMES_BEFORE_STOP_S = 2.0
# Turn the saved frames into detection.mp4 at the end of the script (needs
# FFmpeg); the video plays this many times slower than real time
MAKE_VIDEO = True
VIDEO_SLOWDOWN = 4.0

# Test 4: layer protocol after the liquid is seen
PAUSE_AFTER_DETECTION = False
INFUSE_VOLUME_ML = 4.5
INFUSE_RATE_ML_MIN = 20.0
WITHDRAW_VOLUME_ML = 3.55
WITHDRAW_RATE_ML_MIN = 5.0
FILM_SETTLING_TIME_S = 30.0


# ------------------------------------------------------------------------------
# Helpers (used by several tests)
# ------------------------------------------------------------------------------

def write_now(pump: SyringePump, command: str) -> None:
    """Send a pump command without waiting for the reply.

    The driver's normal send sleeps PUMP_POLL_DELAY_S after writing; for
    "irun" and "stop" we want to carry on watching straight away. The reply is
    thrown away by the next read_infused_volume_ml call.
    """
    pump.ser.write(f"{command}\r".encode("ascii"))
    pump.ser.flush()


def read_infused_volume_ml(pump: SyringePump) -> float | None:
    """Ask the pump how much it has infused since the last clear, in mL."""
    # Drop replies to earlier write_now commands
    pump.ser.read_all()
    response = pump._sanitize_response_text(pump._send("ivolume"))
    # Replies look like "0.1234 ml" or "12.34 ul", possibly with a prompt
    match = re.search(r"(\d+(?:\.\d+)?(?:[eE]-?\d+)?)\s*(ml|ul|nl|pl)",
                      response, re.IGNORECASE)
    if match is None:
        return None
    to_ml = {"ml": 1.0, "ul": 1e-3, "nl": 1e-6, "pl": 1e-9}
    return float(match.group(1)) * to_ml[match.group(2).lower()]


def infuse_until_detected(pump: SyringePump, camera: Camera,
                          background: np.ndarray, out_dir: Path) -> dict:
    """Infuse slowly until the camera sees a change, then stop the pump.

    Keeps watching for WATCH_AFTER_STOP_S after the stop. Saves a CSV and plot
    of the changed fraction over time, the detection and final frames, and
    (with SAVE_FRAMES) every frame around the stop. Returns the timings and
    volumes, and what make_detection_video needs.
    """
    y0, y1, x0, x1 = resolve_roi(DETECTION_ROI, *background.shape[:2])
    ksize = (BLUR_KSIZE, BLUR_KSIZE)
    background_blur = cv2.GaussianBlur(
        to_uint8(background)[y0:y1, x0:x1], ksize, 0)
    window = CameraWindow("Liquid detection", out_dir) if SHOW_LIVE else None

    # Rows of (time since pump start, changed fraction, phase); a row's index
    # is its frame number
    log: list[tuple[float, float, str]] = []
    # Frames kept for saving, as (frame number, frame). Before the stop only
    # the last FRAMES_BEFORE_STOP_S are kept, so a long infusion does not fill
    # the memory
    kept_frames: deque[tuple[int, np.ndarray]] = deque()

    # Grab one frame, compare it with the background and show it
    def grab() -> tuple[np.ndarray, float]:
        frame = to_uint8(camera.capture_frame())
        difference = cv2.absdiff(
            cv2.GaussianBlur(frame[y0:y1, x0:x1], ksize, 0), background_blur)
        changed = difference > PIXEL_THRESHOLD
        fraction = float(np.count_nonzero(changed) / changed.size)
        if window is not None:
            # Grey frame with the changed pixels in red
            display = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
            display[y0:y1, x0:x1][changed] = (0, 0, 255)
            window.show(display, frame, status=f"Changed pixels: {fraction:.3%} "
                        f"(limit {MIN_CHANGED_FRACTION:.3%})")
            window.process_events()
        return frame, fraction

    # --------------------------------------------------------------------------
    # 1. Measure the image noise while nothing moves
    # --------------------------------------------------------------------------
    start = time.perf_counter()
    while time.perf_counter() - start < BASELINE_S:
        _, fraction = grab()
        log.append((time.perf_counter() - start -
                   BASELINE_S, fraction, "baseline"))
    baseline_max = max(row[1] for row in log)
    print(f"Image noise: up to {baseline_max:.4%} of pixels changed "
          f"(detection limit {MIN_CHANGED_FRACTION:.4%})")
    if baseline_max >= MIN_CHANGED_FRACTION:
        raise RuntimeError(
            "The image changes too much without any infusion. Raise "
            "MIN_CHANGED_FRACTION or PIXEL_THRESHOLD, or check the light.")

    # --------------------------------------------------------------------------
    # 2. Start the pump; prepare everything first so "irun" is the last step
    # --------------------------------------------------------------------------
    pump.clear_previous_command_state()
    pump._send(f"{CMD_SET_IRATE} {PRIME_RATE_ML_MIN:g} m/m")
    pump._send(f"{CMD_SET_TVOLUME} {PRIME_MAX_VOLUME_ML:g} m")
    print(f"Infusing at {PRIME_RATE_ML_MIN:g} mL/min until liquid is seen "
          f"(at most {PRIME_MAX_VOLUME_ML:g} mL)...")
    t_run = time.perf_counter()
    write_now(pump, "irun")

    # --------------------------------------------------------------------------
    # 3. Watch until enough frames in a row show a change
    # --------------------------------------------------------------------------
    timeout_s = PRIME_MAX_VOLUME_ML / PRIME_RATE_ML_MIN * 60 + 5
    nr_in_a_row = 0
    while nr_in_a_row < CONSECUTIVE_FRAMES:
        frame, fraction = grab()
        t = time.perf_counter() - t_run
        log.append((t, fraction, "infusing"))
        if SAVE_FRAMES:
            kept_frames.append((len(log) - 1, frame))
            while log[kept_frames[0][0]][0] < t - FRAMES_BEFORE_STOP_S:
                kept_frames.popleft()
        nr_in_a_row = nr_in_a_row + 1 if fraction >= MIN_CHANGED_FRACTION else 0
        if t > timeout_s:
            write_now(pump, "stop")
            raise RuntimeError(
                f"Nothing seen after {PRIME_MAX_VOLUME_ML:g} mL. Check "
                "DETECTION_ROI and the thresholds, or the tubes.")

    # Stop the pump straight away, before anything else
    write_now(pump, "stop")
    t_stop = time.perf_counter() - t_run
    detection_frame = frame
    print(f"Liquid seen after {t_stop:.2f} s; pump stopped.")

    # --------------------------------------------------------------------------
    # 4. Keep watching after the stop
    # --------------------------------------------------------------------------
    while time.perf_counter() - t_run - t_stop < WATCH_AFTER_STOP_S:
        frame, fraction = grab()
        log.append((time.perf_counter() - t_run, fraction, "stopped"))
        if SAVE_FRAMES:
            kept_frames.append((len(log) - 1, frame))
    if window is not None:
        window.close()

    # --------------------------------------------------------------------------
    # 5. Ask the pump what it infused, then save and report
    # --------------------------------------------------------------------------
    infused_ml = read_infused_volume_ml(pump)
    tifffile.imwrite(out_dir / "detection_frame.tif", detection_frame)
    tifffile.imwrite(out_dir / "after_stop_frame.tif", frame)
    times = np.array([row[0] for row in log])
    fractions = np.array([row[1] for row in log])
    phases = np.array([row[2] for row in log])
    with open(out_dir / "changed_fraction.csv", "w") as file:
        file.write("frame,time_since_irun_s,changed_fraction,phase\n")
        for frame_number, (t, fraction, phase) in enumerate(log):
            file.write(f"{frame_number},{t:.4f},{fraction:.6f},{phase}\n")
    frames_dir = out_dir / "frames"
    if SAVE_FRAMES:
        print(f"Saving {len(kept_frames)} frames to {frames_dir}...")
        frames_dir.mkdir()
        for frame_number, kept in kept_frames:
            tifffile.imwrite(
                frames_dir / f"frame_{frame_number:06d}.tif", kept)

    # Frame intervals during infusion show how fast the loop really ran
    intervals = np.diff(times[phases == "infusing"])
    stopped = phases == "stopped"
    result = {
        "time_to_detection_s": t_stop,
        "volume_from_rate_ml": PRIME_RATE_ML_MIN * t_stop / 60,
        "volume_from_pump_ml": infused_ml,
        "fraction_at_stop": float(fractions[~stopped][-1]),
        "fraction_after_watch": float(fractions[stopped][-1]),
        "median_frame_interval_ms": float(np.median(intervals) * 1000)
        if intervals.size else float("nan"),
    }
    # For make_detection_video: frame times, so its labels show time since irun
    video_info = {
        "frames_dir": frames_dir,
        "first_frame_s": log[kept_frames[0][0]][0] if kept_frames else 0.0,
        "frame_rate_hz": 1 / float(np.median(np.diff(times[~(phases == "baseline")]))),
    }
    for key, value in result.items():
        print(f"  {key}: {value}")

    # Plot the changed fraction over time with the stop marked
    use_tcm_poster_style()
    fig, ax = plt.subplots()
    for phase in ["baseline", "infusing", "stopped"]:
        ax.plot(times[phases == phase], fractions[phases == phase] * 100,
                ".-", label=phase)
    ax.axhline(MIN_CHANGED_FRACTION * 100, color="grey", linestyle="--",
               label="detection limit")
    ax.axvline(t_stop, color="black", linestyle=":", label="stop sent")
    ax.set_xlabel("Time since irun (s)")
    ax.set_ylabel("Changed pixels (%)")
    set_grid(ax)
    ax.legend()
    # Saved only; the caller shows it at the end, so the layer is not held up
    fig.savefig(out_dir / "changed_fraction.png", bbox_inches="tight")
    return result | video_info


def make_detection_video(result: dict, out_dir: Path) -> None:
    """Turn the frames saved by infuse_until_detected into detection.mp4.

    The label on each frame is the time since irun; the stop was sent at
    result["time_to_detection_s"].
    """
    if not (SAVE_FRAMES and MAKE_VIDEO):
        return
    print(f"Making a video; the pump stop was sent at "
          f"{result['time_to_detection_s']:.2f} s")
    make_video(
        result["frames_dir"],
        recording_frame_rate=result["frame_rate_hz"],
        time_offset_s=result["first_frame_s"],
        scale_bar_calibration_path="calibration//camera//calibration_grid_500um_261210_151150_metadata.json",
        scale_bar_length=1.0,
        scale_bar_unit="mm",
        scale_bar_location="upper right",
        # make_video plays at recording rate x this value, so a fraction
        # slows the video down
        time_stretch_s_per_s=1 / VIDEO_SLOWDOWN,
        time_label_unit="s",
        output_path=out_dir / "detection.mp4",
        confirm=False,
        show_preview=False,
    )


# ------------------------------------------------------------------------------
# Main script
# ------------------------------------------------------------------------------

if __name__ == "__main__":
    # --------------------------------------------------------------------------
    # 1. Make an output folder for this test
    # --------------------------------------------------------------------------
    base_dir = Path(OUTPUT_DIR) if OUTPUT_DIR is not None else pick_folder(
        key="tcm_camera_triggered_infusion",
        title="Select folder for camera-triggered infusion tests")
    out_dir = base_dir / f"{timestamp_str()}_{TEST}"
    out_dir.mkdir(parents=True)
    print(f"Saving results to {out_dir}")

    pump = None
    camera = None
    tcm = None
    try:
        # ----------------------------------------------------------------------
        # 2. Connect to the devices this test needs
        # ----------------------------------------------------------------------
        if TEST != "pump_response":
            tcm = CoughMachine()
            camera = Camera(exposure_us=CAMERA["camera_exposure_us"],
                            output_dir=out_dir, roi=CAMERA["roi"],
                            flip=CAMERA["flip"], gain_db=CAMERA["camera_gain_db"])
        if TEST != "camera_speed":
            pump = SyringePump(SYRINGE_VENDOR_CODE, SYRINGE_VOLUME_ML,
                               SYRINGE_DIAMETER_MM, SYRINGE_GANG,
                               SYRINGE_FORCE_PERCENT)

        # Open the camera and start acquisition, timing each step
        if camera is not None:
            t0 = time.perf_counter()
            camera.open()
            t_open = time.perf_counter() - t0
            if USE_RECENT_FRAME:
                # Must be set before acquisition starts
                camera._cam.enable_recent_frame()
            t0 = time.perf_counter()
            camera.start()
            t_start = time.perf_counter() - t0
            tcm.set_light(CAMERA["led_brightness"])
            t0 = time.perf_counter()
            background = camera.capture_frame()
            t_first = time.perf_counter() - t0
            print(f"Camera open {t_open:.2f} s, start acquisition "
                  f"{t_start:.2f} s, first frame {t_first:.3f} s")

        # ----------------------------------------------------------------------
        # 3. Run the chosen test
        # ----------------------------------------------------------------------
        if TEST == "camera_speed":
            # Time frames without and with the live view
            for show in [False, True]:
                intervals = []
                window = CameraWindow(
                    "Camera speed", out_dir) if show else None
                previous = time.perf_counter()
                for _ in range(NR_SPEED_FRAMES):
                    frame = to_uint8(camera.capture_frame())
                    if window is not None:
                        window.show(frame)
                        window.process_events()
                    now = time.perf_counter()
                    intervals.append(now - previous)
                    previous = now
                if window is not None:
                    window.close()
                intervals_ms = np.array(intervals) * 1000
                print(f"Live view {'on ' if show else 'off'}: median "
                      f"{np.median(intervals_ms):.1f} ms per frame "
                      f"({1000 / np.median(intervals_ms):.0f} fps), "
                      f"slowest {intervals_ms.max():.1f} ms")

        elif TEST == "pump_response":
            # Prepare the infusion, then start it and poll the volume, with a
            # shorter reply delay to get more samples
            pump.command_delay_s = PUMP_POLL_DELAY_S
            pump.clear_previous_command_state()
            pump._send(f"{CMD_SET_IRATE} {PUMP_TEST_RATE_ML_MIN:g} m/m")
            pump._send(f"{CMD_SET_TVOLUME} {PRIME_MAX_VOLUME_ML:g} m")
            samples: list[tuple[float, float]] = []
            t_run = time.perf_counter()
            write_now(pump, "irun")
            while time.perf_counter() - t_run < PUMP_TEST_RUN_S:
                volume = read_infused_volume_ml(pump)
                if volume is not None:
                    samples.append((time.perf_counter() - t_run, volume))
            write_now(pump, "stop")
            t_stop = time.perf_counter() - t_run
            while time.perf_counter() - t_run < t_stop + PUMP_TEST_WATCH_AFTER_STOP_S:
                volume = read_infused_volume_ml(pump)
                if volume is not None:
                    samples.append((time.perf_counter() - t_run, volume))
            times = np.array([s[0] for s in samples])
            volumes = np.array([s[1] for s in samples])
            np.savetxt(out_dir / "pump_volume.csv", np.column_stack([times, volumes]),
                       delimiter=",", header="time_since_irun_s,infused_ml",
                       comments="")

            # Fit a line to the running part (volume above zero, before stop)
            running = (volumes > 0) & (times < t_stop)
            slope, intercept = np.polyfit(times[running], volumes[running], 1)
            start_delay_s = -intercept / slope
            volume_at_stop = slope * t_stop + intercept
            # The last time the volume still went up shows when it stopped
            increased = np.flatnonzero(np.diff(volumes) > 0)
            last_increase_s = times[increased[-1] +
                                    1] if increased.size else float("nan")
            print(f"Polled {len(samples)} samples "
                  f"({len(samples) / times[-1]:.1f} per second)")
            print(f"Rate: set {PUMP_TEST_RATE_ML_MIN:g} mL/min, "
                  f"measured {slope * 60:.3f} mL/min")
            print(f"Start delay after irun: {start_delay_s * 1000:.0f} ms")
            print(f"Stop sent at {t_stop:.2f} s; volume last rose at "
                  f"{last_increase_s:.2f} s "
                  f"({(last_increase_s - t_stop) * 1000:.0f} ms after the stop, "
                  f"limited by the sample interval)")
            print(f"Volume: {volume_at_stop * 1000:.1f} uL expected at stop, "
                  f"{volumes[-1] * 1000:.1f} uL final "
                  f"({(volumes[-1] - volume_at_stop) * 1000:+.1f} uL overshoot)")

            # Plot volume over time with the fit and stop marked
            use_tcm_poster_style()
            fig, ax = plt.subplots()
            ax.plot(times, volumes * 1000, ".", label="pump ivolume")
            fit_t = np.array([start_delay_s, t_stop])
            ax.plot(fit_t, (slope * fit_t + intercept)
                    * 1000, "-", label="fit")
            ax.axvline(t_stop, color="black", linestyle=":", label="stop sent")
            ax.set_xlabel("Time since irun (s)")
            ax.set_ylabel("Infused volume (uL)")
            set_grid(ax)
            ax.legend()
            fig.savefig(out_dir / "pump_volume.png", bbox_inches="tight")
            plt.show()

        elif TEST == "detect_and_stop":
            tifffile.imwrite(out_dir / "background.tif", background)
            detection = infuse_until_detected(
                pump, camera, background, out_dir)
            make_detection_video(detection, out_dir)
            plt.show()

        elif TEST == "film":
            # Use the background as the empty-channel image for the plate
            empty_path = out_dir / "empty_channel.tif"
            tifffile.imwrite(empty_path, background)
            plate_measurement = measure_plate_height(empty_path, DETECTION)

            # Fill the tubes up to the substrate
            detection = infuse_until_detected(
                pump, camera, background, out_dir)
            if PAUSE_AFTER_DETECTION:
                wait_for_enter(
                    "Press ENTER to start the layer or press Ctrl+C to cancel...")

            # Normal layer protocol, counted from the moment liquid was seen
            make_liquid_film(
                pump, camera, tcm,
                infuse_volume_ml=INFUSE_VOLUME_ML,
                infuse_rate_ml_min=INFUSE_RATE_ML_MIN,
                withdraw_volume_ml=WITHDRAW_VOLUME_ML,
                withdraw_rate_ml_min=WITHDRAW_RATE_ML_MIN,
                settling_time_s=FILM_SETTLING_TIME_S,
                brightness=CAMERA["led_brightness"],
            )

            # Measure the layer
            tcm.set_light(CAMERA["led_brightness"])
            final_path = camera.snapshot(filename="final_film")
            film_height_mm, film_error_mm, contact_angle_deg, _ = measure_film_properties(
                final_path, plate_measurement, CAMERA["scale_mm_per_px"], out_dir,
                DETECTION)
            print(f"Film height: {film_height_mm} ± {film_error_mm} mm; "
                  f"contact angle: {contact_angle_deg} deg")
            # Only now, so making the video does not hold up the layer
            make_detection_video(detection, out_dir)
            plt.show()

        else:
            raise ValueError(f"Unknown TEST {TEST!r}; choose camera_speed, "
                             "pump_response, detect_and_stop or film.")

    # --------------------------------------------------------------------------
    # 4. Always stop the pump, switch off the light and release the devices
    # --------------------------------------------------------------------------
    finally:
        try:
            if pump is not None:
                pump.stop()
        finally:
            try:
                if tcm is not None:
                    tcm.set_light(0)
                    tcm.close()
            finally:
                if camera is not None:
                    camera.close()
