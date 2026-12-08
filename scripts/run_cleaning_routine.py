"""Run the cough-machine channel cleaning routine without a TOML config."""

# This script assumes an editable install. Install once from repo root: `pip install -e .`

from tcm_control.devices import Camera, CoughMachine
from tcm_control.clean_channel import clean_channel

# Strong Cough
PRESSURE_BAR = 5
OPEN_DURATION_S = 5
DRYING_PRESSURE_BAR = 2
DRYING_DURATION_S = 60
DRYING_VALVE_CURRENT_MA = 13
REPETITIONS = 2
USE_CAMERA = True

if __name__ == "__main__":
    tcm = CoughMachine(debug=False)
    camera = Camera(exposure_us=16000, flip="vertical",
                    output_dir=r"/.temp") if USE_CAMERA else None
    try:
        if USE_CAMERA:
            camera = Camera(output_dir=r"/.temp",
                            flip="vertical", exposure_us=16000)
            camera.open()
        print("Starting channel cleaning routine...")
        clean_channel(tcm,
                      camera=camera,
                      burst_pressure_bar=PRESSURE_BAR,
                      burst_duration_s=OPEN_DURATION_S,
                      burst_repetitions=REPETITIONS,
                      drying_pressure_bar=DRYING_PRESSURE_BAR,
                      drying_duration_s=DRYING_DURATION_S,
                      drying_valve_current_ma=DRYING_VALVE_CURRENT_MA)
        print("Cleaning routine completed.")
    finally:
        try:
            if camera is not None:
                camera.close()
        finally:
            tcm.close()
