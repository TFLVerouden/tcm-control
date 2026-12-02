"""Plot accumulated OPS size distributions from recorded ops CSV files."""

import csv
import math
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


def read_bin_counts(ops_csv: Path) -> tuple[np.ndarray, int]:
    """Return the per-bin counts summed over all samples and the sample count."""
    with Path(ops_csv).open(newline="") as file:
        rows = list(csv.DictReader(file))
    if not rows:
        raise ValueError(f"No OPS samples in {ops_csv}")
    counts = np.array(
        [[float(row[column]) for column in BIN_COLUMNS] for row in rows])
    return counts.sum(axis=0), len(rows)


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


def plot_size_distribution(
    ops_csv: Path,
    bin_boundaries_um,
    *,
    output_path: Path | None = None,
    show: bool = False,
    title: str | None = None,
    warn_above_counts: float | None = None,
) -> Path | None:
    """Plot the counts per size bin accumulated over all samples in ``ops_csv``.

    Saves a figure to ``output_path`` when given and shows it when ``show`` is true.
    ``warn_above_counts`` prints a warning for bins exceeding that many counts.
    """
    counts, n_samples = read_bin_counts(ops_csv)
    if len(bin_boundaries_um) != len(counts) + 1:
        raise ValueError("Expected 17 OPS bin boundaries.")
    if warn_above_counts is not None:
        warn_bins_above(counts, bin_boundaries_um, warn_above_counts)

    use_tcm_poster_style()
    fig, ax = plt.subplots()
    color = get_color(2)
    edges = [float(edge) for edge in bin_boundaries_um]
    if DO_NOT_TRUST_ABOVE_UM < edges[-1]:
        ax.axvspan(DO_NOT_TRUST_ABOVE_UM, edges[-1], color="lightgrey",
                   alpha=0.5, linewidth=0, zorder=1)
    plot_binned_area(ax, edges, counts, x_mode="edges", color=color)
    ax.set_xscale("log")
    ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    ax.set_xlabel("Droplet diameter (μm)")
    ax.set_ylabel(f"Accumulated counts ({n_samples} s)")
    ax.set_title(title or f"OPS size distribution ({ops_csv.name})")
    set_grid(ax)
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
    fig.tight_layout()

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


if __name__ == "__main__":
    OPS_FILE = Path(r"C:\Data\Tests\261130_173651_Test\run4\ops.csv")
    BIN_BOUNDARIES_UM = [
        0.300, 0.374, 0.465, 0.579, 0.721, 0.897, 1.117, 1.391,
        1.732, 2.156, 2.685, 3.343, 4.162, 5.182, 6.451, 8.031, 10.000,
    ]
    plot_size_distribution(OPS_FILE, BIN_BOUNDARIES_UM,
                           show=True, warn_above_counts=20)
