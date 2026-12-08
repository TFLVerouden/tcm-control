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
`run1`, `run2`, etc. for multiple runs. The run log CSV and its plot are saved
directly in that folder (there is no `run_logs` subfolder). For example:

```text
experiment_dir/
|-- metadata.json
|-- film_height_contact_angle.pdf  (film mode)
|-- temperature_humidity.pdf
|-- run1/
|   |-- log1_YYMMDD_HHMMSS.csv
|   |-- pressure_and_valve_in_time.pdf
|   |-- electronics_timing.pdf
|   `-- temperature_humidity.csv
`-- run2/
    |-- log2_YYMMDD_HHMMSS.csv
    |-- pressure_and_valve_in_time.pdf
    |-- electronics_timing.pdf
    `-- temperature_humidity.csv
```

Experiment-wide files such as the config copy, flow curve, comments, and
console log remain in `experiment_dir`. The example filenames are timestamped;
the exact run-log names can vary. When calling device methods directly,
`run()` and `receive_run_log()` save into the `output_dir` you provide.
`detect_droplets_and_run()` treats `output_dir` as the experiment folder and
saves a batch into separate `run`/`runN` folders. Droplet experiment mode itself
is not yet implemented.

After all runs, `post_processing/metadata_summary_plots.py` makes summary plots of
the experiment. `temperature_humidity.pdf` shows the temperature (left axis) and
relative humidity (right axis) in time: circles are the readings before each run
(`temperature_humidity.csv`), triangles the reading before a test run (a folder with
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

Film and PIV runs also contain OPS data when OPS recording is enabled. Both
contain camera images of the empty channel, after the cough and after cleaning
(when bursts are configured). Film runs also contain images of the layer and
the film measurement. After the layer is made, `[film] nr_film_images` pictures
(default 5) are taken right after each other with the light kept on, saved as
`final_film_1.tif` … `final_film_<n>.tif` (`final_film.tif` for one picture).
Each picture is measured separately and gets its own processed image,
`liquid_film_measurements_<n>.png` (`liquid_film_measurements.png` for one).
`film_measurement_images.csv` has one row per picture: its film level and its
standard deviation, film height and rim-based error, contact angle, contact
method, film threshold, and any failure messages. `film_measurement.csv` has one
summary row: paths relative to the run folder for the background, original and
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
in quadrature; no height error includes camera scale uncertainty. Algorithm settings and detection
choices are recorded under `runtime.processing.film_height` in `metadata.json`.
Film measurements are no longer duplicated in the experiment metadata. SprayTec
measurements are exported after the experiment and matched chronologically to
run folders only if the counts agree and the timestamps are unambiguous.
Otherwise, new measurements are saved in `spraytec_unmatched` in the experiment
folder and a warning is printed. For saved SprayTec experiments, set
`ssop_file_path` and `smea_file_path` under `[devices.spraytec]`, or leave them
empty to select the files. The SSOP is copied to the experiment's `spraytec`
folder during setup; the SMEA is copied there after you confirm that the
SprayTec has finished exporting. Before the SOP is started, you are asked to
confirm that the SprayTec windows are clean or indicate that this has not been
checked. Source and copied paths are recorded in metadata. SMEA files larger than 100 MB
produce a warning before copying.

The SprayTec measurement-volume position is stored relative to the trachea exit,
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
default is `true`. When saving is enabled, its data is stored in the legacy
`test_run_after_tube_cleaning` folder; it does not trigger external instruments
or record OPS data and is not included in SprayTec run matching.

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
yet, a double beep sounds and you are asked as before. The changed fraction is
printed each time, so you can tune both thresholds. Each cleaning is recorded in
`metadata.json` under `runtime.channel_cleaning`, with the `run` (`"test"` for
the film test run), the number of `attempts`, whether it was `auto_approved`,
and the last `changed_pixel_fraction` (`null` when no comparison was made).

For direct use, `clean_channel(tcm, camera=...)` displays snapshots; omit
`camera` to inspect without one. Set `redo_on_request=False` to skip the
confirmation; close the snapshot window manually in that case. Pass
`reference_image_path` (with `pixel_threshold` and `max_changed_fraction`) to
enable the automatic check. The function returns a dict with `attempts`,
`auto_approved` and `changed_pixel_fraction`. With both the
cycle count and drying duration set to zero, cleaning and inspection are
skipped. The standalone `scripts/clean_channel.py` uses the camera by default;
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
the 16 size channels, the number-concentration alarm threshold, and the pre-
and post-run times around the cough trigger. The alarm threshold is optional;
without it, `DEFAULT_ALARM_THRESHOLD` in `devices/ops.py` (4000 particles/cm3)
is used. After all devices are connected,
every OPS starts recording continuously to `ops/ops<N>_full.csv` in
the experiment folder until the end of the experiment (one-second samples).
It then goes through the units one at a time, since there is one zero filter:
for each OPS it asks whether a zero measurement has already been done, and if
not, asks you to fit the filter, records `zero_duration_s` seconds as
`ops/ops<N>_zero.csv`, plots it, warns if any bin accumulates more than
`zero_max_counts` counts, and asks you to remove the filter again.
Each trigger is marked on every OPS in the `trigger_elapsed_s` column of its
full recording; after each run, the interval from `pre_run_s` before to
`post_run_s` after the trigger is copied to `ops<N>.csv` in the run folder,
with a `time_since_trigger_s` column, and plotted as a summed size
distribution (`ops<N>_accumulated.pdf`; bins above `DO_NOT_TRUST_ABOVE_UM` in
`devices/ops.py` are shaded grey). If any OPS fails, the experiment stops.
In PIV mode, the pre-run window is completed before the seeding air is turned on,
and the post-run window before the nebuliser chamber is flushed and the channel is
cleaned. Any seeding within these windows is counted too, as it is by the SprayTec.
The shared steps around a cough are in `ops_recording.py`.
Plotting code lives in `post_processing/size_distribution_plots.py`, which can
also be run directly to view an existing ops file. Its
`plot_ops_counts_in_time()` plots the total count over all bins in time for one
or multiple `ops<N>.csv` files; after each run, all OPS units are plotted together
in `ops_counts_in_time.pdf` in the run folder. Device identity, settings,
connection information and position of each OPS go in the experiment metadata
under `devices.ops.OPS<N>`. This includes `log_set_name`, the name the OPS gives
the data set it also logs to its own memory (for example `TEST_012`), so a file
saved from the touchscreen to a USB stick can be matched to the experiment.
The instrument's humidity field is a
placeholder and is not an ambient humidity measurement. Unit measurements in
the CSV are read after each bin sample and are not necessarily simultaneous.

The instrument is configured to log for `max_recording_s` seconds (default
7200), which must cover the whole experiment. Reaching that limit, missing
samples, or communication errors abort the run rather than
silently producing incomplete data. Instrument logging consumes its internal
storage. The previous user-calibration values, including shape correction 0.0,
are retained with user calibration disabled; the manual documents 0.1-3.0
for shape correction, so verify that the instrument accepts this setting.
See the [OPS manual](https://kenelec.com.au/wp-content/uploads/2016/06/TSI_3330_Opticle_Particle_Sizer_Manual.pdf).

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
saving. If tube cleaning is selected, missing cleaning volumes and rates are
prompted then. Invalid configured values fail validation; prompted values are
validated again before use.

### Camera ROI

Set `[devices.camera].led_brightness` between `0` and `1` for the preview,
film and PIV snapshots, and cleaning checks. The default is `1.0`.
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
Live thickness and contact angle use the background plate and camera scale;
they are provisional and may be unavailable or inaccurate while the contour
is forming. Preview frames are not saved. A desktop display is required.

Film height is averaged around the highest contour point. The averaging range
is shifted at image edges and must contain a contour point in every column.
`FILM_HEIGHT_AVERAGE_WIDTH_PX` in `src/tcm_control/liquid_film.py` sets the
width (128 by default) and is saved in run metadata.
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
It overwrites each run's film CSVs and processed images (keeping the original
measurement time; older single-picture runs are read too), updates `runtime.processing.film_height` in
`metadata.json` (with a `reprocessed` timestamp) and redraws
`film_height_contact_angle.pdf`. With `MODE = "images"` it instead measures
bursts of loose test images from `control/test_images/` (`TEST_BURSTS`),
writing the same CSVs and processed images per burst to `test_images/output/`.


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