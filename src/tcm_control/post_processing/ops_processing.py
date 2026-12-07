"""Plot OPS size distributions and counts in time from recorded ops CSV files."""

import csv
import math
import re
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
from matplotlib.ticker import FixedLocator, FixedFormatter, LogLocator, MaxNLocator, NullFormatter
from matplotlib.markers import TICKUP
from matplotlib.colors import to_rgb

from tcm_control.devices.ops import DO_NOT_TRUST_ABOVE_UM
from tcm_utils.plot_style import plot_binned_area, raise_axis_frame, set_grid, use_tcm_poster_style
from tcm_utils.scientific_cmaps import get_color

BIN_COLUMNS = [f"bin_{i}_count" for i in range(1, 17)]
# Counted but not sized by the OPS: every particle above the last bin edge (10 um)
OVERSIZE_COLUMN = "above_bin_16_count"


def format_ops_name(name: str) -> str:
    """Turn an OPS name or file prefix like ``OPS1`` or ``ops1`` into ``OPS 1``."""
    return re.sub(r"^ops(\d+)$", r"OPS \1", name, flags=re.IGNORECASE)


def read_bin_counts(ops_csv: Path) -> tuple[np.ndarray, float, int]:
    """Return the per-bin counts and the oversize count, both summed over all
    samples, and the sample count."""
    with Path(ops_csv).open(newline="") as file:
        rows = list(csv.DictReader(file))
    if not rows:
        raise ValueError(f"No OPS samples in {ops_csv}")
    counts = np.array(
        [[float(row[column]) for column in BIN_COLUMNS] for row in rows])
    oversize = sum(float(row[OVERSIZE_COLUMN]) for row in rows)
    return counts.sum(axis=0), oversize, len(rows)


def warn_bins_above(counts, bin_boundaries_um, max_counts: float) -> list[int]:
    """Print a warning listing bins (1-based) with more than ``max_counts`` counts."""
    flagged = [i + 1 for i, count in enumerate(counts) if count > max_counts]
    if flagged:
        details = ", ".join(
            f"bin {i} ({bin_boundaries_um[i - 1]:g}-{bin_boundaries_um[i]:g} um): {counts[i - 1]:g}"
            for i in flagged)
        print(
            f"WARNING: OPS bins with more than {max_counts:g} counts: {details}")
    return flagged


def plot_accumulated_ops_size_distribution(
    ops_csv: Path,
    bin_boundaries_um,
    *,
    output_path: Path | None = None,
    show: bool = False,
    title: str | None = None,
    warn_above_counts: float | None = None,
) -> Path | None:
    """Plot the counts per size bin accumulated over all samples in ``ops_csv``.

    The particles above the last bin edge are shown as a single bar in a thin
    subplot on the right, since the OPS counts them without sizing them.
    Saves a figure to ``output_path`` when given and shows it when ``show`` is true.
    ``warn_above_counts`` prints a warning for bins exceeding that many counts.
    """
    counts, oversize, n_samples = read_bin_counts(ops_csv)
    if len(bin_boundaries_um) != len(counts) + 1:
        raise ValueError("Expected 17 OPS bin boundaries.")
    if warn_above_counts is not None:
        warn_bins_above(counts, bin_boundaries_um, warn_above_counts)

    # ------------------------------------------------------------------
    # 1. Figure with the sized bins on the left and the oversize bar on the right
    # ------------------------------------------------------------------
    use_tcm_poster_style()
    fig, (ax, ax_over) = plt.subplots(
        1, 2, sharey=True, gridspec_kw={"width_ratios": [12, 1]})
    color = get_color(2)
    edges = [float(edge) for edge in bin_boundaries_um]

    # ------------------------------------------------------------------
    # 2. Left: sized bins on a logarithmic diameter axis
    # ------------------------------------------------------------------
    plot_binned_area(ax, edges, counts, x_mode="edges", color=color)
    ax.set_xscale("log")
    # Fix the automatic x-limits, so the untrusted area can run to the right edge
    x_lo, x_hi = ax.get_xlim()
    if DO_NOT_TRUST_ABOVE_UM < edges[-1]:
        ax.axvspan(DO_NOT_TRUST_ABOVE_UM, x_hi, color="lightgrey",
                   alpha=0.5, linewidth=0, zorder=1)
    ax.set_xlim(x_lo, x_hi)
    ax.set_ylabel(f"Accumulated counts ({n_samples} s)")
    ax.set_title(title or
                 f"{format_ops_name(ops_csv.stem)} size distribution")
    # Integer counts in scientific notation (offset ×10^n above the axis)
    ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    ax.ticklabel_format(axis="y", style="sci", scilimits=(0, 0),
                        useMathText=True)
    # Default logarithmic ticks (outward, black): labelled decades plus the outer
    # bin edges, and the unlabelled minor ticks
    lo, hi = edges[0], edges[-1]
    decades = [10.0 ** k for k in range(math.ceil(math.log10(lo)),
                                        math.floor(math.log10(hi)) + 1)]
    major = sorted({lo, hi, *decades})
    ax.xaxis.set_major_locator(FixedLocator(major))
    ax.xaxis.set_major_formatter(
        FixedFormatter([f"{tick:g}" for tick in major]))
    ax.xaxis.set_minor_locator(LogLocator(base=10, subs="auto", numticks=20))
    ax.xaxis.set_minor_formatter(NullFormatter())
    ax.tick_params(axis="x", which="minor", bottom=True)
    raise_axis_frame(ax)
    # All bin edges as inward ticks, in the bin fill colour and behind the bins so
    # they only show where a bin has zero counts
    fill_rgb = np.array(to_rgb(color)) * 0.25 + 0.75
    ax.plot(edges, np.zeros(len(edges)), linestyle="none", marker=TICKUP,
            markersize=6, markeredgewidth=2, color=fill_rgb, clip_on=False,
            transform=ax.get_xaxis_transform(), zorder=2)

    # ------------------------------------------------------------------
    # 3. Right: one bar with all particles above the last bin edge, fully grey
    #    because it lies above DO_NOT_TRUST_ABOVE_UM as well
    # ------------------------------------------------------------------
    ax_over.axvspan(0, 1, color="lightgrey", alpha=0.5, linewidth=0, zorder=1)
    plot_binned_area(ax_over, [0.2, 0.8], [oversize], x_mode="edges",
                     color=color)
    ax_over.set_xlim(0, 1)
    # No tick marks; a single label that holds the unit for both subplots, padded
    # by the left tick length so it lines up with the left tick labels
    ax_over.set_xticks([0.5], [f"> {edges[-1]:g} μm"])
    ax_over.tick_params(axis="both", which="both", length=0)
    ax_over.tick_params(axis="x", pad=plt.rcParams["xtick.major.size"]
                        + plt.rcParams["xtick.major.pad"])
    raise_axis_frame(ax_over)

    # Style the grids last, once all y-ticks exist, so every gridline is dotted
    set_grid(ax)
    set_grid(ax_over)
    fig.tight_layout(w_pad=0.3)

    saved_path = None
    if output_path is not None:
        saved_path = Path(output_path)
        fig.savefig(saved_path)
        print(f"Plot saved to {saved_path}")
    if show:
        plt.show()
    else:
        plt.close(fig)
    return saved_path


def plot_ops_counts_in_time(
    ops_csvs: Path | list[Path],
    *,
    output_dir: Path | None = None,
    show: bool = False,
    title: str | None = None,
) -> Path | None:
    """Plot the total count over all bins in time for one or multiple OPS files.

    The files must contain ``time_since_trigger_s``, like the ``ops<N>.csv`` files
    in the run folders. Saves ``ops_counts_in_time.pdf`` in ``output_dir`` when
    given and shows the figure when ``show`` is true.
    """
    # Allow a single file as well as a list of files
    if isinstance(ops_csvs, (str, Path)):
        ops_csvs = [ops_csvs]

    use_tcm_poster_style()
    fig, ax = plt.subplots(figsize=(10, 6))

    # Plot one line per OPS file; colors start at 2, as in the size distribution
    # plot, because color 1 is too pale for a line
    for i, ops_csv in enumerate(map(Path, ops_csvs)):
        with ops_csv.open(newline="") as file:
            rows = list(csv.DictReader(file))
        if not rows:
            raise ValueError(f"No OPS samples in {ops_csv}")
        if "time_since_trigger_s" not in rows[0]:
            raise ValueError(
                f"No 'time_since_trigger_s' column in {ops_csv}. "
                "Use an ops<N>.csv file from a run folder.")

        # Sum the counts of all bins for every sample
        time_s = [float(row["time_since_trigger_s"]) for row in rows]
        total_counts = [sum(float(row[column]) for column in BIN_COLUMNS)
                        for row in rows]
        ax.plot(time_s, total_counts, linestyle="-", marker="o", linewidth=2,
                color=get_color(i + 2), label=ops_csv.stem)

    # Valve opening: t = 0 is the trigger, as in pressure_and_valve_in_time.pdf
    ax.axvline(0, color="#000000", linestyle="--", linewidth=2)

    # Style the axes; start at zero counts so the files compare fairly
    ax.set_ylim(bottom=0)
    ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    ax.set_xlabel("Time since trigger (s)")
    ax.set_ylabel("Total counts per sample")
    ax.set_title(title or "OPS counts in time")
    set_grid(ax)
    ax.legend()
    fig.tight_layout()

    # Save and/or show the figure
    saved_path = None
    if output_dir is not None:
        saved_path = Path(output_dir) / "ops_counts_in_time.pdf"
        fig.savefig(saved_path)
        print(f"Plot saved to {saved_path}")
    if show:
        plt.show()
    else:
        plt.close(fig)
    return saved_path


if __name__ == "__main__":
    OPS_FILE1 = Path(
        r"/Users/tommieverouden/Developer/twente-cough-machine/control/test_data/261202_154026_test_ops_spraytec/run1/ops1.csv")
    OPS_FILE2 = Path(
        r"/Users/tommieverouden/Developer/twente-cough-machine/control/test_data/261202_154026_test_ops_spraytec/run1/ops2.csv")
    BIN_BOUNDARIES_UM = [
        0.300, 0.374, 0.465, 0.579, 0.721, 0.897, 1.117, 1.391,
        1.732, 2.156, 2.685, 3.343, 4.162, 5.182, 6.451, 8.031, 10.000,
    ]

    # Plot the total counts of both OPS units in time, saved in the run folder
    plot_ops_counts_in_time([OPS_FILE1, OPS_FILE2],
                            output_dir=OPS_FILE1.parent, show=True)
