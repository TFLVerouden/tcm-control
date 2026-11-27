"""Tube-cleaning protocol combining syringe-pump and cough-machine steps."""

from typing import Any

from tcm_control.devices.camera import Camera
from tcm_control.devices.cough_machine import CoughMachine
from tcm_control.devices.syringe_pump import SyringePump
from tcm_control.clean_channel import clean_channel
from tcm_control.liquid_film import make_liquid_film
from tcm_utils.io_utils import prompt_yes_no


def clean_tubes(
    pump: SyringePump,
    camera: Camera,
    tcm: CoughMachine,
    tube_cleaning_inputs: dict[str, Any],
    layer_inputs: dict[str, Any],
    cleaning_inputs: dict[str, Any],
) -> None:
    """Run the configured syringe-pump and cough-machine tube-cleaning steps."""
    wetting_inputs = cleaning_inputs["wetting"]
    burst_inputs = cleaning_inputs["air_bursts"]
    drying_inputs = cleaning_inputs["drying"]
    # If no cleaning cycles are configured, there is no use for this
    if burst_inputs["burst_repetitions"] == 0:
        print("No cleaning cycles configured, skipping tube cleaning.")
        return

    try:
        volume_ml_layer = tube_cleaning_inputs["volume_ml_layer"]
        rate_ml_min_layer = tube_cleaning_inputs["rate_ml_min_layer"]
        volume_ml_repetition = tube_cleaning_inputs["volume_ml_repetition"]
        rate_ml_min_repetition = tube_cleaning_inputs["rate_ml_min_repetition"]
        repetitions = tube_cleaning_inputs["repetitions"]

        if repetitions > 0 and (
            volume_ml_repetition is None or rate_ml_min_repetition is None
        ):
            raise ValueError(
                "Repetition volume and rate are required when cleaning repetitions are enabled.")

        required_volume_ml = max(
            volume_ml_layer, volume_ml_repetition or 0)
        if prompt_yes_no(
            "Press ENTER to confirm the syringe is filled with > "
            f"{required_volume_ml} mL...",
            default=True,
        ):
            print(
                f"Started cleaning procedure by creating a liquid film")
            pump.infuse(
                volume_ml=volume_ml_layer,
                rate_ml_min=rate_ml_min_layer,
                log_info=False,
            )

            if repetitions > 0:
                assert volume_ml_repetition is not None
                assert rate_ml_min_repetition is not None
                try:
                    for i in range(repetitions):
                        print(
                            f"{'\r' if i else ''}Infuse/withdraw at {volume_ml_repetition} mL and "
                            f"{rate_ml_min_repetition} mL/min, repetition "
                            f"{i + 1}/{repetitions}",
                            end="",
                            flush=True,
                        )
                        pump.withdraw(
                            volume_ml=volume_ml_repetition,
                            rate_ml_min=rate_ml_min_repetition,
                            log_info=False,
                        )
                        pump.infuse(
                            volume_ml=volume_ml_repetition,
                            rate_ml_min=rate_ml_min_repetition,
                            log_info=False,
                        )
                finally:
                    print()
            else:
                print("SyringePump config has no clean_tubes steps")
    except Exception as exc:
        print(f"SyringePump ERROR: {exc}")
        raise

    # Clear residual liquid from the plate
    clean_channel(
        tcm,
        wetting_duration_s=wetting_inputs["wetting_duration_s"],
        wetting_pressure_bar=wetting_inputs["wetting_pressure_bar"],
        wetting_valve_current_ma=wetting_inputs["wetting_valve_current_ma"],
        nebuliser_fill_time_s=wetting_inputs["nebuliser_fill_time_s"],
        nebuliser_pressure_bar=wetting_inputs["nebuliser_pressure_bar"],
        burst_pressure_bar=burst_inputs["burst_pressure_bar"],
        burst_duration_s=burst_inputs["burst_duration_s"],
        burst_repetitions=1,
        show_prints=False,
        redo_on_request=False,
    )

    # Form a layer to level the liquid in the tubes before the first run
    make_liquid_film(
        pump,
        camera,
        tcm,
        infuse_volume_ml=layer_inputs["infuse_volume_ml"],
        infuse_rate_ml_min=layer_inputs["infuse_rate_ml_min"],
        withdraw_volume_ml=layer_inputs["withdraw_volume_ml"],
        withdraw_rate_ml_min=layer_inputs["withdraw_rate_ml_min"],
        settling_time_s=layer_inputs["film_settling_time_s"],
        save_snapshots=False,
    )

    # Clean and dry the channel after leveling the liquid.
    clean_channel(
        tcm,
        camera=camera,
        wetting_duration_s=wetting_inputs["wetting_duration_s"],
        wetting_pressure_bar=wetting_inputs["wetting_pressure_bar"],
        wetting_valve_current_ma=wetting_inputs["wetting_valve_current_ma"],
        nebuliser_fill_time_s=wetting_inputs["nebuliser_fill_time_s"],
        nebuliser_pressure_bar=wetting_inputs["nebuliser_pressure_bar"],
        burst_pressure_bar=burst_inputs["burst_pressure_bar"],
        burst_duration_s=burst_inputs["burst_duration_s"],
        burst_repetitions=burst_inputs["burst_repetitions"],
        drying_pressure_bar=drying_inputs["drying_pressure_bar"],
        drying_duration_s=drying_inputs["drying_duration_s"],
        drying_valve_current_ma=drying_inputs["drying_valve_current_ma"],
        redo_on_request=False
    )
