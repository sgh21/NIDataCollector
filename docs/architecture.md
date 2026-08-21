# Architecture

## Purpose

The application controls four independent devices:

- NI cDAQ for vibration and RTD temperature acquisition.
- DAMX-8013 for NTC temperature acquisition.
- X505A for tension/compression force acquisition.
- Spindle controller for speed commands and speed/current feedback.

The code is organized around one rule: hardware communication, acquisition orchestration, and UI rendering must not be mixed.

## Package Layout

```text
src/nidata_collector/
  config.py
  core/
    engine.py
    storage.py
  hardware/
    ni.py
    damx8013.py
    x505a.py
    spindle.py
  ui/
    qt_app.py
    multi_speed_workflow.py
    startup_config.py
scripts/
  run_monitor.py
  ni_probe.py
config/
  app_startup.json
  temperature_card.json
  x505a.json
  spindle_control.json
```

## Responsibilities

`config.py`

Shared data models used by the UI, core, storage, and hardware adapters. This includes signal types, channel selections, acquisition settings, run configuration, and experiment metadata.

`hardware/ni.py`

NI-DAQmx boundary. It lists devices, reserves/releases network cDAQ chassis, returns system snapshots, and exposes helper models for reservation results. It does not know about the Qt UI or run folders.

`hardware/damx8013.py`

DAMX-8013 boundary. It owns the Modbus RTU CRC, request/response parsing, JSON config load/save, serial client, NTC R/B register sync, and temperature register reads.

`hardware/x505a.py`

X505A boundary and public Python SDK. It owns Modbus RTU framing, CHL word-order detection, PTC validation, signed 32-bit force conversion, explicit display zero, and versioned read-only calibration-parameter backups. It does not implement weight calibration, digital calibration, or parameter restore.

`hardware/spindle.py`

Spindle boundary. It owns serial protocol frames, checksum handling, minimum inter-frame pacing, complete-write checks, config load/save, spindle connect/read/set/stop operations, and spindle telemetry file writing. Once running, a speed transition writes only the new speed setpoint; control-mode preparation is reserved for initial startup.

`core/engine.py`

Acquisition lifecycle. It starts workers, isolates device failures, routes live data events, triggers recording, and stops monitoring. It calls hardware modules but does not import Qt.

`core/storage.py`

Run folder, compressed raw segments, and postprocessing. It writes manifests, experiment metadata, sensor metadata, `.npz.xz` segment files, segment indexes, summary CSV files, and trend PNGs.

`ui/qt_app.py`

Qt desktop app. It builds the interface, reads user settings, calls the acquisition controller, displays live plots, and handles spindle controls. It does not implement low-level protocol parsing.

`ui/startup_config.py`

Startup default loader for the Qt app. It validates `config/app_startup.json` and keeps UI defaults separate from hardware protocol code.

`ui/multi_speed_workflow.py`

Pure multi-stage workflow state and rolling NTC temperature-trend calculation. It has no Qt or hardware imports, so speed/temperature transitions and manual-capture gating can be tested with synthetic time series.

## Device Isolation

The four device families are isolated at the core boundary:

- NI acquisition can fail without blocking DAMX-8013 NTC acquisition.
- DAMX-8013 serial failures stop only the NTC worker.
- X505A serial failures stop only the force worker.
- Spindle connection/control is independent from acquisition start/stop.

The UI may show all devices together, but each device has its own communication path.

## Data Flow

```text
Qt UI settings
  -> RunConfiguration
  -> core.engine.AcquisitionController
  -> device workers
  -> live AcquisitionEvent data
  -> UI plots

Trigger
  -> core.storage.RunStorage
  -> per-signal SegmentWriter
  -> compressed .npz.xz files
  -> 1Hz segment_summary.csv and trends/summary_overview.png after stop
     (four panels without force data, five panels with force data)

Standard-flow tag button
  -> core.engine.TagCaptureControl
  -> duplicate the next 60 seconds from the existing device streams
  -> tags/tag_XXXX/raw plus alignment.csv and tag_manifest.json

Multi-speed thermal flow
  -> one continuously recorded parent run
  -> initial stepped ramp to the first target without overshoot
  -> command-success confirmation plus actual-speed timeout/retry
  -> ordered target-speed stages
  -> actual-speed gate and per-stage minimum warm-up
  -> rolling 60 second NTC slope gate
  -> latched first thermal-balance qualification
  -> operator-triggered 60 second tag
  -> next target only after tag_completed
  -> final 500 rpm stepped ramp-down while parent recording remains active
```

Tag capture does not start a second hardware task. It mirrors the selected Save channels from each active acquisition worker and mirrors the already-recorded spindle telemetry rows. Sample indices and `time_s` values stay on the original run axes, so `alignment.csv` can map every tagged file back to the original raw data.

## Configuration Flow

- `config/app_startup.json` stores startup UI defaults: output folder, vibration defaults, common temperature acquisition defaults, force acquisition/plot defaults, temperature alert threshold, spindle default target speed, and device config paths.
- `standard_flow.multi_speed_thermal` stores the ordered stage defaults, thermal NTC channel, slope/window rules, capture duration, speed/data-validity tolerances, speed-reach timeout/retry policy, and dedicated initial-ramp settings. The final controlled ramp-down uses fixed 500 rpm steps and the same transition hold.
- `config/temperature_card.json` stores DAMX-8013 serial parameters and NTC R/B values.
- `config/x505a.json` stores the X505A alias, serial parameters, and calibration-backup root. Its COM port is editable in the Force UI tab.
- The UI `Temperature` tab controls common temperature acquisition parameters: sample rate, segment length, min/max degC. These values initialize from `app_startup.json` and apply to both RTD and NTC channels.
- RTD-only parameters remain labeled as RTD-only.
- The X505A Force tab owns its 10 Hz/100 sample defaults, manual plot range, and stopped-state display-zero command. Calibration controls are intentionally absent.
- `config/spindle_control.json` stores spindle serial/protocol/polling defaults, including the minimum interval between outbound frames.

## Deleted Legacy Artifacts

The architecture cleanup removed historical diagnostic HTML reports, archived test data, the imported spindle reference GUI, and the one-off vibration acquisition script. The Git tag `baseline-before-architecture-refactor-20260707` preserves the full pre-cleanup state.
