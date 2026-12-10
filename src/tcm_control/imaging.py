"""Camera and light control."""

from pathlib import Path
from collections.abc import Iterator
from contextlib import contextmanager
import math
import time
import tomllib

from tcm_control.camera_window import CameraWindow, to_uint8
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
    """Live preview of the layer and its provisional measurements.

    Shown in the shared camera window, with zoom and a snapshot button; the
    snapshots go to the snapshots subfolder of the camera folder. The preview
    itself is not saved.
    """

    TITLE = "Layer formation"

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
        self.window: CameraWindow | None = None
        self.phase = "infusion"

    def open(self) -> None:
        # Closing the window (or Esc) only stops the preview
        self.window = CameraWindow(
            f"{self.TITLE} - {self.phase}", self.camera.output_dir / "snapshots",
            snapshot_name="layer_preview", on_close=self.close)
        self.active = True
        self.tcm.set_light(self.brightness)
        print("Close the preview window or press Esc to hide it; the process will continue")

    def set_phase(self, phase: str) -> None:
        self.phase = phase
        if self.active:
            self.window.root.title(f"{self.TITLE} - {phase}")

    def update(self) -> None:
        if not self.active:
            return
        frame = self.camera.capture_frame()
        image = to_uint8(frame)
        if image.ndim != 2:
            raise ValueError(f"Unsupported preview frame shape: {frame.shape}")

        # Measure the frame; the results go in the status line
        details: dict[str, float | str] = {}
        try:
            (height_mm, height_error_mm, angle_deg, _), display = measure_film_frame(
                image, self.plate_measurement, self.scale_mm_per_px,
                self.detection, show_binarised=False, details=details)
            status = (
                f"{self.phase}  film height "
                f"{'-' if height_mm is None else f'{height_mm:.3f} ± {height_error_mm:.3f} mm'}"
                f"  contact angle {'-' if angle_deg is None else f'{angle_deg:.1f} deg'}"
                f" ({details.get('contact_method', '-')})")
        except ValueError as exc:
            display = image
            status = f"{self.phase}  measurement unavailable: {exc}"
        status += f"\nimage {image.shape[1]}x{image.shape[0]} px (provisional values)"

        # The snapshot button saves the camera frame, not the annotated one
        self.window.show(display, frame, status)
        self.window.process_events()

    def close(self) -> None:
        if self.active:
            self.active = False
            try:
                self.window.close()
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
    # Plain live view in the shared camera window, with zoom and snapshots;
    # scripts/camera_live_view.py also has controls for exposure, gain, light,
    # ROI and flip, and a live film measurement
    camera = Camera(
        exposure_us=16000,
        flip="vertical",
        output_dir=Path(__file__).resolve().parents[2] / "temp",
        roi=(512, 0, 0, 0),
    )
    tcm = CoughMachine()
    window = None

    try:
        tcm.set_light(0.1)
        window = CameraWindow("Camera live preview", camera.output_dir / "snapshots",
                              snapshot_name="live_preview")
        print("Close the window or press Esc to stop.")
        while window.open:
            frame = camera.capture_frame()
            window.show(frame, status=f"image {frame.shape[1]}x{frame.shape[0]} px")
            window.process_events()
    finally:
        try:
            if window is not None:
                window.close()
        finally:
            try:
                tcm.set_light(0)
            finally:
                try:
                    camera.close()
                finally:
                    tcm.close()
