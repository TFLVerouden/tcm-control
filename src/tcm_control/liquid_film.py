"""Create liquid films and measure their height from camera images."""

from __future__ import annotations

import os
import time
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING

import cv2
import numpy as np
import tifffile
from matplotlib.figure import Figure
from PIL import Image, ImageDraw, ImageFont
from skimage.filters import threshold_otsu

from tcm_control import logger
from tcm_control.camera_window import to_uint8
from tcm_control.devices.camera import Camera, resolve_roi, validate_roi
from tcm_control.devices.cough_machine import CoughMachine
from tcm_control.devices.syringe_pump import SyringePump
from tcm_control.initialise_config import CameraInputs
from tcm_utils.io_utils import open_with_retry, wait_with_progress
from tcm_utils.plot_style import add_zoom_inset, set_grid, use_tcm_poster_style
from tcm_utils.time_utils import timestamp_str

if TYPE_CHECKING:
    from tcm_control.imaging import LayerPreview

# The LED brightness default from [devices.camera] (CameraInputs, which the
# live view's Update defaults writes), for calls that do not pass one
DEFAULT_LED_BRIGHTNESS = CameraInputs().led_brightness

# The detection settings (film side, Canny thresholds, contact ROI, ...) are in
# the experiment TOML under [film.detection]; every measurement function takes
# them as the dict `detection`. FilmDetection().model_dump() from
# initialise_config gives the defaults.

# Plate height standard deviation (px) above which a dirty or uneven plate is
# reported
PLATE_STD_WARNING_PX = 2.0

# Plate height and std (px), rim x/y, image shape, binarised background, and
# the background's binarisation threshold (reused for the film images)
PlateMeasurement = tuple[
    float, float, np.ndarray, np.ndarray, tuple[int, int], np.ndarray, float
]
FilmMeasurement = tuple[float | None, float | None, float | None, float | None]


@lru_cache(maxsize=2)
def _film_label_font(size: int) -> ImageFont.FreeTypeFont:
    font_path = files("tcm_utils").joinpath("fonts", "PTSans-Regular.ttf")
    return ImageFont.truetype(str(font_path), size=size)


# ROI box colours (BGR): the contact ROI in magenta, the edge ROI in orange
CONTACT_ROI_COLOUR = (255, 0, 255)
EDGE_ROI_COLOUR = (0, 165, 255)


def draw_film_rois(image: np.ndarray, contact_roi: tuple[int, int, int, int] | None,
                   edge_roi: tuple[int, int, int, int] | None,
                   measured_shape: tuple[int, int],
                   origin: tuple[int, int] = (0, 0)) -> np.ndarray:
    """Draw the contact and edge ROIs as labelled boxes on a BGR image.

    The ROIs are plain pixel positions (y_start, y_end, x_start, x_end) in the
    measured image, of size measured_shape (height, width), which starts at
    origin (y, x) in image; None leaves an ROI out, and so does an edge ROI
    that is the whole image. The labels go inside the boxes: top left for the
    contact ROI, top right for the edge ROI. Returns the drawn-on image.
    """
    height, width = measured_shape[:2]
    oy, ox = origin
    boxes = []
    if contact_roi is not None:
        boxes.append(("Contact ROI", contact_roi, CONTACT_ROI_COLOUR, "left"))
    if edge_roi is not None and tuple(edge_roi) != (0, height, 0, width):
        boxes.append(("Edge ROI", edge_roi, EDGE_ROI_COLOUR, "right"))
    if not boxes:
        return image
    for _, (y0, y1, x0, x1), colour, _ in boxes:
        cv2.rectangle(image, (ox + x0, oy + y0), (ox + x1 - 1, oy + y1 - 1),
                      colour, 1, cv2.LINE_8)
    # The font is drawn with PIL, which works in RGB
    picture = Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
    draw = ImageDraw.Draw(picture)
    for label, (y0, y1, x0, x1), (b, g, r), side in boxes:
        baseline_y = oy + min(y0 + 21, y1 - 1)
        position, anchor = (((ox + x0 + 5, baseline_y), "ls") if side == "left"
                            else ((ox + x1 - 6, baseline_y), "rs"))
        draw.text(position, label, font=_film_label_font(18), fill=(r, g, b), anchor=anchor)
    return cv2.cvtColor(np.asarray(picture), cv2.COLOR_RGB2BGR)


# ------------------------------------------------------------------------------
# Film creation
# ------------------------------------------------------------------------------

# Time to measure the camera noise before priming starts, in seconds
PRIMING_BASELINE_S = 1.0
# How often the infused volume is read during the layer infusion, in seconds;
# each reading holds up the camera loop for about 0.2 s
PRIMING_VOLUME_POLL_S = 0.5
# Background pictures tried before priming stops with an error: the
# empty-channel picture, then new ones
PRIMING_BACKGROUND_ATTEMPTS = 3
# Detection ROI outline in the preview (BGR, orange as the edge ROI)
PRIMING_ROI_COLOUR = (0, 165, 255)


def prime_and_infuse(
    pump: SyringePump,
    camera: Camera,
    tcm: CoughMachine,
    priming: dict,
    background_image_path: Path,
    infuse_volume_ml: float,
    infuse_rate_ml_min: float,
    *,
    run_dir: Path | None = None,
    preview: LayerPreview | None = None,
    brightness: float = DEFAULT_LED_BRIGHTNESS,
) -> dict:
    """Fill the tubes slowly until the camera sees liquid, then infuse the layer.

    The pump infuses at priming["rate_ml_min"] while the camera compares each
    frame with the empty-channel picture at background_image_path (the one
    the plate height is measured on), or with a new background picture if
    that one differs too much before priming starts. Once enough of the
    detection ROI
    has changed (min_changed_fraction, in consecutive_frames frames in a row),
    the pump switches to infuse_rate_ml_min without stopping, with a target of
    infuse_volume_ml more than it has infused so far. Priming stops with an
    error if nothing is seen within infuse_volume_ml.

    priming holds the [film.priming] settings. With a run_dir, the changed
    fraction over time is saved as tcm/priming_changed_fraction.csv and
    priming_changed_fraction.pdf, and the detection frame as
    camera/priming_detection_frame.tif (and a new background as
    camera/priming_background.tif). Returns the timings and volumes, for
    the run metadata.
    """
    # ------------------------------------------------------------------
    # 1. Background: the empty-channel picture, taken the same way as the
    #    frames (camera.snapshot saves capture_frame unchanged). If it
    #    differs too much now, step 2 takes a new one
    # ------------------------------------------------------------------
    tcm.set_light(brightness)
    background = to_uint8(tifffile.imread(background_image_path))
    background_name = Path(background_image_path).name
    y0, y1, x0, x1 = resolve_roi(priming["detection_roi"], *background.shape[:2])
    ksize = (priming["blur_ksize"], priming["blur_ksize"])
    background_blur = cv2.GaussianBlur(background[y0:y1, x0:x1], ksize, 0)
    limit = priming["min_changed_fraction"]
    # A new background picture, if one was needed (saved with the other files)
    new_background_frame: np.ndarray | None = None

    # Rows of (time since priming started, changed fraction, phase)
    log: list[tuple[float, float, str]] = []

    # Grab one frame and compare its detection ROI with the background
    def grab() -> tuple[np.ndarray, np.ndarray, float]:
        frame = camera.capture_frame()
        blurred = cv2.GaussianBlur(to_uint8(frame)[y0:y1, x0:x1], ksize, 0)
        changed = cv2.absdiff(blurred, background_blur) > priming["pixel_threshold"]
        return frame, changed, float(np.count_nonzero(changed) / changed.size)

    # Show a priming frame in the preview: changed pixels in red, ROI outlined
    def show(frame: np.ndarray, changed: np.ndarray, fraction: float) -> None:
        if preview is None or not preview.active:
            return
        display = cv2.cvtColor(to_uint8(frame), cv2.COLOR_GRAY2BGR)
        display[y0:y1, x0:x1][changed] = (0, 0, 255)
        cv2.rectangle(display, (x0, y0), (x1 - 1, y1 - 1), PRIMING_ROI_COLOUR, 1)
        preview.show(display, frame, f"priming  changed pixels {fraction:.3%} "
                     f"(limit {limit:.3%})")

    # ------------------------------------------------------------------
    # 2. Check that nothing changes before the pump starts
    # ------------------------------------------------------------------
    # For PRIMING_BASELINE_S, every frame must stay below the limit. If one
    # does not (light changed, something moved since the empty-channel
    # picture), a new background picture is taken and the check repeated
    if preview is not None:
        preview.set_phase("priming")
    empty_channel_max = None
    for attempt in range(1, PRIMING_BACKGROUND_ATTEMPTS + 1):
        baseline: list[tuple[float, float, str]] = []
        start = time.perf_counter()
        while time.perf_counter() - start < PRIMING_BASELINE_S:
            frame, changed, fraction = grab()
            baseline.append(
                (time.perf_counter() - start - PRIMING_BASELINE_S, fraction, "baseline"))
            show(frame, changed, fraction)
        baseline_max = max(row[1] for row in baseline)
        if empty_channel_max is None:
            empty_channel_max = baseline_max
        if baseline_max < limit:
            break
        if attempt == PRIMING_BACKGROUND_ATTEMPTS:
            raise RuntimeError(
                f"Up to {baseline_max:.3%} of the detection ROI changed while nothing "
                f"was infused, even with {attempt - 1} new background picture(s) "
                f"(limit {limit:.3%}). Something moves in the image or the light "
                "flickers; check the setup, or raise [film.priming] pixel_threshold "
                "or min_changed_fraction.")
        print(f"Up to {baseline_max:.3%} of the detection ROI differs from "
              f"{background_name} (limit {limit:.3%}); taking a new background picture")
        new_background_frame = camera.capture_frame()
        background_blur = cv2.GaussianBlur(
            to_uint8(new_background_frame)[y0:y1, x0:x1], ksize, 0)
        background_name = "priming_background.tif"
    # Only the check that passed goes in the log
    log.extend(baseline)

    # ------------------------------------------------------------------
    # 3. Prime slowly until enough frames in a row show the liquid
    # ------------------------------------------------------------------
    # The pump's own target stops it if the liquid is never seen
    priming_rate = priming["rate_ml_min"]
    print(f"Priming at {priming_rate:g} mL/min until the liquid is seen "
          f"(at most {infuse_volume_ml:g} mL)...")
    if not pump.infuse(infuse_volume_ml, priming_rate, wait_for_completion=False,
                       log_info=False):
        raise RuntimeError("Priming aborted: the pump did not start infusing.")
    t_start = time.perf_counter()
    timeout_s = infuse_volume_ml / priming_rate * 60 + 5
    nr_in_a_row = 0
    while nr_in_a_row < priming["consecutive_frames"]:
        frame, changed, fraction = grab()
        t = time.perf_counter() - t_start
        log.append((t, fraction, "priming"))
        show(frame, changed, fraction)
        nr_in_a_row = nr_in_a_row + 1 if fraction >= limit else 0
        if t > timeout_s:
            pump.stop()
            raise RuntimeError(
                f"No liquid seen after priming {infuse_volume_ml:g} mL. Check "
                "[film.priming] detection_roi and the tubes.")
    t_seen = t
    detection_frame = frame

    # ------------------------------------------------------------------
    # 4. Switch to the layer infusion without stopping the pump
    # ------------------------------------------------------------------
    # Ask how much is infused so far and add what the slow rate added while
    # the pump answered; the new target counts from the first irun
    t_query = time.perf_counter() - t_start
    volume_query_ml = pump.infused_volume_ml()
    if volume_query_ml is None:
        pump.stop()
        raise RuntimeError("Could not read the infused volume when the liquid was "
                           "seen; the pump has been stopped.")
    t_switch = time.perf_counter() - t_start
    volume_switch_ml = volume_query_ml + priming_rate / 60 * (t_switch - t_query)
    target_ml = volume_switch_ml + infuse_volume_ml
    pump.change_infusion(infuse_rate_ml_min, target_ml)
    print(f"Liquid seen after {t_seen:.1f} s at {volume_switch_ml * 1000:.1f} uL; "
          f"infusing {infuse_volume_ml:g} mL at {infuse_rate_ml_min:g} mL/min "
          "to create fluid layer")

    # ------------------------------------------------------------------
    # 5. Keep logging until the pump reaches its new target
    # ------------------------------------------------------------------
    if preview is not None:
        preview.set_phase("infusion")
    timeout_s = infuse_volume_ml / infuse_rate_ml_min * 60 + 10
    t_wait = time.perf_counter()
    last_poll = 0.0
    while True:
        frame, changed, fraction = grab()
        log.append((time.perf_counter() - t_start, fraction, "layer infusion"))
        if preview is not None:
            preview.update(frame)
        if time.perf_counter() - last_poll >= PRIMING_VOLUME_POLL_S:
            last_poll = time.perf_counter()
            volume_ml = pump.infused_volume_ml()
            if volume_ml is not None and volume_ml >= target_ml - 0.001:
                break
        if time.perf_counter() - t_wait > timeout_s:
            pump.stop()
            raise RuntimeError(
                f"The pump did not reach {target_ml:.3f} mL in time; it has been "
                "stopped. Check the pump and the syringe.")
    # Without a preview the light is only needed for the snapshots
    if preview is None or not preview.active:
        tcm.set_light(0)

    # ------------------------------------------------------------------
    # 6. Results, and the files in the run folder
    # ------------------------------------------------------------------
    times = np.array([row[0] for row in log])
    fractions = np.array([row[1] for row in log])
    phases = np.array([row[2] for row in log])
    priming_times = times[phases == "priming"]
    result = {
        "time_to_detection_s": t_seen,
        "volume_at_switch_ml": volume_switch_ml,
        "layer_target_volume_ml": target_ml,
        # The background used, and how much the empty-channel picture differed
        "background_image": background_name,
        "empty_channel_max_changed_fraction": empty_channel_max,
        "baseline_max_changed_fraction": baseline_max,
        "changed_fraction_at_detection": float(fractions[phases == "priming"][-1]),
        "median_frame_interval_ms": float(np.median(np.diff(priming_times)) * 1000)
        if priming_times.size > 1 else None,
    }
    if run_dir is None:
        return result

    # The changed fraction per frame, with the data files in tcm/
    tcm_dir = run_dir / logger.TCM_SUBDIR
    tcm_dir.mkdir(parents=True, exist_ok=True)
    with open(tcm_dir / "priming_changed_fraction.csv", "w", encoding="utf-8") as file:
        file.write("time_s,changed_fraction,phase\n")
        for t, value, phase in log:
            file.write(f"{t:.4f},{value:.6f},{phase}\n")

    # The frame in which the liquid was seen, with the other camera images
    camera_dir = camera.output_dir if camera.output_dir is not None else run_dir / "camera"
    camera_dir.mkdir(parents=True, exist_ok=True)
    tifffile.imwrite(camera_dir / "priming_detection_frame.tif", detection_frame)
    if new_background_frame is not None:
        tifffile.imwrite(camera_dir / "priming_background.tif", new_background_frame)

    # Plot of the changed fraction, with an inset zoomed in on the detection.
    # A Figure without pyplot, so no window objects are left behind
    use_tcm_poster_style()
    fig = Figure()
    ax = fig.subplots()
    for phase in ["baseline", "priming", "layer infusion"]:
        ax.plot(times[phases == phase], fractions[phases == phase] * 100,
                label=phase)
    ax.axhline(limit * 100, color="grey", linestyle="--", label="detection limit")
    ax.axvline(t_seen, color="black", linestyle=":", label="liquid seen")
    ax.set_xlabel("Time since priming started (s)")
    ax.set_ylabel("Changed pixels (%)")
    set_grid(ax)
    ax.legend(loc="upper left")
    add_zoom_inset(ax, (t_seen - 3, t_seen + 1.5), (0, 3 * limit * 100),
                   bounds=(0.12, 0.2, 0.4, 0.36))
    fig.savefig(run_dir / "priming_changed_fraction.pdf", bbox_inches="tight")
    return result


def make_liquid_film(
    pump: SyringePump,
    camera: Camera,
    tcm: CoughMachine,
    infuse_volume_ml: float,
    infuse_rate_ml_min: float,
    withdraw_volume_ml: float,
    withdraw_rate_ml_min: float,
    settling_time_s: float,
    *,
    filename_prefix: str = "film",
    save_snapshots: bool = True,
    preview: LayerPreview | None = None,
    brightness: float = DEFAULT_LED_BRIGHTNESS,
    priming: dict | None = None,
    background_image_path: Path | None = None,
    run_dir: Path | None = None,
) -> dict | None:
    """Infuse, settle and withdraw, saving a snapshot after each step.

    With priming (the [film.priming] settings), the tubes are first filled
    slowly until the camera sees liquid, and infuse_volume_ml counts from that
    moment (see prime_and_infuse, which saves its files in run_dir). Priming
    compares the frames with the empty-channel picture at
    background_image_path. Returns
    the priming result for the run metadata, or None without priming.
    """
    from tcm_control.imaging import take_snapshot, wait_with_preview

    update = preview.update if preview is not None else None

    # Helper function to create snapshot with specific name
    def snapshot(step: str) -> None:
        if save_snapshots:
            take_snapshot(
                camera, tcm, filename=f"{filename_prefix}_after_{step}",
                brightness=brightness,
                leave_light_on=preview is not None and preview.active,
            )

    # Infuse: counted from the start, or from the moment liquid is seen
    priming_result = None
    if priming is None:
        print(
            f"Infusing {infuse_volume_ml} mL at {infuse_rate_ml_min} mL/min to create fluid layer")
        if preview is not None:
            preview.set_phase("infusion")
        if not pump.infuse(
            volume_ml=infuse_volume_ml,
            rate_ml_min=infuse_rate_ml_min,
            update=update,
        ):
            raise RuntimeError("Layer creation aborted: infusion failed.")
    else:
        if background_image_path is None:
            raise ValueError("Priming needs the empty-channel picture as "
                             "background_image_path.")
        priming_result = prime_and_infuse(
            pump, camera, tcm, priming, background_image_path,
            infuse_volume_ml, infuse_rate_ml_min,
            run_dir=run_dir, preview=preview, brightness=brightness)
    snapshot("infusion")

    # Wait for layer to settle
    if preview is not None:
        preview.set_phase("settling")
    if preview is None:
        wait_with_progress(wait_s=settling_time_s,
                           label="Waiting for layer to settle...",
                           )
    else:
        wait_with_preview(settling_time_s, preview)
    snapshot("settling")

    # Withdraw
    print(
        f"Withdrawing {withdraw_volume_ml} mL at {withdraw_rate_ml_min} mL/min to partially remove fluid layer")
    if preview is not None:
        preview.set_phase("withdrawal")
    if not pump.withdraw(
        volume_ml=withdraw_volume_ml,
        rate_ml_min=withdraw_rate_ml_min,
        update=update,
    ):
        raise RuntimeError("Layer creation aborted: withdrawal failed.")
    snapshot("withdrawal")

    # Settle again
    if preview is not None:
        preview.set_phase("final settling")
    if preview is None:
        wait_with_progress(wait_s=settling_time_s,
                           label="Waiting for layer to settle...",
                           )
    else:
        wait_with_preview(settling_time_s, preview)
    return priming_result


# ------------------------------------------------------------------------------
# Film measurement
# ------------------------------------------------------------------------------

def record_film_measurement(
    run_dir: Path,
    background_image_path: Path,
    film_image_paths: list[Path],
    plate_measurement: PlateMeasurement,
    scale_mm_per_px: float | None,
    detection: dict,
    *,
    processed_image_stem: str = "liquid_film_measurements",
    time: str | None = None,
) -> tuple[float | None, float | None, float | None, float | None]:
    """Measure a burst of film images and record the burst statistics.

    Each image is measured separately and gets its own processed image
    (``<processed_image_stem>_<n>.png``, or ``<processed_image_stem>.png`` for a
    single image). Per-image results go to ``film_measurement_images.csv``; the
    burst summary goes to ``film_measurement.csv``.

    The film height and contact angle are the means over the images where they
    were measured. The contact-angle error is their sample standard deviation.
    The film-height error is the root sum square of the mean per-image rim error
    and the sample standard deviation of the heights. With fewer than two
    successful images, a spread cannot be determined: the contact-angle error is
    then None and the height error is the rim error only.

    detection holds the [film.detection] settings. time defaults to now; pass
    the original measurement time when reprocessing, so the summary plot keeps
    its time axis.

    Returns:
        Mean film height and its error in mm, and mean contact angle and its
        error in degrees. Unavailable values are None.
    """
    # ------------------------------------------------------------------
    # 1. Prepare the per-image and summary rows
    # ------------------------------------------------------------------
    plate_height_px, plate_std_px, *_, threshold = plate_measurement
    nr_images = len(film_image_paths)
    if nr_images == 0:
        raise ValueError("No film images given to measure")
    processed_names = (
        [f"{processed_image_stem}.png"] if nr_images == 1 else
        [f"{processed_image_stem}_{i}.png" for i in range(1, nr_images + 1)])

    # Paths are stored relative to the run folder
    def relative(path: Path) -> str:
        return os.path.relpath(path, run_dir)

    summary: dict[str, int | float | str | None] = {
        "time": time if time is not None else timestamp_str(),
        "background_image": relative(background_image_path),
        "original_images": ";".join(relative(path) for path in film_image_paths),
        "processed_images": ";".join(processed_names),
        "plate_height_px": plate_height_px,
        "plate_height_std_px": plate_std_px,
        "background_threshold": threshold,
        "nr_images": nr_images,
        "nr_film_heights": None,
        "nr_contact_angles": None,
        "film_level_px": None,
        "film_height_mm": None,
        "film_height_error_mm": None,
        "film_height_std_mm": None,
        "contact_angle_deg": None,
        "contact_angle_error_deg": None,
        "measurement_failure": None,
    }
    image_rows: list[dict[str, int | float | str | None]] = []

    # ------------------------------------------------------------------
    # 2. Measure each image of the burst
    # ------------------------------------------------------------------
    for number, (image_path, processed_name) in enumerate(
            zip(film_image_paths, processed_names), start=1):
        details: dict[str, float | str] = {}
        row: dict[str, int | float | str | None] = {
            "image_number": number,
            "original_image": relative(image_path),
            "processed_image": None,
            "film_threshold": None,
            "film_level_px": None,
            "film_level_std_px": None,
            "film_height_mm": None,
            "film_height_error_mm": None,
            "contact_angle_deg": None,
            "contact_method": None,
            "film_height_failure": None,
            "contact_angle_failure": None,
        }
        try:
            film_height_mm, film_error_mm, contact_angle_deg, film_level_px = (
                measure_film_properties(
                    image_path, plate_measurement, scale_mm_per_px, run_dir,
                    detection, processed_image_filename=processed_name,
                    details=details))
        except (OSError, ValueError, RuntimeError, cv2.error) as exc:
            # An unreadable image or invalid setting: save what we have and stop
            row.update(details)
            image_rows.append(row)
            summary["measurement_failure"] = f"Image {number}: {exc}"
            logger.write_film_measurement(
                run_dir, image_rows, "film_measurement_images.csv")
            logger.write_film_measurement(run_dir, [summary])
            raise
        row.update({
            "processed_image": processed_name,
            "film_level_px": film_level_px,
            "film_height_mm": film_height_mm,
            "film_height_error_mm": film_error_mm,
            "contact_angle_deg": contact_angle_deg,
            **details,
        })
        image_rows.append(row)

    # ------------------------------------------------------------------
    # 3. Combine the successful measurements into burst statistics
    # ------------------------------------------------------------------
    height_rows = [row for row in image_rows if row["film_height_mm"] is not None]
    angles = [row["contact_angle_deg"] for row in image_rows
              if row["contact_angle_deg"] is not None]
    summary["nr_film_heights"] = len(height_rows)
    summary["nr_contact_angles"] = len(angles)

    film_height_mm = film_error_mm = contact_angle_deg = contact_angle_error_deg = None
    if height_rows:
        heights = np.array([row["film_height_mm"] for row in height_rows])
        rim_error_mm = float(np.mean([row["film_height_error_mm"] for row in height_rows]))
        # The spread between images needs at least two of them (sample std)
        height_std_mm = float(np.std(heights, ddof=1)) if heights.size > 1 else None
        film_height_mm = float(np.mean(heights))
        film_error_mm = float(np.hypot(rim_error_mm, height_std_mm or 0.0))
        summary.update({
            "film_level_px": float(np.mean([row["film_level_px"] for row in height_rows])),
            "film_height_mm": film_height_mm,
            "film_height_error_mm": film_error_mm,
            "film_height_std_mm": height_std_mm,
        })
    if angles:
        contact_angle_deg = float(np.mean(angles))
        contact_angle_error_deg = (
            float(np.std(angles, ddof=1)) if len(angles) > 1 else None)
        summary.update({
            "contact_angle_deg": contact_angle_deg,
            "contact_angle_error_deg": contact_angle_error_deg,
        })

    # ------------------------------------------------------------------
    # 4. Save both CSVs
    # ------------------------------------------------------------------
    logger.write_film_measurement(
        run_dir, image_rows, "film_measurement_images.csv")
    logger.write_film_measurement(run_dir, [summary])
    return film_height_mm, film_error_mm, contact_angle_deg, contact_angle_error_deg


def measure_plate_height(
    background_path: Path,
    detection: dict,
) -> PlateMeasurement:
    """Determine the plate height in pixels from a background image.

    Analyzes a background image (captured without the liquid film)
    to determine the baseline plate height position.

    Args:
        background_path: Path to the background image file.
        detection: The [film.detection] settings.

    Returns:
        Mean height and standard deviation in pixels, rim x/y coordinates,
        image shape, the binarised background for subtraction, and the
        binarisation threshold, which is reused for the film images.
    """
    # Retain the source image for its visualization while using a flipped copy
    # to make higher points have larger y-coordinates during detection.
    original_background = cv2.imread(
        str(background_path), cv2.IMREAD_GRAYSCALE
    )
    if original_background is None:
        raise RuntimeError(
            f"Failed to read captured image from: {background_path}"
        )
    # Only the edge ROI is used for detection, e.g. to leave out the end of
    # the channel
    image_height, image_width = original_background.shape
    ey0, ey1, ex0, ex1 = resolve_roi(
        validate_roi(detection["edge_detection_roi"]), image_height, image_width)

    # Otsu's threshold separates the bright background from everything dark
    # (plate face, plate body and film), even when the dark part has several
    # grey levels. Film images use at most this threshold, so background
    # features are classified the same in both images and cancel out.
    threshold = float(threshold_otsu(original_background[ey0:ey1, ex0:ex1]))
    binary_background = binarise_image(original_background, threshold)
    background = binary_background[::-1, :]

    # Detect edges, keep those inside the edge ROI (the edge map is upside
    # down) and reduce them to one upper-rim point per image column.
    edge_map = cv2.Canny(background, detection["canny_thr1"], detection["canny_thr2"])
    edge_map[_outside_roi(image_height, image_width, (ey0, ey1, ex0, ex1))[::-1, :]] = 0
    edge_y, edge_x = np.where(edge_map != 0)

    if edge_x.size == 0:
        raise ValueError(
            "No plate edge pixels detected; check that edge_detection_roi "
            "contains part of the plate")

    # The plate height uses every column of the edge ROI
    top_x, top_y = detect_film_rim(edge_x, edge_y)

    # Use the standard deviation of the detected plate rim as the error in
    # plate height; this does not include uncertainty in the film or scale.
    plate_height = float(np.mean(top_y))
    plate_std = float(np.std(top_y))

    # Warn if the standard deviation is large, which may indicate a dirty plate
    if plate_std > PLATE_STD_WARNING_PX:
        print(
            f"Warning: Detected plate height has a large standard deviation "
            f"of {plate_std:.2f} px, which may indicate a dirty or uneven plate."
        )

    return (
        plate_height, plate_std, top_x, top_y,
        (image_height, image_width), binary_background, threshold,
    )


def measure_film_properties(
    image_path: Path,
    plate_measurement: PlateMeasurement,
    scale_mm_per_px: float | None,
    output_dir: Path,
    detection: dict,
    *,
    processed_image_filename: str | None = None,
    details: dict[str, float | str] | None = None,
) -> FilmMeasurement:
    """Determine film thickness, its combined error, and contact angle.

    Args:
        image_path: Path to the camera image file.
        plate_measurement: Plate height, standard deviation, rim coordinates,
            and image dimensions returned by measure_plate_height.
        scale_mm_per_px: Camera calibration in millimetres per pixel.
        output_dir: Directory to save visualization.
        detection: The [film.detection] settings.
        processed_image_filename: Optional visualization filename. Defaults
            to the source image stem with a ``_processed.png`` suffix.
        details: Optional destination for measurement diagnostics.

    Returns:
        Film thickness and root-sum-square plate and film standard deviation
        in mm, acute contact angle in degrees, and mean film level in pixels.
        Unavailable measurements are None.
    """
    original_image = cv2.imread(str(image_path), cv2.IMREAD_GRAYSCALE)
    if original_image is None:
        raise FileNotFoundError(f"Image not found at path: {image_path}")
    measurement, visualization = measure_film_frame(
        original_image, plate_measurement, scale_mm_per_px, detection,
        warn_on_failure=True, details=details)
    if processed_image_filename is None:
        processed_image_filename = f"{image_path.stem}_processed.png"
    visualization_path = output_dir / processed_image_filename
    if not cv2.imwrite(str(visualization_path), visualization):
        raise OSError(f"Failed to save visualization to: {visualization_path}")
    return measurement


def measure_film_frame(
    original_image: np.ndarray,
    plate_measurement: PlateMeasurement,
    scale_mm_per_px: float | None,
    detection: dict,
    *,
    show_binarised: bool = True,
    warn_on_failure: bool = False,
    details: dict[str, float | str] | None = None,
) -> tuple[FilmMeasurement, np.ndarray]:
    """Measure and annotate an 8-bit grayscale frame without saving it.

    The measurement uses the background-subtracted binary frame, with the
    [film.detection] settings in detection. The contact ROI uses unflipped
    image coordinates (y_start, y_end, x_start, x_end); zero ends mean the
    image extent and negative ends are offsets from it. Annotations
    are drawn on the subtracted frame, or on the original for the live preview.
    The subtracted frame also gets the contact and edge ROIs as labelled
    boxes (see draw_film_rois).
    Detection failures return None for the affected values; set warn_on_failure
    to report them for a saved measurement.
    """
    # 1. Validate calibration, image dimensions and contact-search ROI.
    if details is not None:
        details.clear()
    if (
        scale_mm_per_px is None
        or not np.isfinite(scale_mm_per_px)
        or scale_mm_per_px <= 0
    ):
        raise ValueError(
            "Camera scale_mm_per_px must be a positive finite value")
    (plate_height, plate_std, plate_x, plate_y, plate_shape, binary_background,
     threshold) = plate_measurement
    if original_image.shape != plate_shape:
        raise ValueError(
            f"Film image shape {original_image.shape} does not match "
            f"plate image shape {plate_shape}"
        )
    image_height, image_width = original_image.shape
    y_start, y_end, x_start, x_end = resolve_roi(
        validate_roi(detection["contact_point_roi"]), image_height, image_width)
    edge_roi = resolve_roi(
        validate_roi(detection["edge_detection_roi"]), image_height, image_width)
    ey0, ey1, ex0, ex1 = edge_roi

    # The film lies on one side of the contact point (see film_side); steps 4
    # to 6 search from the contact point towards it.
    film_on_left = detection["film_side"] == "left"
    fit_width = detection["contact_angle_fit_width_px"]

    # 2. Extend dark plate features, subtract the background and detect the rim.
    extension = detection["plate_background_extension_px"]
    if extension < 0:
        raise ValueError("Plate background extension must not be negative")
    kernel = np.ones((2 * extension + 1, 2 * extension + 1), dtype=np.uint8)
    extended_background = cv2.erode(binary_background, kernel)
    detection_error = None
    # Count a pixel as film only if it is darker than both the empty channel's
    # and this image's own Otsu threshold. The background one keeps grey
    # background features (e.g. a ledge) out of the film; the own one keeps a
    # background that is dimmer than in the empty channel out of the film.
    film_threshold = min(threshold, float(threshold_otsu(original_image[ey0:ey1, ex0:ex1])))
    if details is not None:
        details["film_threshold"] = film_threshold
    binary_image = binarise_image(original_image, film_threshold)
    subtracted = cv2.subtract(extended_background, binary_image)
    edge_map = cv2.Canny(subtracted[::-1, :], detection["canny_thr1"], detection["canny_thr2"])
    # Keep the edges inside the edge ROI (the edge map is upside down)
    edge_map[_outside_roi(image_height, image_width, edge_roi)[::-1, :]] = 0
    edge_y, edge_x = np.where(edge_map != 0)
    if edge_x.size:
        rim_x, rim_y = detect_film_rim(edge_x, edge_y)
    else:
        detection_error = "No film edge pixels detected"
        rim_x = rim_y = np.array([], dtype=np.int32)

    # 3. Restrict contact candidates using the unflipped image coordinates.
    original_y = image_height - 1 - rim_y
    in_roi = (
        (rim_x >= x_start) & (rim_x < x_end)
        & (original_y >= y_start) & (original_y < y_end)
    )
    film_height_px = film_std_px = thickness_mm = thickness_error_mm = None
    try:
        if detection_error:
            raise ValueError(detection_error)
        # 4. Average the complete window around the highest rim point; if
        # several are equally high, take the one furthest into the film.
        average_width = detection["film_height_average_width_px"]
        if not 1 <= average_width <= ex1 - ex0:
            raise ValueError(
                "Film-height averaging width must fit in the edge detection ROI")
        if rim_y.size == 0:
            raise ValueError("No contour points for film-height measurement")
        highest_x = rim_x[rim_y == np.max(rim_y)]
        peak_x = int(np.min(highest_x) if film_on_left else np.max(highest_x))
        # An even-width window has one more column on one side of the peak;
        # mirror that too, so mirrored images give the same height
        half_width = (average_width - 1 - average_width // 2 if film_on_left
                      else average_width // 2)
        # The window is shifted to stay inside the edge ROI
        start = max(ex0, min(peak_x - half_width, ex1 - average_width))
        end = start + average_width
        values = rim_y[(rim_x >= start) & (rim_x < end)]
        if values.size != average_width:
            raise ValueError(
                "Incomplete contour in the film-height averaging range")
        film_height_px, film_std_px = float(
            np.mean(values)), float(np.std(values))
        if details is not None:
            details["film_level_std_px"] = film_std_px
        thickness_mm = (film_height_px - plate_height) * scale_mm_per_px
        thickness_error_mm = float(
            np.hypot(plate_std, film_std_px)) * scale_mm_per_px
    except ValueError as exc:
        if details is not None:
            details["film_height_failure"] = str(exc)
        if warn_on_failure:
            print(f"Warning: Film thickness measurement failed. {exc}")

    contact_x = contact_angle_deg = None
    contact_y = None
    fit = None
    try:
        if detection_error:
            raise ValueError(detection_error)
        # 5. Find the crossing of the mean plate level or plate rim nearest the
        # film: the leftmost one with the film on the left, else the rightmost.
        nearest_film = np.min if film_on_left else np.max
        contact_rim_x, contact_rim_y = rim_x[in_roi], rim_y[in_roi]
        if contact_rim_x.size == 0:
            raise ValueError("No contour points in the contact search range")
        tolerance = detection["plate_height_crossing_tolerance_px"]
        hits = np.flatnonzero(
            np.abs(contact_rim_y - plate_height) <= tolerance)
        extrapolated_fit = None
        if hits.size:
            contact_x = int(nearest_film(contact_rim_x[hits]))
            if details is not None:
                details["contact_method"] = "mean_plate_level"
        else:
            _, film_indices, plate_indices = np.intersect1d(
                contact_rim_x, plate_x, assume_unique=True, return_indices=True
            )
            hits = np.flatnonzero(
                np.abs(contact_rim_y[film_indices] -
                       plate_y[plate_indices]) <= tolerance
            )
            if hits.size:
                contact_x = int(nearest_film(contact_rim_x[film_indices[hits]]))
                if details is not None:
                    details["contact_method"] = "plate_rim"
            else:
                # Extrapolate the lowest visible contour to the mean plate level,
                # fitting from the lowest point into the film.
                # The intersection is deliberately not constrained to the ROI.
                start_x = contact_rim_x[int(np.argmin(contact_rim_y))]
                if film_on_left:
                    window = (contact_rim_x >= start_x - fit_width) & (
                        contact_rim_x <= start_x)
                else:
                    window = (contact_rim_x >= start_x) & (
                        contact_rim_x <= start_x + fit_width)
                if np.count_nonzero(window) < 2:
                    raise ValueError(
                        "Not enough contour points to extrapolate contact")
                slope, intercept = np.polyfit(
                    contact_rim_x[window], contact_rim_y[window], 1)
                if np.isclose(slope, 0):
                    raise ValueError(
                        "Cannot extrapolate a flat contour to the plate")
                contact_x = int(round((plate_height - intercept) / slope))
                extrapolated_fit = (slope, intercept)
                if details is not None:
                    details["contact_method"] = "extrapolation"

        # 6. Fit the local contour (or reuse the extrapolation) for the angle.
        if extrapolated_fit is not None:
            contact_y = image_height - 1 - int(round(plate_height))
        else:
            contact_y = image_height - 1 - int(rim_y[rim_x == contact_x][0])
        if extrapolated_fit is not None:
            slope, intercept = extrapolated_fit
        else:
            # Fit the contour from the contact point into the film
            if film_on_left:
                fit_mask = (
                    (rim_x >= contact_x - fit_width)
                    & (rim_x <= contact_x)
                )
            else:
                fit_mask = (
                    (rim_x >= contact_x)
                    & (rim_x <= contact_x + fit_width)
                )
            fit_x = rim_x[fit_mask]
            fit_y = rim_y[fit_mask]
            if fit_x.size < 2:
                raise ValueError(
                    "Not enough contour points to determine contact angle")
            slope, intercept = np.polyfit(fit_x, fit_y, 1)
        fit = (slope, intercept)
        contact_angle_deg = float(np.degrees(np.arctan(abs(slope))))
    except ValueError as exc:
        if details is not None:
            details["contact_angle_failure"] = str(exc)
        if warn_on_failure:
            print(f"Warning: Contact angle measurement failed: {exc}")

    # 7. Draw annotations in the original image orientation.
    # Draw annotations on the unflipped source image so the output has the
    # same orientation and pixel dimensions as the camera image.
    visualization = cv2.cvtColor(
        subtracted if show_binarised else original_image,
        cv2.COLOR_GRAY2BGR
    )

    # Draw the full film rim in blue and the measured plate rim in green.
    if rim_x.size:
        rim_points = np.column_stack(
            (rim_x, image_height - 1 - rim_y)
        ).astype(np.int32).reshape((-1, 1, 2))
        cv2.polylines(
            visualization, [rim_points], False, (255, 0, 0), 1, cv2.LINE_8
        )
    plate_points = np.column_stack(
        (plate_x, image_height - 1 - plate_y)
    ).astype(np.int32).reshape((-1, 1, 2))
    cv2.polylines(
        visualization, [plate_points], False, (0, 255, 0), 1, cv2.LINE_8
    )

    # Show the plate baseline as dashes and the mean film level as a solid line.
    plate_level_y = image_height - 1 - int(round(plate_height))
    dash_length_px = 10
    dash_gap_px = 5
    for x in range(0, image_width, dash_length_px + dash_gap_px):
        cv2.line(
            visualization, (x, plate_level_y),
            (min(x + dash_length_px - 1, image_width - 1), plate_level_y),
            (255, 255, 255), 1, cv2.LINE_8,
        )
    if film_height_px is not None:
        film_level_y = image_height - 1 - int(round(film_height_px))
        cv2.line(
            visualization, (0, film_level_y),
            (image_width - 1, film_level_y), (255, 255, 0), 1, cv2.LINE_8,
        )

    # Show the angle fit and mark the contact position down to the image edge.
    if fit is not None:
        slope, intercept = fit
        fit_y_left = image_height - 1 - int(round(intercept))
        fit_y_right = image_height - 1 - int(
            round(slope * (image_width - 1) + intercept)
        )
        cv2.line(
            visualization, (0, fit_y_left), (image_width - 1, fit_y_right),
            (0, 0, 255), 1, cv2.LINE_8,
        )
    if contact_x is not None and contact_y is not None:
        cv2.line(
            visualization, (contact_x, contact_y), (contact_x,
                                                    image_height - 1),
            (0, 255, 255), 1, cv2.LINE_8,
        )

    # The ROIs are shown on the binarised (saved) images, not on the original;
    # the live view draws them itself there
    if show_binarised:
        visualization = draw_film_rois(
            visualization, (y_start, y_end, x_start, x_end), edge_roi,
            (image_height, image_width))

    # Keep summary labels in fixed positions.
    labels = (
        (f"Film thickness: {thickness_mm:.3f} ± {thickness_error_mm:.3f} mm"
         if thickness_mm is not None and thickness_error_mm is not None
         else "Film thickness: -"),
        (f"Contact angle: {contact_angle_deg:.1f}°"
         if contact_angle_deg is not None else "Contact angle: -"),
    )
    # Outline the labels so they remain legible on either black or white.
    text_color = (255, 255, 255) if show_binarised else (255, 255, 0)
    visualization_rgb = Image.fromarray(
        cv2.cvtColor(visualization, cv2.COLOR_BGR2RGB)
    )
    draw = ImageDraw.Draw(visualization_rgb)
    label_font = _film_label_font(24)
    for line, label in enumerate(labels):
        draw.text(
            (16, 32 + line * 32),
            label,
            font=label_font,
            fill=text_color,
            stroke_width=2,
            stroke_fill=(0, 0, 0),
            anchor="ls",
        )
    # Position pixel labels beside their respective reference lines.
    level_font = _film_label_font(18)
    line_label_gap_px = 8
    draw.text(
        (image_width - 1, plate_level_y + line_label_gap_px),
        f"{plate_height:.2f} ± {plate_std:.2f} px",
        font=level_font, fill=text_color, stroke_width=2,
        stroke_fill=(0, 0, 0), anchor="rt",
    )
    if film_height_px is not None and film_std_px is not None:
        draw.text(
            (image_width - 1, film_level_y - line_label_gap_px),
            f"{film_height_px:.2f} ± {film_std_px:.2f} px",
            font=level_font, fill=text_color, stroke_width=2,
            stroke_fill=(0, 0, 0), anchor="rb",
        )
    if contact_x is not None:
        # Put the label on the film side of the contact line
        label_x, anchor = ((contact_x - line_label_gap_px, "rb") if film_on_left
                           else (contact_x + line_label_gap_px, "lb"))
        draw.text(
            (label_x, image_height - 1 - line_label_gap_px),
            f"{contact_x} px",
            font=level_font, fill=text_color, stroke_width=2,
            stroke_fill=(0, 0, 0), anchor=anchor,
        )

    visualization = cv2.cvtColor(
        np.asarray(visualization_rgb), cv2.COLOR_RGB2BGR
    )
    return (thickness_mm, thickness_error_mm, contact_angle_deg, film_height_px), visualization


def _outside_roi(height: int, width: int,
                 roi: tuple[int, int, int, int]) -> np.ndarray:
    """Return a mask that is True outside roi (plain pixel positions)."""
    outside = np.ones((height, width), dtype=bool)
    y_start, y_end, x_start, x_end = roi
    outside[y_start:y_end, x_start:x_end] = False
    return outside


def binarise_image(image: np.ndarray, threshold: float) -> np.ndarray:
    """Return a 0/255 image: 255 where brighter than the threshold."""
    return ((image > threshold) * 255).astype(np.uint8)


def detect_film_rim(
    edge_x: np.ndarray,
    edge_y: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Return the highest detected rim pixel at each x-coordinate.

    The image is vertically flipped before detection, so higher y-values
    correspond to higher points in the original image.
    """
    # Store one y-coordinate per image column; -1 marks columns with no edge.
    rim_y_by_x = np.full(int(np.max(edge_x)) + 1, -1, dtype=np.int32)

    # Keep the largest y-coordinate in each column, which is the upper rim
    # because callers flip the image so y increases upward.
    np.maximum.at(rim_y_by_x, edge_x, edge_y)

    # Return only columns where an edge was detected.
    rim_x = np.flatnonzero(rim_y_by_x >= 0)
    return rim_x, rim_y_by_x[rim_x]


if __name__ == "__main__":
    # Test the film height and contact angle analysis, for example with other
    # settings or after a change to the algorithm. Two modes:
    #   "experiment": rerun a finished experiment and update its run CSVs,
    #                 processed images, metadata and summary plot
    #   "images":     measure bursts of loose test images, saving CSVs and
    #                 processed images per burst in TEST_OUTPUT_DIR
    # Run this file directly (not with -m) so the settings below are the ones used.
    import csv
    import json
    from pathlib import PureWindowsPath

    from tcm_control.initialise_config import FilmDetection
    from tcm_control.post_processing.metadata_summary_plots import (
        plot_film_height_contact_angle,
    )
    from tcm_utils.file_dialogs import pick_folder

    # --------------------------------------------------------------------------
    # 0. Settings
    # --------------------------------------------------------------------------
    MODE = "images"  # "experiment" or "images"

    # Experiment mode: folder to reprocess; None opens a folder picker
    EXPERIMENT_DIR: Path | None = None

    # Images mode: the empty channel, and bursts of film images by name. A
    # burst of one image gives no spread, so no contact-angle error; the glob
    # also picks up bursts saved as <name>_1.tif ... <name>_5.tif
    TEST_IMAGE_DIR = Path(__file__).parents[2] / "test_images" / "from_run"
    TEST_EMPTY_CHANNEL = TEST_IMAGE_DIR / "261208_102849_empty_channel.tif"
    TEST_BURSTS = {
        "final_film": sorted(TEST_IMAGE_DIR.glob("261208_*_final_film_*.tif")),
        "after_withdrawal": sorted(TEST_IMAGE_DIR.glob("261208_*_film_after_withdrawal.tif")),
    }
    TEST_OUTPUT_DIR = TEST_IMAGE_DIR.parent / "output"  # control/test_images/output
    # Detection settings of the test images (taken with the film on the right);
    # the [film.detection] defaults fill in the rest
    TEST_IMAGE_DETECTION = {"film_side": "right", "contact_point_roi": (256, -64, 15, 640)}

    # Camera scale; None uses the experiment's metadata, or in images mode the
    # camera module's default calibration
    SCALE_MM_PER_PX: float | None = None

    # Detection settings to change for this rerun, by [film.detection] key, e.g.
    # {"contact_angle_fit_width_px": 20}. Experiment mode starts from the
    # experiment's own settings, images mode from TEST_IMAGE_DETECTION
    DETECTION_CHANGES: dict = {}

    if MODE not in ("experiment", "images"):
        raise ValueError(
            f'MODE must be "experiment" or "images", not {MODE!r}')

    # --------------------------------------------------------------------------
    # Images mode: measure the loose test images and stop
    # --------------------------------------------------------------------------
    if MODE == "images":
        from tcm_control.devices.camera import DEFAULT_SCALE_MM_PER_PX
        # from skimage.filters import try_all_threshold
        # import matplotlib.pyplot as plt

        # # Compare different thresholding methods
        # img = cv2.imread(str(TEST_BURSTS["final_film"][0]))
        # fig, ax = try_all_threshold(img, figsize=(10, 8), verbose=True)
        # plt.show()

        scale_mm_per_px = SCALE_MM_PER_PX or DEFAULT_SCALE_MM_PER_PX
        # Validate the settings like an experiment TOML
        detection = FilmDetection.model_validate(
            {**TEST_IMAGE_DETECTION, **DETECTION_CHANGES}).model_dump()

        # Measure the plate in the empty channel
        plate_measurement = measure_plate_height(TEST_EMPTY_CHANNEL, detection)
        plate_height_px, plate_std_px, *_, threshold = plate_measurement
        print(
            f"Determined plate height: {plate_height_px:.1f} ± {plate_std_px:.1f} px"
            f" (background threshold {threshold:.0f})")

        # Measure each burst like a run: CSVs and processed images per burst
        for burst_name, burst_paths in TEST_BURSTS.items():
            if not burst_paths:
                raise FileNotFoundError(
                    f"No images found for burst {burst_name!r} in {TEST_IMAGE_DIR}")
            burst_dir = TEST_OUTPUT_DIR / burst_name
            burst_dir.mkdir(parents=True, exist_ok=True)
            print(f"\n{burst_name}: {len(burst_paths)} image(s)")
            film_height_mm, film_error_mm, contact_angle_deg, contact_angle_error_deg = record_film_measurement(
                burst_dir, TEST_EMPTY_CHANNEL, burst_paths, plate_measurement,
                scale_mm_per_px, detection)

            # Show each image's values and the burst result
            with (burst_dir / logger.TCM_SUBDIR / "film_measurement_images.csv").open(
                    newline="", encoding="utf-8") as file:
                for row in csv.DictReader(file):
                    print(f"  image {row['image_number']}: "
                          f"height {row['film_height_mm'] or '-'} mm, "
                          f"angle {row['contact_angle_deg'] or '-'} deg")
            if film_height_mm is not None:
                print(f"  film height:   {film_height_mm:.3f} ± {film_error_mm:.3f} mm")
            if contact_angle_deg is not None:
                angle_error = (f"{contact_angle_error_deg:.2f}"
                               if contact_angle_error_deg is not None else "-")
                print(f"  contact angle: {contact_angle_deg:.2f} ± {angle_error} deg")
        raise SystemExit

    # --------------------------------------------------------------------------
    # 1. Load the experiment metadata
    # --------------------------------------------------------------------------
    if EXPERIMENT_DIR is None:
        EXPERIMENT_DIR = pick_folder(
            "film_reprocessing", title="Select experiment folder to reprocess")
    experiment_dir = Path(EXPERIMENT_DIR)
    metadata_path = experiment_dir / "metadata.json"
    if not metadata_path.is_file():
        raise FileNotFoundError(
            f"No metadata.json in {experiment_dir}; select an experiment folder "
            "(the one that contains run1/, run2/, ...).")
    with metadata_path.open(encoding="utf-8") as file:
        metadata = json.load(file)

    # Start from the experiment's own detection settings. Experiments from
    # before these were in the TOML have them in runtime.processing.film_height,
    # and were all taken with the film on the right
    stored = metadata["configuration"]["film"].get("detection")
    if stored is None:
        old = dict(metadata["runtime"].get("processing", {}).get("film_height", {}))
        stored = {"film_side": "right", "contact_point_roi": (256, -64, 15, 640),
                  **{key: old[key] for key in FilmDetection.model_fields if key in old},
                  "image_crop_px": old.get("image_crop_px", old.get("image_crop_left"))}
    # Older experiments left image_crop_px columns at the contact-side edge out
    # of the plate height; the edge ROI now leaves them out of all detection
    stored = dict(stored)
    crop = stored.pop("image_crop_px", None)
    if crop and "edge_detection_roi" not in stored:
        stored["edge_detection_roi"] = ((0, 0, 0, -crop) if stored["film_side"] == "left"
                                        else (0, 0, crop, 0))
    detection = FilmDetection.model_validate({**stored, **DETECTION_CHANGES}).model_dump()
    print(f"Detection settings: {detection}")

    # Use the scale the experiment was measured with, unless overridden above
    scale_mm_per_px = SCALE_MM_PER_PX
    if scale_mm_per_px is None:
        scale_mm_per_px = metadata["configuration"]["devices"]["camera"]["scale_mm_per_px"]
    print(f"Reprocessing films in {experiment_dir} "
          f"with scale {scale_mm_per_px:.5f} mm/px")

    # --------------------------------------------------------------------------
    # 2. Remeasure every run (and test run) that has a film measurement
    # --------------------------------------------------------------------------
    # The same folders the summary plot reads: run/, run<N>/ and any test run.
    # The CSV is in the run's tcm subfolder; older experiments have it in the run
    # folder itself (the new CSVs are then written to the tcm subfolder)
    csv_paths = sorted(experiment_dir.glob(f"*/{logger.TCM_SUBDIR}/film_measurement.csv"))
    csv_paths += sorted(experiment_dir.glob("*/film_measurement.csv"))
    if not csv_paths:
        raise FileNotFoundError(
            f"No film_measurement.csv found in the run folders of {experiment_dir} "
            f"(nor in their {logger.TCM_SUBDIR} subfolders); is this a film-mode "
            "experiment?")

    for csv_path in csv_paths:
        run_dir = (csv_path.parent.parent if csv_path.parent.name == logger.TCM_SUBDIR
                   else csv_path.parent)

        # Read the previous measurement for its image paths and time
        with open_with_retry(csv_path, newline="", encoding="utf-8") as file:
            previous = next(csv.DictReader(file))

        # Image paths may have been written on Windows (camera\image.tif)
        background_path = run_dir.joinpath(
            *PureWindowsPath(previous["background_image"]).parts)
        # Older CSVs have a single original_image instead of a burst
        film_names = (previous.get("original_images")
                      or previous["original_image"]).split(";")
        film_paths = [run_dir.joinpath(*PureWindowsPath(name).parts)
                      for name in film_names]

        # Measure the plate, then the film; this overwrites the run's CSV and
        # processed image, keeping the original measurement time
        print(f"\n{run_dir.name}: {len(film_paths)} image(s), {film_paths[0].name}")
        plate_measurement = measure_plate_height(background_path, detection)
        try:
            film_height_mm, film_error_mm, contact_angle_deg, contact_angle_error_deg = record_film_measurement(
                run_dir, background_path, film_paths, plate_measurement,
                scale_mm_per_px, detection, time=previous["time"])
        except (OSError, ValueError, RuntimeError, cv2.error) as exc:
            print(f"Film measurement failed: {exc}")
            continue

        # Compare with the previous result
        def show(value: str | float | None, fmt: str) -> str:
            return "-" if value in (None, "") else format(float(value), fmt)
        print(f"  film height (mm):     {show(previous['film_height_mm'], '.3f')} "
              f"-> {show(film_height_mm, '.3f')} ± {show(film_error_mm, '.3f')}")
        print(f"  contact angle (deg):  {show(previous['contact_angle_deg'], '.2f')} "
              f"-> {show(contact_angle_deg, '.2f')} ± {show(contact_angle_error_deg, '.2f')}")

    # --------------------------------------------------------------------------
    # 3. Store the settings used in the metadata
    # --------------------------------------------------------------------------
    # The experiment's configuration stays as it was run; the settings of this
    # rerun go with the processing description
    film_processing = metadata["runtime"].setdefault(
        "processing", {}).setdefault("film_height", {})
    film_processing.update({
        "detection": detection,
        "threshold_method":
            "skimage.filters.threshold_otsu; film uses the lower of the empty-channel and film-image thresholds",
        "scale_mm_per_px": scale_mm_per_px,
        "reprocessed": timestamp_str(),
    })
    logger.write_run_metadata(experiment_dir, metadata)

    # --------------------------------------------------------------------------
    # 4. Redraw the summary plot
    # --------------------------------------------------------------------------
    plot_film_height_contact_angle(experiment_dir)
