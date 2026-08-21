# NIDataCollector

NIDataCollector is a desktop monitoring and recording tool for four independent devices:

- NI cDAQ: NI 9234 vibration and NI 9216 RTD temperature acquisition.
- DAMX-8013: two-channel NTC temperature acquisition over Modbus RTU.
- X505A: tension/compression force acquisition over Modbus RTU.
- Spindle controller: serial speed control with speed/current feedback.

The implementation is intentionally split into hardware communication, acquisition core,
and UI code. See [docs/architecture.md](docs/architecture.md) and [docs/api.md](docs/api.md).

## Environment

```powershell
conda activate NI
python -m pip install -r requirements.txt
```

If Conda activation is inconvenient:

```powershell
E:\software\conda\envs\NI\python.exe -m pip install -r requirements.txt
```

## Run

Start the desktop app:

```powershell
E:\software\conda\envs\NI\python.exe scripts\run_monitor.py
```

Probe NI hardware without opening the UI:

```powershell
E:\software\conda\envs\NI\python.exe scripts\ni_probe.py
```

Run the app self-test:

```powershell
E:\software\conda\envs\NI\python.exe scripts\run_monitor.py --self-test
```

## Configuration

- `config/app_startup.json`: startup UI defaults for output folder, vibration settings, common temperature acquisition settings, plot windows/Y ranges, NTC alert threshold, spindle default target speed, device config paths, and per-channel metadata defaults.
- `config/temperature_card.json`: DAMX-8013 COM port, Modbus settings, NTC R/B values.
- `config/x505a.json`: X505A alias, COM port, Modbus settings, and calibration-backup folder.
- `config/spindle_control.json`: spindle COM port, protocol addresses, polling and safety limits.
- The default vibration plot starts at `-0.5 g` to `+0.5 g`.
- Temperature sample rate, segment length, and temperature range initialize from `app_startup.json`, are set in the UI, and apply to both RTD and NTC channels.
- RTD-only settings in the UI are labeled with `RTD`: excitation current, R0, type, and wiring.
- X505A defaults to 10 Hz, 100 samples per segment, and a 60 second force plot. Select its COM port in the `Force` tab.

## X505A Python SDK

```python
from pathlib import Path

from nidata_collector.hardware.x505a import X505AClient, load_x505a_config

config = load_x505a_config(Path("config/x505a.json"))
with X505AClient(config) as client:
    reading = client.read_force()
    print(reading.value, reading.unit, reading.raw_value)
```

`client.zero()` explicitly sends the display-zero command and reads the value
back once. `client.backup_calibration_parameters()` creates a versioned JSON
backup. The SDK does not implement weight calibration, digital calibration, or
parameter restore.

## Recording Model

`Start` begins live monitoring. `Trigger` creates a run directory and starts writing selected `Save` channels. `Stop` ends monitoring and flushes any partial segment.

During a standard run, `Tag Next 1 Min（埋标签）` duplicates the next 60 seconds of the already-selected raw vibration and temperature channels plus spindle speed/current feedback. The normal run files continue unchanged. The button shows capture progress, remains disabled while the tag files are flushing, and can be used again after the tag is fully saved.

`Standard Flow > Multi-speed thermal` extends this model to an ordered list of target speeds. Before the first stage it uses its own start rpm, step rpm, and transition hold to ramp slowly without overshooting the first target; the parent run records this entire ramp. A target is marked commanded only after the serial command worker succeeds. If actual speed does not enter tolerance within 20 seconds, the setpoint is resent up to two times; exhaustion fails the run and requests a controlled stop. The first stage defaults to six minutes of minimum warm-up and later stages default to two minutes, which is also the minimum allowed value. Each stage then evaluates the selected NTC channel over a rolling 60-second linear trend. An isolated `speed_ok=False` read keeps the last valid speed and does not reset the temperature window; only stale feedback or a valid out-of-tolerance speed blocks capture. When the absolute temperature rate is no more than the configured limit (default `0.15 degC/min`), the UI beeps and shows a non-blocking dialog with stage warm-up time, temperature, and temperature rate. This first qualification is latched for the stage, so the operator can capture later; if the current rate is then outside the limit, the UI asks for confirmation and records that fact in tag metadata. The next speed is commanded only after that tag has finished writing. After the final stage is saved, the spindle ramps down in 500 rpm steps to 500 rpm, holding each step for the configured transition time after valid actual speed is reached; full-run raw recording continues until the final stop command is sent.

Runs are written under `data/runs/run_YYYYMMDD_HHMMSS/` and include:

- `manifest.json`
- `experiment_record.csv`
- `spindle_info.csv`
- `sensor_info.csv`
- `segment_records.csv`
- compressed vibration, temperature, and force `.npz.xz` segment files with `time_s`, `data`, channel names, sample rate, signal type, and unit
- `segment_summary.csv` with fixed 1Hz trend features
- `trends/summary_overview.png` generated from the summary CSV
- optional `spindle_telemetry.csv/json` when the spindle is connected
- optional `tags/tag_XXXX_YYYYMMDD_HHMMSS/` folders containing tagged raw copies, `alignment.csv`, and `tag_manifest.json`

For multi-speed thermal runs, the parent `manifest.json` contains the workflow configuration and per-stage status/timing. Each stage tag manifest also contains its target speed, actual warm-up time, selected NTC channel, temperature, and temperature rate at capture start.

## Hardware Independence

NI, DAMX-8013, X505A, and spindle control are isolated. If one device is offline, the other selected devices can still be used. NI reservation failures do not remove selected DAMX-8013 or X505A serial groups.
