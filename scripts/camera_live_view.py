"""Live camera view with sliders for exposure, gain, LED light, ROI and flip.

Use it to set up the camera and lighting before an experiment: adjust the
sliders in the "Camera controls" window and watch the result in "Camera live
view". The status line shows the mean grey level, the share of saturated (255)
and black (0) pixels, a focus measure (higher is sharper) and the frame rate.

Keys (with the live view window selected):
    c      switch between the full frame with the ROI drawn on it and the
           cropped ROI (what experiments save)
    b      take an empty-channel picture and switch the live film measurement
           on, or off again; uses FILM_SIDE and CONTACT_POINT_ROI from
           liquid_film.py
    m      show the measurement on the binarised image (with the contact ROI)
           or on the camera image
    s      save the cropped frame as TIFF in SNAPSHOT_DIR
    p      print the settings as a [devices.camera] block for the TOML
    q/Esc  quit (also prints the settings)

The ROI and flip are applied after capture, like in the experiments: the frame
is flipped first and then cropped. ROI ends of 0 mean the full extent.
"""

import time
import tomllib
from pathlib import Path

import cv2
import numpy as np
import tifffile

from tcm_control import liquid_film
from tcm_control.devices import Camera, CoughMachine
from tcm_control.devices.camera import DEFAULT_SCALE_MM_PER_PX, crop_to_roi
from tcm_control.liquid_film import measure_film_frame, measure_plate_height
from tcm_utils.file_dialogs import find_repo_root
from tcm_utils.time_utils import timestamp_str

# ------------------------------------------------------------------------------
# Settings
# ------------------------------------------------------------------------------

# Start from the [devices.camera] section of this experiment TOML; None uses
# the values below
CONFIG_PATH: str | None = None

# Starting values (used when CONFIG_PATH is None or the TOML leaves them out)
EXPOSURE_US = 16000
GAIN_DB: float | None = None  # None starts from the camera's current gain
LED_BRIGHTNESS = 0.1
ROI = (512, 0, 0, 0)  # y_start, y_end, x_start, x_end
FLIP: str | None = "vertical"  # "vertical", "horizontal", "both" or None
SCALE_MM_PER_PX = DEFAULT_SCALE_MM_PER_PX

# Snapshots and the empty-channel picture go here; None uses .temp/camera_live_view
SNAPSHOT_DIR: str | None = None

# Slider steps
EXPOSURE_STEP_US = 100
GAIN_STEP_DB = 0.1

FLIP_OPTIONS = [None, "vertical", "horizontal", "both"]
VIEW_WINDOW = "Camera live view"
CONTROLS_WINDOW = "Camera controls"


def to_uint8(frame: np.ndarray) -> np.ndarray:
    """Convert a 16-bit frame to 8-bit for display and measurement."""
    if frame.dtype == np.uint16:
        return (frame >> 8).astype(np.uint8)
    return frame


def settings_toml(exposure_us: int, gain_db: float, led: float,
                  roi: tuple[int, int, int, int], flip: str | None) -> str:
    """Return the current settings as a [devices.camera] TOML block."""
    return (
        "[devices.camera]\n"
        f"led_brightness = {led:.2f}\n"
        f"camera_exposure_us = {exposure_us}\n"
        f"camera_gain_db = {gain_db:.1f}\n"
        f"roi = [{roi[0]}, {roi[1]}, {roi[2]}, {roi[3]}]\n"
        f'flip = "{flip or ""}"'
    )


if __name__ == "__main__":
    # --------------------------------------------------------------------------
    # 1. Collect the starting values
    # --------------------------------------------------------------------------
    exposure_us, gain_db, led = EXPOSURE_US, GAIN_DB, LED_BRIGHTNESS
    roi, flip, scale_mm_per_px = ROI, FLIP, SCALE_MM_PER_PX
    if CONFIG_PATH is not None:
        with open(CONFIG_PATH, "rb") as file:
            camera_config = tomllib.load(file)["devices"]["camera"]
        exposure_us = camera_config.get("camera_exposure_us", exposure_us)
        gain_db = camera_config.get("camera_gain_db", gain_db)
        led = camera_config.get("led_brightness", led)
        roi = tuple(camera_config.get("roi", roi))
        # An empty string means no flip in the TOML
        flip = camera_config.get("flip", flip) or None
        scale_mm_per_px = camera_config.get("scale_mm_per_px") or scale_mm_per_px

    snapshot_dir = (Path(SNAPSHOT_DIR) if SNAPSHOT_DIR is not None
                    else find_repo_root() / ".temp" / "camera_live_view")
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    # --------------------------------------------------------------------------
    # 2. Connect to the cough machine (for the light) and the camera
    # --------------------------------------------------------------------------
    tcm = CoughMachine()
    # The camera captures the full frame; the ROI is applied here, so the
    # full frame can be shown with the ROI drawn on it
    camera = Camera(exposure_us=exposure_us, output_dir=snapshot_dir,
                    roi=(0, 0, 0, 0), flip=flip, gain_db=gain_db)
    try:
        camera.open()
        # Always show the newest frame, not an old one from the camera's buffer;
        # this must be set before acquisition starts
        camera._cam.enable_recent_frame()
        if gain_db is None:
            gain_db = float(camera._cam.get_gain())
        tcm.set_light(led)

        # The frame size sets the ROI slider ranges; ROI values counted from
        # the edge (negative) are converted to plain pixel positions
        height, width = camera.capture_frame().shape[:2]
        roi = tuple(value + (height if i < 2 else width) if value < 0 else value
                    for i, value in enumerate(roi))

        # ----------------------------------------------------------------------
        # 3. Create the windows and sliders
        # ----------------------------------------------------------------------
        cv2.namedWindow(VIEW_WINDOW, cv2.WINDOW_NORMAL)
        cv2.namedWindow(CONTROLS_WINDOW, cv2.WINDOW_NORMAL)
        cv2.resizeWindow(CONTROLS_WINDOW, 600, 360)
        sliders = {
            # name: (start value, maximum)
            f"Exposure x{EXPOSURE_STEP_US} us": (
                round(exposure_us / EXPOSURE_STEP_US),
                Camera.MAX_EXPOSURE_US // EXPOSURE_STEP_US),
            f"Gain x{GAIN_STEP_DB} dB": (
                round(gain_db / GAIN_STEP_DB), round(Camera.MAX_GAIN_DB / GAIN_STEP_DB)),
            "LED %": (round(led * 100), 100),
            "ROI y start": (roi[0], height - 1),
            "ROI y end (0=full)": (roi[1], height),
            "ROI x start": (roi[2], width - 1),
            "ROI x end (0=full)": (roi[3], width),
            "Flip 0-/1v/2h/3both": (FLIP_OPTIONS.index(flip), 3),
        }
        for name, (value, maximum) in sliders.items():
            cv2.createTrackbar(name, CONTROLS_WINDOW, value, maximum, lambda _: None)
        # The camera rejects a zero exposure
        cv2.setTrackbarMin(f"Exposure x{EXPOSURE_STEP_US} us", CONTROLS_WINDOW, 1)
        print(__doc__)

        # ----------------------------------------------------------------------
        # 4. Live loop: read the sliders, apply changes, show the frame
        # ----------------------------------------------------------------------
        show_cropped = False
        show_binarised = False
        plate_measurement = None
        # ROI and flip the empty-channel picture was taken with
        background_view = None
        frame_interval_s = None
        previous_time = time.perf_counter()
        while True:
            values = [cv2.getTrackbarPos(name, CONTROLS_WINDOW) for name in sliders]
            new_exposure_us = values[0] * EXPOSURE_STEP_US
            new_gain_db = round(values[1] * GAIN_STEP_DB, 1)
            new_led = values[2] / 100
            roi = tuple(values[3:7])
            flip = FLIP_OPTIONS[values[7]]

            # Only send settings that changed (each one is a device command)
            if new_exposure_us != exposure_us:
                exposure_us = new_exposure_us
                camera.set_exposure(exposure_us)
            if new_gain_db != gain_db:
                gain_db = new_gain_db
                camera.set_gain(gain_db)
            if new_led != led:
                led = new_led
                tcm.set_light(led)
            camera.flip = flip

            # Grab a frame and crop it; an invalid ROI shows the full frame
            raw = camera.capture_frame()
            full = to_uint8(raw)
            try:
                cropped = to_uint8(crop_to_roi(raw, roi))
                roi_error = None
            except ValueError as exc:
                cropped = full
                roi_error = str(exc)

            # Image statistics of the cropped frame
            mean_grey = float(np.mean(cropped))
            saturated = np.count_nonzero(cropped == 255) / cropped.size
            black = np.count_nonzero(cropped == 0) / cropped.size
            focus = float(cv2.Laplacian(cropped, cv2.CV_64F).var())

            # A changed ROI or flip no longer matches the empty-channel picture
            if plate_measurement is not None and background_view != (roi, flip):
                plate_measurement = None
                print("ROI or flip changed: film measurement switched off; "
                      "press b to take a new empty-channel picture")

            # Build the picture to show
            if plate_measurement is not None:
                try:
                    _, display = measure_film_frame(
                        cropped, plate_measurement, scale_mm_per_px,
                        show_binarised=show_binarised)
                except ValueError as exc:
                    display = cv2.cvtColor(cropped, cv2.COLOR_GRAY2BGR)
                    roi_error = f"Measurement unavailable: {exc}"
            elif show_cropped:
                display = cv2.cvtColor(cropped, cv2.COLOR_GRAY2BGR)
            else:
                display = cv2.cvtColor(full, cv2.COLOR_GRAY2BGR)
                if roi_error is None:
                    # Draw the ROI with the same rules as crop_to_roi
                    y0, y1, x0, x1 = roi
                    cv2.rectangle(display, (x0, y0),
                                  ((x1 or width) - 1, (y1 or height) - 1),
                                  (0, 255, 255), 2)

            # Status lines at the top
            now = time.perf_counter()
            interval = now - previous_time
            previous_time = now
            frame_interval_s = (interval if frame_interval_s is None
                                else 0.9 * frame_interval_s + 0.1 * interval)
            status = [
                f"exp {exposure_us} us  gain {gain_db:.1f} dB  LED {led:.2f}  "
                f"{1 / frame_interval_s:.0f} fps",
                f"mean {mean_grey:.0f}  sat {saturated:.2%}  black {black:.2%}  "
                f"focus {focus:.0f}  film side {liquid_film.FILM_SIDE}",
            ]
            if roi_error is not None:
                status.append(roi_error)
            for line, text in enumerate(status):
                position = (10, display.shape[0] - 15 - 25 * (len(status) - 1 - line))
                cv2.putText(display, text, position, cv2.FONT_HERSHEY_SIMPLEX,
                            0.6, (0, 0, 0), 3, cv2.LINE_AA)
                cv2.putText(display, text, position, cv2.FONT_HERSHEY_SIMPLEX,
                            0.6, (0, 255, 255), 1, cv2.LINE_AA)
            cv2.imshow(VIEW_WINDOW, display)

            # ------------------------------------------------------------------
            # 5. Keys
            # ------------------------------------------------------------------
            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), 27):
                break
            if cv2.getWindowProperty(VIEW_WINDOW, cv2.WND_PROP_VISIBLE) < 1:
                break
            if key == ord("c"):
                show_cropped = not show_cropped
            elif key == ord("m"):
                show_binarised = not show_binarised
            elif key == ord("p"):
                print(settings_toml(exposure_us, gain_db, led, roi, flip))
            elif key == ord("s"):
                path = snapshot_dir / f"{timestamp_str()}_live_view.tif"
                tifffile.imwrite(path, crop_to_roi(raw, roi))
                print(f"Saved {path}")
            elif key == ord("b"):
                if plate_measurement is not None:
                    plate_measurement = None
                    print("Film measurement off")
                else:
                    # The empty channel is measured like in an experiment
                    path = snapshot_dir / f"{timestamp_str()}_empty_channel.tif"
                    tifffile.imwrite(path, cropped)
                    try:
                        plate_measurement = measure_plate_height(path)
                        background_view = (roi, flip)
                        print(f"Film measurement on; empty channel saved as {path}")
                    except ValueError as exc:
                        print(f"No plate found in the empty-channel picture: {exc}")

        # Print the final settings to copy into the experiment TOML
        print("\nSettings to copy into the experiment TOML:")
        print(settings_toml(exposure_us, gain_db, led, roi, flip))

    # --------------------------------------------------------------------------
    # 6. Switch off the light and release the devices
    # --------------------------------------------------------------------------
    finally:
        try:
            cv2.destroyAllWindows()
            # Let the GUI backend process the close request
            for _ in range(5):
                cv2.waitKey(1)
        finally:
            try:
                tcm.set_light(0)
            finally:
                try:
                    camera.close()
                finally:
                    tcm.close()
