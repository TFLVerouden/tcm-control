# Spraytec export columns

Ordered as `post_processing/spraytec_processing.py` handles them: first what goes into `metadata.json`, then the per-run background CSV, then the time-dependent variables, then the averages export, and finally the columns we ignore. In every export, `---` in a Value column means no value (stored as missing). Page numbers refer to the [Spraytec manual](https://github.com/TFLVerouden/tcm-hardware/blob/main/docs/peripherals/Malvern_SprayTec_manual.pdf).

We are exporting anything that can be exported from the software. Only thing we can add is more "derived parameters": Dx(X1), D(X1)(X2), Trans, Obs, Cv, SSA, % < X1, % > X1, X1 < % < X2, (Dx(X1).Dx(X2))/Dx(50.0), Dx(X1)/Dx(X2), ASD, GSD, Drr, Nrr, AuxX1, -X-, Sr(X1), Sc(X1), Bl(X1), R, Rms. X1 and X2 can be chosen and they can be exported in physical units or mesh units and/or correlated with an affine or power function. The only one we've added on top of the defaults is the residual R (%). I believe we can calculate the rest.

Note that they software dumps all the exported data into a single file. We sort that one based on timestamps and trigger marks to get the per-run data. Apart from the proprietary fitting and Mie scattering algorithms, the only crucial piece of information missing from the exports (most likely on purpose) is the actual fit data.

> [!WARNING]
> **The size bins always hold the volume distribution (%).** This is so in every export (run exports and averages alike), also when the SOP reports number-based percentiles (Dn) and `distribution_type` says number. We checked this two ways:
> - D[4,3] computed from the bins as volume fractions equals the exported `D[4][3](Value)`.
> - Converting the bins to a number distribution, n_i ~ v_i / d_i³ (d_i the geometric bin centre), reproduces the exported Dn(10), Dn(50) and Dn(90).
>
> So only the percentiles follow the SOP's distribution type; for a number distribution, convert the bins yourself.

## 1. Spraytec settings → `metadata.json`, `runtime.devices.spraytec.software_settings`

Stored once per experiment (from the first run; a warning is printed if the runs differ), in these groups. Also stored there: `distribution_type` (number or volume, from whether the percentile columns say Dn or Dv, see section 4).

User-defined (`user_defined`)
- Material
- Operator

Experiment settings (`experiment_settings`)
- Experiment delay: the unit is not given in the export or the manual, so its key has no unit

Scattering model settings (`scattering_model`)
- Multiple Scattering: 0 or 1, turned into False or True.
- Scattering threshold: minimum signal setting
- Minimum size: minimum detectable droplet diameter (µm)
- Maximum size: maximum detectable droplet diameter (µm)
- Particle RI (real): real part of the refractive index of the spray particle
- Particle RI (absorption): imaginary part of the RI of the spray particle
- Dispersant RI: RI of the dispersant
- Density: density of the particle (kg/L)
- Analysis version

Hardware properties (`hardware`)
- Laser Wavelength: this column formats as "w = 632.8 nm"
- Lens: formats as "300mm", is a device property
- Instrument
- Path Length: setting, in mm
- Gain: "???" in every file so far, stored as null
- Laser beam: formats as "w0 = 10.00 (mm)". Is the beam waist radius most likely. Only the last number is read, so not the 0 of "w0"
- System serial number
- Detector serial number

Distribution fitting settings (`distribution_fitting`)
- Curve fit
- Mesh Factor
- Correlation shift

Spray profile settings, we do not use these (`spray_profile`, manual p. 10-16)
- Z
- RZ (mm):
- RY (mm): (note the colons are somehow in these headers)
- Y: also a spray-profile setting
- %Cv(R=…): relative concentration per relative radius, one column per radius

Very unimportant, the alarms set in the Spraytec software (`alarms`)
- Min. scatter warn
- Min. scatter error
- Min. transmission warn
- Min. transmission error
- Average background warn
- Average background error
- Peak background warn
- Peak background error
- Background transmission warn
- Background transmission error
- Average dark background warn
- Average dark background error
- Peak dark background warn
- Peak dark background error

User-set metadata, usually left empty (`user_notes`)
- Source Type
- Source Name
- Notes
- Company
- Sequence

## 2. Run information → `metadata.json`, `runtime.devices.spraytec.runs.<run>`

- Date-Time: first and last sample of the run (`first_sample`, `last_sample`), plus the number of samples
- Lot
- Lot Value (files should be split according to this. A warning is printed if there is more than 1 value for it in the file)
- Event (similarly)
- Background start/end: detectors used to measure the background light scattering (`background_detectors`)
- Detector start/end (idem dito, `detector_range`)

The processing adds the values it derives per run (minimum transmission, maximum Cv, arrival time, pre- and post-cough values, medians), and the run's scatter-data average (section 5).

## 3. Backgrounds per detector → `spraytec/spraytec_background.csv`

One row per run and type, with columns for detector 0-36 and the monitor `[M]` at the end.
- Bl[#]: light background per detector (lowercase L, not BI). According to the manual (p. 2-6) the dark background is already subtracted from it, which is why it is smaller than the dark background.
- Bd[#]: dark background per detector (the electronic noise, laser off) - provides us with an error margin!
- Dc[#]: "detector" (according to software, do not know what it means; the manual does not explain it either). The values are ~0.97 for most detectors and 0.75 for 34-36, so most likely per-detector correction factors.
- Detector 0 is the laser power (beam power detector) and `[M]` the monitor, in each of the three.

## 4. Time-dependent variables → plots per run

Date and time are formatted as d MMM YYYY HH:mm:ss.ffff (for example "4 Dec 2026 09:43:52.7114").
- Time (relative): s
- Trigger: True (1) or False (0)
- Duration (s): 0.001 s per sample at 1 kHz

Spraytec optical variables:
- Trans(Value): Transmission (%), amount of laser light reaching the beam power detector (%).
- Cv(Value): Volume concentration (ppm), calculated from the Beer-Lambert law. Later repeated as Cv(%), in percent and with less precision; that one is ignored (one file has a junk value of -1e26 in it).
- Scatter start: first detector (#) that was turned on (differs per timestamp when using auto mode)
- Scatter end: last detector (#) used, always 36

Spraytec distribution variables. First the percentiles:
- Dx(10)(Value): Droplet diameter, 10% cut-off point (µm)
- Dx(50)(Value): Droplet diameter, 50% cut-off point (µm)
- Dx(90)(Value): Droplet diameter, 90% cut-off point (µm)
(These will say Dv for a volume-based size distribution, Dn for a number-based one. So this is how you figure out from the csv which distribution type was picked. This only applies to the percentiles: the bins are always volume-based, see the warning at the top)

Then the moments of the distribution
- `D[4][3](Value)`: Volume mean diameter (µm), one of the moments
- `D[3][2](Value)`: Surface area mean diameter (µm), also called the Sauter Mean Diameter

Note that these are also duplicated later on with less accuracy, with headers that do not have (Value) appended.

- %N < 10(Value): Droplets below 10 µm (%). The µ of the header is stored as a broken character, and for a volume-based distribution it presumably reads %V.
- Span(Value): Span (1), the distribution width (Dx(90)-Dx(10))/Dx(50)

Processing:
- R(Value): Residual (%), the fit between the measured scattering data and the calculated data. Sadly we cannot export the actual fit line: the manual shows it in the Corrected Light Scattering view, but there is no export option for it.

Scattering data:
- Sc[#]: the corrected light scattering for each detector N (1-36), where Sc[0] is the transmission data
- Sr[#]: the raw light scattering data per detector

Then finally the actual distribution, where the headers are named after the bin edges (61 edges, so 60 bins from 0.1 to 1000 µm). First one is the minimum bin edge, it will have value "-", so the second column (0.11something) has the volume percentage within the bin (always volume, also for a number-based SOP: see the warning at the top) between the first and second column header.

## 5. Averages export → `spraytec/<experiment>_averages.csv`, stored per run under `scatter_average`

The export of the scatter-data averages (one row per run) has the same columns as above, but here the statistics columns are filled:
- (Value) and (Average): those of the averaged scattering (the averaged transmission is that of the averaged detector-0 signal, not the mean transmission of the samples)
- (Std), (Min) and (Max): over the samples that went into the average. The value can lie outside the min-max range: averaging removes noise, so the fit residual of the average can be lower than that of every sample.
- Number of records in average: the number of samples used (the header ends with a space). The Spraytec software leaves out samples without a concentration (Cv = 0).
- Trigger and Duration (s) of the averaged interval

These are stored as `derived_parameters` (transmission, percentiles, fraction below 10 µm, `D[4,3]`, `D[3,2]`, Cv, span and residual, each with `value`, `std`, `min` and `max`), with the Date-Time, Lot, Lot Value, Event and `nr_samples`.

## 6. Ignored

- The columns with (Average), (Std), (Min) or (Max) after them in the per-run exports: nothing is put there in an export of all timestamps rather than an export of the average (they are used in the averages export, see section 5)
- Averaging period (idem dito)
- Transmission (same as Trans(Value) but with less accuracy)
- Cv(%) (see section 4)
- The duplicates of the percentiles and moments without (Value)
- Xrr and Nrr (Rosin-Rammler or Log-Normal distribution parameters, we do not use these models)
- (Automatic) first scatter channel: do not know what they mean, as they do not match the automatically determined scatter start and end (see above): we will use scatter start/end
