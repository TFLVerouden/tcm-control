"""Plot OPS size distributions and counts in time from recorded ops CSV files.

Each run folder holds the OPS data in its ``ops`` subfolder (``ops<N>.csv`` and
``ops<N>_accumulated.pdf``). The CSV files hold the counts per bin of the OPS's PSL
calibration; the plots put them on the refractive-index-corrected bin edges of
each unit (``corrected_bin_boundaries_um`` in the OPS metadata).

After the experiment, ``plot_experiment_size_distributions`` compares all OPS
units with the Spraytec in ``size_distributions.pdf`` in each run folder, ``plot_experiment_ops_counts`` plots the counts in time of all runs
in ``ops_counts_all_runs.pdf`` in the experiment folder, and
``plot_experiment_ops_size_distributions`` the counts per bin of all OPS units and
runs in ``ops_size_distributions_all_runs.pdf`` (and ``_log.pdf``, on a logarithmic
y-axis).
"""

import csv
import json
import math
import re
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
from matplotlib.ticker import (FixedLocator, FixedFormatter, FuncFormatter, LogLocator,
                               MaxNLocator, NullFormatter)
from matplotlib.markers import TICKUP
from matplotlib.colors import to_rgb
from matplotlib.lines import Line2D
from matplotlib.offsetbox import AnnotationBbox
from matplotlib.patches import Patch
from natsort import natsorted

from tcm_control.devices.ops import (
    DEFAULT_SHAPE_CORRECTION_FACTOR, DO_NOT_TRUST_ABOVE_UM, lookup_corrected_edges)
from tcm_control.post_processing.spraytec_processing import (
    DISTRIBUTION_COLORS as SPRAYTEC_DISTRIBUTION_COLORS,
    MAX_RUNS_IN_COLOUR,
    OVERLAY_LINE_ALPHA,
    decade_above,
    in_time_range,
    read_processing_settings,
    read_spraytec_averages,
    time_range_text,
)
from tcm_utils.file_dialogs import pick_folder
from tcm_utils.io_utils import make_minimal_progress_bar, open_with_retry
from tcm_utils.plot_style import (
    plot_binned_area, raise_axis_frame, set_grid, set_title_with_subtitle,
    use_tcm_poster_style)
from tcm_utils.scientific_cmaps import get_color

# Default processing settings. An experiment can set its own in
# [devices.ops.processing] of the config: these are read from the configuration in
# metadata.json, and scripts/reprocess_experiment.py can change them afterwards
DEFAULT_OPS_PROCESSING = {
    # Only samples that end in this time range, in seconds relative to the trigger,
    # are counted in the size distributions (None: no limit)
    "time_range_start_s": None,
    "time_range_end_s": None,
    # Sizes above the bin edge closest to this value are greyed out
    "do_not_trust_above_um": DO_NOT_TRUST_ABOVE_UM,
}

BIN_COLUMNS = [f"bin_{i}_count" for i in range(1, 17)]
# Counted but not sized by the OPS: every particle above the last bin edge (10 um)
OVERSIZE_COLUMN = "above_bin_16_count"

# Subfolder of each run folder (and of the experiment folder) with the OPS data
OPS_DIRNAME = "ops"

# Colour of the Spraytec in the comparison plot: the colour of its number
# distributions in the Spraytec plots
SPRAYTEC_COLOR = SPRAYTEC_DISTRIBUTION_COLORS[1]

# The log-scale comparison plots show this many decades below their highest bin.
# Fewer than the Spraytec's own log plots (LOG_DISTRIBUTION_DECADES in
# spraytec_processing.py): within the OPS range (0.3-10 µm) there is no d^3 tail
# of large droplets that needs the extra decades
LOG_DISTRIBUTION_DECADES = 4

# The y-axis of the comparison plot runs to this factor times the highest bin, so
# that the legend fits above the distributions
LEGEND_HEADROOM = 1.6
# The same on a logarithmic y-axis: one decade above the power of ten at or above
# the highest bin (a power of ten, so the axis runs from decade to decade)
LOG_LEGEND_HEADROOM = 10.0

# A decade is not labelled on the diameter axis when it lies within this factor
# of an outer labelled tick, so the labels do not overlap
DECADE_LABEL_CLEARANCE = 1.5


def ops_color(name: str) -> str:
    """Colour of an OPS in every plot, from its number in a name or file stem like
    ``OPS2``, ``ops2`` or ``ops2_zero``: OPS<N> gets categorical colour N + 1
    (colour 1 is too pale for lines)."""
    match = re.search(r"ops(\d+)", name, flags=re.IGNORECASE)
    return get_color(int(match.group(1)) + 1 if match else 2)


def format_ops_name(name: str) -> str:
    """Turn an OPS name or file prefix like ``OPS1`` or ``ops1`` into ``OPS 1``."""
    return re.sub(r"^ops(\d+)$", r"OPS \1", name, flags=re.IGNORECASE)


def trust_limit_um(edges, do_not_trust_above_um: float) -> float:
    """The bin edge closest to ``do_not_trust_above_um`` on a logarithmic scale: the
    plots grey out the sizes above it."""
    return min(edges, key=lambda edge: abs(math.log(edge / do_not_trust_above_um)))


def read_ops_edges(metadata: dict) -> dict[str, np.ndarray]:
    """Return the corrected bin edges of every OPS in an experiment's metadata, by
    file prefix (``ops1``, ``ops2``, ...).

    Experiments recorded before the corrected edges were stored in the metadata
    get them from the lookup table, by serial number and refractive index, with
    a spherical shape factor. Without a matching table, the PSL edges are used.
    """
    edges_per_ops = {}
    for name, ops in metadata["runtime"]["devices"].get("ops", {}).items():
        settings = ops["settings"]
        edges = settings.get("corrected_bin_boundaries_um")
        if edges is None:
            edges = lookup_corrected_edges(
                ops["serial_number"], settings["bin_boundaries_um"],
                settings["refractive_index_real"], settings["refractive_index_imaginary"],
                DEFAULT_SHAPE_CORRECTION_FACTOR)
        if edges is None:
            print(f"WARNING: No corrected bin edges for {name} (serial number "
                  f"{ops['serial_number']}) in the metadata or the lookup table, so "
                  "its PSL bin edges are used in the plots.")
            edges = settings["bin_boundaries_um"]
        edges_per_ops[name.lower()] = np.array(edges, dtype=float)
    return edges_per_ops


def style_diameter_axis(ax, edge_sets, do_not_trust_above_um: float) -> None:
    """Log diameter axis over the bins of one or more OPS units (one list of edges
    per unit): grey above the bin edge closest to ``do_not_trust_above_um`` (the
    lowest of the units) up to the right edge, and ticks at 1-9 times each power
    of ten, of which the outermost ones on the axis and the decades are labelled."""
    # x-limits from the OPS bins with the usual margin, so that other data (the
    # Spraytec bins) does not change them
    ax.set_xscale("log")
    lo = min(edges[0] for edges in edge_sets)
    hi = max(edges[-1] for edges in edge_sets)
    margin = (hi / lo) ** plt.rcParams["axes.xmargin"]
    ax.set_xlim(lo / margin, hi * margin)
    trust_limit = min(trust_limit_um(edges, do_not_trust_above_um)
                      for edges in edge_sets)
    if trust_limit < hi:
        ax.axvspan(trust_limit, hi * margin, color="lightgrey",
                   alpha=0.5, linewidth=0, zorder=1)
    # Outward black ticks at 1-9 times each power of ten. Labelled: the outermost
    # ticks within the axis limits (e.g. 0.3 and 10), and the decades between
    # them, except those close to an outer label
    x_min, x_max = ax.get_xlim()
    ticks = [float(f"{m}e{k}")
             for k in range(math.floor(math.log10(x_min)), math.ceil(math.log10(x_max)) + 1)
             for m in range(1, 10)]
    ticks = [tick for tick in ticks if x_min <= tick <= x_max]
    first, last = ticks[0], ticks[-1]
    decades = [tick for tick in ticks if math.log10(tick).is_integer()
               and tick / first > DECADE_LABEL_CLEARANCE
               and last / tick > DECADE_LABEL_CLEARANCE]
    major = sorted({first, last, *decades})
    ax.xaxis.set_major_locator(FixedLocator(major))
    ax.xaxis.set_major_formatter(
        FixedFormatter([f"{tick:g}" for tick in major]))
    ax.xaxis.set_minor_locator(LogLocator(base=10, subs="auto", numticks=20))
    ax.xaxis.set_minor_formatter(NullFormatter())
    ax.tick_params(axis="x", which="minor", bottom=True)


def style_oversize_axis(ax_over, upper_edge_um: float) -> None:
    """Thin side panel for the particles above the last OPS bin edge: fully grey
    (it lies above the trusted sizes as well), x from 0 to 1, and a single
    x-label that holds the unit for the whole figure."""
    ax_over.axvspan(0, 1, color="lightgrey", alpha=0.5, linewidth=0, zorder=1)
    ax_over.set_xlim(0, 1)
    # No tick marks; the label is padded by the main tick length so it lines up
    # with the tick labels of the diameter axis
    ax_over.set_xticks([0.5], [f">{upper_edge_um:g} μm"])
    ax_over.tick_params(axis="x", length=0,
                        pad=plt.rcParams["xtick.major.size"]
                        + plt.rcParams["xtick.major.pad"])


def center_title_over_axes(ax, ax_over) -> None:
    """Move the title of ``ax`` to the middle of both subplots, after the layout
    is final (the title keeps its usual distance above ``ax``)."""
    left, right = ax.get_position(), ax_over.get_position()
    middle = (left.x0 + right.x1) / 2
    x = (middle - left.x0) / left.width
    ax.title.set_x(x)
    # A subtitle from set_title_with_subtitle (a box at the top centre of ax)
    # moves along
    for artist in ax.artists:
        if isinstance(artist, AnnotationBbox) and tuple(artist.xy) == (0.5, 1):
            artist.xy = (x, 1)


def read_bin_counts(
    ops_csv: Path, processing: dict | None = None,
) -> tuple[np.ndarray, float, int]:
    """Return the per-bin counts and the oversize count, both summed over all
    samples, and the sample count.

    With ``processing`` (see DEFAULT_OPS_PROCESSING), only the samples in its time
    range are used; that needs an ``ops<N>.csv`` of a run, with the time since the
    trigger."""
    with open_with_retry(ops_csv, newline="") as file:
        rows = list(csv.DictReader(file))
    if not rows:
        raise ValueError(f"No OPS samples in {ops_csv}")
    if processing is not None:
        in_range = in_time_range(
            np.array([float(row["time_since_trigger_s"]) for row in rows]), processing)
        rows = [row for row, use in zip(rows, in_range) if use]
        if not rows:
            raise ValueError(
                f"No OPS samples in {ops_csv} {time_range_text(processing)}. Check the "
                "time range in [devices.ops.processing] (time_range_start_s and "
                "time_range_end_s), or set it in scripts/reprocess_experiment.py.")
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
    processing: dict | None = None,
    do_not_trust_above_um: float = DO_NOT_TRUST_ABOVE_UM,
) -> Path | None:
    """Plot the counts per size bin accumulated over all samples in ``ops_csv``
    (or those in the time range of ``processing``, see ``read_bin_counts``), on the
    bin edges ``bin_boundaries_um`` (the corrected edges of the OPS).

    The particles above the last bin edge are shown as a single bar in a thin
    subplot on the right, since the OPS counts them without sizing them.
    Saves a figure to ``output_path`` when given and shows it when ``show`` is true.
    ``warn_above_counts`` prints a warning for bins exceeding that many counts.
    The sizes above ``do_not_trust_above_um`` are greyed out.
    """
    counts, oversize, n_samples = read_bin_counts(ops_csv, processing)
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
    color = ops_color(ops_csv.stem)
    edges = [float(edge) for edge in bin_boundaries_um]

    # ------------------------------------------------------------------
    # 2. Left: sized bins on a logarithmic diameter axis
    # ------------------------------------------------------------------
    plot_binned_area(ax, edges, counts, x_mode="edges", color=color)
    style_diameter_axis(ax, [edges], do_not_trust_above_um)
    ax.set_ylabel(f"Accumulated counts ({n_samples} s)")
    # Title above the left subplot, centred over both after the layout (below)
    title = title or f"{format_ops_name(ops_csv.stem)} size distribution"
    if processing is not None and time_range_text(processing):
        set_title_with_subtitle(ax, title, f"Samples {time_range_text(processing)}")
    else:
        ax.set_title(title)
    # Integer counts in scientific notation (offset ×10^n above the axis); an
    # empty measurement gets a fixed 0-5 range instead of matplotlib's -0.05-0.05
    if not counts.any() and oversize == 0:
        ax.set_ylim(0, 5)
    ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    ax.ticklabel_format(axis="y", style="sci", scilimits=(0, 0),
                        useMathText=True)
    raise_axis_frame(ax)
    # All bin edges as inward ticks, in the bin fill colour and behind the bins so
    # they only show where a bin has zero counts
    fill_rgb = np.array(to_rgb(color)) * 0.25 + 0.75
    ax.plot(edges, np.zeros(len(edges)), linestyle="none", marker=TICKUP,
            markersize=6, markeredgewidth=2, color=fill_rgb, clip_on=False,
            transform=ax.get_xaxis_transform(), zorder=2)

    # ------------------------------------------------------------------
    # 3. Right: one bar with all particles above the last bin edge, on the
    #    same y-axis (without ticks)
    # ------------------------------------------------------------------
    plot_binned_area(ax_over, [0.2, 0.8], [oversize], x_mode="edges",
                     color=color)
    style_oversize_axis(ax_over, edges[-1])
    ax_over.tick_params(axis="y", which="both", length=0)
    raise_axis_frame(ax_over)

    # Style the grids last, once all y-ticks exist, so every gridline is dotted
    set_grid(ax)
    set_grid(ax_over)
    fig.tight_layout(w_pad=0.3)
    center_title_over_axes(ax, ax_over)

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


def read_counts_in_time(ops_csv: Path) -> tuple[np.ndarray, np.ndarray]:
    """Return the time since the trigger and the total count over all bins of
    every sample in an ``ops<N>.csv`` file from the ops folder of a run."""
    with open_with_retry(ops_csv, newline="") as file:
        rows = list(csv.DictReader(file))
    if not rows:
        raise ValueError(f"No OPS samples in {ops_csv}")
    if "time_since_trigger_s" not in rows[0]:
        raise ValueError(
            f"No 'time_since_trigger_s' column in {ops_csv}. "
            "Use an ops<N>.csv file from the ops folder of a run.")
    # Sum the counts of all bins for every sample
    time_s = np.array([float(row["time_since_trigger_s"]) for row in rows])
    total_counts = np.array([sum(float(row[column]) for column in BIN_COLUMNS)
                             for row in rows])
    return time_s, total_counts


def plot_ops_counts_in_time(
    ops_csvs: Path | list[Path],
    *,
    output_dir: Path | None = None,
    show: bool = False,
    title: str | None = None,
) -> Path | None:
    """Plot the total count over all bins in time for one or multiple OPS files.

    The files must contain ``time_since_trigger_s``, like the ``ops<N>.csv`` files
    in the ``ops`` folder of each run. Saves ``ops_counts_in_time.pdf`` in ``output_dir`` when
    given and shows the figure when ``show`` is true.
    """
    # Allow a single file as well as a list of files
    if isinstance(ops_csvs, (str, Path)):
        ops_csvs = [ops_csvs]

    use_tcm_poster_style()
    fig, ax = plt.subplots(figsize=(10, 6))

    # Plot one line per OPS file, in the colour of that OPS
    for i, ops_csv in enumerate(map(Path, ops_csvs)):
        time_s, total_counts = read_counts_in_time(ops_csv)
        ax.plot(time_s, total_counts, linestyle="-", marker="o", linewidth=2,
                color=ops_color(ops_csv.stem), label=format_ops_name(ops_csv.stem))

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


def size_distribution_curves(
    run_dir: Path,
    edges_per_ops: dict[str, np.ndarray],
    spraytec_average: dict | None = None,
    processing: dict | None = None,
) -> list[dict]:
    """Return the normalised number size distribution of each OPS of a run, on its
    bin edges in ``edges_per_ops`` (from ``read_ops_edges``), and of the Spraytec
    when ``spraytec_average`` is given (one entry of ``read_spraytec_averages``).
    The time range in ``processing`` only limits the OPS samples: the Spraytec
    average is made by the Spraytec software.

    Each distribution is normalised by its own number of particles within the OPS
    range (the outer edges of all units) and divided by the logarithmic bin width, dN/(N dlog10 D), so
    that the different bins of the OPS and Spraytec compare directly. Only the
    Spraytec bins with their geometric centre in the OPS range are used. Each
    curve also holds the particles above the OPS range as a percentage of those
    within it.
    """
    run_dir = Path(run_dir)
    lo = min(edges[0] for edges in edges_per_ops.values())
    hi = max(edges[-1] for edges in edges_per_ops.values())

    # ------------------------------------------------------------------
    # 1. Normalised distribution and oversize share of each OPS
    # ------------------------------------------------------------------
    # Every curve: label, bin edges, dN/(N dlogD) per bin, oversize share (%), colour
    curves = []
    ops_csvs = natsorted(path for path in (run_dir / OPS_DIRNAME).glob("ops*.csv")
                         if re.fullmatch(r"ops\d+", path.stem))
    for ops_csv in ops_csvs:
        counts, oversize, _ = read_bin_counts(ops_csv, processing)
        edges = edges_per_ops[ops_csv.stem]
        total = counts.sum()
        if total == 0:
            print(f"WARNING: {ops_csv} has no counts within the OPS range, so it is "
                  "left out of the size distribution comparison.")
            continue
        curves.append({"label": format_ops_name(ops_csv.stem), "edges": edges,
                       "density": counts / total / np.diff(np.log10(edges)),
                       "oversize_percent": 100 * oversize / total,
                       "color": ops_color(ops_csv.stem), "kind": "ops"})

    # ------------------------------------------------------------------
    # 2. The same for the Spraytec, limited to the OPS range
    # ------------------------------------------------------------------
    if spraytec_average is not None:
        st_edges = spraytec_average["bin_edges_um"]
        st_number = spraytec_average["distributions"]["nr"]
        centres = np.sqrt(st_edges[:-1] * st_edges[1:])
        inside = np.flatnonzero((centres >= lo) & (centres <= hi))
        total = st_number[inside].sum()
        # With only large droplets, there is nothing to normalise by or compare
        if total == 0:
            print(f"WARNING: The Spraytec average of {run_dir.name} has no particles "
                  "within the OPS range, so it is left out of the size distribution "
                  "comparison.")
            return curves
        st_edges_inside = st_edges[inside[0]:inside[-1] + 2]
        curves.append({"label": "Spraytec",
                       "edges": st_edges_inside,
                       "density": st_number[inside] / total
                       / np.diff(np.log10(st_edges_inside)),
                       "oversize_percent": 100 * st_number[centres > hi].sum() / total,
                       "color": SPRAYTEC_COLOR, "kind": "spraytec"})
    return curves


def plot_size_distribution_curves(
    curves: list[dict],
    edges_per_ops: dict[str, np.ndarray],
    title: str,
    *,
    subtitle: str | None = None,
    output_path: Path | None = None,
    show: bool = False,
    log_y: bool = False,
    do_not_trust_above_um: float = DO_NOT_TRUST_ABOVE_UM,
) -> Path | None:
    """Plot curves from ``size_distribution_curves`` (or their medians) together:
    the distributions on the left, and a thin panel on the right with one bar per
    instrument for the particles above the OPS range. With ``log_y``, the
    distributions have a logarithmic y-axis too, from LOG_DISTRIBUTION_DECADES
    below the power of ten at or above the highest bin to one decade above it.
    The diameter axis spans the bin edges of all OPS units in ``edges_per_ops``."""
    edge_sets = list(edges_per_ops.values())
    lo = min(edges[0] for edges in edge_sets)
    hi = max(edges[-1] for edges in edge_sets)

    # ------------------------------------------------------------------
    # 1. Left: the distributions on the logarithmic diameter axis, as filled
    #    areas without a white underlay, so overlapping ones stay visible
    # ------------------------------------------------------------------
    use_tcm_poster_style()
    fig, (ax, ax_over) = plt.subplots(
        1, 2, gridspec_kw={"width_ratios": [12, 2]})
    # Set the log scale first, so the filled areas reach down to the axis
    y_max = max(curve["density"].max() for curve in curves)
    if log_y:
        # From one power of ten to another: LOG_DISTRIBUTION_DECADES below the
        # power of ten at or above the highest bin, and one decade above it for
        # the legend
        ax.set_yscale("log")
        log_top = decade_above(y_max)
        ax.set_ylim(log_top * 10.0 ** -LOG_DISTRIBUTION_DECADES,
                    log_top * LOG_LEGEND_HEADROOM)
    handles = []
    for curve in curves:
        plot_binned_area(ax, curve["edges"], curve["density"], x_mode="edges",
                         color=curve["color"], white_underlay=False)
        handles.append(Patch(facecolor=(*to_rgb(curve["color"]), 0.25),
                             edgecolor=curve["color"], linewidth=2,
                             label=curve["label"]))
    style_diameter_axis(ax, edge_sets, do_not_trust_above_um)
    # Headroom above the highest bin, so the legend never covers the data
    if not log_y:
        ax.set_ylim(0, LEGEND_HEADROOM * y_max)
    ax.set_ylabel(r"$\mathrm{d}N\,/\,(N\,\mathrm{d}\log_{10}D)$")
    # Title above the left subplot, centred over both after the layout (below)
    if subtitle:
        set_title_with_subtitle(ax, title, subtitle)
    else:
        ax.set_title(title)
    ax.legend(handles=handles, loc="upper right")
    raise_axis_frame(ax)

    # ------------------------------------------------------------------
    # 2. Right: one bar per instrument with the particles above the OPS range,
    #    as a percentage of those within it, on its own logarithmic y-axis
    # ------------------------------------------------------------------
    # y-range from the decade below the smallest to the decade above the largest
    # share; only the decades are labelled
    shares = np.array([curve["oversize_percent"] for curve in curves])
    positive = shares[shares > 0] if (shares > 0).any() else np.array([0.1])
    bottom = 10.0 ** math.floor(math.log10(positive.min()))
    top = 10.0 ** (math.floor(math.log10(positive.max())) + 1)
    ax_over.set_yscale("log")
    ax_over.set_ylim(bottom, top)
    ax_over.yaxis.set_major_formatter(
        FuncFormatter(lambda value, _: f"{value:g}"))
    ax_over.yaxis.set_minor_formatter(NullFormatter())
    bar_edges = np.linspace(0.1, 0.9, len(curves) + 1)
    for i, curve in enumerate(curves):
        if curve["oversize_percent"] > 0:
            plot_binned_area(ax_over, bar_edges[i:i + 2],
                             [curve["oversize_percent"] - bottom], baseline=bottom,
                             x_mode="edges", color=curve["color"])
    style_oversize_axis(ax_over, hi)
    ax_over.yaxis.tick_right()
    ax_over.yaxis.set_label_position("right")
    ax_over.set_ylabel(f"Share of {lo:g}-{hi:g} μm count (%)")
    raise_axis_frame(ax_over)

    # Style the grids last, once all ticks exist, so every gridline is dotted
    set_grid(ax)
    set_grid(ax_over)
    fig.tight_layout(w_pad=1.0)
    center_title_over_axes(ax, ax_over)

    # Save and/or show the figure (the callers report the saved plots)
    saved_path = None
    if output_path is not None:
        saved_path = Path(output_path)
        fig.savefig(saved_path)
    if show:
        plt.show()
    else:
        plt.close(fig)
    return saved_path


def plot_size_distributions(
    run_dir: Path,
    edges_per_ops: dict[str, np.ndarray],
    *,
    spraytec_average: dict | None = None,
    output_path: Path | None = None,
    show: bool = False,
) -> Path | None:
    """Compare the number size distributions of all OPS units of a run with each
    other, and with the Spraytec when ``spraytec_average`` is given; see
    ``size_distribution_curves``."""
    curves = size_distribution_curves(
        run_dir, edges_per_ops, spraytec_average)
    if not curves:
        print(f"No OPS or Spraytec data to compare in {run_dir}.")
        return None
    run_label = re.sub(r"^run(\d+)$", r"run \1", Path(run_dir).name)
    saved_path = plot_size_distribution_curves(
        curves, edges_per_ops, f"Size distributions, {run_label}",
        output_path=output_path, show=show)
    if saved_path is not None:
        print(f"Plot saved to {saved_path}")
    return saved_path


def plot_experiment_size_distributions(
    experiment_dir: Path,
    *,
    averages_path: Path | None = None,
    show: bool = False,
) -> list[Path]:
    """Make ``size_distributions.pdf`` in every run folder with OPS data, and
    ``size_distributions_all_runs.pdf`` in the experiment folder with the median
    of each instrument over the runs.

    Reads the (corrected) OPS bin edges from ``metadata.json``. The Spraytec is included for the runs
    that ``process_spraytec_experiment`` stored in ``metadata.json``: their
    scatter-data averages are read from ``averages_path``, by default the
    ``*_averages.csv`` in the experiment's ``spraytec`` folder, and matched to the
    runs by their time stamp.
    """
    experiment_dir = Path(experiment_dir)

    # ------------------------------------------------------------------
    # 1. OPS bins and Spraytec runs from the metadata
    # ------------------------------------------------------------------
    with (experiment_dir / "metadata.json").open(encoding="utf-8") as file:
        metadata = json.load(file)
    edges_per_ops = read_ops_edges(metadata)
    processing = read_processing_settings(
        experiment_dir, "ops", DEFAULT_OPS_PROCESSING)
    range_text = time_range_text(processing)
    subtitle = f"OPS samples {range_text}" if range_text else None
    spraytec_runs = metadata["runtime"]["devices"].get(
        "spraytec", {}).get("runs", {})

    # ------------------------------------------------------------------
    # 2. The Spraytec's scatter-data average of each run
    # ------------------------------------------------------------------
    spraytec_averages = {}
    if not spraytec_runs and list(experiment_dir.glob("*/spraytec/*.csv")):
        # Spraytec exports in the run folders, but not processed into the metadata
        # (for example because the Spraytec processing failed)
        print("WARNING: This experiment has Spraytec exports, but metadata.json has "
              "no Spraytec runs, so the size distributions are plotted without the "
              "Spraytec. Run post_processing/spraytec_processing.py on this "
              "experiment folder first, then this again.")
    if spraytec_runs:
        if averages_path is None:
            found = list((experiment_dir / "spraytec").glob("*_averages.csv"))
            averages_path = found[0] if len(found) == 1 else None
        if averages_path is None:
            print("WARNING: No single *_averages.csv in the experiment's spraytec "
                  "folder, so the size distributions are plotted without the "
                  "Spraytec. Pass averages_path to include it.")
        else:
            by_time = {average["info"]["date_time"]: average
                       for average in read_spraytec_averages(Path(averages_path))}
            spraytec_averages = {
                name: by_time[run["scatter_average"]["date_time"]]
                for name, run in spraytec_runs.items()}

    # ------------------------------------------------------------------
    # 3. One comparison plot per run folder with OPS data
    # ------------------------------------------------------------------
    saved = []
    # Curves of all runs per instrument (label), for the medians below. Test runs
    # (a folder with "test" in its name) are left out of the medians
    curves_per_label: dict[str, list[dict]] = {}
    ops_dirs = natsorted(experiment_dir.glob(f"*/{OPS_DIRNAME}"))
    # One progress bar for all plots, instead of a line per plot: one step per run
    # folder, and one for the experiment folder (median of the runs)
    progress = make_minimal_progress_bar(
        total=len(ops_dirs) + 1, label="Saving size distributions",
        unit_label="folders")
    for ops_dir in ops_dirs:
        run_dir = ops_dir.parent
        curves = size_distribution_curves(
            run_dir, edges_per_ops, spraytec_averages.get(run_dir.name), processing)
        if not curves:
            # Printed above the bar, so it stays readable
            progress.write(f"No OPS or Spraytec data to compare in {run_dir}.")
            progress.update(1)
            continue
        run_label = re.sub(r"^run(\d+)$", r"run \1", run_dir.name)
        saved.append(plot_size_distribution_curves(
            curves, edges_per_ops, f"Size distributions, {run_label}",
            subtitle=subtitle, output_path=run_dir / "size_distributions.pdf", show=show,
            do_not_trust_above_um=processing["do_not_trust_above_um"]))
        if "test" not in run_dir.name:
            for curve in curves:
                curves_per_label.setdefault(curve["label"], []).append(curve)
        progress.update(1)

    # ------------------------------------------------------------------
    # 4. Median of each instrument over the runs, in the experiment folder
    # ------------------------------------------------------------------
    # The median per bin, like the Spraytec's median of the scatter-averaged
    # distributions (spraytec_processing.py); the medians are not normalised again.
    # The OPS units come first, as in the plots per run
    median_curves = []
    for label, runs in sorted(curves_per_label.items(),
                              key=lambda item: item[1][0]["kind"] == "spraytec"):
        median_curves.append({
            **runs[0],
            "label": f"{label} ({len(runs)} run{'s' if len(runs) > 1 else ''})",
            "density": np.median([curve["density"] for curve in runs], axis=0),
            "oversize_percent": float(np.median(
                [curve["oversize_percent"] for curve in runs]))})
    if median_curves:
        # On a linear and on a logarithmic y-axis
        for log_y, suffix in ((False, ""), (True, "_log")):
            saved.append(plot_size_distribution_curves(
                median_curves, edges_per_ops, "Size distributions, median of runs",
                subtitle=subtitle, output_path=experiment_dir / f"size_distributions_all_runs{suffix}.pdf",
                show=show, log_y=log_y,
                do_not_trust_above_um=processing["do_not_trust_above_um"]))
    progress.update(1)
    progress.close()
    print(f"{len(saved)} size distribution plots saved in {experiment_dir}")
    return saved


def plot_experiment_ops_counts(experiment_dir: Path, *, show: bool = False) -> Path | None:
    """Plot the total count per sample in time of all runs in
    ``ops_counts_all_runs.pdf`` in the experiment folder, one panel per OPS unit,
    with the median of the runs per time step.

    Like the Spraytec obscuration of all runs: with more than MAX_RUNS_IN_COLOUR
    runs, the runs are overlaid in one colour. Test runs (a folder with "test" in
    its name) are drawn but left out of the median.
    """
    experiment_dir = Path(experiment_dir)

    # ------------------------------------------------------------------
    # 1. Total counts in time of every run, per OPS unit
    # ------------------------------------------------------------------
    runs_per_ops: dict[str, list[dict]] = {}
    for ops_dir in natsorted(experiment_dir.glob(f"*/{OPS_DIRNAME}")):
        run_dir = ops_dir.parent
        # Only the ops<N>.csv files, not other CSVs in the folder
        for ops_csv in natsorted(ops_dir.glob("ops*.csv")):
            if not re.fullmatch(r"ops\d+", ops_csv.stem):
                continue
            time_s, total_counts = read_counts_in_time(ops_csv)
            runs_per_ops.setdefault(ops_csv.stem, []).append(
                {"name": run_dir.name, "time_s": time_s, "counts": total_counts})
    if not runs_per_ops:
        print(f"No OPS data in the run folders of {experiment_dir}.")
        return None

    # ------------------------------------------------------------------
    # 2. One panel per OPS unit, sharing the time axis
    # ------------------------------------------------------------------
    use_tcm_poster_style()
    fig, axes = plt.subplots(len(runs_per_ops), 1, sharex=True, squeeze=False,
                             figsize=(8, 1.5 + 3.5 * len(runs_per_ops)))
    axes = axes[:, 0]
    for ax, (ops_name, runs) in zip(axes, runs_per_ops.items()):
        color = ops_color(ops_name)

        # Runs: with many runs overlaid in one colour with one legend entry,
        # otherwise from light (first run) to the full OPS colour (last run)
        overlay = len(runs) > MAX_RUNS_IN_COLOUR
        if overlay:
            run_colors = [color] * len(runs)
        else:
            run_colors = [np.array(to_rgb(color)) * (1 - f) + f
                          for f in np.linspace(0.6, 0, len(runs))]
        for i, (run, run_color) in enumerate(zip(runs, run_colors)):
            label = re.sub(r"^run(\d+)$", r"Run \1", run["name"])
            if overlay:
                label = f"Individual runs ({len(runs)})" if i == 0 else "_nolegend_"
            ax.plot(run["time_s"], run["counts"], color=run_color, linewidth=1.5,
                    alpha=OVERLAY_LINE_ALPHA if overlay else 1, label=label)

        # Median per time step. The OPS samples once per second, at a different
        # fraction of a second in each run, so the samples are grouped by the
        # whole second in which they end; the median is drawn at their mean time
        median_runs = [run for run in runs if "test" not in run["name"]]
        if median_runs:
            times = np.concatenate([run["time_s"] for run in median_runs])
            counts = np.concatenate([run["counts"] for run in median_runs])
            steps = np.ceil(times)
            median_time = [times[steps == step].mean()
                           for step in np.unique(steps)]
            median_counts = [np.median(counts[steps == step])
                             for step in np.unique(steps)]
            # On top of the runs
            ax.plot(median_time, median_counts, color="#444444", linewidth=2.5,
                    zorder=3, label=f"Median ({len(median_runs)} run"
                    f"{'s' if len(median_runs) > 1 else ''})")

        # Valve opening: t = 0 is the trigger, as in ops_counts_in_time.pdf
        ax.axvline(0, color="#000000", linestyle="--", linewidth=2)

        # Start at zero counts, as in ops_counts_in_time.pdf, with room for the
        # legend at the top
        highest = max(np.nanmax(run["counts"]) for run in runs)
        ax.set_ylim(0, LEGEND_HEADROOM * highest if highest > 0 else 5)
        ax.yaxis.set_major_locator(MaxNLocator(integer=True))
        ax.set_ylabel(f"{format_ops_name(ops_name)}\ncounts per sample")
        set_grid(ax)
        legend = ax.legend(loc="upper center", ncol=3)
        if overlay:
            for line in legend.get_lines():
                line.set_alpha(1)

    axes[-1].set_xlabel("Time since trigger (s)")
    set_title_with_subtitle(axes[0], "OPS counts of all runs",
                            "Total over all bins; median of the runs per second")
    fig.align_ylabels(axes)
    fig.tight_layout()

    # ------------------------------------------------------------------
    # 3. Save and/or show the figure
    # ------------------------------------------------------------------
    saved_path = experiment_dir / "ops_counts_all_runs.pdf"
    fig.savefig(saved_path)
    print(f"Plot saved to {saved_path}")
    if show:
        plt.show()
    else:
        plt.close(fig)
    return saved_path

def plot_experiment_ops_size_distributions(experiment_dir: Path, *,
                                           show: bool = False) -> list[Path]:
    """Plot the counts per bin of all OPS units and all runs together in
    ``ops_size_distributions_all_runs.pdf`` in the experiment folder, on a linear
    y-axis, and in ``ops_size_distributions_all_runs_log.pdf`` on a logarithmic one.
    Returns the saved paths.

    Each run is a transparent area in the colour of its OPS, with the median per
    bin of the runs of each OPS as a line. The particles above the last bin edge
    are shown the same way in a thin panel on the right, one bar per OPS, on the
    same y-axis. The counts are summed over each run's ``ops<N>.csv`` and not
    normalised. Test runs (a folder with "test" in its name) are left out, as in
    ``size_distributions_all_runs.pdf``.
    """
    experiment_dir = Path(experiment_dir)

    # ------------------------------------------------------------------
    # 1. Counts per bin of every run, per OPS unit
    # ------------------------------------------------------------------
    with (experiment_dir / "metadata.json").open(encoding="utf-8") as file:
        metadata = json.load(file)
    edges_per_ops = read_ops_edges(metadata)
    processing = read_processing_settings(
        experiment_dir, "ops", DEFAULT_OPS_PROCESSING)
    range_text = time_range_text(processing)
    counts_per_ops: dict[str, list[np.ndarray]] = {}
    # The particles above the last bin edge, per run, per OPS unit
    oversize_per_ops: dict[str, list[float]] = {}
    for ops_dir in natsorted(experiment_dir.glob(f"*/{OPS_DIRNAME}")):
        if "test" in ops_dir.parent.name:
            continue
        # Only the ops<N>.csv files, not other CSVs in the folder
        for ops_csv in natsorted(ops_dir.glob("ops*.csv")):
            if re.fullmatch(r"ops\d+", ops_csv.stem):
                counts, oversize, _ = read_bin_counts(ops_csv, processing)
                counts_per_ops.setdefault(ops_csv.stem, []).append(counts)
                oversize_per_ops.setdefault(ops_csv.stem, []).append(oversize)
    if not counts_per_ops:
        print(f"No OPS data in the run folders of {experiment_dir}.")
        return []

    # The highest count sets the y-range of both figures
    highest = max(max(np.max(runs) for runs in counts_per_ops.values()),
                  max(max(runs) for runs in oversize_per_ops.values()))

    # The same figure on a linear and on a logarithmic y-axis
    use_tcm_poster_style()
    saved = []
    for log_y, suffix in ((False, ""), (True, "_log")):
        # ------------------------------------------------------------------
        # 2. Left: runs as transparent areas and the median per bin as a line,
        #    per OPS
        # ------------------------------------------------------------------
        # Wider than usual by the side panel, so the two-column legend still fits
        width, height = plt.rcParams["figure.figsize"]
        fig, (ax, ax_over) = plt.subplots(
            1, 2, sharey=True, figsize=(width * 14 / 12, height),
            gridspec_kw={"width_ratios": [12, 2]})
        if log_y:
            # Set the log scale first, so the filled areas reach down to the axis.
            # From one power of ten to another: from 0.1, so a single count still
            # shows as a bar, to two decades above the power of ten at or above the
            # highest bin (room for the two-row legend)
            ax.set_yscale("log")
            ax.set_ylim(0.1, LOG_LEGEND_HEADROOM ** 2 * decade_above(max(highest, 1)))
        else:
            # From zero, with room for the legend above the highest bin
            ax.set_ylim(0, LEGEND_HEADROOM * max(highest, 1))
        handles = []
        for ops_name, runs in counts_per_ops.items():
            color = ops_color(ops_name)
            edges = edges_per_ops[ops_name]
            for counts in runs:
                plot_binned_area(ax, edges, counts, color=color, alpha=0.15,
                                 white_underlay=False, outline=False)
            ax.stairs(np.median(runs, axis=0), edges, color=color, linewidth=2, zorder=5)
            name = format_ops_name(ops_name)
            handles += [Patch(facecolor=(*to_rgb(color), 0.25), edgecolor="none",
                              label=f"{name}, runs ({len(runs)})"),
                        Line2D([], [], color=color, linewidth=2,
                               label=f"{name}, median per bin")]
        style_diameter_axis(ax, [edges_per_ops[name] for name in counts_per_ops],
                            processing["do_not_trust_above_um"])
        ax.set_xlabel("Droplet diameter (µm)")
        ax.set_ylabel("Counts per bin")
        # Title above the left subplot, centred over both after the layout (below)
        set_title_with_subtitle(ax, "OPS size distributions, all runs",
                                "Counts summed over each run, not normalised"
                                + (f", {range_text}" if range_text else ""))
        ax.legend(handles=handles, loc="upper right", ncol=len(counts_per_ops))
        raise_axis_frame(ax)

        # ------------------------------------------------------------------
        # 3. Right: the particles above the last bin edge in the same way, one
        #    bar per OPS, on the same y-axis (without ticks)
        # ------------------------------------------------------------------
        bar_edges = np.linspace(0.1, 0.9, len(oversize_per_ops) + 1)
        for i, (ops_name, runs) in enumerate(oversize_per_ops.items()):
            color = ops_color(ops_name)
            for oversize in runs:
                plot_binned_area(ax_over, bar_edges[i:i + 2], [oversize], color=color,
                                 alpha=0.15, white_underlay=False, outline=False)
            ax_over.stairs([np.median(runs)], bar_edges[i:i + 2], color=color,
                           linewidth=2, zorder=5)
        style_oversize_axis(ax_over, max(edges_per_ops[name][-1] for name in counts_per_ops))
        ax_over.tick_params(axis="y", which="both", length=0)
        raise_axis_frame(ax_over)

        # Style the grids last, once all y-ticks exist, so every gridline is dotted
        set_grid(ax)
        set_grid(ax_over)
        fig.tight_layout(w_pad=0.3)
        center_title_over_axes(ax, ax_over)

        # ------------------------------------------------------------------
        # 4. Save and/or show the figure
        # ------------------------------------------------------------------
        saved_path = experiment_dir / f"ops_size_distributions_all_runs{suffix}.pdf"
        fig.savefig(saved_path)
        saved.append(saved_path)
        print(f"Plot saved to {saved_path}")
        if show:
            plt.show()
        else:
            plt.close(fig)
    return saved


if __name__ == "__main__":
    # Select an experiment folder and make the size distribution comparison of
    # each run. An older experiment without the Spraytec averages in its spraytec
    # folder: pass averages_path to include the Spraytec
    experiment_dir = pick_folder(key="ops_experiment_dir",
                                 title="Select experiment folder")
    if experiment_dir is None:
        raise SystemExit("No experiment folder selected.")
    plot_experiment_size_distributions(experiment_dir, show=False)
    plot_experiment_ops_counts(experiment_dir, show=False)
    plot_experiment_ops_size_distributions(experiment_dir, show=False)
