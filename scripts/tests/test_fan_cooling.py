"""Check whether the default fan speed keeps the electronics box cool.

The script logs the SHT4x temperature inside the electronics box (`T?`) while it
steps through a list of phases. Each phase sets a fan speed and switches the
"heater" loads on or off:

- solenoid valve held open (coil current through the MOSFET and power supply)
- proportional valve at maximum current (20 mA)
- light at full brightness
- nebulisers switched on (enable pin only; the nebuliser pressure is left alone)

A phase ends after its maximum duration, or earlier when the temperature has
levelled off (slope below STEADY_SLOPE_C_PER_MIN over the last STEADY_WINDOW_S).
If the temperature exceeds MAX_TEMP_C, the loads are switched off and the fan is
set to maximum. When the script ends (also on Ctrl+C or an error), the loads are
switched off and the fan returns to its default speed.

Output: a CSV log and a PDF plot in a folder of your choice.

Make sure the air supply is closed and the tank is vented: the solenoid valve
is held open during the loaded phases.
"""

# This script assumes an editable install. Install once from repo root: `pip install -e .`

import csv
import time
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np

from tcm_control.devices import CoughMachine
from tcm_utils.file_dialogs import pick_folder
from tcm_utils.io_utils import create_timestamped_filename, prompt_yes_no
from tcm_utils.plot_style import set_grid, use_tcm_poster_style
from tcm_utils.time_utils import timestamp_str

# ------------------------------------------------------------
# Settings
# ------------------------------------------------------------
DEFAULT_FAN = CoughMachine.FAN_SPEED_DEFAULT  # The fan speed under test

# Phases: (name, fan speed [0-1], loads on?, maximum duration [s])
PHASES = [
    ("idle, default fan", DEFAULT_FAN, False, 10 * 60),
    ("loaded, default fan", DEFAULT_FAN, True, 60 * 60),
    ("loaded, fan off", 0.0, True, 20 * 60),
    ("loaded, fan max", 1.0, True, 20 * 60),
]

SAMPLE_INTERVAL_S = 5.0          # Time between temperature readings
STEADY_WINDOW_S = 5 * 60         # Window used to judge whether temperature is steady
STEADY_SLOPE_C_PER_MIN = 0.05    # Below this slope, a phase counts as steady
MAX_TEMP_C = 50.0                # Safety limit: loads off, fan max above this

VALVE_LOAD_MA = 20.0             # Proportional valve current when loaded
VALVE_IDLE_MA = 12.0             # Proportional valve current when idle (closed)
LIGHT_LOAD_LEVEL = 1.0           # Light brightness when loaded


def set_loads(tcm: CoughMachine, on: bool) -> None:
    """Switch all heat-producing loads on or off together."""
    if on:
        tcm.open_solenoid()
        tcm.set_valve_current(VALVE_LOAD_MA)
        tcm.set_light(LIGHT_LOAD_LEVEL)
        tcm.set_nebuliser(True)
    else:
        tcm.close_solenoid()
        tcm.set_valve_current(VALVE_IDLE_MA)
        tcm.set_light(0.0)
        tcm.set_nebuliser(False)


# ------------------------------------------------------------
# 1. Choose the output folder and confirm the setup is safe
# ------------------------------------------------------------
output_dir = pick_folder(
    key="fan_cooling_test_dir",
    title="Select folder for the fan cooling test output",
    start=Path(__file__).resolve().parent,
)
if output_dir is None:
    raise SystemExit("No output folder selected; nothing was run.")
output_dir = Path(output_dir)

if not prompt_yes_no(
    "The solenoid valve will be held open. Is the air supply closed and the tank vented?",
    default=False,
):
    raise SystemExit("Close the air supply and vent the tank, then run the script again.")

timestamp = timestamp_str()
csv_path = output_dir / create_timestamped_filename("fan_cooling", timestamp, "log", "csv")
pdf_path = output_dir / create_timestamped_filename("fan_cooling", timestamp, "plot", "pdf")

# ------------------------------------------------------------
# 2. Connect to the cough machine
# ------------------------------------------------------------
tcm = CoughMachine(debug=False)

# Logged data: one row per reading
times_s, temps_c, hums_pct, phase_names, fan_speeds, loads_on = [], [], [], [], [], []
phase_starts = []  # (start time [s], name) for the plot
overheated = False

# ------------------------------------------------------------
# 3. Step through the phases and log the temperature
# ------------------------------------------------------------
t0 = time.monotonic()
try:
    with open(csv_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["time_s", "phase", "fan_speed", "loads_on", "temperature_C", "humidity_pct"])

        for phase_name, fan_speed, loads, max_duration_s in PHASES:
            # Apply the phase settings
            print(f"\n=== Phase: {phase_name} (fan {fan_speed:.2f}, loads {'on' if loads else 'off'}) ===")
            tcm.set_fan_speed(fan_speed)
            set_loads(tcm, loads)
            phase_start = time.monotonic()
            phase_starts.append((phase_start - t0, phase_name))
            phase_times, phase_temps = [], []

            while True:
                # Read the sensor and log it
                t = time.monotonic() - t0
                temp, hum = tcm.read_temperature_humidity()
                if temp is not None:
                    times_s.append(t)
                    temps_c.append(temp)
                    hums_pct.append(hum)
                    phase_names.append(phase_name)
                    fan_speeds.append(fan_speed)
                    loads_on.append(loads)
                    phase_times.append(t)
                    phase_temps.append(temp)
                    writer.writerow([f"{t:.1f}", phase_name, fan_speed, int(loads), temp, hum])
                    f.flush()

                # Judge the trend over the last window (°C/min)
                elapsed = time.monotonic() - phase_start
                slope = np.nan
                in_window = np.array(phase_times) >= t - STEADY_WINDOW_S
                if elapsed >= STEADY_WINDOW_S and in_window.sum() >= 3:
                    slope = np.polyfit(np.array(phase_times)[in_window],
                                       np.array(phase_temps)[in_window], 1)[0] * 60
                print(f"\r  t = {elapsed / 60:5.1f} min   T = {temp} °C   "
                      f"slope = {slope:+.3f} °C/min   ", end="", flush=True)

                # Safety limit: stop heating and cool down at full fan
                if temp is not None and temp > MAX_TEMP_C:
                    print(f"\nTemperature above {MAX_TEMP_C} °C! Loads off, fan at max; test stopped.")
                    overheated = True
                    break

                # End the phase when steady or out of time
                if abs(slope) < STEADY_SLOPE_C_PER_MIN:
                    print(f"\n  Steady after {elapsed / 60:.1f} min at {phase_temps[-1]:.1f} °C.")
                    break
                if elapsed >= max_duration_s:
                    print(f"\n  Maximum duration reached; NOT steady (slope {slope:+.3f} °C/min).")
                    break

                time.sleep(SAMPLE_INTERVAL_S)

            if overheated:
                break

# ------------------------------------------------------------
# 4. Always bring the machine back to a safe state
# ------------------------------------------------------------
finally:
    print("\nSwitching loads off and resetting the fan.")
    set_loads(tcm, False)
    tcm.set_fan_speed(CoughMachine.FAN_SPEED_MAX if overheated else DEFAULT_FAN)
    print(f"Log saved to {csv_path}")

# ------------------------------------------------------------
# 5. Summarise each phase
# ------------------------------------------------------------
print("\n=== Summary ===")
for name, *_ in PHASES:
    temps = [T for T, p in zip(temps_c, phase_names) if p == name]
    if temps:
        print(f"{name:25s} start {temps[0]:5.1f} °C   end {temps[-1]:5.1f} °C   max {max(temps):5.1f} °C")

# ------------------------------------------------------------
# 6. Plot temperature over time with the phases marked
# ------------------------------------------------------------
use_tcm_poster_style()
fig, ax = plt.subplots()
ax.plot(np.array(times_s) / 60, temps_c)
for start_s, name in phase_starts:
    ax.axvline(start_s / 60, color="grey", linestyle="--", linewidth=0.8)
    ax.text(start_s / 60, ax.get_ylim()[1], f" {name}", rotation=90, va="top", fontsize="small")
ax.axhline(MAX_TEMP_C, color="red", linewidth=0.8)
ax.set_xlabel("Time (min)")
ax.set_ylabel("Electronics box temperature (°C)")
set_grid(ax)
fig.savefig(pdf_path)
print(f"Plot saved to {pdf_path}")
plt.show()
