"""Experiment configuration, validation, prompting and template generation."""

from __future__ import annotations

import argparse
import json
import re
import tomllib
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, field_validator, model_validator

from tcm_utils.file_dialogs import pick_file, ensure_directory_path
from tcm_utils.io_utils import prompt_input
from tcm_control.devices.camera import DEFAULT_SCALE_MM_PER_PX, validate_flip, validate_gain, validate_roi
from tcm_control.devices.ops import (
    DEFAULT_ALARM_THRESHOLD, DEFAULT_MAX_RECORDING_S, DEFAULT_REFRACTIVE_INDEX_IMAGINARY,
    DEFAULT_REFRACTIVE_INDEX_REAL, DEFAULT_SHAPE_CORRECTION_FACTOR, validate_bin_boundaries)
from tcm_control.devices.cough_machine import (
    DEFAULT_CLEAN_CYCLE_COUNT,
    DEFAULT_CLEAN_DRYING_DURATION_S,
    DEFAULT_CLEAN_DRYING_VALVE_CURRENT_MA,
    DEFAULT_CLEAN_PRESSURE_BAR,
    DEFAULT_CLEAN_VALVE_OPEN_DURATION_S,
    MAX_PRESSURE_BAR,
)
from tcm_control.post_processing.ops_processing import DEFAULT_OPS_PROCESSING
from tcm_control.post_processing.spraytec_processing import DEFAULT_SPRAYTEC_PROCESSING


NonNegative = Annotated[float, Field(ge=0)]
Positive = Annotated[float, Field(gt=0)]
Pressure = Annotated[float, Field(ge=0, le=MAX_PRESSURE_BAR)]


def setting(description: str, *, default: Any = None, required_for: str | None = None) -> Any:
    """Define one setting's default, documentation and conditional prompt."""
    return Field(default=default, description=description,
                 json_schema_extra={"required_for": required_for})


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    @model_validator(mode="before")
    @classmethod
    def empty_optional_values(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        # Empty numeric/choice fields mean missing; empty strings retain their own semantics.
        return {
            key: None if (item == "" and key in cls.model_fields
                          and type(None) in get_args(cls.model_fields[key].annotation)
                          and str not in get_args(cls.model_fields[key].annotation)) else item
            for key, item in value.items()
        }


class Experiment(Settings):
    name: str | None = setting(
        "Experiment name; leave empty to be prompted when saving (optional).")
    mode: Literal["film", "piv", "droplet"] | None = setting(
        "Experiment mode: \"film\", \"piv\" or \"droplet\".", required_for="mode")
    save_data: StrictBool = setting(
        "Save experiment data to disk.", default=True)
    series_directory: str | None = setting(
        "Series directory; leave empty to select one.")

    @field_validator("name", "series_directory")
    @classmethod
    def strip_optional_text(cls, value: str | None) -> str | None:
        return value.strip() or None if value is not None else None


class Run(Settings):
    nr_runs: int = setting("Number of coughs in the experiment.", default=1)
    multi_run_interval_s: float = setting(
        "Wait between runs in seconds.", default=0.0)
    confirm_before_starting_next_run: StrictBool = setting(
        "Ask for confirmation before each subsequent run.", default=True)
    test_run: StrictBool = setting(
        "Run a test cough before the film experiment, whether or not tubes were cleaned.", default=True)
    flow_curve_csv_path: str | None = setting(
        "Flow-curve path or name; leave empty to select a CSV.")
    wait_before_run_ms: float = setting(
        "Controller pre-trigger wait in milliseconds.", default=0.0)
    debug_mode: StrictBool = setting(
        "Enable cough-machine debug mode.", default=False)
    fan_speed_during_experiment: Annotated[float, Field(ge=0, le=1)] = setting(
        "Speed (0-1) of the fan in the electronics box during the experiment, until the "
        "final cleaning; 0 turns it off.", default=0.0)

    @field_validator("nr_runs")
    @classmethod
    def at_least_one_run(cls, value: int) -> int:
        return max(1, value)

    @field_validator("flow_curve_csv_path")
    @classmethod
    def normalize_flow_curve(cls, value: str | None) -> str | None:
        return value.strip() or None if value is not None else None


class Tank(Settings):
    pressure_bar: Pressure | None = setting(
        "Tank pressure in bar.", required_for="always")
    settling_time_s: float = setting(
        "Pressure settling timeout in seconds.", default=60.0)
    avg_window_s: float = setting(
        "Pressure averaging window in seconds.", default=5.0)
    tolerance_bar: float = setting("Pressure tolerance in bar.", default=0.05)
    poll_interval_s: float = setting(
        "Pressure polling interval in seconds.", default=0.2)
    intermediate_diff_bar: float | None = setting(
        "Intermediate pressure difference in bar; set together with intermediate_time_s.")
    intermediate_time_s: float | None = setting(
        "Intermediate pressure hold time in seconds; set together with intermediate_diff_bar.")

    @model_validator(mode="after")
    def paired_intermediate_settings(self) -> Tank:
        if (self.intermediate_diff_bar is None) != (self.intermediate_time_s is None):
            raise ValueError(
                "intermediate_diff_bar and intermediate_time_s must be set together")
        return self


class Wetting(Settings):
    wetting_duration_s: NonNegative = setting(
        "Wetting duration in seconds.", default=0.0)
    wetting_pressure_bar: Pressure = setting(
        "Wetting pressure in bar.", default=DEFAULT_CLEAN_PRESSURE_BAR)
    wetting_valve_current_ma: Positive = setting(
        "Wetting valve current in mA.", default=14.0)
    nebuliser_fill_time_s: NonNegative = setting(
        "Nebuliser filling time in seconds.", default=60.0)
    nebuliser_pressure_bar: Positive = setting(
        "Nebuliser pressure in bar.", default=0.1)


class AirBursts(Settings):
    burst_repetitions: Annotated[int, Field(ge=0)] = setting(
        "Number of cleaning bursts.", default=DEFAULT_CLEAN_CYCLE_COUNT)
    burst_duration_s: Positive = setting(
        "Burst duration in seconds.", default=DEFAULT_CLEAN_VALVE_OPEN_DURATION_S)
    burst_pressure_bar: Pressure = setting(
        "Burst pressure in bar.", default=DEFAULT_CLEAN_PRESSURE_BAR)
    cleaning_nozzle_enabled: StrictBool = setting(
        "Also blow air through the cleaning nozzle (\"Henry\") at the front of the machine "
        "during each burst, to remove droplets there.", default=False)
    cleaning_nozzle_lead_s: NonNegative = setting(
        "Time in seconds that the cleaning nozzle opens before the main valves; with 0 "
        "the main valves follow after about 0.2 s of serial overhead.", default=0.0)
    cleaning_nozzle_close_before_end_s: NonNegative = setting(
        "Time in seconds that the cleaning nozzle closes before the main valves, so it "
        "does not blow droplets back into the channel.", default=0.5)

    @model_validator(mode="after")
    def cleaning_nozzle_opens(self) -> AirBursts:
        # The nozzle must be open for some time: it opens lead_s before the main
        # valves and closes close_before_end_s before they close
        if (self.cleaning_nozzle_enabled and self.cleaning_nozzle_lead_s + self.burst_duration_s
                - self.cleaning_nozzle_close_before_end_s <= 0):
            raise ValueError(
                "cleaning_nozzle_close_before_end_s must be smaller than "
                "cleaning_nozzle_lead_s + burst_duration_s, otherwise the cleaning nozzle "
                "never opens")
        return self


class Drying(Settings):
    drying_duration_s: NonNegative = setting(
        "Drying duration in seconds.", default=DEFAULT_CLEAN_DRYING_DURATION_S)
    drying_pressure_bar: Pressure | None = setting(
        "Drying pressure in bar; omit to use burst pressure.")
    drying_valve_current_ma: Positive = setting(
        "Drying valve current in mA.", default=DEFAULT_CLEAN_DRYING_VALVE_CURRENT_MA)


class CleanChannel(Settings):
    confirm_clean: StrictBool = setting(
        "After each cleaning in film and PIV runs, show the channel and wait for confirmation "
        "that it is clean; false continues directly.", default=True)
    auto_approve: StrictBool = setting(
        "With confirm_clean, compare the channel after cleaning with the previous run's "
        "cleaned_channel image and continue without asking when they match; otherwise "
        "ask.", default=True)
    auto_approve_pixel_threshold: NonNegative = setting(
        "Grey-level difference (0-255 for 8-bit images) above which a pixel counts as "
        "changed in the automatic cleaning check.", default=20.0)
    auto_approve_max_changed_fraction: Annotated[float, Field(ge=0, le=1)] = setting(
        "Largest fraction of changed pixels (0-1) for which the channel is approved "
        "automatically.", default=0.0001)
    wetting: Wetting = Field(default_factory=Wetting)
    air_bursts: AirBursts = Field(default_factory=AirBursts)
    drying: Drying = Field(default_factory=Drying)


class NebuliserFlush(Settings):
    flush_duration_s: NonNegative = setting(
        "Nebuliser chamber flush duration in seconds.", default=5.0)
    flush_pressure_bar: Pressure = setting(
        "Nebuliser chamber flush pressure in bar.", default=0.3)


class Nebuliser(Settings):
    nebulisers_enabled: StrictBool = setting(
        "Turn on the nebulisers; set to false to run with seeding airflow only (no particles).",
        default=True)
    fill_time_s: NonNegative = setting(
        "Nebuliser filling time in seconds.", default=60.0)
    pressure_bar: Positive = setting("Nebuliser pressure in bar.", default=0.1)
    pre_run_start_s: NonNegative = setting(
        "Nebulisation time before the cough in seconds.", default=0.0)
    post_run_finish_s: NonNegative = setting(
        "Nebulisation time after the cough in seconds.", default=0.0)
    flush: NebuliserFlush = Field(default_factory=NebuliserFlush)


class RunSettings(Run):
    tank: Tank = Field(default_factory=Tank)
    clean_channel: CleanChannel = Field(default_factory=CleanChannel)


class Droplet(Settings):
    nr_droplets_to_skip_before_recording: Annotated[int, Field(ge=0)] = setting(
        "Droplets to skip before recording in droplet mode.", default=0)


class Syringe(Settings):
    syringe_vendor_code: str | None = setting(
        "Syringe vendor code.", required_for="film")
    syringe_volume_mL: Positive | None = setting(
        "Syringe volume in mL.", required_for="film")
    syringe_diameter_mm: Positive | None = setting(
        "Syringe diameter in mm.", required_for="film")
    syringe_gang: Annotated[int, Field(gt=0)] | None = setting(
        "Number of syringes in the gang.", required_for="film")
    syringe_force_percent: Annotated[float, Field(gt=0, le=100)] | None = setting(
        "Pump force in percent, in multiples of 10.", required_for="film")

    @field_validator("syringe_vendor_code")
    @classmethod
    def nonempty_vendor(cls, value: str | None) -> str | None:
        return value.strip() or None if value is not None else None

    @field_validator("syringe_force_percent")
    @classmethod
    def force_step(cls, value: float | None) -> float | None:
        if value is not None and value % 10:
            raise ValueError("syringe force must be a multiple of 10")
        return value


def _prompt_syringe_profile(syringe: Syringe, contexts: set[str]) -> None:
    """Fill unspecified film syringe settings from a selectable profile."""
    if "film" not in contexts or all(
            getattr(syringe, name) is not None for name in Syringe.model_fields):
        return

    lookup_path = (
        Path(__file__).resolve().parent
        / "devices" / "lookup_tables" / "syringes.toml"
    )
    profiles = tomllib.loads(
        lookup_path.read_text(encoding="utf-8"))["profiles"]
    profile_items = list(profiles.items())

    print("Syringe settings are incomplete. Select a syringe profile:")
    for index, (name, profile) in enumerate(profile_items, start=1):
        print(
            f"  {index}. {name}: {profile['vendor_code']} "
            f"{profile['volume_ml']:g} mL, {profile['diameter_mm']:g} mm, "
            f"gang {profile['gang']}, force {profile['force_percent']:g}%"
        )
    selection = prompt_input(
        "Type the profile number (fills only unspecified syringe settings) and press ENTER...",
        value_type="int", min_value=1, max_value=len(profile_items),
    )
    profile = profile_items[selection - 1][1]
    profile_values = {
        name: profile[key]
        for name, key in (
            ("syringe_vendor_code", "vendor_code"),
            ("syringe_volume_mL", "volume_ml"),
            ("syringe_diameter_mm", "diameter_mm"),
            ("syringe_gang", "gang"),
            ("syringe_force_percent", "force_percent"),
        )
        if getattr(syringe, name) is None
    }
    updated = Syringe.model_validate(
        {**syringe.model_dump(), **profile_values})
    for name in Syringe.model_fields:
        setattr(syringe, name, getattr(updated, name))


class Layer(Settings):
    film_settling_time_s: Annotated[int, Field(ge=0)] | None = setting(
        "Film settling time in seconds.", required_for="film")
    infuse_volume_ml: NonNegative | None = setting(
        "Volume infused to make the layer in mL.", required_for="film")
    infuse_rate_ml_min: Positive | None = setting(
        "Layer infusion rate in mL/min.", required_for="film")
    withdraw_volume_ml: NonNegative | None = setting(
        "Volume withdrawn to make the layer in mL.", required_for="film")
    withdraw_rate_ml_min: Positive | None = setting(
        "Layer withdrawal rate in mL/min.", required_for="film")


class CleanTubes(Settings):
    volume_ml_layer: NonNegative | None = setting(
        "Initial tube-cleaning infusion volume in mL.", required_for="clean_tubes")
    rate_ml_min_layer: Positive | None = setting(
        "Initial tube-cleaning rate in mL/min.", required_for="clean_tubes")
    volume_ml_repetition: NonNegative | None = setting(
        "Volume per tube-cleaning repetition in mL.", required_for="clean_repetition")
    rate_ml_min_repetition: Positive | None = setting(
        "Tube-cleaning repetition rate in mL/min.", required_for="clean_repetition")
    repetitions: Annotated[int, Field(ge=0)] = setting(
        "Number of tube-cleaning repetitions.", default=0)


class Priming(Settings):
    rate_ml_min: Positive | None = setting(
        "Slow infusion rate in mL/min while filling the tubes until the camera sees liquid "
        "come out at the substrate; then the layer infusion starts.", required_for="priming")
    detection_roi: tuple[int, int, int, int] | None = setting(
        "Area [y_start, y_end, x_start, x_end] of the camera image watched for the liquid, "
        "around the place where it first comes out; end 0 means full extent, negative "
        "values count from the edge. [250, 0, 450, 850] since 14 December 2026.",
        required_for="priming")
    blur_ksize: Annotated[int, Field(ge=1)] = setting(
        "Size in pixels of the Gaussian blur applied to the frames and the background "
        "before comparing them; must be odd.", default=5)
    pixel_threshold: Annotated[int, Field(ge=0, le=255)] = setting(
        "Grey-level change (0-255) above which a pixel counts as changed.", default=20)
    min_changed_fraction: Annotated[float, Field(gt=0, le=1)] = setting(
        "Fraction of the detection ROI that must change for the liquid to count as seen.",
        default=0.001)
    consecutive_frames: Annotated[int, Field(ge=1)] = setting(
        "Number of frames in a row that must show the change.", default=2)

    @field_validator("detection_roi", mode="before")
    @classmethod
    def check_detection_roi(cls, value: object) -> tuple[int, int, int, int] | None:
        return None if value is None else validate_roi(value)

    @field_validator("blur_ksize")
    @classmethod
    def check_blur_ksize(cls, value: int) -> int:
        if value % 2 == 0:
            raise ValueError("blur_ksize must be odd (for example 5).")
        return value


class FilmDetection(Settings):
    film_side: Literal["left", "right"] = setting(
        "Side of the camera image the film is on; the contact point is on the other side. "
        "\"left\" since the camera moved to the other side of the film (10 December 2026), "
        "\"right\" before.", default="left")
    canny_thr1: Annotated[int, Field(ge=0, le=255)] = setting(
        "Lower threshold for Canny edge detection.", default=0)
    canny_thr2: Annotated[int, Field(ge=0, le=255)] = setting(
        "Upper threshold for Canny edge detection.", default=255)
    plate_height_crossing_tolerance_px: Annotated[int, Field(ge=0)] = setting(
        "Largest vertical distance between film rim and plate for the contact point, in pixels.",
        default=2)
    film_height_average_width_px: Annotated[int, Field(ge=1)] = setting(
        "Number of columns around the highest rim point averaged for the film height.",
        default=128)
    contact_point_roi: tuple[int, int, int, int] = setting(
        "Contact search area [y_start, y_end, x_start, x_end] in the camera image; end 0 means "
        "full extent, negative values count from the edge. Mirror it when changing film_side: "
        "[256, -64, 15, 640] for the film on the right.", default=(158, -42, 512, -16))
    edge_detection_roi: tuple[int, int, int, int] = setting(
        "Area [y_start, y_end, x_start, x_end] of the camera image in which the plate and film "
        "edges are detected, for example to leave out the end of the channel; edges and grey "
        "levels outside it are ignored. Same rules as contact_point_roi; [0, 0, 0, 0] is the "
        "whole image.", default=(0, -42, 0, -16))
    plate_background_extension_px: Annotated[int, Field(ge=0)] = setting(
        "Pixels by which dark plate features of the empty channel are extended before "
        "subtracting it from the film image.", default=1)
    contact_angle_fit_width_px: Annotated[int, Field(ge=1)] = setting(
        "Columns from the contact point into the film used for the contact angle fit.",
        default=12)

    @field_validator("contact_point_roi", "edge_detection_roi", mode="before")
    @classmethod
    def check_contact_roi(cls, value: object) -> tuple[int, int, int, int]:
        return validate_roi(value)


class Film(Settings):
    nr_film_images: Annotated[int, Field(ge=1)] = setting(
        "Number of film pictures taken right after each other; film height and "
        "contact angle are averaged over them, with their spread as error.", default=5)
    prime_until_detected: StrictBool = setting(
        "Fill the tubes slowly ([film.priming]) until the camera sees liquid at the substrate, "
        "and count the layer infusion from that moment; false counts it from the start, "
        "with an unknown liquid level in the tubes.", default=False)
    layer: Layer = Field(default_factory=Layer)
    priming: Priming = Field(default_factory=Priming)
    clean_tubes: CleanTubes = Field(default_factory=CleanTubes)
    detection: FilmDetection = Field(
        default_factory=FilmDetection,
        description="Film height and contact angle detection; tuned on the camera images of "
                    "December 2026. scripts/camera_live_view.py shows the effect live.")


class PIV(Settings):
    nebuliser: Nebuliser = Field(default_factory=Nebuliser)


class CameraInputs(Settings):
    led_brightness: Annotated[float, Field(ge=0, le=1)] = setting(
        "Cough machine LED lamp brightness (between 0 and 1).", default=0.4)
    camera_exposure_us: Annotated[int, Field(gt=0)] = setting(
        "Camera exposure in microseconds.", default=16000)
    camera_gain_db: float | None = setting(
        "Camera gain in dB.", default=1.0)
    roi: tuple[int, int, int, int] = setting(
        "ROI [y_start, y_end, x_start, x_end]; end 0 means full extent.", default=(497, -127, 0, 0))
    flip: Literal["vertical", "horizontal", "both"] | None = setting(
        "Camera flip; empty disables it.", default="vertical")
    scale_mm_per_px: Positive | None = setting(
        "Camera calibration in mm per pixel.", default=DEFAULT_SCALE_MM_PER_PX, required_for="film")
    live_preview: StrictBool = setting(
        "Show the live film preview.", default=True)

    @field_validator("roi", mode="before")
    @classmethod
    def check_roi(cls, value: object) -> tuple[int, int, int, int]:
        return validate_roi(value)

    @field_validator("flip", mode="before")
    @classmethod
    def check_flip(cls, value: object) -> str | None:
        return validate_flip(None if value == "" else value)

    @field_validator("camera_gain_db", mode="before")
    @classmethod
    def check_gain(cls, value: object) -> float | None:
        return validate_gain(value)


class SpraytecPosition(Settings):
    x_ruler_mm: float | None = setting(
        "Stage x (along-airflow) ruler reading in mm; leave empty to prompt.")
    y_ruler_mm: float | None = setting(
        "Stage y (cross-airflow) ruler reading in mm; leave empty to prompt.")
    spraytec_target_z_mm: float | None = setting(
        "Target Spraytec z (height) in mm; leave empty to prompt.")


class SpraytecGeometry(Settings):
    x_ruler_zero_mm: float | None = setting(
        "Stage x (along-airflow) ruler zero reading in mm.", required_for="spraytec")
    y_ruler_zero_mm: float | None = setting(
        "Stage y (cross-airflow) ruler zero reading in mm.", required_for="spraytec")
    z_lift_zero_mm: float | None = setting(
        "Lift z (height) screen zero reading in mm.", required_for="spraytec")
    position: SpraytecPosition = Field(default_factory=SpraytecPosition)


class TimeRange(Settings):
    @model_validator(mode="after")
    def start_before_end(self) -> TimeRange:
        if (self.time_range_start_s is not None and self.time_range_end_s is not None
                and self.time_range_start_s >= self.time_range_end_s):
            raise ValueError("time_range_start_s must be smaller than time_range_end_s")
        return self


class SpraytecProcessing(TimeRange):
    obscuration_threshold_percent: Annotated[float, Field(ge=0, lt=100)] = setting(
        "Samples with an obscuration above this value (in percent) are averaged in the "
        "filter_obsc plots and used for the medians.",
        default=DEFAULT_SPRAYTEC_PROCESSING["obscuration_threshold_percent"])
    cv_threshold_ppm: NonNegative = setting(
        "Samples with a volume concentration Cv above this value (in ppm) are averaged in "
        "the filter_cv plots.", default=DEFAULT_SPRAYTEC_PROCESSING["cv_threshold_ppm"])
    residual_threshold_percent: Positive = setting(
        "Samples with a fit residual below this value (in percent) are averaged in the "
        "filter_res plots.",
        default=DEFAULT_SPRAYTEC_PROCESSING["residual_threshold_percent"])
    time_range_start_s: float | None = setting(
        "Start of the time range of the samples in our own averages, in seconds relative to "
        "the trigger (negative is before it); leave empty for no limit. The average made by "
        "the Spraytec software is not affected.",
        default=DEFAULT_SPRAYTEC_PROCESSING["time_range_start_s"])
    time_range_end_s: float | None = setting(
        "End of that time range, in seconds relative to the trigger; leave empty for no "
        "limit.", default=DEFAULT_SPRAYTEC_PROCESSING["time_range_end_s"])
    pre_cough_window_s: Positive = setting(
        "First part of each measurement, before the cough arrives, in seconds; gives the "
        "pre-cough values and the noise level for the arrival time.",
        default=DEFAULT_SPRAYTEC_PROCESSING["pre_cough_window_s"])
    post_cough_window_s: Positive = setting(
        "Last part of each measurement, after the cough has passed, in seconds; gives the "
        "post-cough values.", default=DEFAULT_SPRAYTEC_PROCESSING["post_cough_window_s"])
    arrival_nr_std: Positive = setting(
        "The cough arrives when the summed scattering is this many standard deviations above "
        "its pre-cough mean.", default=DEFAULT_SPRAYTEC_PROCESSING["arrival_nr_std"])


class Spraytec(Settings):
    enabled: StrictBool = setting(
        "Enable Spraytec recording (any mode).", default=False)
    append_file_path: str | None = setting(
        "Spraytec append file; leave empty to select it.")
    ssop_file_path: str | None = setting(
        "Spraytec SSOP file; leave empty to select it.")
    smea_file_path: str | None = setting(
        "Spraytec SMEA file; leave empty to select it.")
    processing: SpraytecProcessing = Field(
        default_factory=SpraytecProcessing,
        description="Processing after the experiment; scripts/reprocess_experiment.py can "
                    "change these settings afterwards.")

    @field_validator("append_file_path", "ssop_file_path", "smea_file_path")
    @classmethod
    def normalize_file_path(cls, value: str | None) -> str | None:
        return value.strip().replace("\\", "/") or None if value is not None else None


# OPS position keys are numbered: position_ops1, position_ops2, ...
OPS_POSITION_KEY = re.compile(r"position_ops([1-9][0-9]*)")


class OPSGeometry(Settings):
    """One ``position_ops<N>`` key per OPS; each key enables that device."""
    # The number of OPS units is free, so keys are not fixed fields
    model_config = ConfigDict(extra="allow")
    # Extra lines for the generated template, since there are no fields to render
    template_lines: ClassVar[tuple[str, ...]] = (
        "# Position description per OPS, one key per device (position_ops1, position_ops2, ...);",
        "# leave a value empty to prompt. Device IPs are read from .config/connections.ini [ip_addresses].",
        'position_ops1 = ""',
    )

    @model_validator(mode="before")
    @classmethod
    def check_position_keys(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        # Only numbered position keys are allowed; descriptions are stripped
        for key in value:
            if not OPS_POSITION_KEY.fullmatch(key):
                raise ValueError(
                    f"Unexpected key {key!r} in [geometry.ops]; "
                    "use position_ops1, position_ops2, ...")
        return {key: str(item).strip() for key, item in value.items()}


def ops_positions(geometry: dict[str, Any]) -> dict[str, str]:
    """Return ``{"OPS<N>": position}`` for each configured OPS, ordered by N."""
    # Sort on the number itself, so OPS10 comes after OPS2
    numbered = sorted(
        (int(match.group(1)), value) for key, value in geometry.items()
        if (match := OPS_POSITION_KEY.fullmatch(key)))
    return {f"OPS{number}": value for number, value in numbered}


class OPSUserCalibration(Settings):
    refractive_index_real: Annotated[float, Field(ge=1)] = setting(
        "Particle refractive index (real part) for the OPS user calibration; 1.33 is water, as in the Spraytec.",
        default=DEFAULT_REFRACTIVE_INDEX_REAL)
    refractive_index_imaginary: NonNegative = setting(
        "Particle refractive index (imaginary part, absorption) for the OPS user calibration.",
        default=DEFAULT_REFRACTIVE_INDEX_IMAGINARY)
    shape_correction_factor: Annotated[float, Field(ge=0.1, le=3.0)] = setting(
        "Particle shape correction factor for the OPS user calibration; 1.0 is a sphere.",
        default=DEFAULT_SHAPE_CORRECTION_FACTOR)


class OPSProcessing(TimeRange):
    time_range_start_s: float | None = setting(
        "Start of the time range of the OPS samples in the size distributions, in seconds "
        "relative to the trigger (negative is before it), within pre_run_s and post_run_s; a "
        "1 s sample counts when it ends in the range. Leave empty for no limit.",
        default=DEFAULT_OPS_PROCESSING["time_range_start_s"])
    time_range_end_s: float | None = setting(
        "End of that time range, in seconds relative to the trigger; leave empty for no "
        "limit.", default=DEFAULT_OPS_PROCESSING["time_range_end_s"])
    do_not_trust_above_um: Positive = setting(
        "Sizes (in micrometres) above the bin edge closest to this value are greyed out in the "
        "OPS plots; they are still counted.",
        default=DEFAULT_OPS_PROCESSING["do_not_trust_above_um"])


class OPS(Settings):
    enabled: StrictBool = setting(
        "Enable OPS recording (any mode).", default=False)
    pre_run_s: NonNegative | None = setting(
        "Included OPS data before the cough trigger in each run's ops<N>.csv, in seconds.",
        required_for="ops")
    post_run_s: NonNegative | None = setting(
        "Included OPS data after the cough trigger in each run's ops<N>.csv, in seconds.",
        required_for="ops")
    zero_duration_s: Positive = setting(
        "Zero-measurement duration for OPS in seconds, recorded per OPS at the start of the experiment.",
        default=30.0)
    zero_max_counts: NonNegative = setting(
        "Number of counts to warn if any OPS bin accumulates more during the zero measurement.",
        default=20.0)
    max_recording_s: Annotated[int, Field(gt=0)] = setting(
        "Instrument logging duration in seconds; must cover the whole experiment.",
        default=DEFAULT_MAX_RECORDING_S)
    alarm_threshold: Annotated[float, Field(ge=0, le=10000)] = setting(
        "Concentration alarm threshold for OPS in particles/cm3.", default=DEFAULT_ALARM_THRESHOLD)
    bin_boundaries_um: list[float] | None = setting(
        "Bin boundaries (17x) in micrometres, from 0.3 to 10.", required_for="ops")
    user_calibration: OPSUserCalibration = Field(default_factory=OPSUserCalibration)
    processing: OPSProcessing = Field(
        default_factory=OPSProcessing,
        description="Processing after each run and after the experiment; "
                    "scripts/reprocess_experiment.py can change these settings afterwards.")

    @field_validator("bin_boundaries_um", mode="before")
    @classmethod
    def check_boundaries(cls, value: object) -> list[float] | None:
        return None if value is None else validate_bin_boundaries(value)

    @model_validator(mode="after")
    def time_range_is_recorded(self) -> OPS:
        # Checked before the experiment, because the plots after each run need samples.
        # The OPS samples once per second, so one second always holds a sample
        if self.pre_run_s is not None and self.post_run_s is not None:
            start, end = self.processing.time_range_start_s, self.processing.time_range_end_s
            first = -self.pre_run_s if start is None else max(start, -self.pre_run_s)
            last = self.post_run_s if end is None else min(end, self.post_run_s)
            if (start is not None or end is not None) and last - first < 1:
                raise ValueError(
                    "the time range in [devices.ops.processing] must include at least 1 s of "
                    f"the recorded window, {-self.pre_run_s:g} to {self.post_run_s:g} s "
                    "(pre_run_s and post_run_s)")
        return self


class Devices(Settings):
    syringe_pump: Syringe = Field(default_factory=Syringe)
    camera: CameraInputs = Field(default_factory=CameraInputs)
    spraytec: Spraytec = Field(default_factory=Spraytec)
    ops: OPS = Field(default_factory=OPS)


class Geometry(Settings):
    spraytec: SpraytecGeometry = Field(default_factory=SpraytecGeometry)
    ops: OPSGeometry = Field(default_factory=OPSGeometry)


class ExperimentConfig(Settings):
    experiment: Experiment = Field(default_factory=Experiment)
    run: RunSettings = Field(default_factory=RunSettings)
    geometry: Geometry = Field(
        default_factory=Geometry, description="Measurement geometry and positions.")
    film: Film = Field(default_factory=Film,
                       description="Settings used in film mode.")
    piv: PIV = Field(default_factory=PIV,
                     description="Settings used in PIV mode.")
    droplet: Droplet = Field(default_factory=Droplet,
                             description="Settings used in droplet mode.")
    devices: Devices = Field(default_factory=Devices,
                             description="Device configuration.")


def _prompt_required(model: Settings, contexts: set[str], prefix: str = "") -> None:
    """Resolve missing fields applicable to the current experiment or action."""
    for name, field in type(model).model_fields.items():
        value = getattr(model, name)
        path = f"{prefix}.{name}" if prefix else name
        if isinstance(value, Settings):
            _prompt_required(value, contexts, path)
            continue
        required_for = (field.json_schema_extra or {}).get("required_for")
        if value is not None or required_for not in contexts:
            continue
        while True:
            description = (field.description or "").strip().removesuffix(".")
            if description:
                description = description[0].lower() + description[1:]
            text = prompt_input(
                f'Type {description} ("config.{path}") and press ENTER...',
                value_type="string")
            candidate: Any = text
            if name == "bin_boundaries_um":
                candidate = [item.strip()
                             for item in text.strip("[]").split(",")]
            elif name == "detection_roi":
                try:
                    candidate = [int(item) for item in text.strip("[]").split(",")]
                except ValueError:
                    print("Type four whole numbers, for example 250, 0, 450, 850")
                    continue
            try:
                updated = type(model).model_validate(
                    {**model.model_dump(), name: candidate})
            except ValidationError as exc:
                print(f"Invalid value for {path}: {exc}")
                continue
            setattr(model, name, getattr(updated, name))
            break


def resolve_tube_cleaning(inputs: dict[str, Any]) -> dict[str, Any]:
    """Prompt for tube-cleaning values only when the operator selects cleaning."""
    cleaning = CleanTubes.model_validate(inputs)
    contexts = {"clean_tubes"}
    if cleaning.repetitions:
        contexts.add("clean_repetition")
    _prompt_required(cleaning, contexts, "film.clean_tubes")
    return cleaning.model_dump()


def _read_toml(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        # Preserve support for Windows paths entered without escaped backslashes.
        sanitized = re.sub(
            r'(^\s*(?:series_directory|append_file_path|ssop_file_path|smea_file_path)\s*=\s*")([^"\n]*)(")',
            lambda match: match.group(
                1) + match.group(2).replace("\\", "/") + match.group(3),
            text, flags=re.MULTILINE,
        )
        if sanitized == text:
            raise
        return tomllib.loads(sanitized)


def load_experiment_config(config_path: Path | str | None = None) -> dict[str, Any]:
    """Load TOML, resolve applicable required settings, and return runtime values."""
    if config_path is None:
        default_dir = Path(__file__).resolve().parent / "config"
        config_path = pick_file(
            key="tcm_experiment_config", title="Select experiment config TOML",
            filetypes=(("TOML files", "*.toml"), ("All files", "*.*")),
            default_dir=default_dir, start=default_dir,
        )
        if config_path is None:
            raise SystemExit("No config TOML selected.")
    config_file = Path(config_path)
    raw = _read_toml(config_file)

    # Disabled devices do not require or validate their device-specific inputs.
    experiment = Experiment.model_validate(raw.get("experiment", {}))
    _prompt_required(experiment, {"mode"}, "experiment")
    raw["experiment"] = experiment.model_dump()
    devices = raw.get("devices", {})
    if not isinstance(devices, dict):
        raise ValueError("Config [devices] must be a table.")
    mode = experiment.mode
    if mode == "piv":
        devices.pop("syringe_pump", None)
        raw.pop("film", None)
    geometry = raw.get("geometry", {})
    if not isinstance(geometry, dict):
        raise ValueError("Config [geometry] must be a table.")
    for name in ("ops", "spraytec"):
        device = devices.get(name, {})
        if isinstance(device, dict) and "enabled" in device and not isinstance(device["enabled"], bool):
            raise ValueError(
                f"Config [devices.{name}].enabled must be a boolean.")
        if isinstance(device, dict) and device.get("enabled", False) is False:
            devices[name] = {"enabled": False}
            geometry.pop(name, None)

    config = ExperimentConfig.model_validate(raw)
    contexts = {"always"}
    if config.experiment.mode == "film":
        contexts.add("film")
        if config.film.prime_until_detected:
            contexts.add("priming")
    # OPS and Spraytec can be enabled in every mode
    if config.devices.ops.enabled:
        contexts.add("ops")
        # At least one OPS must be listed for OPS recording to make sense
        if not ops_positions(config.geometry.ops.model_dump()):
            raise ValueError(
                "OPS is enabled but [geometry.ops] lists no devices; "
                "add position_ops1 (, position_ops2, ...).")
    if config.devices.spraytec.enabled:
        contexts.add("spraytec")
    _prompt_syringe_profile(config.devices.syringe_pump, contexts)
    _prompt_required(config, contexts)

    if config.experiment.save_data:
        selected = ensure_directory_path(
            config.experiment.series_directory, key="tcm_series_directory",
            title="Select series directory",
            start=Path(__file__).resolve().parent,
        )
        if selected is None:
            raise SystemExit("No series directory selected.")
        config.experiment.series_directory = str(selected)
    else:
        config.experiment.series_directory = None

    result = config.model_dump()
    result["experiment"]["config_file_path"] = config_file
    result["run"]["wait_before_run_us"] = int(
        config.run.wait_before_run_ms * 1000)
    return result


def render_config_template(*, include_comments: bool = True) -> str:
    """Generate a TOML template from the field definitions."""
    lines: list[str] = []

    def render(model: type[Settings], section: str, description: str | None = None) -> None:
        fields = model.model_fields
        leaves = [(name, field) for name, field in fields.items()
                  if not isinstance(field.annotation, type) or not issubclass(field.annotation, Settings)]
        indent = "    " * section.count(".")
        lines.append(f"{indent}[{section}]")
        if description and include_comments:
            lines.append(f"{indent}# {description}")
        if leaves:
            for name, field in leaves:
                if include_comments:
                    lines.append(f"{indent}# {field.description}")
                value = field.get_default(call_default_factory=True)
                if value is None:
                    if include_comments:
                        extra = field.json_schema_extra
                        required_for = extra.get("required_for") if isinstance(
                            extra, dict) else None
                        note = "prompted when required" if required_for else "optional; see description"
                        lines.append(f"{indent}# {name} =  # {note}")
                    else:
                        lines.append(f'{indent}{name} = ""')
                else:
                    default = json.dumps(value)
                    line = f"{indent}{name} = {default}"
                    if include_comments:
                        line += f"  # optional; default: {default}"
                    lines.append(line)
        # Sections without fixed fields (e.g. geometry.ops) supply their own lines
        for line in getattr(model, "template_lines", ()):
            if include_comments or not line.startswith("#"):
                lines.append(f"{indent}{line}")
        lines.append("")
        for name, field in fields.items():
            if isinstance(field.annotation, type) and issubclass(field.annotation, Settings):
                render(
                    field.annotation, f"{section}.{name}" if section else name, field.description)

    for name, field in ExperimentConfig.model_fields.items():
        render(field.annotation, name, field.description)
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Generate a documented experiment config template.")
    parser.add_argument(
        "output", type=Path, help="New TOML file to create (existing files are not overwritten).")
    args = parser.parse_args()
    with args.output.open("x", encoding="utf-8") as file:
        file.write(render_config_template())
