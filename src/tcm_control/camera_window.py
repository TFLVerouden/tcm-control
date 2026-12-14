"""Window that shows camera frames, shared by all camera views.

The image is shown at its true pixel size (zoomed in whole steps, so pixels
stay square), with a status line and a row of buttons below it: zoom out, zoom
in and save snapshot, with a checkbox for saving the annotations drawn on the
image or only the plain camera frame, and a Show/Hide controls button that
shows and hides the camera controls window (exposure, gain, LED brightness, flip and ROI). Every
button has a key, underlined in its label (zoom: - and +). Used by
scripts/camera_live_view.py, the layer preview while making a film, the
channel cleaning check and the plain live view in imaging.py.

The Controls button works once add_controls() has given the window a camera;
otherwise, or with controls_enabled=False (while measuring), it is greyed out.

Programs that run their own loop call show() for each frame and
process_events() in between, so the window reacts to clicks and keys; run_while()
keeps the window responsive during a terminal prompt.
"""

from __future__ import annotations

import sys
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

import cv2
import numpy as np
import tifffile
from PIL import Image, ImageTk

from tcm_utils.time_utils import timestamp_str

ZOOM_LEVELS = [0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.0]

# Keys with another name than the character they type
KEY_ALIASES = {"plus": "+", "equal": "+",
               "KP_Add": "+", "minus": "-", "KP_Subtract": "-"}

FLIP_OPTIONS = ["none", "vertical", "horizontal", "both"]
SLIDER_LENGTH_PX = 320

T = TypeVar("T")


def shortcut(text: str) -> dict[str, str | int]:
    """Button options for a label with its key letter marked by &.

    "Save with &annotations" gives the text without the & and the letter
    after it underlined, to show its key.
    """
    index = text.index("&")
    return {"text": text[:index] + text[index + 1:], "underline": index}


def fit_width(button: tk.Button, *texts: str) -> None:
    """Give a button the size it has with the widest of texts (labels marked
    with &, see shortcut), so it keeps that size when its label switches
    between them. The button shows the first text afterwards.

    Tk only takes a size in pixels for buttons with an image, so the button
    gets an empty 1x1 px image behind its text.
    """
    # 1. The size with each label, as Tk makes it
    sizes = []
    for text in texts:
        button.configure(**shortcut(text))
        button.update_idletasks()
        sizes.append((button.winfo_reqwidth(), button.winfo_reqheight()))

    # 2. With an image, width and height are the inside in pixels; the
    #    border and padding come on top
    blank = tk.PhotoImage(width=1, height=1)
    button.image = blank  # keep a reference, or Tk drops the image
    button.configure(**shortcut(texts[0]), image=blank, compound="center",
                     width=1, height=1)
    button.update_idletasks()
    extra_width = button.winfo_reqwidth() - 1
    extra_height = button.winfo_reqheight() - 1
    button.configure(width=max(width for width, _ in sizes) - extra_width,
                     height=max(height for _, height in sizes) - extra_height)


def to_uint8(frame: np.ndarray) -> np.ndarray:
    """Convert a 16-bit frame to 8-bit for display and measurement."""
    if frame.dtype == np.uint16:
        return (frame >> 8).astype(np.uint8)
    return frame


def move_window(window: tk.Misc, x: int, y: int) -> None:
    """Move a window's top left corner to (x, y) on the screen.

    On Windows, Tk ignores the first position given to a window that is
    already shown (it stays where Windows put it); giving it again once Tk has
    handled the first works.
    """
    window.geometry(f"+{x}+{y}")
    window.update_idletasks()
    window.geometry(f"+{x}+{y}")


class SliderEntry:
    """A labelled slider with a text field, in one row of a grid.

    Dragging the slider updates the text; typing a value and pressing Enter
    (or leaving the field) moves the slider. Values outside the range are
    clamped to it.
    """

    def __init__(self, parent: tk.Misc, row: int, label: str, from_: float,
                 to: float, resolution: float, value: float, unit: str = "",
                 indent: bool = False):
        self.from_, self.to, self.resolution = from_, to, resolution
        self.var = tk.DoubleVar(value=value)
        self.text = tk.StringVar()
        # Rows under a header are indented
        tk.Label(parent, text=label, anchor="w").grid(
            row=row, column=0, sticky="w", padx=(26 if indent else 10, 6))
        self.scale = tk.Scale(
            parent, variable=self.var, from_=from_, to=to, resolution=resolution,
            orient="horizontal", length=SLIDER_LENGTH_PX, showvalue=False,
            command=lambda _: self.show())
        self.scale.grid(row=row, column=1, pady=2)
        entry = tk.Entry(parent, textvariable=self.text,
                         width=9, justify="right")
        entry.grid(row=row, column=2, padx=6)
        entry.bind("<Return>", lambda _: self.apply_text())
        entry.bind("<FocusOut>", lambda _: self.apply_text())
        tk.Label(parent, text=unit, anchor="w").grid(
            row=row, column=3, sticky="w", padx=(0, 10))
        self.show()

    def get(self) -> float | int:
        """Return the value; whole-number sliders return an int."""
        value = self.var.get()
        return int(round(value)) if self.resolution >= 1 else round(value, 6)

    def set(self, value: float) -> None:
        self.var.set(min(max(value, self.from_), self.to))
        self.show()

    def show(self) -> None:
        self.text.set(f"{self.get():g}")

    def apply_text(self) -> None:
        try:
            self.set(float(self.text.get()))
        except ValueError:
            # Not a number: put the current value back
            self.show()


def roi_sliders(parent: tk.Misc, row: int, title: str, roi: tuple[int, int, int, int],
                height: int, width: int) -> list[SliderEntry]:
    """Put a bold header and four ROI slider rows in a grid, from row on.

    Negative values count from the far edge, so the ranges go both ways.
    """
    bold = tkfont.nametofont("TkDefaultFont").copy()
    bold.configure(weight="bold")
    header = tk.Label(parent, text=title, anchor="w", font=bold)
    header.grid(row=row, column=0, columnspan=4,
                sticky="w", padx=10, pady=(8, 0))
    # Keep the font alive as long as the label
    header.font = bold
    return [
        SliderEntry(parent, row + 1, "y start", 1 - height,
                    height - 1, 1, roi[0], "px", indent=True),
        SliderEntry(parent, row + 2, "y end (0 = full)", 1 -
                    height, height, 1, roi[1], "px", indent=True),
        SliderEntry(parent, row + 3, "x start", 1 - width,
                    width - 1, 1, roi[2], "px", indent=True),
        SliderEntry(parent, row + 4, "x end (0 = full)", 1 -
                    width, width, 1, roi[3], "px", indent=True),
    ]


class CameraControls:
    """Window with the camera controls: exposure, gain, LED brightness, flip
    and ROI, to the right of a camera window.

    Hidden until show(); the Controls button of the camera window shows and
    hides it, and closing it hides it again. It starts from the camera's current settings (in
    experiments: the config), or from roi when given. apply() sends the changed
    values to the camera and the light; restore() puts the starting values
    back on the camera, so changes made in an experiment's check are temporary.
    Rows from 9 on are free for other widgets (scripts/camera_live_view.py).

    Args:
        parent: The camera window's Tk root.
        camera: The camera (devices.Camera).
        tcm: The cough machine, for the LED light.
        led_brightness: The starting LED brightness (0-1).
        roi: Starting ROI; None uses the camera's.
    """

    def __init__(self, parent: tk.Tk, camera, tcm, *, led_brightness: float,
                 roi: tuple[int, int, int, int] | None = None):
        self.parent = parent
        self.camera = camera
        self.tcm = tcm

        # 1. Starting values. Without a gain in the config the camera keeps
        #    its own, so read it from the camera
        gain_db = camera.gain_db
        if gain_db is None:
            gain_db = float(camera._cam.get_gain())
        self.start = {"exposure_us": camera.exposure_us, "gain_db": gain_db,
                      "led": led_brightness, "flip": camera.flip,
                      "roi": tuple(camera.roi if roi is None else roi)}
        # The values last sent to the devices
        self.applied = dict(self.start)

        # 2. The frame size before the ROI sets the ROI slider ranges: take one
        #    frame without the ROI
        camera_roi, camera.roi = camera.roi, (0, 0, 0, 0)
        try:
            self.height, self.width = camera.capture_frame().shape[:2]
        finally:
            camera.roi = camera_roi

        # 3. The window, hidden until show(); closing only hides it
        self.window = tk.Toplevel(parent)
        self.window.withdraw()
        self.window.title("Camera controls")
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self.window.withdraw)

        # 4. Sliders, flip (a row of radio buttons; applied before the ROI) and ROI
        self.exposure = SliderEntry(self.window, 0, "Exposure", 10,
                                    camera.MAX_EXPOSURE_US, 1,
                                    self.start["exposure_us"], "us")
        self.gain = SliderEntry(self.window, 1, "Gain", 0, camera.MAX_GAIN_DB, 0.1,
                                gain_db, "dB")
        self.led = SliderEntry(self.window, 2, "LED brightness", 0, 1, 0.01,
                               led_brightness)
        self.flip_var = tk.StringVar(value=self.start["flip"] or "none")
        tk.Label(self.window, text="Flip", anchor="w").grid(
            row=3, column=0, sticky="w", padx=(10, 6))
        flip_frame = tk.Frame(self.window)
        flip_frame.grid(row=3, column=1, columnspan=3, sticky="w")
        for option in FLIP_OPTIONS:
            tk.Radiobutton(flip_frame, text=option, value=option,
                           variable=self.flip_var).pack(side="left")
        self.roi_sliders = roi_sliders(self.window, 4, "ROI", self.start["roi"],
                                       self.height, self.width)

    def roi(self) -> tuple[int, int, int, int]:
        return tuple(slider.get() for slider in self.roi_sliders)

    def flip(self) -> str | None:
        value = self.flip_var.get()
        return None if value == "none" else value

    def visible(self) -> bool:
        return self.window.state() == "normal"

    def show(self) -> None:
        """Show the window to the right of the camera window, in front."""
        self.window.deiconify()
        self.parent.update_idletasks()
        # Window borders on Windows are a few pixels wider than the content
        x = min(self.parent.winfo_x() + self.parent.winfo_width() + 16,
                self.parent.winfo_screenwidth() - self.window.winfo_reqwidth())
        move_window(self.window, x, self.parent.winfo_y())
        self.window.lift()

    def reset(self) -> None:
        """Put the sliders back at the starting values."""
        self.exposure.set(self.start["exposure_us"])
        self.gain.set(self.start["gain_db"])
        self.led.set(self.start["led"])
        self.flip_var.set(self.start["flip"] or "none")
        for slider, value in zip(self.roi_sliders, self.start["roi"]):
            slider.set(value)

    def apply(self) -> None:
        """Send the changed exposure, gain and LED brightness to the devices,
        and set the flip and ROI of the camera (an invalid ROI is skipped)."""
        from tcm_control.devices.camera import resolve_roi
        # Only changed values: each is a command to a device
        if self.exposure.get() != self.applied["exposure_us"]:
            self.applied["exposure_us"] = self.exposure.get()
            self.camera.set_exposure(self.applied["exposure_us"])
        if self.gain.get() != self.applied["gain_db"]:
            self.applied["gain_db"] = self.gain.get()
            self.camera.set_gain(self.applied["gain_db"])
        if self.led.get() != self.applied["led"]:
            self.applied["led"] = self.led.get()
            self.tcm.set_light(self.applied["led"])
        self.camera.flip = self.flip()
        try:
            resolve_roi(self.roi(), self.height, self.width)
            self.camera.roi = self.roi()
        except ValueError:
            pass  # keep the last valid ROI while typing

    def restore(self) -> None:
        """Put the starting exposure, gain, flip and ROI back on the camera
        (the light is left to the caller)."""
        if self.applied == self.start and self.camera.flip == self.start["flip"] \
                and tuple(self.camera.roi) == self.start["roi"]:
            return
        self.camera.set_exposure(self.start["exposure_us"])
        self.camera.set_gain(self.start["gain_db"])
        self.camera.flip = self.start["flip"]
        self.camera.roi = self.start["roi"]
        self.applied = dict(self.start)
        print("The camera settings changed in the camera controls are back at "
              "their config values.")


class CameraWindow:
    """A camera image with a status line and zoom and snapshot buttons below it.

    Args:
        title: Window title.
        snapshot_dir: Folder for snapshots (made when the first one is saved).
        snapshot_name: End of the snapshot file names, after the timestamp.
        zoom: Starting zoom, one of ZOOM_LEVELS.
        on_close: Called when the window is closed or Esc or q is pressed;
            closes the window by default.
        controls_enabled: False greys out the Controls button, so the camera
            settings cannot change (while measuring). It works once
            add_controls() has given the window a camera.
    """

    def __init__(self, title: str, snapshot_dir: Path, *,
                 snapshot_name: str = "snapshot", zoom: float = 1.0,
                 on_close: Callable[[], None] | None = None,
                 controls_enabled: bool = True):
        self.snapshot_dir = Path(snapshot_dir)
        self.snapshot_name = snapshot_name
        self.zoom = zoom
        self.on_close = on_close or self.close
        # The last image shown (8-bit BGR, with annotations, before zoom) and
        # its plain camera frame: what the snapshot button saves
        self.display: np.ndarray | None = None
        self.frame: np.ndarray | None = None
        self.controls_enabled = controls_enabled
        self.controls: CameraControls | None = None

        # With display scaling on Windows (e.g. 150 %), Windows would stretch
        # the window unless the program asks for real screen pixels
        if sys.platform == "win32":
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        self.root = tk.Tk()
        self.root.title(title)
        # The window follows the image size; it cannot be resized by hand, so
        # the pixels stay square and at the chosen zoom
        self.root.resizable(False, False)
        self.open = True

        # 1. The image, the status line and the button row below it
        self.image_label = tk.Label(self.root, borderwidth=0)
        self.image_label.pack()
        self.status = tk.StringVar()
        tk.Label(self.root, textvariable=self.status, anchor="w", justify="left",
                 font=("Courier", 10)).pack(fill="x", padx=6, pady=(4, 0))
        self.bar = tk.Frame(self.root)
        self.bar.pack(fill="x", padx=6, pady=(4, 6))

        # 2. Buttons by key; others can be added with add_button()
        self.buttons: dict[str, tk.Button | tk.Checkbutton] = {}
        self.zoom_text = tk.StringVar(value=f"{self.zoom:.0%}")
        self.add_button("-", "Zoom -", lambda: self.change_zoom(-1), gap=0)
        tk.Label(self.bar, textvariable=self.zoom_text,
                 width=6).pack(side="left")
        self.add_button("+", "Zoom +", lambda: self.change_zoom(1), gap=0)
        self.add_button("s", "&Save snapshot", self.save_snapshot, gap=12)
        # Whether snapshots are the image as shown (annotations drawn on it) or
        # the plain camera frame at full bit depth
        self.save_annotations = tk.BooleanVar(value=True)
        self.buttons["a"] = tk.Checkbutton(self.bar, **shortcut("Save with &annotations"),
                                           variable=self.save_annotations)
        self.buttons["a"].pack(side="left", padx=(6, 0))
        # The camera controls window; greyed out until add_controls()
        # (the label says Hide while they are shown, see toggle_controls)
        self.add_button("c", "Show &controls", self.toggle_controls, gap=12)
        fit_width(self.buttons["c"], "Show &controls", "Hide &controls")
        self.buttons["c"].configure(state="disabled")

        # 3. Keys and closing
        self.bind_keys(self.root)
        self.root.protocol("WM_DELETE_WINDOW", lambda: self.on_close())

    def add_button(self, key: str, text: str, command: Callable[[], None], *,
                   gap: int = 6) -> tk.Button:
        """Add a button with a key to the row below the image.

        Mark the key's letter in text with & to underline it (see shortcut).
        """
        options = shortcut(text) if "&" in text else {"text": text}
        button = tk.Button(self.bar, command=command, **options)
        button.pack(side="left", padx=(gap, 0))
        self.buttons[key] = button
        return button

    def add_controls(self, camera, tcm, *, led_brightness: float,
                     roi: tuple[int, int, int, int] | None = None) -> CameraControls:
        """Make the camera controls window (hidden) for the Controls button,
        which becomes usable unless controls_enabled is False; see
        CameraControls."""
        self.controls = CameraControls(self.root, camera, tcm,
                                       led_brightness=led_brightness, roi=roi)
        self.bind_keys(self.controls.window)
        # Its close button (X) does the same as the Controls button
        self.controls.window.protocol("WM_DELETE_WINDOW", self.toggle_controls)
        if self.controls_enabled:
            self.buttons["c"].configure(state="normal")
        return self.controls

    def toggle_controls(self) -> None:
        # Shows the camera controls, or hides them when they are shown; the
        # button label says what the next click does
        if self.controls is None:
            return
        if self.controls.visible():
            self.controls.window.withdraw()
            self.buttons["c"].configure(**shortcut("Show &controls"))
        else:
            self.controls.show()
            self.buttons["c"].configure(**shortcut("Hide &controls"))

    def bind_keys(self, window: tk.Misc) -> None:
        """Make the button keys (and Esc or q to close) work in another window too."""
        window.bind("<Key>", self.on_key)

    def on_key(self, event: tk.Event) -> None:
        # Esc closes from anywhere, also from a text field
        if event.keysym == "Escape":
            self.on_close()
            return
        # Typing in a text field is not a shortcut
        if isinstance(event.widget, tk.Entry):
            return
        key = KEY_ALIASES.get(event.keysym, event.keysym)
        if key == "q":
            self.on_close()
        elif key in self.buttons:
            # A greyed-out button ignores this
            self.buttons[key].invoke()

    def change_zoom(self, step: int) -> None:
        index = ZOOM_LEVELS.index(self.zoom) + step
        self.zoom = ZOOM_LEVELS[min(max(index, 0), len(ZOOM_LEVELS) - 1)]
        self.zoom_text.set(f"{self.zoom:.0%}")

    def show(self, display: np.ndarray, frame: np.ndarray | None = None,
             status: str = "") -> None:
        """Show an image (grey or BGR, 8 or 16 bit) and the status line.

        frame is the plain camera frame behind the image, which the snapshot
        button saves when annotations are off; without it the image itself is
        the frame and is always saved as it is.
        """
        if not self.open:
            return
        self.frame = display if frame is None else frame
        image = to_uint8(display)
        if image.ndim == 2:
            image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
        self.display = None if frame is None else image
        # Zoom: whole pixels stay square (nearest neighbour when enlarging)
        if self.zoom != 1.0:
            image = cv2.resize(
                image, None, fx=self.zoom, fy=self.zoom,
                interpolation=cv2.INTER_NEAREST if self.zoom > 1 else cv2.INTER_AREA)
        photo = ImageTk.PhotoImage(Image.fromarray(
            cv2.cvtColor(image, cv2.COLOR_BGR2RGB)))
        self.image_label.configure(image=photo)
        # Keep a reference, or Tk shows an empty image
        self.image_label.image = photo
        self.status.set(status)

    def save_snapshot(self) -> None:
        """Save the last image shown as TIFF in the snapshot folder.

        With annotations on: the image as shown (8-bit colour, at 100 % zoom);
        off: the plain camera frame at full bit depth.
        """
        if self.frame is None:
            print("No frame to save yet")
            return
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        path = self.snapshot_dir / \
            f"{timestamp_str()}_{self.snapshot_name}.tif"
        if self.save_annotations.get() and self.display is not None:
            tifffile.imwrite(path, cv2.cvtColor(self.display, cv2.COLOR_BGR2RGB),
                             photometric="rgb")
        else:
            tifffile.imwrite(path, self.frame)
        print(f"Saved snapshot {path}")

    def process_events(self) -> None:
        """Handle clicks, keys and redraws; for programs with their own loop."""
        if self.open:
            self.root.update()

    def run_while(self, task: Callable[[], T],
                  update: Callable[[], None] | None = None) -> T:
        """Run a blocking task (like a terminal prompt) and keep the window
        responsive meanwhile; return the task's result. update (for example
        showing a new frame) is called in between while the window is open."""
        result: dict[str, object] = {}

        def run() -> None:
            try:
                result["value"] = task()
            except BaseException as exc:
                result["error"] = exc

        # The task runs in the background; Tk must stay in this thread
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        while thread.is_alive():
            if update is not None and self.open:
                update()
            self.process_events()
            time.sleep(0.05)
        if "error" in result:
            raise result["error"]
        return result["value"]

    def close(self) -> None:
        if self.open:
            self.open = False
            self.root.destroy()


if __name__ == "__main__":
    # Small test without a camera: a moving gradient; zoom, save a snapshot
    # (to .temp/camera_window) and close the window to stop
    from tcm_utils.file_dialogs import find_repo_root

    window = CameraWindow("Camera window test",
                          find_repo_root() / ".temp" / "camera_window")
    start = time.perf_counter()
    while window.open:
        shift = int(100 * (time.perf_counter() - start))
        image = np.tile(((np.arange(640) + shift) %
                        256).astype(np.uint8), (320, 1))
        window.show(image, status=f"test image 640x320 px, shift {shift}")
        window.process_events()
        time.sleep(0.02)
