import time
from typing import Optional

from .base_serial import PoFSerialDevice


DEFAULT_TOLERANCE_MM = 0.3
DEFAULT_TIMEOUT_S = 30.0
DEFAULT_POLL_INTERVAL_S = 0.2

# Physical travel range of the lift (lift height readings) in mm
LIFT_MIN_HEIGHT_MM = 0.0
LIFT_MAX_HEIGHT_MM = 430.0


class VerticalStage(PoFSerialDevice):
    def __init__(
        self,
        name: str = "vertical_stage",
        long_name: str = "SprayTec vertical stage controller",
        expected_id: str = "Arduino_MEGA_2560",
        baudrate: int = 9600,
        boot_drain_s: float = 2,
        **kwargs,
    ):
        super().__init__(
            name=name,
            long_name=long_name,
            expected_id=expected_id,
            baudrate=baudrate,
            boot_drain_s=boot_drain_s,
            **kwargs,
        )
        self._last_move_settings: dict[str, float | bool] | None = None

    def metadata(self) -> dict:
        """Return connection details and the settings used for the last move."""
        return {
            "name": self.name,
            "port": self.ser.port,
            "baudrate": self.serial_settings.get("baudrate"),
            "timeout_s": self.serial_settings.get("timeout"),
            "z_lift_mm": self.serial_settings.get("z_lift_mm"),
            "move_settings": self._last_move_settings,
        }

    def get_lift_height(
        self, *, echo: Optional[bool] = None, timeout: float = 2.0
    ) -> Optional[float]:
        _reply, lines = self._query_and_drain(
            "?", echo=echo, extra_timeout=timeout)
        prefix = "Platform height [mm]: "
        for line in lines:
            if line.startswith(prefix):
                try:
                    return float(line.split(": ", 1)[1].strip())
                except (IndexError, ValueError):
                    return None
        return None

    def set_lift_height(
        self,
        height_mm: float,
        *,
        wait_for_target: bool = True,
        tolerance_mm: float = DEFAULT_TOLERANCE_MM,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        echo: Optional[bool] = None,
    ) -> Optional[float]:
        """Move lift to absolute height in mm via command syntax ``m#.###``.

        Returns the final measured height when available. If ``wait_for_target`` is
        False, this performs a fire-and-forget command and returns ``None``.
        """
        # Refuse targets outside the lift's travel range
        if not LIFT_MIN_HEIGHT_MM <= height_mm <= LIFT_MAX_HEIGHT_MM:
            raise ValueError(
                f"Lift target {height_mm:.3f} mm is outside the lift range "
                f"{LIFT_MIN_HEIGHT_MM:.0f}–{LIFT_MAX_HEIGHT_MM:.0f} mm. "
                "Choose a different SprayTec height (z), or check z_lift_zero_mm in the config.")
        if tolerance_mm < 0:
            raise ValueError("tolerance_mm must be >= 0")
        if timeout_s <= 0:
            raise ValueError("timeout_s must be > 0")
        if poll_interval_s <= 0:
            raise ValueError("poll_interval_s must be > 0")

        # Save the actual parameters, including any caller overrides
        self._last_move_settings = {
            "wait_for_target": wait_for_target,
            "tolerance_mm": tolerance_mm,
            "timeout_s": timeout_s,
            "poll_interval_s": poll_interval_s,
        }
        cmd = f"m{float(height_mm):.3f}"
        self._query_and_drain(cmd, echo=echo, extra_timeout=0.4)

        if not wait_for_target:
            return None

        start = time.time()
        last_height: Optional[float] = None
        while (time.time() - start) < timeout_s:
            measured = self.get_lift_height(echo=echo, timeout=poll_interval_s)
            if measured is None:
                continue

            last_height = measured
            if abs(measured - height_mm) <= tolerance_mm:
                return measured

        raise RuntimeError(
            "Lift did not reach target height within timeout. "
            f"Target={height_mm:.3f} mm, "
            f"last_measured={last_height!r} mm"
        )

    def get_spraytec_height(self, z_lift_zero_mm: float) -> tuple[float, float]:
        """Return ``(spraytec_z_mm, z_lift_mm)`` from the current lift height.

        The SprayTec height relative to the trachea exit is:
            z = z_lift - z_lift_zero
        where z_lift is the lift height reading and z_lift_zero the lift reading at
        which the measurement volume is level with the trachea exit.
        """
        # Read the lift height and convert it to a SprayTec height
        z_lift_mm = self.get_lift_height()
        if z_lift_mm is None:
            raise RuntimeError(
                "Failed to get lift height, cannot calculate SprayTec height.")
        return z_lift_mm - z_lift_zero_mm, z_lift_mm

    def set_spraytec_height(
        self,
        spraytec_height_mm: float,
        *,
        z_lift_zero_mm: float,
        wait_for_target: bool = True,
        tolerance_mm: float = DEFAULT_TOLERANCE_MM,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        echo: Optional[bool] = None,
    ) -> tuple[Optional[float], Optional[float]]:
        """Move the lift so the SprayTec is at ``spraytec_height_mm`` (z = z_lift - z_lift_zero).

        Returns ``(spraytec_height, z_lift_mm)`` where values are measured when
        ``wait_for_target`` is True, else ``(None, None)``.
        """
        # Invert z = z_lift - z_lift_zero to get the lift target
        target_lift_height_mm = spraytec_height_mm + z_lift_zero_mm

        print(f"{self.long_name} setting lift to {target_lift_height_mm:.3f} mm to achieve SprayTec height of {spraytec_height_mm:.3f} mm")
        final_lift_height_mm = self.set_lift_height(
            target_lift_height_mm,
            wait_for_target=wait_for_target,
            tolerance_mm=tolerance_mm,
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
            echo=echo,
        )

        if final_lift_height_mm is None:
            return None, None

        # Convert the reached lift height back to a SprayTec height
        final_spraytec_height_mm = final_lift_height_mm - z_lift_zero_mm
        return final_spraytec_height_mm, final_lift_height_mm

    def read_status(
        self, *, echo: Optional[bool] = None, timeout: float = 2.0
    ) -> list[str]:
        _reply, lines = self._query_and_drain(
            "?", echo=echo, extra_timeout=timeout)
        return lines
