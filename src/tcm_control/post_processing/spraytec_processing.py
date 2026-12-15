"""Process the time-resolved Spraytec measurements of a complete experiment.

After an experiment, each run folder contains one Spraytec export in
``run<N>/spraytec/spraytec_<timestamp>.csv``: one row per measurement sample (1 ms)
with the settings, backgrounds, scattering data and size distribution. The
experiment's ``spraytec`` folder also contains ``<experiment>_averages.csv``: per
run, the scattering averaged between the trigger marks by the Spraytec software,
with the size distribution fitted to it (the "scatter-averaged" results). This
module

1. adds the Spraytec settings and scatter-averaged values to ``metadata.json``,
2. saves the backgrounds per detector of each run to a CSV file,
3. finds the pre-cough values and the arrival time of the cough in each run,
4. plots each run in time and averaged over the samples that see the spray,
   compared with the scatter-averaged results, and
5. plots the most important values of all runs together.

Size-distribution plots go directly in the run folder; plots about the measurement
itself (backgrounds, scattering, fit) go in the run's ``spraytec`` subfolder. All
y-ranges and colour ranges are shared between the runs of one experiment, so that
the plots of different runs can be compared directly.

Run this file directly to select an experiment folder and process it.
"""

import io
import json
import math
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path

import cmcrameri.cm as cmc
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from matplotlib.colors import LogNorm, Normalize, to_hex, to_rgba
from matplotlib.dates import AutoDateLocator, DateFormatter
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
from matplotlib.ticker import FixedLocator, MaxNLocator, MultipleLocator
from natsort import natsorted

from tcm_control.logger import write_run_metadata
from tcm_control.post_processing.metadata_summary_plots import RUN_STYLE
from tcm_utils.file_dialogs import pick_file, pick_folder
from tcm_utils.io_utils import make_minimal_progress_bar, open_with_retry
from tcm_utils.plot_style import (
    annotate_cut_off_bins,
    append_unit_to_last_ticklabel,
    max_without_peaks,
    plot_binned_area,
    raise_axis_frame,
    set_grid,
    set_title_with_subtitle,
    use_tcm_poster_style,
)

# ------------------------------------------------------------------------------
# Settings
# ------------------------------------------------------------------------------

# Default processing settings. An experiment can set its own in
# [devices.spraytec.processing] of the config: these are read from the configuration
# in metadata.json, and scripts/reprocess_experiment.py can change them afterwards
DEFAULT_SPRAYTEC_PROCESSING = {
    # Samples with an obscuration (100% minus the transmission) above this value see
    # the spray. The value is reported in the plot titles
    "obscuration_threshold_percent": 0.5,
    # The same with a volume concentration (Cv) above this value. Can also select
    # samples when the obscuration stays below its threshold
    "cv_threshold_ppm": 0.5,
    # Samples with a fit residual below this value: the size distribution describes
    # their measured scattering well
    "residual_threshold_percent": 5.0,
    # Only samples in this time range, in seconds relative to the trigger mark, are
    # averaged (None: no limit)
    "time_range_start_s": None,
    "time_range_end_s": None,
    # The samples in this first part of each measurement are taken before the cough
    # reaches the measurement volume. They give the pre-cough values and the noise of
    # the summed scattering
    "pre_cough_window_s": 0.08,
    # The samples in this last part of each measurement are taken after the cough has
    # passed. They give the post-cough values, to compare with the pre-cough values
    # (droplets still in the beam, or left on the windows). As long as the pre-cough
    # window, so the means and standard deviations are comparable
    "post_cough_window_s": 0.08,
    # The cough arrives at the first sample after the pre-cough window whose summed
    # scattering is more than this many standard deviations above the pre-cough mean
    "arrival_nr_std": 5.0,
}

# The log-scale average distributions show this many decades below their maximum.
# The number per bin is the volume per bin divided by d^3, which alone spans 9
# decades between 1 and 1000 µm, so with fewer decades the number distribution of
# the large droplets (where most of the volume is) falls below the axis
LOG_DISTRIBUTION_DECADES = 8

# Scattering below this value (in scattering units) is shown as white in the
# scattering-in-time plot; the Spraytec's default scattering threshold is 1
SCATTERING_COLOR_MIN = 1.0

# Ticks of the two-axis plots: steps of 1, 2, 2.5 or 5 times a power of ten, and a
# number of intervals that is equal on both axes, so that the gridlines match
NICE_STEP_MANTISSAS = (1, 2, 2.5, 5)
MIN_TICK_INTERVALS, MAX_TICK_INTERVALS = 4, 8

# Colours: everything about scattering (and backgrounds and transmission, which is
# detector 0) in red-brown, everything about the size distribution (including Cv)
# in blue, and everything about the fit in grey. The size distributions are blue
# so the Spraytec contrasts with the OPS units in the OPS comparison plots
# (ops_processing.py). The colour maps start at white, like the background of the
# plot area
SCATTERING_CMAP = cmc.bilbao_r
DISTRIBUTION_CMAP = cmc.devon_r
FIT_CMAP = cmc.grayC_r
SCATTERING_COLORS = [to_hex(SCATTERING_CMAP(f)) for f in (0.4, 0.65, 0.9)]
DISTRIBUTION_COLORS = [to_hex(DISTRIBUTION_CMAP(f)) for f in (0.45, 0.7, 0.95)]
# Shades of the own averages in the comparison plots, one per selection of samples
SELECTION_SHADES = (0.95, 0.8, 0.65, 0.5, 0.35)
FIT_COLORS = [to_hex(FIT_CMAP(f)) for f in (0.35, 0.75)]
TRANSMISSION_COLOR = SCATTERING_COLORS[1]
CV_COLOR = DISTRIBUTION_COLORS[1]

# Every size distribution is plotted as a number and as a volume distribution
# (short names in the file names). The own averages are summarised with the
# weighting that matches the distribution: by number or by volume (Cv)
DISTRIBUTION_KINDS = {"nr": "Number", "vol": "Volume"}
SUMMARY_WEIGHTING = {"nr": "Number-weighted", "vol": "Cv-weighted"}
# The same weightings within a sentence ("Cv" keeps its capital)
WEIGHTING_IN_TEXT = {"Number-weighted": "number-weighted",
                     "Cv-weighted": "Cv-weighted"}

# Pre-cough window (shaded) and arrival of the cough (vertical line) in time plots
PRE_COUGH_COLOR = "#e8e8e8"
ARRIVAL_STYLE = {"color": "#444444", "linestyle": ":", "linewidth": 2}
# Trigger (t = 0), in plots in time that start before it
TRIGGER_STYLE = {"color": "#000000", "linestyle": "--", "linewidth": 2}
# Time range of the averaged samples (shaded) in the plots in time of all runs
TIME_RANGE_COLOR = "#e8e8e8"

# Plots of all runs together: one shade per run, darker for later runs. With more
# runs than MAX_RUNS_IN_COLOUR, all runs get the darkest shade and are overlaid with
# the given transparency (lines, filled areas), without a legend entry per run
RUN_SHADES = (0.35, 1.0)
MAX_RUNS_IN_COLOUR = 5
OVERLAY_LINE_ALPHA = 0.3
OVERLAY_AREA_ALPHA = 0.1

# Inset of the obscuration and of the Cv of all runs: the time range holds this
# fraction of the values above the threshold (summed over all runs), and the y-range
# is set by the second-highest peak, so one outlier run does not flatten the others
INSET_FRACTION = 0.98
# Values below this fraction of the second-highest peak do not count for that time
# range, so a long, faint tail after a high peak does not stretch the inset
INSET_MIN_PEAK_FRACTION = 0.05
# No inset when it would cover more than this fraction of the time axis: it would
# hardly zoom in, and hide the data behind it
INSET_MAX_TIME_FRACTION = 1 / 3

# Size of most figures (inches), and of the less important background plots
FIGURE_SIZE = (8, 5)
BACKGROUND_FIGURE_SIZE = (8, 3.5)

# The average distributions have their plot area at the same place in the figure
# (left, bottom, width, height in inches, converted to fractions of the figure),
# so the number and volume versions and the different selections line up
AVERAGE_AXES_RECT = tuple(np.divide((0.88, 0.75, 6.82, 3.55), FIGURE_SIZE * 2))

# The plots in time of each run are a bit wider, and have their plot area at the
# same place in the figure, so you can flip between them. The positions are given
# as (left, bottom, width, height) in inches and converted to fractions of the
# figure. The space on the right holds a second y-axis or a colour bar; the
# distribution in time also has its average as a side panel there
TIME_FIGURE_SIZE = (9.45, 5)
TIME_AXES_RECT = tuple(np.divide((0.88, 0.5, 5.76, 3.9), TIME_FIGURE_SIZE * 2))
TIME_COLORBAR_RECT = tuple(
    np.divide((6.8, 0.5, 0.2, 3.9), TIME_FIGURE_SIZE * 2))
TIME_SIDE_AXES_RECT = tuple(
    np.divide((6.9, 0.5, 1.35, 3.9), TIME_FIGURE_SIZE * 2))
TIME_SIDE_COLORBAR_RECT = tuple(
    np.divide((8.4, 0.5, 0.2, 3.9), TIME_FIGURE_SIZE * 2))

# Peaks in the average distributions that do not set the y-range: bins above
# PEAK_CUTOFF_PERCENT, and single-bin peaks (bins more than SINGLE_BIN_PEAK_FACTOR
# times as high as both neighbours). They are cut off at the top of the frame, with
# an arrow in the bin, and their value beside the peak (or in the bin, if there is
# no room beside it)
PEAK_CUTOFF_PERCENT = 45
SINGLE_BIN_PEAK_FACTOR = 3

# Folders: the own averages of selections of samples (and their comparison with the
# Spraytec average) go in this subfolder of each spraytec folder; the log versions
# of distribution plots go in a LOG_DIRNAME subfolder next to them
OWN_AVERAGES_DIRNAME = "averaged_distributions"
LOG_DIRNAME = "log"

# How the scatter-data averages are made in the Spraytec software (stored in
# metadata.json; the steps are printed by Spraytec.save_averages)
SCATTER_AVERAGING_METHOD = (
    "Edit > Advanced Average: all records, average scatter data between trigger "
    "marks, concentration-weighted")

# Number of detectors (detector 0 measures the transmitted laser power)
NR_DETECTORS = 36

# Format of the Date-Time column, e.g. "4 Dec 2026 09:43:52.7114"
SPRAYTEC_TIME_FORMAT = "%d %b %Y %H:%M:%S.%f"

# ------------------------------------------------------------------------------
# Experiment settings in the export, grouped as they are stored in metadata.json.
# Each entry is (CSV column, metadata key, conversion)
# ------------------------------------------------------------------------------


def _text(value: str) -> str | None:
    """Keep text, but store empty fields and Spraytec's '???' as null."""
    return None if value.strip() in ("", "???", "---") else value.strip()


def _number(value: str) -> float | int | None:
    """Convert a number, keeping whole numbers as integers."""
    if _text(value) is None:
        return None
    number = float(value)
    return int(number) if number.is_integer() and "." not in value else number


def _bool(value: str) -> bool:
    return bool(int(value))


def _number_in_text(value: str) -> float | None:
    """Take the last number from text such as 'w0 = 10.00 (mm)' or '300mm'."""
    numbers = re.findall(r"[-+]?\d+(?:\.\d+)?", value)
    return float(numbers[-1]) if numbers else None


SETTINGS_COLUMNS = {
    "user_defined": [
        ("Material", "material", _text),
        ("Operator", "operator", _text),
    ],
    "experiment_settings": [
        ("Experiment delay", "experiment_delay", _number),
    ],
    "scattering_model": [
        ("Multiple Scattering", "multiple_scattering", _bool),
        ("Scattering threshold", "scattering_threshold", _number),
        ("Minimum size", "minimum_size_um", _number),
        ("Maximum size", "maximum_size_um", _number),
        ("Particle RI (real)", "particle_ri_real", _number),
        ("Particle RI (absorption)", "particle_ri_absorption", _number),
        ("Dispersant RI", "dispersant_ri", _number),
        ("Density", "density_kg_per_l", _number),
        ("Analysis version", "analysis_version", _number),
    ],
    "hardware": [
        ("Laser Wavelength", "laser_wavelength_nm", _number_in_text),
        ("Lens", "lens_mm", _number_in_text),
        ("Instrument", "instrument", _text),
        ("Path Length", "path_length_mm", _number),
        ("Gain", "gain", _text),
        ("Laser beam", "laser_beam_waist_mm", _number_in_text),
        ("System serial number", "system_serial_number", _text),
        ("Detector serial number", "detector_serial_number", _text),
    ],
    "distribution_fitting": [
        ("Curve fit", "curve_fit", _text),
        ("Mesh Factor", "mesh_factor", _number),
        ("Correlation shift", "correlation_shift", _number),
    ],
    # Not used: the spray profile (manual p. 10-16). The relative concentration
    # per relative radius (%Cv(R=...)) is added to this group separately
    "spray_profile": [
        ("Z", "z", _number),
        ("RZ (mm):", "rz_mm", _number),
        ("RY (mm):", "ry_mm", _number),
        ("Y", "y", _number),
    ],
    "alarms": [
        (column, column.lower().replace(".", "").replace(" ", "_"), _number)
        for column in (
            "Min. scatter warn", "Min. scatter error",
            "Min. transmission warn", "Min. transmission error",
            "Average background warn", "Average background error",
            "Peak background warn", "Peak background error",
            "Background transmission warn", "Background transmission error",
            "Average dark background warn", "Average dark background error",
            "Peak dark background warn", "Peak dark background error",
        )
    ],
    "user_notes": [
        ("Source Type", "source_type", _text),
        ("Source Name", "source_name", _text),
        ("Notes", "notes", _text),
        ("Company", "company", _text),
        ("Sequence", "sequence", _text),
    ],
}

# Background tables per detector (0-36 and the monitor), saved per run
BACKGROUND_PREFIXES = {
    "light_background": "Bl",   # optical background, dark background subtracted
    "dark_background": "Bd",    # electronic background (laser off)
    "detector_dc": "Dc",        # unknown; listed as "detector" by the software
}


# ------------------------------------------------------------------------------
# Small helpers, used by many plots
# ------------------------------------------------------------------------------


def _nice_steps():
    """Yield tick steps 0.001, 0.002, 0.0025, 0.005, 0.01, ... up to 10^6."""
    for exponent in range(-3, 7):
        for mantissa in NICE_STEP_MANTISSAS:
            yield mantissa * 10.0 ** exponent


def _matched_ticks(
    ranges: list[tuple[float, float, str]],
    intervals=range(MIN_TICK_INTERVALS, MAX_TICK_INTERVALS + 1),
) -> list[list[float]]:
    """Return ticks for several y-axes, with equally many intervals on each.

    Each range is (low, high, anchor). With anchor "bottom" the axis starts at the
    first tick at or below ``low``; with "top" it ends at the first tick at or above
    ``high`` (e.g. 100% transmission). Of the allowed numbers of ``intervals``,
    the one that wastes the least space over all axes is used.
    """
    best = None
    for nr_intervals in intervals:
        all_ticks, waste = [], 0.0
        for low, high, anchor in ranges:
            # Smallest nice step for which the anchored axis covers the range
            for step in _nice_steps():
                if anchor == "bottom":
                    first = math.floor(low / step + 1e-9) * step
                    if first + nr_intervals * step >= high - 1e-9:
                        break
                else:
                    last = math.ceil(high / step - 1e-9) * step
                    first = last - nr_intervals * step
                    if first <= low + 1e-9:
                        break
            all_ticks.append([round(first + i * step, 10)
                             for i in range(nr_intervals + 1)])
            waste += 1 - (high - low) / (nr_intervals * step)
        if best is None or waste < best[0] - 1e-9:
            best = (waste, all_ticks)
    return best[1]


def _apply_ticks(ax, ticks: list[float]) -> None:
    ax.set_ylim(ticks[0], ticks[-1])
    ax.yaxis.set_major_locator(FixedLocator(ticks))


def _style_time_axis(ax, t_min_s: float, t_max_s: float, nbins: int = 6) -> None:
    """Time since the Spraytec trigger on the x-axis, with the unit on the last tick.

    When the axis starts before the trigger, the trigger (t = 0) is a dashed line, as
    in the plots of the OPS counts in time.

    There is no axis label: the "s" on the last tick is enough.
    """
    ax.set_xlim(t_min_s, t_max_s)
    if t_min_s < 0 < t_max_s:
        ax.axvline(0, **TRIGGER_STYLE)
    ax.xaxis.set_major_locator(MaxNLocator(
        nbins=nbins, steps=[1, 2, 2.5, 5, 10]))
    append_unit_to_last_ticklabel(ax, axis="x", unit="s")


def _time_figure():
    """Make a figure for a plot in time of one run, with the plot area at
    TIME_AXES_RECT (save it with ``_save(..., tight=False)`` to keep it there)."""
    fig = plt.figure(figsize=TIME_FIGURE_SIZE)
    return fig, fig.add_axes(TIME_AXES_RECT)


def _two_axis_time_figure(run: dict, limits: dict, left: tuple, right: tuple, title: str):
    """Make a figure with time on the x-axis and a left and right y-axis.

    ``left`` and ``right`` are (label, colour, ticks). Returns (fig, ax_left, ax_right).
    """
    fig, ax_left = _time_figure()
    ax_right = ax_left.twinx()
    for ax, (label, color, ticks) in ((ax_left, left), (ax_right, right)):
        _apply_ticks(ax, ticks)
        ax.set_ylabel(label, color=color)
        ax.tick_params(axis="y", labelcolor=color)
    _style_time_axis(ax_left, limits["t_min_s"], limits["t_max_s"])
    _set_title(ax_left, f"{title} ({run['label']})")
    set_grid(ax_left)
    return fig, ax_left, ax_right


def _round_out_to_ticks(ax, low: float, high: float, max_intervals: int = 4) -> None:
    """Let the y-axis run from a nice tick below the data to one above it.

    Data that lies exactly on a tick gets one more tick of room, except at zero for
    data that is never negative. A tiny margin keeps markers on the outer ticks whole.
    """
    pad = 0.02 * (high - low) if high > low else 0.02 * max(abs(high), 1e-3)
    padded_low = max(0, low - pad) if low >= 0 else low - pad
    padded_high = high + pad
    # Smallest nice step that needs at most max_intervals intervals
    for step in _nice_steps():
        first = math.floor(padded_low / step + 1e-9) * step
        last = math.ceil(padded_high / step - 1e-9) * step
        if round((last - first) / step) <= max_intervals:
            break
    ticks = [round(first + i * step, 10)
             for i in range(round((last - first) / step) + 1)]
    margin = 0.03 * (last - first)
    ax.set_ylim(first - margin, last + margin)
    ax.yaxis.set_major_locator(FixedLocator(ticks))


def _set_title(ax, title: str, subtitle: str | None = None) -> None:
    """Set the title, with an optional second line in a smaller, italic font (for
    example the selection of samples)."""
    if subtitle is None:
        ax.set_title(title)
    else:
        set_title_with_subtitle(ax, title, subtitle)


def _style_clock_axis(ax, times: list[datetime]) -> None:
    """Clock time on the x-axis, with the date in the label, as in the other
    experiment summary plots. At least six minutes are shown."""
    duration = max(times) - min(times)
    margin = max(0.05 * duration, (timedelta(minutes=6) - duration) / 2)
    ax.set_xlim(min(times) - margin, max(times) + margin)
    ax.xaxis.set_major_locator(AutoDateLocator(maxticks=7))
    ax.xaxis.set_major_formatter(DateFormatter("%H:%M"))
    ax.set_xlabel(f"Time on {min(times):%Y-%m-%d}")


def _save(fig, path: Path, show: bool, tight: bool = True) -> Path:
    """Save a figure. With ``tight=False`` the axes keep their set position (the
    plots in time of a run)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Draw the axes and ticks over bars and lines that touch them
    for ax in fig.axes:
        raise_axis_frame(ax)
    if tight:
        fig.tight_layout()
    fig.savefig(path)
    if show:
        plt.show()
    else:
        plt.close(fig)
    return path


def decade_above(value: float) -> float:
    """Return the power of ten at or above ``value`` (e.g. 37 -> 100, 10 -> 10).
    The log-log distribution plots (also those in ops_processing.py) run from one
    power of ten to another."""
    return 10.0 ** math.ceil(math.log10(value))


def _weighted_average(values: np.ndarray, weights: np.ndarray | None) -> np.ndarray:
    """Average the rows of ``values``, skipping rows with a missing value or weight."""
    if weights is None:
        weights = np.ones(len(values))
    valid = np.isfinite(weights) & np.all(np.isfinite(values), axis=1)
    return (weights[valid, None] * values[valid]).sum(axis=0) / weights[valid].sum()


def _jsonable(value):
    """Convert NumPy numbers and NaN to plain JSON values."""
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (np.floating, float)):
        return None if math.isnan(value) else float(value)
    if isinstance(value, np.integer):
        return int(value)
    return value


def read_processing_settings(experiment_dir: Path, device: str, defaults: dict) -> dict:
    """Return the processing settings of a device ("spraytec" or "ops") from the
    configuration in an experiment's metadata.json, with ``defaults`` for settings
    (or a metadata.json) that the experiment does not have."""
    metadata_path = Path(experiment_dir) / "metadata.json"
    if not metadata_path.exists():
        return dict(defaults)
    with metadata_path.open(encoding="utf-8") as file:
        devices = json.load(file).get("configuration", {}).get("devices", {})
    return {**defaults, **devices.get(device, {}).get("processing", {})}


def time_range_text(processing: dict) -> str:
    """Describe the time range of the processing settings for a subtitle (empty when
    there is no limit). Also used in ops_processing.py."""
    start, end = processing["time_range_start_s"], processing["time_range_end_s"]
    if start is None and end is None:
        return ""
    if end is None:
        return f"from {start:g} s after trigger"
    if start is None:
        return f"until {end:g} s after trigger"
    return f"{start:g} to {end:g} s after trigger"


def in_time_range(time_since_trigger_s: np.ndarray, processing: dict) -> np.ndarray:
    """Return which samples are in the time range of the processing settings."""
    start, end = processing["time_range_start_s"], processing["time_range_end_s"]
    return ((time_since_trigger_s >= (-np.inf if start is None else start))
            & (time_since_trigger_s <= (np.inf if end is None else end)))


# ------------------------------------------------------------------------------
# Reading one Spraytec export
# ------------------------------------------------------------------------------


def _read_settings(row: pd.Series, dist_letter: str) -> dict:
    """Read the Spraytec settings from one row of an export, grouped as in
    SETTINGS_COLUMNS."""
    settings = {"distribution_type": "number" if dist_letter ==
                "n" else "volume"}
    for group, columns in SETTINGS_COLUMNS.items():
        settings[group] = {key: convert(row[column])
                           for column, key, convert in columns}
    settings["spray_profile"]["relative_concentration_percent"] = {
        column[4:-1]: _number(row[column])
        for column in row.index if column.startswith("%Cv(R=")}
    return settings


def read_spraytec_run(csv_path: Path) -> dict:
    """Read one per-run Spraytec export into a dictionary of settings and arrays."""
    # Read everything as text first: the export mixes text, numbers and '---'
    # (no value). The micro sign in '%N < 10µ' is stored as a broken character
    with open_with_retry(csv_path, newline="", encoding="utf-8", errors="replace") as file:
        table = pd.read_csv(file, dtype=str, keep_default_na=False)
    if table.empty:
        raise ValueError(
            f"No measurement samples in Spraytec export {csv_path}")

    def numbers(column: str) -> np.ndarray:
        return pd.to_numeric(table[column], errors="coerce").to_numpy(float)

    # Each file should hold one measurement; the files are split per run when they
    # are saved (devices/spraytec.py), so more than one value means a problem there
    for column in ("Lot Value", "Event"):
        values = table[column].unique()
        if len(values) > 1:
            print(f"WARNING: {csv_path.name} contains {len(values)} values of "
                  f"'{column}' ({', '.join(values)}), so it holds more than one "
                  "measurement. Check how the Spraytec export was split.")

    # Number- or volume-based distribution: the percentiles are Dn(..) or Dv(..)
    percentile_columns = [column for column in table.columns
                          if re.fullmatch(r"D[nv]\(\d+\)\(Value\)", column)]
    dist_letter = percentile_columns[0][1]
    below_10_column = next(column for column in table.columns
                           if column.startswith("%") and "< 10" in column
                           and column.endswith("(Value)"))

    # --------------------------------------------------------------------------
    # Settings (constant within a file, so read from the first sample)
    # --------------------------------------------------------------------------
    first = table.iloc[0]
    settings = _read_settings(first, dist_letter)

    # --------------------------------------------------------------------------
    # Backgrounds per detector, and run information
    # --------------------------------------------------------------------------
    detector_names = [str(i) for i in range(NR_DETECTORS + 1)] + ["M"]
    background = pd.DataFrame(
        [[_number(first[f"{prefix}[{name}]"]) for name in detector_names]
         for prefix in BACKGROUND_PREFIXES.values()],
        index=list(BACKGROUND_PREFIXES),
        columns=[f"detector_{i}" for i in range(NR_DETECTORS + 1)] + ["monitor"])
    background.index.name = "quantity"

    times = [datetime.strptime(value, SPRAYTEC_TIME_FORMAT)
             for value in table["Date-Time"].iloc[[0, -1]]]
    info = {
        "spraytec_csv": csv_path.name,
        "first_sample": times[0].isoformat(),
        "last_sample": times[1].isoformat(),
        "nr_samples": len(table),
        "lot": _text(first["Lot"]),
        "lot_value": _number(first["Lot Value"]),
        "event": _number(first["Event"]),
        "background_detectors": [_number(first["Background start"]),
                                 _number(first["Background end"])],
        "detector_range": [_number(first["Detector start"]),
                           _number(first["Detector end"])],
    }

    # --------------------------------------------------------------------------
    # Time-dependent values
    # --------------------------------------------------------------------------
    # The size bins are the last columns; their headers are the bin edges, and each
    # value is the fraction between that edge and the previous one (the first is '-')
    bin_columns = [column for column in table.columns
                   if re.fullmatch(r"\d+\.\d+", column)]
    bin_edges_um = np.array([float(column) for column in bin_columns])

    return {
        "csv_path": csv_path,
        "settings": settings,
        "background": background,
        "info": info,
        "dist_letter": dist_letter,
        "below_10_label": below_10_column.split("(")[0].replace("�", "µm"),
        "time_s": numbers("Time (relative)"),
        "duration_s": numbers("Duration"),
        "trigger": numbers("Trigger"),
        "transmission": numbers("Trans(Value)"),
        "cv_ppm": numbers("Cv(Value)"),
        "residual": numbers("R(Value)"),
        "scatter_start": numbers("Scatter start"),
        "scatter_end": numbers("Scatter end"),
        "percentiles": {f"D{dist_letter}({p})": numbers(f"D{dist_letter}({p})(Value)")
                        for p in (10, 50, 90)},
        "moments": {"D[4,3]": numbers("D[4][3](Value)"),
                    "D[3,2]": numbers("D[3][2](Value)")},
        "below_10um": numbers(below_10_column),
        "span": numbers("Span(Value)"),
        "scattering": np.column_stack(
            [numbers(f"Sc[{i}]") for i in range(1, NR_DETECTORS + 1)]),
        "bin_edges_um": bin_edges_um,
        "distributions": _exported_bins_to_distributions(
            np.column_stack([numbers(column) for column in bin_columns[1:]]),
            bin_edges_um),
    }


def _exported_bins_to_distributions(volume_percent: np.ndarray,
                                    bin_edges_um: np.ndarray) -> dict:
    """Return the volume ("vol"), surface area ("area") and number ("nr")
    distribution per bin (%).

    The export always holds the volume per bin (%), also when the SOP reports
    number-based percentiles (Dn): D[4,3] computed from the bins as volume
    fractions equals the exported D[4,3]. The number per bin follows from it as
    n_i ~ v_i / d_i^3 (d_i the geometric centre of bin i), which reproduces the
    exported Dn(10), Dn(50) and Dn(90), and the surface area per bin as
    a_i ~ v_i / d_i. Samples without a distribution (all bins zero) become NaN in
    all three.
    """
    centres_um = np.sqrt(bin_edges_um[:-1] * bin_edges_um[1:])
    number = volume_percent / centres_um ** 3
    area = volume_percent / centres_um
    with np.errstate(divide="ignore", invalid="ignore"):
        return {"nr": 100 * number / number.sum(axis=-1, keepdims=True),
                "area": 100 * area / area.sum(axis=-1, keepdims=True),
                "vol": 100 * volume_percent / volume_percent.sum(axis=-1, keepdims=True)}


def _same_settings(a, b) -> bool:
    """Compare settings, allowing for the rounding noise in the averages export
    (e.g. a refractive index of 1.33000028 instead of 1.33)."""
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same_settings(a[k], b[k]) for k in a)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(a, b, rel_tol=1e-5)
    return a == b


def read_spraytec_averages(csv_path: Path) -> list[dict]:
    """Read the scatter-data averages of an experiment: one dictionary per run.

    The export has the same columns as the per-run exports, with one row per
    average. The (Value) and (Average) columns of the derived parameters are those
    of the averaged scattering; (Std), (Min) and (Max) are over the samples that
    went into the average. Reads the UTF-8 copy in the experiment folder, and also
    the original .txt export (Windows encoding).
    """
    raw = csv_path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("cp1252")
    table = pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False)
    # 'Number of records in average ' ends with a space
    table.columns = table.columns.str.strip()
    if table.empty:
        raise ValueError(f"No averages in Spraytec averages export {csv_path}")

    # Number- or volume-based distribution, and the size bins (as in
    # read_spraytec_run)
    dist_letter = next(column for column in table.columns
                       if re.fullmatch(r"D[nv]\(\d+\)\(Value\)", column))[1]
    below_10_base = next(column for column in table.columns
                         if column.startswith("%") and "< 10" in column
                         and column.endswith("(Value)"))[:-len("(Value)")]
    bin_columns = [column for column in table.columns
                   if re.fullmatch(r"\d+\.\d+", column)]
    bin_edges_um = np.array([float(column) for column in bin_columns])

    # Derived parameters: metadata key and column name without the statistic
    derived_columns = {
        "transmission_percent": "Trans",
        f"D{dist_letter}(10)_um": f"D{dist_letter}(10)",
        f"D{dist_letter}(50)_um": f"D{dist_letter}(50)",
        f"D{dist_letter}(90)_um": f"D{dist_letter}(90)",
        "below_10um_percent": below_10_base,
        "D[4,3]_um": "D[4][3]",
        "D[3,2]_um": "D[3][2]",
        "cv_ppm": "Cv",
        "span": "Span",
        "residual_percent": "R",
    }

    averages = []
    for _, row in table.iterrows():
        time = datetime.strptime(row["Date-Time"], SPRAYTEC_TIME_FORMAT)
        derived = {key: {stat.lower(): _number(row[f"{column}({stat})"])
                         for stat in ("Value", "Std", "Min", "Max")}
                   for key, column in derived_columns.items()}
        averages.append({
            "time": time,
            "settings": _read_settings(row, dist_letter),
            # Stored in metadata.json (records_percent is added per run)
            "info": {
                "date_time": time.isoformat(),
                "lot": _text(row["Lot"]),
                "lot_value": _number(row["Lot Value"]),
                "event": _number(row["Event"]),
                "nr_samples": int(float(row["Number of records in average"])),
                "trigger": _number(row["Trigger"]),
                "duration_s": _number(row["Duration"]),
                "derived_parameters": derived,
            },
            "transmission": derived["transmission_percent"],
            "cv_ppm": derived["cv_ppm"],
            "residual": derived["residual_percent"],
            "scattering": np.array([float(row[f"Sc[{i}]"])
                                    for i in range(1, NR_DETECTORS + 1)]),
            "light_background": np.array([float(row[f"Bl[{i}]"])
                                          for i in range(1, NR_DETECTORS + 1)]),
            "bin_edges_um": bin_edges_um,
            "distributions": _exported_bins_to_distributions(
                np.array([float(row[column]) for column in bin_columns[1:]]),
                bin_edges_um),
        })
    return averages


def number_concentration_per_cm3(run: dict) -> np.ndarray:
    """Return the number concentration of every sample, from Cv and the volume
    distribution v_i (%): Cv * sum(v_i/100 / (pi/6 d_i^3)), with d_i the geometric
    centre of bin i.
    """
    edges_cm = run["bin_edges_um"] * 1e-4
    droplet_volume_cm3 = np.pi / 6 * (edges_cm[:-1] * edges_cm[1:]) ** 1.5
    fractions = run["distributions"]["vol"] / 100
    return run["cv_ppm"] * 1e-6 * (fractions @ (1 / droplet_volume_cm3))


def _run_shades(cmap, nr_runs: int) -> list[str]:
    """Return one shade of ``cmap`` per run, darker for later runs. With more than
    MAX_RUNS_IN_COLOUR runs, all runs get the darkest shade."""
    if nr_runs > MAX_RUNS_IN_COLOUR:
        return [to_hex(cmap(RUN_SHADES[1]))] * nr_runs
    return [to_hex(cmap(f)) for f in np.linspace(*RUN_SHADES, nr_runs)]


def _plot_average_distributions(
    curves: list[dict],
    bin_edges_um: np.ndarray,
    ylabel: str,
    title: str,
    subtitle: str,
    y_max: float,
    log_top: float,
    legend_handles: list,
    path: Path,
    log_dir: Path,
    show: bool,
    log_only: bool = False,
) -> list[Path]:
    """Plot averaged distributions on a linear and on a logarithmic y-axis.

    Each curve is a dict with "values" (per bin), "color", and optionally
    "linewidth", "linestyle", "filled" (a transparent area without outline, as
    ``plot_binned_area`` draws it) and "alpha" (of a filled area). The log version
    is saved in ``log_dir``, with "_log" added to the name; with ``log_only``, only
    the log version is made. On the linear axis, ``y_max`` should leave out the
    peaks that are cut off (see ``max_without_peaks``): bins above the top of the
    axis are cut off, with their value printed (see ``annotate_cut_off_bins``). The
    log axis needs no cut-off peaks: it runs from ``log_top``, a power of ten at or
    above the highest bin (peaks included, see the log tops in ``limits``), down
    LOG_DISTRIBUTION_DECADES decades. Both are shared by the plots that should line
    up. The plot area is at AVERAGE_AXES_RECT in every figure.
    """
    saved = []
    for log in ((True,) if log_only else (False, True)):
        fig = plt.figure(figsize=FIGURE_SIZE)
        ax = fig.add_axes(AVERAGE_AXES_RECT)
        if log:
            # Set the log scale first, so filled areas reach down to the axis.
            # From one power of ten to another, with every bin inside
            ax.set_yscale("log")
            ax.set_ylim(log_top * 10.0 ** -LOG_DISTRIBUTION_DECADES, log_top)
        else:
            ax.set_ylim(0, y_max * 1.05)

        # Hide the grid behind all filled areas at once (one white area under
        # all of them), so the transparent areas still show through each other
        filled = [curve["values"] for curve in curves if curve.get("filled")]
        if filled:
            ax.stairs(np.nanmax(filled, axis=0), bin_edges_um, fill=True,
                      facecolor=ax.get_facecolor(), edgecolor="none", zorder=2.9)

        for curve in curves:
            if curve.get("filled"):
                plot_binned_area(ax, bin_edges_um, curve["values"], color=curve["color"],
                                 alpha=curve.get("alpha", 0.25), white_underlay=False,
                                 outline=False)
            else:
                ax.stairs(curve["values"], bin_edges_um, color=curve["color"],
                          linewidth=curve.get("linewidth", 2),
                          linestyle=curve.get("linestyle", "-"), zorder=5)

        ax.set_xscale("log")
        ax.set_xlim(bin_edges_um[0], bin_edges_um[-1])
        ax.set_xlabel("Droplet diameter (µm)")
        ax.set_ylabel(ylabel)
        _set_title(ax, title, subtitle)
        set_grid(ax)
        ax.legend(handles=legend_handles)

        # Linear axis only: bins that are cut off at the top get their value in
        # the colour of the curve (on the log axis every bin is inside)
        if not log:
            for curve in curves:
                annotate_cut_off_bins(ax, curve["values"], bin_edges_um, curve["color"],
                                      obstacles=[other["values"]
                                                 for other in curves],
                                      linewidth=curve.get("linewidth", 2))
        log_path = log_dir / f"{path.stem}_log{path.suffix}"
        saved.append(_save(fig, log_path if log else path, show, tight=False))
    return saved


def _style_average_scattering_axes(ax, limits: dict, title: str, subtitle: str) -> None:
    """Detectors on the x-axis and the shared log range of the averaged scattering
    and light backgrounds on the y-axis."""
    ax.set_yscale("log")
    low, high = limits["average_scattering"]
    ax.set_ylim(min(low, limits["light_background"][0]) / 1.5,
                max(high, limits["light_background"][1]) * 1.5)
    ax.set_xlim(0.5, NR_DETECTORS + 0.5)
    ax.xaxis.set_major_locator(MultipleLocator(5))
    ax.set_xlabel("Detector")
    ax.set_ylabel("Corrected scattering")
    _set_title(ax, title, subtitle)
    set_grid(ax)
    ax.legend()


# ------------------------------------------------------------------------------
# The complete experiment
# ------------------------------------------------------------------------------


def process_spraytec_experiment(
    experiment_dir: Path,
    *,
    averages_path: Path | None = None,
    output_dir: Path | None = None,
    show: bool = False,
) -> list[Path]:
    """Process all Spraytec exports of an experiment and return the saved plots.

    The thresholds, time range and windows are the [devices.spraytec.processing]
    settings in the configuration in metadata.json, or DEFAULT_SPRAYTEC_PROCESSING
    for experiments without them.

    The scatter-data averages are read from ``averages_path``, by default the
    ``*_averages.csv`` in the experiment's ``spraytec`` folder. Without that file
    everything else is processed, and the plots of the scatter-averaged results are
    left out.

    Results are written into ``experiment_dir``, or, when ``output_dir`` is given,
    into the same folder structure in ``output_dir`` (metadata.json is then copied
    there first and only the copy is updated).
    """
    experiment_dir = Path(experiment_dir).resolve()
    output_dir = experiment_dir if output_dir is None else Path(
        output_dir).resolve()
    experiment_spraytec_dir = output_dir / "spraytec"
    experiment_spraytec_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []

    processing = read_processing_settings(
        experiment_dir, "spraytec", DEFAULT_SPRAYTEC_PROCESSING)
    obscuration_threshold = processing["obscuration_threshold_percent"]
    cv_threshold = processing["cv_threshold_ppm"]
    residual_threshold = processing["residual_threshold_percent"]
    pre_cough_window_s = processing["pre_cough_window_s"]
    post_cough_window_s = processing["post_cough_window_s"]
    arrival_nr_std = processing["arrival_nr_std"]

    # --------------------------------------------------------------------------
    # 1. Find and read the Spraytec export of each run
    # --------------------------------------------------------------------------
    csv_paths = natsorted(experiment_dir.glob("*/spraytec/*.csv"),
                          key=lambda path: str(path))
    if (experiment_dir / "spraytec_unmatched").exists():
        print("WARNING: This experiment has Spraytec measurements in "
              "'spraytec_unmatched' that were not matched to runs. Move each one "
              "to its run's spraytec folder to include it.")
    if not csv_paths:
        print(
            f"No Spraytec exports found in the run folders of {experiment_dir}.")
        return saved

    runs = []
    for csv_path in csv_paths:
        run_dir = csv_path.parent.parent
        if any(other["dir"] == run_dir for other in runs):
            raise ValueError(
                f"More than one Spraytec CSV in {csv_path.parent}. Keep one export "
                "per run folder and move the others out.")
        run = read_spraytec_run(csv_path)
        run["dir"] = run_dir
        run["name"] = run_dir.name
        # "run3" is written as "run 3" in titles and as "Run 3" at the start of labels
        run["label"] = re.sub(r"^run(\d+)$", r"run \1", run["name"])
        run["out_dir"] = output_dir / run_dir.relative_to(experiment_dir)
        run["start"] = datetime.fromisoformat(run["info"]["first_sample"])
        # The export counts the time from the start of the measurement. With a negative
        # experiment delay in the SOP, that is before the trigger, so shift the time to
        # have the trigger (the marked sample) at t = 0, as for the OPS. When the first
        # sample is marked, the measurement started at the trigger: nothing to shift
        if not (run["trigger"] == 1).any():
            raise ValueError(
                f"No trigger mark in {csv_path}. Check that the 'Trigger' column was "
                "exported and that the measurement was triggered.")
        i_trigger = int(np.argmax(run["trigger"] == 1))
        run["trigger_s"] = float(run["time_s"][i_trigger]) if i_trigger > 0 else 0.0
        run["time_s"] = np.round(run["time_s"] - run["trigger_s"], 6)
        # Start of the measurement: each sample covers the duration before its time
        run["t_start_s"] = round(float(run["time_s"][0] - run["duration_s"][0]), 6)
        runs.append(run)
    print(
        f"Processing Spraytec exports of {len(runs)} run(s) in {experiment_dir}")

    # The scatter-data averages, one per run. Each is matched to the run whose
    # samples it was taken from: its time stamp is that of the run's last sample.
    # Without an averages file (e.g. when the Spraytec software failed to export
    # it), everything else is still processed
    if averages_path is None:
        averages_paths = list(
            (experiment_dir / "spraytec").glob("*_averages.csv"))
        if len(averages_paths) > 1:
            raise ValueError(
                f"Found {len(averages_paths)} Spraytec averages files "
                f"(*_averages.csv) in {experiment_dir / 'spraytec'}. Keep the one of "
                "this experiment and move the others out.")
        averages_path = averages_paths[0] if averages_paths else None
    has_scatter = averages_path is not None
    if not has_scatter:
        print(f"WARNING: No Spraytec averages file (*_averages.csv) in "
              f"{experiment_dir / 'spraytec'}, so the Spraytec's scatter-averaged "
              "results are left out. To include them, average and export the "
              "scattering in the Spraytec software (see the control README, "
              "'Spraytec processing'), copy the export there as "
              "<experiment>_averages.csv and process the experiment again.")
        scatter_averages = []
        for run in runs:
            run["scatter_average"] = None
    else:
        averages_path = Path(averages_path)
        scatter_averages = read_spraytec_averages(averages_path)
    # The runs with a scatter-averaged result: all of them, or none
    scatter_runs = runs if has_scatter else []
    for run in scatter_runs:
        last_sample = datetime.fromisoformat(run["info"]["last_sample"])
        matches = [average for average in scatter_averages
                   if run["start"] <= average["time"] <= last_sample]
        if len(matches) != 1:
            raise ValueError(
                f"Found {len(matches)} averages for {run['name']} in "
                f"{averages_path.name} (expected 1, timed between the run's first "
                "and last sample). Check that the averages were exported from "
                "this experiment's measurements.")
        run["scatter_average"] = matches[0]
        # Share of the run's samples that went into the average: the Spraytec
        # software leaves out samples without a concentration (Cv = 0)
        info = run["scatter_average"]["info"]
        info["nr_samples_percent"] = 100 * \
            info["nr_samples"] / run["info"]["nr_samples"]
        if not _same_settings(run["scatter_average"]["settings"], run["settings"]):
            print(f"WARNING: The Spraytec settings of the average of {run['name']} "
                  "differ from those of its export.")
    unmatched = len(scatter_averages) - len(scatter_runs)
    if unmatched:
        print(f"WARNING: {unmatched} average(s) in {averages_path.name} do not "
              "belong to any run, and are not used.")

    # The SOP reports number- or volume-based percentiles (Dn or Dv); the size
    # distributions themselves are plotted both ways
    percentile_name = "Number" if runs[0]["dist_letter"] == "n" else "Volume"

    # --------------------------------------------------------------------------
    # 2. Sample selections, averages, pre-cough values and arrival time
    # --------------------------------------------------------------------------
    # Five selections (filters) of samples are averaged, each into its own plot:
    # - filter_obsc: the samples with an obscuration above the threshold (the
    #   default, used for the medians),
    # - filter_cv: the samples with a volume concentration above the threshold,
    # - filter_res: the samples with a fit residual below the threshold,
    # - filter_bg: the samples whose scattering, summed over detectors 1-36, is above
    #   the summed light background (also catches thin spray that hardly lowers the
    #   transmission),
    # - all: all samples, without any selection
    # All five are limited to the time range in the processing settings, if set.
    # The Spraytec's own average is called "scatter" in the file names
    threshold_text = f"obscuration > {obscuration_threshold:g}%"
    threshold_tag = "filter_obsc"
    cv_threshold_text = f"Cv > {cv_threshold:g} ppm"
    selection_texts = {threshold_tag: threshold_text,
                       "filter_cv": cv_threshold_text,
                       "filter_res": f"residual < {residual_threshold:g}%",
                       "filter_bg": "scattering > light background",
                       "all": "all samples"}
    # Added to the subtitles of the own averages when the time range is limited
    range_text = time_range_text(processing)
    range_note = f", {range_text}" if range_text else ""
    for run in runs:
        run["number_cm3"] = number_concentration_per_cm3(run)
        run["summed_scattering"] = np.nansum(run["scattering"], axis=1)
        run["summed_light_background"] = float(
            run["background"].loc["light_background"].iloc[1:-1].astype(float).sum())
        run["obscuration"] = 100 - run["transmission"]
        spray = run["obscuration"] > obscuration_threshold
        in_range = in_time_range(run["time_s"], processing)
        run["selections"] = {
            threshold_tag: spray & in_range,
            "filter_cv": (run["cv_ppm"] > cv_threshold) & in_range,
            "filter_res": (run["residual"] < residual_threshold) & in_range,
            "filter_bg": (run["summed_scattering"] > run["summed_light_background"])
            & in_range,
            "all": in_range,
        }
        if not spray.any():
            print(f"WARNING: No samples in {run['name']} with an {threshold_text}, "
                  "so only the other selections are averaged and no arrival time is "
                  "found.")
        elif not run["selections"][threshold_tag].any():
            print(f"WARNING: No samples in {run['name']} with an {threshold_text}"
                  f"{range_note}, so only the other selections are averaged.")
        # A selection can only be averaged with samples that have a concentration:
        # the others have no size distribution
        has_average = {tag: bool((run["cv_ppm"][selected] > 0).any())
                       for tag, selected in run["selections"].items()}

        # Average number and volume distribution of each selection, with three
        # weightings (None for a selection without samples)
        weights = {"Unweighted": None, "Cv-weighted": run["cv_ppm"],
                   "Number-weighted": run["number_cm3"]}
        run["averages"] = {
            kind: {tag: {label: _weighted_average(run["distributions"][kind][selected],
                                                  None if w is None else w[selected])
                         for label, w in weights.items()} if has_average[tag] else None
                   for tag, selected in run["selections"].items()}
            for kind in DISTRIBUTION_KINDS}
        # Average scattering of each selection, unweighted and Cv-weighted
        run["average_scattering"] = {
            tag: {label: _weighted_average(run["scattering"][selected],
                                           None if weights[label] is None
                                           else weights[label][selected])
                  for label in ("Unweighted", "Cv-weighted")} if has_average[tag] else None
            for tag, selected in run["selections"].items()}

        # Pre-cough values: mean and standard deviation of the samples before the
        # cough reaches the measurement volume
        pre_cough = run["time_s"] <= run["t_start_s"] + pre_cough_window_s
        if spray[pre_cough].any():
            print(f"WARNING: {run['name']} has samples with {threshold_text} within "
                  f"the pre-cough window (first {pre_cough_window_s:g} s). Lower "
                  "pre_cough_window_s if the cough arrives earlier.")
        run["pre_cough"] = {
            f"{key}_{stat}": func(run[key][pre_cough])
            for key in ("obscuration", "summed_scattering", "cv_ppm")
            for stat, func in (("mean", np.nanmean), ("std", np.nanstd))}

        # Post-cough values: the same for the last samples of the measurement,
        # after the cough has passed
        post_cough = run["time_s"] > run["time_s"][-1] - post_cough_window_s
        if spray[post_cough].any():
            print(f"WARNING: {run['name']} has samples with {threshold_text} within "
                  f"the post-cough window (last {post_cough_window_s:g} s), so the "
                  "spray may not have passed yet. Record longer, or lower "
                  "post_cough_window_s.")
        run["post_cough"] = {
            f"{key}_{stat}": func(run[key][post_cough])
            for key in ("obscuration", "summed_scattering", "cv_ppm")
            for stat, func in (("mean", np.nanmean), ("std", np.nanstd))}

        # Arrival of the cough: the first sample after the pre-cough window whose
        # summed scattering rises far above the pre-cough noise. Only for runs where
        # the spray is seen, otherwise a noise peak would be reported
        run["arrival_level"] = (run["pre_cough"]["summed_scattering_mean"]
                                + arrival_nr_std * run["pre_cough"]["summed_scattering_std"])
        arrived = (run["summed_scattering"] >
                   run["arrival_level"]) & ~pre_cough
        run["arrival_s"] = (float(run["time_s"][np.argmax(arrived)])
                            if spray.any() and arrived.any() else np.nan)

    if not any(run["averages"]["nr"]["all"] for run in runs):
        raise ValueError(
            f"No samples with droplets (Cv > 0) in any run{range_note}. Check the time "
            "range in [devices.spraytec.processing] (time_range_start_s and "
            "time_range_end_s), or set it in scripts/reprocess_experiment.py.")

    # Average of all runs together, for each selection: all selected samples of all
    # runs pooled (so not the mean of the run averages). The number distribution is
    # weighted by number, the volume distribution by Cv
    weight_keys = {"nr": "number_cm3", "vol": "cv_ppm"}
    experiment_averages = {kind: {} for kind in DISTRIBUTION_KINDS}
    for kind in DISTRIBUTION_KINDS:
        for tag in selection_texts:
            tag_runs = [run for run in runs if run["averages"]
                        [kind][tag] is not None]
            if tag_runs:
                experiment_averages[kind][tag] = _weighted_average(
                    np.concatenate([run["distributions"][kind][run["selections"][tag]]
                                    for run in tag_runs]),
                    np.concatenate([run[weight_keys[kind]][run["selections"][tag]]
                                    for run in tag_runs]))

    # Scatter-averaged distribution of all runs together: the median per bin of the
    # run averages (the scattering of all runs is not averaged by the software), so
    # one deviating run does not set its shape. The medians per bin are not scaled,
    # so they need not add up to 100%. Without averages there is no median (None)
    scatter_average_median = {
        kind: np.nanmedian(
            [run["scatter_average"]["distributions"][kind] for run in runs], axis=0)
        if has_scatter else None
        for kind in DISTRIBUTION_KINDS}
    # Texts of the scatter-averaged results: the share of samples that was used
    # (the samples without a concentration are left out)
    scatter_label = "Scatter-averaged (Spraytec)"
    # Added to the subtitles of the comparisons when there are no averages
    no_scatter_note = "" if has_scatter else "; no Spraytec average"

    def scatter_samples_text(scatter_runs: list[dict]) -> str:
        nr_used = sum(run["scatter_average"]["info"]["nr_samples"]
                      for run in scatter_runs)
        nr_total = sum(run["info"]["nr_samples"] for run in scatter_runs)
        return f"{nr_used}/{nr_total} samples scattering-averaged by Spraytec software"

    # Labels of the selections in the comparison plots, with their colours
    selection_labels = {tag: text[0].upper() + text[1:]
                        for tag, text in selection_texts.items()}
    # The own averages go from the darkest shade (transmission selection) to the
    # lightest (all samples). The Spraytec average is drawn in the colour of the
    # other quantity, so it differs in hue: red-brown among the blue distributions,
    # blue among the red-brown scattering
    distribution_selection_colors = dict(
        zip(selection_texts, [to_hex(DISTRIBUTION_CMAP(f)) for f in SELECTION_SHADES]))
    scattering_selection_colors = dict(
        zip(selection_texts, [to_hex(SCATTERING_CMAP(f)) for f in SELECTION_SHADES]))
    scatter_distribution_style = {
        "color": SCATTERING_COLORS[1], "linewidth": 2.5}
    scatter_scattering_style = {
        "color": DISTRIBUTION_COLORS[1], "linewidth": 2.5}

    # --------------------------------------------------------------------------
    # 3. Values per run
    # --------------------------------------------------------------------------
    for run in runs:
        i_min_t = int(np.nanargmin(run["transmission"]))
        i_max_cv = int(np.nanargmax(run["cv_ppm"]))
        selected = run["selections"][threshold_tag]
        run["info"].update({
            "min_transmission_percent": run["transmission"][i_min_t],
            "time_of_min_transmission_s": run["time_s"][i_min_t],
            "max_cv_ppm": run["cv_ppm"][i_max_cv],
            "time_of_max_cv_s": run["time_s"][i_max_cv],
            "nr_samples_below_transmission_threshold": int(selected.sum()),
            "nr_samples_above_light_background":
                int(run["selections"]["filter_bg"].sum()),
            "nr_samples_above_cv_threshold":
                int(run["selections"]["filter_cv"].sum()),
            "nr_samples_below_residual_threshold":
                int(run["selections"]["filter_res"].sum()),
            # All times are relative to the trigger; this is the trigger in the time
            # column of the export
            "trigger_time_in_export_s": run["trigger_s"],
            "summed_light_background": run["summed_light_background"],
            # Arrival of the cough (NaN when the spray is not seen) and the values
            # before it
            "arrival_time_s": run["arrival_s"],
            "pre_cough": run["pre_cough"],
            "post_cough": run["post_cough"],
            # Medians of the samples that see the spray (NaN without such samples)
            "median_obscuration_percent":
                np.median(100 - run["transmission"][selected]
                          ) if selected.any() else np.nan,
            "median_cv_ppm":
                np.median(run["cv_ppm"][selected]
                          ) if selected.any() else np.nan,
            # The scatter-data average of the Spraytec software: the samples used
            # and the derived parameters (value of the averaged scattering; std,
            # min and max over the samples used)
            "scatter_average": run["scatter_average"]["info"] if has_scatter else None,
        })

    # --------------------------------------------------------------------------
    # 4. Settings and run information in metadata.json
    # --------------------------------------------------------------------------
    # Written before the plots, so that a failing plot does not lose the values
    # that the OPS comparison (ops_processing.py) reads from the metadata.
    # The settings should be equal for all runs; report any that differ
    settings = runs[0]["settings"]
    for run in runs[1:]:
        different = [group for group in settings if run["settings"]
                     [group] != settings[group]]
        if different:
            print(f"WARNING: Spraytec settings in {run['name']} differ from "
                  f"{runs[0]['name']} ({', '.join(different)}); the settings of "
                  f"{runs[0]['name']} are stored in metadata.json.")

    metadata_path = output_dir / "metadata.json"
    if output_dir != experiment_dir and (experiment_dir / "metadata.json").exists():
        shutil.copy2(experiment_dir / "metadata.json", metadata_path)
    if not metadata_path.exists():
        # Without metadata.json the plots are still made
        print(f"WARNING: No metadata.json in {output_dir}, so the Spraytec settings "
              "are not stored.")
    else:
        with metadata_path.open(encoding="utf-8") as file:
            metadata = json.load(file)
        spraytec_meta = metadata["runtime"]["devices"].setdefault(
            "spraytec", {})
        spraytec_meta["software_settings"] = _jsonable(settings)
        spraytec_meta["processing"] = {
            # The settings used: from the configuration, or the defaults
            **processing,
            # None when the experiment has no averages export
            "scatter_averages_csv": averages_path.name if has_scatter else None,
            "scatter_averaging": SCATTER_AVERAGING_METHOD}
        spraytec_meta["runs"] = _jsonable(
            {run["name"]: run["info"] for run in runs})
        write_run_metadata(output_dir, metadata,
                           title="Metadata with Spraytec settings")

    # --------------------------------------------------------------------------
    # 5. Ranges shared by all runs
    # --------------------------------------------------------------------------
    def span(key: str) -> tuple[float, float]:
        return (float(min(np.nanmin(run[key]) for run in runs)),
                float(max(np.nanmax(run[key]) for run in runs)))

    percentile_values = [values for run in runs
                         for values in (*run["percentiles"].values(),
                                        *run["moments"].values())]
    average_scattering = np.array([a for run in runs
                                   for averages in run["average_scattering"].values()
                                   if averages is not None for a in averages.values()]
                                  + [run["scatter_average"]["scattering"]
                                     for run in scatter_runs])
    light_backgrounds = np.array(
        [run["background"].loc["light_background"].iloc[1:-1] for run in runs], float)
    # The average distributions of each kind: of each run (all selections and
    # weightings, and the Spraytec average) and of all runs together (the summary
    # weighting of each run and the pooled averages, and the Spraytec averages)
    average_distributions = {
        kind: [a for run in runs for averages in run["averages"][kind].values()
               if averages is not None for a in averages.values()]
        + [run["scatter_average"]["distributions"][kind] for run in scatter_runs]
        for kind in DISTRIBUTION_KINDS}
    all_runs_distributions = {
        kind: list(experiment_averages[kind].values())
        + [run["averages"][kind][tag][SUMMARY_WEIGHTING[kind]]
           for run in runs for tag in experiment_averages[kind]
           if run["averages"][kind][tag] is not None]
        + [run["scatter_average"]["distributions"][kind] for run in scatter_runs]
        + ([scatter_average_median[kind]] if has_scatter else [])
        for kind in DISTRIBUTION_KINDS}
    summed_scattering = np.concatenate(
        [run["summed_scattering"] for run in runs])
    limits = {
        "t_min_s": min(run["t_start_s"] for run in runs),
        "t_max_s": span("time_s")[1],
        "transmission": (min(span("transmission")[0], 100 - obscuration_threshold), 100),
        "cv_ppm": (0, span("cv_ppm")[1]),
        "residual": (0, span("residual")[1]),
        "below_10um": (span("below_10um")[0], 100),
        "span": (0, span("span")[1]),
        "diameter_um": (np.nanmin([np.nanmin(v) for v in percentile_values]),
                        np.nanmax([np.nanmax(v) for v in percentile_values])),
        "scattering_max": span("scattering")[1],
        "summed_scattering": (np.nanmin(summed_scattering[summed_scattering > 0]),
                              max(np.nanmax(summed_scattering),
                                  max(run["summed_light_background"] for run in runs))),
        "distribution_max": {
            kind: float(
                max(np.nanmax(run["distributions"][kind]) for run in runs))
            for kind in DISTRIBUTION_KINDS},
        "average_scattering": (np.nanmin(average_scattering[average_scattering > 0]),
                               np.nanmax(average_scattering)),
        # Peaks are cut off instead of setting the y-range
        "average_distribution_max": {
            kind: max_without_peaks(average_distributions[kind], cutoff=PEAK_CUTOFF_PERCENT,
                                    single_bin_factor=SINGLE_BIN_PEAK_FACTOR)
            for kind in DISTRIBUTION_KINDS},
        "all_runs_distribution_max": {
            kind: max_without_peaks(all_runs_distributions[kind], cutoff=PEAK_CUTOFF_PERCENT,
                                    single_bin_factor=SINGLE_BIN_PEAK_FACTOR)
            for kind in DISTRIBUTION_KINDS},
        # The log axes run from a power of ten at or above the highest bin, peaks
        # included (nothing is cut off there), shared by the same plots
        "average_distribution_log_top": {
            kind: decade_above(max(np.nanmax(values)
                                   for values in average_distributions[kind]))
            for kind in DISTRIBUTION_KINDS},
        "all_runs_distribution_log_top": {
            kind: decade_above(max(np.nanmax(values)
                                   for values in all_runs_distributions[kind]))
            for kind in DISTRIBUTION_KINDS},
        "light_background": (np.nanmin(light_backgrounds[light_backgrounds > 0]),
                             np.nanmax(light_backgrounds)),
        "dark_background_max": max(
            run["background"].loc["dark_background"].iloc[1:-1].max() for run in runs),
    }
    ticks = {}
    ticks["transmission"], ticks["cv_ppm"] = _matched_ticks(
        [(*limits["transmission"], "top"), (*limits["cv_ppm"], "bottom")])
    ticks["below_10um"], ticks["span"] = _matched_ticks(
        [(*limits["below_10um"], "top"), (*limits["span"], "bottom")])
    # The detector axis runs exactly from 0 to 36, so only numbers of intervals
    # that divide 36 into whole detectors are allowed; the residual follows
    ticks["residual"] = _matched_ticks([(*limits["residual"], "bottom")],
                                       intervals=(4, 6))[0]
    nr_intervals = len(ticks["residual"]) - 1
    ticks["detectors"] = [NR_DETECTORS * i // nr_intervals
                          for i in range(nr_intervals + 1)]

    use_tcm_poster_style()

    # --------------------------------------------------------------------------
    # 6. Backgrounds, in the experiment's spraytec folder
    # --------------------------------------------------------------------------
    # One table with the backgrounds of all runs
    background_table = pd.concat([run["background"] for run in runs],
                                 keys=[run["name"] for run in runs], names=["run"])
    background_path = experiment_spraytec_dir / "spraytec_background.csv"
    with open_with_retry(background_path, "w", newline="", encoding="utf-8") as file:
        background_table.to_csv(file)
    print(f"Backgrounds saved to {background_path}")

    # One progress bar for all plots, instead of a line per plot: one step per run
    # folder, and one for the experiment folder (backgrounds and all runs together)
    progress = make_minimal_progress_bar(
        total=len(runs) + 1, label="Saving Spraytec plots", unit_label="folders")

    # The Spraytec measures the background once at the start of the SOP, so all
    # runs usually share it: then plot it once, otherwise once per run
    same_background = all(run["background"].equals(runs[0]["background"])
                          for run in runs)
    background_runs = [runs[0]] if same_background else runs
    detector_edges = np.arange(0.5, NR_DETECTORS + 1)
    for run in background_runs:
        runs_text = "all runs" if same_background else run["label"]
        for kind, color, log in (("light", SCATTERING_COLORS[0], True),
                                 ("dark", SCATTERING_COLORS[2], False)):
            row = run["background"].loc[f"{kind}_background"]
            fig, ax = plt.subplots(figsize=BACKGROUND_FIGURE_SIZE)
            # Set the axis range (and log scale) first, so the area reaches down
            # to the axis
            if log:
                ax.set_yscale("log")
                low, high = limits["light_background"]
                ax.set_ylim(low / 1.5, high * 1.5)
            else:
                ax.set_ylim(0, limits["dark_background_max"] * 1.05)
            plot_binned_area(ax, detector_edges, row.iloc[1:-1].to_numpy(float),
                             color=color, outline_linewidth=2.0)
            ax.set_xlim(0.5, NR_DETECTORS + 0.5)
            ax.xaxis.set_major_locator(MultipleLocator(5))
            ax.set_xlabel("Detector")
            ax.set_ylabel(
                f"{kind.capitalize()} background\n(scattering units)")
            _set_title(ax, f"{kind.capitalize()} background ({runs_text})",
                       f"Detector 0: {row['detector_0']:g}, monitor: {row['monitor']:g}")
            set_grid(ax)
            suffix = "" if same_background else f"_{run['name']}"
            saved.append(_save(
                fig, experiment_spraytec_dir /
                f"spraytec_background_{kind}{suffix}.pdf",
                show))

    # --------------------------------------------------------------------------
    # 7. Plots per run
    # --------------------------------------------------------------------------
    for run in runs:
        out_dir = run["out_dir"]
        meta_dir = out_dir / "spraytec"
        meta_dir.mkdir(parents=True, exist_ok=True)
        time_s = run["time_s"]
        # Each sample covers the duration before its time stamp
        time_edges = np.concatenate(
            [[run["t_start_s"]], time_s])

        # ----- 7a. Transmission and Cv (run folder) ---------------------------
        fig, ax_t, ax_cv = _two_axis_time_figure(
            run, limits,
            ("Transmission (%)", TRANSMISSION_COLOR, ticks["transmission"]),
            ("Cv (ppm)", CV_COLOR, ticks["cv_ppm"]),
            "Transmission and volume concentration")
        ax_t.axhline(100 - obscuration_threshold, color=TRANSMISSION_COLOR,
                     linestyle="--", linewidth=1.5)
        ax_t.plot(time_s, run["transmission"],
                  color=TRANSMISSION_COLOR, linewidth=1.5)
        ax_cv.plot(time_s, run["cv_ppm"], color=CV_COLOR, linewidth=1.5)
        # Pre-cough window and arrival of the cough
        ax_t.axvspan(run["t_start_s"], run["t_start_s"] + pre_cough_window_s,
                     color=PRE_COUGH_COLOR, linewidth=0, zorder=0)
        legend_handles = [
            Patch(color=PRE_COUGH_COLOR, label="Pre-cough window")]
        if not np.isnan(run["arrival_s"]):
            ax_t.axvline(run["arrival_s"], **ARRIVAL_STYLE)
            legend_handles.append(Line2D([], [], **ARRIVAL_STYLE,
                                         label=f"Arrival ({run['arrival_s'] * 1000:.0f} ms)"))
        ax_cv.legend(handles=legend_handles, loc="center right")
        saved.append(
            _save(fig, out_dir / "spraytec_transmission_cv.pdf", show, tight=False))

        # ----- 7b. Residual and detector range --------------------------------
        fig, ax_r, ax_d = _two_axis_time_figure(
            run, limits,
            ("Residual (%)", FIT_COLORS[1], ticks["residual"]),
            ("Detectors used", FIT_COLORS[0], ticks["detectors"]),
            "Fit residual and detector range")
        ax_d.fill_between(time_s, run["scatter_start"], run["scatter_end"],
                          step="pre", color=FIT_COLORS[0], alpha=0.5, linewidth=0)
        ax_r.plot(time_s, run["residual"], color=FIT_COLORS[1], linewidth=1.5)
        # Draw the residual line over the detector band of the right axes
        ax_r.set_zorder(ax_d.get_zorder() + 1)
        ax_r.patch.set_visible(False)
        saved.append(
            _save(fig, out_dir / "spraytec_residual_detectors.pdf", show, tight=False))

        # ----- 7c. Percentiles and moments ------------------------------------
        fig, ax = _time_figure()
        for (label, values), color in zip(run["percentiles"].items(),
                                          DISTRIBUTION_COLORS):
            ax.plot(time_s, values, color=color, linewidth=1.5, label=label)
        for (label, values), color in zip(run["moments"].items(),
                                          (DISTRIBUTION_COLORS[0], DISTRIBUTION_COLORS[2])):
            ax.plot(time_s, values, color=color, linewidth=1.5, linestyle=":",
                    label=label)
        ax.set_yscale("log")
        ax.set_ylim(limits["diameter_um"][0] / 1.2,
                    limits["diameter_um"][1] * 1.2)
        ax.set_ylabel("Droplet diameter (µm)")
        _style_time_axis(ax, limits["t_min_s"], limits["t_max_s"])
        _set_title(
            ax, f"{percentile_name}-based percentiles and moments ({run['label']})")
        set_grid(ax)
        ax.legend(ncol=2)
        saved.append(
            _save(fig, meta_dir / "spraytec_percentiles_moments.pdf", show, tight=False))

        # ----- 7d. Fraction below 10 µm and span ------------------------------
        fig, ax_b, ax_s = _two_axis_time_figure(
            run, limits,
            (f"{run['below_10_label']} (%)",
             DISTRIBUTION_COLORS[0], ticks["below_10um"]),
            ("Span", DISTRIBUTION_COLORS[2], ticks["span"]),
            "Small droplets and distribution width")
        ax_b.plot(time_s, run["below_10um"],
                  color=DISTRIBUTION_COLORS[0], linewidth=1.5)
        ax_s.plot(time_s, run["span"],
                  color=DISTRIBUTION_COLORS[2], linewidth=1.5)
        saved.append(
            _save(fig, meta_dir / "spraytec_below_10um_span.pdf", show, tight=False))

        # ----- 7e. Scattering in time -----------------------------------------
        # One column per sample; detectors or size bins upwards. The colour bar
        # sits in its own axes, so the plot area keeps its place, and runs up to
        # a round value: the next power of ten for the scattering
        fig, ax = _time_figure()
        mesh = ax.pcolormesh(
            time_edges, np.arange(0.5, NR_DETECTORS + 1), run["scattering"].T,
            cmap=SCATTERING_CMAP.with_extremes(under="white", bad="white"),
            norm=LogNorm(SCATTERING_COLOR_MIN,
                         10.0 ** math.ceil(math.log10(limits["scattering_max"]))),
            rasterized=True)
        fig.colorbar(mesh, cax=fig.add_axes(TIME_COLORBAR_RECT),
                     label="Corrected scattering", extend="min")
        ax.set_ylabel("Detector")
        ax.yaxis.set_major_locator(MultipleLocator(5))
        _style_time_axis(ax, limits["t_min_s"], limits["t_max_s"])
        _set_title(ax, f"Scattering in time ({run['label']})")
        saved.append(
            _save(fig, meta_dir / "spraytec_scattering_in_time.pdf", show, tight=False))

        # Scattering summed over all detectors, with the levels used to find the
        # arrival of the cough and to select the samples above the light background
        fig, ax = _time_figure()
        ax.axvspan(run["t_start_s"], run["t_start_s"] + pre_cough_window_s,
                   color=PRE_COUGH_COLOR, linewidth=0, zorder=0, label="Pre-cough window")
        ax.plot(time_s, run["summed_scattering"], color=SCATTERING_COLORS[2],
                linewidth=1.5, label="Summed scattering")
        ax.axhline(run["summed_light_background"], color=SCATTERING_COLORS[0],
                   linestyle="--", linewidth=1.5, label="Summed light background")
        ax.axhline(run["arrival_level"], color="#444444", linestyle="-.", linewidth=1.5,
                   label=f"Pre-cough mean + {arrival_nr_std:g} std")
        if not np.isnan(run["arrival_s"]):
            ax.axvline(run["arrival_s"], **ARRIVAL_STYLE,
                       label=f"Arrival ({run['arrival_s'] * 1000:.0f} ms)")
        ax.set_yscale("log")
        low, high = limits["summed_scattering"]
        ax.set_ylim(low / 1.5, high * 1.5)
        ax.set_ylabel("Summed corrected scattering")
        _style_time_axis(ax, limits["t_min_s"], limits["t_max_s"])
        nr_above = int(run["selections"]["filter_bg"].sum())
        _set_title(ax, f"Summed scattering in time ({run['label']})",
                   f"{nr_above} samples above the light background{range_note}")
        set_grid(ax)
        ax.legend(loc="upper right")
        saved.append(
            _save(fig, meta_dir / "spraytec_summed_scattering_in_time.pdf", show,
                  tight=False))

        # ----- 7f. Distributions in time and their averages -------------------
        # The number and the volume distribution, each in time (run folder) with
        # the Spraytec average beside it, and averaged per selection of samples.
        # The averages and their comparison go in a subfolder of the run's spraytec
        # folder, their log versions in a log folder in there
        own_dir = meta_dir / OWN_AVERAGES_DIRNAME
        log_dir = own_dir / LOG_DIRNAME
        weight_colors = dict(zip(("Unweighted", "Cv-weighted", "Number-weighted"),
                                 DISTRIBUTION_COLORS))
        nr_selected = {tag: int(selected.sum())
                       for tag, selected in run["selections"].items()}
        scatter_average = run["scatter_average"]
        for kind, dist_name in DISTRIBUTION_KINDS.items():
            ylabel = f"{dist_name} per bin (%)"
            weighting = SUMMARY_WEIGHTING[kind]

            # The side panel shows the Spraytec average. Without averages it shows
            # the own average of the obscuration selection, with the summary
            # weighting; it stays empty when that selection has no samples
            if has_scatter:
                side_distribution = scatter_average["distributions"][kind]
                side_text = ("Right: scatter-averaged by the Spraytec software, "
                             f"{scatter_average['info']['nr_samples_percent']:.1f}% "
                             "of the samples")
            elif run["averages"][kind][threshold_tag] is not None:
                side_distribution = run["averages"][kind][threshold_tag][weighting]
                side_text = (f"Right: own {WEIGHTING_IN_TEXT[weighting]} average, "
                             f"{nr_selected[threshold_tag]} samples, {threshold_text}{range_note}")
            else:
                side_distribution = np.full(len(run["bin_edges_um"]) - 1, np.nan)
                side_text = (f"Right: no Spraytec average, and no samples with "
                             f"{threshold_text}{range_note}")

            # Distribution in time; the colour bar runs up to a round tick (e.g. 100%)
            fig, ax = _time_figure()
            colorbar_ticks = _matched_ticks(
                [(0, limits["distribution_max"][kind], "bottom")])[0]
            distribution_norm = Normalize(0, colorbar_ticks[-1])
            mesh = ax.pcolormesh(
                time_edges, run["bin_edges_um"], run["distributions"][kind].T,
                cmap=DISTRIBUTION_CMAP.with_extremes(bad="white"),
                norm=distribution_norm, rasterized=True)
            fig.colorbar(mesh, cax=fig.add_axes(TIME_SIDE_COLORBAR_RECT),
                         label=ylabel, ticks=colorbar_ticks)
            ax.set_yscale("log")
            ax.set_ylabel("Droplet diameter (µm)")
            _style_time_axis(ax, limits["t_min_s"], limits["t_max_s"])
            _set_title(ax, f"{dist_name} distribution in time ({run['label']})",
                       side_text)

            # Side panel: the average distribution of the run (see above), turned a
            # quarter (diameter up, share per bin to the right), on the same range
            # as the other average distributions. Each bar is filled with its colour
            # on the colour bar, with one outline around all of them
            ax_side = fig.add_axes(TIME_SIDE_AXES_RECT, sharey=ax)
            ax_side.barh(run["bin_edges_um"][:-1], np.nan_to_num(side_distribution),
                         height=np.diff(run["bin_edges_um"]), align="edge",
                         color=DISTRIBUTION_CMAP(
                             distribution_norm(side_distribution)),
                         linewidth=0, zorder=3)
            ax_side.stairs(side_distribution, run["bin_edges_um"],
                           orientation="horizontal", color=DISTRIBUTION_COLORS[-1],
                           linewidth=1.5, zorder=4)
            # Up to a round tick, with the unit on the last one
            side_ticks = _matched_ticks(
                [(0, limits["average_distribution_max"][kind], "bottom")],
                intervals=(2, 3))[0]
            ax_side.set_xlim(side_ticks[0], side_ticks[-1])
            ax_side.xaxis.set_major_locator(FixedLocator(side_ticks))
            append_unit_to_last_ticklabel(
                ax_side, axis="x", unit="%", space=False)
            ax_side.tick_params(axis="y", which="both",
                                left=False, labelleft=False)
            set_grid(ax_side, mode="both")
            # Values of cut-off bars: beside the bar in its outline colour, or in
            # the bar in white on the dark bars and dark on the light ones
            label_colors = ["#ffffff" if distribution_norm(value) > 0.5
                            else DISTRIBUTION_COLORS[-1] for value in side_distribution]
            annotate_cut_off_bins(ax_side, side_distribution, run["bin_edges_um"],
                                  DISTRIBUTION_COLORS[-1], linewidth=1.5, horizontal=True,
                                  inside_color=label_colors)
            saved.append(_save(fig, out_dir / f"spraytec_distr_{kind}_in_time.pdf", show,
                               tight=False))

            # Average of each selection of samples, with the three weightings
            for tag, averages in run["averages"][kind].items():
                if averages is None:
                    continue
                samples_text = (f"All {nr_selected[tag]} samples" if tag == "all"
                                else f"{nr_selected[tag]} samples, {selection_texts[tag]}") + range_note
                saved += _plot_average_distributions(
                    [{"values": average, "color": weight_colors[label]}
                     for label, average in averages.items()],
                    run["bin_edges_um"], ylabel,
                    f"Average {dist_name.lower()} distribution ({run['label']})",
                    samples_text, limits["average_distribution_max"][kind],
                    limits["average_distribution_log_top"][kind],
                    [Line2D([], [], color=color, linewidth=2, label=label)
                     for label, color in weight_colors.items()],
                    own_dir / f"spraytec_distr_{kind}_avg_{tag}.pdf", log_dir, show)

            # The distribution the Spraytec software fitted to the averaged
            # scattering, only on a log axis: the linear one is the side panel of
            # the distribution in time. Only with an averages export
            if has_scatter:
                saved += _plot_average_distributions(
                    [{"values": side_distribution, "color": "#000000"}],
                    run["bin_edges_um"], ylabel,
                    f"Average {dist_name.lower()} distribution ({run['label']})",
                    scatter_samples_text(
                        [run]), limits["average_distribution_max"][kind],
                    limits["average_distribution_log_top"][kind],
                    [Line2D([], [], color="#000000",
                            linewidth=2, label=scatter_label)],
                    own_dir /
                    f"spraytec_distr_{kind}_avg_scatter.pdf", log_dir, show,
                    log_only=True)

            # Comparison of the six ways to average: the scatter-averaged
            # distribution, and the own averages of the five selections (with the
            # summary weighting). Named without a selection, so it is listed first.
            # The Spraytec average is drawn last, on top, but listed first in the
            # legend. Without averages, only the own averages are compared
            curves = []
            handles = ([
                Line2D([], [], **scatter_distribution_style, label=scatter_label)]
                if has_scatter else [])
            for tag, averages in run["averages"][kind].items():
                if averages is None:
                    continue
                color = distribution_selection_colors[tag]
                curves.append(
                    {"values": averages[SUMMARY_WEIGHTING[kind]], "color": color})
                handles.append(Line2D([], [], color=color, linewidth=2,
                                      label=f"{selection_labels[tag]} ({nr_selected[tag]})"))
            if has_scatter:
                curves.append({"values": side_distribution,
                              **scatter_distribution_style})
            saved += _plot_average_distributions(
                curves, run["bin_edges_um"], ylabel,
                f"Average {dist_name.lower()} distributions compared ({run['label']})",
                f"Own averages {WEIGHTING_IN_TEXT[weighting]} (number of samples)"
                f"{range_note}{no_scatter_note}", limits["average_distribution_max"][kind],
                limits["average_distribution_log_top"][kind], handles,
                own_dir / f"spraytec_distr_{kind}_avg.pdf", log_dir, show)

        # ----- 7g. Average scattering, one plot per selection of samples ------
        detector_edges = np.arange(0.5, NR_DETECTORS + 1)
        for tag, averages in run["average_scattering"].items():
            if averages is None:
                continue
            nr_samples = int(run["selections"][tag].sum())
            samples_text = (f"All {nr_samples} samples" if tag == "all"
                            else f"{nr_samples} samples, {selection_texts[tag]}") + range_note
            fig, ax = plt.subplots(figsize=FIGURE_SIZE)
            for (label, average), color in zip(averages.items(), SCATTERING_COLORS[1:]):
                ax.stairs(average, detector_edges, color=color,
                          linewidth=2, label=label, zorder=4)
            ax.stairs(light_backgrounds[runs.index(run)],
                      detector_edges, color=SCATTERING_COLORS[0],
                      linewidth=1.5, linestyle="--", label="Light background", zorder=3)
            _style_average_scattering_axes(
                ax, limits, f"Average scattering ({run['label']})", samples_text)
            saved.append(_save(
                fig, own_dir / f"spraytec_average_scattering_{tag}.pdf", show))

        # The scattering averaged by the Spraytec software, with the light
        # background of the averages export (only with an averages export)
        if has_scatter:
            fig, ax = plt.subplots(figsize=FIGURE_SIZE)
            ax.stairs(scatter_average["scattering"], detector_edges,
                      color=SCATTERING_COLORS[2], linewidth=2, label=scatter_label,
                      zorder=4)
            ax.stairs(scatter_average["light_background"], detector_edges,
                      color=SCATTERING_COLORS[0], linewidth=1.5, linestyle="--",
                      label="Light background", zorder=3)
            _style_average_scattering_axes(
                ax, limits, f"Average scattering ({run['label']})",
                scatter_samples_text([run]))
            saved.append(_save(
                fig, meta_dir / "spraytec_average_scattering_scatter.pdf", show))

        # Comparison with the own unweighted averages of the five selections
        # (the Spraytec average is close to an unweighted mean). Named without a
        # selection, so it is listed first. Without averages, only the own ones
        fig, ax = plt.subplots(figsize=FIGURE_SIZE)
        if has_scatter:
            ax.stairs(scatter_average["scattering"], detector_edges,
                      **scatter_scattering_style, label=scatter_label, zorder=5)
        for tag, averages in run["average_scattering"].items():
            if averages is None:
                continue
            ax.stairs(averages["Unweighted"], detector_edges,
                      color=scattering_selection_colors[tag], linewidth=2,
                      label=f"{selection_labels[tag]} ({nr_selected[tag]})", zorder=4)
        ax.stairs(light_backgrounds[runs.index(run)], detector_edges,
                  color="#888888", linewidth=1.5, linestyle="--",
                  label="Light background", zorder=3)
        _style_average_scattering_axes(
            ax, limits, f"Average scattering compared ({run['label']})",
            f"Own averages unweighted (number of samples){range_note}{no_scatter_note}")
        saved.append(_save(
            fig, own_dir / "spraytec_average_scattering.pdf", show))
        progress.update(1)

    # --------------------------------------------------------------------------
    # 8. Plots of all runs together, in the experiment folder
    # --------------------------------------------------------------------------
    # ----- 8a. Obscuration and Cv of each run, in experiment time ------------
    # Peaks (connected), medians and scatter-averaged values per run, in two
    # panels: the upper one covers the peaks, the lower one zooms in on the medians
    # and scatter-averaged values (only with an averages export). Obscuration is
    # 100% minus the transmission
    # Clock time of a time since the trigger
    def clock(run: dict, time_s) -> np.ndarray:
        return np.datetime64(run["start"]) + np.round(
            (np.asarray(time_s) + run["trigger_s"]) * 1e6).astype("timedelta64[us]")

    median_style = {"linestyle": "none", "marker": "_", "markersize": 18,
                    "markeredgewidth": 3}
    scatter_average_style = {"linestyle": "none", "marker": "o", "markersize": 8,
                             "markerfacecolor": "white", "markeredgewidth": 2}
    middles = [clock(run, (run["t_start_s"] + run["time_s"][-1]) / 2) for run in runs]
    quantities = {
        "obscuration": {
            "peak_times": [clock(run, run["info"]["time_of_min_transmission_s"])
                           for run in runs],
            "peaks": [100 - run["info"]["min_transmission_percent"] for run in runs],
            "medians": [run["info"]["median_obscuration_percent"] for run in runs],
            "scatter": [100 - run["scatter_average"]["transmission"]["value"]
                        for run in scatter_runs],
            "label": "Obscuration (%)", "color": TRANSMISSION_COLOR},
        "cv": {
            "peak_times": [clock(run, run["info"]["time_of_max_cv_s"]) for run in runs],
            "peaks": [run["info"]["max_cv_ppm"] for run in runs],
            "medians": [run["info"]["median_cv_ppm"] for run in runs],
            "scatter": [run["scatter_average"]["cv_ppm"]["value"]
                        for run in scatter_runs],
            "label": "Cv (ppm)", "color": CV_COLOR},
    }

    # Ticks of each panel. The lower panel runs from 0 (or a negative value) to the
    # highest median or scatter-averaged value, with ticks matched between the
    # obscuration and Cv axes. The upper panel has its own matched ticks up to the
    # highest peak, and starts where the lower obscuration axis ends. Its Cv axis is
    # cut off at the same fraction of its range, so the Cv ticks stay on the
    # gridlines (its lowest Cv value then need not be where the lower panel ends)
    zoom_ticks = _matched_ticks(
        [(min(0, np.nanmin(q["medians"] + q["scatter"])),
          np.nanmax(q["medians"] + q["scatter"]), "bottom")
         for q in quantities.values()])
    peak_ticks = _matched_ticks(
        [(0, max(q["peaks"]), "bottom") for q in quantities.values()])
    peak_bottom_fraction = zoom_ticks[0][-1] / peak_ticks[0][-1]

    # The lower panel takes a third of the height
    fig, (ax_peak, ax_zoom) = plt.subplots(
        2, 1, figsize=(FIGURE_SIZE[0], 6), sharex=True,
        gridspec_kw={"height_ratios": [2, 1]})
    twins = {}
    for ax_obs, panel in ((ax_peak, "peak"), (ax_zoom, "zoom")):
        ax_cv = twins[panel] = ax_obs.twinx()
        for ax, quantity, zoom, peak in zip((ax_obs, ax_cv), quantities.values(),
                                            zoom_ticks, peak_ticks):
            color = quantity["color"]
            if panel == "peak":
                # Only the peaks, above the range of the lower panel
                ax.plot(quantity["peak_times"], quantity["peaks"], color=color,
                        **RUN_STYLE)
                bottom = peak_bottom_fraction * peak[-1]
                ax.set_ylim(bottom, peak[-1])
                ax.yaxis.set_major_locator(
                    FixedLocator([tick for tick in peak if tick >= bottom]))
            else:
                ax.plot(middles, quantity["medians"],
                        color=color, **median_style)
                if has_scatter:
                    ax.plot(middles, quantity["scatter"], color=color,
                            **scatter_average_style)
                _apply_ticks(ax, zoom)
            # Each panel gets the label (so the layout leaves room and both panels
            # line up); only the upper one is shown, moved to the centre below
            ax.set_ylabel(quantity["label"], color=color)
            ax.yaxis.label.set_visible(panel == "peak")
            ax.tick_params(axis="y", labelcolor=color)
        set_grid(ax_obs)
    twins["peak"].legend(handles=[
        Line2D([], [], color="#444444", label="Peak", **RUN_STYLE),
        Line2D([], [], color="#444444", label=f"Median ({threshold_text}{range_note})",
               **median_style),
    ] + ([Line2D([], [], color="#444444", label=scatter_label,
                 **scatter_average_style)] if has_scatter else []),
        loc="upper left")

    # Only the lower panel has the time axis (the upper one has no tick marks either)
    ax_peak.tick_params(axis="x", which="both",
                        bottom=False, labelbottom=False)
    _style_clock_axis(ax_zoom, [run["start"] for run in runs])
    _set_title(ax_peak, "Spraytec obscuration and volume concentration in time")
    # Panels close together, but separate
    fig.tight_layout(h_pad=0.2)
    # One label per side, at the height of the centre of both panels, and as far
    # out as the widest tick labels of the two panels need
    fig.align_ylabels([ax_peak, ax_zoom])
    fig.align_ylabels([twins["peak"], twins["zoom"]])
    top, bottom = ax_peak.get_position(), ax_zoom.get_position()
    centre = ((bottom.y0 + top.y1) / 2 - top.y0) / top.height
    for ax in (ax_peak, twins["peak"]):
        ax.yaxis.label.set_y(centre)
    saved.append(
        _save(fig, output_dir / "spraytec_obscuration_cv_in_time.pdf", show, tight=False))

    # ----- 8b. Obscuration and Cv in time of all runs -----------------------
    # One plot each, with the threshold of the matching selection of samples
    # With many runs, they are overlaid in one colour and share one legend entry
    overlay = len(runs) > MAX_RUNS_IN_COLOUR
    line_alpha = OVERLAY_LINE_ALPHA if overlay else 1
    for key, title, ylabel, threshold, text, cmap, filename in (
            ("obscuration", "Obscuration of all runs", "Obscuration (%)",
             obscuration_threshold, threshold_text, SCATTERING_CMAP,
             "spraytec_obscuration_all_runs.pdf"),
            ("cv_ppm", "Volume concentration of all runs", "Cv (ppm)",
             cv_threshold, cv_threshold_text, DISTRIBUTION_CMAP,
             "spraytec_cv_all_runs.pdf")):
        run_colors = _run_shades(cmap, len(runs))
        fig, ax = plt.subplots(figsize=FIGURE_SIZE)
        # Time range of the averaged samples, if it is limited
        if range_text:
            start, end = processing["time_range_start_s"], processing["time_range_end_s"]
            ax.axvspan(limits["t_min_s"] if start is None else start,
                       limits["t_max_s"] if end is None else end,
                       color=TIME_RANGE_COLOR, linewidth=0, zorder=0)
        ax.axhline(threshold, color="#444444", linestyle="--", linewidth=1.5, label=text)
        for i, (run, color) in enumerate(zip(runs, run_colors)):
            label = run["label"].capitalize()
            if overlay:
                label = f"Individual runs ({len(runs)})" if i == 0 else "_nolegend_"
            ax.plot(run["time_s"], run[key], color=color, linewidth=1.5,
                    alpha=line_alpha, label=label)
        # Its own y-range (not matched to another axis as in 7a): up to the first
        # round tick above the highest peak
        peaks = sorted(float(np.nanmax(run[key])) for run in runs)
        _apply_ticks(ax, _matched_ticks([(0, peaks[-1], "bottom")])[0])
        ax.set_ylabel(ylabel)
        _style_time_axis(ax, limits["t_min_s"], limits["t_max_s"])
        _set_title(ax, title, f"Shaded: averaged samples, {range_text}" if range_text
                   else None)
        set_grid(ax)
        # Horizontal legend at the top centre, inside the axes (above the inset)
        ax.legend(loc="upper center", ncol=len(runs) + 1)
        if overlay:
            for line in ax.get_legend().get_lines():
                line.set_alpha(1)

        # Inset on the part where the spray passes. Time range: the central
        # INSET_FRACTION of the values above the threshold (and above a small part of
        # the peak height), summed over all runs. Height: the second-highest peak, so
        # one outlier is cut off
        inset_top = peaks[-2] if len(peaks) > 1 else peaks[-1]
        inset_level = max(threshold, INSET_MIN_PEAK_FRACTION * inset_top)
        above = np.concatenate([np.clip(run[key] - inset_level, 0, None) for run in runs])
        above = np.nan_to_num(above)
        if above.sum() > 0:
            all_times = np.concatenate([run["time_s"] for run in runs])
            order = np.argsort(all_times)
            cumulative = np.cumsum(above[order]) / above.sum()
            tail = (1 - INSET_FRACTION) / 2
            t_start = all_times[order][np.searchsorted(cumulative, tail)]
            t_end = all_times[order][np.searchsorted(cumulative, 1 - tail)]
            if (t_end - t_start <= INSET_MAX_TIME_FRACTION
                    * (limits["t_max_s"] - limits["t_min_s"])):
                margin = 0.1 * (t_end - t_start)
                inset = ax.inset_axes([0.42, 0.22, 0.55, 0.58])
                inset.axhline(threshold, color="#444444", linestyle="--", linewidth=1)
                for run, color in zip(runs, run_colors):
                    inset.plot(run["time_s"], run[key], color=color,
                               linewidth=1.2, alpha=line_alpha)
                inset.set_ylim(0, inset_top * 1.05)
                inset.tick_params(labelsize="small")
                _style_time_axis(inset, t_start - margin, t_end + margin, nbins=4)
                set_grid(inset)
                ax.indicate_inset_zoom(inset, edgecolor="#444444")
        saved.append(_save(fig, output_dir / filename, show))

    # ----- 8c. Average distributions of all runs ----------------------------
    # For the number and the volume distribution. Per selection: each run as a
    # transparent area, and the pooled average of all selected samples of all runs
    # (not the mean of the run averages) as a black line. The Spraytec averages: each
    # run as an area and their median per bin as a black line. And a comparison of the
    # five ways. Only the Spraytec average is in the experiment folder; the own
    # averages and the comparison are in a subfolder of the experiment's spraytec
    # folder, all log versions in a log folder in there
    experiment_own_dir = experiment_spraytec_dir / OWN_AVERAGES_DIRNAME
    experiment_log_dir = experiment_own_dir / LOG_DIRNAME

    def run_areas(area_runs: list[dict]) -> tuple[list[str], float, list]:
        """Colours, area transparency and legend entries of the runs. With many
        runs, they are overlaid in one colour and share one legend entry."""
        colors = _run_shades(DISTRIBUTION_CMAP, len(area_runs))
        if len(area_runs) > MAX_RUNS_IN_COLOUR:
            return colors, OVERLAY_AREA_ALPHA, [
                Patch(facecolor=to_rgba(colors[0], 0.25), edgecolor="none",
                      label=f"Individual runs ({len(area_runs)})")]
        return colors, 0.25, [Patch(facecolor=to_rgba(color, 0.25), edgecolor="none",
                                    label=run["label"].capitalize())
                              for run, color in zip(area_runs, colors)]

    for kind, dist_name in DISTRIBUTION_KINDS.items():
        ylabel = f"{dist_name} per bin (%)"
        weighting = SUMMARY_WEIGHTING[kind]
        y_max = limits["all_runs_distribution_max"][kind]
        log_top = limits["all_runs_distribution_log_top"][kind]

        # Own averages, per selection
        for tag, experiment_average in experiment_averages[kind].items():
            tag_runs = [run for run in runs if run["averages"]
                        [kind][tag] is not None]
            nr_samples = sum(int(run["selections"][tag].sum())
                             for run in tag_runs)
            samples_text = (f"All {nr_samples} samples" if tag == "all"
                            else f"{nr_samples} samples, {selection_texts[tag]}") + range_note
            colors, area_alpha, run_handles = run_areas(tag_runs)
            curves = [{"values": run["averages"][kind][tag][weighting],
                       "color": color, "filled": True, "alpha": area_alpha}
                      for run, color in zip(tag_runs, colors)]
            curves.append({"values": experiment_average, "color": "#000000"})
            saved += _plot_average_distributions(
                curves, tag_runs[0]["bin_edges_um"], ylabel,
                f"{weighting} average {dist_name.lower()} distribution, all runs",
                samples_text, y_max, log_top,
                run_handles + [Line2D([], [], color="#000000", linewidth=2,
                                      label="All (pooled)")],
                experiment_own_dir /
                f"spraytec_distr_{kind}_avg_all_runs_{tag}.pdf",
                experiment_log_dir, show)

        # The Spraytec averages (only with an averages export)
        if has_scatter:
            colors, area_alpha, run_handles = run_areas(runs)
            saved += _plot_average_distributions(
                [{"values": run["scatter_average"]["distributions"][kind], "color": color,
                  "filled": True, "alpha": area_alpha} for run, color in zip(runs, colors)]
                + [{"values": scatter_average_median[kind], "color": "#000000"}],
                runs[0]["bin_edges_um"], ylabel,
                f"Scatter-averaged {dist_name.lower()} distribution, all runs",
                scatter_samples_text(runs), y_max, log_top,
                run_handles + [Line2D([], [], color="#000000", linewidth=2,
                                      label="Median per bin")],
                output_dir / f"spraytec_distr_{kind}_avg_all_runs_scatter.pdf",
                # Its log version next to it in the experiment folder
                output_dir, show)

        # Comparison of the six ways to average all runs: the median per bin of the
        # scatter-averaged distributions, and the pooled own averages of each
        # selection. Named without a selection, so it is listed first. The Spraytec
        # mean is drawn last, on top, but listed first in the legend. Without
        # averages, only the own averages are compared
        curves = []
        handles = ([Line2D([], [], **scatter_distribution_style,
                           label=f"{scatter_label}, median per bin")]
                   if has_scatter else [])
        for tag, experiment_average in experiment_averages[kind].items():
            color = distribution_selection_colors[tag]
            nr_samples = sum(int(run["selections"][tag].sum()) for run in runs)
            curves.append({"values": experiment_average, "color": color})
            handles.append(Line2D([], [], color=color, linewidth=2,
                                  label=f"{selection_labels[tag]} ({nr_samples}), pooled"))
        if has_scatter:
            curves.append(
                {"values": scatter_average_median[kind], **scatter_distribution_style})
        saved += _plot_average_distributions(
            curves, runs[0]["bin_edges_um"], ylabel,
            f"Average {dist_name.lower()} distributions compared, all runs",
            f"Own averages {WEIGHTING_IN_TEXT[weighting]} (number of samples)"
            f"{range_note}{no_scatter_note}",
            y_max, log_top, handles,
            experiment_own_dir / f"spraytec_distr_{kind}_avg_all_runs.pdf",
            experiment_log_dir, show)

    # Number, surface area and volume distribution on one log-log plot, in the
    # experiment's spraytec folder: the median per bin of the scatter-averaged
    # distributions of all runs. They are the same distribution weighted by d^0,
    # d^2 and d^3, so this shows how the weighting moves the peak: the large
    # droplets that hold most of the volume are few in number. Only a log version
    # (a linear axis would hide the number tail and the volume of the small droplets).
    # Only with an averages export
    if has_scatter:
        area_median = np.nanmedian(
            [run["scatter_average"]["distributions"]["area"] for run in runs], axis=0)
        weighted_curves = [
            ("Number", scatter_average_median["nr"], DISTRIBUTION_COLORS[0]),
            ("Surface area", area_median, DISTRIBUTION_COLORS[1]),
            ("Volume", scatter_average_median["vol"], DISTRIBUTION_COLORS[2]),
        ]
        saved += _plot_average_distributions(
            [{"values": values, "color": color} for _, values, color in weighted_curves],
            runs[0]["bin_edges_um"], "Per bin (%)",
            "Scatter-averaged distributions by weighting, all runs",
            f"Median per bin of {len(runs)} runs",
            max(np.nanmax(values) for _, values, _ in weighted_curves),
            decade_above(max(np.nanmax(values) for _, values, _ in weighted_curves)),
            [Line2D([], [], color=color, linewidth=2, label=label)
             for label, _, color in weighted_curves],
            experiment_spraytec_dir / "spraytec_distr_nr_area_vol_avg_all_runs_scatter.pdf",
            experiment_spraytec_dir, show, log_only=True)

    # ----- 8d. Pre- and post-cough values of all runs ------------------------
    # Mean and standard deviation (error bars) of the first (pre-cough) and last
    # (post-cough) samples of each run, to see drift of the laser, background or
    # windows during the experiment, and what the cough leaves behind
    starts = [run["start"] for run in runs]
    post_style = {**RUN_STYLE, "marker": "s", "linestyle": "--"}
    fig, axes = plt.subplots(3, 1, figsize=(FIGURE_SIZE[0], FIGURE_SIZE[0]),
                             sharex=True)
    for ax, key, label, color in (
            (axes[0], "obscuration", "Obscuration (%)", TRANSMISSION_COLOR),
            (axes[1], "summed_scattering",
             "Summed\nscattering", SCATTERING_COLORS[2]),
            (axes[2], "cv_ppm", "Cv (ppm)", CV_COLOR)):
        lows, highs = [], []
        for window, style in (("pre_cough", RUN_STYLE), ("post_cough", post_style)):
            means = np.array([run[window][f"{key}_mean"] for run in runs])
            stds = np.array([run[window][f"{key}_std"] for run in runs])
            ax.errorbar(starts, means, yerr=stds,
                        color=color, capsize=4, **style)
            lows.append(np.nanmin(means - stds))
            highs.append(np.nanmax(means + stds))
        ax.set_ylabel(label, color=color)
        # From a tick below to a tick above the error bars, with plain tick labels
        _round_out_to_ticks(ax, min(lows), max(highs))
        ax.ticklabel_format(axis="y", useOffset=False)
        set_grid(ax)
    axes[0].legend(handles=[
        Line2D([], [], color="#444444", label="Pre-cough", **RUN_STYLE),
        Line2D([], [], color="#444444", label="Post-cough", **post_style)], loc="best")
    _style_clock_axis(axes[2], starts)
    fig.align_ylabels(axes)
    _set_title(axes[0], "Spraytec before and after the cough",
               f"First {pre_cough_window_s * 1000:g} ms and last "
               f"{post_cough_window_s * 1000:g} ms of each measurement: mean and std")
    saved.append(
        _save(fig, output_dir / "spraytec_pre_post_cough.pdf", show))

    # Arrival time of the cough in each run
    fig, ax = plt.subplots(figsize=BACKGROUND_FIGURE_SIZE)
    arrival_ms = np.array([run["arrival_s"] * 1000 for run in runs])
    ax.plot(starts, arrival_ms, color="#444444", **RUN_STYLE)
    if not np.isnan(arrival_ms).all():
        _round_out_to_ticks(ax, np.nanmin(arrival_ms), np.nanmax(arrival_ms))
    else:
        ax.text(0.5, 0.5, f"No arrival found (no samples with {threshold_text})",
                transform=ax.transAxes, ha="center", va="center")
        ax.set_yticks([])
    ax.set_ylabel("Arrival (ms)")
    set_grid(ax)
    _style_clock_axis(ax, starts)
    _set_title(ax, "Arrival time of the cough",
               f"First sample after the first {pre_cough_window_s * 1000:g} ms with summed "
               f"scattering > pre-cough mean + {arrival_nr_std:g} std")
    saved.append(
        _save(fig, output_dir / "spraytec_cough_arrival_time.pdf", show))

    # ----- 8e. Scatter-averaged values of all runs ---------------------------
    # The value of the averaged scattering with the range (min to max) of the
    # samples used as a separate bar: obscuration, share of the samples used, Cv
    # and fit residual. Only with an averages export
    if has_scatter:
        fig, axes = plt.subplots(4, 1, figsize=(FIGURE_SIZE[0], FIGURE_SIZE[0]),
                                 sharex=True)
        derived = [run["scatter_average"]["info"]["derived_parameters"]
                   for run in runs]
        # Obscuration is 100% minus the transmission, so its range runs from the
        # largest to the smallest transmission
        obscuration = {"value": [100 - d["transmission_percent"]["value"] for d in derived],
                       "min": [100 - d["transmission_percent"]["max"] for d in derived],
                       "max": [100 - d["transmission_percent"]["min"] for d in derived]}
        for ax, parameter, label, color in (
                (axes[0], obscuration, "Obscuration (%)", TRANSMISSION_COLOR),
                (axes[2], {stat: [d["cv_ppm"][stat] for d in derived]
                           for stat in ("value", "min", "max")}, "Cv (ppm)", CV_COLOR),
                (axes[3], {stat: [d["residual_percent"][stat] for d in derived]
                           for stat in ("value", "min", "max")}, "Residual (%)",
                 FIT_COLORS[1])):
            values, low, high = (np.array(parameter[stat])
                                 for stat in ("value", "min", "max"))
            # The range as a bar of its own (centred between min and max), and the
            # value on top: the value of the averaged scattering can lie outside the
            # range of the samples (averaging removes noise, so for example the fit
            # residual of the average can be lower than that of every sample)
            ax.errorbar(starts, (low + high) / 2, yerr=(high - low) / 2, fmt="none",
                        ecolor=color, elinewidth=1.5, capsize=4)
            ax.plot(starts, values, color=color, **RUN_STYLE)
            ax.set_ylabel(label, color=color)
            _round_out_to_ticks(ax, np.nanmin(np.fmin(low, values)),
                                np.nanmax(np.fmax(high, values)))
            set_grid(ax)
        samples_percent = [run["scatter_average"]["info"]["nr_samples_percent"]
                           for run in runs]
        axes[1].plot(starts, samples_percent, color="#444444", **RUN_STYLE)
        _round_out_to_ticks(axes[1], min(samples_percent), 100)
        axes[1].set_ylim(top=101)
        axes[1].set_ylabel("Samples\nused (%)")
        set_grid(axes[1])
        _style_clock_axis(axes[3], starts)
        fig.align_ylabels(axes)
        _set_title(axes[0], "Spraytec scatter-averaged values per run",
                   "Bars: range (min to max) of the samples used")
        saved.append(
            _save(fig, output_dir / "spraytec_scatter_averages_in_time.pdf", show))

    progress.update(1)
    progress.close()
    print(f"{len(saved)} Spraytec plots saved in {output_dir}")

    return saved


if __name__ == "__main__":
    # While developing, write everything to a separate (git-ignored) folder so the
    # example data stays clean. Set to None to write into the experiment folder
    TEST_OUTPUT_ROOT = Path(__file__).resolve().parents[3] / "test_output"
    TEST_OUTPUT_ROOT = None

    experiment_dir = pick_folder(key="spraytec_experiment_dir",
                                 title="Select experiment folder")
    if experiment_dir is None:
        raise SystemExit("No experiment folder selected.")
    # Older experiments have no averages in their spraytec folder: then select the
    # export (the original .txt also works). Cancel to process without averages
    averages_path = None
    if not list((Path(experiment_dir) / "spraytec").glob("*_averages.csv")):
        averages_path = pick_file(key="spraytec_averages_file",
                                  title="Select Spraytec averages export "
                                        "(cancel to process without)",
                                  filetypes=[("Spraytec averages", "*.txt *.csv"),
                                             ("All files", "*.*")])
    process_spraytec_experiment(
        experiment_dir,
        averages_path=averages_path,
        output_dir=None if TEST_OUTPUT_ROOT is None
        else TEST_OUTPUT_ROOT / Path(experiment_dir).name)
