# cough-machine-control

How to install tcm-utils to a virtual environment[^1]?
- Make sure to activate your virtual environment[^2], this is succesful if, at the start of each line in the terminal, it says `(.venv)`. If this is not the case, enter `source .venv/bin/activate` into the terminal;
- Clone [`tcm-utils`](https://github.com/TFLVerouden/tcm-utils) to the same folder that `tcm-control` is located in;
- Into the terminal, enter `pip install -e ../tcm-utils`, or, when you are using the full [twente-cough-machine](https://github.com/TFLVerouden/twente-cough-machine) repository, enter `pip install -e ../utils`.

[^1] The reason it is not included in [pyproject.toml](/pyproject.toml), is that editable installs on a relative path are [not allowed by `setuptools`](https://github.com/pypa/setuptools/discussions/2951).
[^2] On Windows, one might have issues activating this virtual environment because the terminal in VS Code is not allowed to run scripts. We tried to mitigate this using the default profile specified in [settings.json](/.vscode/settings.json), but the error and how to fix it are described [here on StackOverflow](https://stackoverflow.com/questions/56199111/visual-studio-code-cmd-error-cannot-be-loaded-because-running-scripts-is-disabl).

## Run manual serial control on Windows

After installing the project and `tcm-utils` into the repository's `.venv`, run
`run_manual_serial_control.bat` from File Explorer or Windows Terminal. It runs
[`scripts/manual_serial_control.py`](scripts/manual_serial_control.py) with that
virtual environment's Python interpreter. You can also create a desktop shortcut
to the batch file.

## Run an experiment from VS Code

`python run.py path\to\experiment.toml` runs the specified configuration.
Without an argument, `run.py` opens a file picker for the experiment TOML.

The optional extension in `vscode-extension` adds a play button to open TOML
files. Cloning the repository does not install it: install it once in each
VS Code installation or profile where you want the button. First install
Node.js 22 or newer and the Microsoft Python extension, then run these commands
from the repository root:

```shell
cd vscode-extension
npx --yes @vscode/vsce package --no-dependencies --skip-license
code --install-extension tcm-config-runner-0.0.1.vsix
```

Reload VS Code, open this repository as a workspace, and select the project's
Python interpreter, with this project and its dependencies installed. Open an
experiment TOML and click **Run TCM experiment**. The file is saved first,
and the experiment runs interactively in a terminal. The button appears on all
TOML files, including files that are not experiment configs; select the intended
experiment file before clicking it.

The generated `.vsix` file can be deleted after installation. If the extension
source changes, package and install it again to update the installed copy.

## Versioning policy

This project uses two separate version numbers:

1. Python package version in pyproject.toml (project/app release tracking).
2. Host-MCU protocol version (serial communication compatibility).

The protocol should be a single integer: host and MCU protocol versions must match exactly. The version number is increased when communication changes in a breaking way.

## Syringe pump connection

The Harvard PHD Ultra must be configured as a standalone pump at address 0,
with a baud rate of 9600 by default. The pump is discovered by sending `ver`
and checking for a PHD Ultra version response; discovery may open and probe
other serial ports. The last successful port is saved in `connections.ini`.
The software checks the pump address without changing it and stops setup if
the address is not 0. Syringe dimensions and force remain configured in the
experiment TOML. If one or more syringe properties are omitted in a film
configuration, startup prompts for a profile from `syringes.toml`; the selected
profile fills only the omitted properties.

Commands use carriage-return termination. Quick Start mode is needed for
parameter commands; after using the touchscreen, communication may need to be
re-established with a carriage return. See the [PHD Ultra manual](https://www.harvardapparatus.com/media/manuals/Product%20Manuals/PHD%20ULTRA%20Manual-70-3xxx_5419-002REV1.0.pdf)
for connection and command details.

### Syringe content

The driver keeps an estimate of the syringe content in `.config/syringe_volume.csv`
(untracked, like the Spraytec laser intensity log
`.config/spraytec_laser_intensity.csv`). Every pump assignment adds a
row with the time, the change in mL (negative when infusing), the
new content in mL and what happened. A changed infusion target (the switch from
priming to the layer infusion) is logged as the difference with the previous
target. The estimate is only an indication: an infusion or withdrawal that is
stopped early still counts with its full volume. Without a log yet, you are
asked for the current content before the pump first moves. If the log is open in
Excel, you are asked to close it before the pump moves; while the pump is moving
there is only a warning, and the row is written before the next pump movement.

Right after connecting the pump, `cough.py` asks how much was refilled, showing
the estimated content (press Enter without a number if it was not refilled; a
negative number corrects the estimate down). In film mode it then asks whether
to clean the tubes (the cleaning itself still happens before the first run) and
checks the syringe once for the whole experiment: tube cleaning infuses
`[film.clean_tubes] volume_ml_layer` once, every run (test run included) uses
the priming plus `infuse_volume_ml` minus `withdraw_volume_ml`, and the last run
needs its full infusion before its withdrawal. Priming is counted as
`EXPECTED_PRIMING_VOLUME_ML` per run (0.5 mL, at the top of
`devices/syringe_pump.py`; measured about 0.29 mL per run on 14 Dec 2026). A
warning is printed if the estimate is below the needed volume; press Enter to
confirm the syringe holds enough.

## Pressure sensor calibration

Run `src/tcm_control/calibration/pressure_calibration.py` in VS Code with the
cough machine and an external pressure gauge connected. Configure the settings
at the top of the file: choose `P` for the tank or `M` for the nebuliser, and
adjust the setpoints, settling time and output directories if needed.

The script connects in debug mode and waits after each setting. Enter the gauge
pressure at the prompt; the matching sensor current is read when you submit it.
The sensor's reported pressure is not yet calibrated. Readings are saved
incrementally in the raw-data directory, then fitted and plotted in the
calibration directory. After completing the readings, the selected pressure
setting is returned to 0 bar. An interrupted or failed run leaves the last
setting in place.

To analyze existing measurements instead, set `INPUT_FILE` to their path.
Input files contain gauge pressure in bar and sensor current in mA, in that
order; select the appropriate `PRESSURE_COMMAND` for the output filenames.

## Film and PIV output

Set `[devices.spraytec].enabled` and `[devices.ops].enabled` to enable either
instrument; both default to `false` and work the same way in every mode (droplet
mode prepares them, but has no runs yet). OPS recording requires
`experiment.save_data = true`. Older recording flags under `[inputs.cough]` are
no longer accepted.

Each saved experiment contains one folder per run: `run` for a single run, or
`run1`, `run2`, etc. for multiple runs. The cough machine's own data files (the
run log, `temperature_humidity.csv` and, in film mode, `film_measurement.csv`) are
saved in a `tcm` subfolder of the run folder; the plots stay directly in the run
folder. For example:

```text
experiment_dir/
|-- metadata.json
|-- film_height_contact_angle.pdf  (film mode)
|-- temperature_humidity.pdf
|-- size_distributions_all_runs[_log].pdf  (OPS, with the Spraytec when recorded)
|-- ops_counts_all_runs.pdf        (OPS)
|-- ops_size_distributions_all_runs[_log].pdf  (OPS)
|-- ops/                           (OPS)
|   |-- ops<N>_full.csv
|   |-- ops<N>_zero.csv
|   `-- ops<N>_zero.pdf
|-- run1/
|   |-- pressure_and_valve_in_time.pdf
|   |-- electronics_timing.pdf
|   |-- priming_changed_fraction.pdf (film mode with priming)
|   |-- ops_counts_in_time.pdf     (OPS)
|   |-- size_distributions.pdf     (OPS, with the Spraytec when recorded)
|   |-- camera/                    (camera images, film and PIV modes)
|   |   |-- priming_detection_frame.tif (film mode with priming)
|   |   |-- priming_background.tif (only if the empty channel differed)
|   |   `-- snapshots/             (Save snapshot in a camera window)
|   |-- tcm/
|   |   |-- log1_YYMMDD_HHMMSS.csv
|   |   |-- temperature_humidity.csv
|   |   |-- film_measurement.csv   (film mode)
|   |   `-- priming_changed_fraction.csv (film mode with priming)
|   `-- ops/                       (OPS)
|       |-- ops<N>.csv
|       `-- ops<N>_accumulated.pdf
`-- run2/
    |-- pressure_and_valve_in_time.pdf
    |-- electronics_timing.pdf
    `-- tcm/
        |-- log2_YYMMDD_HHMMSS.csv
        `-- temperature_humidity.csv
```

Experiment-wide files such as the config copy, flow curve, comments, and
console log remain in `experiment_dir`. `comments.txt` is created empty as soon
as the experiment folder exists, and its path is printed, so you can type
comments into it during the measurement. At the end, its contents are shown and
you are asked for further comments, which are appended to the file; save the
file in your editor before answering, because saving it afterwards would
overwrite the appended text. The full file contents also go into the metadata. The example filenames are timestamped;
the exact run-log names can vary. When calling device methods directly,
`run()` and `receive_run_log()` save into the `output_dir` you provide.
`detect_droplets_and_run()` treats `output_dir` as the experiment folder and
saves a batch into the `tcm` subfolders of separate `run`/`runN` folders. Droplet experiment mode itself
is not yet implemented.

After all runs, `post_processing/metadata_summary_plots.py` makes summary plots of
the experiment. `temperature_humidity.pdf` shows the temperature (left axis) and
relative humidity (right axis) in time: circles are the readings before each run
(`tcm/temperature_humidity.csv`), triangles the reading before a test run (a folder with
`test` in its name), and open diamonds the start and finish readings from
`metadata.json`. Both y-axes span the same number of degrees and percents. The start
reading is taken at launch (`runtime.time.start`); experiments before 3 December
2026 took it just before the first run, so there it is plotted too early.

In film mode, `film_height_contact_angle.pdf` shows the film height (left axis) and
contact angle (right axis) from `film_measurement.csv` in the same way, with
`film_height_error_mm` and `contact_angle_error_deg` as error bars (older
measurements have no contact-angle error). Failed
measurements are left out; without any successful one, the plot is skipped.

An unavailable sensor value is left empty and a warning is printed; the
experiment start and finish readings remain in `metadata.json`.
Metadata has `schema_version`, `configuration` (resolved settings) and
`runtime` (measurements, device details and experiment status). It is written
when the experiment directory is created, after device setup, and on successful
completion; interrupted experiments may retain an `in_progress` snapshot.
Device `metadata()` methods contribute operational settings such as pump
timings and the vertical stage's last move parameters. Settings for devices not
used by the run are not reported as active; cleaning settling parameters appear
after cleaning has been attempted. Configured values remain in `configuration`.
For direct device use, `read_temperature_humidity(save_csv=path)` saves the
reading in the same CSV format; omit `save_csv` to read without saving.

The liquid level in the tubes to the substrate is unknown, so a layer
infusion counted from the start puts a varying volume on the substrate. With
`[film] prime_until_detected = true`, the tubes are first filled slowly at
`[film.priming] rate_ml_min` (0.25 mL/min) while the camera watches
`detection_roi`, the area around the place where the liquid first comes out
(`[250, 0, 450, 850]` since 14 December 2026). Each frame is compared with the
`empty_channel` picture of the run (also used for the plate height): both are blurred (`blur_ksize`, default 5) and a
pixel counts as changed when its grey level differs by more than
`pixel_threshold` (default 20). Before the pump starts, the frames are checked
for 1 s. If one already reaches the limit (for example because the light
differs from the `empty_channel` picture), a new background picture is taken,
saved as `camera/priming_background.tif`, and the check repeated; only if that
still fails twice does priming stop with an error, since something then moves
in the image.
The liquid counts as seen when at least `min_changed_fraction` of the ROI
(default 0.001, so 0.1 %) changed in `consecutive_frames` frames in a row
(default 2). The pump then switches to `[film.layer] infuse_rate_ml_min`
without stopping, with a target of `infuse_volume_ml` more than it has infused
so far, so the layer infusion counts from the moment the liquid was seen. The
rest of the layer (settling, withdrawal) is unchanged. If nothing is seen
within `infuse_volume_ml`, priming stops with an error. Each run saves the
changed fraction per frame (`tcm/priming_changed_fraction.csv`), its plot with
an inset zoomed in on the detection (`priming_changed_fraction.pdf`), and the
frame in which the liquid was seen (`camera/priming_detection_frame.tif`).
`metadata.json` has one entry per run under `runtime.film_priming`: the `run`,
`time_to_detection_s`, `volume_at_switch_ml` (infused until the switch),
`layer_target_volume_ml`, `background_image` (`empty_channel.tif` or
`priming_background.tif`), `empty_channel_max_changed_fraction` (how much the
`empty_channel` picture differed), `baseline_max_changed_fraction` (the check
that passed),
`changed_fraction_at_detection` and `median_frame_interval_ms`. With priming,
withdrawing 3.55 mL after 4.5 mL gave 1.32 mm films and 3.75 mL gave 1.10 mm
(14 December 2026). `scripts/tests/test_camera_triggered_infusion.py` holds the
tests behind this method.

Film and PIV runs also contain OPS data when OPS recording is enabled. Both
contain camera images of the empty channel, after the cough and after cleaning
(when bursts are configured). Film runs also contain images of the layer and
the film measurement. After the layer is made, `[film] nr_film_images` pictures
(default 5) are taken right after each other with the light kept on, saved as
`final_film_1.tif` … `final_film_<n>.tif` (`final_film.tif` for one picture).
Each picture is measured separately and gets its own processed image,
`liquid_film_measurements_<n>.png` (`liquid_film_measurements.png` for one).
`tcm/film_measurement_images.csv` has one row per picture: its film level and its
standard deviation, film height and rim-based error, contact angle, contact
method, film threshold, and any failure messages. `tcm/film_measurement.csv` has one
summary row: paths relative to the run folder (not to `tcm`) for the background, original and
processed images, the plate height and its standard deviation, the background
threshold, the number of pictures and of successful heights and angles, and the
burst statistics. The film height and contact angle are means over the pictures
where they were measured. `contact_angle_error_deg` is the sample standard
deviation of the angles; `film_height_error_mm` is the root sum square of the
mean per-picture rim error and the sample standard deviation of the heights
(`film_height_std_mm`). With fewer than two successful pictures there is no
spread, so the contact-angle error is empty and the height error is the rim
error only. Images are binarised at
their Otsu threshold (`background_threshold` for the empty channel), which
separates the bright background from everything dark (plate face, plate body and
film). The film image uses the lower of that and its own Otsu threshold
(`film_threshold`), so a pixel counts as film only if it is darker in both senses: grey background features that
are present in the empty channel cancel out, and so does a dimmer background.
The per-picture height error combines plate and film-level standard deviations
in quadrature; no height error includes camera scale uncertainty.

The detection settings are in the experiment TOML under `[film.detection]`
(see the template for each key and its default): `film_side`, the Canny
thresholds, `plate_height_crossing_tolerance_px`,
`film_height_average_width_px`, `contact_point_roi`, `edge_detection_roi`,
`plate_background_extension_px` and `contact_angle_fit_width_px`. Like the rest of the configuration they are saved in
`metadata.json` under `configuration.film.detection`; the detection methods are
described under `runtime.processing.film_height`. Experiments from before
these settings moved to the TOML have them in `runtime.processing.film_height`
instead; their `image_crop_left` (or `image_crop_px`) columns at the
contact-side edge, which were left out of the plate height, become an
`edge_detection_roi` that leaves them out of all detection when reprocessing.

Since 10 December 2026 the camera is on the other side of the film: the film is
on the left of the image and the contact point on the right, set by
`film_side = "left"` (the default). The detection searches from the contact
point towards the film: the contact point is the plate crossing nearest the
film, the contact angle is fitted over `contact_angle_fit_width_px` columns
into the film, the film height is averaged around the highest rim point (the
one furthest into the film if several are equally high), and the plate height
is the mean rim height over the whole edge detection ROI.
`contact_point_roi` is in image coordinates, so mirror it when you change
`film_side`: `[256, -64, 640, -15]` for the film on the left (the default),
`[256, -64, 15, 640]` for the film on the right (earlier experiments).

`edge_detection_roi` limits the plate and film edge detection to part of the
image, for example to leave out the end of the channel, which shows as a
dark vertical bar at the right of the image. Set it for every setup: the
default is the whole image. Edges outside it are ignored,
the Otsu thresholds use only the pixels inside it, and the film-height
averaging window is shifted to stay inside it. It follows the same rules as
the other ROIs; `[0, 0, 0, 0]` (the default) is the whole image. The saved
processed images show it as an orange box when it is not the whole image.

Film measurements are no longer duplicated in the experiment metadata. Spraytec
measurements are exported after the experiment and matched chronologically to
run folders only if the counts agree and the timestamps are unambiguous.
Otherwise, new measurements are saved in `spraytec_unmatched` in the experiment
folder and a warning is printed. For saved Spraytec experiments, set
`ssop_file_path` and `smea_file_path` under `[devices.spraytec]`, or leave them
empty to select the files. The SSOP is copied to the experiment's `spraytec`
folder during setup. After you confirm that the Spraytec has finished exporting
and the measurements are saved, you are asked to average the scattering of each run
in the Spraytec software (Edit > Advanced Average: all records, average between
trigger marks, average scatter data, concentration-weighted) and to export the
averages as text into the `averages` folder beside the append file. The newest
`.txt` file saved there after the experiment started is copied to
`spraytec/<experiment>_averages.csv` (converted to UTF-8); if none is found you can
look again or skip (the Spraytec processing then leaves out the scatter-averaged
results, see below). Only then is the
SMEA copied, so it contains the export and the averages. Before the SOP is started, you are asked to
confirm that the Spraytec windows are clean or indicate that this has not been
checked. Source and copied paths are recorded in metadata. SMEA files larger than 100 MB
produce a warning before copying.

The Spraytec measurement-volume position is stored relative to the trachea exit,
in mm, under `devices.spraytec.measurement_position_mm` in the metadata. x runs
along the airflow, y across it, and z is the height. The x and y values are read
off the stage rulers (`[geometry.spraytec.position]` `x_ruler_mm` and
`y_ruler_mm`, prompted when empty). z is reached by moving the lift to
`spraytec_target_z_mm` (prompted when empty). The three zero readings in
`[geometry.spraytec]` convert them:

```text
x = x_ruler_zero_mm - x_ruler_mm      (the x ruler runs in the opposite direction)
y = y_ruler_mm - y_ruler_zero_mm
z = z_lift_mm - z_lift_zero_mm        (z_lift_mm is the lift height, stored in the metadata)
```

Film mode performs a test cough before the experiment starts by default, whether
or not tube cleaning was performed. Control this with `[run].test_run`; the
default is `true`. When saving is enabled, its data is stored in the
`run0_test` folder; it does not trigger external instruments
or record OPS data and is not included in Spraytec run matching.

### Channel cleaning

After each configured cleaning and drying sequence, inspect the displayed camera
snapshot and press Enter in the terminal if the channel is clean, or enter `n`
to repeat cleaning. The snapshot closes when you answer. Film and PIV runs use
the configured camera. In PIV mode, the nebuliser chamber is flushed before
cleaning, using `[piv.nebuliser.flush]` (`flush_duration_s`, `flush_pressure_bar`).
Before the first PIV run you are also asked whether to flush the nebuliser
system with the same settings. Set `piv.nebuliser.nebulisers_enabled = false`
to run PIV without seeding: the nebulisers stay off and the filling waits are
skipped, but the seeding airflow, its timing windows and the flush are unchanged.
If a PIV run fails or is interrupted, seeding is turned off, but flushing and 
cleaning are skipped.In film mode, Set `[run.clean_channel].confirm_clean = false`
to continue directly after each cleaning, without the snapshot window or the
question; the `cleaned_channel_after_1_attempt` image is still saved.

With `confirm_clean = true`, the channel is first checked automatically
(`[run.clean_channel].auto_approve`, default `true`). The new check frame is
compared with the `cleaned_channel_after_N_attempt(s)` image of the previous
run (the film test run after tube cleaning counts as a previous run). Both images
are blurred slightly against camera noise, and a pixel counts as changed when its
grey level differs by more than `auto_approve_pixel_threshold` (default 20, on
0-255 for 8-bit images). If at most `auto_approve_max_changed_fraction` of the
pixels changed (default 0.0001, so 0.01 %), the channel is approved without the
window or the question. Otherwise, and in the first run, which has no reference
yet, a two-tone beep sounds and you are asked as before. The changed fraction is
printed each time, so you can tune both thresholds. Each cleaning is recorded in
`metadata.json` under `runtime.channel_cleaning`, with the `run` (`"test"` for
the film test run), the number of `attempts`, whether it was `auto_approved`,
and the last `changed_pixel_fraction` (`null` when no comparison was made).

The cleaning nozzle ("Henry", a second solenoid valve on firmware pin A3) blows
air at the front of the machine to remove droplets there, which the airflow
from the channel does not reach. Turn it on for each air burst with
`[run.clean_channel.air_bursts].cleaning_nozzle_enabled = true` (default
`false`). It opens `cleaning_nozzle_lead_s` before the main valves (default
`0.0`; because of serial overhead the main valves then follow about 0.2 s
later) and closes `cleaning_nozzle_close_before_end_s` before they close
(default `0.5`), so it does not blow droplets back into the channel. Values for
which the nozzle would never open are rejected when the config is loaded. The
nozzle is opened with a firmware timer that closes it by itself 1 s after the
burst should have ended, in case the script stalls; `Q` (and so an interrupt)
also closes it. To switch it by hand, use `tcm.open_cleaning_nozzle(duration_s)`
for a timed burst, `tcm.open_cleaning_nozzle()` to keep it open, and
`tcm.close_cleaning_nozzle()`.

For direct use, `clean_channel(tcm, camera=...)` displays snapshots; omit
`camera` to inspect without one. Set `redo_on_request=False` to skip the
confirmation; close the snapshot window (or press `Esc`) in that case. The
window can zoom and save a snapshot (to the camera folder's `snapshots`
subfolder), also while the terminal asks whether the channel is clean. Pass
`reference_image_path` (with `pixel_threshold` and `max_changed_fraction`) to
enable the automatic check. The function returns a dict with `attempts`,
`auto_approved` and `changed_pixel_fraction`. With both the
cycle count and drying duration set to zero, cleaning and inspection are
skipped. The standalone `scripts/run_cleaning_routine.py` uses the camera by default;
set `USE_CAMERA = False` to disable snapshots.

### Optical particle sizer

The TSI 3330 OPS uses TCP, including over USB via TSI's Windows NDIS driver.
Any number of OPS units can record at once. Each one is listed in the
experiment config as `[geometry.ops].position_ops<N>` (`position_ops1`,
`position_ops2`, ...): the key enables device `OPS<N>`, and its value
describes where it is (leave it empty to be prompted). Device IP addresses are
machine-specific and live in `.config/connections.ini`:

```ini
[ip_addresses]
ops1 = 192.168.10.11
ops2 = 192.168.10.12
```

A missing address is prompted for once and saved there. If an OPS cannot be
reached, you are asked to check it; press ENTER to retry, or type a new IP
address, which is also saved there. After moving a USB connection from another
PC, an OPS may need a power cycle.

`[devices.ops]` holds the settings shared by all units: the 17 boundaries of
the 16 size channels, the number-concentration alarm threshold, the user
calibration values, and the pre- and post-run times around the cough trigger. The
alarm threshold is optional; without it, `DEFAULT_ALARM_THRESHOLD` in
`devices/ops.py` (4000 particles/cm3) is used. The user calibration values, in
`[devices.ops.user_calibration]`, are optional too: the particle refractive
index (`refractive_index_real`, `refractive_index_imaginary`) defaults to water
(1.33 + 0.0i), as set in the Spraytec software, and `shape_correction_factor` to
1.0 (spheres; the OPS accepts 0.1-3.0).

User calibration is switched on in every OPS. The OPS still counts in the bins
of its factory calibration with PSL spheres (refractive index ~1.59), whose edges
are the `bin_boundaries_um` of the config. With user calibration on, the
touchscreen shows these edges corrected for the refractive index and shape factor,
but over the network the OPS keeps reporting the PSL edges, so the corrected edges
cannot be read by the software. They are kept in
`devices/lookup_tables/ops_bin_edges.toml` instead: one table per combination of
serial number (every unit has its own factory calibration, so the corrected edges
differ by a few percent between units), user calibration values and PSL bin edges.
When an OPS connects, its table is looked up; if none matches (a new unit, or
changed settings), the table to add is printed with everything but the corrected
edges filled in. Read those off the OPS touchscreen (main screen), add the table
to the file, and press ENTER to try again. Running `devices/ops.py` directly
connects to one OPS and prints both sets of edges, which is also a quick way to
add a table. The CSV files keep the counts per PSL bin; the corrected edges go in
the metadata of each OPS (`settings.corrected_bin_boundaries_um`) and are used in
all OPS plots. Experiments recorded before the corrected edges were stored get them
from the lookup table, by serial number and refractive index, with shape factor
1.0. After all
devices are connected (and the Spraytec is positioned, but before its SOP is
started), every OPS starts recording continuously to `ops/ops<N>_full.csv` in
the experiment folder until the end of the experiment (one-second samples).
It then goes through the units one at a time, since there is one zero filter:
each OPS without a zero measurement that day asks you to fit the filter, records
`zero_duration_s` seconds as `ops/ops<N>_zero.csv`, plots it, warns if any bin
accumulates more than `zero_max_counts` counts, and asks you to move the filter to
the next OPS that needs one, or to remove it after the last. The zero measurements are logged in `.config/ops_zero.csv` (untracked): the
OPS serial number, the experiment start time, the total counts (all bins plus the
particles above the last bin edge), the path to the `ops` folder of the experiment
and `folder_exists`. That last column is updated for all rows at the start of every
experiment with an OPS; rows are never removed, and a measurement still counts for
its day when its folder is gone. To repeat a zero measurement on the same day,
delete the row of that OPS from the file.
Each trigger is marked on every OPS in the `trigger_elapsed_s` column of its
full recording; after each run, the interval from `pre_run_s` before to
`post_run_s` after the trigger is copied to `ops/ops<N>.csv` in the run folder,
with a `time_since_trigger_s` column, and plotted as a summed size
distribution (`ops/ops<N>_accumulated.pdf`). The sizes above the bin edge closest
to `do_not_trust_above_um` (4 µm, in `[devices.ops.processing]`) are shaded grey; with
several OPS units on one axis, from the lowest such edge. The particles above the
last bin edge,
which the OPS counts but does not size (`above_bin_16_count`), are shown as a
single bar in a thin panel on the right, on the same y-axis; a measurement without
any counts gets a y-range of 0-5. The zero plots look the same. If any OPS fails,
the experiment stops.
In PIV mode, the pre-run window is completed before the seeding air is turned on,
and the post-run window before the nebuliser chamber is flushed and the channel is
cleaned. Any seeding within these windows is counted too, as it is by the Spraytec.
The shared steps around a cough are in `ops_recording.py`.
Plotting code lives in `post_processing/ops_processing.py`, which can
also be run directly to view an existing ops file. Its
`plot_ops_counts_in_time()` plots the total count over all bins in time for one
or multiple `ops<N>.csv` files; after each run, all OPS units are plotted together
in `ops_counts_in_time.pdf` in the run folder.

After all runs (and after the Spraytec processing),
`plot_experiment_size_distributions()` makes `size_distributions.pdf` in every
run folder with OPS data. It compares the number size distributions of all OPS
units, and of the Spraytec for the runs that the Spraytec processing stored in
`metadata.json` (its scatter-averaged distribution, from the averages export in the
experiment's `spraytec` folder, matched to the run by its time stamp). Each
distribution is normalised by its own number of particles within the OPS range
(the outer bin edges of all units) and divided by the logarithmic bin width, dN/(N dlog10 D), so the
different bins of both instruments compare directly; only the Spraytec bins with
their geometric centre in the OPS range are used. The thin panel on the right
shows, per instrument, the particles above the last bin edge as a percentage of those within
the OPS range, on its own logarithmic axis. An instrument without any particles
within the OPS range in a run is left out of that run's plot and of the median, with
a warning. `size_distributions_all_runs.pdf` in
the experiment folder shows the same for the median per bin of each instrument over
the runs (test runs left out; the legend gives the number of runs, and the medians
are not normalised again), and `size_distributions_all_runs_log.pdf` the same on a
logarithmic y-axis (4 decades, `LOG_DISTRIBUTION_DECADES` in `ops_processing.py`). Each OPS has the same colour in all
OPS plots (`ops_color()`: OPS<N> gets categorical colour N + 1), and the Spraytec
has the blue of its number distributions. Running `ops_processing.py` directly
asks for an experiment folder and makes these plots; pass `averages_path` to
`plot_experiment_size_distributions()` for an experiment without the averages in
its `spraytec` folder. If the run folders have Spraytec exports but `metadata.json`
has no Spraytec runs (the Spraytec processing failed or was not run), a warning is
printed and the plots are made without the Spraytec; run `spraytec_processing.py`
and then `ops_processing.py` again. After that, `plot_experiment_ops_counts()` makes
`ops_counts_all_runs.pdf` in the experiment folder: the total count per sample in
time of every run, one panel per OPS unit, like `spraytec_obscuration_all_runs.pdf`
(with more than five runs they are overlaid in one colour), with the trigger as a
dashed line at t = 0 and the median of the runs per time step. The OPS samples once
per second at a different fraction of a second in each run, so the median groups
the samples by the whole second in which they end and is drawn at their mean time;
test runs are drawn but left out of the median. Running `ops_processing.py` directly
makes this plot as well. Last, `plot_experiment_ops_size_distributions()` makes
`ops_size_distributions_all_runs.pdf` in the experiment folder: the counts per bin
of all OPS units on a linear y-axis, summed over each run's `ops<N>.csv` and not
normalised. Each run is a transparent area in the colour of its OPS, and the median
per bin of each OPS is a line; test runs are left out. A thin panel on the right
shows the particles above the last bin edge in the same way, one bar per OPS.
`ops_size_distributions_all_runs_log.pdf` shows the same on a logarithmic y-axis, from 0.1 (so
a single count shows) to two decades above the power of ten at or above the highest
bin (room for the legend); the log y-axis of `size_distributions_all_runs_log.pdf`
runs from one power of ten to another in the same way. Device identity, settings,
connection information and position of each OPS go in the experiment metadata
under `devices.ops.OPS<N>`. This includes `log_set_name`, the name the OPS gives
the data set it also logs to its own memory (for example `TEST_012`), so a file
saved from the touchscreen to a USB stick can be matched to the experiment.
The instrument's humidity field is a
placeholder and is not an ambient humidity measurement. Unit measurements in
the CSV are read after each bin sample and are not necessarily simultaneous.

The instrument is configured to log for `max_recording_s` seconds (default
7200), which must cover the whole experiment. Before connecting, `cough.py` warns
when it is shorter than `OPS_RECORDING_S_PER_RUN` (5 min, in `devices/ops.py`)
times the number of runs, the film test run included; press Enter to continue
anyway or Ctrl+C to cancel and raise it. Reaching that limit, missing
samples, or communication errors abort the run rather than
silently producing incomplete data. Instrument logging consumes its internal
storage.
See the [OPS manual](https://kenelec.com.au/wp-content/uploads/2016/06/TSI_3330_Opticle_Particle_Sizer_Manual.pdf).

### Processing settings and processing again

The settings of the processing after an experiment are in the config, in
`[devices.spraytec.processing]` and `[devices.ops.processing]`. All are optional:

| Setting | Default | Used for |
| --- | --- | --- |
| spraytec `obscuration_threshold_percent` | 0.5 | `filter_obsc` averages, medians, arrival time |
| spraytec `cv_threshold_ppm` | 0.5 | `filter_cv` averages |
| spraytec `residual_threshold_percent` | 5 | `filter_res` averages |
| spraytec `time_range_start_s`, `time_range_end_s` | no limit | samples in our own averages and medians |
| spraytec `pre_cough_window_s`, `post_cough_window_s` | 0.08 | pre- and post-cough values, arrival time |
| spraytec `arrival_nr_std` | 5 | arrival time |
| ops `time_range_start_s`, `time_range_end_s` | no limit | samples in the OPS size distributions |
| ops `do_not_trust_above_um` | 4 | sizes above it are greyed out in the OPS plots (still counted) |

The time ranges are in seconds relative to the trigger (negative is before it). For
the Spraytec, the trigger is the marked sample in the export. The all-runs plots
of the obscuration and Cv shade the time range, and the other plots state it in their
subtitle. It does not change the average made by the Spraytec software, the peaks or
the arrival time. An OPS sample takes 1 s and counts when it ends in the range; the
range must include at least 1 s of `pre_run_s` to `post_run_s`. The plots of the OPS
counts in time always show all samples.

The processing reads the settings from `configuration` in `metadata.json`, and uses the
defaults (`DEFAULT_SPRAYTEC_PROCESSING` and `DEFAULT_OPS_PROCESSING`) for experiments
without them. To process an experiment again with other settings, set the constants at
the top of `scripts/reprocess_experiment.py` and run it:

```shell
python scripts/reprocess_experiment.py
```

It asks for the experiment folder, replaces **all** processing settings in
`metadata.json` by the constants (and prints the old and new values), and makes the
plots after an experiment again, over the old ones, with their PNGs. Own averages that
no longer have any samples are removed. The measured data and the copy of the config
TOML do not change, so that TOML still has the original settings.

### Spraytec processing

After the Spraytec exports are saved in the run folders, `cough.py` runs
`post_processing/spraytec_processing.py` on the whole experiment. Run that file
directly to select an experiment folder and process it again; while it is being
developed, its `__main__` block writes into `test_output/<experiment>` (git-ignored)
instead of the experiment folder. If processing fails at the end of an experiment, a
warning is printed and the experiment still finishes. The run information is written
to `metadata.json` before any plot is made, so a failing plot does not keep the
Spraytec out of the OPS comparison (see below).

Each run export (`run<N>/spraytec/spraytec_<timestamp>.csv`) has one row per sample
(1 ms). A warning is printed if a file holds more than one `Lot Value` or `Event`,
that is, more than one measurement. Columns with (Average), (Std), (Min) or (Max),
the low-precision duplicates, and the Rosin-Rammler parameters are not used. All
y-ranges and colour ranges are shared by the runs of one experiment. Scattering,
backgrounds and transmission are red-brown; the size distribution and Cv are blue
(so the Spraytec contrasts with the OPS units in the OPS comparison plots); the fit
is grey. Time axes show all samples against the time since the Spraytec trigger, with
the unit on the last tick. When the SOP has a negative experiment delay, the measurement
starts before the trigger: the axis then starts below zero (at -1 s for -1000 ms), and the
trigger at t = 0 is a dashed line, as in the OPS plots. The plots in time of a run (`spraytec_transmission_cv.pdf`,
`spraytec_distr_nr_in_time.pdf`, `spraytec_scattering_in_time.pdf`, ...) are a bit
wider (`TIME_FIGURE_SIZE`, 9.45 x 5 inch) and have their plot area at the same place in
the page (`TIME_AXES_RECT`), with or without a colour bar, second y-axis or side
panel, so you can flip between them. `spraytec_distr_nr_in_time.pdf` and
`spraytec_distr_vol_in_time.pdf` have the run's scatter-averaged distribution as a
side panel between the plot and the colour bar, turned a quarter (diameter up, share
per bin to the right, up to the round tick above the shared range of the average
distributions, with vertical gridlines); each bar is filled with its colour on the
colour bar. The average distributions have their plot area at one place too
(`AVERAGE_AXES_RECT`), so the number and volume versions line up. The background
plots are smaller (`BACKGROUND_FIGURE_SIZE`, 8 x 3.5 inch). Colour bars end at a round value: the
distribution in time at a round tick (100% if the data come close), the scattering
at a power of ten. Percentages are written with the % sign against the number
(0.5%), unlike other units.

The scatter-data averages are read from `spraytec/<experiment>_averages.csv` (see
above). For an experiment without them in the experiment folder, the `__main__`
block asks for the export (the original `.txt` also works), or pass `averages_path`
to `process_spraytec_experiment`. Without any averages export (when the Spraytec
software failed to make it, or you cancel the file dialog), a warning is printed and
everything else is processed:
- the plots that show only the scatter-averaged results are left out
  (`spraytec_distr_<nr|vol>_avg_scatter_log.pdf`,
  `spraytec_average_scattering_scatter.pdf`,
  `spraytec_distr_<nr|vol>_avg_all_runs_scatter[_log].pdf`,
  `spraytec/spraytec_distr_nr_area_vol_avg_all_runs_scatter_log.pdf` and
  `spraytec_scatter_averages_in_time.pdf`);
- the side panel of `spraytec_distr_<nr|vol>_in_time.pdf` shows the run's own
  average of the `filter_obsc` samples instead, with the summary weighting (empty
  when the run has no such samples), as its subtitle says;
- the comparisons show only the own averages, with "no Spraytec average" in their
  subtitle, and `spraytec_obscuration_cv_in_time.pdf` has no open circles;
- `scatter_average` of each run and `scatter_averages_csv` in the metadata are
  `null`.

To add the averages later, copy the export into the experiment's `spraytec` folder
as `<experiment>_averages.csv` and process the experiment again. More than one
`*_averages.csv` there is an error. The file has the same columns as the run exports,
with one row per run. Each row is matched to the run whose first and last sample
enclose its time stamp (it carries the time of the run's last sample); a run without
exactly one average is an error. The settings in the averages are compared with those
of the run export (allowing for rounding noise), and a warning is printed if they
differ.

```text
experiment_dir/
|-- metadata.json                       (Spraytec settings added, see below)
|-- spraytec_obscuration_cv_in_time.pdf
|-- spraytec_obscuration_all_runs.pdf
|-- spraytec_cv_all_runs.pdf
|-- spraytec_pre_post_cough.pdf
|-- spraytec_cough_arrival_time.pdf
|-- spraytec_scatter_averages_in_time.pdf
|-- spraytec_distr_<nr|vol>_avg_all_runs_scatter[_log].pdf
|-- spraytec/                           (also holds the SSOP and SMEA copies)
|   |-- <experiment>_averages.csv       (scatter-data averages of all runs)
|   |-- spraytec_background.csv         (light/dark background and Dc per detector, per run)
|   |-- spraytec_background_light.pdf
|   |-- spraytec_background_dark.pdf
|   |-- spraytec_distr_nr_area_vol_avg_all_runs_scatter_log.pdf  (number, area and volume together)
|   `-- averaged_distributions/         (own averages and comparisons)
|       |-- spraytec_distr_<nr|vol>_avg_all_runs.pdf           (comparison of the six averages)
|       |-- spraytec_distr_<nr|vol>_avg_all_runs_<filter>.pdf
|       `-- log/                        (log versions of all distributions above)
|           `-- spraytec_distr_<nr|vol>_avg_all_runs[_<filter>]_log.pdf
`-- run1/
    |-- spraytec_transmission_cv.pdf
    |-- spraytec_residual_detectors.pdf
    |-- spraytec_distr_<nr|vol>_in_time.pdf  (with the scatter-averaged distribution)
    `-- spraytec/
        |-- spraytec_<timestamp>.csv    (the export itself)
        |-- spraytec_percentiles_moments.pdf
        |-- spraytec_below_10um_span.pdf
        |-- spraytec_scattering_in_time.pdf
        |-- spraytec_summed_scattering_in_time.pdf
        |-- spraytec_average_scattering_scatter.pdf
        `-- averaged_distributions/     (own averages and comparisons)
            |-- spraytec_distr_<nr|vol>_avg.pdf          (comparison of the six averages)
            |-- spraytec_distr_<nr|vol>_avg_<filter>.pdf
            |-- spraytec_average_scattering.pdf          (comparison of the six averages)
            |-- spraytec_average_scattering_<filter>.pdf
            `-- log/
                `-- spraytec_distr_<nr|vol>_avg[_<filter>|_scatter]_log.pdf
```

Distribution plots are named `spraytec_distr_<nr|vol>_<avg|in_time>[_<filter>][_log].pdf`:
`nr` for the number and `vol` for the volume distribution, `<filter>` one of the
five own sample selections below, and `scatter` for the Spraytec's own average. The
plots of all runs have `_all_runs` after `avg`. Only the Spraytec's own
scatter-averaged results are outside `averaged_distributions`; the comparisons are
named without a filter, so they are listed first. The `_log` versions are in the
`log` folder of `averaged_distributions`, except the one of
`spraytec_distr_<nr|vol>_avg_all_runs_scatter.pdf`, which is next to it in the
experiment folder.

**Sample selections.** Each run is averaged over five selections of samples, each
in its own plot (all limited to the time range in the processing settings, if set):

- `filter_obsc`: samples with an obscuration (100% minus the transmission) above
  `obscuration_threshold_percent` (0.5%). This is the main selection: the medians
  and the obscuration plots use it. The threshold is in the titles and legends
  ("obscuration > 0.5%").
- `filter_cv`: samples with a volume concentration above `cv_threshold_ppm`
  (0.5 ppm). Can also select samples when the obscuration stays below its threshold.
- `filter_res`: samples with a fit residual below `residual_threshold_percent` (5%), so
  only samples whose scattering is described well by their size distribution.
- `filter_bg`: samples whose scattering, summed over detectors 1-36, is above the
  summed light background. This also catches thin spray that hardly lowers the
  transmission, mostly in the tail of the cough.
- `all`: all samples, without selection.

**Scatter-averaged results.** The sixth way to average is that of the Spraytec
software: it averages the scattering of the run and fits one size distribution to
it. It leaves out samples without a concentration (Cv = 0, transmission at or above
100%), so not always all samples are used; the share used is printed in the plot
subtitles. In the test data, the averaged scattering is within about 1% of an
unweighted mean of the samples used, so the "concentration-weighted" option seems
to do little more than leave out these samples. Each run shows the scatter-averaged
distribution in the side panel of `spraytec_distr_<nr|vol>_in_time.pdf` (and on a log
axis in `spraytec_distr_<nr|vol>_avg_scatter_log.pdf`), the scatter-averaged
scattering in `spraytec_average_scattering_scatter.pdf` (with the light background),
and a comparison of the six ways in `averaged_distributions`:
`spraytec_distr_<nr|vol>_avg.pdf` (the own averages with the summary weighting, see
below) and `spraytec_average_scattering.pdf` (the own averages unweighted). In the
comparisons, the Spraytec average is a thick line drawn on top, in the colour of the
other quantity so it differs in hue (red-brown among the blue distributions, blue
among the red-brown scattering); the own averages go from dark (`filter_obsc`) to light
(`all`). The comparison legends give the number of samples of each selection. For
all runs together, `spraytec_distr_<nr|vol>_avg_all_runs_scatter.pdf` shows each
run's scatter-averaged distribution as an area and their median per bin as a black
line, so one deviating run does not set its shape (the medians are not scaled, so
they need not add up to 100%), and `averaged_distributions/spraytec_distr_<nr|vol>_avg_all_runs.pdf`
compares that median with the pooled own averages of the five selections.
`spraytec/spraytec_distr_nr_area_vol_avg_all_runs_scatter_log.pdf` shows that median
as a number, surface area and volume distribution on one log-log plot (only a log
version). They are the same distribution weighted by d^0, d^2 and d^3, so it shows
how the weighting moves the peak: a volume peak at large droplets is no number peak,
because dividing by d^3 is a line of slope -3 on log-log axes, and the number only
rises where the volume rises faster than d^3 (in the test data only at the foot of
the large-droplet mode, around 30-40 µm).
`spraytec_scatter_averages_in_time.pdf` shows per run, in clock time, the obscuration
of the averaged scattering, the share of samples used, the Cv and the fit residual,
with the range (min to max) of the samples used as a separate bar. The value can lie
outside that range: averaging removes noise, so the fit residual of the averaged
scattering, for example, can be lower than that of every sample. The value and (Average) columns of the export
are those of the averaged scattering; (Std), (Min) and (Max) are over the samples
used. The averaged transmission is that of the averaged detector-0 signal, not the
mean transmission of the samples.

**Pre- and post-cough values and arrival time.** The samples in the first
`pre_cough_window_s` (80 ms) are taken before the cough reaches the measurement
volume, those in the last `post_cough_window_s` (80 ms) after it has passed (a
warning is printed if any of these is above the obscuration threshold). Their mean
and standard deviation of the obscuration, summed scattering and Cv are stored per
run; the post-cough values show what the cough leaves behind (droplets still in the
beam, or on the windows). The cough arrives at the first later sample whose summed
scattering is more than `arrival_nr_std` (5) standard deviations above the pre-cough
mean. The arrival time is only reported for runs with samples below the transmission
threshold, otherwise a noise peak would be reported. A warning is printed if samples
below the threshold fall inside the pre-cough window. `spraytec_transmission_cv.pdf`
shades the pre-cough window and marks the arrival. `spraytec_summed_scattering_in_time.pdf`
shows the summed scattering with the light-background and arrival levels.
`spraytec_pre_post_cough.pdf` (experiment folder) shows the pre-cough (solid line,
circles) and post-cough values (dashed line, squares) of all runs in clock time, with
the standard deviation as error bars, to show drift of the laser, background or
windows during the experiment. Its y-axes run from a round tick below the data to
one above it. `spraytec_cough_arrival_time.pdf` shows the arrival time of all runs.

The Spraytec measures the background once when the SOP starts, so all runs usually
share it and it is plotted once, per detector as a filled area. If runs differ, each run gets its own background
plots (`spraytec_background_light_run1.pdf`, ...). The light background is already
corrected for the dark background (manual p. 2-6). Detector 0 (laser power) and the
monitor are printed in the background plot titles.

In the residual plot, the detector axis runs exactly from 0 to 36. The residual axis
gets the same number of intervals (4 or 6), so the gridlines match.

**Volume and number distributions.** The size bins of the export (run exports and
averages alike) always hold the volume per bin (%), also when the SOP reports
number-based percentiles (Dn): D[4,3] computed from the bins as volume fractions
equals the exported D[4,3]. Every distribution plot is made twice: as a volume
distribution (`vol`, the bins as they are) and as a number distribution (`nr`, the
bins converted when they are read, n_i ~ v_i / d_i^3 with d_i the geometric bin
centre; this reproduces the exported Dn(10), Dn(50) and Dn(90)). The surface area
distribution (a_i ~ v_i / d_i) is only used in the plot of all three. The bins are
equally wide in log d (15 per decade), so the percentage per bin is proportional to
dN/dlog10 d (and dV/dlog10 d). The percentiles in
`spraytec_percentiles_moments.pdf` are those of the SOP (Dn or Dv). Samples without a
distribution (all bins zero) are left out of the averages.

The averaged size distribution of each run is shown unweighted, weighted by Cv, and
weighted by the number concentration of each sample, on a linear and a log y-axis
(the log axis spans `LOG_DISTRIBUTION_DECADES` (8) decades: dividing by d^3 alone
spans 9 decades between 1 and 1000 µm, so with fewer decades the number distribution
of the large droplets falls below the axis). Like all log-log plots (also those of
the OPS), the log axis runs from one power of ten to another: its top is the power
of ten at or above the highest bin, peaks included (`decade_above()`), so no bin is
cut off and no value is printed. The log range is shared by the same plots as the
linear one (all plots of a run, or all plots of all runs, per distribution kind),
but set apart from it. On the linear axis, bins
above `PEAK_CUTOFF_PERCENT` (45%) and
peaks in a single bin (more than `SINGLE_BIN_PEAK_FACTOR` (3) times both neighbours)
do not set the y-range: they are cut off at the frame, with an arrow in the bin
pointing out of the frame. Their value is printed in bold beside the peak, against
the frame, in the colour of the curve and the font size of the subtitles: on the left of a
single peak, and on the outer sides of a double peak. Where there is no room (a curve
or the legend in the way), it goes inside the bin under the arrow, in bold, as large
as fits. The same goes for the side panel of the distribution in time, with below
and above instead of left and right. Both steps come from `tcm_utils.plot_style`
(`max_without_peaks` for the y-range, `annotate_cut_off_bins` for the labels). The number concentration is
Cv times the sum of each bin's volume fraction divided by its droplet volume, from
the binned volume distribution (bin centres are the geometric mean of the edges). The averaged scattering is shown
unweighted and Cv-weighted, with the light background, also for each selection.

The plots of all runs together are in the experiment folder.
`spraytec_obscuration_cv_in_time.pdf` uses clock time, like the other experiment
summary plots. For each run it shows the peak obscuration (100% minus the
transmission) and peak Cv at the time they occurred, connected between runs, and
the median of the samples below the threshold as a horizontal dash, and the
scatter-averaged value as an open circle. It has two panels: the upper one (two
thirds of the height) shows only the peaks, the lower one the medians and
scatter-averaged values. The upper panel's obscuration axis starts where the lower
one ends; its Cv axis is cut off at the same fraction of its range, so the Cv ticks
fall on the gridlines (its bottom can therefore lie above where the lower Cv axis
ends). Each side is labelled once, at the centre of both panels; only the lower
panel has the time axis.
`spraytec_obscuration_all_runs.pdf` overlays the obscuration of all runs in time,
with the legend in one row at the top centre. Its y-axis runs to the first round tick
above the highest peak (not matched to the Cv, as in the plot above). Its inset zooms
in on the passing spray: the time range holds the central
`INSET_FRACTION` (98%) of the obscuration above the threshold (and above 5% of the
second-highest peak, `INSET_MIN_PEAK_FRACTION`), summed
over all runs, plus a 10% margin. There is no inset when that is more than a third of
the time axis (`INSET_MAX_TIME_FRACTION`). The height is set by the second-highest peak, so
one outlier run is cut off. `spraytec_cv_all_runs.pdf` shows the volume
concentration of all runs in the same way, with the Cv threshold. `averaged_distributions/spraytec_distr_<nr|vol>_avg_all_runs_<filter>.pdf`
exists for each of the five selections. It shows the average distribution of each
run as a transparent area and, as a black line, the average of all selected samples
of the experiment pooled together (not the mean of the run averages). Both are
number-weighted for the number distribution and Cv-weighted for the volume
distribution.
The all-runs plots share one y-range, and the per-run average plots share
another. With more than `MAX_RUNS_IN_COLOUR` (5) runs, the runs in the all-runs
plots are no longer told apart: they are overlaid in one colour with some
transparency, and share one legend entry. Titles of plots of a selection of samples
state that selection on a smaller, italic second line.

In `metadata.json`, `runtime.devices.spraytec.software_settings` holds the Spraytec
settings in groups (`user_defined`, `experiment_settings`, `scattering_model`,
`hardware`, `distribution_fitting`, `spray_profile` (not used), `alarms`,
`user_notes`), plus `distribution_type` (number or volume, from Dn/Dv). A warning is
printed if runs differ; the first run is stored. `runtime.devices.spraytec.runs`
holds per run the export name, first/last sample time and number of samples,
`Lot`/`Event`, the background and detector ranges, the minimum transmission and
maximum Cv with their times, the number of samples below the transmission threshold
(100% minus the obscuration threshold), above the Cv threshold, below the residual threshold
and above the light background (all within the time range), `trigger_time_in_export_s` (the
trigger in the time column of the export; all other times are relative to the trigger,
but before 15 December 2026 they were relative to the start of the measurement), the summed light background, `arrival_time_s`,
`pre_cough` and `post_cough` (means and standard deviations), and the median obscuration and Cv of
the samples below the threshold. Its `scatter_average` holds the Spraytec average of
the run (`null` without an averages export): time stamp, `Lot`/`Event`, `trigger` and `duration_s` of the averaged
interval, `nr_samples` used and `nr_samples_percent` (of the run's samples), and
`derived_parameters` (transmission, percentiles, fraction below 10 µm, D[4,3],
D[3,2], Cv, span and residual, each with `value`, `std`, `min` and `max`).
`runtime.devices.spraytec.processing` records the processing settings that were used
(see above; before 15 December 2026 the obscuration threshold was stored as
`transmission_threshold_percent`), the name of the averages file
(`scatter_averages_csv`) and how the averages were made (`scatter_averaging`).

## Config and metadata extension guide

Define each setting in its Pydantic model in
`src/tcm_control/initialise_config.py`, including its description, default,
validation and optional `required_for` condition. The entire resolved config
is automatically included in metadata. Read the value where it is used in
`cough.py`; runtime measurements still belong in `build_run_metadata`.
Existing prompt conditions are `mode`, `always`, `film`, `ops`, `spraytec`,
`clean_tubes`, and `clean_repetition`. Use an optional field with a default of
`None` for a value that should be prompted when its condition applies.

Settings are grouped under `experiment`, `run`, `film`, `piv`, `droplet`,
`devices`, and `geometry`. Older config and metadata paths must be updated to
match this layout. `[run.clean_channel]` groups the `wetting`, `air_bursts`,
and `drying` settings. Vertical-stage motion defaults are defined in
`devices/vertical_stage.py`, rather than the experiment config.

The documented `src/tcm_control/config/config_template.toml` is generated from
the models. Regenerate it after changing the schema (this overwrites the
template). Entries marked optional with a default use that value when omitted;
other entries describe prompting or optional behavior:

```shell
python -m tcm_control.config.regenerate_template
```

To generate a separate template without overwriting an existing file:

```shell
python -m tcm_control.initialise_config path/to/new_config.toml
```

To create a config without comments, run
`python -m tcm_control.config.generate_empty_config` and enter a filename. It
is saved in the config directory, with `.toml` added if needed. The template
preserves defaults and sections, writes unset fields as empty strings, and does
not overwrite an existing file.

Missing tank pressure and other required values are prompted only when needed.
Leave the series directory empty to select it, or set it to `"None"` to disable
saving. If tube cleaning is selected (asked right after connecting the pump),
missing cleaning volumes and rates are prompted then. Invalid configured values fail validation; prompted values are
validated again before use.

### Camera ROI

To set up the camera, light and film detection, run
`python scripts/camera_live_view.py`. The live view opens at the top left of
the screen after the first frame. The camera controls open to its right with
the **Controls** button, and the film measurement window opens there too (below
the camera controls when they are open) when the film measurement is switched
on. Closing the live view ends the program; closing the camera controls only
hides them, and closing the film measurement window hides it and switches the
measurement off:

- **Camera live view**: the image at its true pixel size; the window follows
  the image and cannot be stretched. Below the image: mean grey level,
  saturated and black pixels, a focus measure (higher is sharper), image size
  and frame rate, and buttons to zoom in steps from 25 % to 400 % and to save
  a snapshot, with the annotations drawn on it (tick box, on by default) or
  as the plain frame at full bit depth, and the **Controls** button. This is
  the same window as the other camera views (see below).
- **Camera controls** (hidden until **Controls**): exposure, gain, LED brightness, flip and ROI. Drag a
  slider, or type a value and press Enter. Buttons for full frame or cropped
  ROI, the film measurement on or off, **Reset** to go back to the starting
  camera settings, and **Update defaults**.
- **Film measurement**: the scale (greyed out unless **Edit** is ticked) and
  the `[film.detection]` settings (film side, Canny thresholds, crossing
  tolerance, averaging and fit widths, background extension, contact ROI, edge
  detection ROI), with each ROI
  grouped under its own header.
  The window opens when the film measurement is switched on in the camera
  controls (or with `l`); switched off, it stays open but greyed out (except
  for the print button). Then take an
  empty-channel picture, or open one from a file (taken with the current ROI
  and flip), to measure the film live, with the height and angle (or why they
  failed) shown in the window; the other settings are usable from then on.
  Switching the measurement off and on again uses the last empty-channel
  picture. **Measure burst** takes `[film] nr_film_images` pictures
  right after each other and measures them as an experiment does
  (`record_film_measurement`): a new `<time>_film_burst` folder in the
  snapshot folder gets the pictures and a copy of the empty-channel picture in
  `camera/`, the processed images, and `film_measurement.csv` and
  `film_measurement_images.csv` in `tcm/`. The mean height and contact angle
  with their spread show in the window. With another camera ROI or flip than the picture was taken with,
  the measurement pauses until they are set back or a new picture is taken.
  Switching the film side
  mirrors the contact and edge ROIs. **Reset** goes back to the starting detection
  settings and scale; it leaves the measurement on or off. The contact and edge
  ROIs go back to the part of the image they started on, cut to the current
  camera ROI, or to the whole cropped image if that part is outside it.

The contact ROI is drawn in magenta and the edge detection ROI in orange, in
every view, the saved processed images included. They count
from the cropped image, so when you change the camera ROI they move along to
stay on the same part of the image, and shrink where the new crop cuts into
them. Values counted from the far edge stay negative and an end of `0` stays
the full extent; a shrunk ROI does not grow back when the crop is widened
again (use **Reset** in the film measurement window).

Every button has a key, underlined on the button, which works in all three
windows except while typing in a text field: `+`/`-` zoom, `c` camera controls, `f` full frame or
cropped ROI, `s` snapshot, `a` snapshot with or without annotations, `r`/`u`
reset or update defaults of the camera controls, `l` film measurement on or
off, `t` take an empty-channel picture, `o` open an empty-channel image from a
file, `m` measure a burst, `b` binarised view with the contact ROI, `p` print settings, `e`/`d`
reset or update defaults of the
film measurement settings, and `q` or `Esc` quit (`Esc` also while typing). Printing (and quitting)
gives `[devices.camera]` and `[film.detection]` blocks to copy into the
experiment TOML; changes are not saved anywhere else. All ROIs take
negative values, counted from the far edge as in the TOML; switching the film
side mirrors the contact and edge ROIs' x ranges by swapping and negating them
(`[256, -64, 640, -15]` becomes `[256, -64, 15, -640]`). Snapshots and
empty-channel pictures go to `.temp/camera_live_view`.

The live view starts from the config defaults, the values an experiment uses
when its TOML leaves `[devices.camera]` and `[film.detection]` out; set
`CONFIG_PATH` at the top of the script to start from an experiment TOML
instead. **Update defaults** in either window lists the values that differ
from the current defaults and, after you type `y` in the terminal, writes them
as the new defaults: `[devices.camera]` (LED, exposure, gain, ROI, flip) and
`[film.detection]` in `src/tcm_control/initialise_config.py`, and the scale in
`DEFAULT_SCALE_MM_PER_PX` in `src/tcm_control/devices/camera.py`. The template
is regenerated; commit the changed files to keep the new defaults. The windows
wait while the terminal asks.

Set `[devices.camera].led_brightness` between `0` and `1` for the preview,
film and PIV snapshots, and cleaning checks. The defaults of all
`[devices.camera]` settings are in `CameraInputs` in `initialise_config.py`
(which **Update defaults** in the live view writes). Code that runs without an
experiment config uses them too: `Camera()` without exposure, ROI, flip or
gain, and the light in `take_snapshot`, the layer preview, `make_liquid_film`
and `clean_channel` without a `brightness`.
`camera_exposure_us` sets the exposure in microseconds for both preview frames
and snapshots; the camera applies it when opened.

Set `[devices.camera].camera_gain_db` to a number to configure gain in
dB, or omit it to leave the camera's gain unchanged. The configured value is
included in run metadata. For direct use, pass `gain_db=...` to `Camera` or
call `camera.set_gain(...)`. Supported gain limits depend on the camera.

Set `[devices.camera].roi` to `[y_start, y_end, x_start, x_end]` in
pixels. End coordinates are exclusive; `0` means the full extent, and negative
coordinates count from the image edge. The default `[0, 0, 0, 0]` saves the
full frame. The image is cropped after capture, and the configured ROI is saved
in metadata under `configuration.devices.camera.roi`.

Set `[devices.camera].flip` to `"vertical"`, `"horizontal"`, or `"both"`
to flip the image after cropping. The default is `"vertical"`; set it to an
empty string for no flip. The selected setting is also saved in metadata.

Camera snapshots are saved as TIFF files. Explicit `output_path` values must
end in `.tif` or `.tiff`.

Live preview defaults to enabled. Set `[devices.camera].live_preview`
to `false` to disable the local window during
film infusion, withdrawal and settling. The light stays on while the window is
open when the preview is enabled. Close the window or press `Esc` to continue without the preview. The
provisional film height and contact angle are shown below the image, with
buttons to zoom (`+`, `-`) and to save the camera frame as a TIFF snapshot
(`s`) in the `snapshots` subfolder of the run's camera folder. The
background and final snapshots and saved final measurement are unchanged.
During layer creation, additional TIFF snapshots are saved after infusion,
after the intermediate settling period, and after withdrawal, whether or not
live preview is enabled. They use the camera's current output directory.
When data saving is disabled, film and PIV snapshots are stored in `.temp` in
the repository root. If `.temp` or `.logs` contains files at the end of any
experiment, you are asked once whether to delete both folders; press Enter to
keep them or type `y` to delete them. `.logs` holds console logs left by aborted
experiments, but also run logs (`.csv`) saved there by separate scripts such as
`scripts/upload_flow_curve.py`; the prompt shows how many `.csv` files there are.
After an aborted experiment, the next completed one asks. To clean up without an
experiment, run `python -m tcm_control.post_processing.temporary_files`.
With priming, the window first shows the "priming" phase: the detection ROI
outlined in orange, the changed pixels in red and the changed fraction below
the image; after the switch it continues as the normal layer preview.
Live thickness and contact angle use the background plate and camera scale;
they are provisional and may be unavailable or inaccurate while the contour
is forming. Preview frames are only saved as snapshots. A desktop display is required.

All camera views (`scripts/camera_live_view.py`, the layer preview, the channel
cleaning check and the plain live view of `python -m tcm_control.imaging`) use
the same window from `src/tcm_control/camera_window.py`: the image at its true
pixel size with a status line and zoom, snapshot and **Controls** buttons below
it. In the live view script and the channel cleaning check, **Controls** opens
the camera controls (exposure, gain, LED brightness, flip and ROI). The cleaning
check shows the channel live, so you can look closer with other settings; those
changes are temporary: when the check closes, the camera goes back to its config
settings, so the pictures that are measured always follow the config. In the
layer preview the button is greyed out, and the plain live view has no controls.

Film height is averaged around the highest contour point. The averaging range
is shifted at the edges of the edge detection ROI and must contain a contour
point in every column.
`[film.detection].film_height_average_width_px` sets the width (128 by
default).
The processed image shows the standard deviation of both the plate and film
levels in pixels. The thickness error is their root sum square, scaled to mm;
it assumes independent level errors and excludes calibration uncertainty.
If either measurement fails, the other is still recorded; unavailable values
are left blank in the measurement CSV. Final measurements emit warnings,
while live preview does not.
Omit `scale_mm_per_px` to use the camera module's default calibration.

To rerun the film analysis on a finished experiment (with other settings or
after an algorithm change), set the constants in the `__main__` block of
`src/tcm_control/liquid_film.py` and run `python src/tcm_control/liquid_film.py`.
It starts from the experiment's own detection settings (older experiments:
film on the right, with the settings stored in `runtime.processing.film_height`);
`DETECTION_CHANGES` changes some of them for this rerun, for example
`{"contact_angle_fit_width_px": 20}`.
It overwrites each run's film CSVs and processed images (keeping the original
measurement time; older single-picture runs are read too), stores the settings
used under `runtime.processing.film_height.detection` in `metadata.json` (with
a `reprocessed` timestamp; `configuration` keeps the settings the experiment
was run with) and redraws
`film_height_contact_angle.pdf`. With `MODE = "images"` it instead measures
bursts of loose test images from `control/test_images/from_run/` (`TEST_BURSTS`, with
their detection settings in `TEST_IMAGE_DETECTION`), writing the same CSVs and
processed images per burst to `test_images/output/`.


## VS Code workspace settings
This repository tracks only `.vscode/settings.json` for shared Python run/interpreter behavior.
Keep other `.vscode` files local (they are ignored by `.gitignore`) unless the team explicitly decides to share them.

## Troubleshooting
### How to change the display name of a COM port on Windows?
Source: https://superuser.com/questions/1511278/how-to-change-com-port-name-in-device-manager-while-inserting-external-device
1. Open Device Manager
2. Browse to the COM Port or device you're interested in changing
3. Right click the device and select "Properties"
4. Select the "Details" tab
5. In the "Property" box, select "Container ID"
6. Copy the "Value" presented
7. Open the Registry editor a. MUST now back up the registry in case you boff something and need a road home.
8. Select the "Edit" menu once your registry is loaded
9. Select "Find" a. insert the copied value into the "Find What?" box. b. select the "Find Next" button. c. You may have to select "Find Next" several times until you find the registry entry you're looking for. You'll know you have the correct registry entry when you come across one that contains the REG_SZ value Name of "Friendly Name."
10. Double-click the "Friendly Name" icon. This will open an editable box for you to change the name of the item. In my case, when I change the friendly name of a COM port I only change the name and not the COM port number. This does have the potential to get gummed up if you aren't careful with what you do.
11. After you make your change, exit the registry editor and close the Device Manager.
12. Open the Device Manager and you should see that device's friendly name changed to what you desired. Hope this helps...

### Trouble with pressure sensor readout?
See https://github.com/Dennis-van-Gils/MIKROE_4_20mA_RT_Click/tree/main/docs

### Aspect ratio
Scale= Distance_pixels_x/ known_length_x
Aspect_ratio = known_length_y/ distpix_y (with scale conversion)