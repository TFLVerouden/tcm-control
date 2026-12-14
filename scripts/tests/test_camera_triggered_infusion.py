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
   measurement. With SWITCH_AT_DETECTION the pump does not stop at detection
   but switches straight to the layer infusion (see test 5).
5. "rate_switch": no camera. Infuses slowly, then switches to the layer rate
   and a new target volume without stopping first (or with a quick stop and
   restart, see SWITCH_METHOD). Shows whether the pump accepts the change while
   running, how long the switch takes, and whether it stops at the new target.
   The idea: in the film test, switch at the moment of detection instead of
   stopping, so the liquid never pulls back.

Every test saves its data (CSV, plot, images) in a timestamped subfolder of
OUTPUT_DIR. Tests 3 and 4 do NR_RUNS runs in a row, each in its own run<N>/
folder, and clean the channel between runs. They save the frames around the
stop in frames/, turn them into detection.mp4 at the end of each run, and then
delete the frames (unless KEEP_FRAMES).
"""

import gc
import re
import shutil
import time
from collections import deque
from pathlib import Path

import cv2
import matplotlib.pyplot as plt
import numpy as np
import tifffile

from tcm_control.camera_window import CameraWindow, to_uint8
from tcm_control.clean_channel import clean_channel
from tcm_control.devices import Camera, CoughMachine, SyringePump
from tcm_control.devices.camera import resolve_roi
from tcm_control.devices.syringe_pump import CMD_SET_IRATE, CMD_SET_TVOLUME
from tcm_control.imaging import take_snapshot
from tcm_control.initialise_config import (CameraInputs, CleanChannel,
                                           FilmDetection)
from tcm_control.liquid_film import (make_liquid_film, measure_film_properties,
                                     measure_plate_height)
from tcm_utils.file_dialogs import pick_folder
from tcm_utils.io_utils import wait_for_enter, wait_with_progress
from tcm_utils.plot_style import set_grid, use_tcm_poster_style
from tcm_utils.time_utils import timestamp_str
from tcm_utils.video_maker import make_video

# ------------------------------------------------------------------------------
# Settings
# ------------------------------------------------------------------------------

# Which test to run: "camera_speed", "pump_response", "detect_and_stop", "film",
# "rate_switch"
TEST = "film"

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

# Tests 3 and 4: number of runs in a row, with a channel cleaning in between
# (not after the last run)
NR_RUNS = 3
# Cleaning between runs (same as scripts/run_cleaning_routine.py)
CLEAN_BURST_PRESSURE_BAR = 5
CLEAN_BURST_DURATION_S = 2.5
CLEAN_BURST_REPETITIONS = 3
CLEAN_DRYING_PRESSURE_BAR = 2.5
CLEAN_DRYING_DURATION_S = 30
CLEAN_DRYING_VALVE_CURRENT_MA = 13
# Cleaning nozzle ("Henry") at the front: opens LEAD_S before the main valves
# and closes CLOSE_BEFORE_END_S before them
CLEAN_NOZZLE_ENABLED = True
CLEAN_NOZZLE_LEAD_S = 1.0
CLEAN_NOZZLE_CLOSE_BEFORE_END_S = 0.5
# The cleaned channel is compared with the run's background (the empty channel
# before the infusion), using the config's auto-approve settings; if it differs
# too much, you are asked whether it is clean (after a double beep)
CLEANING = CleanChannel().model_dump()

# Tests 3 and 4: slow "priming" infusion until the liquid is seen
PRIME_RATE_ML_MIN = 0.25
# The pump stops by itself at this volume if nothing is seen
PRIME_MAX_VOLUME_ML = 1.0
# Part of the camera image (after the camera ROI) to watch: (y_start, y_end,
# x_start, x_end); an end of 0 means the full extent, negative values count
# from the far edge, as for the other ROIs
# The droplet first pops up at x 610-685 px just above the substrate surface
# (y ~350 px); this window around it leaves out changes elsewhere, like the one
# beyond the channel's right wall that triggered too early on 261214. MIN_
# CHANGED_FRACTION is a fraction of this window (0.1 % = 60 px)
DETECTION_ROI = (250, 0, 450, 850)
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
WATCH_AFTER_STOP_S = 15.0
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
# Keep the frame TIFFs after the video is made; False deletes frames/ once
# detection.mp4 exists (detection_frame.tif, after_stop_frame.tif and
# background.tif are always kept)
KEEP_FRAMES = False

# Test 4: layer protocol after the liquid is seen
# True: at detection, switch straight to the layer rate and volume without
# stopping (the 4.5 mL counts from the moment liquid is seen). False: stop at
# detection, watch for WATCH_AFTER_STOP_S, then run the normal layer protocol
SWITCH_AT_DETECTION = True
# Only without SWITCH_AT_DETECTION: wait for ENTER before the layer starts
PAUSE_AFTER_DETECTION = False
INFUSE_VOLUME_ML = 4.5
INFUSE_RATE_ML_MIN = 20.0
WITHDRAW_VOLUME_ML = 3.55
WITHDRAW_RATE_ML_MIN = 5.0
FILM_SETTLING_TIME_S = 30.0

# Test 5: infuse at the slow rate, switch after SWITCH_AFTER_S to the fast rate
# and infuse SWITCH_EXTRA_VOLUME_ML more. This liquid ends up on the substrate,
# so keep it small (0.5 mL takes 1.5 s at 20 mL/min) and clean afterwards
SWITCH_SLOW_RATE_ML_MIN = 0.25
SWITCH_AFTER_S = 3.0
SWITCH_FAST_RATE_ML_MIN = INFUSE_RATE_ML_MIN
SWITCH_EXTRA_VOLUME_ML = 0.5
# "on_the_fly": send the new rate and target while the pump runs
# "stop_restart": stop, send the new rate and target, then irun again
SWITCH_METHOD = "on_the_fly"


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
                          background: np.ndarray, out_dir: Path,
                          switch: bool = False) -> dict:
    """Infuse slowly until the camera sees a change, then stop the pump.

    With switch=True the pump does not stop: it switches to INFUSE_RATE_ML_MIN
    with a target of INFUSE_VOLUME_ML more than it has infused so far, and is
    still running when this function returns.

    Keeps watching for WATCH_AFTER_STOP_S after the stop or switch. Saves a CSV
    and plot of the changed fraction over time, the detection and final frames,
    and (with SAVE_FRAMES) every frame around the stop. Returns the timings and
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
    # 2. Start the pump
    # --------------------------------------------------------------------------
    # The driver clears the old state, sets rate and safety target, sends irun,
    # then checks the pump status and retries once if it is not infusing. A
    # bare irun was sometimes ignored after the previous run's withdrawal
    print(f"Infusing at {PRIME_RATE_ML_MIN:g} mL/min until liquid is seen "
          f"(at most {PRIME_MAX_VOLUME_ML:g} mL)...")
    if not pump.infuse(PRIME_MAX_VOLUME_ML, PRIME_RATE_ML_MIN,
                       wait_for_completion=False, log_info=False):
        raise RuntimeError(
            "The pump did not start infusing (see the SyringePump error above). "
            "Check the syringe and the pump display, then run again.")
    # Times count from here; the pump has been running for about one status
    # check (0.2 s) already
    t_run = time.perf_counter()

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

    detection_frame = frame
    if not switch:
        # Stop the pump straight away, before anything else
        write_now(pump, "stop")
        t_stop = time.perf_counter() - t_run
        target_ml = None
        print(f"Liquid seen after {t_stop:.2f} s; pump stopped.")
    else:
        # Ask how much is infused so far, and add what the slow rate added
        # while the pump answered. The new target counts from the first irun,
        # so it is that volume plus the layer volume
        t_query = time.perf_counter() - t_run
        v_query = read_infused_volume_ml(pump)
        t_stop = time.perf_counter() - t_run
        v_switch = v_query + PRIME_RATE_ML_MIN / 60 * (t_stop - t_query)
        target_ml = v_switch + INFUSE_VOLUME_ML
        # Rate first, so the layer infusion starts as early as possible; the
        # rate_switch test showed the pump accepts both while running
        for command in [f"{CMD_SET_IRATE} {INFUSE_RATE_ML_MIN:g} m/m",
                        f"{CMD_SET_TVOLUME} {target_ml:.4f} m"]:
            reply = pump._decode_response(pump._send(command))[0]
            if pump._is_error_text(reply):
                write_now(pump, "stop")
                raise RuntimeError(f"The pump refused {command!r} while "
                                   f"running ({reply}); it has been stopped.")
        print(f"Liquid seen after {t_stop:.2f} s at {v_switch * 1000:.1f} uL; "
              f"switched to {INFUSE_RATE_ML_MIN:g} mL/min until "
              f"{target_ml * 1000:.1f} uL.")
    after_phase = "switched" if switch else "stopped"

    # --------------------------------------------------------------------------
    # 4. Keep watching after the stop or switch
    # --------------------------------------------------------------------------
    while time.perf_counter() - t_run - t_stop < WATCH_AFTER_STOP_S:
        frame, fraction = grab()
        log.append((time.perf_counter() - t_run, fraction, after_phase))
        if SAVE_FRAMES:
            kept_frames.append((len(log) - 1, frame))
    if window is not None:
        window.close()

    # --------------------------------------------------------------------------
    # 5. Ask the pump what it infused, then save and report
    # --------------------------------------------------------------------------
    # After a switch the pump may still be running, so keep the volume at
    # the switch instead
    infused_ml = v_switch if switch else read_infused_volume_ml(pump)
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
    stopped = phases == after_phase
    result = {
        "time_to_detection_s": t_stop,
        "target_ml": target_ml,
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
    for phase in ["baseline", "infusing", after_phase]:
        ax.plot(times[phases == phase], fractions[phases == phase] * 100,
                ".-", label=phase)
    ax.axhline(MIN_CHANGED_FRACTION * 100, color="grey", linestyle="--",
               label="detection limit")
    ax.axvline(t_stop, color="black", linestyle=":",
               label="switch sent" if switch else "stop sent")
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
    print(f"Making a video; the pump stop or switch was sent at "
          f"{result['time_to_detection_s']:.2f} s")
    # The closed camera windows (detection, cleaning check) leave Tk objects
    # behind that Python only deletes at its next garbage collection. If that
    # happens in one of make_video's frame-loading threads, Tk crashes the
    # program ("Tcl_AsyncDelete: async handler deleted by the wrong thread").
    # Collect them here, in the main thread, before those threads start
    gc.collect()
    video_path = make_video(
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

    # Only delete the frames once the video is really there
    if not KEEP_FRAMES and video_path is not None and Path(video_path).exists():
        shutil.rmtree(result["frames_dir"])
        print(f"Deleted the frames in {result['frames_dir']}; the video is "
              f"{Path(video_path).name}")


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
        if TEST not in ["pump_response", "rate_switch"]:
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

        elif TEST in ["detect_and_stop", "film"]:
            for run in range(1, NR_RUNS + 1):
                # Each run gets its own folder; camera snapshots go there too
                run_dir = out_dir / f"run{run}"
                run_dir.mkdir()
                camera.output_dir = run_dir
                print(f"\n===== Run {run} of {NR_RUNS} =====")

                # Fresh background of the empty channel; the previous run's
                # snapshots and cleaning switched the light off
                tcm.set_light(CAMERA["led_brightness"])
                background = camera.capture_frame()
                background_path = run_dir / "background.tif"
                tifffile.imwrite(background_path, background)

                if TEST == "detect_and_stop":
                    detection = infuse_until_detected(
                        pump, camera, background, run_dir)
                else:
                    # The background is the empty-channel image for the plate
                    plate_measurement = measure_plate_height(
                        background_path, DETECTION)

                    # Fill the tubes up to the substrate
                    detection = infuse_until_detected(pump, camera, background, run_dir,
                                                      switch=SWITCH_AT_DETECTION)

                    if SWITCH_AT_DETECTION:
                        # The layer infusion is already running: wait until the pump
                        # reaches its target, judged by its infused volume (that is
                        # what the rate_switch test checked)
                        target_ml = detection["target_ml"]
                        timeout_s = INFUSE_VOLUME_ML / INFUSE_RATE_ML_MIN * 60 + 10
                        t_wait = time.perf_counter()
                        while (read_infused_volume_ml(pump) or 0.0) < target_ml - 0.001:
                            if time.perf_counter() - t_wait > timeout_s:
                                raise RuntimeError(
                                    f"The pump did not reach {target_ml * 1000:.1f} uL "
                                    "in time; check the pump and the syringe.")
                            time.sleep(0.2)
                        print(f"Layer infusion done ({INFUSE_VOLUME_ML:g} mL since the "
                              "liquid was seen)")

                        # Rest of the normal layer protocol (as in make_liquid_film):
                        # settle, withdraw, settle, with a snapshot after each step
                        brightness = CAMERA["led_brightness"]
                        take_snapshot(camera, tcm, filename="film_after_infusion",
                                      brightness=brightness)
                        wait_with_progress(FILM_SETTLING_TIME_S,
                                           label="Waiting for layer to settle...")
                        take_snapshot(camera, tcm, filename="film_after_settling",
                                      brightness=brightness)
                        print(f"Withdrawing {WITHDRAW_VOLUME_ML:g} mL at "
                              f"{WITHDRAW_RATE_ML_MIN:g} mL/min")
                        if not pump.withdraw(volume_ml=WITHDRAW_VOLUME_ML,
                                             rate_ml_min=WITHDRAW_RATE_ML_MIN):
                            raise RuntimeError(
                                "Layer creation aborted: withdrawal failed.")
                        take_snapshot(camera, tcm, filename="film_after_withdrawal",
                                      brightness=brightness)
                        wait_with_progress(FILM_SETTLING_TIME_S,
                                           label="Waiting for layer to settle...")
                    else:
                        if PAUSE_AFTER_DETECTION:
                            wait_for_enter("Press ENTER to start the layer or press "
                                           "Ctrl+C to cancel...")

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
                        final_path, plate_measurement, CAMERA["scale_mm_per_px"], run_dir,
                        DETECTION)
                    print(f"Film height: {film_height_mm} ± {film_error_mm} mm; "
                          f"contact angle: {contact_angle_deg} deg")

                # Only now, so making the video does not hold up the layer
                make_detection_video(detection, run_dir)
                # Show the plots of a single run; with several, only save them
                if NR_RUNS == 1:
                    plt.show()
                else:
                    plt.close("all")

                # ------------------------------------------------------------
                # Clean the channel before the next run
                # ------------------------------------------------------------
                if run < NR_RUNS:
                    print("Cleaning the channel before the next run...")
                    clean_channel(
                        tcm,
                        camera=camera,
                        brightness=CAMERA["led_brightness"],
                        burst_pressure_bar=CLEAN_BURST_PRESSURE_BAR,
                        burst_duration_s=CLEAN_BURST_DURATION_S,
                        burst_repetitions=CLEAN_BURST_REPETITIONS,
                        cleaning_nozzle_enabled=CLEAN_NOZZLE_ENABLED,
                        cleaning_nozzle_lead_s=CLEAN_NOZZLE_LEAD_S,
                        cleaning_nozzle_close_before_end_s=CLEAN_NOZZLE_CLOSE_BEFORE_END_S,
                        drying_pressure_bar=CLEAN_DRYING_PRESSURE_BAR,
                        drying_duration_s=CLEAN_DRYING_DURATION_S,
                        drying_valve_current_ma=CLEAN_DRYING_VALVE_CURRENT_MA,
                        reference_image_path=background_path,
                        pixel_threshold=CLEANING["auto_approve_pixel_threshold"],
                        max_changed_fraction=CLEANING["auto_approve_max_changed_fraction"],
                    )

        elif TEST == "rate_switch":
            # Poll the infused volume until a given time since irun
            def poll_volume_until(end_s: float) -> None:
                while time.perf_counter() - t_run < end_s:
                    volume = read_infused_volume_ml(pump)
                    if volume is not None:
                        samples.append((time.perf_counter() - t_run, volume))

            # Start slowly, as in the detection step, with the same safety
            # target; shorter reply delay for more samples
            pump.command_delay_s = PUMP_POLL_DELAY_S
            pump.clear_previous_command_state()
            pump._send(f"{CMD_SET_IRATE} {SWITCH_SLOW_RATE_ML_MIN:g} m/m")
            pump._send(f"{CMD_SET_TVOLUME} {PRIME_MAX_VOLUME_ML:g} m")
            samples: list[tuple[float, float]] = []
            t_run = time.perf_counter()
            write_now(pump, "irun")
            print(f"Infusing at {SWITCH_SLOW_RATE_ML_MIN:g} mL/min for "
                  f"{SWITCH_AFTER_S:g} s...")
            poll_volume_until(SWITCH_AFTER_S)

            # ------------------------------------------------------------------
            # Switch: the new target counts from the first irun, so it is the
            # volume so far plus the extra volume. The volume so far is the
            # last sample plus what the slow rate added since
            # ------------------------------------------------------------------
            t_switch = time.perf_counter() - t_run
            t_last, v_last = samples[-1]
            v_switch = v_last + SWITCH_SLOW_RATE_ML_MIN / \
                60 * (t_switch - t_last)
            target_ml = v_switch + SWITCH_EXTRA_VOLUME_ML
            if SWITCH_METHOD == "on_the_fly":
                commands = [f"{CMD_SET_IRATE} {SWITCH_FAST_RATE_ML_MIN:g} m/m",
                            f"{CMD_SET_TVOLUME} {target_ml:.4f} m"]
            elif SWITCH_METHOD == "stop_restart":
                commands = ["stop",
                            f"{CMD_SET_IRATE} {SWITCH_FAST_RATE_ML_MIN:g} m/m",
                            f"{CMD_SET_TVOLUME} {target_ml:.4f} m",
                            "irun"]
            else:
                raise ValueError(f"Unknown SWITCH_METHOD {SWITCH_METHOD!r}; "
                                 "choose on_the_fly or stop_restart.")
            # Send each command and keep the pump's reply, to see whether it
            # refused anything while running
            replies: list[tuple[float, str, str]] = []
            for command in commands:
                reply = pump._send(command)
                replies.append((time.perf_counter() - t_run, command,
                                pump._decode_response(reply)[0]))
            t_switch_done = time.perf_counter() - t_run
            print(f"Switch sent at {t_switch:.2f} s (took "
                  f"{(t_switch_done - t_switch) * 1000:.0f} ms); new target "
                  f"{target_ml * 1000:.1f} uL")
            for t, command, reply in replies:
                print(f"  {t:.3f} s  {command!r}: {reply}")

            # Keep polling until the pump should have stopped by itself, plus
            # a little; then stop it anyway, in case it ignored the new target
            t_expected_end = t_switch + SWITCH_EXTRA_VOLUME_ML / SWITCH_FAST_RATE_ML_MIN * 60
            poll_volume_until(t_expected_end + PUMP_TEST_WATCH_AFTER_STOP_S)
            write_now(pump, "stop")
            t_safety_stop = time.perf_counter() - t_run

            # Save the samples and the replies
            times = np.array([s[0] for s in samples])
            volumes = np.array([s[1] for s in samples])
            np.savetxt(out_dir / "pump_volume.csv", np.column_stack([times, volumes]),
                       delimiter=",", header="time_since_irun_s,infused_ml",
                       comments="")
            with open(out_dir / "switch_replies.csv", "w") as file:
                file.write("time_since_irun_s,command,reply\n")
                for t, command, reply in replies:
                    file.write(f"{t:.4f},{command},\"{reply}\"\n")

            # ------------------------------------------------------------------
            # Analyse: a line through the slow part and one through the fast
            # part; where they cross is when the new rate took over
            # ------------------------------------------------------------------
            slow = (volumes > 0) & (times < t_switch)
            slow_slope, slow_intercept = np.polyfit(
                times[slow], volumes[slow], 1)
            # Fast part: from a little after the switch until 90% of the extra
            # volume, so the start and end ramps are left out
            fast = ((times > t_switch_done + 0.2)
                    & (volumes < v_switch + 0.9 * SWITCH_EXTRA_VOLUME_ML))
            print(f"Polled {len(samples)} samples "
                  f"({len(samples) / times[-1]:.1f} per second)")
            print(f"Slow rate: set {SWITCH_SLOW_RATE_ML_MIN:g} mL/min, "
                  f"measured {slow_slope * 60:.3f} mL/min")
            fast_slope = None
            if np.count_nonzero(fast) >= 3:
                fast_slope, fast_intercept = np.polyfit(
                    times[fast], volumes[fast], 1)
            # Only count it as sped up if it clearly went faster than before
            if fast_slope is not None and fast_slope > 2 * slow_slope:
                t_takeover = (slow_intercept - fast_intercept) / \
                    (fast_slope - slow_slope)
                print(f"Fast rate: set {SWITCH_FAST_RATE_ML_MIN:g} mL/min, "
                      f"measured {fast_slope * 60:.3f} mL/min")
                print(f"New rate took over {(t_takeover - t_switch) * 1000:.0f} ms "
                      "after the switch was sent")
            else:
                fast_slope = None
                print("The pump did not speed up. Check the replies above.")

            # Did the pump stop by itself at the new target?
            increased = np.flatnonzero(np.diff(volumes) > 0)
            last_increase_s = times[increased[-1] +
                                    1] if increased.size else float("nan")
            if last_increase_s < t_safety_stop - 0.3:
                print(f"Pump stopped by itself at {last_increase_s:.2f} s "
                      f"(expected {t_expected_end:.2f} s)")
            else:
                print("Pump was still running when the safety stop was sent: "
                      "it did not use the new target.")
            print(f"Volume: target {target_ml * 1000:.1f} uL, final "
                  f"{volumes[-1] * 1000:.1f} uL "
                  f"({(volumes[-1] - target_ml) * 1000:+.1f} uL)")

            # Plot volume over time with the fits, switch and target marked
            use_tcm_poster_style()
            fig, ax = plt.subplots()
            ax.plot(times, volumes * 1000, ".", label="pump ivolume")
            fit_t = np.array([0, t_switch])
            ax.plot(fit_t, (slow_slope * fit_t + slow_intercept) * 1000, "-",
                    label="slow fit")
            if fast_slope is not None:
                # From the takeover until the line reaches the target
                fit_t = np.array([t_takeover,
                                  (target_ml - fast_intercept) / fast_slope])
                ax.plot(fit_t, (fast_slope * fit_t + fast_intercept) * 1000, "-",
                        label="fast fit")
            ax.axvline(t_switch, color="black",
                       linestyle=":", label="switch sent")
            ax.axhline(target_ml * 1000, color="grey", linestyle="--",
                       label="new target")
            ax.set_xlabel("Time since irun (s)")
            ax.set_ylabel("Infused volume (uL)")
            ax.set_title(SWITCH_METHOD)
            set_grid(ax)
            ax.legend()
            fig.savefig(out_dir / "pump_volume.png", bbox_inches="tight")
            plt.show()

        else:
            raise ValueError(f"Unknown TEST {TEST!r}; choose camera_speed, "
                             "pump_response, detect_and_stop, film or "
                             "rate_switch.")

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
