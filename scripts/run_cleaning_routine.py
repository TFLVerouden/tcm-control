"""Run the cough-machine channel cleaning routine without a TOML config."""

# This script assumes an editable install. Install once from repo root: `pip install -e .`

from tcm_control.devices import Camera, CoughMachine
from tcm_control.clean_channel import clean_channel

# Strong Cough
PRESSURE_BAR = 4
OPEN_DURATION_S = 5
DRYING_PRESSURE_BAR = 2
DRYING_DURATION_S = 30
DRYING_VALVE_CURRENT_MA = 13
REPETITIONS = 3
# Cleaning nozzle ("Henry") at the front: opens LEAD_S before the main valves
# and closes CLOSE_BEFORE_END_S before them
CLEANING_NOZZLE_ENABLED = True
CLEANING_NOZZLE_LEAD_S = 0.0
CLEANING_NOZZLE_CLOSE_BEFORE_END_S = 0.5
USE_CAMERA = True

if __name__ == "__main__":
    tcm = CoughMachine(debug=False)
    try:
        if USE_CAMERA:
            camera = Camera(output_dir=r"/.temp")
            camera.open()
        print("Starting channel cleaning routine...")
        clean_channel(tcm,
                      camera=camera,
                      burst_pressure_bar=PRESSURE_BAR,
                      burst_duration_s=OPEN_DURATION_S,
                      burst_repetitions=REPETITIONS,
                      cleaning_nozzle_enabled=CLEANING_NOZZLE_ENABLED,
                      cleaning_nozzle_lead_s=CLEANING_NOZZLE_LEAD_S,
                      cleaning_nozzle_close_before_end_s=CLEANING_NOZZLE_CLOSE_BEFORE_END_S,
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
