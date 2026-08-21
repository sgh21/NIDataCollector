from __future__ import annotations

import csv
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import matplotlib.image as mpimg
import numpy as np

from nidata_collector.config import (
    AccelerationSettings,
    AcquisitionGroup,
    ChannelSelection,
    ForceSettings,
    RunConfiguration,
    SignalType,
)
from nidata_collector.core.engine import (
    AcquisitionController,
    RecordingControl,
    TagCaptureControl,
    X505AWorker,
)
from nidata_collector.core.storage import (
    RunStorage,
    SegmentWriter,
    TagSegmentWriter,
    TagWindowStorage,
    postprocess_run_outputs,
    read_segment_npz_xz,
    write_trend_plots,
)
from nidata_collector.hardware.x505a import (
    X505ADeviceFormat,
    X505AProtocolError,
    load_x505a_config,
)
from nidata_collector.ui.startup_config import (
    ForceStartupConfig,
    load_startup_config,
)


def force_group(*, unit: str = "kg") -> AcquisitionGroup:
    channel = ChannelSelection(
        physical_name="x505a/x505a_1/force",
        device_name="x505a_1",
        product_type="X505A",
        signal_type=SignalType.FORCE,
        visualize=True,
        save=True,
    )
    settings = ForceSettings(
        sample_rate_hz=10.0,
        segment_samples=100,
        segment_seconds=10.0,
        min_value=-500.0,
        max_value=500.0,
        port="COM_TEST",
        unit=unit,
        decimal_places=2,
    )
    return AcquisitionGroup(
        signal_type=SignalType.FORCE,
        channels=[channel],
        settings=settings,
    )


class X505AAcquisitionIntegrationTests(unittest.TestCase):
    def test_repository_force_defaults_match_installed_sensor(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        fallback = ForceStartupConfig()
        startup = load_startup_config(project_root / "config" / "app_startup.json")
        device = load_x505a_config(project_root / "config" / "x505a.json")

        self.assertEqual((fallback.plot_min, fallback.plot_max), (0.0, 10.0))
        self.assertEqual(
            (startup.force.plot_min, startup.force.plot_max),
            (0.0, 10.0),
        )
        self.assertEqual(device.port, "COM13")

    def test_ni_failure_keeps_force_group(self) -> None:
        force = force_group()
        acceleration = AcquisitionGroup(
            signal_type=SignalType.ACCELERATION,
            channels=[
                ChannelSelection(
                    physical_name="Dev1/ai0",
                    device_name="Dev1",
                    product_type="NI 9234",
                    signal_type=SignalType.ACCELERATION,
                    visualize=True,
                )
            ],
            settings=AccelerationSettings(
                sample_rate_hz=1000.0,
                segment_samples=1000,
                segment_seconds=1.0,
                min_value=-5.0,
                max_value=5.0,
            ),
        )
        controller = AcquisitionController()

        remaining = controller._drop_daqmx_groups(
            [acceleration, force],
            "NI unavailable",
        )

        self.assertEqual(remaining, [force])

    def test_force_worker_failure_does_not_set_shared_stop_event(self) -> None:
        class FailingClient:
            def __init__(self) -> None:
                self.device_format = X505ADeviceFormat(
                    word_order="high_first",
                    protocol_mode=0,
                    unit_code=3,
                    unit="kg",
                    decimal_places=2,
                )
                self.read_count = 0

            def __enter__(self) -> "FailingClient":
                return self

            def __exit__(self, *args: object) -> None:
                return

            def read_force(self) -> None:
                self.read_count += 1
                raise X505AProtocolError("simulated offline sensor")

        events = queue.Queue()
        stop_event = threading.Event()
        client = FailingClient()
        worker = X505AWorker(
            force_group(),
            RecordingControl(),
            TagCaptureControl(events),
            events,
            stop_event,
        )

        with (
            patch(
                "nidata_collector.core.engine.X505AClient",
                return_value=client,
            ),
            patch.object(worker, "_wait_for_next_poll"),
        ):
            worker.run()

        self.assertEqual(client.read_count, 3)
        self.assertFalse(stop_event.is_set())
        emitted = []
        while not events.empty():
            emitted.append(events.get_nowait())
        self.assertTrue(
            any(
                event.kind == "error" and event.group == SignalType.FORCE.value
                for event in emitted
            )
        )

    def test_force_segment_summary_and_five_panel_trend(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            config = RunConfiguration(
                output_dir=Path(temporary_dir),
                groups=[force_group()],
            )
            storage = RunStorage(
                config,
                {"driver_version": "", "devices": [], "serial_force_sensors": []},
            )
            writer = SegmentWriter(storage, config.groups[0])
            time_s = np.arange(100, dtype=np.float64) / 10.0
            data = np.linspace(-10.0, 20.0, 100, dtype=np.float64).reshape(1, -1)
            writer.write_segment(0, 10.0, time_s, data)

            result = postprocess_run_outputs(storage.run_dir)

            with Path(result["summary_csv"]).open(
                "r",
                newline="",
                encoding="utf-8-sig",
            ) as handle:
                reader = csv.DictReader(handle)
                rows = list(reader)
                columns = reader.fieldnames or []
            self.assertEqual(len(rows), 10)
            self.assertIn(
                "force__x505a_x505a_1_force__mean",
                columns,
            )
            image = mpimg.imread(result["trend_pngs"][0])
            self.assertEqual(image.shape[0], 1755)

    def test_force_tag_segment_keeps_value_unit_and_channel(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            group = force_group(unit="N")
            config = RunConfiguration(
                output_dir=Path(temporary_dir),
                groups=[group],
            )
            storage = RunStorage(
                config,
                {"driver_version": "", "devices": [], "serial_force_sensors": []},
            )
            tag_storage = TagWindowStorage(
                storage,
                tag_index=1,
                requested_duration_s=10.0,
                started_at_monotonic=100.0,
                recording_started_at_monotonic=90.0,
            )
            writer = TagSegmentWriter(tag_storage, group)
            time_s = np.arange(100, dtype=np.float64) / 10.0
            values = np.arange(100, dtype=np.float64).reshape(1, -1)

            path = writer.write_segment(0, 10.0, time_s, values)

            self.assertIsNotNone(path)
            payload = read_segment_npz_xz(path)
            self.assertEqual(payload["signal_type"].tolist(), ["force"])
            self.assertEqual(payload["unit"].tolist(), ["N"])
            self.assertEqual(
                payload["channels"].tolist(),
                ["x505a/x505a_1/force"],
            )
            np.testing.assert_array_equal(payload["data"], values)
            tag_storage.finalize()

    def test_no_force_data_keeps_four_panel_trend(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            run_dir = Path(temporary_dir)
            rows = [
                {
                    "time_start_s": 0.0,
                    "time_center_s": 0.5,
                    "time_end_s": 1.0,
                }
            ]
            paths = write_trend_plots(
                run_dir,
                rows,
                ["time_start_s", "time_center_s", "time_end_s"],
            )
            image = mpimg.imread(paths[0])
            self.assertEqual(image.shape[0], 1430)


if __name__ == "__main__":
    unittest.main()
