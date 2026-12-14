"""Live camera view with controls for the camera, light and film measurement.

Use it to set up the camera, lighting and film detection before an experiment.
The live view opens first; the two control windows open to the right of it:

- "Camera live view": the image at its true pixel size, with the mean grey
  level, the share of saturated (255) and black (0) pixels, a focus measure
  (higher is sharper) and the frame rate below it, and buttons to zoom, save
  a snapshot and show or hide the camera controls. The other camera views
  (layer preview, cleaning check) use the same window, from
  tcm_control.camera_window. Closing it ends the program.
- "Camera controls": shown with "Show controls" and hidden with "Hide
  controls" (the same button; its label says what a click does). Exposure,
  gain, LED light, flip and ROI, and the film measurement button. Drag a
  slider, or type a value and press Enter. Reset goes back to the starting
  values. Hiding it (with the button or its X) also hides the film window and
  switches the measurement off.
- "Film measurement": shown with "Show film measurement", which switches the
  measurement on; hiding it ("Hide film measurement" or its X) switches it off.
  Take an empty-channel picture or open one from a file, after which the
  [film.detection] settings are usable too. Switching off and on again uses
  the last empty-channel picture. Measure burst measures a burst of
  pictures as an experiment does. Changing the film side mirrors the contact
  and edge ROIs. Reset goes back to the starting values.

The program starts from the config defaults in initialise_config.py (or the
TOML in CONFIG_PATH). "Update defaults" in either window writes that window's
values as the new config defaults, after you type y in the terminal: the
[devices.camera] and [film.detection] defaults in initialise_config.py, and
the scale in DEFAULT_SCALE_MM_PER_PX in devices/camera.py. Commit those files
to keep them.

While the film measurement is on, the contact ROI is drawn in magenta and the
edge detection ROI in orange. Both
move and shrink with the camera ROI, so they stay on the same part of the image.

Keys (in any of the windows, but not while typing in a text field); each
button has its key underlined:
    + / -  zoom in or out
    c      show or hide the camera controls (hiding also hides the film
           window and switches the measurement off)
    f      switch between the full frame with the ROI drawn on it and the
           cropped ROI (what experiments save)
    s      save a snapshot as TIFF in SNAPSHOT_DIR: the image as shown, or
           the cropped frame at full bit depth with annotations off
    a      switch saving the annotations in snapshots on or off
    r / u  reset the camera controls / update their defaults
    l      show or hide the film measurement window, switching the
           measurement on or off
    t      take an empty-channel picture (measurement on)
    o      open an empty-channel image from a file instead (taken with the
           current ROI and flip)
    m      measure a burst of film pictures like an experiment does (the
           [film] nr_film_images, saved and measured in a new folder in
           SNAPSHOT_DIR with the processed images and CSVs)
    b      show the measurement on the binarised image (with the contact ROI)
           or on the camera image
    p      print the settings as [devices.camera] and [film.detection]
           blocks for the experiment TOML
    e / d  reset the film measurement settings / update their defaults
    q/Esc  quit (also prints the settings); Esc also works while typing

The ROI and flip are applied after capture, like in the experiments: the frame
is flipped first and then cropped. ROI ends of 0 mean the full extent and
negative values count from the far edge (an x end of -15 leaves out the last
15 columns), as in the TOML. The contact and edge ROIs are relative to the
cropped image.
"""

import ast
import shutil
import subprocess
import sys
import time
import tkinter as tk
import tomllib
import traceback
from pathlib import Path

import cv2
import numpy as np
import tifffile

import tcm_control.devices.camera as camera_module
from tcm_control import initialise_config
from tcm_control.camera_window import (CameraWindow, SliderEntry, fit_width, move_window,
                                       roi_sliders,
                                      shortcut, to_uint8)
from tcm_control.devices import Camera, CoughMachine
from tcm_control.devices.camera import DEFAULT_SCALE_MM_PER_PX, crop_to_roi, resolve_roi
from tcm_control.imaging import take_snapshot
from tcm_control.initialise_config import CameraInputs, Film, FilmDetection
from tcm_control.liquid_film import (draw_film_rois, measure_film_frame, measure_plate_height,
                                     record_film_measurement)
from tcm_utils.file_dialogs import find_repo_root, pick_file
from tcm_utils.io_utils import prompt_yes_no
from tcm_utils.time_utils import timestamp_str

# ------------------------------------------------------------------------------
# Settings
# ------------------------------------------------------------------------------

# Start from the [devices.camera] and [film.detection] sections of this
# experiment TOML; None (or a setting the TOML leaves out) uses the config
# defaults, which the Update defaults buttons change
CONFIG_PATH: str | None = None

ZOOM = 1.0

# Snapshots and the empty-channel picture go here; None uses .temp/camera_live_view
SNAPSHOT_DIR: str | None = None

def format_default(value: object) -> str:
    """Write a value as Python source, with double-quoted strings."""
    return f'"{value}"' if isinstance(value, str) else repr(value)


def write_defaults(path: Path, values: dict, class_name: str | None = None) -> None:
    """Replace default values in a Python source file.

    With class_name, each key is a field of that settings class, whose
    setting(...) call has a default= argument; without, each key is a
    module-level assignment. Python's own parser finds the values, so the rest
    of the file is left exactly as it was.
    """
    source = path.read_bytes()
    tree = ast.parse(source)
    body = tree.body
    if class_name is not None:
        body = next(node.body for node in tree.body
                    if isinstance(node, ast.ClassDef) and node.name == class_name)

    # The source node of each value to replace
    targets = {}
    for node in body:
        if class_name is not None and isinstance(node, ast.AnnAssign):
            name = getattr(node.target, "id", None)
            if name in values:
                targets[name] = next(keyword.value for keyword in node.value.keywords
                                     if keyword.arg == "default")
        elif class_name is None and isinstance(node, ast.Assign):
            name = getattr(node.targets[0], "id", None)
            if name in values:
                targets[name] = node.value
    missing = set(values) - set(targets)
    if missing:
        raise ValueError(f"No default found for {sorted(missing)} in {path}")

    # The parser counts columns in UTF-8 bytes from the start of each line.
    # Replace from the end of the file, so earlier positions stay valid
    line_starts = [0]
    for line in source.splitlines(keepends=True):
        line_starts.append(line_starts[-1] + len(line))
    for name, node in sorted(targets.items(), reverse=True,
                             key=lambda item: (item[1].lineno, item[1].col_offset)):
        start = line_starts[node.lineno - 1] + node.col_offset
        end = line_starts[node.end_lineno - 1] + node.end_col_offset
        source = source[:start] + \
            format_default(values[name]).encode() + source[end:]
    path.write_bytes(source)


if __name__ == "__main__":
    # --------------------------------------------------------------------------
    # 1. Collect the starting values
    # --------------------------------------------------------------------------
    config = {}
    if CONFIG_PATH is not None:
        with open(CONFIG_PATH, "rb") as file:
            config = tomllib.load(file)
    # Missing settings get their defaults, checked like in an experiment
    camera_config = CameraInputs.model_validate(
        config.get("devices", {}).get("camera", {})).model_dump()
    detection = FilmDetection.model_validate(
        config.get("film", {}).get("detection", {})).model_dump()
    # Pictures in a burst, as in an experiment
    nr_film_images = Film.model_validate(config.get("film", {})).nr_film_images
    exposure_us = camera_config["camera_exposure_us"]
    # None: the camera's current gain
    gain_db = camera_config["camera_gain_db"]
    led = camera_config["led_brightness"]
    roi, flip = camera_config["roi"], camera_config["flip"]
    scale_mm_per_px = camera_config["scale_mm_per_px"] or DEFAULT_SCALE_MM_PER_PX

    # The defaults as they are in the source files now, to show what Update
    # defaults changes (kept up to date after each update)
    camera_defaults = CameraInputs().model_dump()
    detection_defaults = FilmDetection().model_dump()
    scale_defaults = {"DEFAULT_SCALE_MM_PER_PX": DEFAULT_SCALE_MM_PER_PX}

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

        # The frame size sets the ROI slider ranges; negative values count
        # from the far edge, as in the TOML
        height, width = camera.capture_frame().shape[:2]
        contact_roi = detection["contact_point_roi"]

        # Everything the callbacks change while the program runs
        state = {
            "show_cropped": False, "show_binarised": False,
            # Whether the film measurement is switched on (camera controls
            # window), and the last empty-channel image, kept when it is
            # switched off so switching on again uses it
            "measuring": False, "empty_path": None, "plate_measurement": None,
            # ROI and flip of the empty-channel image, and the plate settings
            # the plate measurement was made with
            "plate_view": None, "plate_settings": None,
            "film_side": detection["film_side"],
            # Which film window controls are usable (see set_film_controls)
            "film_controls": None,
            # Whether the live view has been put in place (after the first frame)
            "windows_placed": False,
            "frame_interval_s": None, "previous_time": time.perf_counter(),
            "exposure_us": exposure_us, "gain_db": gain_db, "led": led,
            "cropped": None,
            # Camera crop (plain pixel positions) the contact and edge ROIs belong to
            "crop": None,
        }
        try:
            state["crop"] = resolve_roi(roi, height, width)
        except ValueError:
            pass  # shown as an error in the live view
        # The starting contact and edge ROIs belong to this crop
        start_crop = state["crop"]

        # ----------------------------------------------------------------------
        # 3. Live view window: the image, with a status line and zoom and
        # snapshot buttons below it (the same window as the other camera views)
        # ----------------------------------------------------------------------
        # Closing it (or Esc or q) ends the program, see quit_app below
        window = CameraWindow("Camera live view", snapshot_dir, snapshot_name="live_view",
                              zoom=ZOOM, on_close=lambda: quit_app())
        root = window.root
        # Every button has a key, shown in its label; buttons[key] presses it.
        # The window already has - and + (zoom) and s (snapshot)
        buttons = window.buttons

        def update_defaults(window_name: str, groups: list) -> None:
            """Write new config defaults after confirmation in the terminal.

            groups holds (source file, settings class or None for module-level
            constants, current defaults, new values). The windows wait while
            the terminal asks.
            """
            changes = [(path, name, defaults[name], value)
                       for path, _, defaults, values in groups
                       for name, value in values.items() if value != defaults[name]]
            if not changes:
                print(f"\n{window_name}: the defaults already have these values")
                return
            print(f"\nNew defaults from the {window_name} window:")
            for path, name, old, new in changes:
                print(
                    f"  {name}: {format_default(old)} -> {format_default(new)}  ({path.name})")
            if CONFIG_PATH is not None:
                print(
                    "The TOML in CONFIG_PATH still overrides these where it sets them.")
            print("(The windows wait until you answer.)")
            if not prompt_yes_no("Type y and press Enter to write them, or press Enter to cancel",
                                 default=False):
                print("Defaults not changed")
                return
            for path, class_name, defaults, values in groups:
                changed = {name: value for name, value in values.items()
                           if value != defaults[name]}
                if changed:
                    write_defaults(path, changed, class_name)
                    defaults.update(changed)
            # The template lists the defaults; a new Python process reads the new ones
            subprocess.run([sys.executable, "-m", "tcm_control.config.regenerate_template"],
                           check=True)
            print("Defaults written; commit the changed files to keep them.")

        # ----------------------------------------------------------------------
        # 4. Camera controls window
        # ----------------------------------------------------------------------
        # The shared camera controls (camera_window.py), hidden until the
        # Controls button (c) in the live view opens and closes them. They start from the
        # config ROI; the camera itself captures the full frame (see above)
        controls = window.add_controls(camera, tcm, led_brightness=led, roi=roi)
        exposure_slider, gain_slider, led_slider = (
            controls.exposure, controls.gain, controls.led)
        flip_var = controls.flip_var
        camera_roi_sliders = controls.roi_sliders

        # View buttons
        view_frame = tk.Frame(controls.window)
        view_frame.grid(row=9, column=0, columnspan=4,
                        sticky="w", padx=10, pady=(10, 10))

        def toggle_cropped() -> None:
            state["show_cropped"] = not state["show_cropped"]

        buttons["f"] = tk.Button(
            view_frame, **shortcut("&Full frame / ROI"), command=toggle_cropped)
        buttons["f"].pack(side="left")

        def toggle_measurement() -> None:
            state["measuring"] = not state["measuring"]
            state["plate_measurement"] = None
            state["plate_settings"] = None  # measured again in the next frame
            if not state["measuring"]:
                film_result.set("Measurement off")
                print("Film measurement off")
            elif state["empty_path"] is None:
                film_result.set("Take or open an empty-channel picture")
            else:
                print(f"Film measurement on; empty channel {state['empty_path']}")
            # Switching on opens the film window, switching off closes it; the
            # button label says what the next click does
            if state["measuring"]:
                show_film_window()
                buttons["l"].configure(**shortcut("Hide fi&lm measurement"))
            else:
                film.withdraw()
                buttons["l"].configure(**shortcut("Show fi&lm measurement"))

        buttons["l"] = tk.Button(view_frame, **shortcut("Show fi&lm measurement"),
                                 command=toggle_measurement)
        # Same width with either label, so the buttons after it stay in place
        fit_width(buttons["l"], "Show fi&lm measurement", "Hide fi&lm measurement")
        buttons["l"].pack(side="left", padx=(6, 0))

        def reset_camera() -> None:
            # Back to the values the program started with
            controls.reset()

        def update_camera_defaults() -> None:
            flip_value = flip_var.get()
            update_defaults("camera controls", [(
                Path(initialise_config.__file__), "CameraInputs", camera_defaults, {
                    "led_brightness": led_slider.get(),
                    "camera_exposure_us": exposure_slider.get(),
                    "camera_gain_db": gain_slider.get(),
                    "roi": current_roi(),
                    "flip": None if flip_value == "none" else flip_value,
                })])

        buttons["r"] = tk.Button(
            view_frame, **shortcut("&Reset"), command=reset_camera)
        buttons["r"].pack(side="left", padx=(12, 0))
        buttons["u"] = tk.Button(view_frame, **shortcut("&Update defaults"),
                                 command=update_camera_defaults)
        buttons["u"].pack(side="left", padx=(6, 0))

        def current_roi() -> tuple[int, int, int, int]:
            return tuple(slider.get() for slider in camera_roi_sliders)

        # ----------------------------------------------------------------------
        # 5. Film measurement window
        # ----------------------------------------------------------------------
        film = tk.Toplevel(root)
        # Hidden until the film measurement is switched on
        film.withdraw()
        film.title("Film measurement")
        film.resizable(False, False)

        # Camera scale: typed only, no slider, and greyed out unless Edit is
        # ticked, so it is not changed by accident
        scale_var = tk.StringVar(value=repr(float(scale_mm_per_px)))
        tk.Label(film, text="Scale", anchor="w").grid(
            row=0, column=0, sticky="w", padx=(10, 6), pady=(8, 2))
        scale_frame = tk.Frame(film)
        scale_frame.grid(row=0, column=1, columnspan=3, sticky="w", pady=(8, 2))
        scale_entry = tk.Entry(scale_frame, textvariable=scale_var, width=22,
                               state="disabled")
        scale_entry.pack(side="left")
        tk.Label(scale_frame, text="mm/px", anchor="w").pack(side="left", padx=(6, 0))
        scale_edit = tk.BooleanVar(value=False)

        def show_scale_edit() -> None:
            # Usable when ticked, and the rest of the film window is usable
            usable = scale_edit.get() and state["film_controls"] == "on"
            scale_entry.configure(state="normal" if usable else "disabled")

        tk.Checkbutton(scale_frame, text="Edit", variable=scale_edit,
                       command=show_scale_edit).pack(side="left", padx=(12, 0))

        # Film side as radio buttons; switching mirrors the contact and edge ROIs
        film_side_var = tk.StringVar(value=detection["film_side"])
        tk.Label(film, text="Film side", anchor="w").grid(
            row=1, column=0, sticky="w", padx=(10, 6), pady=2)
        side_frame = tk.Frame(film)
        side_frame.grid(row=1, column=1, columnspan=3, sticky="w", pady=2)

        def mirror_roi(sliders: list[SliderEntry]) -> None:
            # A distance from the left edge becomes the same distance from the
            # right edge, which is its negative: (640, -15) becomes (15, -640).
            # An x start of 0 stays a full-extent end of 0
            x_start, x_end = sliders[2].get(), sliders[3].get()
            sliders[2].set(-x_end)
            sliders[3].set(-x_start)

        def change_side() -> None:
            if film_side_var.get() != state["film_side"]:
                mirror_roi(contact_sliders)
                mirror_roi(edge_sliders)
                state["film_side"] = film_side_var.get()

        for side in ("left", "right"):
            tk.Radiobutton(side_frame, text=side, value=side, variable=film_side_var,
                           command=change_side).pack(side="left")

        # Detection settings: ([film.detection] key, label, from, to, step, unit)
        film_settings = [
            ("canny_thr1", "Canny lower threshold", 0, 255, 1, ""),
            ("canny_thr2", "Canny upper threshold", 0, 255, 1, ""),
            ("plate_height_crossing_tolerance_px",
             "Plate crossing tolerance", 0, 20, 1, "px"),
            ("film_height_average_width_px",
             "Film height averaging width", 1, 640, 1, "px"),
            ("plate_background_extension_px",
             "Plate background extension", 0, 10, 1, "px"),
            ("contact_angle_fit_width_px",
             "Contact angle fit width", 1, 100, 1, "px"),
        ]
        film_sliders = {
            name: SliderEntry(film, row, label, from_, to,
                              step, detection[name], unit)
            for row, (name, label, from_, to, step, unit) in enumerate(film_settings, start=2)
        }
        row = len(film_settings) + 2
        contact_sliders = roi_sliders(
            film, row, "Contact ROI", contact_roi, height, width)
        row += 5
        # Area in which edges are detected; all zeros is the whole image
        edge_sliders = roi_sliders(film, row, "Edge detection ROI",
                                   detection["edge_detection_roi"], height, width)
        row += 5

        # Result of the latest frame
        film_result = tk.StringVar(
            value="Measurement off: switch it on in the camera controls")
        film_result_label = tk.Label(film, textvariable=film_result, anchor="w",
                                     justify="left", font=("Courier", 10))
        film_result_label.grid(
            row=row, column=0, columnspan=4, sticky="w", padx=10, pady=(8, 2))
        row += 1
        # Result of the latest burst (Measure burst)
        burst_result = tk.StringVar(value="")
        burst_result_label = tk.Label(film, textvariable=burst_result, anchor="w",
                                      justify="left", font=("Courier", 10))
        burst_result_label.grid(
            row=row, column=0, columnspan=4, sticky="w", padx=10, pady=(0, 2))
        row += 1

        def current_detection() -> dict:
            """The [film.detection] settings as set in the film window."""
            return {
                **detection,
                "film_side": film_side_var.get(),
                **{name: slider.get() for name, slider in film_sliders.items()},
                "contact_point_roi": tuple(slider.get() for slider in contact_sliders),
                "edge_detection_roi": tuple(slider.get() for slider in edge_sliders),
            }

        def measure_burst() -> None:
            """Take a burst of film pictures and measure it like an experiment.

            As in cough.py after making a layer: nr_film_images pictures right
            after each other (take_snapshot, light kept on), measured by
            record_film_measurement. Everything goes to a new folder in the
            snapshot folder: the pictures and a copy of the empty-channel
            picture in camera/, the processed images, and the CSVs in tcm/.
            The windows wait meanwhile.
            """
            if state["plate_measurement"] is None:
                burst_result.set("Burst: no plate found in the empty-channel picture")
                return
            try:
                scale = float(scale_var.get())
            except ValueError:
                burst_result.set(f"Burst: scale {scale_var.get()!r} is not a number")
                return
            burst_dir = snapshot_dir / f"{timestamp_str()}_film_burst"
            camera_dir = burst_dir / "camera"
            camera_dir.mkdir(parents=True)
            empty_path = Path(shutil.copy2(state["empty_path"], camera_dir))

            # Experiments let the camera crop; the live view crops itself, so
            # the camera gets the ROI for the burst only
            live_roi, live_dir = camera.roi, camera.output_dir
            camera.roi, camera.output_dir = current_roi(), camera_dir
            try:
                film_paths = [
                    take_snapshot(camera, tcm,
                                  filename=("final_film" if nr_film_images == 1
                                            else f"final_film_{number}"),
                                  brightness=state["led"], leave_light_on=True)
                    for number in range(1, nr_film_images + 1)]
            finally:
                camera.roi, camera.output_dir = live_roi, live_dir

            try:
                height_mm, height_error_mm, angle_deg, angle_error_deg = (
                    record_film_measurement(burst_dir, empty_path, film_paths,
                                            state["plate_measurement"], scale,
                                            current_detection()))
            except (OSError, ValueError, RuntimeError, cv2.error) as exc:
                burst_result.set(f"Burst failed: {exc}")
                print(f"Burst measurement failed: {exc}")
                return
            height_text = ("-" if height_mm is None
                           else f"{height_mm:.3f} ± {height_error_mm:.3f} mm")
            angle_text = ("-" if angle_deg is None else f"{angle_deg:.2f}"
                          + ("" if angle_error_deg is None else f" ± {angle_error_deg:.2f}")
                          + " deg")
            burst_result.set(f"Burst of {nr_film_images}: {height_text}, {angle_text}")
            print(f"Burst of {nr_film_images} in {burst_dir}\n"
                  f"Film height: {height_text}; contact angle: {angle_text}")

        def take_empty_channel() -> None:
            # The empty channel is saved and measured like in an experiment
            path = snapshot_dir / f"{timestamp_str()}_empty_channel.tif"
            tifffile.imwrite(path, state["cropped"])
            use_empty_channel(path)
            print(f"Empty channel saved as {path}")

        def use_empty_channel(path: Path) -> None:
            # It belongs to the current ROI and flip
            state["empty_path"] = path
            state["plate_view"] = (current_roi(), flip_var.get())
            state["plate_settings"] = None  # measured in the next frame

        def open_empty_channel() -> None:
            """Use an empty-channel image from a file, e.g. from an experiment.

            It must be taken with the current ROI and flip: the same size as
            the cropped frame.
            """
            path = pick_file("empty_channel_image", "Open an empty-channel image",
                             filetypes=(("Images", "*.tif *.tiff *.png"),
                                        ("All files", "*.*")),
                             default_dir=snapshot_dir)
            if path is None:
                return
            image = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
            if image is None:
                film_result.set(f"Cannot read {path.name}")
                return
            if image.shape != state["cropped"].shape:
                film_result.set(
                    f"{path.name} is {image.shape[1]}x{image.shape[0]} px, the cropped "
                    f"frame {state['cropped'].shape[1]}x{state['cropped'].shape[0]} px:\n"
                    "set the ROI it was taken with")
                return
            use_empty_channel(path)
            print(f"Empty channel from {path}")

        def toggle_binarised() -> None:
            state["show_binarised"] = not state["show_binarised"]

        def print_settings() -> None:
            # Every line is indented like the sub-sections in the experiment
            # TOMLs (4 spaces), so the blocks can be pasted in as they are
            indent = "    "
            print("\nSettings for the experiment TOML:")
            print(f"{indent}[devices.camera]")
            print(f"{indent}led_brightness = {state['led']:.2f}")
            print(f"{indent}camera_exposure_us = {state['exposure_us']}")
            print(f"{indent}camera_gain_db = {state['gain_db']:.1f}")
            print(
                f"{indent}roi = [{', '.join(str(value) for value in current_roi())}]")
            flip_value = flip_var.get()
            print(f'{indent}flip = "{"" if flip_value == "none" else flip_value}"')
            print(f"{indent}scale_mm_per_px = {scale_var.get()}")
            print(f"\n{indent}[film.detection]")
            print(f'{indent}film_side = "{film_side_var.get()}"')
            for name, slider in film_sliders.items():
                print(f"{indent}{name} = {slider.get()}")
            print(f"{indent}contact_point_roi = "
                  f"[{', '.join(str(s.get()) for s in contact_sliders)}]")
            print(f"{indent}edge_detection_roi = "
                  f"[{', '.join(str(s.get()) for s in edge_sliders)}]")

        # Buttons in two rows, so the window is no wider than the camera
        # controls: the pictures and burst on top, the view and settings below
        button_frame = tk.Frame(film)
        button_frame.grid(row=row, column=0, columnspan=4,
                          sticky="w", padx=10, pady=(6, 10))
        measurement_row = tk.Frame(button_frame)
        measurement_row.pack(anchor="w")
        settings_row = tk.Frame(button_frame)
        settings_row.pack(anchor="w", pady=(6, 0))
        buttons["t"] = tk.Button(measurement_row, **shortcut("&Take empty channel"),
                                 command=take_empty_channel)
        buttons["t"].pack(side="left")
        buttons["o"] = tk.Button(measurement_row, **shortcut("&Open empty channel"),
                                 command=open_empty_channel)
        buttons["o"].pack(side="left", padx=(6, 0))
        buttons["m"] = tk.Button(measurement_row, **shortcut("&Measure burst"),
                                 command=measure_burst)
        buttons["m"].pack(side="left", padx=(6, 0))
        buttons["b"] = tk.Button(
            settings_row, **shortcut("&Binarised view"), command=toggle_binarised)
        buttons["b"].pack(side="left")
        buttons["p"] = tk.Button(
            settings_row, **shortcut("&Print settings"), command=print_settings)
        buttons["p"].pack(side="left", padx=(6, 0))

        def reset_film() -> None:
            # Back to the detection settings and scale the program started with;
            # the measurement stays on or off
            film_side_var.set(detection["film_side"])
            state["film_side"] = detection["film_side"]
            for name, slider in film_sliders.items():
                slider.set(detection[name])
            scale_var.set(repr(float(scale_mm_per_px)))

            # The ROIs go back to the part of the image they started on, cut to
            # the current camera ROI; one that falls outside it entirely
            # becomes the whole cropped image
            crop = state["crop"]
            for sliders, key in ((contact_sliders, "contact_point_roi"),
                                 (edge_sliders, "edge_detection_roi")):
                for slider, value in zip(sliders, detection[key]):
                    slider.set(value)
                if crop is None:
                    continue  # invalid camera ROI: nothing to fit to
                if start_crop is not None and crop != start_crop:
                    follow_camera_roi(sliders, start_crop, crop)
                try:
                    resolve_roi(tuple(slider.get() for slider in sliders),
                                crop[1] - crop[0], crop[3] - crop[2])
                except ValueError:
                    for slider in sliders:
                        slider.set(0)

        def update_film_defaults() -> None:
            try:
                scale_now = float(scale_var.get())
            except ValueError:
                print(
                    f"Scale {scale_var.get()!r} is not a number; defaults not changed")
                return
            update_defaults("film measurement", [
                (Path(initialise_config.__file__), "FilmDetection", detection_defaults, {
                    "film_side": film_side_var.get(),
                    **{name: slider.get() for name, slider in film_sliders.items()},
                    "contact_point_roi": tuple(slider.get() for slider in contact_sliders),
                    "edge_detection_roi": tuple(slider.get() for slider in edge_sliders),
                }),
                (Path(camera_module.__file__), None, scale_defaults,
                 {"DEFAULT_SCALE_MM_PER_PX": scale_now}),
            ])

        buttons["e"] = tk.Button(
            settings_row, **shortcut("R&eset"), command=reset_film)
        buttons["e"].pack(side="left", padx=(12, 0))
        buttons["d"] = tk.Button(settings_row, **shortcut("Update &defaults"),
                                 command=update_film_defaults)
        buttons["d"].pack(side="left", padx=(6, 0))

        def follow_camera_roi(sliders: list[SliderEntry],
                              old_crop: tuple[int, int, int, int],
                              new_crop: tuple[int, int, int, int]) -> None:
            """Keep a detection ROI on the same pixels when the camera ROI changes.

            The contact and edge ROIs count from the cropped image, so a moving
            crop edge would move them over the scene. Their values are shifted
            back, and clipped where the new crop cuts into them. Negative
            values stay counted from the far edge, and an end of 0 (full
            extent) stays 0.
            """
            values = [slider.get() for slider in sliders]
            try:
                old = resolve_roi(values, old_crop[1] - old_crop[0],
                                  old_crop[3] - old_crop[2])
            except ValueError:
                return  # not valid in the old crop either: left to the user
            new_values = list(values)
            for axis in (0, 2):  # y, then x
                new_origin, new_end = new_crop[axis], new_crop[axis + 1]
                new_size = new_end - new_origin
                # In full-frame pixels, clipped to the new crop, then relative to it
                start = max(old[axis] + old_crop[axis],
                            new_origin) - new_origin
                end = min(old[axis + 1] + old_crop[axis], new_end) - new_origin
                if start >= end:
                    return  # the new crop does not contain it: left to the user
                new_values[axis] = start - \
                    new_size if values[axis] < 0 and start > 0 else start
                if values[axis + 1] != 0:
                    new_values[axis + 1] = end - \
                        new_size if values[axis + 1] < 0 else end
            for slider, value in zip(sliders, new_values):
                slider.set(value)

        def place_live_view() -> None:
            """Put the live view at the top left of the screen; the control
            windows open to its right."""
            root.update_idletasks()
            move_window(root, 0, 0)

        def show_film_window() -> None:
            """Show the film measurement window to the right of the live view,
            below the camera controls when they are open, in front."""
            film.deiconify()
            root.update_idletasks()
            # Window borders on Windows are a few pixels wider than the content
            x = min(root.winfo_x() + root.winfo_width() + 16,
                    root.winfo_screenwidth() - film.winfo_reqwidth())
            # Below the camera controls: winfo_y is the top of the window
            # frame but winfo_rooty the top of its content (below the title
            # bar), so the frame ends at the content bottom plus the border,
            # which is as wide as the left one
            controls_window = controls.window
            border = controls_window.winfo_rootx() - controls_window.winfo_x()
            y = (controls_window.winfo_rooty() + controls_window.winfo_height()
                 + border + 8 if controls.visible() else root.winfo_y())
            move_window(film, x, y)
            film.lift()

        def hide_film_window() -> None:
            # Closing the film window switches the measurement off
            film.withdraw()
            if state["measuring"]:
                toggle_measurement()

        def toggle_controls() -> None:
            # The Controls button (c) opens the camera controls; closing them
            # also closes the film window and switches the measurement off.
            # window.toggle_controls also switches the button label
            window.toggle_controls()
            if not controls.visible():
                hide_film_window()

        # The button and the window's close button (X) do the same
        buttons["c"].configure(command=toggle_controls)
        controls.window.protocol("WM_DELETE_WINDOW", toggle_controls)

        def set_film_controls(level: str) -> None:
            """Grey out (parts of) the film measurement window.

            level "off" (measurement off): everything is greyed out;
            "picture" (on, without a usable empty-channel image): only the
            take and open buttons are usable; "on": everything. The print
            button and the result line always stay usable; greyed-out buttons
            ignore their keys too.
            """
            always = {buttons["p"], film_result_label, burst_result_label}
            picture = {buttons["t"], buttons["o"]}
            widgets = list(film.winfo_children())
            while widgets:
                widget = widgets.pop()
                widgets.extend(widget.winfo_children())
                if widget in always or "state" not in widget.keys():
                    continue
                usable = level == "on" or (level == "picture" and widget in picture)
                widget.configure(state="normal" if usable else "disabled")
            state["film_controls"] = level
            # The scale also needs its Edit tick
            show_scale_edit()

        # ----------------------------------------------------------------------
        # 6. Live loop: apply the controls, grab a frame and show it
        # ----------------------------------------------------------------------
        def update() -> None:
            # Send camera settings only when they changed (each is a command)
            if exposure_slider.get() != state["exposure_us"]:
                state["exposure_us"] = exposure_slider.get()
                camera.set_exposure(state["exposure_us"])
            if gain_slider.get() != state["gain_db"]:
                state["gain_db"] = gain_slider.get()
                camera.set_gain(state["gain_db"])
            if led_slider.get() != state["led"]:
                state["led"] = led_slider.get()
                tcm.set_light(state["led"])
            flip_value = flip_var.get()
            camera.flip = None if flip_value == "none" else flip_value
            roi_now = current_roi()

            # Grab a frame and crop it; an invalid ROI shows the full frame
            raw = camera.capture_frame()
            full = to_uint8(raw)
            message = None
            try:
                crop_now = resolve_roi(roi_now, height, width)
                # The snapshot button saves this cropped frame, at full bit depth
                cropped_raw = crop_to_roi(raw, roi_now)
                cropped = to_uint8(cropped_raw)
            except ValueError as exc:
                crop_now = None
                cropped_raw, cropped = raw, full
                message = str(exc)
            state["cropped"] = cropped

            # The contact and edge ROIs move and shrink with the camera ROI
            if crop_now is not None and crop_now != state["crop"]:
                if state["crop"] is not None:
                    follow_camera_roi(contact_sliders, state["crop"], crop_now)
                    follow_camera_roi(edge_sliders, state["crop"], crop_now)
                state["crop"] = crop_now

            # Detection settings from the film measurement window
            detection_now = current_detection()
            try:
                scale_now = float(scale_var.get())
            except ValueError:
                scale_now = None  # reported by the measurement below

            # Image statistics of the cropped frame
            mean_grey = float(np.mean(cropped))
            saturated = np.count_nonzero(cropped == 255) / cropped.size
            black = np.count_nonzero(cropped == 0) / cropped.size
            focus = float(cv2.Laplacian(cropped, cv2.CV_64F).var())

            # The empty-channel image belongs to one ROI and flip; with others
            # it is not used (and is used again when they are set back).
            # Remeasure it when a plate setting changes
            picture_fits = (state["empty_path"] is not None
                            and state["plate_view"] == (roi_now, flip_value))
            if state["measuring"] and state["empty_path"] is not None:
                if not picture_fits:
                    if state["plate_settings"] != ():
                        film_result.set("ROI or flip differ from the empty-channel picture:\n"
                                        "set them back, or take or open a new one")
                    state["plate_measurement"] = None
                    state["plate_settings"] = ()  # not None: the message is shown once
                else:
                    plate_settings = tuple(detection_now[key] for key in (
                        "film_side", "canny_thr1", "canny_thr2",
                        "edge_detection_roi"))
                    if plate_settings != state["plate_settings"]:
                        try:
                            state["plate_measurement"] = measure_plate_height(
                                state["empty_path"], detection_now)
                        except ValueError as exc:
                            state["plate_measurement"] = None
                            film_result.set(f"No plate found: {exc}")
                        state["plate_settings"] = plate_settings

            # The take and open buttons work while the measurement is on, the
            # other film settings only with an empty-channel picture that fits
            level = ("off" if not state["measuring"]
                     else "on" if picture_fits else "picture")
            if level != state["film_controls"]:
                set_film_controls(level)

            # Build the picture to show; origin is where the cropped image
            # starts in it, for drawing the contact ROI
            origin = (0, 0)
            rois_drawn = False
            if state["plate_measurement"] is not None:
                details: dict[str, float | str] = {}
                try:
                    measurement, display = measure_film_frame(
                        cropped, state["plate_measurement"], scale_now, detection_now,
                        show_binarised=state["show_binarised"], details=details)
                    rois_drawn = state["show_binarised"]
                    height_mm, height_error_mm, angle_deg, _ = measurement
                    film_result.set(
                        f"Film height:   {'-' if height_mm is None else f'{height_mm:.3f} ± {height_error_mm:.3f} mm'}\n"
                        f"Contact angle: {'-' if angle_deg is None else f'{angle_deg:.1f} deg'}"
                        f" ({details.get('contact_method', '-')})"
                        + "".join(f"\n{key}: {details[key]}" for key in
                                  ("film_height_failure", "contact_angle_failure")
                                  if key in details))
                except ValueError as exc:
                    display = cv2.cvtColor(cropped, cv2.COLOR_GRAY2BGR)
                    film_result.set(f"Measurement unavailable: {exc}")
            elif state["show_cropped"]:
                display = cv2.cvtColor(cropped, cv2.COLOR_GRAY2BGR)
            else:
                display = cv2.cvtColor(full, cv2.COLOR_GRAY2BGR)
                if message is None:
                    # Draw the ROI in plain pixel positions
                    y0, y1, x0, x1 = crop_now
                    cv2.rectangle(display, (x0, y0),
                                  (x1 - 1, y1 - 1), (0, 255, 255), 2)
                    origin = (y0, x0)

            # Draw the contact and edge ROIs as on the saved processed images;
            # the binarised measurement image has them already. Only while
            # the film measurement is on
            if message is None and state["measuring"]:
                rois = {}
                for name, key in (("Contact", "contact_point_roi"),
                                  ("Edge", "edge_detection_roi")):
                    try:
                        rois[name] = resolve_roi(
                            detection_now[key], *cropped.shape[:2])
                    except ValueError as exc:
                        message = f"{name} {exc}"
                        rois[name] = None
                if not rois_drawn:
                    display = draw_film_rois(display, rois["Contact"], rois["Edge"],
                                             cropped.shape, origin)

            # Status line with a smoothed frame rate
            now = time.perf_counter()
            interval = now - state["previous_time"]
            state["previous_time"] = now
            state["frame_interval_s"] = (
                interval if state["frame_interval_s"] is None
                else 0.9 * state["frame_interval_s"] + 0.1 * interval)
            status = (
                f"exp {state['exposure_us']} us  gain {state['gain_db']:.1f} dB  "
                f"LED {state['led']:.2f}  zoom {window.zoom:.0%}  "
                f"{1 / state['frame_interval_s']:.0f} fps\n"
                f"mean {mean_grey:.0f}  sat {saturated:.2%}  black {black:.2%}  "
                f"focus {focus:.0f}  image {cropped.shape[1]}x{cropped.shape[0]} px")
            if message is not None:
                status += f"\n{message}"
            window.show(display, cropped_raw, status)

            # Once the live view has its size, put it in place
            if not state["windows_placed"]:
                state["windows_placed"] = True
                root.after(200, place_live_view)

            # Next frame once Tk has redrawn and handled clicks and keys;
            # scheduling it directly would starve those
            root.after_idle(lambda: root.after(1, update))

        # ----------------------------------------------------------------------
        # 7. Keys in all windows, closing, and start
        # ----------------------------------------------------------------------
        def quit_app() -> None:
            # Print first: the controls cannot be read once the windows are gone
            print_settings()
            window.close()

        # The keys work in all three windows (the live view and camera controls
        # have them already). Closing the live view ends the program; closing
        # the camera controls or the film window does the same as their
        # show and hide buttons (for the camera controls, see toggle_controls)
        window.bind_keys(film)
        film.protocol("WM_DELETE_WINDOW", hide_film_window)

        # Show errors from the live loop and stop, instead of freezing
        def report_error(*args) -> None:
            traceback.print_exception(*args)
            window.close()
        root.report_callback_exception = report_error

        print(__doc__)
        root.after(1, update)
        root.mainloop()

    # --------------------------------------------------------------------------
    # 8. Switch off the light and release the devices
    # --------------------------------------------------------------------------
    finally:
        try:
            tcm.set_light(0)
        finally:
            try:
                camera.close()
            finally:
                tcm.close()
