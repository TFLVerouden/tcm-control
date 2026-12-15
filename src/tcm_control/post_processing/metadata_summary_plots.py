"""Summary plots of the (meta)data of a complete experiment, made after all runs."""

import csv
import json
import math
from datetime import datetime, timedelta
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.dates import AutoDateLocator, DateFormatter
from matplotlib.lines import Line2D

from tcm_utils.io_utils import open_with_retry
from tcm_utils.plot_style import set_grid, use_tcm_poster_style
from tcm_utils.scientific_cmaps import get_color

from tcm_control.logger import TCM_SUBDIR

# Format written by tcm_utils.time_utils.timestamp_str
TIMESTAMP_FORMAT = "%y%m%d_%H%M%S"

# Tick steps to choose from, and the maximum number of steps along a y-axis
TICK_STEPS = [0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100]
MAX_TICK_INTERVALS = 8

# Markers shared by the summary plots; only the regular runs are connected
RUN_STYLE = {"linestyle": "-", "linewidth": 2, "marker": "o"}
TEST_RUN_STYLE = {"linestyle": "none", "marker": "^", "markersize": 9}
START_FINISH_STYLE = {"linestyle": "none", "marker": "D", "markersize": 7,
                      "markerfacecolor": "none", "markeredgewidth": 2}


def _read_run_csvs(
    experiment_dir: Path, filename: str, columns: list[str],
) -> tuple[list[tuple], list[tuple]]:
    """Return the (time, *columns) readings of the regular runs and test runs.

    The CSVs are in the ``tcm`` subfolder of each run folder. Regular runs are in
    ``run`` or ``run<N>``; a test run is in any folder with "test" in its name.
    Empty values, and columns missing from older CSVs, become NaN, which
    Matplotlib skips.
    """
    run_readings, test_readings = [], []
    for csv_path in experiment_dir.glob(f"*/{TCM_SUBDIR}/{filename}"):
        run_dir = csv_path.parent.parent
        is_test = "test" in run_dir.name.lower()
        with open_with_retry(csv_path, newline="", encoding="utf-8") as file:
            for row in csv.DictReader(file):
                (test_readings if is_test else run_readings).append((
                    datetime.strptime(row["time"], TIMESTAMP_FORMAT),
                    *(float(row.get(column) or "nan") for column in columns),
                ))

    # Sort by time, because run10 comes before run2 alphabetically
    return (sorted(run_readings, key=lambda reading: reading[0]),
            sorted(test_readings, key=lambda reading: reading[0]))


def _available_values(series: list[tuple], column: int) -> list[float]:
    """Return all non-NaN values of one column (1: left axis, 2: right axis)."""
    values = [reading[column] for _, _, readings in series for reading in readings
              if not math.isnan(reading[column])]
    # Without any available value, the axis is simply placed around zero
    return values or [0.0]


def _plot_two_quantities(
    series: list[tuple], axes: list[tuple], title: str, plot_path: Path, show: bool,
) -> Path:
    """Plot two quantities in time on a left and a right y-axis and save the figure.

    ``series`` contains (legend label, marker style, readings), where a reading is
    (time, left, right), optionally followed by the left error and the right
    error. NaN errors are not drawn. ``axes`` contains the
    (label, color, ticks) of the left and right axis. Both axes need equally many
    ticks, so that the gridlines match.
    """
    use_tcm_poster_style()
    fig, ax_left = plt.subplots(figsize=(8, 5))
    ax_right = ax_left.twinx()

    # Leave out series without readings, such as a test run that was not done
    series = [entry for entry in series if entry[2]]

    # Plot all series on both axes, and color each y-axis like its data
    for column, (ax, (label, color, ticks)) in enumerate(
            zip((ax_left, ax_right), axes), start=1):
        for _, style, readings in series:
            ax.plot([reading[0] for reading in readings],
                    [reading[column] for reading in readings], color=color, **style)
            # Error bars, if the readings contain an error for this quantity
            error_column = column + 2
            if len(readings[0]) > error_column:
                ax.errorbar([reading[0] for reading in readings],
                            [reading[column] for reading in readings],
                            yerr=[reading[error_column] for reading in readings],
                            fmt="none", ecolor=color, elinewidth=1.5, capsize=4)
        ax.set_ylabel(label, color=color)
        ax.tick_params(axis="y", labelcolor=color)
        ax.set_yticks(ticks)
        ax.set_ylim(ticks[0], ticks[-1])

    # Clock time on the x-axis, with the date in the label. Show at least six
    # minutes, so short experiments also get ticks at whole minutes
    times = [reading[0] for _, _, readings in series for reading in readings]
    duration = max(times) - min(times)
    margin = max(0.05 * duration, (timedelta(minutes=6) - duration) / 2)
    ax_left.set_xlim(min(times) - margin, max(times) + margin)
    ax_left.xaxis.set_major_locator(AutoDateLocator(maxticks=7))
    ax_left.xaxis.set_major_formatter(DateFormatter("%H:%M"))
    ax_left.set_xlabel(f"Time on {min(times):%Y-%m-%d}")
    ax_left.set_title(title)
    set_grid(ax_left)

    # loc="best" only avoids data on its own axes, so add the left data to the right
    # axes as invisible lines, rescaled to the same position in the figure
    left_ticks, right_ticks = axes[0][2], axes[1][2]
    scale = (right_ticks[-1] - right_ticks[0]) / \
        (left_ticks[-1] - left_ticks[0])
    for _, _, readings in series:
        ax_right.plot(
            [reading[0] for reading in readings],
            [right_ticks[0] + (reading[1] - left_ticks[0]) * scale
             for reading in readings],
            linestyle="none", marker="none")

    # The legend only explains the markers, as the axis colors show the quantity
    ax_right.legend(
        handles=[Line2D([], [], color="#444444", label=label, **style)
                 for label, style, _ in series],
        loc="best")
    fig.tight_layout()

    # Save and/or show the figure
    fig.savefig(plot_path)
    print(f"Plot saved to {plot_path}")
    if show:
        plt.show()
    else:
        plt.close(fig)
    return plot_path


def plot_temperature_humidity(
    experiment_dir: Path,
    *,
    show: bool = False,
) -> Path:
    """Plot temperature (left axis) and relative humidity (right axis) in time.

    Combines the reading before each (test) run (``temperature_humidity.csv``) with
    the start and finish readings in ``metadata.json``, each with their own marker.
    Saves ``temperature_humidity.pdf`` in ``experiment_dir``.
    """
    experiment_dir = Path(experiment_dir)

    # --------------------------------------------------------------------------
    # 1) Load the readings
    # --------------------------------------------------------------------------
    run_readings, test_readings = _read_run_csvs(
        experiment_dir, "temperature_humidity.csv",
        ["temperature_degC", "relative_humidity_percent"])

    # Start and finish readings; unavailable values are null in the JSON file
    with (experiment_dir / "metadata.json").open(encoding="utf-8") as file:
        runtime = json.load(file)["runtime"]
    if runtime["status"] != "completed":
        raise ValueError(
            f"The experiment in {experiment_dir} has status '{runtime['status']}', so "
            "metadata.json has no finish readings. Select a completed experiment.")

    # NOTE: experiments before 3 December 2026 took the start reading just before
    # the first run instead of at time.start, so there this point is too early
    meta_readings = []
    for moment in ("start", "finish"):
        temperature = runtime["measurements"]["temperature"][moment]
        humidity = runtime["measurements"]["humidity"][moment]
        meta_readings.append((
            datetime.strptime(runtime["time"][moment], TIMESTAMP_FORMAT),
            float("nan") if temperature is None else temperature,
            float("nan") if humidity is None else humidity,
        ))

    series = [
        ("Before each run", RUN_STYLE, run_readings),
        ("Before test run", TEST_RUN_STYLE, test_readings),
        ("Start/finish", START_FINISH_STYLE, meta_readings),
    ]

    # --------------------------------------------------------------------------
    # 2) Choose the y-axis ranges
    # --------------------------------------------------------------------------
    # Both axes get the same span, so one degree is as high as one percent and the
    # gridlines match. Round outwards to whole degrees and percents (or to the tick
    # step, if larger); the largest range sets the span. Use the smallest tick step
    # that does not give too many ticks
    all_values = [_available_values(series, column) for column in (1, 2)]
    for step in TICK_STEPS:
        rounding = max(step, 1)
        bottoms = [math.floor(min(values) / rounding) * rounding
                   for values in all_values]
        tops = [math.ceil(max(values) / rounding) * rounding
                for values in all_values]
        span = max(rounding, tops[0] - bottoms[0], tops[1] - bottoms[1])
        nr_intervals = round(span / step)
        if nr_intervals <= MAX_TICK_INTERVALS:
            break

    # Center the smaller range in the span, in whole rounding steps
    ticks = []
    for bottom, top in zip(bottoms, tops):
        bottom -= (span - (top - bottom)) // (2 * rounding) * rounding
        ticks.append([bottom + i * step for i in range(nr_intervals + 1)])

    # --------------------------------------------------------------------------
    # 3) Plot both quantities
    # --------------------------------------------------------------------------
    return _plot_two_quantities(
        series,
        [("Temperature (°C)", get_color(0), ticks[0]),
         ("Relative humidity (%)", get_color(2), ticks[1])],
        "Temperature and humidity",
        experiment_dir / "temperature_humidity.pdf", show)


def plot_film_height_contact_angle(
    experiment_dir: Path,
    *,
    show: bool = False,
) -> Path | None:
    """Plot film height (left axis) and contact angle (right axis) in time.

    Uses ``film_measurement.csv`` of each run, and of the test run if there is one.
    The error bars are the film-height and contact-angle errors over the picture
    burst; older measurements without a contact-angle error have none.
    Saves ``film_height_contact_angle.pdf`` in ``experiment_dir``, or returns None
    without a figure when there is no successful film measurement.
    """
    experiment_dir = Path(experiment_dir)

    # --------------------------------------------------------------------------
    # 1) Load the measurements
    # --------------------------------------------------------------------------
    run_readings, test_readings = _read_run_csvs(
        experiment_dir, "film_measurement.csv",
        ["film_height_mm", "contact_angle_deg", "film_height_error_mm",
         "contact_angle_error_deg"])
    if all(math.isnan(height) and math.isnan(angle)
           for _, height, angle, *_ in run_readings + test_readings):
        print(f"No successful film measurements in {experiment_dir}, "
              "skipping the film height and contact angle plot.")
        return None

    series = [
        ("Before each run", RUN_STYLE, run_readings),
        ("Before test run", TEST_RUN_STYLE, test_readings),
    ]

    # --------------------------------------------------------------------------
    # 2) Choose the y-axis ranges
    # --------------------------------------------------------------------------
    # The quantities have unrelated units, so each axis gets its own tick step. The
    # minimum steps (mm, degrees) avoid zooming in on negligible differences
    axis_ranges = []
    for column, min_step in ((1, 0.01), (2, 0.5)):
        values = _available_values(series, column)
        # Make room for the error bars (errors are in column + 2)
        values += [reading[column] + sign * reading[column + 2]
                   for reading in run_readings + test_readings
                   for sign in (-1, 1)
                   if not math.isnan(reading[column] + reading[column + 2])]
        for step in TICK_STEPS:
            # Round the range outwards to a whole number of tick steps
            first = math.floor(min(values) / step)
            last = math.ceil(max(values) / step)
            if step >= min_step and last - first <= MAX_TICK_INTERVALS:
                break
        axis_ranges.append((step, first, last))

    # Use equally many ticks (at least 5) on both axes, so the gridlines match, and
    # center the range with fewer steps
    nr_intervals = max(4, *(last - first for _, first, last in axis_ranges))
    ticks = []
    for step, first, last in axis_ranges:
        first -= (nr_intervals - (last - first)) // 2
        ticks.append([(first + i) * step for i in range(nr_intervals + 1)])

    # --------------------------------------------------------------------------
    # 3) Plot both quantities
    # --------------------------------------------------------------------------
    return _plot_two_quantities(
        series,
        [("Film height (mm)", get_color(3), ticks[0]),
         ("Contact angle (°)", get_color(4), ticks[1])],
        "Film height and contact angle",
        experiment_dir / "film_height_contact_angle.pdf", show)


if __name__ == "__main__":
    EXPERIMENT_DIR = Path(
        r"/Users/tommieverouden/Developer/twente-cough-machine/control/test_data/261202_154026_test_ops_spraytec")

    # Make both summary plots, saved in the experiment folder
    plot_temperature_humidity(EXPERIMENT_DIR, show=True)
    plot_film_height_contact_angle(EXPERIMENT_DIR, show=True)
