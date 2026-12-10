"""Window that shows camera frames, shared by all camera views.

The image is shown at its true pixel size (zoomed in whole steps, so pixels
stay square), with a status line and a row of buttons below it: zoom out, zoom
in and save snapshot, with a checkbox for saving the annotations drawn on the
image or only the plain camera frame. Every button has a key, underlined in
its label (zoom: - and +). Used by
scripts/camera_live_view.py, the layer preview while making a film, the
channel cleaning check and the plain live view in imaging.py.

Programs that run their own loop call show() for each frame and
process_events() in between, so the window reacts to clicks and keys; run_while()
keeps the window responsive during a terminal prompt.
"""

from __future__ import annotations

import sys
import threading
import time
import tkinter as tk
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

T = TypeVar("T")


def shortcut(text: str) -> dict[str, str | int]:
    """Button options for a label with its key letter marked by &.

    "Save with &annotations" gives the text without the & and the letter
    after it underlined, to show its key.
    """
    index = text.index("&")
    return {"text": text[:index] + text[index + 1:], "underline": index}


def to_uint8(frame: np.ndarray) -> np.ndarray:
    """Convert a 16-bit frame to 8-bit for display and measurement."""
    if frame.dtype == np.uint16:
        return (frame >> 8).astype(np.uint8)
    return frame


class CameraWindow:
    """A camera image with a status line and zoom and snapshot buttons below it.

    Args:
        title: Window title.
        snapshot_dir: Folder for snapshots (made when the first one is saved).
        snapshot_name: End of the snapshot file names, after the timestamp.
        zoom: Starting zoom, one of ZOOM_LEVELS.
        on_close: Called when the window is closed or Esc or q is pressed;
            closes the window by default.
    """

    def __init__(self, title: str, snapshot_dir: Path, *,
                 snapshot_name: str = "snapshot", zoom: float = 1.0,
                 on_close: Callable[[], None] | None = None):
        self.snapshot_dir = Path(snapshot_dir)
        self.snapshot_name = snapshot_name
        self.zoom = zoom
        self.on_close = on_close or self.close
        # The last image shown (8-bit BGR, with annotations, before zoom) and
        # its plain camera frame: what the snapshot button saves
        self.display: np.ndarray | None = None
        self.frame: np.ndarray | None = None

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

    def run_while(self, task: Callable[[], T]) -> T:
        """Run a blocking task (like a terminal prompt) and keep the window
        responsive meanwhile; return the task's result."""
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
