from __future__ import annotations

from pathlib import Path
import re

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from tcm_utils.file_dialogs import pick_folder
from tcm_utils.io_utils import make_minimal_progress_bar
from tcm_utils.plot_style import (
    add_label,
    append_unit_to_last_ticklabel,
    plot_binned_area,
    use_tcm_poster_style,
)

# ------------------------------
# Simple settings (edit these)
# ------------------------------
# Set to a parent folder containing experiment subfolders,
# or leave as None to select via folder dialog.
PARENT_DIR: str | None = None

# The interval to combine; used to match files named ...t_xxx_to_yyyms.csv
INTERVAL_MS = (0, 700)

# Mask mode used when generating the averages to combine.
# "cv"   -> looks for files ending in ..._cv<THRESHOLD>_t_...ms.csv
# "time" -> looks for files ending in ..._time_t_...ms.csv
# None   -> looks for files ending in ...t_...ms.csv (no mask, original script)
COMBINE_MASK_MODE: str | None = "time"

# cv threshold used when generating the averages (only used if COMBINE_MASK_MODE == "cv").
COMBINE_CV_THRESHOLD = 5

# time mask interval used when generating the averages (only used if COMBINE_MASK_MODE == "time").
TIME_MASK_MS = (0, 50)

# Set to True to also save a single pooled distribution across all heights.
PLOT_COMBINED = True

# Set to None to weight all heights equally.
HEIGHT_WEIGHTS: dict[int, float] | None = None

# Height labels associated with stacked subplots.
# Bottom subplot should be -80 mm; top subplot should be 50 mm.
HEIGHTS_MM = list(range(0, 2, 1))

PLOT_COLOR = "C0"
PLOT_ALPHA = 0.18

# Optional manual axis limits. Set to None for automatic limits from data.
X_LIMITS: tuple[float, float] | None = None
Y_LIMITS: tuple[float, float] | None = (0, 50)
Y_LIMITS_LOG: tuple[float, float] | None = (0.001, 100)


def plot_combined_distribution(
    loaded_series: list[list[tuple[np.ndarray, np.ndarray]]],
    experiment_info: list[tuple[Path, int | None]],
    parent_dir: Path,
    interval_ms: tuple[int, int],
    interval_suffix: str,
) -> None:
    """Pool all per-run distributions across all heights into one histogram."""

    # Collect all runs — bin edges must match so we just stack y values
    x_ref: np.ndarray | None = None
    y_stack: list[np.ndarray] = []

    for (_, height_mm), row_series in zip(experiment_info, loaded_series):
        weight = 1.0
        if HEIGHT_WEIGHTS is not None and height_mm is not None:
            weight = HEIGHT_WEIGHTS.get(height_mm, 1.0)

        for x_values, y_values in row_series:
            if x_ref is None:
                x_ref = x_values
            elif not np.allclose(x_values, x_ref, rtol=1e-3):
                print(
                    "  [warn] Bin edges differ between runs — skipping mismatched run.")
                continue
            y_stack.append(y_values * weight)
    if x_ref is None or not y_stack:
        print("No data available for combined distribution plot.")
        return

    # Sum across all runs and renormalise to 100%
    y_pooled = np.sum(y_stack, axis=0)
    total = y_pooled.sum()
    if total > 0:
        y_pooled = y_pooled / total * 100.0

    use_tcm_poster_style()
    fig, ax = plt.subplots(figsize=(10, 4.5))

    plot_binned_area(ax, x_ref, y_pooled, x_mode="centers",
                     color=PLOT_COLOR, alpha=PLOT_ALPHA, outline=True)

    ax.set_xscale("log")
    if X_LIMITS is not None:
        ax.set_xlim(*X_LIMITS)
    if Y_LIMITS is not None:
        ax.set_ylim(*Y_LIMITS)
    ax.set_xlabel("Particle size")
    append_unit_to_last_ticklabel(ax, axis="x", unit="μm")
    ax.set_ylabel("Number distribution (%)")
    ax.set_title(
        f"Pooled distribution — all heights ({interval_ms[0]} to {interval_ms[1]} ms)"
    )
    ax.grid(True, alpha=0.3)
    fig.tight_layout()

    processed_dir = parent_dir / "processed"
    processed_dir.mkdir(parents=True, exist_ok=True)
    output_pdf = processed_dir / \
        f"pooled_all_heights_{interval_suffix.replace('.csv', '.pdf')}"
    fig.savefig(output_pdf, bbox_inches="tight")
    plt.close(fig)
    print(f"Saved pooled distribution figure: {output_pdf}")


def main() -> int:
    if INTERVAL_MS[1] <= INTERVAL_MS[0]:
        raise ValueError(f"INTERVAL_MS invalid: {INTERVAL_MS}")

    if PARENT_DIR is None:
        selected = pick_folder(
            key="combine_spraytec_parent_dir",
            title="Select parent directory containing experiment folders",
            start=Path(__file__).resolve().parent,
        )
        if not selected:
            print("No parent directory selected.")
            return 1
        parent_dir = Path(selected).expanduser().resolve()
    else:
        parent_dir = Path(PARENT_DIR).expanduser().resolve()

    if not parent_dir.exists() or not parent_dir.is_dir():
        raise FileNotFoundError(f"Parent directory not found: {parent_dir}")

    experiment_dirs = sorted(
        path
        for path in parent_dir.iterdir()
        if path.is_dir() and not path.name.lower().startswith("processed")
    )
    if not experiment_dirs:
        print(f"No subfolders found in: {parent_dir}")
        return 1

    height_pattern = re.compile(r"(-?\d+)\s*mm", re.IGNORECASE)
    experiment_info: list[tuple[Path, int | None]] = []
    for experiment_dir in experiment_dirs:
        match = height_pattern.search(experiment_dir.name)
        detected_height_mm = int(match.group(1)) if match else None
        experiment_info.append((experiment_dir, detected_height_mm))

    all_heights_detected = all(
        height is not None for _, height in experiment_info)
    if all_heights_detected:
        experiment_info = sorted(
            experiment_info,
            key=lambda item: item[1] if item[1] is not None else -10_000,
            reverse=True,
        )
    elif len(experiment_dirs) > len(HEIGHTS_MM):
        raise ValueError(
            f"Found {len(experiment_dirs)} subfolders but only {len(HEIGHTS_MM)} configured heights. "
            "Either add more HEIGHTS_MM values or include '<height>mm' in each folder name."
        )

    if COMBINE_MASK_MODE == "cv":
        interval_suffix = f"_time_average_{INTERVAL_MS[0]}-{INTERVAL_MS[1]}ms_cv{COMBINE_CV_THRESHOLD}.csv"
        def interval_match(name): return name.endswith(interval_suffix)

    elif COMBINE_MASK_MODE == "time":
        interval_suffix = f"_time_average_{INTERVAL_MS[0]}-{INTERVAL_MS[1]}ms_time{TIME_MASK_MS[0]}-{TIME_MASK_MS[1]}ms.csv"

        def interval_match(name): return (
            name.endswith(interval_suffix)
            or f"_time_average_{INTERVAL_MS[0]}-{INTERVAL_MS[1]}ms" in name
        )

    else:
        interval_suffix = f"t_{INTERVAL_MS[0]}_to_{INTERVAL_MS[1]}ms.csv"
        def interval_match(name): return name.endswith(interval_suffix)

    csv_paths = sorted(
        path
        for path in experiment_dir.rglob("*.csv")
        if path.is_file() and interval_match(path.name)
    )

    subfolder_csvs: list[tuple[Path, list[Path]]] = []

    with make_minimal_progress_bar(
        total=len(experiment_info),
        label="Collecting averages",
        unit_label="folders",
    ) as pbar:

        for experiment_dir, _ in experiment_info:

            csv_paths = sorted(
                path
                for path in experiment_dir.rglob("*.csv")
                if path.is_file() and interval_match(path.name)
            )

            print(
                f"{experiment_dir.name}: found {len(csv_paths)} matching files"
            )

            for p in csv_paths:
                print("   ", p.name)

            subfolder_csvs.append((experiment_dir, csv_paths))
            pbar.update(1)

    for experiment_dir, csv_paths in subfolder_csvs:
        if not csv_paths:
            print(
                f"No average files found in {experiment_dir.name} for interval {INTERVAL_MS[0]}-{INTERVAL_MS[1]} ms."
            )

    all_y_values: list[float] = []
    all_x_values: list[float] = []
    loaded_series: list[list[tuple[np.ndarray, np.ndarray]]] = []
    for _, csv_paths in subfolder_csvs:
        row_series: list[tuple[np.ndarray, np.ndarray]] = []
        for csv_path in csv_paths:
            df = pd.read_csv(csv_path, index_col=0)
            if df.empty:
                continue

            x = pd.to_numeric(pd.Series(df.index), errors="coerce").to_numpy()
            y = pd.to_numeric(df.iloc[:, 0], errors="coerce").to_numpy()

            valid_mask = np.isfinite(x) & np.isfinite(y) & (x > 0)
            if not np.any(valid_mask):
                continue

            x_valid = x[valid_mask]
            y_valid = y[valid_mask]
            row_series.append((x_valid, y_valid))

            all_x_values.extend(x_valid.tolist())
            all_y_values.extend(y_valid.tolist())

        loaded_series.append(row_series)

    if not all_x_values or not all_y_values:
        print("No plottable average data found.")
        return 1

    global_x_min = float(np.min(all_x_values))
    global_x_max = float(np.max(all_x_values))
    global_y_min = float(np.min(all_y_values))
    global_y_max = float(np.max(all_y_values))
    if global_y_min == global_y_max:
        global_y_max = global_y_min + 1.0

    if X_LIMITS is not None:
        global_x_min, global_x_max = X_LIMITS
    if Y_LIMITS is not None:
        global_y_min, global_y_max = Y_LIMITS

    heights_top_to_bottom = list(reversed(HEIGHTS_MM))[: len(experiment_info)]

    use_tcm_poster_style()
    fig, axes = plt.subplots(
        nrows=len(experiment_info),
        ncols=1,
        figsize=(10, max(2.2 * len(experiment_info), 4.0)),
        sharex=True,
    )

    if len(experiment_info) == 1:
        axes = [axes]

    for idx, (ax, (experiment_dir, _), row_series) in enumerate(
        zip(axes, subfolder_csvs, loaded_series, strict=True)
    ):
        for x_values, y_values in row_series:
            plot_binned_area(
                ax,
                x_values,
                y_values,
                x_mode="centers",
                color=PLOT_COLOR,
                alpha=PLOT_ALPHA,
                outline=False,
            )

        ax.set_xscale("log")
        ax.set_xlim(global_x_min, global_x_max)
        ax.set_ylim(global_y_min, global_y_max)
        ax.grid(True, alpha=0.3)

        detected_height_mm = experiment_info[idx][1]
        height_label_mm = (
            int(detected_height_mm)
            if detected_height_mm is not None
            else int(heights_top_to_bottom[idx])
        )

        add_label(
            ax,
            f"{height_label_mm} mm",
            xy=(0.02, 0.95),
            coord_system="axes",
            ha="left",
            va="top",
            italic=False,
        )
        if idx < len(experiment_info) - 1:
            ax.tick_params(axis="x", labelbottom=False)

    axes[-1].set_xlabel("Particle size")
    append_unit_to_last_ticklabel(axes[-1], axis="x", unit="μm")

    fig.supylabel("Average number distribution (%)")
    fig.suptitle(
        f"SprayTec averages ({INTERVAL_MS[0]} to {INTERVAL_MS[1]} ms)",
        y=0.995,
    )
    fig.tight_layout()

    if COMBINE_MASK_MODE == "cv":
        output_suffix = (
            f"t_{INTERVAL_MS[0]}_to_{INTERVAL_MS[1]}ms"
            f"_cv{COMBINE_CV_THRESHOLD}"
        )

    elif COMBINE_MASK_MODE == "time":
        output_suffix = (
            f"t_{INTERVAL_MS[0]}_to_{INTERVAL_MS[1]}ms"
            f"_time{TIME_MASK_MS[0]}-{TIME_MASK_MS[1]}ms"
        )

    else:
        output_suffix = (
            f"t_{INTERVAL_MS[0]}_to_{INTERVAL_MS[1]}ms"
        )

    processed_dir = parent_dir / "processed"
    processed_dir.mkdir(parents=True, exist_ok=True)
    output_pdf = processed_dir / (
        f"combined_averages_{output_suffix}.pdf"
    )
    fig.savefig(output_pdf, bbox_inches="tight")
    plt.close(fig)

    positive_y_values = [value for value in all_y_values if value > 0]
    if not positive_y_values:
        print("Skipped log-log variant because no positive y-values were found.")
        print(f"Saved combined figure: {output_pdf}")
        return 0

    global_y_min_log = float(np.min(positive_y_values))
    global_y_max_log = float(np.max(positive_y_values))
    if global_y_min_log == global_y_max_log:
        global_y_max_log = global_y_min_log * 10.0
    if Y_LIMITS_LOG is not None:
        global_y_min_log, global_y_max_log = Y_LIMITS_LOG

    fig_loglog, axes_loglog = plt.subplots(
        nrows=len(experiment_info),
        ncols=1,
        figsize=(10, max(2.2 * len(experiment_info), 4.0)),
        sharex=True,
    )

    if len(experiment_info) == 1:
        axes_loglog = [axes_loglog]

    for idx, (ax, (experiment_dir, _), row_series) in enumerate(
        zip(axes_loglog, subfolder_csvs, loaded_series, strict=True)
    ):
        for x_values, y_values in row_series:
            positive_mask = y_values > 0
            if not np.any(positive_mask):
                continue

            x_plot = x_values[positive_mask]
            y_plot = y_values[positive_mask]
            if x_plot.size < 2:
                continue

            plot_binned_area(
                ax,
                x_plot,
                y_plot,
                x_mode="centers",
                color=PLOT_COLOR,
                alpha=PLOT_ALPHA,
                outline=False,
            )

        ax.set_xscale("log")
        ax.set_yscale("log")
        ax.set_xlim(global_x_min, global_x_max)
        ax.set_ylim(global_y_min_log, global_y_max_log)
        ax.grid(True, alpha=0.3)

        detected_height_mm = experiment_info[idx][1]
        height_label_mm = (
            int(detected_height_mm)
            if detected_height_mm is not None
            else int(heights_top_to_bottom[idx])
        )

        add_label(
            ax,
            f"{height_label_mm} mm",
            xy=(0.02, 0.95),
            coord_system="axes",
            ha="left",
            va="top",
            italic=False,
        )
        if idx < len(experiment_info) - 1:
            ax.tick_params(axis="x", labelbottom=False)

    axes_loglog[-1].set_xlabel("Particle size")
    append_unit_to_last_ticklabel(axes_loglog[-1], axis="x", unit="um")

    fig_loglog.supylabel("Mean distribution")
    fig_loglog.suptitle(
        f"SprayTec averages log-log ({INTERVAL_MS[0]} to {INTERVAL_MS[1]} ms)",
        y=0.995,
    )
    fig_loglog.tight_layout()

    output_pdf_loglog = processed_dir / (
        f"combined_averages_loglog_{output_suffix}.pdf"
    )
    fig_loglog.savefig(output_pdf_loglog, bbox_inches="tight")
    plt.close(fig_loglog)

    print(f"Saved combined figure: {output_pdf}")
    print(f"Saved log-log figure: {output_pdf_loglog}")
    if PLOT_COMBINED:
        plot_combined_distribution(
            loaded_series, experiment_info, parent_dir, INTERVAL_MS, interval_suffix)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
