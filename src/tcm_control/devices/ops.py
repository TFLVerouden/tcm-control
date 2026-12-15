"""Control and record a TSI 3330 optical particle sizer over TCP."""

import csv
import ipaddress
import math
import socket
import threading
import time
import tomllib
from datetime import datetime, timedelta
from pathlib import Path

from tcm_utils.file_dialogs import read_repo_config_value, write_repo_config_value
from tcm_utils.io_utils import open_with_retry, prompt_input, wait_for_enter
from tcm_utils.time_utils import timestamp_str

from tcm_control.devices.base_serial import CONNECTIONS_FILENAME

IP_ADDRESSES_SECTION = "ip_addresses"
# Where OPS IP addresses are stored: always the control repo's .config,
# wherever the script is started from
IP_CONFIG_LOCATION = {"filename": CONNECTIONS_FILENAME, "section": IP_ADDRESSES_SECTION,
                      "start": Path(__file__), "prefer_cwd": False}
DEFAULT_PORT = 3602
SAMPLE_INTERVAL_S = 1
# Upper size the OPS sizes reliably; the plots grey out the sizes above the bin
# edge closest to it. Default of [devices.ops.processing].do_not_trust_above_um
DO_NOT_TRUST_ABOVE_UM = 4.0
DEFAULT_MAX_RECORDING_S = 7200
# Expected OPS recording time per run (test run included); cough.py warns when
# max_recording_s is shorter than this times the number of runs
OPS_RECORDING_S_PER_RUN = 5 * 60
# Concentration alarm threshold in particles/cm3, used when the config sets none
DEFAULT_ALARM_THRESHOLD = 4000.0
# Particle refractive index (real and imaginary part), used when the config sets
# none: water, as set in the Spraytec software
DEFAULT_REFRACTIVE_INDEX_REAL = 1.33
DEFAULT_REFRACTIVE_INDEX_IMAGINARY = 0.0
# Particle shape correction factor, used when the config sets none: 1.0 for
# spherical droplets (the OPS accepts 0.1-3.0)
DEFAULT_SHAPE_CORRECTION_FACTOR = 1.0
# Refractive-index-corrected bin edges per OPS unit and user calibration, read
# off the touchscreens (see the comments in the file)
CORRECTED_EDGES_TABLE = Path(__file__).resolve().parent / "lookup_tables" / "ops_bin_edges.toml"
# The zero measurements are kept in this (untracked) log, so each OPS is only
# zero-measured once a day: one row per measurement, holding the OPS serial
# number, the experiment start time, the counts accumulated over all bins
# (oversize included), the ops folder of the experiment, and whether that folder
# still existed at the last check
ZERO_LOG = Path(__file__).resolve().parents[3] / ".config" / "ops_zero.csv"
ZERO_LOG_COLUMNS = ["serial_number", "datetime", "total_counts", "ops_dir", "folder_exists"]
POLL_INTERVAL_S = 0.05
SAMPLE_WAIT_TIMEOUT_S = 10.0
START_TIMEOUT_S = 30.0
NUMBER_OF_CHANNELS = 16
START_TIME = "00:00"
START_DATE = "01/01/2026"
NUMBER_OF_SETS = 1
REPEAT_INTERVAL = "0:00:01"
USE_START_TIME = 0
USE_START_DATE = 0
LOGGING_ENABLED = 1
LOG_TO_SINGLE_FILE = 1
SURVEY_MODE = 0
KEEP_PUMP_RUNNING = 1
ALARM_VISIBLE = 1
ALARM_AUDIBLE = 0
ALARM_RELAY = 0
ALARM_MEASUREMENT_DN = 1
USER_CALIBRATION_ENABLED = 1
DEAD_TIME_CORRECTION_ENABLED = 1
# Particle density in g/cm3; only used for the mass the OPS shows, not the sizes
DENSITY = 1.0
FLOW_CALIBRATION_FACTOR = 1.0
EXTERNAL_FLOW_CONTROL = 0


def validate_bin_boundaries(values: object) -> list[float]:
    if not isinstance(values, list) or len(values) != 17:
        raise ValueError(
            "OPS bin_boundaries_um must contain 17 boundaries for 16 channels.")
    try:
        boundaries = [float(value) for value in values]
    except (TypeError, ValueError) as exc:
        raise ValueError("OPS bin boundaries must be numeric.") from exc
    if (not all(math.isfinite(value) and 0.3 <= value <= 10.0 for value in boundaries)
            or any(upper < lower * 1.05 for lower, upper in zip(boundaries, boundaries[1:]))):
        raise ValueError(
            "OPS boundaries must be within 0.3-10 um and at least 5% apart.")
    return boundaries


def lookup_corrected_edges(
    serial_number: str,
    bin_boundaries_um: list[float],
    refractive_index_real: float,
    refractive_index_imaginary: float,
    shape_correction_factor: float,
    table_path: Path = CORRECTED_EDGES_TABLE,
) -> list[float] | None:
    """Return the corrected bin edges of the table in ``table_path`` that matches
    the OPS serial number, the user calibration values and the (PSL) bin edges,
    or None when no table matches."""
    tables = tomllib.loads(table_path.read_text(encoding="utf-8"))["tables"]
    for table in tables:
        # Compare the numbers to the 3 decimals the OPS works with
        if (str(table["serial_number"]) == serial_number.strip()
                and math.isclose(table["refractive_index_real"], refractive_index_real, abs_tol=5e-4)
                and math.isclose(table["refractive_index_imaginary"], refractive_index_imaginary, abs_tol=5e-4)
                and math.isclose(table["shape_correction_factor"], shape_correction_factor, abs_tol=5e-4)
                and len(table["bin_boundaries_um"]) == len(bin_boundaries_um)
                and all(math.isclose(a, b, abs_tol=5e-4)
                        for a, b in zip(table["bin_boundaries_um"], bin_boundaries_um))):
            corrected = [float(edge) for edge in table["corrected_bin_boundaries_um"]]
            if (len(corrected) != len(bin_boundaries_um)
                    or any(upper <= lower for lower, upper in zip(corrected, corrected[1:]))):
                raise ValueError(
                    f"The table for serial number {serial_number} in {table_path.name} "
                    f"needs {len(bin_boundaries_um)} increasing corrected_bin_boundaries_um.")
            return corrected
    return None


def check_zero_log(start_time: str, log_path: Path = ZERO_LOG) -> dict[str, dict[str, str]]:
    """Update the folder_exists column of the zero log, and return the last zero
    measurement (log row) per OPS serial number on the day of ``start_time``
    (YYMMDD_HHMMSS)."""
    if not log_path.exists():
        return {}
    with open_with_retry(log_path, newline="", encoding="utf-8") as file:
        rows = list(csv.DictReader(file))

    # Flag the rows whose folder is gone, but keep them in the log
    for row in rows:
        row["folder_exists"] = str(Path(row["ops_dir"]).is_dir())
    with open_with_retry(log_path, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, ZERO_LOG_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    # A measurement counts for its day, also when its folder has been removed
    today = start_time.split("_")[0]
    return {row["serial_number"]: row for row in rows
            if row["datetime"].split("_")[0] == today}


def log_zero(serial_number: str, start_time: str, total_counts: float, ops_dir: Path,
             log_path: Path = ZERO_LOG) -> None:
    """Append one zero measurement to the zero log."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not log_path.exists()
    with open_with_retry(log_path, "a", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        if is_new:
            writer.writerow(ZERO_LOG_COLUMNS)
        writer.writerow([serial_number, start_time, f"{total_counts:.0f}",
                         Path(ops_dir).resolve(), True])


def resolve_ip_address(name: str) -> str:
    """Return the IP of OPS ``name`` from .config/connections.ini [ip_addresses].

    The key is the lower-case device name (e.g. ``ops1``). A missing address is
    prompted for and stored for next time.
    """
    key = name.lower()
    stored = read_repo_config_value(key, **IP_CONFIG_LOCATION)

    # Use the stored address, or ask until a valid one is entered and save it
    while True:
        address = (stored or prompt_input(
            f"Type the IP address of {name} and press ENTER...",
            value_type="string")).strip()
        try:
            ipaddress.ip_address(address)
        except ValueError:
            print(f"Invalid IP address for {name}: {address!r}")
            stored = None
            continue
        if address != stored:
            write_repo_config_value(key, address, **IP_CONFIG_LOCATION)
        return address


class OpticalParticleSizer:
    def __init__(
        self,
        bin_boundaries_um: list[float],
        alarm_threshold: float = DEFAULT_ALARM_THRESHOLD,
        *,
        name: str = "OPS",
        max_recording_s: int = DEFAULT_MAX_RECORDING_S,
        refractive_index_real: float = DEFAULT_REFRACTIVE_INDEX_REAL,
        refractive_index_imaginary: float = DEFAULT_REFRACTIVE_INDEX_IMAGINARY,
        shape_correction_factor: float = DEFAULT_SHAPE_CORRECTION_FACTOR,
        ip: str,
        port: int = DEFAULT_PORT,
        timeout_s: float = 5.0,
        idle_gap_s: float = 0.25,
    ) -> None:
        self.name = name
        self.ip = ip
        self.port = port
        self.timeout_s = timeout_s
        self.idle_gap_s = idle_gap_s
        self.bin_boundaries_um = validate_bin_boundaries(bin_boundaries_um)
        if not math.isfinite(alarm_threshold) or not 0 <= alarm_threshold <= 10000:
            raise ValueError(
                "OPS alarm_threshold must be between 0 and 10000 particles/cm3.")
        self.alarm_threshold = alarm_threshold
        if max_recording_s <= 0:
            raise ValueError("OPS max_recording_s must be positive.")
        self.max_recording_s = int(max_recording_s)
        self.refractive_index_real = refractive_index_real
        self.refractive_index_imaginary = refractive_index_imaginary
        self.shape_correction_factor = shape_correction_factor
        self._socket: socket.socket | None = None
        self._record_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._record_error: Exception | None = None
        self._record_path: Path | None = None
        self._started_at = 0.0
        self._started_wall = datetime.now()
        # Trigger offsets (s since recording start) not yet written to the CSV
        self._pending_triggers: list[float] = []
        self._trigger_offset_s: float | None = None
        self._last_second: int | None = None
        # Name the OPS gives the data set it logs internally (e.g. "TEST_012"),
        # read once recording has started
        self.log_set_name: str | None = None

        # Keep trying to open the TCP connection until the OPS answers; the
        # user presses ENTER to retry, types a new IP address, or presses
        # Ctrl+C to abort.
        while True:
            try:
                self._socket = socket.create_connection(
                    (self.ip, port), timeout_s)
                break
            except OSError as exc:
                answer = wait_for_enter(
                    f"{name} not reachable at {self.ip}:{port} ({exc}). Check "
                    "that it is turned on and connected to the network, and "
                    "that no other programme (e.g. TSI software) is connected "
                    "to it.\nPress ENTER to retry, type a new IP address "
                    "or press Ctrl+C to cancel..."
                )
                if not answer:
                    continue

                # A new IP address was typed: check it, then store it for next time
                try:
                    ipaddress.ip_address(answer)
                except ValueError:
                    print(f"Invalid IP address for {name}: {answer!r}")
                    continue
                self.ip = answer
                write_repo_config_value(
                    name.lower(), self.ip, **IP_CONFIG_LOCATION)

        try:
            self.model = self._send("RDMN")
            if self.model.strip() != "3330":
                raise RuntimeError(f"Unexpected OPS model: {self.model!r}")
            self.serial_number = self._send("RDSN")
            self.firmware_version = self._send("RDBS")
            self.calibration_info = self._send("RSCALDATE")
            self._configure()
            self.instrument_settings = {
                "channels": self._send("RMODECHSETUP"),
                "logging": self._send("RMODELOG"),
                "alarm": self._send("RMODEALARM"),
                "user_calibration": self._send("RMODEUSERCAL"),
                "flow_calibration": self._send("RMODEFLOWCAL"),
            }

            # The OPS reports the PSL edges over the network, also with user
            # calibration on, so take the corrected edges from the lookup
            # table of this unit and these settings. Without one, the user
            # reads them off the touchscreen and adds a table
            while True:
                try:
                    self.corrected_bin_boundaries_um = lookup_corrected_edges(
                        self.serial_number, self.bin_boundaries_um,
                        self.refractive_index_real, self.refractive_index_imaginary,
                        self.shape_correction_factor)
                except (tomllib.TOMLDecodeError, KeyError, ValueError) as exc:
                    # A mistake in the table file: fix it and try again
                    wait_for_enter(f"Could not read {CORRECTED_EDGES_TABLE} ({exc!r}). "
                                   "Fix it and press ENTER to try again or press "
                                   "Ctrl+C to cancel...")
                    continue
                if self.corrected_bin_boundaries_um is not None:
                    break
                edges = ", ".join(f"{edge:.3f}" for edge in self.bin_boundaries_um)
                print(
                    f"\nNo corrected bin edges for {name} (serial number "
                    f"{self.serial_number}) with these user calibration values and "
                    f"bin edges in {CORRECTED_EDGES_TABLE}. Read the 17 corrected "
                    f"edges off the {name} touchscreen (main screen) and add this "
                    "table to that file, with the edges filled in:\n\n"
                    "[[tables]]\n"
                    f'serial_number = "{self.serial_number}"\n'
                    f"refractive_index_real = {self.refractive_index_real:g}\n"
                    f"refractive_index_imaginary = {self.refractive_index_imaginary:g}\n"
                    f"shape_correction_factor = {self.shape_correction_factor:g}\n"
                    f"bin_boundaries_um = [{edges}]\n"
                    "corrected_bin_boundaries_um = []\n")
                wait_for_enter("Press ENTER to try again or press Ctrl+C to cancel...")
        except Exception:
            self.close()
            raise
        print(f"Connected to {name} at {self.ip}:{port}")

    def _send(self, command: str) -> str:
        if self._socket is None:
            raise RuntimeError(f"{self.name} is not connected.")
        self._socket.sendall((command + "\r").encode("ascii"))
        self._socket.settimeout(self.timeout_s)
        try:
            first = self._socket.recv(4096)
            if not first:
                raise RuntimeError(f"{self.name} connection closed.")
            chunks = [first]
            self._socket.settimeout(self.idle_gap_s)
            while True:
                try:
                    chunk = self._socket.recv(4096)
                except socket.timeout:
                    break
                if not chunk:
                    raise RuntimeError(
                        f"{self.name} connection closed.")
                chunks.append(chunk)
        except socket.timeout as exc:
            raise RuntimeError(
                f"{self.name} timed out on {command!r}") from exc
        finally:
            self._socket.settimeout(self.timeout_s)
        reply = b"".join(chunks).decode("ascii").strip()
        if reply.upper().startswith(("ERROR", "FAIL")):
            raise RuntimeError(
                f"{self.name} rejected {command!r}: {reply}")
        return reply

    def _write(self, command: str) -> None:
        reply = self._send(command)
        if reply.upper() != "OK":
            raise RuntimeError(
                f"{self.name} rejected {command!r}: {reply}")

    def _configure(self) -> None:
        boundaries = ",".join(f"{value:g}" for value in self.bin_boundaries_um)
        self._write(f"WMODECHSETUP {NUMBER_OF_CHANNELS},{boundaries}")
        self._write(
            f"WMODELOG {START_TIME},{START_DATE},0:00:{SAMPLE_INTERVAL_S},"
            f"{self.max_recording_s},{NUMBER_OF_SETS},{REPEAT_INTERVAL},"
            f"{USE_START_TIME},{USE_START_DATE},{LOGGING_ENABLED},"
            f"{LOG_TO_SINGLE_FILE},{SURVEY_MODE},{KEEP_PUMP_RUNNING}"
        )
        self._write(
            f"WMODEALARM {ALARM_VISIBLE},{ALARM_AUDIBLE},{ALARM_RELAY},"
            f"{ALARM_MEASUREMENT_DN},{self.alarm_threshold:g}"
        )
        self._write(
            f"WMODEUSERCAL {USER_CALIBRATION_ENABLED},{DEAD_TIME_CORRECTION_ENABLED},"
            f"{DENSITY:g},{self.refractive_index_real:g},{self.refractive_index_imaginary:g},"
            f"{self.shape_correction_factor:g}"
        )
        self._write(
            f"WMODEFLOWCAL {FLOW_CALIBRATION_FACTOR:g},{EXTERNAL_FLOW_CONTROL}")
        self._write("MUPDATE")
        self._wait_for_status("Idle")

    def _wait_for_status(self, expected: str) -> None:
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline:
            status = self._send("MSTATUS")
            if status.casefold() == expected.casefold():
                return
            if "error" in status.casefold():
                raise RuntimeError(f"{self.name} status: {status}")
            time.sleep(0.1)
        raise TimeoutError(
            f"{self.name} did not reach {expected!r}; last status: {status!r}")

    def start_recording(self, output_dir: str | Path) -> Path:
        """Start continuous recording to ``<name>_full.csv`` in ``output_dir``."""
        if self._record_thread is not None:
            raise RuntimeError(f"{self.name} is already recording.")
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        self._record_path = output_dir / f"{self.name.lower()}_full.csv"
        self._record_error = None
        self._stop_event.clear()
        self._wait_for_status("Idle")
        self._pending_triggers = []
        self._trigger_offset_s = None
        self._last_second = None
        self._started_wall = datetime.now()
        self._started_at = time.monotonic()
        try:
            self._write("MSTART")
            self._wait_for_status("Running")

            # Remember the name of the internally logged data set, so the file
            # on the OPS can be matched to this experiment. RMLOGINFO returns
            # "Log Error, Set Name, Total Time, ..."
            self.log_set_name = self._send("RMLOGINFO").split(",")[1].strip()
        except Exception as start_error:
            try:
                self._write("MSTOP")
            except Exception as stop_error:
                raise ExceptionGroup(
                    f"{self.name} start and stop failed.",
                    [start_error, stop_error],
                ) from start_error
            raise
        self._record_thread = threading.Thread(
            target=self._record, name=f"{self.name.lower()}-recording")
        try:
            self._record_thread.start()
        except Exception:
            self._record_thread = None
            self._write("MSTOP")
            raise
        print(f"{self.name} recording started")
        return self._record_path

    def mark_trigger(self) -> None:
        """Mark the cough trigger; it is written to the first sample at or after it."""
        if self._record_thread is None:
            raise RuntimeError(f"{self.name} is not recording.")
        self.check_recording()
        offset = time.monotonic() - self._started_at
        self._trigger_offset_s = offset
        self._pending_triggers.append(offset)

    def recording_s(self) -> float:
        return time.monotonic() - self._started_at

    def since_trigger_s(self) -> float:
        if self._trigger_offset_s is None:
            raise RuntimeError("No OPS trigger has been marked.")
        return self.recording_s() - self._trigger_offset_s

    def wait_for_sample(self, elapsed_s: float, timeout_s: float = SAMPLE_WAIT_TIMEOUT_S) -> None:
        """Block until a sample with at least ``elapsed_s`` has been written."""
        deadline = time.monotonic() + timeout_s
        while self._last_second is None or self._last_second < elapsed_s:
            self.check_recording()
            if self._record_thread is None or not self._record_thread.is_alive():
                raise RuntimeError(f"{self.name} is not recording.")
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f"{self.name} sample at {elapsed_s} s did not arrive.")
            time.sleep(POLL_INTERVAL_S)

    def extract_interval(
        self,
        output_path: str | Path,
        start_s: float,
        end_s: float,
        *,
        trigger_s: float | None = None,
    ) -> Path:
        """Copy samples with ``start_s <= elapsed_s <= end_s`` from the full recording.

        With ``trigger_s``, a ``time_since_trigger_s`` column is added after ``time``.
        """
        assert self._record_path is not None
        self.wait_for_sample(math.floor(end_s))
        output_path = Path(output_path)
        with self._record_path.open(newline="") as source:
            reader = csv.reader(source)
            header = next(reader)
            with output_path.open("w", newline="") as target:
                writer = csv.writer(target)
                if trigger_s is None:
                    writer.writerow(header)
                else:
                    writer.writerow(
                        [*header[:2], "time_since_trigger_s", *header[2:]])
                for row in reader:
                    if len(row) != len(header):
                        continue
                    elapsed = float(row[0])
                    if not start_s <= elapsed <= end_s:
                        continue
                    if trigger_s is None:
                        writer.writerow(row)
                    else:
                        writer.writerow(
                            [*row[:2], f"{elapsed - trigger_s:.3f}", *row[2:]])
        return output_path

    def extract_zero(self, output_path: str | Path, start_s: float, duration_s: float) -> Path:
        """Extract the ``duration_s`` seconds of recording that follow ``start_s``."""
        return self.extract_interval(output_path, start_s, start_s + duration_s)

    def extract_around_trigger(self, output_path: str | Path, pre_s: float, post_s: float) -> Path:
        """Extract the interval around the last marked trigger."""
        if self._trigger_offset_s is None:
            raise RuntimeError("No OPS trigger has been marked.")
        trigger = self._trigger_offset_s
        # Make sure the sample carrying the trigger mark has been written too
        self.wait_for_sample(math.ceil(trigger))
        return self.extract_interval(
            output_path, trigger - pre_s, trigger + post_s, trigger_s=trigger)

    def _record(self) -> None:
        try:
            assert self._record_path is not None
            with self._record_path.open("w", newline="") as file:
                writer = csv.writer(file)
                writer.writerow(
                    ["elapsed_s", "time", "trigger_elapsed_s",
                        "sample_second_s", "valid_sample"]
                    + [f"bin_{i}_count" for i in range(1, 17)]
                    + ["above_bin_16_count", "flow_lpm", "sheath_flow_lpm",
                       "laser_current_ma", "laser_scatter_v", "flow_temperature_c",
                       "unit_temperature_c", "humidity_percent", "pressure_kpa",
                       "system_error", "measurement_alarm"]
                )
                last_second = None
                while not self._stop_event.is_set():
                    if time.monotonic() - self._started_at >= self.max_recording_s:
                        raise TimeoutError(
                            f"{self.name} recording reached the {self.max_recording_s}-second limit."
                        )
                    response = self._send("RMLOGGEDBINS").split("\r")
                    if len(response) < 2:
                        raise RuntimeError(
                            f"Invalid {self.name} bin response.")
                    fields = [part.strip() for part in response[0].split(",")]
                    bins = [part.strip()
                            for part in response[1].split(",") if part.strip()]
                    if len(fields) < 3 or len(bins) != 17:
                        raise RuntimeError(
                            f"Invalid {self.name} bin response: {response!r}")
                    second = int(fields[0])
                    if last_second is None and second > SAMPLE_INTERVAL_S:
                        raise RuntimeError(
                            f"{self.name} missed initial samples before {second} s.")
                    if last_second is not None and second < last_second:
                        raise RuntimeError(
                            f"{self.name} sample time went backwards.")
                    if last_second is not None and second > last_second + SAMPLE_INTERVAL_S:
                        raise RuntimeError(
                            f"{self.name} missed samples after {last_second} s.")
                    if second != last_second:
                        unit = [part.strip()
                                for part in self._send("RMUNITMEAS").split(",")]
                        messages = [part.strip()
                                    for part in self._send("RMMESSAGES").split(",")]
                        if len(unit) < 8 or len(messages) < 3:
                            raise RuntimeError(
                                f"Invalid {self.name} unit or message response.")
                        sample_time = timestamp_str(
                            self._started_wall + timedelta(seconds=second),
                            include_us=True,
                        )
                        due = [t for t in self._pending_triggers if t <= second]
                        for trigger_offset in due:
                            self._pending_triggers.remove(trigger_offset)
                        trigger_mark = f"{due[0]:.3f}" if due else ""
                        writer.writerow(
                            [second, sample_time, trigger_mark, fields[1], fields[2], *bins, *unit[:8], messages[1], messages[2]])
                        file.flush()
                        last_second = second
                        self._last_second = second
                    else:
                        self._stop_event.wait(POLL_INTERVAL_S)
                if last_second is None:
                    raise RuntimeError(
                        f"{self.name} recorded no samples.")
        except Exception as exc:
            self._record_error = exc
            self._stop_event.set()
        finally:
            try:
                self._write("MSTOP")
            except Exception as exc:
                if self._record_error is not None:
                    self._record_error = ExceptionGroup(
                        f"{self.name} recording and stop failed.",
                        [self._record_error, exc],
                    )
                else:
                    self._record_error = exc

    def check_recording(self) -> None:
        if self._record_error is not None:
            raise RuntimeError(
                f"{self.name} recording failed.") from self._record_error

    def stop_recording(self) -> Path:
        if self._record_thread is None or self._record_path is None:
            raise RuntimeError(f"{self.name} is not recording.")
        self._stop_event.set()
        self._record_thread.join()
        self._record_thread = None
        self.check_recording()
        print(f"{self.name} data saved to {self._record_path}")
        return self._record_path

    def metadata(self) -> dict:
        return {
            "name": self.name,
            "model": self.model,
            "serial_number": self.serial_number,
            "firmware_version": self.firmware_version,
            "calibration_info": self.calibration_info,
            "log_set_name": self.log_set_name,
            "connection": {"ip": self.ip, "port": self.port, "timeout_s": self.timeout_s,
                           "idle_gap_s": self.idle_gap_s},
            "instrument_settings": self.instrument_settings,
            "settings": {
                "bin_boundaries_um": self.bin_boundaries_um,
                "corrected_bin_boundaries_um": self.corrected_bin_boundaries_um,
                "alarm_threshold": self.alarm_threshold,
                "sample_interval_s": SAMPLE_INTERVAL_S,
                "max_recording_s": self.max_recording_s,
                "poll_interval_s": POLL_INTERVAL_S,
                "start_timeout_s": START_TIMEOUT_S,
                "number_of_channels": NUMBER_OF_CHANNELS,
                "start_time": START_TIME,
                "start_date": START_DATE,
                "number_of_sets": NUMBER_OF_SETS,
                "repeat_interval": REPEAT_INTERVAL,
                "use_start_time": bool(USE_START_TIME),
                "use_start_date": bool(USE_START_DATE),
                "logging_enabled": bool(LOGGING_ENABLED),
                "log_to_single_file": bool(LOG_TO_SINGLE_FILE),
                "survey_mode": bool(SURVEY_MODE),
                "keep_pump_running": bool(KEEP_PUMP_RUNNING),
                "alarm_visible": bool(ALARM_VISIBLE),
                "alarm_audible": bool(ALARM_AUDIBLE),
                "alarm_relay": bool(ALARM_RELAY),
                "alarm_measurement_dn": bool(ALARM_MEASUREMENT_DN),
                "external_flow_control": bool(EXTERNAL_FLOW_CONTROL),
                "user_calibration_enabled": bool(USER_CALIBRATION_ENABLED),
                "dead_time_correction_enabled": bool(DEAD_TIME_CORRECTION_ENABLED),
                "density": DENSITY,
                "refractive_index_real": self.refractive_index_real,
                "refractive_index_imaginary": self.refractive_index_imaginary,
                "shape_correction_factor": self.shape_correction_factor,
                "flow_calibration_factor": FLOW_CALIBRATION_FACTOR,
            },
        }

    def close(self) -> None:
        try:
            if self._record_thread is not None:
                self.stop_recording()
        finally:
            if self._socket is not None:
                self._socket.close()
                self._socket = None


if __name__ == "__main__":
    # Connect to one OPS with the default user calibration values and the bin
    # edges of the experiment configs, and print the PSL and the corrected bin
    # edges. Without a matching lookup table, this asks for one, so it is also
    # the quickest way to add a table for a new unit or new settings.
    OPS_NAME = "OPS1"
    TEST_BIN_BOUNDARIES_UM = [
        0.300, 0.374, 0.465, 0.579, 0.721, 0.897, 1.117, 1.391,
        1.732, 2.156, 2.685, 3.343, 4.162, 5.182, 6.451, 8.031, 10.000,
    ]

    ops = OpticalParticleSizer(TEST_BIN_BOUNDARIES_UM, name=OPS_NAME,
                               ip=resolve_ip_address(OPS_NAME))
    try:
        print(f"Serial number: {ops.serial_number}")
        print(f"User calibration: {ops.instrument_settings['user_calibration']}")
        for i, (psl, corrected) in enumerate(
                zip(ops.bin_boundaries_um, ops.corrected_bin_boundaries_um), start=1):
            print(f"  edge {i:2d}: PSL {psl:6.3f} um   corrected {corrected:6.3f} um")
    finally:
        ops.close()
