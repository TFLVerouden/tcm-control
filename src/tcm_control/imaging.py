"""Camera and light control."""

from pathlib import Path
from collections.abc import Iterator
from contextlib import contextmanager
import math
import time
import tomllib

import cv2
import numpy as np

from tcm_control.devices.camera import Camera
from tcm_control.devices.cough_machine import CoughMachine
from tcm_control.devices.syringe_pump import SyringePump
from tcm_control.liquid_film import PlateMeasurement, measure_film_frame
from tcm_utils.io_utils import make_minimal_progress_bar


def take_snapshot(
    camera: Camera,
    tcm: CoughMachine,
    filename: str | None = None,
    brightness: float = 1.0,
    *,
    leave_light_on: bool = False,
) -> Path:
    """Capture a camera snapshot with lighting control.

    Enables lighting, takes a snapshot, then disables lighting unless requested
    otherwise (for example, while a live preview is active).

    Args:
        camera: Camera device to use for snapshot.
        tcm: Cough machine instance for light control.
        filename: Optional filename for the saved image.
        brightness: Brightness level (default: 1.0).
        leave_light_on: Leave lighting enabled after the snapshot.

    Returns:
        Path to the saved image file.
    """
    # Enable lighting for image capture
    tcm.set_light(brightness)

    try:
        image_path = camera.snapshot(filename=filename)
        print(f"Saved image to: {image_path}")
    finally:
        if not leave_light_on:
            tcm.set_light(0)
    return image_path


class LayerPreview:
    """Local, unsaved preview of the layer and its provisional measurements."""

    WINDOW = "Layer formation"

    def __init__(self, camera: Camera, tcm: CoughMachine,
                 plate_measurement: PlateMeasurement,
                 scale_mm_per_px: float | None, detection: dict, *,
                 brightness: float = 1.0):
        self.camera = camera
        self.tcm = tcm
        self.plate_measurement = plate_measurement
        self.scale_mm_per_px = scale_mm_per_px
        # The [film.detection] settings
        self.detection = detection
        self.brightness = brightness
        self.active = False
        self._initial_size_pending = False
        self.phase = "infusion"

    def open(self) -> None:
        cv2.namedWindow(self.WINDOW, cv2.WINDOW_NORMAL)
        self._initial_size_pending = True
        self.active = True
        self.tcm.set_light(self.brightness)
        print("Press ESC to close the live view; the process will continue")
        self.set_phase(self.phase)

    def set_phase(self, phase: str) -> None:
        self.phase = phase
        if self.active:
            cv2.setWindowTitle(self.WINDOW, f"{self.WINDOW} - {phase}")

    def update(self) -> None:
        if not self.active:
            return
        try:
            visible = cv2.getWindowProperty(
                self.WINDOW, cv2.WND_PROP_VISIBLE) >= 1
        except cv2.error as exc:
            print(f"Preview window is unavailable: {exc}")
            visible = False
        if not visible:
            self.close()
            return
        frame = self.camera.capture_frame()
        if frame.dtype == np.uint16:
            frame = (frame >> 8).astype(np.uint8)
        if frame.dtype != np.uint8 or frame.ndim not in (2, 3):
            raise ValueError(
                f"Unsupported preview frame: {frame.dtype}, shape {frame.shape}")
        if frame.ndim == 3 and frame.shape[2] == 3:
            frame = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        elif frame.ndim == 3 and frame.shape[2] == 4:
            frame = cv2.cvtColor(frame, cv2.COLOR_BGRA2GRAY)
        elif frame.ndim == 3:
            raise ValueError(f"Unsupported preview frame shape: {frame.shape}")
        try:
            _, display = measure_film_frame(
                frame, self.plate_measurement, self.scale_mm_per_px,
                self.detection, show_binarised=False)
        except ValueError as exc:
            display = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
            cv2.putText(display, f"Measurement unavailable: {exc}", (10, 25),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 1)
        cv2.imshow(self.WINDOW, display)
        if self._initial_size_pending:
            height, width = display.shape[:2]
            cv2.resizeWindow(self.WINDOW, width, height)
            self._initial_size_pending = False
        key = cv2.waitKey(1) & 0xFF
        if key == 27:
            self.close()

    def close(self) -> None:
        if self.active:
            self.active = False
            try:
                try:
                    cv2.destroyWindow(self.WINDOW)
                except cv2.error as exc:
                    print(f"Warning: Could not close preview window: {exc}")
            finally:
                self.tcm.set_light(0)


@contextmanager
def layer_preview(camera: Camera, tcm: CoughMachine,
                  plate_measurement: PlateMeasurement | None,
                  scale_mm_per_px: float | None, detection: dict, *,
                  enabled: bool = True,
                  brightness: float = 1.0) -> Iterator[LayerPreview | None]:
    if not enabled:
        yield None
        return
    if plate_measurement is None:
        raise ValueError("A plate measurement is required for live preview.")
    preview = LayerPreview(
        camera, tcm, plate_measurement, scale_mm_per_px, detection,
        brightness=brightness)
    try:
        preview.open()
        yield preview
    finally:
        preview.close()


def wait_with_preview(wait_s: float, preview: LayerPreview) -> None:
    """Refresh the preview and show progress during settling."""
    if wait_s <= 0:
        return

    total_s = math.ceil(wait_s)
    start = time.monotonic()
    with make_minimal_progress_bar(
        total=total_s, label="Waiting for layer to settle...", unit_label="s"
    ) as pbar:
        while time.monotonic() - start < wait_s:
            preview.update()
            elapsed = time.monotonic() - start
            elapsed_whole_s = int(min(total_s, elapsed))
            if elapsed_whole_s > pbar.n:
                pbar.update(elapsed_whole_s - pbar.n)
            remaining = wait_s - elapsed
            if remaining > 0:
                time.sleep(min(0.1, remaining))
        if pbar.n < total_s:
            pbar.update(total_s - pbar.n)


if __name__ == "__main__":
    # Plain live view; scripts/camera_live_view.py has sliders for exposure,
    # gain, light, ROI and flip, and a live film measurement
    camera = Camera(
        exposure_us=16000,
        flip="vertical",
        output_dir=Path(__file__).resolve().parents[2] / "temp",
        roi=(512, 0, 0, 0),
    )
    tcm = CoughMachine()
    window = "Camera live preview"

    try:
        tcm.set_light(0.1)
        cv2.namedWindow(window, cv2.WINDOW_NORMAL)
        print("Press ESC to close the live preview.")
        first_frame = True
        while True:
            frame = camera.capture_frame()
            if frame.dtype == np.uint16:
                frame = (frame >> 8).astype(np.uint8)
            if frame.ndim == 2:
                frame = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
            cv2.imshow(window, frame)
            if first_frame:
                height, width = frame.shape[:2]
                cv2.resizeWindow(window, width, height)
                first_frame = False
            key = cv2.waitKey(1) & 0xFF
            if key == 27 or cv2.getWindowProperty(
                    window, cv2.WND_PROP_VISIBLE) < 1:
                break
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
