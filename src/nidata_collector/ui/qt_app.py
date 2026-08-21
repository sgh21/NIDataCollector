from __future__ import annotations

import argparse
import json
import queue
import threading
import sys
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6 import QtCore, QtWidgets

from ..config import (
    AccelerationSettings,
    AcquisitionGroup,
    ChannelSelection,
    ExceptionRecord,
    ExperimentRecord,
    ForceSettings,
    FollowupLabel,
    OperatingCondition,
    RunConfiguration,
    SensorMetadata,
    SignalType,
    SpeedRecord,
    SpindleInfo,
    TemperatureNtcSettings,
    TemperatureRecord,
    TemperatureRtdSettings,
)
from ..core.engine import AcquisitionController
from ..core.storage import postprocess_run_outputs
from ..hardware.ni import get_system_snapshot, reserve_network_devices, unreserve_network_devices
from ..hardware.spindle import (
    SpindleConfig,
    SpindleDevice,
    SpindleReading,
    SpindleTelemetryRecorder,
    default_spindle_config,
    load_spindle_config,
    save_spindle_config,
)
from ..hardware.damx8013 import (
    DAMX8013_CHANNEL_COUNT,
    Damx8013Config,
    build_temperature_channel_name,
    load_temperature_card_config,
    save_temperature_card_config,
    temperature_ntc_settings_from_config,
)
from ..hardware.x505a import (
    ForceReading,
    X505AClient,
    X505AConfig,
    build_force_channel_name,
    load_x505a_config,
    save_x505a_config,
)
from .startup_config import (
    ChannelSelectionStartupConfig,
    StartupConfig,
    default_startup_config,
    load_startup_config,
    resolve_startup_path,
    save_channel_defaults,
)
from .multi_speed_workflow import (
    InitialRampConfig,
    MIN_STAGE_WARMUP_S,
    MultiSpeedWorkflowConfig,
    MultiSpeedWorkflowRun,
    ThermalStageConfig,
    validate_multi_speed_workflow_config,
)
from .plot_resampling import StreamingAntiAliasResampler
from .standard_workflow import (
    StandardWorkflowConfig,
    StandardWorkflowRun,
    build_standard_workflow_steps,
    validate_standard_workflow_config,
)


ROOT = Path(__file__).resolve().parents[3]
STARTUP_CONFIG_PATH = ROOT / "config" / "app_startup.json"
EVENT_POLL_INTERVAL_MS = 10
PLOT_REDRAW_INTERVAL_MS = 33
STANDARD_WORKFLOW_INTERVAL_MS = 250
TAG_CAPTURE_INTERVAL_MS = 100
TAG_CAPTURE_DURATION_S = 60.0
DISPLAY_MAX_POINTS_PER_CURVE = 4096
DEFAULT_Y_RANGES = {
    SignalType.ACCELERATION: (-0.5, 0.5),
    SignalType.TEMPERATURE_NTC: (10.0, 50.0),
    SignalType.TEMPERATURE_RTD: (10.0, 50.0),
    SignalType.FORCE: (0.0, 10.0),
}
TEMPERATURE_SIGNAL_TYPES = (SignalType.TEMPERATURE_NTC, SignalType.TEMPERATURE_RTD)
PLOT_SIGNAL_TYPES = (
    SignalType.ACCELERATION,
    SignalType.TEMPERATURE_NTC,
    SignalType.FORCE,
)


class DataCollectorQtApp(QtWidgets.QMainWindow):
    def __init__(self, initial_refresh: bool = True) -> None:
        super().__init__()
        self.setWindowTitle("NI Data Collector")
        self.resize(1480, 880)
        self.setMinimumSize(1260, 740)

        pg.setConfigOptions(antialias=False)
        self.controller = AcquisitionController()
        self.startup_config, self.startup_config_error = self._load_initial_startup_config()
        self.temperature_card_config_path = resolve_startup_path(
            ROOT,
            self.startup_config.temperature.ntc.config_path,
        )
        self.spindle_config_path = resolve_startup_path(
            ROOT,
            self.startup_config.spindle.config_path,
        )
        self.x505a_config_path = resolve_startup_path(
            ROOT,
            self.startup_config.force.config_path,
        )
        self.channel_rows: list[ChannelRowWidget] = []
        self.channel_metadata_defaults: dict[str, SensorMetadata] = dict(
            self.startup_config.channel_metadata
        )
        self.channel_selection_defaults: dict[str, ChannelSelectionStartupConfig] = dict(
            self.startup_config.channel_selection
        )
        self.plot_buffers: dict[SignalType, dict[str, PlotBuffer]] = {
            signal_type: {} for signal_type in PLOT_SIGNAL_TYPES
        }
        self.plot_panels: dict[SignalType, PlotPanel] = {}
        self.plot_dirty: set[SignalType] = set()
        self.plot_y_ranges: dict[SignalType, tuple[float, float]] = {
            signal_type: DEFAULT_Y_RANGES[signal_type] for signal_type in PLOT_SIGNAL_TYPES
        }
        self.reserved_device_names: set[str] = set()
        self._syncing_fields = False
        self.monitoring_started_at: float | None = None
        self.recording_started_at: float | None = None
        self.recorded_segment_count = 0
        self.last_recorded_segment_count = 0
        self.recording_run_dir: Path | None = None
        self.temperature_card_config, self.temperature_card_config_error = (
            self._load_initial_temperature_card_config()
        )
        self.x505a_config, self.x505a_config_error = self._load_initial_x505a_config()
        self.force_events: queue.Queue[tuple[str, object]] = queue.Queue()
        self.force_command_thread: threading.Thread | None = None
        self.force_command_active = False
        self.force_command_restore_start_enabled = True
        self.latest_force_reading: ForceReading | None = None
        self.latest_temperatures: dict[str, float] = {}
        self.latest_ntc_temperatures: dict[str, float] = {}
        self.spindle_config, self.spindle_config_error = self._load_initial_spindle_config()
        self.spindle_device: SpindleDevice | None = None
        self.spindle_thread: threading.Thread | None = None
        self.spindle_stop_event = threading.Event()
        self.spindle_events: queue.Queue[tuple] = queue.Queue()
        self.latest_spindle_reading: SpindleReading | None = None
        self.spindle_keepalive_enabled = False
        self.spindle_recorder: SpindleTelemetryRecorder | None = None
        self.standard_workflow_run: StandardWorkflowRun | None = None
        self.standard_workflow_run_dir: Path | None = None
        self.standard_workflow_pending_config: StandardWorkflowConfig | None = None
        self.standard_workflow_waiting_for_settle = False
        self.standard_workflow_started_at_local = ""
        self.standard_workflow_finished_at_local = ""
        self.multi_speed_workflow_run: MultiSpeedWorkflowRun | None = None
        self.multi_speed_workflow_run_dir: Path | None = None
        self.multi_speed_workflow_pending_config: MultiSpeedWorkflowConfig | None = None
        self.multi_speed_workflow_waiting_for_settle = False
        self.multi_speed_workflow_started_at_local = ""
        self.multi_speed_workflow_finished_at_local = ""
        self.thermal_balance_message: QtWidgets.QMessageBox | None = None
        self.tag_capture_started_at: float | None = None
        self.tag_capture_dir: Path | None = None
        self.tag_capture_finishing = False
        self.tag_capture_duration_s = TAG_CAPTURE_DURATION_S

        self._build_ui()
        self._connect_setting_sync()
        if self.startup_config_error:
            self._log(self.startup_config_error)
        if self.temperature_card_config_error:
            self._log(self.temperature_card_config_error)
        if self.x505a_config_error:
            self._log(self.x505a_config_error)
        if self.spindle_config_error:
            self._log(self.spindle_config_error)

        self.event_timer = QtCore.QTimer(self)
        self.event_timer.timeout.connect(self._poll_events)
        self.event_timer.start(EVENT_POLL_INTERVAL_MS)

        self.plot_timer = QtCore.QTimer(self)
        self.plot_timer.timeout.connect(self._redraw_plots)
        self.plot_timer.start(PLOT_REDRAW_INTERVAL_MS)

        self.standard_workflow_timer = QtCore.QTimer(self)
        self.standard_workflow_timer.timeout.connect(self._poll_standard_workflow)
        self.standard_workflow_timer.setInterval(STANDARD_WORKFLOW_INTERVAL_MS)

        self.tag_capture_timer = QtCore.QTimer(self)
        self.tag_capture_timer.timeout.connect(self._poll_tag_capture)
        self.tag_capture_timer.setInterval(TAG_CAPTURE_INTERVAL_MS)

        if initial_refresh:
            self.refresh_devices()

    def _load_initial_startup_config(self) -> tuple[StartupConfig, str]:
        try:
            return load_startup_config(STARTUP_CONFIG_PATH), ""
        except Exception as exc:
            return default_startup_config(), f"Startup config skipped: {type(exc).__name__}: {exc}"

    def _load_initial_spindle_config(self) -> tuple[SpindleConfig, str]:
        try:
            return load_spindle_config(self.spindle_config_path), ""
        except Exception as exc:
            return default_spindle_config(), f"Spindle config skipped: {type(exc).__name__}: {exc}"

    def _load_initial_temperature_card_config(self) -> tuple[Damx8013Config, str]:
        try:
            return load_temperature_card_config(self.temperature_card_config_path), ""
        except Exception as exc:
            return Damx8013Config(), f"DAMX-8013 config skipped: {type(exc).__name__}: {exc}"

    def _load_initial_x505a_config(self) -> tuple[X505AConfig, str]:
        try:
            return load_x505a_config(self.x505a_config_path), ""
        except Exception as exc:
            return X505AConfig(), f"X505A config skipped: {type(exc).__name__}: {exc}"

    def _build_ui(self) -> None:
        self.setStyleSheet(
            """
            QMainWindow, QWidget { background: #f4f6f8; color: #172033; font-family: "Microsoft YaHei UI"; font-size: 9pt; }
            QFrame#card { background: #ffffff; border: 1px solid #e5e7eb; border-radius: 6px; }
            QLabel#title { color: #111827; font-size: 12pt; font-weight: 600; }
            QLabel#small { color: #667085; font-size: 8pt; }
            QLabel#metric { color: #111827; font-size: 14pt; font-weight: 700; }
            QPushButton { padding: 6px 10px; border: 1px solid #cbd5e1; border-radius: 5px; background: #ffffff; }
            QPushButton:hover { background: #eef2f7; }
            QPushButton#startButton { background: #0f766e; color: white; border-color: #0f766e; font-weight: 600; }
            QPushButton#triggerButton { background: #1d4ed8; color: white; border-color: #1d4ed8; font-weight: 600; }
            QPushButton#triggerButton:disabled { background: #dbe4f0; color: #667085; border-color: #cbd5e1; }
            QPushButton#stopButton { background: #b42318; color: white; border-color: #b42318; font-weight: 600; }
            QPushButton#emergencyButton { background: #991b1b; color: white; border-color: #991b1b; font-weight: 700; }
            QPushButton#emergencyButton:disabled { background: #e5e7eb; color: #667085; border-color: #cbd5e1; }
            QLineEdit, QDoubleSpinBox, QSpinBox, QComboBox { padding: 4px; background: #ffffff; border: 1px solid #cbd5e1; border-radius: 4px; }
            QPlainTextEdit { background: #0f172a; color: #e5e7eb; border: 0; border-radius: 4px; font-family: Consolas; }
            QTabWidget::pane { border: 1px solid #e5e7eb; background: #ffffff; }
            QTabBar::tab { padding: 7px 12px; background: #edf2f7; border: 1px solid #e5e7eb; }
            QTabBar::tab:selected { background: #ffffff; font-weight: 600; }
            """
        )

        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        main = QtWidgets.QHBoxLayout(central)
        main.setContentsMargins(12, 12, 12, 12)
        main.setSpacing(10)

        left = QtWidgets.QWidget()
        left.setFixedWidth(590)
        left_layout = QtWidgets.QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(10)

        right = QtWidgets.QWidget()
        right_layout = QtWidgets.QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(10)

        main.addWidget(left)
        main.addWidget(right, stretch=1)

        left_layout.addWidget(self._build_channel_card(), stretch=0)
        left_layout.addWidget(self._build_settings_card(), stretch=1)
        right_layout.addWidget(self._build_plot_card(), stretch=1)
        right_layout.addWidget(self._build_log_card(), stretch=0)

    def _card(self) -> QtWidgets.QFrame:
        card = QtWidgets.QFrame()
        card.setObjectName("card")
        return card

    def _build_channel_card(self) -> QtWidgets.QWidget:
        card = self._card()
        layout = QtWidgets.QVBoxLayout(card)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        header = QtWidgets.QHBoxLayout()
        title = QtWidgets.QLabel("Devices and channels")
        title.setObjectName("title")
        self.refresh_button = QtWidgets.QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh_devices)
        header.addWidget(title)
        header.addStretch(1)
        header.addWidget(self.refresh_button)
        layout.addLayout(header)

        labels = QtWidgets.QHBoxLayout()
        for text, width in (
            ("Module", 118),
            ("Channel", 158),
            ("Signal", 110),
            ("Plot", 38),
            ("Save", 38),
            ("Meta", 46),
        ):
            label = QtWidgets.QLabel(text)
            label.setObjectName("small")
            label.setFixedWidth(width)
            labels.addWidget(label)
        layout.addLayout(labels)

        self.channel_list = QtWidgets.QWidget()
        self.channel_list_layout = QtWidgets.QVBoxLayout(self.channel_list)
        self.channel_list_layout.setContentsMargins(0, 0, 0, 0)
        self.channel_list_layout.setSpacing(2)
        self.channel_list_layout.addStretch(1)

        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setMinimumHeight(250)
        scroll.setWidget(self.channel_list)
        layout.addWidget(scroll)
        return card

    def _build_settings_card(self) -> QtWidgets.QWidget:
        card = self._card()
        layout = QtWidgets.QVBoxLayout(card)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        output_title = QtWidgets.QLabel("Output")
        output_title.setObjectName("title")
        layout.addWidget(output_title)

        output_grid = QtWidgets.QGridLayout()
        output_grid.setColumnStretch(1, 1)
        output_dir = resolve_startup_path(ROOT, self.startup_config.output.run_dir)
        self.output_dir_edit = QtWidgets.QLineEdit(str(output_dir))
        browse = QtWidgets.QPushButton("Browse")
        browse.clicked.connect(self._browse_output_dir)
        self.note_edit = QtWidgets.QLineEdit()
        self.override_checkbox = QtWidgets.QCheckBox("Override reservation")
        self.override_checkbox.setChecked(self.startup_config.output.override_network_reservation)
        output_grid.addWidget(QtWidgets.QLabel("Folder"), 0, 0)
        output_grid.addWidget(self.output_dir_edit, 0, 1)
        output_grid.addWidget(browse, 0, 2)
        output_grid.addWidget(QtWidgets.QLabel("Note"), 1, 0)
        output_grid.addWidget(self.note_edit, 1, 1, 1, 2)
        output_grid.addWidget(self.override_checkbox, 2, 1, 1, 2)
        layout.addLayout(output_grid)

        settings_tabs = QtWidgets.QTabWidget()
        self._build_vibration_settings(settings_tabs)
        self._build_temperature_settings(settings_tabs)
        self._build_force_settings(settings_tabs)
        self._build_spindle_settings(settings_tabs)
        self._build_standard_flow_settings(settings_tabs)
        self._build_record_settings(settings_tabs)
        layout.addWidget(settings_tabs, stretch=1)

        controls = QtWidgets.QHBoxLayout()
        self.start_button = QtWidgets.QPushButton("Start")
        self.start_button.setObjectName("startButton")
        self.start_button.clicked.connect(self.start_acquisition)
        self.trigger_button = QtWidgets.QPushButton("Trigger")
        self.trigger_button.setObjectName("triggerButton")
        self.trigger_button.setEnabled(False)
        self.trigger_button.clicked.connect(self.trigger_recording)
        self.stop_button = QtWidgets.QPushButton("Stop")
        self.stop_button.setObjectName("stopButton")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop_acquisition)
        self.status_label = QtWidgets.QLabel("Ready")
        self.status_label.setMinimumWidth(210)
        controls.addWidget(self.start_button)
        controls.addWidget(self.trigger_button)
        controls.addWidget(self.stop_button)
        controls.addStretch(1)
        controls.addWidget(self.status_label)
        layout.addLayout(controls)
        self.statusBar().showMessage("Ready")
        return card

    def _build_vibration_settings(self, tabs: QtWidgets.QTabWidget) -> None:
        page = QtWidgets.QWidget()
        grid = QtWidgets.QGridLayout(page)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)

        config = self.startup_config.vibration
        self.accel_rate = self._double_spin(1, 200000, config.sample_rate_hz, decimals=3)
        self.accel_samples = self._int_spin(1, 50_000_000, config.segment_samples)
        self.accel_seconds = self._double_spin(0.001, 86400, config.segment_seconds, decimals=6)
        self.accel_min = self._double_spin(-100000, 100000, config.min_g, decimals=3)
        self.accel_max = self._double_spin(-100000, 100000, config.max_g, decimals=3)
        self.accel_sensitivity = self._double_spin(
            0.001,
            1_000_000,
            config.sensitivity_mv_per_g,
            decimals=6,
        )
        self.accel_excitation = self._double_spin(0.0, 0.05, config.excitation_current_a, decimals=6)
        self.accel_settle = self._double_spin(0.0, 120, config.settle_seconds, decimals=3)
        self.accel_coupling = QtWidgets.QComboBox()
        self.accel_coupling.addItems(["AC", "DC", "GND", "NONE"])
        self._set_combo_text(self.accel_coupling, config.coupling.upper())

        fields = [
            ("Sample rate Hz", self.accel_rate),
            ("Segment samples", self.accel_samples),
            ("Segment seconds", self.accel_seconds),
            ("Min g", self.accel_min),
            ("Max g", self.accel_max),
            ("Sensitivity mV/g", self.accel_sensitivity),
            ("IEPE A", self.accel_excitation),
            ("Settle seconds", self.accel_settle),
            ("Coupling", self.accel_coupling),
        ]
        self._add_form_fields(grid, fields)
        tabs.addTab(page, "Vibration")

    def _build_temperature_settings(self, tabs: QtWidgets.QTabWidget) -> None:
        page = QtWidgets.QWidget()
        grid = QtWidgets.QGridLayout(page)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)

        config = self.startup_config.temperature
        self.temp_rate = self._double_spin(0.001, 1000, config.sample_rate_hz, decimals=6)
        self.temp_samples = self._int_spin(1, 50_000_000, config.segment_samples)
        self.temp_seconds = self._double_spin(0.001, 86400, config.segment_seconds, decimals=6)
        self.temp_min = self._double_spin(-273.15, 10000, config.min_deg_c, decimals=3)
        self.temp_max = self._double_spin(-273.15, 10000, config.max_deg_c, decimals=3)
        self.temp_excitation = self._double_spin(
            0.0,
            0.05,
            config.rtd.excitation_current_a,
            decimals=6,
        )
        self.temp_r0 = self._double_spin(0.001, 1_000_000, config.rtd.r0_ohms, decimals=6)
        self.temp_rtd_type = QtWidgets.QComboBox()
        self.temp_rtd_type.addItems(["PT_3851", "PT_3750", "PT_3911", "PT_3916", "PT_3920", "PT_3928"])
        self._set_combo_text(self.temp_rtd_type, config.rtd.type)
        self.temp_wire = QtWidgets.QComboBox()
        self.temp_wire.addItems(["FOUR_WIRE", "THREE_WIRE", "TWO_WIRE"])
        self._set_combo_text(self.temp_wire, config.rtd.wiring)

        fields = [
            ("Sample rate Hz", self.temp_rate),
            ("Segment samples", self.temp_samples),
            ("Segment seconds", self.temp_seconds),
            ("Min degC", self.temp_min),
            ("Max degC", self.temp_max),
            ("RTD excitation A", self.temp_excitation),
            ("RTD R0 ohms", self.temp_r0),
            ("RTD type", self.temp_rtd_type),
            ("RTD wiring", self.temp_wire),
        ]
        self._add_form_fields(grid, fields)
        tabs.addTab(page, "Temperature")

    def _build_force_settings(self, tabs: QtWidgets.QTabWidget) -> None:
        page = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(page)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(10)

        device = self.x505a_config
        startup = self.startup_config.force
        grid = QtWidgets.QGridLayout()
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)

        self.force_port_combo = QtWidgets.QComboBox()
        self.force_port_combo.setEditable(True)
        ports = self._available_serial_ports()
        if device.port and device.port not in ports:
            ports.append(device.port)
        self.force_port_combo.addItems(ports)
        self.force_port_combo.setCurrentText(device.port)
        self.force_slave_id = self._int_spin(1, 247, device.slave_id)
        self.force_baudrate = self._int_spin(1200, 2_000_000, device.baudrate)
        self.force_rate = self._double_spin(
            0.1,
            320.0,
            startup.sample_rate_hz,
            decimals=3,
        )
        self.force_samples = self._int_spin(1, 1_000_000, startup.segment_samples)
        self.force_seconds = self._double_spin(
            0.01,
            86400,
            startup.segment_seconds,
            decimals=3,
        )
        self.force_plot_window = self._double_spin(
            1.0,
            86400,
            startup.plot_window_s,
            decimals=3,
        )
        self.force_plot_min = self._double_spin(
            -1_000_000_000,
            1_000_000_000,
            startup.plot_min,
            decimals=3,
        )
        self.force_plot_max = self._double_spin(
            -1_000_000_000,
            1_000_000_000,
            startup.plot_max,
            decimals=3,
        )

        fields = [
            ("COM", self.force_port_combo),
            ("Slave ID", self.force_slave_id),
            ("Baud", self.force_baudrate),
            ("Sample rate Hz", self.force_rate),
            ("Segment samples", self.force_samples),
            ("Segment seconds", self.force_seconds),
            ("Plot window s", self.force_plot_window),
            ("Plot Y min", self.force_plot_min),
            ("Plot Y max", self.force_plot_max),
        ]
        self._add_form_fields(grid, fields)
        layout.addLayout(grid)

        controls = QtWidgets.QHBoxLayout()
        self.force_zero_button = QtWidgets.QPushButton("Zero force reading")
        self.force_zero_button.clicked.connect(self.zero_force_reading)
        self.force_status_label = QtWidgets.QLabel("Stopped-state command only")
        self.force_status_label.setObjectName("small")
        controls.addWidget(self.force_zero_button)
        controls.addWidget(self.force_status_label)
        controls.addStretch(1)
        layout.addLayout(controls)

        note = QtWidgets.QLabel(
            "Zero writes command 10 only. Weight/digital calibration and restore "
            "are not available in this UI."
        )
        note.setWordWrap(True)
        note.setObjectName("small")
        layout.addWidget(note)
        layout.addStretch(1)
        tabs.addTab(page, "Force")

    def _build_spindle_settings(self, tabs: QtWidgets.QTabWidget) -> None:
        config = self.spindle_config
        startup = self.startup_config.spindle
        page = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(page)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(10)

        conn_grid = QtWidgets.QGridLayout()
        conn_grid.setColumnStretch(1, 1)
        self.spindle_port_combo = QtWidgets.QComboBox()
        self.spindle_port_combo.setEditable(True)
        ports = self._available_serial_ports()
        if config.serial.port not in ports:
            ports.append(config.serial.port)
        self.spindle_port_combo.addItems(ports)
        self.spindle_port_combo.setCurrentText(config.serial.port)
        self.spindle_baud = self._int_spin(1200, 2_000_000, config.serial.baudrate)
        self.spindle_connect_button = QtWidgets.QPushButton("Connect")
        self.spindle_connect_button.clicked.connect(self.toggle_spindle_connection)
        self.spindle_connection_label = QtWidgets.QLabel("Disconnected")
        self.spindle_connection_label.setObjectName("small")
        conn_grid.addWidget(QtWidgets.QLabel("COM"), 0, 0)
        conn_grid.addWidget(self.spindle_port_combo, 0, 1)
        conn_grid.addWidget(QtWidgets.QLabel("Baud"), 1, 0)
        conn_grid.addWidget(self.spindle_baud, 1, 1)
        conn_grid.addWidget(self.spindle_connect_button, 0, 2)
        conn_grid.addWidget(self.spindle_connection_label, 1, 2)
        layout.addLayout(conn_grid)

        control_grid = QtWidgets.QGridLayout()
        control_grid.setColumnStretch(1, 1)
        target_rpm = min(startup.default_target_rpm, config.safety.max_rpm)
        self.spindle_target_rpm = self._int_spin(0, config.safety.max_rpm, target_rpm)
        self.spindle_plot_window = self._double_spin(1, 3600, startup.plot_window_s, decimals=1)
        self.spindle_set_button = QtWidgets.QPushButton("Set Speed")
        self.spindle_set_button.clicked.connect(self.set_spindle_speed)
        self.spindle_stop_button = QtWidgets.QPushButton("Stop Spindle")
        self.spindle_stop_button.clicked.connect(self.stop_spindle)
        self.spindle_set_button.setEnabled(False)
        self.spindle_stop_button.setEnabled(False)
        control_grid.addWidget(QtWidgets.QLabel("Target rpm"), 0, 0)
        control_grid.addWidget(self.spindle_target_rpm, 0, 1)
        control_grid.addWidget(self.spindle_set_button, 0, 2)
        control_grid.addWidget(self.spindle_stop_button, 0, 3)
        control_grid.addWidget(QtWidgets.QLabel("Plot win s"), 1, 0)
        control_grid.addWidget(self.spindle_plot_window, 1, 1)
        layout.addLayout(control_grid)

        metrics = QtWidgets.QGridLayout()
        metrics.setColumnStretch(1, 1)
        self.spindle_actual_label = QtWidgets.QLabel("-- rpm")
        self.spindle_current_label = QtWidgets.QLabel("-- A")
        self.spindle_target_label = QtWidgets.QLabel("Target 0 rpm")
        self.spindle_quality_label = QtWidgets.QLabel("No spindle data")
        self.spindle_actual_label.setObjectName("metric")
        self.spindle_current_label.setObjectName("metric")
        self.spindle_target_label.setObjectName("small")
        self.spindle_quality_label.setObjectName("small")
        metrics.addWidget(QtWidgets.QLabel("Actual"), 0, 0)
        metrics.addWidget(self.spindle_actual_label, 0, 1)
        metrics.addWidget(QtWidgets.QLabel("Current"), 1, 0)
        metrics.addWidget(self.spindle_current_label, 1, 1)
        metrics.addWidget(QtWidgets.QLabel("Target"), 2, 0)
        metrics.addWidget(self.spindle_target_label, 2, 1)
        metrics.addWidget(QtWidgets.QLabel("Status"), 3, 0)
        metrics.addWidget(self.spindle_quality_label, 3, 1, 1, 3)
        layout.addLayout(metrics)
        layout.addStretch(1)
        tabs.addTab(page, "Spindle")

    def _build_standard_flow_settings(self, tabs: QtWidgets.QTabWidget) -> None:
        config = self.startup_config.standard_flow
        multi_config = self.startup_config.multi_speed_flow
        max_rpm = self.spindle_config.safety.max_rpm
        min_rpm = 1
        page = QtWidgets.QWidget()
        page_layout = QtWidgets.QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        content = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(content)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(10)

        self.standard_workflow_tabs = QtWidgets.QTabWidget()

        legacy_page = QtWidgets.QWidget()
        legacy_layout = QtWidgets.QVBoxLayout(legacy_page)
        legacy_layout.setContentsMargins(6, 6, 6, 6)
        grid = QtWidgets.QGridLayout()
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        self.standard_start_rpm = self._int_spin(min_rpm, max_rpm, min(max(config.start_rpm, min_rpm), max_rpm))
        self.standard_step_rpm = self._int_spin(1, max_rpm, min(max(1, config.step_rpm), max_rpm))
        self.standard_max_rpm = self._int_spin(min_rpm, max_rpm, min(max(config.max_rpm, min_rpm), max_rpm))
        self.standard_transition_hold = self._double_spin(0.1, 86400, config.transition_hold_s, decimals=1)
        self.standard_max_hold = self._double_spin(0.1, 86400, config.max_hold_s, decimals=1)
        fields = [
            ("Start rpm", self.standard_start_rpm),
            ("Step rpm", self.standard_step_rpm),
            ("Max rpm", self.standard_max_rpm),
            ("Transition hold s", self.standard_transition_hold),
            ("Max hold s", self.standard_max_hold),
        ]
        self._add_form_fields(grid, fields)
        legacy_layout.addLayout(grid)

        self.standard_start_button = QtWidgets.QPushButton("Start Standard Run")
        self.standard_start_button.setObjectName("startButton")
        self.standard_start_button.clicked.connect(self.start_standard_workflow)
        legacy_layout.addWidget(self.standard_start_button)
        legacy_layout.addStretch(1)
        self.standard_workflow_tabs.addTab(legacy_page, "Fixed stepped")

        multi_page = QtWidgets.QWidget()
        multi_layout = QtWidgets.QVBoxLayout(multi_page)
        multi_layout.setContentsMargins(6, 6, 6, 6)
        self.multi_speed_stage_table = QtWidgets.QTableWidget(0, 2)
        self.multi_speed_stage_table.setHorizontalHeaderLabels(["Target rpm", "Min warm-up min"])
        self.multi_speed_stage_table.horizontalHeader().setSectionResizeMode(
            QtWidgets.QHeaderView.Stretch
        )
        self.multi_speed_stage_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.multi_speed_stage_table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.multi_speed_stage_table.setMinimumHeight(150)
        for stage in multi_config.stages:
            self._add_multi_speed_stage_row(stage.target_rpm, stage.min_warmup_s / 60.0)
        multi_layout.addWidget(self.multi_speed_stage_table)

        stage_controls = QtWidgets.QHBoxLayout()
        self.multi_speed_add_button = QtWidgets.QPushButton("Add stage")
        self.multi_speed_remove_button = QtWidgets.QPushButton("Remove")
        self.multi_speed_up_button = QtWidgets.QPushButton("Move up")
        self.multi_speed_down_button = QtWidgets.QPushButton("Move down")
        self.multi_speed_add_button.clicked.connect(self._add_default_multi_speed_stage)
        self.multi_speed_remove_button.clicked.connect(self._remove_multi_speed_stage)
        self.multi_speed_up_button.clicked.connect(lambda: self._move_multi_speed_stage(-1))
        self.multi_speed_down_button.clicked.connect(lambda: self._move_multi_speed_stage(1))
        for button in (
            self.multi_speed_add_button,
            self.multi_speed_remove_button,
            self.multi_speed_up_button,
            self.multi_speed_down_button,
        ):
            stage_controls.addWidget(button)
        stage_controls.addStretch(1)
        multi_layout.addLayout(stage_controls)

        multi_grid = QtWidgets.QGridLayout()
        multi_grid.setColumnStretch(1, 1)
        self.multi_speed_temperature_channel = QtWidgets.QComboBox()
        self.multi_speed_slope_limit = self._double_spin(
            0.001,
            100.0,
            multi_config.max_abs_slope_deg_c_per_min,
            decimals=3,
        )
        self.multi_speed_slope_limit.setSuffix(" degC/min")
        self.multi_speed_ramp_start_rpm = self._int_spin(
            min_rpm,
            max_rpm,
            min(max(multi_config.initial_ramp.start_rpm, min_rpm), max_rpm),
        )
        self.multi_speed_ramp_step_rpm = self._int_spin(
            1,
            max_rpm,
            min(max(1, multi_config.initial_ramp.step_rpm), max_rpm),
        )
        self.multi_speed_ramp_hold = self._double_spin(
            0.1,
            86400.0,
            multi_config.initial_ramp.hold_s,
            decimals=1,
        )
        self.multi_speed_ramp_hold.setSuffix(" s")
        multi_grid.addWidget(QtWidgets.QLabel("Thermal NTC channel"), 0, 0)
        multi_grid.addWidget(self.multi_speed_temperature_channel, 0, 1)
        multi_grid.addWidget(QtWidgets.QLabel("Max |temperature rate|"), 1, 0)
        multi_grid.addWidget(self.multi_speed_slope_limit, 1, 1)
        multi_grid.addWidget(QtWidgets.QLabel("Initial ramp start rpm"), 2, 0)
        multi_grid.addWidget(self.multi_speed_ramp_start_rpm, 2, 1)
        multi_grid.addWidget(QtWidgets.QLabel("Initial ramp step rpm"), 3, 0)
        multi_grid.addWidget(self.multi_speed_ramp_step_rpm, 3, 1)
        multi_grid.addWidget(QtWidgets.QLabel("Transition hold after speed reached"), 4, 0)
        multi_grid.addWidget(self.multi_speed_ramp_hold, 4, 1)
        multi_grid.addWidget(
            QtWidgets.QLabel(
                f"Trend window {multi_config.thermal_window_s:g}s; "
                f"capture {multi_config.capture_duration_s:g}s"
            ),
            5,
            0,
            1,
            2,
        )
        self.multi_speed_ramp_summary = QtWidgets.QLabel()
        self.multi_speed_ramp_summary.setWordWrap(True)
        self.multi_speed_ramp_summary.setText(
            "Each transition countdown starts only after valid actual speed enters "
            f"the +/-{multi_config.speed_tolerance_rpm:g} rpm tolerance."
        )
        multi_grid.addWidget(self.multi_speed_ramp_summary, 6, 0, 1, 2)
        multi_layout.addLayout(multi_grid)
        self._refresh_multi_speed_temperature_channels()

        self.multi_speed_start_button = QtWidgets.QPushButton("Start Multi-Speed Thermal Run")
        self.multi_speed_start_button.setObjectName("startButton")
        self.multi_speed_start_button.clicked.connect(self.start_multi_speed_workflow)
        multi_layout.addWidget(self.multi_speed_start_button)
        self.standard_workflow_tabs.addTab(multi_page, "Multi-speed thermal")
        layout.addWidget(self.standard_workflow_tabs)

        controls = QtWidgets.QHBoxLayout()
        self.standard_emergency_button = QtWidgets.QPushButton("Emergency Stop")
        self.standard_emergency_button.setObjectName("emergencyButton")
        self.standard_emergency_button.setEnabled(False)
        self.standard_emergency_button.clicked.connect(self.emergency_stop_standard_workflow)
        self.standard_tag_button = QtWidgets.QPushButton("Tag Next 1 Min（埋标签）")
        self.standard_tag_button.setObjectName("triggerButton")
        self.standard_tag_button.setEnabled(False)
        self.standard_tag_button.clicked.connect(self.start_tag_capture)
        controls.addWidget(self.standard_tag_button)
        controls.addWidget(self.standard_emergency_button)
        controls.addStretch(1)
        layout.addLayout(controls)

        status_grid = QtWidgets.QGridLayout()
        status_grid.setColumnStretch(1, 1)
        self.standard_status_label = QtWidgets.QLabel("Idle")
        self.standard_step_label = QtWidgets.QLabel("--")
        self.standard_target_label = QtWidgets.QLabel("-- rpm")
        self.standard_remaining_label = QtWidgets.QLabel("--")
        self.standard_warmup_label = QtWidgets.QLabel("--")
        self.standard_thermal_label = QtWidgets.QLabel("--")
        self.standard_progress = QtWidgets.QProgressBar()
        self.standard_progress.setRange(0, 1000)
        self.standard_progress.setValue(0)
        self.standard_tag_status_label = QtWidgets.QLabel("Ready")
        self.standard_tag_progress = QtWidgets.QProgressBar()
        self.standard_tag_progress.setRange(0, 1000)
        self.standard_tag_progress.setValue(0)
        status_grid.addWidget(QtWidgets.QLabel("Status"), 0, 0)
        status_grid.addWidget(self.standard_status_label, 0, 1)
        status_grid.addWidget(QtWidgets.QLabel("Step"), 1, 0)
        status_grid.addWidget(self.standard_step_label, 1, 1)
        status_grid.addWidget(QtWidgets.QLabel("Target"), 2, 0)
        status_grid.addWidget(self.standard_target_label, 2, 1)
        status_grid.addWidget(QtWidgets.QLabel("Remaining"), 3, 0)
        status_grid.addWidget(self.standard_remaining_label, 3, 1)
        status_grid.addWidget(QtWidgets.QLabel("Warm-up elapsed"), 4, 0)
        status_grid.addWidget(self.standard_warmup_label, 4, 1)
        status_grid.addWidget(QtWidgets.QLabel("Thermal trend"), 5, 0)
        status_grid.addWidget(self.standard_thermal_label, 5, 1)
        status_grid.addWidget(self.standard_progress, 6, 0, 1, 2)
        status_grid.addWidget(QtWidgets.QLabel("Tag window"), 7, 0)
        status_grid.addWidget(self.standard_tag_status_label, 7, 1)
        status_grid.addWidget(self.standard_tag_progress, 8, 0, 1, 2)
        layout.addLayout(status_grid)
        layout.addStretch(1)
        scroll.setWidget(content)
        page_layout.addWidget(scroll)
        tabs.addTab(page, "Standard Flow")

    def _build_record_settings(self, tabs: QtWidgets.QTabWidget) -> None:
        page = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)

        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        content = QtWidgets.QWidget()
        content_layout = QtWidgets.QVBoxLayout(content)
        content_layout.setContentsMargins(8, 8, 8, 8)
        content_layout.setSpacing(10)

        record_config = self.startup_config.record
        self.spindle_id_edit = self._line_edit(record_config.spindle_id_placeholder)
        self.spindle_model_edit = self._line_edit()
        self.spindle_rated_speed_edit = self._line_edit("rpm")
        self.spindle_max_speed_edit = self._line_edit("rpm")
        self.test_date_edit = QtWidgets.QDateEdit(QtCore.QDate.currentDate())
        self.test_date_edit.setCalendarPopup(True)
        self.test_date_edit.setDisplayFormat("yyyy-MM-dd")
        self.accum_runtime_edit = self._line_edit("hours")
        content_layout.addWidget(
            self._metadata_section(
                "Spindle",
                [
                    ("Spindle ID", self.spindle_id_edit),
                    ("Model", self.spindle_model_edit),
                    ("Rated rpm", self.spindle_rated_speed_edit),
                    ("Max rpm", self.spindle_max_speed_edit),
                    ("Test date", self.test_date_edit),
                    ("Runtime h", self.accum_runtime_edit),
                ],
            )
        )

        self.target_speed_edit = self._line_edit("rpm")
        self.actual_speed_edit = self._line_edit("rpm")
        self.ramp_method_edit = self._line_edit("linear / step / manual")
        self.run_duration_edit = self._line_edit("seconds")
        self.preheated_checkbox = QtWidgets.QCheckBox()
        self.thermal_state_combo = QtWidgets.QComboBox()
        self.thermal_state_combo.addItems(["", "cold", "warming", "thermalstable", "cooldown"])
        self.speed_fluctuation_edit = self._line_edit("rpm range")
        self.phase_signal_checkbox = QtWidgets.QCheckBox()
        content_layout.addWidget(
            self._metadata_section(
                "Condition and speed",
                [
                    ("Target rpm", self.target_speed_edit),
                    ("Actual rpm", self.actual_speed_edit),
                    ("Ramp method", self.ramp_method_edit),
                    ("Run duration s", self.run_duration_edit),
                    ("Preheated", self.preheated_checkbox),
                    ("Thermal state", self.thermal_state_combo),
                    ("Speed fluct.", self.speed_fluctuation_edit),
                    ("Phase signal", self.phase_signal_checkbox),
                ],
            )
        )

        self.temp_front_edit = self._line_edit("degC")
        self.temp_rear_edit = self._line_edit("degC")
        self.temp_motor_edit = self._line_edit("degC")
        self.temp_ambient_edit = self._line_edit("degC")
        content_layout.addWidget(
            self._metadata_section(
                "Temperature record",
                [
                    ("Front bearing", self.temp_front_edit),
                    ("Rear bearing", self.temp_rear_edit),
                    ("Motor housing", self.temp_motor_edit),
                    ("Ambient", self.temp_ambient_edit),
                ],
            )
        )

        self.abnormal_noise_checkbox = QtWidgets.QCheckBox()
        self.over_temperature_checkbox = QtWidgets.QCheckBox()
        self.alarm_checkbox = QtWidgets.QCheckBox()
        self.cable_loose_checkbox = QtWidgets.QCheckBox()
        self.acquisition_interrupted_checkbox = QtWidgets.QCheckBox()
        self.misoperation_checkbox = QtWidgets.QCheckBox()
        self.exception_note_edit = self._line_edit()
        content_layout.addWidget(
            self._metadata_section(
                "Exceptions",
                [
                    ("Abnormal noise", self.abnormal_noise_checkbox),
                    ("Over temp", self.over_temperature_checkbox),
                    ("Alarm", self.alarm_checkbox),
                    ("Cable loose", self.cable_loose_checkbox),
                    ("Acq interrupted", self.acquisition_interrupted_checkbox),
                    ("Misoperation", self.misoperation_checkbox),
                    ("Note", self.exception_note_edit),
                ],
            )
        )

        self.rotation_accuracy_checkbox = QtWidgets.QCheckBox()
        self.rotation_accuracy_value_edit = self._line_edit()
        self.rotation_accuracy_position_edit = self._line_edit()
        self.rotation_accuracy_condition_edit = self._line_edit()
        self.sample_label_edit = self._line_edit(record_config.sample_label_placeholder)
        content_layout.addWidget(
            self._metadata_section(
                "Follow-up label",
                [
                    ("Accuracy measured", self.rotation_accuracy_checkbox),
                    ("Accuracy value", self.rotation_accuracy_value_edit),
                    ("Measure position", self.rotation_accuracy_position_edit),
                    ("Measure condition", self.rotation_accuracy_condition_edit),
                    ("Label", self.sample_label_edit),
                ],
            )
        )

        content_layout.addStretch(1)
        scroll.setWidget(content)
        layout.addWidget(scroll)
        tabs.addTab(page, "Record")

    def _build_plot_card(self) -> QtWidgets.QWidget:
        card = self._card()
        layout = QtWidgets.QVBoxLayout(card)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        toolbar = QtWidgets.QGridLayout()
        title = QtWidgets.QLabel("Live plot")
        title.setObjectName("title")
        vibration = self.startup_config.vibration
        temperature = self.startup_config.temperature
        self.accel_plot_window = self._double_spin(0.25, 3600, vibration.plot_window_s, decimals=3)
        self.accel_plot_min = self._double_spin(-100000, 100000, vibration.plot_min_g, decimals=3)
        self.accel_plot_max = self._double_spin(-100000, 100000, vibration.plot_max_g, decimals=3)
        self.temp_plot_window = self._double_spin(1, 86400, temperature.plot_window_s, decimals=3)
        self.temp_plot_min = self._double_spin(-273.15, 10000, temperature.plot_min_deg_c, decimals=3)
        self.temp_plot_max = self._double_spin(-273.15, 10000, temperature.plot_max_deg_c, decimals=3)
        self.temp_alert_threshold = self._double_spin(-273.15, 10000, temperature.alert_deg_c, decimals=1)
        self.current_temp_label = QtWidgets.QLabel("Temp -- degC")
        self.current_temp_label.setObjectName("tempBadge")
        self.current_temp_label.setAlignment(QtCore.Qt.AlignCenter)
        self.current_temp_label.setMinimumWidth(340)
        self.current_temp_label.setMinimumHeight(48)
        self.current_force_label = QtWidgets.QLabel("Force --")
        self.current_force_label.setObjectName("forceBadge")
        self.current_force_label.setAlignment(QtCore.Qt.AlignCenter)
        self.current_force_label.setMinimumWidth(220)
        self.current_force_label.setMinimumHeight(48)
        for spin in (
            self.accel_plot_window,
            self.accel_plot_min,
            self.accel_plot_max,
            self.temp_plot_window,
            self.temp_plot_min,
            self.temp_plot_max,
            self.temp_alert_threshold,
        ):
            spin.setFixedWidth(88)

        toolbar.addWidget(title, 0, 0, 2, 1)
        toolbar.addWidget(QtWidgets.QLabel("Vib win s"), 0, 1)
        toolbar.addWidget(self.accel_plot_window, 0, 2)
        toolbar.addWidget(QtWidgets.QLabel("Y min"), 0, 3)
        toolbar.addWidget(self.accel_plot_min, 0, 4)
        toolbar.addWidget(QtWidgets.QLabel("Y max"), 0, 5)
        toolbar.addWidget(self.accel_plot_max, 0, 6)
        toolbar.addWidget(QtWidgets.QLabel("Temp win s"), 1, 1)
        toolbar.addWidget(self.temp_plot_window, 1, 2)
        toolbar.addWidget(QtWidgets.QLabel("Y min"), 1, 3)
        toolbar.addWidget(self.temp_plot_min, 1, 4)
        toolbar.addWidget(QtWidgets.QLabel("Y max"), 1, 5)
        toolbar.addWidget(self.temp_plot_max, 1, 6)
        toolbar.addWidget(QtWidgets.QLabel("Alert degC"), 0, 8)
        toolbar.addWidget(self.temp_alert_threshold, 0, 9)
        toolbar.addWidget(self.current_temp_label, 1, 8, 1, 2)
        toolbar.addWidget(self.current_force_label, 2, 8, 1, 4)
        toolbar.setColumnStretch(7, 1)
        layout.addLayout(toolbar)
        self._update_temperature_badge()
        self._update_force_badge()

        tabs = QtWidgets.QTabWidget()
        for signal_type in PLOT_SIGNAL_TYPES:
            panel = PlotPanel(signal_type)
            self.plot_panels[signal_type] = panel
            tabs.addTab(panel, signal_type.label)
        self.spindle_plot_panel = SpindlePlotPanel()
        tabs.addTab(self.spindle_plot_panel, "Spindle")
        layout.addWidget(tabs, stretch=1)
        return card

    def _build_log_card(self) -> QtWidgets.QWidget:
        card = self._card()
        layout = QtWidgets.QVBoxLayout(card)
        layout.setContentsMargins(10, 10, 10, 10)
        title = QtWidgets.QLabel("Log")
        title.setObjectName("title")
        self.log_text = QtWidgets.QPlainTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setFixedHeight(130)
        layout.addWidget(title)
        layout.addWidget(self.log_text)
        return card

    def _line_edit(self, placeholder: str = "") -> QtWidgets.QLineEdit:
        edit = QtWidgets.QLineEdit()
        if placeholder:
            edit.setPlaceholderText(placeholder)
        return edit

    def _double_spin(self, minimum: float, maximum: float, value: float, decimals: int = 3) -> QtWidgets.QDoubleSpinBox:
        spin = QtWidgets.QDoubleSpinBox()
        spin.setRange(minimum, maximum)
        spin.setDecimals(decimals)
        spin.setValue(value)
        spin.setKeyboardTracking(False)
        return spin

    def _int_spin(self, minimum: int, maximum: int, value: int) -> QtWidgets.QSpinBox:
        spin = QtWidgets.QSpinBox()
        spin.setRange(minimum, maximum)
        spin.setValue(value)
        spin.setKeyboardTracking(False)
        return spin

    def _set_combo_text(self, combo: QtWidgets.QComboBox, value: str) -> None:
        index = combo.findText(value)
        if index < 0:
            combo.addItem(value)
            index = combo.findText(value)
        combo.setCurrentIndex(index)

    def _add_form_fields(
        self,
        grid: QtWidgets.QGridLayout,
        fields: list[tuple[str, QtWidgets.QWidget]],
        columns: int = 2,
    ) -> None:
        for index, (label_text, widget) in enumerate(fields):
            row = index // columns
            column = (index % columns) * 2
            grid.addWidget(QtWidgets.QLabel(label_text), row, column)
            grid.addWidget(widget, row, column + 1)

    def _metadata_section(self, title_text: str, fields: list[tuple[str, QtWidgets.QWidget]]) -> QtWidgets.QWidget:
        section = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(section)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        title = QtWidgets.QLabel(title_text)
        title.setObjectName("small")
        layout.addWidget(title)

        grid = QtWidgets.QGridLayout()
        grid.setColumnStretch(1, 1)
        self._add_form_fields(grid, fields, columns=1)
        layout.addLayout(grid)
        return section

    def _available_serial_ports(self) -> list[str]:
        try:
            from serial.tools import list_ports

            return [port.device for port in list_ports.comports()]
        except Exception:
            return []

    def _connect_setting_sync(self) -> None:
        self.accel_rate.valueChanged.connect(lambda _value: self._sync_segment_fields("accel", "rate_or_samples"))
        self.accel_samples.valueChanged.connect(lambda _value: self._sync_segment_fields("accel", "rate_or_samples"))
        self.accel_seconds.valueChanged.connect(lambda _value: self._sync_segment_fields("accel", "seconds"))
        self.temp_rate.valueChanged.connect(lambda _value: self._sync_segment_fields("temp", "rate_or_samples"))
        self.temp_samples.valueChanged.connect(lambda _value: self._sync_segment_fields("temp", "rate_or_samples"))
        self.temp_seconds.valueChanged.connect(lambda _value: self._sync_segment_fields("temp", "seconds"))
        self.force_rate.valueChanged.connect(
            lambda _value: self._sync_segment_fields("force", "rate_or_samples")
        )
        self.force_samples.valueChanged.connect(
            lambda _value: self._sync_segment_fields("force", "rate_or_samples")
        )
        self.force_seconds.valueChanged.connect(
            lambda _value: self._sync_segment_fields("force", "seconds")
        )
        for widget in (
            self.accel_plot_window,
            self.accel_plot_min,
            self.accel_plot_max,
            self.temp_plot_window,
            self.temp_plot_min,
            self.temp_plot_max,
            self.force_plot_window,
            self.force_plot_min,
            self.force_plot_max,
        ):
            widget.valueChanged.connect(lambda _value: self._refresh_plot_display_settings())
        self.temp_alert_threshold.valueChanged.connect(lambda _value: self._update_temperature_badge())
        self._refresh_plot_display_settings()

    def _sync_segment_fields(self, group: str, changed: str) -> None:
        if self._syncing_fields:
            return
        if group == "accel":
            rate = self.accel_rate
            samples = self.accel_samples
            seconds = self.accel_seconds
        elif group == "temp":
            rate = self.temp_rate
            samples = self.temp_samples
            seconds = self.temp_seconds
        elif group == "force":
            rate = self.force_rate
            samples = self.force_samples
            seconds = self.force_seconds
        else:
            raise ValueError(f"Unsupported segment settings group: {group}")

        try:
            self._syncing_fields = True
            if changed == "seconds":
                samples.setValue(max(1, int(round(rate.value() * seconds.value()))))
            else:
                seconds.setValue(samples.value() / rate.value())
        finally:
            self._syncing_fields = False

    def refresh_devices(self) -> None:
        if self.controller.running:
            QtWidgets.QMessageBox.information(self, "DAQmx", "Stop acquisition before refreshing devices.")
            return

        self._remember_current_channel_defaults()
        self._clear_channel_rows()
        snapshot = {"devices": []}
        try:
            for result in reserve_network_devices(override=self.override_checkbox.isChecked()):
                self._log(f"{result.device}: {'reserved' if result.ok else 'reservation failed'} {result.message}")
                if result.ok:
                    self.reserved_device_names.add(result.device)
            snapshot = get_system_snapshot()
        except Exception as exc:
            self._log(f"NI device refresh failed: {type(exc).__name__}: {exc}")

        try:
            self.temperature_card_config = load_temperature_card_config(self.temperature_card_config_path)
            self._add_temperature_card_rows(self.temperature_card_config)
            self._refresh_multi_speed_temperature_channels()
        except Exception as exc:
            self._log(f"DAMX-8013 config skipped: {type(exc).__name__}: {exc}")

        try:
            self.x505a_config = self._x505a_config_from_ui()
            self._add_x505a_row(self.x505a_config)
        except Exception as exc:
            self._log(f"X505A config skipped: {type(exc).__name__}: {exc}")

        for device in snapshot["devices"]:
            signal_type = infer_signal_type(str(device.get("product_type") or ""))
            if signal_type is None:
                continue
            for channel in device.get("ai_channels", []):
                row = ChannelRowWidget(
                    module=device["name"],
                    product_type=str(device.get("product_type") or ""),
                    channel=channel,
                    signal_type=signal_type,
                    metadata=self._channel_metadata_default(channel),
                    selection_default=self._channel_selection_default(channel),
                    metadata_changed=self._handle_channel_metadata_changed,
                )
                self.channel_rows.append(row)
                self.channel_list_layout.insertWidget(self.channel_list_layout.count() - 1, row)

        if not self.channel_rows:
            empty = QtWidgets.QLabel(
                "No supported NI 9234, NI 9216, DAMX-8013, or X505A channels detected."
            )
            self.channel_list_layout.insertWidget(self.channel_list_layout.count() - 1, empty)
        self._log("Device refresh completed.")

    def _add_temperature_card_rows(self, config: Damx8013Config) -> None:
        for channel_number in range(1, DAMX8013_CHANNEL_COUNT + 1):
            channel_name = build_temperature_channel_name(config.port, channel_number)
            row = ChannelRowWidget(
                module=config.port,
                product_type=config.model,
                channel=channel_name,
                signal_type=SignalType.TEMPERATURE_NTC,
                metadata=self._channel_metadata_default(channel_name),
                selection_default=self._channel_selection_default(channel_name),
                metadata_changed=self._handle_channel_metadata_changed,
            )
            self.channel_rows.append(row)
            self.channel_list_layout.insertWidget(self.channel_list_layout.count() - 1, row)
        self._log(f"DAMX-8013 configured on {config.port}: 2 NTC channel(s).")

    def _add_x505a_row(self, config: X505AConfig) -> None:
        channel_name = build_force_channel_name(config.device_alias)
        module = config.device_alias
        if config.port:
            module = f"{module} ({config.port})"
        row = ChannelRowWidget(
            module=module,
            product_type=config.model,
            channel=channel_name,
            signal_type=SignalType.FORCE,
            metadata=self._channel_metadata_default(channel_name),
            selection_default=self._channel_selection_default(channel_name),
            metadata_changed=self._handle_channel_metadata_changed,
        )
        self.channel_rows.append(row)
        self.channel_list_layout.insertWidget(self.channel_list_layout.count() - 1, row)
        port_label = config.port or "COM not set"
        self._log(f"X505A configured as {config.device_alias}: {port_label}.")

    def _clear_channel_rows(self) -> None:
        for row in self.channel_rows:
            row.setParent(None)
            row.deleteLater()
        self.channel_rows.clear()
        while self.channel_list_layout.count() > 1:
            item = self.channel_list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def _channel_metadata_default(self, channel: str) -> SensorMetadata:
        return self.channel_metadata_defaults.get(channel, SensorMetadata())

    def _channel_selection_default(self, channel: str) -> ChannelSelectionStartupConfig:
        return self.channel_selection_defaults.get(channel, ChannelSelectionStartupConfig())

    def _handle_channel_metadata_changed(self, channel: str, metadata: SensorMetadata) -> None:
        if has_sensor_metadata(metadata):
            self.channel_metadata_defaults[channel] = metadata
        else:
            self.channel_metadata_defaults.pop(channel, None)

    def _remember_current_channel_metadata(self) -> None:
        for row in self.channel_rows:
            self._handle_channel_metadata_changed(row.channel, row.sensor_metadata)

    def _remember_current_channel_selection(self) -> None:
        for row in self.channel_rows:
            self.channel_selection_defaults[row.channel] = ChannelSelectionStartupConfig(
                plot=row.plot_checkbox.isChecked(),
                save=row.save_checkbox.isChecked(),
            )

    def _remember_current_channel_defaults(self) -> None:
        self._remember_current_channel_metadata()
        self._remember_current_channel_selection()

    def _save_channel_defaults(self) -> None:
        self._remember_current_channel_defaults()
        try:
            save_channel_defaults(
                STARTUP_CONFIG_PATH,
                self.channel_metadata_defaults,
                self.channel_selection_defaults,
            )
        except Exception as exc:
            self._log(f"Channel defaults save failed: {type(exc).__name__}: {exc}")
        else:
            self._log(f"Channel defaults saved: {STARTUP_CONFIG_PATH}")

    def start_acquisition(self) -> bool:
        if self.force_command_active:
            QtWidgets.QMessageBox.information(
                self,
                "X505A",
                "Wait for the X505A command to finish before starting acquisition.",
            )
            return False
        try:
            self._validate_plot_display_settings()
            config = self._build_run_configuration()
            self._refresh_plot_display_settings()
            self.controller.start(config)
        except Exception as exc:
            QtWidgets.QMessageBox.critical(self, "Start failed", str(exc))
            return False

        self.plot_buffers = {signal_type: {} for signal_type in PLOT_SIGNAL_TYPES}
        for panel in self.plot_panels.values():
            panel.clear()
        self.plot_dirty = set(PLOT_SIGNAL_TYPES)
        self.latest_temperatures.clear()
        self.latest_ntc_temperatures.clear()
        self.latest_force_reading = None
        self._update_temperature_badge()
        self._update_force_badge()
        self.monitoring_started_at = time.monotonic()
        self.recording_started_at = None
        self.recorded_segment_count = 0
        self.last_recorded_segment_count = 0
        self.recording_run_dir = None
        self.tag_capture_started_at = None
        self.tag_capture_dir = None
        self.tag_capture_finishing = False
        self.tag_capture_duration_s = TAG_CAPTURE_DURATION_S
        self.tag_capture_timer.stop()
        self.standard_tag_button.setEnabled(False)
        self.standard_tag_status_label.setText("Ready")
        self.standard_tag_progress.setValue(0)
        self.start_button.setEnabled(False)
        active_has_saves = self.controller.has_saves
        self.trigger_button.setEnabled(active_has_saves)
        self.stop_button.setEnabled(True)
        self._update_status_display()
        if active_has_saves:
            self._log("Monitoring started. Press Trigger to begin recording.")
        else:
            self._log("Monitoring started with no Save channels selected.")
        return True

    def trigger_recording(self) -> Path | None:
        try:
            run_dir = self.controller.trigger_recording()
        except Exception as exc:
            QtWidgets.QMessageBox.critical(self, "Trigger failed", str(exc))
            return None
        self.recording_started_at = time.monotonic()
        self.recorded_segment_count = 0
        self.recording_run_dir = run_dir
        self._start_spindle_recording(run_dir)
        self.trigger_button.setEnabled(False)
        self._update_status_display()
        self._log(f"Recording triggered: {run_dir}")
        return run_dir

    def start_tag_capture(self) -> None:
        legacy_run = self.standard_workflow_run
        multi_run = self.multi_speed_workflow_run
        multi_ready = multi_run is not None and multi_run.status == "ready_to_capture"
        legacy_ready = legacy_run is not None and legacy_run.status == "running"
        if not (multi_ready or legacy_ready) or not self.controller.recording:
            QtWidgets.QMessageBox.information(
                self,
                "Tag capture",
                "Tag capture is not available in the current workflow state.",
            )
            return
        if self.controller.tag_capture_active or self.controller.tag_capture_finishing:
            return
        workflow_context = None
        duration_s = TAG_CAPTURE_DURATION_S
        if multi_ready and multi_run is not None:
            self._close_thermal_balance_message()
            now = time.monotonic()
            snapshot = multi_run.snapshot(now)
            slope_is_within_limit = (
                snapshot.slope_deg_c_per_min is not None
                and abs(snapshot.slope_deg_c_per_min)
                <= multi_run.config.max_abs_slope_deg_c_per_min
            )
            if not slope_is_within_limit:
                slope = (
                    "unavailable"
                    if snapshot.slope_deg_c_per_min is None
                    else f"{snapshot.slope_deg_c_per_min:+.4f} degC/min"
                )
                choice = QtWidgets.QMessageBox.question(
                    self,
                    "Capture outside current balance limit",
                    (
                        "This stage reached thermal balance earlier, but the current "
                        f"temperature rate is {slope}.\n"
                        f"Configured limit: |rate| <= "
                        f"{multi_run.config.max_abs_slope_deg_c_per_min:.4f} degC/min.\n\n"
                        "Start the one-minute capture anyway?"
                    ),
                    QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
                    QtWidgets.QMessageBox.No,
                )
                if choice != QtWidgets.QMessageBox.Yes:
                    self._update_tag_capture_button()
                    return
            workflow_context = multi_run.begin_capture(now)
            duration_s = multi_run.config.capture_duration_s
        try:
            tag_dir = self.controller.start_tag_capture(
                duration_s,
                workflow_context=workflow_context,
            )
        except Exception as exc:
            QtWidgets.QMessageBox.critical(self, "Tag capture failed", str(exc))
            if multi_run is not None and multi_run.status == "capturing":
                self._finish_multi_speed_workflow(
                    "failed",
                    f"Multi-speed stage capture failed: {type(exc).__name__}: {exc}",
                    stop_spindle=True,
                    stop_acquisition=True,
                    stop_delay_ms=0,
                )
            return

        self.tag_capture_started_at = time.monotonic()
        self.tag_capture_duration_s = duration_s
        self.tag_capture_dir = tag_dir
        self.tag_capture_finishing = False
        self.standard_tag_button.setEnabled(False)
        self.standard_tag_status_label.setText(
            f"Capturing 00:00:00 / {format_elapsed(duration_s)}"
        )
        self.standard_tag_progress.setValue(0)
        self.tag_capture_timer.start()
        if multi_run is not None and multi_run.status == "capturing":
            self._annotate_manifest_with_multi_speed_workflow("running")
            self._update_multi_speed_workflow_display()
        self._log(f"Tag capture started for the next {duration_s:g} seconds: {tag_dir}")

    def _poll_tag_capture(self) -> None:
        started_at = self.tag_capture_started_at
        if started_at is None:
            self.tag_capture_timer.stop()
            return
        elapsed_s = max(0.0, time.monotonic() - started_at)
        duration_s = self.tag_capture_duration_s
        progress = min(1.0, elapsed_s / duration_s)
        self.standard_tag_progress.setValue(int(round(progress * 1000)))
        self.standard_tag_status_label.setText(
            f"Capturing {format_elapsed(min(elapsed_s, duration_s))} / "
            f"{format_elapsed(duration_s)}"
        )
        if elapsed_s < duration_s:
            return
        self.tag_capture_started_at = None
        self.tag_capture_finishing = True
        self.tag_capture_timer.stop()
        self.standard_tag_progress.setValue(1000)
        self.standard_tag_status_label.setText("Saving...")
        if self.multi_speed_workflow_run is not None:
            self.multi_speed_workflow_run.begin_saving()
            self._annotate_manifest_with_multi_speed_workflow("running")
            self._update_multi_speed_workflow_display()
        self.controller.stop_tag_capture(status="completed")

    def _interrupt_tag_capture(self) -> None:
        if not self.controller.tag_capture_active:
            return
        self.tag_capture_started_at = None
        self.tag_capture_finishing = True
        self.tag_capture_timer.stop()
        self.standard_tag_button.setEnabled(False)
        self.standard_tag_status_label.setText("Saving partial data...")
        self.controller.stop_tag_capture(status="interrupted")

    def _update_tag_capture_button(self) -> None:
        multi_run = self.multi_speed_workflow_run
        if multi_run is not None and multi_run.status not in {
            "completed",
            "failed",
            "emergency_stopped",
        }:
            enabled = (
                multi_run.status == "ready_to_capture"
                and self.controller.recording
                and not self.controller.tag_capture_active
                and not self.controller.tag_capture_finishing
                and not self.tag_capture_finishing
            )
            duration_s = multi_run.config.capture_duration_s
            duration_label = "1 Min" if abs(duration_s - 60.0) < 1e-9 else f"{duration_s:g}s"
            self.standard_tag_button.setText(f"Capture Current Stage ({duration_label})")
            self.standard_tag_button.setEnabled(enabled)
            return
        run = self.standard_workflow_run
        enabled = (
            run is not None
            and run.status == "running"
            and self.controller.recording
            and not self.controller.tag_capture_active
            and not self.controller.tag_capture_finishing
            and not self.tag_capture_finishing
        )
        self.standard_tag_button.setText("Tag Next 1 Min")
        self.standard_tag_button.setEnabled(enabled)

    def _refresh_multi_speed_temperature_channels(self) -> None:
        if not hasattr(self, "multi_speed_temperature_channel"):
            return
        current = self.multi_speed_temperature_channel.currentText().strip()
        configured = self.startup_config.multi_speed_flow.temperature_channel.strip()
        channels = [
            build_temperature_channel_name(self.temperature_card_config.port, channel_number)
            for channel_number in range(1, DAMX8013_CHANNEL_COUNT + 1)
        ]
        self.multi_speed_temperature_channel.clear()
        self.multi_speed_temperature_channel.addItems(channels)
        preferred = current or configured
        if preferred in channels:
            self.multi_speed_temperature_channel.setCurrentText(preferred)

    def _add_multi_speed_stage_row(self, target_rpm: int, warmup_min: float) -> None:
        row = self.multi_speed_stage_table.rowCount()
        self.multi_speed_stage_table.insertRow(row)
        rpm = self._int_spin(1, self.spindle_config.safety.max_rpm, target_rpm)
        warmup = self._double_spin(
            MIN_STAGE_WARMUP_S / 60.0,
            1440.0,
            max(MIN_STAGE_WARMUP_S / 60.0, warmup_min),
            decimals=1,
        )
        warmup.setSuffix(" min")
        self.multi_speed_stage_table.setCellWidget(row, 0, rpm)
        self.multi_speed_stage_table.setCellWidget(row, 1, warmup)
        self.multi_speed_stage_table.selectRow(row)

    def _add_default_multi_speed_stage(self) -> None:
        target = self.spindle_target_rpm.value()
        if self.multi_speed_stage_table.rowCount():
            widget = self.multi_speed_stage_table.cellWidget(
                self.multi_speed_stage_table.rowCount() - 1,
                0,
            )
            if isinstance(widget, QtWidgets.QSpinBox):
                target = widget.value()
        self._add_multi_speed_stage_row(target, MIN_STAGE_WARMUP_S / 60.0)

    def _remove_multi_speed_stage(self) -> None:
        row = self.multi_speed_stage_table.currentRow()
        if row < 0:
            row = self.multi_speed_stage_table.rowCount() - 1
        if row >= 0:
            self.multi_speed_stage_table.removeRow(row)

    def _move_multi_speed_stage(self, offset: int) -> None:
        row = self.multi_speed_stage_table.currentRow()
        target_row = row + offset
        if row < 0 or not 0 <= target_row < self.multi_speed_stage_table.rowCount():
            return
        stages = self._multi_speed_stage_values()
        stages[row], stages[target_row] = stages[target_row], stages[row]
        self.multi_speed_stage_table.setRowCount(0)
        for target_rpm, warmup_min in stages:
            self._add_multi_speed_stage_row(target_rpm, warmup_min)
        self.multi_speed_stage_table.selectRow(target_row)

    def _multi_speed_stage_values(self) -> list[tuple[int, float]]:
        stages = []
        for row in range(self.multi_speed_stage_table.rowCount()):
            rpm = self.multi_speed_stage_table.cellWidget(row, 0)
            warmup = self.multi_speed_stage_table.cellWidget(row, 1)
            if not isinstance(rpm, QtWidgets.QSpinBox) or not isinstance(
                warmup,
                QtWidgets.QDoubleSpinBox,
            ):
                continue
            stages.append((rpm.value(), warmup.value()))
        return stages

    def _multi_speed_workflow_config_from_ui(self) -> MultiSpeedWorkflowConfig:
        base = self.startup_config.multi_speed_flow
        stages = tuple(
            ThermalStageConfig(target_rpm=target_rpm, min_warmup_s=warmup_min * 60.0)
            for target_rpm, warmup_min in self._multi_speed_stage_values()
        )
        return MultiSpeedWorkflowConfig(
            stages=stages,
            temperature_channel=self.multi_speed_temperature_channel.currentText().strip(),
            thermal_window_s=base.thermal_window_s,
            max_abs_slope_deg_c_per_min=self.multi_speed_slope_limit.value(),
            capture_duration_s=base.capture_duration_s,
            speed_tolerance_rpm=base.speed_tolerance_rpm,
            speed_stable_s=base.speed_stable_s,
            speed_feedback_stale_s=base.speed_feedback_stale_s,
            speed_reach_timeout_s=base.speed_reach_timeout_s,
            speed_command_max_retries=base.speed_command_max_retries,
            temperature_stale_s=base.temperature_stale_s,
            initial_ramp=InitialRampConfig(
                start_rpm=self.multi_speed_ramp_start_rpm.value(),
                step_rpm=self.multi_speed_ramp_step_rpm.value(),
                hold_s=self.multi_speed_ramp_hold.value(),
            ),
        )

    def start_multi_speed_workflow(self) -> None:
        if self._standard_workflow_is_active():
            return
        if self.controller.running:
            QtWidgets.QMessageBox.information(
                self,
                "Multi-speed thermal flow",
                "Stop the current acquisition before starting a multi-speed run.",
            )
            return
        if self.spindle_device is None:
            QtWidgets.QMessageBox.information(
                self,
                "Multi-speed thermal flow",
                "Connect spindle before starting.",
            )
            return

        try:
            config = self._multi_speed_workflow_config_from_ui()
            validate_multi_speed_workflow_config(
                config,
                min_allowed_rpm=1,
                max_allowed_rpm=self.spindle_config.safety.max_rpm,
                require_temperature_channel=True,
            )
            thermal_row = next(
                (
                    row
                    for row in self.channel_rows
                    if row.channel == config.temperature_channel
                    and row.signal_type == SignalType.TEMPERATURE_NTC
                ),
                None,
            )
            if thermal_row is None:
                raise ValueError(f"Thermal NTC channel is unavailable: {config.temperature_channel}")
            if not thermal_row.save_checkbox.isChecked():
                raise ValueError(
                    f"Select Save for thermal NTC channel {config.temperature_channel}."
                )
            if not any(row.save_checkbox.isChecked() for row in self.channel_rows):
                raise ValueError("Select at least one Save channel before starting.")
        except Exception as exc:
            QtWidgets.QMessageBox.critical(self, "Multi-speed flow config failed", str(exc))
            return

        self.target_speed_edit.clear()
        self.ramp_method_edit.setText("multi_speed_thermal_balance")
        self.run_duration_edit.clear()
        if not self.start_acquisition():
            return

        settle_s = self._standard_workflow_settle_delay_s()
        self.multi_speed_workflow_pending_config = config
        self.multi_speed_workflow_waiting_for_settle = True
        self._set_standard_workflow_inputs_enabled(False)
        self.standard_start_button.setEnabled(False)
        self.multi_speed_start_button.setEnabled(False)
        self.start_button.setEnabled(False)
        self.force_zero_button.setEnabled(False)
        self.trigger_button.setEnabled(False)
        self.standard_tag_button.setEnabled(False)
        self.spindle_set_button.setEnabled(False)
        self.standard_emergency_button.setEnabled(True)
        self.standard_status_label.setText("Settling")
        self.standard_step_label.setText("pre-trigger")
        self.standard_target_label.setText("-- rpm")
        self.standard_remaining_label.setText(format_elapsed(settle_s))
        self.standard_warmup_label.setText("--")
        self.standard_thermal_label.setText("--")
        self.standard_progress.setValue(0)
        self._log(
            f"Multi-speed thermal flow waiting {settle_s:.1f}s for acquisition settle."
        )
        QtCore.QTimer.singleShot(
            int(round(settle_s * 1000.0)),
            self._start_multi_speed_workflow_recording,
        )

    def _start_multi_speed_workflow_recording(self) -> None:
        config = self.multi_speed_workflow_pending_config
        self.multi_speed_workflow_pending_config = None
        self.multi_speed_workflow_waiting_for_settle = False
        if config is None:
            return
        if not self.controller.running:
            self._restore_standard_workflow_controls()
            return
        if self.spindle_device is None:
            self._request_acquisition_stop(
                "Multi-speed flow aborted because spindle is disconnected."
            )
            self._restore_standard_workflow_controls()
            return

        run_dir = self.trigger_recording()
        if run_dir is None:
            self._request_acquisition_stop(
                "Multi-speed flow aborted because recording could not be triggered."
            )
            self._restore_standard_workflow_controls()
            return

        now = time.monotonic()
        self.multi_speed_workflow_run = MultiSpeedWorkflowRun(
            config,
            min_allowed_rpm=1,
            max_allowed_rpm=self.spindle_config.safety.max_rpm,
            started_at_monotonic=now,
        )
        self.multi_speed_workflow_run_dir = run_dir
        self.multi_speed_workflow_started_at_local = datetime.now().isoformat(timespec="seconds")
        self.multi_speed_workflow_finished_at_local = ""
        self._set_standard_workflow_inputs_enabled(False)
        self.standard_start_button.setEnabled(False)
        self.multi_speed_start_button.setEnabled(False)
        self.start_button.setEnabled(False)
        self.trigger_button.setEnabled(False)
        self.spindle_set_button.setEnabled(False)
        self.standard_emergency_button.setEnabled(True)
        self._annotate_manifest_with_multi_speed_workflow("running")
        if self.multi_speed_workflow_run.status == "initial_ramp":
            self._send_multi_speed_initial_ramp_command()
        else:
            self._send_multi_speed_workflow_stage(self.multi_speed_workflow_run.current_stage)
        self._update_multi_speed_workflow_display()
        self._update_tag_capture_button()
        self.standard_workflow_timer.start()
        self._log(f"Multi-speed thermal flow started: {run_dir}")

    def start_standard_workflow(self) -> None:
        if self._standard_workflow_is_active():
            return
        if self.controller.running:
            QtWidgets.QMessageBox.information(
                self,
                "Standard flow",
                "Stop the current acquisition before starting a standard run.",
            )
            return
        if self.spindle_device is None:
            QtWidgets.QMessageBox.information(self, "Standard flow", "Connect spindle before starting.")
            return
        if not any(row.save_checkbox.isChecked() for row in self.channel_rows):
            QtWidgets.QMessageBox.information(
                self,
                "Standard flow",
                "Select at least one Save channel before starting.",
            )
            return

        try:
            config = self._standard_workflow_config_from_ui()
            validate_standard_workflow_config(
                config,
                min_allowed_rpm=1,
                max_allowed_rpm=self.spindle_config.safety.max_rpm,
            )
        except Exception as exc:
            QtWidgets.QMessageBox.critical(self, "Standard flow config failed", str(exc))
            return

        self._apply_standard_workflow_record_defaults(config)
        if not self.start_acquisition():
            return

        settle_s = self._standard_workflow_settle_delay_s()
        self.standard_workflow_pending_config = config
        self.standard_workflow_waiting_for_settle = True
        self._set_standard_workflow_inputs_enabled(False)
        self.standard_start_button.setEnabled(False)
        self.start_button.setEnabled(False)
        self.trigger_button.setEnabled(False)
        self.standard_tag_button.setEnabled(False)
        self.spindle_set_button.setEnabled(False)
        self.standard_emergency_button.setEnabled(True)
        self.standard_status_label.setText("Settling")
        self.standard_step_label.setText("pre-trigger")
        self.standard_target_label.setText("-- rpm")
        self.standard_remaining_label.setText(format_elapsed(settle_s))
        self.standard_progress.setValue(0)
        self._log(f"Standard flow waiting {settle_s:.1f}s for acquisition settle before recording.")
        QtCore.QTimer.singleShot(int(round(settle_s * 1000.0)), self._start_standard_workflow_recording)

    def _start_standard_workflow_recording(self) -> None:
        config = self.standard_workflow_pending_config
        self.standard_workflow_pending_config = None
        self.standard_workflow_waiting_for_settle = False
        if config is None:
            return
        if not self.controller.running:
            self._restore_standard_workflow_controls()
            return
        if self.spindle_device is None:
            self._request_acquisition_stop("Standard flow aborted because spindle is disconnected.")
            self._restore_standard_workflow_controls()
            return

        run_dir = self.trigger_recording()
        if run_dir is None:
            self._request_acquisition_stop("Standard flow aborted because recording could not be triggered.")
            self._restore_standard_workflow_controls()
            return

        now = time.monotonic()
        self.standard_workflow_run = StandardWorkflowRun(
            config,
            min_allowed_rpm=1,
            max_allowed_rpm=self.spindle_config.safety.max_rpm,
            started_at_monotonic=now,
        )
        self.standard_workflow_run_dir = run_dir
        self.standard_workflow_started_at_local = datetime.now().isoformat(timespec="seconds")
        self.standard_workflow_finished_at_local = ""
        self._set_standard_workflow_inputs_enabled(False)
        self.standard_start_button.setEnabled(False)
        self.start_button.setEnabled(False)
        self.trigger_button.setEnabled(False)
        self.spindle_set_button.setEnabled(False)
        self.standard_emergency_button.setEnabled(True)
        self._annotate_manifest_with_standard_workflow("running")
        self._send_standard_workflow_step(self.standard_workflow_run.current_step)
        self._update_standard_workflow_display()
        self._update_tag_capture_button()
        self.standard_workflow_timer.start()
        self._log(f"Standard flow started: {run_dir}")

    def emergency_stop_standard_workflow(self) -> None:
        if (
            self.multi_speed_workflow_pending_config is not None
            or self.multi_speed_workflow_waiting_for_settle
        ):
            self.multi_speed_workflow_pending_config = None
            self.multi_speed_workflow_waiting_for_settle = False
            if self.spindle_device is not None:
                self._run_spindle_command(self.spindle_device.stop, "Emergency stop command sent.")
            self._request_acquisition_stop(
                "Multi-speed thermal flow emergency stop requested during settle."
            )
            self._restore_standard_workflow_controls()
            return
        multi_run = self.multi_speed_workflow_run
        if multi_run is not None and multi_run.status not in {
            "completed",
            "failed",
            "emergency_stopped",
        }:
            multi_run.emergency_stop()
            self._finish_multi_speed_workflow(
                "emergency_stopped",
                "Multi-speed thermal flow emergency stop requested.",
                stop_spindle=True,
                stop_acquisition=True,
                stop_delay_ms=0,
            )
            return
        if self.standard_workflow_pending_config is not None or self.standard_workflow_waiting_for_settle:
            self.standard_workflow_pending_config = None
            self.standard_workflow_waiting_for_settle = False
            if self.spindle_device is not None:
                self._run_spindle_command(self.spindle_device.stop, "Emergency stop command sent.")
            self._request_acquisition_stop("Standard flow emergency stop requested during settle.")
            self._restore_standard_workflow_controls()
            return
        if self.standard_workflow_run is not None and self.standard_workflow_run.status == "running":
            self.standard_workflow_run.emergency_stop()
            self._finish_standard_workflow(
                "emergency_stopped",
                "Standard flow emergency stop requested.",
                stop_spindle=True,
                stop_acquisition=True,
                stop_delay_ms=0,
            )
            return
        if self.spindle_device is not None:
            self._run_spindle_command(self.spindle_device.stop, "Emergency stop command sent.")

    def _standard_workflow_config_from_ui(self) -> StandardWorkflowConfig:
        return StandardWorkflowConfig(
            start_rpm=self.standard_start_rpm.value(),
            step_rpm=self.standard_step_rpm.value(),
            max_rpm=self.standard_max_rpm.value(),
            transition_hold_s=self.standard_transition_hold.value(),
            max_hold_s=self.standard_max_hold.value(),
        )

    def _apply_standard_workflow_record_defaults(self, config: StandardWorkflowConfig) -> None:
        steps = build_standard_workflow_steps(config)
        total_hold_s = sum(step.hold_s for step in steps)
        self.target_speed_edit.setText(str(config.max_rpm))
        self.ramp_method_edit.setText("standard_step")
        self.run_duration_edit.setText(f"{total_hold_s:.1f}")

    def _send_standard_workflow_step(self, step) -> None:
        device = self.spindle_device
        if device is None:
            self._finish_standard_workflow(
                "failed",
                "Standard flow failed because spindle is disconnected.",
                stop_spindle=False,
                stop_acquisition=True,
                stop_delay_ms=0,
            )
            return
        rpm = step.target_rpm
        prepare = step.index == 0
        self.spindle_target_rpm.setValue(rpm)
        self._run_spindle_command(
            lambda: device.set_speed_rpm(rpm, prepare=prepare),
            (
                f"Standard flow step {step.index + 1}/"
                f"{len(self.standard_workflow_run.steps) if self.standard_workflow_run else '?'}: "
                f"{step.phase} target {rpm} rpm, hold {step.hold_s:.1f}s."
            ),
        )

    def _send_multi_speed_initial_ramp_command(self) -> None:
        device = self.spindle_device
        run = self.multi_speed_workflow_run
        if device is None or run is None or run.status != "initial_ramp":
            self._finish_multi_speed_workflow(
                "failed",
                "Multi-speed initial ramp failed because spindle is disconnected.",
                stop_spindle=False,
                stop_acquisition=True,
                stop_delay_ms=0,
            )
            return
        rpm = run.current_initial_ramp_target_rpm
        step_index = run.initial_ramp_index + 1
        step_count = len(run.initial_ramp_speeds)
        hold_s = 0.0 if run.current_initial_ramp_is_final else run.config.initial_ramp.hold_s
        prepare = run.initial_ramp_index == 0 and run.speed_command_attempts == 0
        attempt = run.speed_command_attempts + 1
        self.spindle_target_rpm.setValue(rpm)
        self._run_spindle_command(
            lambda: device.set_speed_rpm(rpm, prepare=prepare),
            (
                f"Multi-speed initial ramp {step_index}/{step_count}: "
                f"target {rpm} rpm"
                + (f", hold {hold_s:.1f}s" if hold_s else "")
                + f", command attempt {attempt}/{1 + run.config.speed_command_max_retries}."
            ),
            on_success=lambda: self._mark_multi_speed_command_sent(
                run,
                "initial_ramp",
                rpm,
            ),
        )

    def _send_multi_speed_final_ramp_command(self) -> None:
        device = self.spindle_device
        run = self.multi_speed_workflow_run
        if device is None or run is None or run.status != "final_ramp":
            self._finish_multi_speed_workflow(
                "failed",
                "Multi-speed final ramp failed because spindle is disconnected.",
                stop_spindle=False,
                stop_acquisition=True,
                stop_delay_ms=0,
            )
            return
        rpm = run.current_final_ramp_target_rpm
        step_index = run.final_ramp_index + 1
        step_count = len(run.final_ramp_speeds)
        hold_s = run.config.initial_ramp.hold_s
        attempt = run.speed_command_attempts + 1
        self.spindle_target_rpm.setValue(rpm)
        self._run_spindle_command(
            lambda: device.set_speed_rpm(rpm, prepare=False),
            (
                f"Multi-speed final ramp {step_index}/{step_count}: "
                f"target {rpm} rpm, hold {hold_s:.1f}s after actual speed is reached, "
                f"command attempt {attempt}/{1 + run.config.speed_command_max_retries}."
            ),
            on_success=lambda: self._mark_multi_speed_command_sent(
                run,
                "final_ramp",
                rpm,
            ),
        )

    def _send_multi_speed_workflow_stage(self, stage: ThermalStageConfig) -> None:
        device = self.spindle_device
        run = self.multi_speed_workflow_run
        if device is None or run is None:
            self._finish_multi_speed_workflow(
                "failed",
                "Multi-speed thermal flow failed because spindle is disconnected.",
                stop_spindle=False,
                stop_acquisition=True,
                stop_delay_ms=0,
            )
            return
        self._close_thermal_balance_message()
        rpm = stage.target_rpm
        prepare = run.stage_index == 0 and run.speed_command_attempts == 0
        attempt = run.speed_command_attempts + 1
        self.spindle_target_rpm.setValue(rpm)
        self._run_spindle_command(
            lambda: device.set_speed_rpm(rpm, prepare=prepare),
            (
                f"Multi-speed stage {run.stage_index + 1}/{len(run.config.stages)}: "
                f"target {rpm} rpm, minimum warm-up {stage.min_warmup_s / 60.0:.1f} min, "
                f"command attempt {attempt}/{1 + run.config.speed_command_max_retries}."
            ),
            on_success=lambda: self._mark_multi_speed_command_sent(
                run,
                "stage",
                rpm,
            ),
        )

    def _mark_multi_speed_command_sent(
        self,
        run: MultiSpeedWorkflowRun,
        command_kind: str,
        target_rpm: int,
    ) -> None:
        if self.multi_speed_workflow_run is not run:
            return
        if command_kind == "initial_ramp":
            if (
                run.status != "initial_ramp"
                or run.current_initial_ramp_target_rpm != target_rpm
            ):
                return
            run.mark_initial_ramp_command_sent(time.monotonic())
        elif command_kind == "final_ramp":
            if (
                run.status != "final_ramp"
                or run.current_final_ramp_target_rpm != target_rpm
            ):
                return
            run.mark_final_ramp_command_sent(time.monotonic())
        else:
            if run.status != "waiting_for_speed" or run.current_stage.target_rpm != target_rpm:
                return
            run.mark_stage_command_sent(time.monotonic())
        self._annotate_manifest_with_multi_speed_workflow("running")
        self._update_multi_speed_workflow_display()

    def _standard_workflow_settle_delay_s(self) -> float:
        has_vibration = any(
            (row.plot_checkbox.isChecked() or row.save_checkbox.isChecked())
            and row.signal_type == SignalType.ACCELERATION
            for row in self.channel_rows
        )
        if not has_vibration:
            return 0.0
        return max(0.0, self.accel_settle.value())

    def _poll_standard_workflow(self) -> None:
        multi_run = self.multi_speed_workflow_run
        if multi_run is not None and multi_run.status not in {
            "completed",
            "failed",
            "emergency_stopped",
        }:
            event = multi_run.update(time.monotonic())
            if event is not None and event.kind in {
                "set_initial_ramp_speed",
                "retry_initial_ramp_speed",
            }:
                self._send_multi_speed_initial_ramp_command()
            elif event is not None and event.kind in {
                "set_final_ramp_speed",
                "retry_final_ramp_speed",
            }:
                self._send_multi_speed_final_ramp_command()
            elif event is not None and event.kind == "retry_stage_speed":
                self._send_multi_speed_workflow_stage(multi_run.current_stage)
            elif event is not None and event.kind == "speed_reach_failed":
                self._finish_multi_speed_workflow(
                    "failed",
                    multi_run.speed_failure_reason
                    or f"Multi-speed target {event.target_rpm} rpm was not reached.",
                    stop_spindle=True,
                    stop_acquisition=True,
                    stop_delay_ms=0,
                )
                return
            elif event is not None and event.kind == "complete":
                self._finish_multi_speed_workflow(
                    "completed",
                    "Multi-speed thermal flow completed after controlled ramp-down.",
                    stop_spindle=True,
                    stop_acquisition=True,
                    stop_delay_ms=max(100, self.spindle_config.ui.poll_interval_ms),
                )
                return
            elif event is not None and event.kind == "thermal_balanced":
                self._annotate_manifest_with_multi_speed_workflow("running")
                self._show_thermal_balance_message()
            elif event is not None and event.kind == "thermal_unstable":
                self._close_thermal_balance_message()
                self._annotate_manifest_with_multi_speed_workflow("running")
                self._log("Thermal balance was lost; continuing warm-up and evaluation.")
            elif event is not None and event.kind == "capture_ready_restored":
                self._log("Stage capture eligibility restored after valid data resumed.")
            self._update_tag_capture_button()
            self._update_multi_speed_workflow_display()
            return

        run = self.standard_workflow_run
        if run is None or run.status != "running":
            self.standard_workflow_timer.stop()
            return
        event = run.update(time.monotonic())
        if event is not None and event.kind == "set_speed" and event.step is not None:
            self._send_standard_workflow_step(event.step)
        elif event is not None and event.kind == "complete":
            self._finish_standard_workflow(
                "completed",
                "Standard flow completed.",
                stop_spindle=True,
                stop_acquisition=True,
                stop_delay_ms=max(100, self.spindle_config.ui.poll_interval_ms),
            )
            return
        self._update_standard_workflow_display()

    def _finish_standard_workflow(
        self,
        status: str,
        message: str,
        *,
        stop_spindle: bool,
        stop_acquisition: bool,
        stop_delay_ms: int,
    ) -> None:
        run = self.standard_workflow_run
        if run is not None and status == "failed":
            run.fail()
        self._interrupt_tag_capture()
        self.standard_workflow_timer.stop()
        self.standard_workflow_finished_at_local = datetime.now().isoformat(timespec="seconds")
        self._annotate_manifest_with_standard_workflow(status)
        self._update_standard_workflow_display(status_override=status)
        self._log(message)
        if stop_spindle and self.spindle_device is not None:
            self._run_spindle_command(self.spindle_device.stop, "Standard flow spindle stop command sent.")
        if stop_acquisition:
            if stop_delay_ms > 0:
                QtCore.QTimer.singleShot(
                    stop_delay_ms,
                    lambda: self._request_acquisition_stop("Standard flow acquisition stop requested."),
                )
            else:
                self._request_acquisition_stop("Standard flow acquisition stop requested.")

    def _update_standard_workflow_display(self, status_override: str | None = None) -> None:
        run = self.standard_workflow_run
        if run is None:
            status = status_override or "idle"
            self.standard_status_label.setText(status)
            self.standard_step_label.setText("--")
            self.standard_target_label.setText("-- rpm")
            self.standard_remaining_label.setText("--")
            self.standard_warmup_label.setText("--")
            self.standard_thermal_label.setText("--")
            self.standard_progress.setValue(0)
            return
        snapshot = run.snapshot(time.monotonic())
        status = status_override or snapshot.status
        self.standard_status_label.setText(status)
        self.standard_step_label.setText(f"{snapshot.step_index}/{snapshot.step_count}")
        self.standard_target_label.setText(f"{snapshot.target_rpm} rpm")
        self.standard_remaining_label.setText(format_elapsed(snapshot.remaining_s))
        self.standard_warmup_label.setText(format_elapsed(snapshot.elapsed_s))
        self.standard_thermal_label.setText("Fixed-duration flow")
        self.standard_progress.setValue(int(round(snapshot.progress_fraction * 1000)))

    def _set_standard_workflow_inputs_enabled(self, enabled: bool) -> None:
        for widget in (
            self.standard_start_rpm,
            self.standard_step_rpm,
            self.standard_max_rpm,
            self.standard_transition_hold,
            self.standard_max_hold,
        ):
            widget.setEnabled(enabled)
        self.standard_workflow_tabs.setEnabled(enabled)

    def _restore_standard_workflow_controls(self) -> None:
        self._set_standard_workflow_inputs_enabled(True)
        self.standard_start_button.setEnabled(True)
        self.multi_speed_start_button.setEnabled(True)
        self.standard_tag_button.setEnabled(False)
        self.standard_emergency_button.setEnabled(self.spindle_device is not None)
        if self.spindle_device is not None:
            self.spindle_set_button.setEnabled(True)
            self.spindle_stop_button.setEnabled(True)
        if not self.controller.running:
            self.start_button.setEnabled(True)

    def _standard_workflow_is_active(self) -> bool:
        legacy_active = (
            self.standard_workflow_pending_config is not None
            or self.standard_workflow_waiting_for_settle
            or (
                self.standard_workflow_run is not None
                and self.standard_workflow_run.status == "running"
            )
        )
        multi_active = (
            self.multi_speed_workflow_pending_config is not None
            or self.multi_speed_workflow_waiting_for_settle
            or (
                self.multi_speed_workflow_run is not None
                and self.multi_speed_workflow_run.status
                not in {"completed", "failed", "emergency_stopped"}
            )
        )
        return legacy_active or multi_active

    def _annotate_manifest_with_standard_workflow(self, status: str) -> None:
        run_dir = self.standard_workflow_run_dir
        run = self.standard_workflow_run
        if run_dir is None or run is None:
            return
        manifest_path = run_dir / "manifest.json"
        if not manifest_path.exists():
            return
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            snapshot = run.snapshot(time.monotonic())
            payload["standard_acquisition_flow"] = {
                "status": status,
                "started_at_local": self.standard_workflow_started_at_local,
                "finished_at_local": self.standard_workflow_finished_at_local or None,
                "configuration": run.config.to_json(),
                "steps": run.steps_json(),
                "current_step_index": snapshot.step_index,
                "step_count": snapshot.step_count,
                "progress_fraction": snapshot.progress_fraction,
            }
            tmp_path = manifest_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp_path.replace(manifest_path)
        except Exception as exc:
            self._log(f"Standard flow manifest annotation failed: {type(exc).__name__}: {exc}")

    def _finish_multi_speed_workflow(
        self,
        status: str,
        message: str,
        *,
        stop_spindle: bool,
        stop_acquisition: bool,
        stop_delay_ms: int,
    ) -> None:
        run = self.multi_speed_workflow_run
        if run is not None and status == "failed":
            run.fail()
        self._close_thermal_balance_message()
        self._interrupt_tag_capture()
        self.standard_workflow_timer.stop()
        self.multi_speed_workflow_finished_at_local = datetime.now().isoformat(
            timespec="seconds"
        )
        self._annotate_manifest_with_multi_speed_workflow(status)
        self._update_multi_speed_workflow_display(status_override=status)
        self._log(message)
        if stop_spindle and self.spindle_device is not None:
            self._run_spindle_command(
                self.spindle_device.stop,
                "Multi-speed thermal flow spindle stop command sent.",
            )
        if stop_acquisition:
            if stop_delay_ms > 0:
                QtCore.QTimer.singleShot(
                    stop_delay_ms,
                    lambda: self._request_acquisition_stop(
                        "Multi-speed thermal flow acquisition stop requested."
                    ),
                )
            else:
                self._request_acquisition_stop(
                    "Multi-speed thermal flow acquisition stop requested."
                )

    def _update_multi_speed_workflow_display(
        self,
        status_override: str | None = None,
    ) -> None:
        run = self.multi_speed_workflow_run
        if run is None:
            return
        snapshot = run.snapshot(time.monotonic())
        status = status_override or snapshot.status
        labels = {
            "initial_ramp": "Initial slow ramp",
            "final_ramp": "Final controlled ramp-down",
            "waiting_for_speed": "Waiting for target speed",
            "warming": "Minimum warm-up",
            "evaluating_balance": "Evaluating thermal balance",
            "ready_to_capture": "Balance qualified — capture available",
            "qualified_waiting_for_speed": "Qualified — waiting for valid data",
            "capturing": "Capturing current stage",
            "saving": "Saving current stage",
            "completed": "Completed",
            "failed": "Failed",
            "emergency_stopped": "Emergency stopped",
        }
        self.standard_status_label.setText(labels.get(status, status))
        actual = "--" if snapshot.actual_rpm is None else f"{snapshot.actual_rpm:.1f}"
        if status == "initial_ramp":
            self.standard_step_label.setText(
                f"ramp {snapshot.ramp_step_index}/{snapshot.ramp_step_count}"
            )
            self.standard_target_label.setText(
                f"command {snapshot.ramp_target_rpm} rpm; "
                f"stage 1 target {snapshot.target_rpm} rpm; actual {actual} rpm"
            )
            if snapshot.ramp_speed_reached:
                ramp_remaining = format_elapsed(snapshot.ramp_remaining_s)
            elif snapshot.speed_command_attempt == 0:
                ramp_remaining = "sending speed command"
            else:
                ramp_remaining = (
                    f"waiting for {snapshot.ramp_target_rpm} ± "
                    f"{run.config.speed_tolerance_rpm:g} rpm; retry "
                    f"{snapshot.speed_command_attempt - 1}/"
                    f"{run.config.speed_command_max_retries} in "
                    f"{format_elapsed(snapshot.speed_reach_remaining_s)}"
                )
            self.standard_remaining_label.setText(ramp_remaining)
            self.standard_warmup_label.setText("starts after final target is stable")
            self.standard_thermal_label.setText("full-run raw data recording")
            ramp_progress = (
                snapshot.ramp_step_index / snapshot.ramp_step_count
                if snapshot.ramp_step_count
                else 0.0
            )
            self.standard_progress.setValue(int(round(ramp_progress * 1000)))
            return
        if status == "final_ramp":
            self.standard_step_label.setText(
                f"down {snapshot.ramp_step_index}/{snapshot.ramp_step_count}"
            )
            self.standard_target_label.setText(
                f"command {snapshot.ramp_target_rpm} rpm; actual {actual} rpm; "
                "stop after 500 rpm hold"
            )
            if snapshot.ramp_speed_reached:
                ramp_remaining = format_elapsed(snapshot.ramp_remaining_s)
            elif snapshot.speed_command_attempt == 0:
                ramp_remaining = "sending ramp-down command"
            else:
                ramp_remaining = (
                    f"waiting for {snapshot.ramp_target_rpm} ± "
                    f"{run.config.speed_tolerance_rpm:g} rpm; retry "
                    f"{snapshot.speed_command_attempt - 1}/"
                    f"{run.config.speed_command_max_retries} in "
                    f"{format_elapsed(snapshot.speed_reach_remaining_s)}"
                )
            self.standard_remaining_label.setText(ramp_remaining)
            self.standard_warmup_label.setText("stage capture complete")
            self.standard_thermal_label.setText(
                "controlled ramp-down; full-run raw recording continues"
            )
            ramp_progress = (
                snapshot.ramp_step_index / snapshot.ramp_step_count
                if snapshot.ramp_step_count
                else 0.0
            )
            self.standard_progress.setValue(int(round(ramp_progress * 1000)))
            return

        self.standard_step_label.setText(f"{snapshot.stage_index}/{snapshot.stage_count}")
        self.standard_target_label.setText(
            f"stage target {snapshot.target_rpm} rpm; actual {actual} rpm"
        )
        if status == "waiting_for_speed":
            if snapshot.speed_command_attempt == 0:
                remaining = "sending stage speed command"
            elif not snapshot.speed_target_reached:
                remaining = (
                    f"waiting for {snapshot.target_rpm} ± "
                    f"{run.config.speed_tolerance_rpm:g} rpm; retry "
                    f"{snapshot.speed_command_attempt - 1}/"
                    f"{run.config.speed_command_max_retries} in "
                    f"{format_elapsed(snapshot.speed_reach_remaining_s)}"
                )
            else:
                remaining = "target reached; waiting for stable actual speed"
        elif status == "qualified_waiting_for_speed":
            remaining = "capture resumes after valid speed and NTC data"
        elif snapshot.warmup_remaining_s > 0:
            remaining = format_elapsed(snapshot.warmup_remaining_s)
        elif status in {
            "warming",
            "evaluating_balance",
            "ready_to_capture",
        }:
            remaining = (
                f"minimum met; checking {run.config.thermal_window_s:g} s trend"
            )
        else:
            remaining = "--"
        self.standard_remaining_label.setText(remaining)
        self.standard_warmup_label.setText(
            f"{format_elapsed(snapshot.warmup_elapsed_s)} / "
            f"{format_elapsed(snapshot.min_warmup_s)} minimum"
        )
        temperature = (
            "-- degC"
            if snapshot.temperature_deg_c is None
            else f"{snapshot.temperature_deg_c:.3f} degC"
        )
        slope = (
            "-- degC/min"
            if snapshot.slope_deg_c_per_min is None
            else f"{snapshot.slope_deg_c_per_min:+.4f} degC/min"
        )
        self.standard_thermal_label.setText(f"{temperature}; {slope}")
        self.standard_progress.setValue(int(round(snapshot.progress_fraction * 1000)))

    def _show_thermal_balance_message(self) -> None:
        run = self.multi_speed_workflow_run
        if run is None:
            return
        snapshot = run.snapshot(time.monotonic())
        temperature = (
            "--"
            if snapshot.temperature_deg_c is None
            else f"{snapshot.temperature_deg_c:.3f} degC"
        )
        slope = (
            "--"
            if snapshot.slope_deg_c_per_min is None
            else f"{snapshot.slope_deg_c_per_min:+.4f} degC/min"
        )
        self._close_thermal_balance_message()
        QtWidgets.QApplication.beep()
        message = QtWidgets.QMessageBox(self)
        message.setWindowTitle("Thermal balance reached")
        message.setIcon(QtWidgets.QMessageBox.Information)
        message.setText(
            f"Stage {snapshot.stage_index}/{snapshot.stage_count} is ready for capture."
        )
        message.setInformativeText(
            f"Target speed: {snapshot.target_rpm} rpm\n"
            f"Warm-up time: {format_elapsed(snapshot.warmup_elapsed_s)}\n"
            f"Current temperature: {temperature}\n"
            f"Temperature rate: {slope}\n"
            f"Balance limit: |rate| <= "
            f"{run.config.max_abs_slope_deg_c_per_min:.4f} degC/min\n\n"
            "Click Capture Current Stage (1 Min) when ready. "
            "If capture is not started, warm-up and full-run recording continue, "
            "and this stage remains qualified for later capture."
        )
        message.setStandardButtons(QtWidgets.QMessageBox.Ok)
        message.setModal(False)
        message.finished.connect(self._clear_thermal_balance_message)
        self.thermal_balance_message = message
        message.open()
        self._log(
            f"Stage {snapshot.stage_index} thermal balance reached after "
            f"{snapshot.warmup_elapsed_s:.1f}s; temperature rate {slope}."
        )

    def _close_thermal_balance_message(self) -> None:
        message = self.thermal_balance_message
        self.thermal_balance_message = None
        if message is not None:
            message.close()

    def _clear_thermal_balance_message(self, _result: int) -> None:
        if self.thermal_balance_message is self.sender():
            self.thermal_balance_message = None

    def _annotate_manifest_with_multi_speed_workflow(self, status: str) -> None:
        run_dir = self.multi_speed_workflow_run_dir
        run = self.multi_speed_workflow_run
        if run_dir is None or run is None:
            return
        manifest_path = run_dir / "manifest.json"
        if not manifest_path.exists():
            return
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            snapshot = run.snapshot(time.monotonic())
            payload["multi_speed_thermal_flow"] = {
                "status": status,
                "started_at_local": self.multi_speed_workflow_started_at_local,
                "finished_at_local": self.multi_speed_workflow_finished_at_local or None,
                "configuration": run.config.to_json(),
                "initial_ramp_steps": run.initial_ramp_json(),
                "final_ramp_steps": run.final_ramp_json(),
                "stages": run.stages_json(),
                "current_stage_index": snapshot.stage_index,
                "stage_count": snapshot.stage_count,
                "progress_fraction": snapshot.progress_fraction,
                "thermal_balance_qualified": snapshot.thermal_balance_qualified,
            }
            tmp_path = manifest_path.with_suffix(".json.tmp")
            tmp_path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            tmp_path.replace(manifest_path)
        except Exception as exc:
            self._log(
                f"Multi-speed manifest annotation failed: {type(exc).__name__}: {exc}"
            )

    def toggle_spindle_connection(self) -> None:
        if self.spindle_device is None:
            self.connect_spindle()
        else:
            if self._standard_workflow_is_active():
                QtWidgets.QMessageBox.information(
                    self,
                    "Standard flow",
                    "Use Emergency Stop before disconnecting spindle during a standard run.",
                )
                return
            self.disconnect_spindle()

    def zero_force_reading(self) -> None:
        if self.controller.running:
            QtWidgets.QMessageBox.information(
                self,
                "X505A zero",
                "Stop acquisition before zeroing the X505A reading.",
            )
            return
        if self.force_command_active:
            return
        try:
            config = self._save_x505a_config_from_ui()
        except Exception as exc:
            QtWidgets.QMessageBox.critical(
                self,
                "X505A configuration",
                str(exc),
            )
            return
        if not config.port:
            QtWidgets.QMessageBox.information(
                self,
                "X505A zero",
                "Select the X505A COM port first.",
            )
            return
        choice = QtWidgets.QMessageBox.question(
            self,
            "Confirm X505A zero",
            (
                f"Send zero command 10 to {config.device_alias} on {config.port}?\n\n"
                "Confirm that the sensor is at the intended zero-load state. "
                "This does not run weight or digital calibration."
            ),
        )
        if choice != QtWidgets.QMessageBox.Yes:
            return

        self.force_command_active = True
        self.force_command_restore_start_enabled = self.start_button.isEnabled()
        self.force_zero_button.setEnabled(False)
        self.start_button.setEnabled(False)
        self.force_status_label.setText("Zeroing...")

        def worker() -> None:
            try:
                with X505AClient(config) as client:
                    reading = client.zero()
                self.force_events.put(("zero_success", reading))
            except Exception as exc:
                self.force_events.put(
                    ("zero_error", f"{type(exc).__name__}: {exc}")
                )

        self.force_command_thread = threading.Thread(
            target=worker,
            name="x505a-zero",
            daemon=True,
        )
        self.force_command_thread.start()

    def _poll_force_events(self) -> None:
        while True:
            try:
                kind, payload = self.force_events.get_nowait()
            except queue.Empty:
                return
            if kind == "zero_success" and isinstance(payload, ForceReading):
                self.latest_force_reading = payload
                self._update_force_badge()
                unit_suffix = f" {payload.unit}" if payload.unit else ""
                decimals = max(0, min(5, payload.decimal_places))
                message = (
                    f"X505A zero command completed; readback "
                    f"{payload.value:.{decimals}f}{unit_suffix} "
                    f"(raw {payload.raw_value})."
                )
                self.force_status_label.setText("Zero completed")
                self._log(message)
                QtWidgets.QMessageBox.information(self, "X505A zero", message)
                self._finish_force_command()
            elif kind == "zero_error":
                message = str(payload)
                self.force_status_label.setText("Zero failed")
                self._log(f"X505A zero failed: {message}")
                QtWidgets.QMessageBox.critical(
                    self,
                    "X505A zero failed",
                    message,
                )
                self._finish_force_command()

    def _finish_force_command(self) -> None:
        self.force_command_active = False
        self.force_command_thread = None
        self.force_zero_button.setEnabled(not self.controller.running)
        if not self.controller.running:
            self.start_button.setEnabled(
                self.force_command_restore_start_enabled
            )

    def connect_spindle(self) -> None:
        try:
            config = self._spindle_config_from_ui()
            save_spindle_config(self.spindle_config_path, config)
            device = SpindleDevice(config)
            device.connect()
        except Exception as exc:
            QtWidgets.QMessageBox.critical(self, "Spindle connect failed", str(exc))
            return

        self.spindle_config = config
        self.spindle_device = device
        self.spindle_stop_event.clear()
        self.spindle_thread = threading.Thread(
            target=self._spindle_poll_loop,
            name="spindle-poll",
            daemon=True,
        )
        self.spindle_thread.start()
        self.spindle_connect_button.setText("Disconnect")
        self.spindle_set_button.setEnabled(True)
        self.spindle_stop_button.setEnabled(True)
        self.standard_emergency_button.setEnabled(True)
        self.spindle_connection_label.setText(f"Connected {config.serial.port}")
        self._log(f"Spindle connected on {config.serial.port}.")

    def disconnect_spindle(self) -> None:
        self._stop_spindle_recording()
        self.spindle_stop_event.set()
        if self.spindle_thread and self.spindle_thread.is_alive():
            self.spindle_thread.join(timeout=1.0)
        if self.spindle_device is not None:
            try:
                self.spindle_device.close()
            except Exception as exc:
                self._log(f"Spindle close failed: {type(exc).__name__}: {exc}")
        self.spindle_device = None
        self.spindle_thread = None
        self.spindle_keepalive_enabled = False
        self.spindle_connect_button.setText("Connect")
        self.spindle_set_button.setEnabled(False)
        self.spindle_stop_button.setEnabled(False)
        self.standard_emergency_button.setEnabled(False)
        self.spindle_connection_label.setText("Disconnected")
        self.spindle_quality_label.setText("Disconnected")

    def set_spindle_speed(self) -> None:
        device = self.spindle_device
        if device is None:
            QtWidgets.QMessageBox.information(self, "Spindle", "Connect spindle before setting speed.")
            return
        rpm = self.spindle_target_rpm.value()
        self._run_spindle_command(
            lambda: device.set_speed_rpm(rpm, prepare=True),
            f"Spindle target set to {rpm} rpm; keepalive enabled.",
        )

    def stop_spindle(self) -> None:
        device = self.spindle_device
        if device is None:
            return
        self._run_spindle_command(device.stop, "Spindle stop command sent.")

    def _run_spindle_command(
        self,
        command: Callable[[], None],
        success_message: str,
        *,
        on_success: Callable[[], None] | None = None,
    ) -> None:
        def worker() -> None:
            try:
                command()
                self.spindle_events.put(("command_success", success_message, on_success))
            except Exception as exc:
                self.spindle_events.put(("error", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=worker, name="spindle-command", daemon=True).start()

    def _spindle_config_from_ui(self) -> SpindleConfig:
        base = self.spindle_config
        return SpindleConfig(
            serial=base.serial.__class__(
                port=self.spindle_port_combo.currentText().strip(),
                baudrate=self.spindle_baud.value(),
                device_id=base.serial.device_id,
                timeout=base.serial.timeout,
                write_timeout=base.serial.write_timeout,
                inter_frame_interval_s=base.serial.inter_frame_interval_s,
            ),
            control=base.control,
            speed=base.speed,
            current=base.current,
            safety=base.safety,
            ui=base.ui.__class__(
                poll_interval_ms=base.ui.poll_interval_ms,
                keepalive_interval_ms=base.ui.keepalive_interval_ms,
                plot_window_seconds=max(1, int(round(self.spindle_plot_window.value()))),
            ),
        )

    def _spindle_poll_loop(self) -> None:
        device = self.spindle_device
        if device is None:
            return
        interval = max(0.05, self.spindle_config.ui.poll_interval_ms / 1000.0)
        keepalive_interval = max(0.05, self.spindle_config.ui.keepalive_interval_ms / 1000.0)
        last_keepalive = 0.0
        while not self.spindle_stop_event.is_set():
            now = time.monotonic()
            keepalive_enabled = device.target_rpm > 0
            if now - last_keepalive >= keepalive_interval:
                try:
                    keepalive_enabled = device.keepalive()
                except Exception as exc:
                    self.spindle_events.put(("status", f"Spindle keepalive failed: {type(exc).__name__}: {exc}"))
                last_keepalive = now

            timestamp = time.monotonic()
            reading = device.read()
            self.spindle_events.put(
                ("reading", timestamp, reading, device.target_rpm, keepalive_enabled)
            )
            self.spindle_stop_event.wait(interval)

    def _poll_spindle_events(self) -> None:
        while True:
            try:
                event = self.spindle_events.get_nowait()
            except queue.Empty:
                return
            kind = event[0]
            if kind == "reading":
                _kind, timestamp, reading, target_rpm, keepalive_enabled = event
                self._handle_spindle_reading(timestamp, reading, target_rpm, keepalive_enabled)
            elif kind == "command_success":
                self.spindle_quality_label.setText(event[1])
                self._log(event[1])
                callback = event[2]
                if callback is not None:
                    try:
                        callback()
                    except Exception as exc:
                        self.spindle_events.put(
                            ("error", f"{type(exc).__name__}: {exc}")
                        )
            elif kind == "status":
                self.spindle_quality_label.setText(event[1])
                self._log(event[1])
            elif kind == "error":
                self.spindle_quality_label.setText(event[1])
                if (
                    self.multi_speed_workflow_run is not None
                    and self.multi_speed_workflow_run.status
                    not in {"completed", "failed", "emergency_stopped"}
                ):
                    self._finish_multi_speed_workflow(
                        "failed",
                        f"Multi-speed thermal flow failed: {event[1]}",
                        stop_spindle=True,
                        stop_acquisition=True,
                        stop_delay_ms=0,
                    )
                if self.standard_workflow_run is not None and self.standard_workflow_run.status == "running":
                    self._finish_standard_workflow(
                        "failed",
                        f"Standard flow failed: {event[1]}",
                        stop_spindle=True,
                        stop_acquisition=True,
                        stop_delay_ms=0,
                    )
                QtWidgets.QMessageBox.critical(self, "Spindle command failed", event[1])

    def _handle_spindle_reading(
        self,
        timestamp: float,
        reading: SpindleReading,
        target_rpm: int,
        keepalive_enabled: bool,
    ) -> None:
        self.latest_spindle_reading = reading
        self.spindle_keepalive_enabled = keepalive_enabled
        self.spindle_actual_label.setText(f"{reading.speed_rpm:.2f} rpm")
        self.spindle_current_label.setText(f"{reading.current_a:.2f} A")
        self.spindle_target_label.setText(f"Target {target_rpm} rpm")
        quality = [
            "speed OK" if reading.speed_ok else "speed fallback",
            "current OK" if reading.current_ok else "current fallback",
            "keepalive on" if keepalive_enabled else "keepalive off",
        ]
        self.spindle_quality_label.setText(" / ".join(quality))
        self.spindle_plot_panel.append(timestamp, reading, self.spindle_plot_window.value())
        multi_run = self.multi_speed_workflow_run
        if multi_run is not None and multi_run.status not in {
            "completed",
            "failed",
            "emergency_stopped",
        }:
            workflow_event = multi_run.update_speed(
                timestamp,
                reading.speed_rpm,
                valid=reading.speed_ok,
            )
            if workflow_event is not None and workflow_event.kind == "initial_ramp_complete":
                self._annotate_manifest_with_multi_speed_workflow("running")
                self._log(
                    f"Initial ramp reached {multi_run.current_stage.target_rpm} rpm; "
                    "waiting for stable actual speed before warm-up timing."
                )
            elif workflow_event is not None and workflow_event.kind == "warmup_started":
                self._annotate_manifest_with_multi_speed_workflow("running")
                self._log(
                    f"Stage {multi_run.stage_index + 1} actual speed is stable; "
                    "minimum warm-up timing started."
                )
            elif workflow_event is not None and workflow_event.kind == "thermal_unstable":
                self._close_thermal_balance_message()
                self._annotate_manifest_with_multi_speed_workflow("running")
                self._update_tag_capture_button()
                self._log("Actual speed left tolerance; thermal-ready state was cleared.")
        if self.spindle_recorder is not None:
            row = self.spindle_recorder.write(timestamp, reading, target_rpm, keepalive_enabled)
            self.controller.append_tag_spindle_feedback(row)

    def _start_spindle_recording(self, run_dir: Path) -> None:
        self._stop_spindle_recording()
        if self.spindle_device is None:
            return
        self.spindle_recorder = SpindleTelemetryRecorder(run_dir, self.spindle_config)
        self._annotate_manifest_with_spindle(run_dir)
        self._log("Spindle telemetry recording enabled.")

    def _stop_spindle_recording(self) -> None:
        if self.spindle_recorder is None:
            return
        try:
            self.spindle_recorder.close()
            self._log("Spindle telemetry recording closed.")
        finally:
            self.spindle_recorder = None

    def _annotate_manifest_with_spindle(self, run_dir: Path) -> None:
        manifest_path = run_dir / "manifest.json"
        if not manifest_path.exists():
            return
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            payload["spindle_control"] = {
                "configuration": self.spindle_config.to_json(),
                "telemetry_csv": "spindle_telemetry.csv",
                "telemetry_json": "spindle_telemetry.json",
            }
            tmp_path = manifest_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp_path.replace(manifest_path)
        except Exception as exc:
            self._log(f"Spindle manifest annotation failed: {type(exc).__name__}: {exc}")

    def _validate_plot_display_settings(self) -> None:
        for signal_type in PLOT_SIGNAL_TYPES:
            self._plot_y_range_for(signal_type)

    def _refresh_plot_display_settings(self) -> None:
        try:
            ranges = {signal_type: self._plot_y_range_for(signal_type) for signal_type in PLOT_SIGNAL_TYPES}
        except ValueError as exc:
            self.status_label.setText(str(exc))
            return
        for signal_type, y_range in ranges.items():
            self.plot_y_ranges[signal_type] = y_range
            self.plot_panels[signal_type].set_y_range(y_range[0], y_range[1])
        self.plot_dirty.update(PLOT_SIGNAL_TYPES)

    def _plot_window_for(self, signal_type: SignalType) -> float:
        if signal_type == SignalType.ACCELERATION:
            return max(0.1, self.accel_plot_window.value())
        if signal_type in TEMPERATURE_SIGNAL_TYPES:
            return max(0.1, self.temp_plot_window.value())
        if signal_type == SignalType.FORCE:
            return max(0.1, self.force_plot_window.value())
        return 10.0

    def _plot_y_range_for(self, signal_type: SignalType) -> tuple[float, float]:
        if signal_type == SignalType.ACCELERATION:
            minimum = self.accel_plot_min.value()
            maximum = self.accel_plot_max.value()
            label = "Vibration"
        elif signal_type in TEMPERATURE_SIGNAL_TYPES:
            minimum = self.temp_plot_min.value()
            maximum = self.temp_plot_max.value()
            label = "Temperature"
        elif signal_type == SignalType.FORCE:
            minimum = self.force_plot_min.value()
            maximum = self.force_plot_max.value()
            label = "Force"
        else:
            minimum, maximum = DEFAULT_Y_RANGES[signal_type]
            label = signal_type.label
        if minimum >= maximum:
            raise ValueError(f"{label} plot Y min must be smaller than Y max.")
        return (minimum, maximum)

    def stop_acquisition(self) -> None:
        if (
            self.multi_speed_workflow_pending_config is not None
            or self.multi_speed_workflow_waiting_for_settle
        ):
            self.multi_speed_workflow_pending_config = None
            self.multi_speed_workflow_waiting_for_settle = False
            if self.spindle_device is not None:
                self._run_spindle_command(
                    self.spindle_device.stop,
                    "Multi-speed thermal flow spindle stop command sent.",
                )
            self._restore_standard_workflow_controls()
            self._request_acquisition_stop(
                "Multi-speed thermal flow stopped manually during settle."
            )
            return
        multi_run = self.multi_speed_workflow_run
        if multi_run is not None and multi_run.status not in {
            "completed",
            "failed",
            "emergency_stopped",
        }:
            self._finish_multi_speed_workflow(
                "failed",
                "Multi-speed thermal flow stopped manually.",
                stop_spindle=True,
                stop_acquisition=True,
                stop_delay_ms=0,
            )
            return
        if self.standard_workflow_pending_config is not None or self.standard_workflow_waiting_for_settle:
            self.standard_workflow_pending_config = None
            self.standard_workflow_waiting_for_settle = False
            if self.spindle_device is not None:
                self._run_spindle_command(self.spindle_device.stop, "Standard flow spindle stop command sent.")
            self._restore_standard_workflow_controls()
            self._request_acquisition_stop("Standard flow stopped manually during settle.")
            return
        if self.standard_workflow_run is not None and self.standard_workflow_run.status == "running":
            self._finish_standard_workflow(
                "failed",
                "Standard flow stopped manually.",
                stop_spindle=True,
                stop_acquisition=True,
                stop_delay_ms=0,
            )
            return
        self._request_acquisition_stop("Stop requested.")

    def _request_acquisition_stop(self, message: str) -> None:
        self.controller.stop()
        self._set_status_text("Stopping")
        self.stop_button.setEnabled(False)
        self.trigger_button.setEnabled(False)
        self._log(message)

    def _build_run_configuration(self) -> RunConfiguration:
        selections = [row.selection() for row in self.channel_rows if row.plot_checkbox.isChecked() or row.save_checkbox.isChecked()]
        if not selections:
            raise ValueError("Select at least one channel for Plot or Save.")

        groups = []
        for signal_type in SignalType:
            channels = [selection for selection in selections if selection.signal_type == signal_type]
            if not channels:
                continue
            settings = self._settings_for_signal_type(signal_type)
            groups.append(AcquisitionGroup(signal_type=signal_type, channels=channels, settings=settings))

        return RunConfiguration(
            output_dir=Path(self.output_dir_edit.text()).expanduser(),
            groups=groups,
            operator_note=self.note_edit.text().strip(),
            experiment_record=self._experiment_record(),
            override_network_reservation=self.override_checkbox.isChecked(),
        )

    def _settings_for_signal_type(
        self,
        signal_type: SignalType,
    ) -> (
        AccelerationSettings
        | TemperatureRtdSettings
        | TemperatureNtcSettings
        | ForceSettings
    ):
        if signal_type == SignalType.ACCELERATION:
            return self._acceleration_settings()
        if signal_type == SignalType.TEMPERATURE_RTD:
            return self._temperature_settings()
        if signal_type == SignalType.TEMPERATURE_NTC:
            return self._temperature_ntc_settings()
        if signal_type == SignalType.FORCE:
            return self._force_settings()
        raise ValueError(f"Unsupported signal type: {signal_type}")

    def _acceleration_settings(self) -> AccelerationSettings:
        min_g = self.accel_min.value()
        max_g = self.accel_max.value()
        if min_g >= max_g:
            raise ValueError("Vibration Min g must be smaller than Max g.")
        return AccelerationSettings(
            sample_rate_hz=self.accel_rate.value(),
            segment_samples=self.accel_samples.value(),
            segment_seconds=self.accel_samples.value() / self.accel_rate.value(),
            min_value=min_g,
            max_value=max_g,
            sensitivity_mv_per_g=self.accel_sensitivity.value(),
            excitation_current_a=self.accel_excitation.value(),
            coupling=self.accel_coupling.currentText(),
            settle_seconds=self.accel_settle.value(),
        )

    def _temperature_settings(self) -> TemperatureRtdSettings:
        min_temp = self.temp_min.value()
        max_temp = self.temp_max.value()
        if min_temp >= max_temp:
            raise ValueError("Temperature Min degC must be smaller than Max degC.")
        return TemperatureRtdSettings(
            sample_rate_hz=self.temp_rate.value(),
            segment_samples=self.temp_samples.value(),
            segment_seconds=self.temp_samples.value() / self.temp_rate.value(),
            min_value=min_temp,
            max_value=max_temp,
            rtd_type=self.temp_rtd_type.currentText(),
            resistance_config=self.temp_wire.currentText(),
            excitation_current_a=self.temp_excitation.value(),
            r0_ohms=self.temp_r0.value(),
        )

    def _temperature_ntc_settings(self) -> TemperatureNtcSettings:
        min_temp = self.temp_min.value()
        max_temp = self.temp_max.value()
        if min_temp >= max_temp:
            raise ValueError("Temperature Min degC must be smaller than Max degC.")
        base = self.temperature_card_config
        config = Damx8013Config(
            model=base.model,
            port=base.port,
            slave_id=base.slave_id,
            baudrate=base.baudrate,
            data_bits=base.data_bits,
            parity=base.parity,
            stop_bits=base.stop_bits,
            timeout_s=base.timeout_s,
            channel_count=base.channel_count,
            sample_rate_hz=self.temp_rate.value(),
            segment_samples=self.temp_samples.value(),
            min_deg_c=min_temp,
            max_deg_c=max_temp,
            r_kohms=base.r_kohms,
            b_value=base.b_value,
            sync_parameters_on_start=base.sync_parameters_on_start,
        )
        save_temperature_card_config(self.temperature_card_config_path, config)
        self.temperature_card_config = config
        return temperature_ntc_settings_from_config(config)

    def _x505a_config_from_ui(self) -> X505AConfig:
        base = self.x505a_config
        return X505AConfig(
            model=base.model,
            device_alias=base.device_alias,
            port=self.force_port_combo.currentText().strip(),
            slave_id=self.force_slave_id.value(),
            baudrate=self.force_baudrate.value(),
            data_bits=base.data_bits,
            parity=base.parity,
            stop_bits=base.stop_bits,
            timeout_s=base.timeout_s,
            inter_frame_interval_s=base.inter_frame_interval_s,
            backup_root=base.backup_root,
        )

    def _save_x505a_config_from_ui(self) -> X505AConfig:
        config = self._x505a_config_from_ui()
        save_x505a_config(self.x505a_config_path, config)
        self.x505a_config = config
        return config

    def _force_settings(self) -> ForceSettings:
        minimum = self.force_plot_min.value()
        maximum = self.force_plot_max.value()
        if minimum >= maximum:
            raise ValueError("Force plot Y min must be smaller than Y max.")
        config = self._save_x505a_config_from_ui()
        return ForceSettings(
            sample_rate_hz=self.force_rate.value(),
            segment_samples=self.force_samples.value(),
            segment_seconds=self.force_samples.value() / self.force_rate.value(),
            min_value=minimum,
            max_value=maximum,
            model=config.model,
            device_alias=config.device_alias,
            port=config.port,
            slave_id=config.slave_id,
            baudrate=config.baudrate,
            data_bits=config.data_bits,
            parity=config.parity,
            stop_bits=config.stop_bits,
            timeout_s=config.timeout_s,
            inter_frame_interval_s=config.inter_frame_interval_s,
            backup_root=config.backup_root,
        )

    def _experiment_record(self) -> ExperimentRecord:
        target_speed = self._optional_float(self.target_speed_edit, "Target rpm")
        actual_speed = self._optional_float(self.actual_speed_edit, "Actual rpm")
        if target_speed is None and self.spindle_device is not None and self.spindle_device.target_rpm > 0:
            target_speed = float(self.spindle_device.target_rpm)
        if actual_speed is None and self.latest_spindle_reading is not None:
            actual_speed = self.latest_spindle_reading.speed_rpm
        return ExperimentRecord(
            spindle=SpindleInfo(
                spindle_id=self.spindle_id_edit.text().strip(),
                model=self.spindle_model_edit.text().strip(),
                rated_speed_rpm=self._optional_float(self.spindle_rated_speed_edit, "Rated rpm"),
                max_speed_rpm=self._optional_float(self.spindle_max_speed_edit, "Max rpm"),
                test_date=self.test_date_edit.date().toString("yyyy-MM-dd"),
                accumulated_runtime_hours=self._optional_float(self.accum_runtime_edit, "Runtime h"),
            ),
            condition=OperatingCondition(
                target_speed_rpm=target_speed,
                actual_speed_rpm=actual_speed,
                ramp_method=self.ramp_method_edit.text().strip(),
                run_duration_s=self._optional_float(self.run_duration_edit, "Run duration s"),
                preheated=self.preheated_checkbox.isChecked(),
                thermal_state=self.thermal_state_combo.currentText(),
            ),
            temperature=TemperatureRecord(
                front_bearing_deg_c=self._optional_float(self.temp_front_edit, "Front bearing temperature"),
                rear_bearing_deg_c=self._optional_float(self.temp_rear_edit, "Rear bearing temperature"),
                motor_housing_deg_c=self._optional_float(self.temp_motor_edit, "Motor housing temperature"),
                ambient_deg_c=self._optional_float(self.temp_ambient_edit, "Ambient temperature"),
            ),
            speed=SpeedRecord(
                set_speed_rpm=target_speed,
                actual_speed_rpm=actual_speed,
                fluctuation_rpm=self.speed_fluctuation_edit.text().strip(),
                has_phase_signal=self.phase_signal_checkbox.isChecked(),
            ),
            exception=ExceptionRecord(
                abnormal_noise=self.abnormal_noise_checkbox.isChecked(),
                over_temperature=self.over_temperature_checkbox.isChecked(),
                alarm=self.alarm_checkbox.isChecked(),
                cable_loose=self.cable_loose_checkbox.isChecked(),
                acquisition_interrupted=self.acquisition_interrupted_checkbox.isChecked(),
                misoperation=self.misoperation_checkbox.isChecked(),
                note=self.exception_note_edit.text().strip(),
            ),
            followup=FollowupLabel(
                rotation_accuracy_measured=self.rotation_accuracy_checkbox.isChecked(),
                rotation_accuracy_value=self.rotation_accuracy_value_edit.text().strip(),
                measurement_position=self.rotation_accuracy_position_edit.text().strip(),
                measurement_condition=self.rotation_accuracy_condition_edit.text().strip(),
                label=self.sample_label_edit.text().strip(),
            ),
        )

    def _optional_float(self, edit: QtWidgets.QLineEdit, label: str) -> float | None:
        text = edit.text().strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError as exc:
            raise ValueError(f"{label} must be a number.") from exc

    def _browse_output_dir(self) -> None:
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "Select output folder", self.output_dir_edit.text())
        if path:
            self.output_dir_edit.setText(path)

    def _poll_events(self) -> None:
        self._poll_spindle_events()
        self._poll_force_events()
        try:
            while True:
                event = self.controller.events.get_nowait()
                if event.kind == "temperature_data" and event.payload:
                    self._handle_workflow_temperature_data(event.payload)
                elif event.kind == "force_data" and event.payload:
                    self._handle_force_data(event.payload)
                elif event.kind == "data" and event.payload:
                    self._handle_data_event(event.group, event.payload)
                elif event.kind == "error":
                    self._log(f"ERROR [{event.group}] {event.message}")
                    if event.payload and event.payload.get("traceback"):
                        self._log(event.payload["traceback"])
                    if event.group == "tag_capture":
                        self.tag_capture_started_at = None
                        self.tag_capture_finishing = False
                        self.tag_capture_timer.stop()
                        self.standard_tag_status_label.setText("Save failed")
                        self._update_tag_capture_button()
                        multi_run = self.multi_speed_workflow_run
                        if multi_run is not None and multi_run.status in {"capturing", "saving"}:
                            self._finish_multi_speed_workflow(
                                "failed",
                                f"Multi-speed tag save failed: {event.message}",
                                stop_spindle=True,
                                stop_acquisition=True,
                                stop_delay_ms=0,
                            )
                    elif (
                        event.group == SignalType.TEMPERATURE_NTC.value
                        and self.multi_speed_workflow_run is not None
                        and self.multi_speed_workflow_run.status
                        not in {"completed", "failed", "emergency_stopped"}
                    ):
                        self._finish_multi_speed_workflow(
                            "failed",
                            f"Thermal NTC acquisition failed: {event.message}",
                            stop_spindle=True,
                            stop_acquisition=True,
                            stop_delay_ms=0,
                        )
                    QtWidgets.QMessageBox.critical(self, "Acquisition error", event.message)
                elif event.kind == "saved":
                    self.recorded_segment_count += 1
                    self.last_recorded_segment_count = self.recorded_segment_count
                    self._log(event.message)
                elif event.kind == "tag_saved":
                    self._log(event.message)
                elif event.kind == "tag_started":
                    self._log(event.message)
                elif event.kind == "tag_finishing":
                    self._log(event.message)
                elif event.kind == "tag_completed":
                    self.tag_capture_started_at = None
                    self.tag_capture_finishing = False
                    self.tag_capture_timer.stop()
                    if event.payload and event.payload.get("tag_dir"):
                        self.tag_capture_dir = Path(event.payload["tag_dir"])
                    tag_status = (event.payload or {}).get("status", "completed")
                    if tag_status == "completed":
                        self.standard_tag_progress.setValue(1000)
                        self.standard_tag_status_label.setText("Saved — ready for next tag")
                    else:
                        self.standard_tag_status_label.setText(f"Saved ({tag_status})")
                    multi_run = self.multi_speed_workflow_run
                    if multi_run is not None and multi_run.status in {"capturing", "saving"}:
                        if tag_status == "completed":
                            workflow_event = multi_run.complete_capture(
                                time.monotonic(),
                                str(self.tag_capture_dir or ""),
                            )
                            self._annotate_manifest_with_multi_speed_workflow(
                                "completed" if workflow_event.kind == "complete" else "running"
                            )
                            if workflow_event.kind == "set_speed" and workflow_event.stage is not None:
                                self._send_multi_speed_workflow_stage(workflow_event.stage)
                                self.standard_tag_progress.setValue(0)
                                self.standard_tag_status_label.setText(
                                    "Stage saved — warming next target"
                                )
                            elif workflow_event.kind == "set_final_ramp_speed":
                                self._send_multi_speed_final_ramp_command()
                                self.standard_tag_status_label.setText(
                                    "Final stage saved - controlled ramp-down"
                                )
                            elif workflow_event.kind == "complete":
                                self._finish_multi_speed_workflow(
                                    "completed",
                                    "Multi-speed thermal flow completed.",
                                    stop_spindle=True,
                                    stop_acquisition=True,
                                    stop_delay_ms=max(
                                        100,
                                        self.spindle_config.ui.poll_interval_ms,
                                    ),
                                )
                        else:
                            self._finish_multi_speed_workflow(
                                "failed",
                                f"Multi-speed stage capture ended with status {tag_status}.",
                                stop_spindle=True,
                                stop_acquisition=True,
                                stop_delay_ms=0,
                            )
                    self._update_tag_capture_button()
                    self._log(event.message)
                elif event.kind == "recording_started":
                    if self.recording_started_at is None:
                        self.recording_started_at = time.monotonic()
                    if event.payload and event.payload.get("run_dir"):
                        self.recording_run_dir = Path(event.payload["run_dir"])
                    self._log(event.message)
                elif event.kind in {"status", "started", "stopped"}:
                    self._log(event.message)
                else:
                    self._log(event.message or event.kind)
        except queue.Empty:
            pass

        if self.controller.running and self.controller.poll_finished():
            self._finish_monitoring()
        else:
            self._update_status_display()

    def _finish_monitoring(self) -> None:
        run_dir = self.recording_run_dir
        self._interrupt_tag_capture()
        self._close_thermal_balance_message()
        self._stop_spindle_recording()
        final_segments = self.last_recorded_segment_count
        if run_dir is not None and final_segments:
            self._postprocess_run(run_dir)
        self.monitoring_started_at = None
        self.recording_started_at = None
        self.recording_run_dir = None
        self.standard_workflow_pending_config = None
        self.standard_workflow_waiting_for_settle = False
        self.multi_speed_workflow_pending_config = None
        self.multi_speed_workflow_waiting_for_settle = False
        self.start_button.setEnabled(True)
        self.force_zero_button.setEnabled(not self.force_command_active)
        self.trigger_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self._set_standard_workflow_inputs_enabled(True)
        self.standard_start_button.setEnabled(True)
        self.multi_speed_start_button.setEnabled(True)
        self.standard_tag_button.setEnabled(False)
        self.standard_emergency_button.setEnabled(self.spindle_device is not None)
        if self.spindle_device is not None:
            self.spindle_set_button.setEnabled(True)
            self.spindle_stop_button.setEnabled(True)
        if self.standard_workflow_run is not None and self.standard_workflow_run.status != "running":
            self.standard_workflow_run = None
            self.standard_workflow_run_dir = None
        if (
            self.multi_speed_workflow_run is not None
            and self.multi_speed_workflow_run.status
            in {"completed", "failed", "emergency_stopped"}
        ):
            self.multi_speed_workflow_run = None
            self.multi_speed_workflow_run_dir = None
        status = "Ready"
        if final_segments:
            status = f"Ready | last segments {final_segments}"
        self._set_status_text(status)

    def _postprocess_run(self, run_dir: Path) -> None:
        try:
            self._set_status_text("Postprocess")
            result = postprocess_run_outputs(run_dir)
        except Exception as exc:
            self._log(f"Postprocess failed: {type(exc).__name__}: {exc}")
            return
        summary_path = result.get("summary_csv")
        trend_count = len(result.get("trend_pngs") or [])
        self._log(f"Postprocess completed: {summary_path}; trends={trend_count}")

    def _update_status_display(self) -> None:
        if self.recording_started_at is not None:
            elapsed = time.monotonic() - self.recording_started_at
            self._set_status_text(
                f"Recording {format_elapsed(elapsed)} | segments {self.recorded_segment_count}"
            )
            return
        if self.monitoring_started_at is not None and self.controller.running:
            elapsed = time.monotonic() - self.monitoring_started_at
            self._set_status_text(f"Monitoring {format_elapsed(elapsed)} | not recording")
            return
        if not self.controller.running:
            if self.last_recorded_segment_count:
                self._set_status_text(f"Ready | last segments {self.last_recorded_segment_count}")
            else:
                self._set_status_text("Ready")

    def _set_status_text(self, text: str) -> None:
        if text.startswith("Recording"):
            self.status_label.setText("Recording")
        elif text.startswith("Monitoring"):
            self.status_label.setText("Monitoring")
        elif text.startswith("Ready"):
            self.status_label.setText("Ready")
        else:
            self.status_label.setText(text)
        self.statusBar().showMessage(text)

    def _handle_workflow_temperature_data(self, payload: dict) -> None:
        run = self.multi_speed_workflow_run
        if run is None or run.status in {"completed", "failed", "emergency_stopped"}:
            return
        channels = [str(channel) for channel in payload.get("channels", [])]
        try:
            channel_index = channels.index(run.config.temperature_channel)
        except ValueError:
            return
        values = np.asarray(payload.get("data", []), dtype=float)
        if channel_index >= values.size:
            return
        value = float(values[channel_index])
        if not np.isfinite(value):
            return
        timestamp = float(payload.get("timestamp_monotonic") or time.monotonic())
        run.append_temperature(timestamp, value)

    def _handle_force_data(self, payload: dict) -> None:
        try:
            reading = ForceReading(
                value=float(payload["value"]),
                raw_value=int(payload["raw_value"]),
                unit=str(payload.get("unit") or ""),
                decimal_places=int(payload["decimal_places"]),
            )
        except (KeyError, TypeError, ValueError):
            return
        if not np.isfinite(reading.value):
            return
        self.latest_force_reading = reading
        self._update_force_badge()

    def _handle_data_event(self, group: str, payload: dict) -> None:
        signal_type = SignalType(group)
        plot_signal_type = plot_signal_type_for(signal_type)
        channels = payload["channels"]
        time_s = np.asarray(payload["time_s"], dtype=float)
        data = np.asarray(payload["data"], dtype=float)
        unit = payload["unit"]
        window = self._plot_window_for(signal_type)
        sample_rate_hz = float(payload.get("sample_rate_hz") or 1.0)

        for index, channel in enumerate(channels):
            plot_channel = plot_channel_label(signal_type, channel)
            if signal_type in TEMPERATURE_SIGNAL_TYPES and data.shape[1]:
                latest_value = float(data[index, -1])
                if np.isfinite(latest_value):
                    self.latest_temperatures[plot_channel] = latest_value
                    if signal_type == SignalType.TEMPERATURE_NTC:
                        self.latest_ntc_temperatures[plot_channel] = latest_value
            buffer = self.plot_buffers[plot_signal_type].get(plot_channel)
            if buffer is None:
                buffer = PlotBuffer(unit=unit)
                self.plot_buffers[plot_signal_type][plot_channel] = buffer
            buffer.append(
                time_s,
                data[index],
                window_s=window,
                source_sample_rate_hz=sample_rate_hz,
                max_points=DISPLAY_MAX_POINTS_PER_CURVE,
            )
        self.plot_dirty.add(plot_signal_type)
        if signal_type in TEMPERATURE_SIGNAL_TYPES:
            self._update_temperature_badge()

    def _update_temperature_badge(self) -> None:
        if not hasattr(self, "current_temp_label"):
            return
        if not self.latest_ntc_temperatures:
            self.current_temp_label.setText("NTC -- degC")
            self.current_temp_label.setToolTip("No NTC temperature data received yet.")
            self.current_temp_label.setStyleSheet(
                "QLabel#tempBadge { padding: 8px 12px; border: 2px solid #94a3b8; "
                "border-radius: 5px; background: #e2e8f0; color: #172033; "
                "font-size: 18pt; font-weight: 900; }"
            )
            return

        channel, value = max(self.latest_ntc_temperatures.items(), key=lambda item: item[1])
        threshold = self.temp_alert_threshold.value()
        margin = max(1.0, min(5.0, abs(threshold) * 0.05))
        if value >= threshold:
            state = "OVER"
            colors = ("#7f1d1d", "#ffffff", "#b91c1c")
        elif value >= threshold - margin:
            state = "NEAR"
            colors = ("#92400e", "#ffffff", "#d97706")
        else:
            state = "OK"
            colors = ("#14532d", "#ffffff", "#16a34a")

        self.current_temp_label.setText(f"NTC {value:.1f} degC {state}")
        lines = [
            f"Alert threshold: {threshold:.1f} degC",
            f"Max NTC channel: {channel}",
            "",
        ]
        lines.extend(
            f"{name}: {temperature:.1f} degC"
            for name, temperature in sorted(
                self.latest_ntc_temperatures.items(),
                key=lambda item: plot_channel_sort_key(item[0]),
            )
        )
        self.current_temp_label.setToolTip("\n".join(lines))
        self.current_temp_label.setStyleSheet(
            "QLabel#tempBadge { padding: 8px 12px; border-radius: 5px; "
            f"border: 2px solid {colors[2]}; background: {colors[0]}; "
            f"color: {colors[1]}; font-size: 18pt; font-weight: 900; }}"
        )

    def _update_force_badge(self) -> None:
        if not hasattr(self, "current_force_label"):
            return
        reading = self.latest_force_reading
        if reading is None:
            self.current_force_label.setText("Force --")
            self.current_force_label.setToolTip(
                "No X505A force reading received yet."
            )
            self.current_force_label.setStyleSheet(
                "QLabel#forceBadge { padding: 8px 12px; border: 2px solid #94a3b8; "
                "border-radius: 5px; background: #e2e8f0; color: #172033; "
                "font-size: 18pt; font-weight: 900; }"
            )
            return
        unit_suffix = f" {reading.unit}" if reading.unit else ""
        decimals = max(0, min(5, reading.decimal_places))
        self.current_force_label.setText(
            f"Force {reading.value:.{decimals}f}{unit_suffix}"
        )
        self.current_force_label.setToolTip(
            f"Raw int32: {reading.raw_value}\n"
            f"Decimal places: {reading.decimal_places}\n"
            f"Unit: {reading.unit or '(none)'}"
        )
        self.current_force_label.setStyleSheet(
            "QLabel#forceBadge { padding: 8px 12px; border: 2px solid #2563eb; "
            "border-radius: 5px; background: #dbeafe; color: #1e3a8a; "
            "font-size: 18pt; font-weight: 900; }"
        )

    def _redraw_plots(self) -> None:
        for signal_type in list(self.plot_dirty):
            self.plot_panels[signal_type].update_buffers(
                self.plot_buffers[signal_type],
                window_s=self._plot_window_for(signal_type),
                y_range=self.plot_y_ranges.get(signal_type, DEFAULT_Y_RANGES[signal_type]),
            )
        self.plot_dirty.clear()

    def closeEvent(self, event: QtCore.QEvent) -> None:
        self.status_label.setText("Closing")
        self._save_channel_defaults()
        try:
            self._save_x505a_config_from_ui()
        except Exception as exc:
            self._log(f"X505A config save failed: {type(exc).__name__}: {exc}")
        if self.force_command_thread and self.force_command_thread.is_alive():
            self.force_command_thread.join(
                timeout=max(1.0, self.x505a_config.timeout_s + 0.5)
            )
        if self.spindle_device is not None and self.spindle_device.target_rpm > 0:
            choice = QtWidgets.QMessageBox.question(
                self,
                "Spindle running",
                "Spindle target speed is greater than 0 rpm. Send stop command before closing?",
            )
            if choice == QtWidgets.QMessageBox.Yes:
                try:
                    self.spindle_device.stop()
                except Exception as exc:
                    self._log(f"Spindle stop on close failed: {type(exc).__name__}: {exc}")
        self.disconnect_spindle()
        self.controller.shutdown()
        try:
            release_results = unreserve_network_devices(self.reserved_device_names)
        except Exception as exc:
            self._log(f"NI reservation release skipped: {type(exc).__name__}: {exc}")
        else:
            for result in release_results:
                self._log(f"{result.device}: {'released' if result.ok else 'release failed'} {result.message}")
                if result.ok:
                    self.reserved_device_names.discard(result.device)
        event.accept()

    def _log(self, message: str) -> None:
        self.log_text.appendPlainText(message.rstrip())
        scrollbar = self.log_text.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())


class ChannelRowWidget(QtWidgets.QWidget):
    def __init__(
        self,
        module: str,
        product_type: str,
        channel: str,
        signal_type: SignalType,
        metadata: SensorMetadata | None = None,
        selection_default: ChannelSelectionStartupConfig | None = None,
        metadata_changed=None,
    ) -> None:
        super().__init__()
        self.module = module
        self.product_type = product_type
        self.channel = channel
        self.signal_type = signal_type
        self.sensor_metadata = metadata or SensorMetadata()
        self.selection_default = selection_default or ChannelSelectionStartupConfig()
        self.metadata_changed = metadata_changed

        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        module_label = QtWidgets.QLabel(module)
        module_label.setToolTip(module)
        module_label.setFixedWidth(118)
        channel_label = QtWidgets.QLabel(channel)
        channel_label.setToolTip(channel)
        channel_label.setFixedWidth(158)
        signal_label = QtWidgets.QLabel(signal_type.label)
        signal_label.setFixedWidth(110)
        self.plot_checkbox = QtWidgets.QCheckBox()
        self.plot_checkbox.setFixedWidth(38)
        self.plot_checkbox.setChecked(self.selection_default.plot)
        self.save_checkbox = QtWidgets.QCheckBox()
        self.save_checkbox.setFixedWidth(38)
        self.save_checkbox.setChecked(self.selection_default.save)
        self.metadata_button = QtWidgets.QPushButton("Meta")
        self.metadata_button.setFixedWidth(46)
        self.metadata_button.clicked.connect(self._edit_metadata)
        self._refresh_metadata_button()

        layout.addWidget(module_label)
        layout.addWidget(channel_label)
        layout.addWidget(signal_label)
        layout.addWidget(self.plot_checkbox)
        layout.addWidget(self.save_checkbox)
        layout.addWidget(self.metadata_button)

    def selection(self) -> ChannelSelection:
        return ChannelSelection(
            physical_name=self.channel,
            device_name=self.module,
            product_type=self.product_type,
            signal_type=self.signal_type,
            visualize=self.plot_checkbox.isChecked(),
            save=self.save_checkbox.isChecked(),
            sensor=self.sensor_metadata,
        )

    def _edit_metadata(self) -> None:
        dialog = ChannelMetadataDialog(self.sensor_metadata, self)
        if dialog.exec() == QtWidgets.QDialog.Accepted:
            self.sensor_metadata = dialog.metadata()
            self._refresh_metadata_button()
            if self.metadata_changed is not None:
                self.metadata_changed(self.channel, self.sensor_metadata)

    def _refresh_metadata_button(self) -> None:
        self.metadata_button.setText("Meta*" if has_sensor_metadata(self.sensor_metadata) else "Meta")


class ChannelMetadataDialog(QtWidgets.QDialog):
    def __init__(self, metadata: SensorMetadata, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Channel metadata")
        self.setModal(True)

        layout = QtWidgets.QVBoxLayout(self)
        form = QtWidgets.QFormLayout()
        self.sensor_id_edit = QtWidgets.QLineEdit(metadata.sensor_id)
        self.position_edit = QtWidgets.QLineEdit(metadata.measurement_position)
        self.direction_edit = QtWidgets.QLineEdit(metadata.direction)
        self.mounting_edit = QtWidgets.QLineEdit(metadata.mounting_method)
        form.addRow("Sensor ID", self.sensor_id_edit)
        form.addRow("Position", self.position_edit)
        form.addRow("Direction", self.direction_edit)
        form.addRow("Mounting", self.mounting_edit)
        layout.addLayout(form)

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def metadata(self) -> SensorMetadata:
        return SensorMetadata(
            sensor_id=self.sensor_id_edit.text().strip(),
            measurement_position=self.position_edit.text().strip(),
            direction=self.direction_edit.text().strip(),
            mounting_method=self.mounting_edit.text().strip(),
        )


@dataclass
class PlotTrace:
    widget: pg.PlotWidget
    curve_a: pg.PlotDataItem
    curve_b: pg.PlotDataItem
    y_range: tuple[float, float]
    window_s: float


class PlotPanel(QtWidgets.QWidget):
    def __init__(self, signal_type: SignalType) -> None:
        super().__init__()
        self.signal_type = signal_type
        self.plots: dict[str, PlotTrace] = {}
        self.y_range = DEFAULT_Y_RANGES[signal_type]
        self.layout = QtWidgets.QVBoxLayout(self)
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.layout.setSpacing(6)
        self.empty_label = QtWidgets.QLabel("No live data")
        self.empty_label.setAlignment(QtCore.Qt.AlignCenter)
        self.layout.addWidget(self.empty_label, stretch=1)

    def clear(self) -> None:
        for trace in self.plots.values():
            trace.widget.setParent(None)
            trace.widget.deleteLater()
        self.plots.clear()
        if self.empty_label.parent() is None:
            self.layout.addWidget(self.empty_label, stretch=1)
        self.empty_label.show()

    def set_y_range(self, minimum: float, maximum: float) -> None:
        self.y_range = (minimum, maximum)
        for trace in self.plots.values():
            self._apply_view_limits(trace, trace.window_s, self.y_range)

    def update_buffers(
        self,
        buffers: dict[str, "PlotBuffer"],
        window_s: float,
        y_range: tuple[float, float],
    ) -> None:
        if not buffers:
            self.empty_label.show()
            return
        self.empty_label.hide()

        for channel, buffer in sorted(buffers.items(), key=lambda item: plot_channel_sort_key(item[0])):
            if buffer.count == 0:
                continue
            trace = self._ensure_plot(channel, buffer.unit, window_s, y_range)
            self._set_plot_title(trace.widget, plot_title(channel, buffer))
            self._apply_view_limits(trace, window_s, y_range)
            segments = buffer.display_segments()
            if segments:
                x_a, y_a = segments[0]
                trace.curve_a.setData(x_a, y_a)
                if len(segments) > 1:
                    x_b, y_b = segments[1]
                    trace.curve_b.setData(x_b, y_b)
                else:
                    trace.curve_b.setData([], [])

    def _ensure_plot(
        self,
        channel: str,
        unit: str,
        window_s: float,
        y_range: tuple[float, float],
    ) -> PlotTrace:
        existing = self.plots.get(channel)
        if existing is not None:
            return existing

        plot_widget = pg.PlotWidget(background="w")
        plot_widget.setMinimumHeight(120)
        plot_widget.showGrid(x=True, y=True, alpha=0.25)
        plot_widget.setLabel("left", unit)
        plot_widget.setLabel("bottom", "Task time", units="s")
        self._set_plot_title(plot_widget, channel)
        plot_widget.setMouseEnabled(x=False, y=False)
        plot_widget.setMenuEnabled(False)
        plot_widget.enableAutoRange(x=False, y=False)
        pen_color = plot_color_for_channel(channel)
        if self.signal_type in TEMPERATURE_SIGNAL_TYPES:
            pen_width = 3.0
        elif self.signal_type == SignalType.FORCE:
            pen_width = 2.0
        else:
            pen_width = 1.0
        curve_kwargs = {"pen": pg.mkPen(pen_color, width=pen_width)}
        curve_a = plot_widget.plot(**curve_kwargs)
        curve_b = plot_widget.plot(**curve_kwargs)
        for curve in (curve_a, curve_b):
            curve.setClipToView(True)
            curve.setDownsampling(auto=True, method="peak")
        self.layout.addWidget(plot_widget, stretch=1)
        trace = PlotTrace(
            widget=plot_widget,
            curve_a=curve_a,
            curve_b=curve_b,
            y_range=(0.0, 0.0),
            window_s=0.0,
        )
        self._apply_view_limits(trace, window_s, y_range)
        self.plots[channel] = trace
        self._reorder_plots()
        return trace

    def _set_plot_title(self, plot_widget: pg.PlotWidget, title: str) -> None:
        if self.signal_type in TEMPERATURE_SIGNAL_TYPES:
            plot_widget.setTitle(title, color="#111827", size="14pt")
            return
        plot_widget.setTitle(title, color="#344054", size="10pt")

    def _reorder_plots(self) -> None:
        for channel in sorted(self.plots, key=plot_channel_sort_key):
            trace = self.plots[channel]
            self.layout.removeWidget(trace.widget)
            self.layout.addWidget(trace.widget, stretch=1)

    def _apply_view_limits(
        self,
        trace: PlotTrace,
        window_s: float,
        y_range: tuple[float, float],
    ) -> None:
        if trace.window_s != window_s:
            trace.widget.setXRange(-window_s, 0.0, padding=0.0)
            trace.window_s = window_s
        if trace.y_range != y_range:
            trace.widget.setYRange(y_range[0], y_range[1], padding=0.0)
            trace.y_range = y_range


class SpindlePlotPanel(QtWidgets.QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.times: deque[float] = deque(maxlen=10000)
        self.speed_values: deque[float] = deque(maxlen=10000)
        self.current_values: deque[float] = deque(maxlen=10000)
        self.layout = QtWidgets.QVBoxLayout(self)
        self.layout.setContentsMargins(0, 0, 0, 0)
        self.layout.setSpacing(6)

        self.speed_plot = self._make_plot("Speed -- rpm", "rpm")
        self.current_plot = self._make_plot("Current -- A", "A")
        self.speed_curve = self.speed_plot.plot(pen=pg.mkPen("#1d4ed8", width=2.0))
        self.current_curve = self.current_plot.plot(pen=pg.mkPen("#d97706", width=2.0))
        self.layout.addWidget(self.speed_plot, stretch=1)
        self.layout.addWidget(self.current_plot, stretch=1)

    def _make_plot(self, title: str, unit: str) -> pg.PlotWidget:
        plot_widget = pg.PlotWidget(background="w")
        plot_widget.setMinimumHeight(150)
        plot_widget.showGrid(x=True, y=True, alpha=0.25)
        plot_widget.setLabel("left", unit)
        plot_widget.setLabel("bottom", "Task time", units="s")
        plot_widget.setTitle(title, size="10pt")
        plot_widget.setMouseEnabled(x=False, y=False)
        plot_widget.setMenuEnabled(False)
        plot_widget.enableAutoRange(x=False, y=False)
        return plot_widget

    def append(self, timestamp: float, reading: SpindleReading, window_s: float) -> None:
        self.times.append(timestamp)
        self.speed_values.append(reading.speed_rpm)
        self.current_values.append(reading.current_a)
        self.speed_plot.setTitle(f"Speed {reading.speed_rpm:.2f} rpm", size="10pt")
        self.current_plot.setTitle(f"Current {reading.current_a:.2f} A", size="10pt")
        self._redraw(window_s)

    def _redraw(self, window_s: float) -> None:
        if not self.times:
            return
        times = np.asarray(self.times, dtype=np.float64)
        latest = times[-1]
        x = times - latest
        mask = x >= -window_s
        speed = np.asarray(self.speed_values, dtype=np.float64)[mask]
        current = np.asarray(self.current_values, dtype=np.float64)[mask]
        x = x[mask]
        self.speed_curve.setData(x, speed)
        self.current_curve.setData(x, current)
        self.speed_plot.setXRange(-window_s, 0.0, padding=0.0)
        self.current_plot.setXRange(-window_s, 0.0, padding=0.0)
        self._set_y_range(self.speed_plot, speed, minimum_span=10.0)
        self._set_y_range(self.current_plot, current, minimum_span=0.2)

    def clear(self) -> None:
        self.times.clear()
        self.speed_values.clear()
        self.current_values.clear()
        self.speed_curve.setData([], [])
        self.current_curve.setData([], [])
        self.speed_plot.setTitle("Speed -- rpm", size="10pt")
        self.current_plot.setTitle("Current -- A", size="10pt")

    def _set_y_range(self, plot_widget: pg.PlotWidget, values: np.ndarray, minimum_span: float) -> None:
        if not len(values):
            return
        low = min(float(np.min(values)), 0.0)
        high = max(float(np.max(values)), 0.0)
        span = max(high - low, minimum_span)
        center = (low + high) / 2.0
        plot_widget.setYRange(center - span * 0.6, center + span * 0.6, padding=0.0)


class PlotBuffer:
    def __init__(self, unit: str) -> None:
        self.unit = unit
        self.latest_value: float | None = None
        self.resampler = StreamingAntiAliasResampler()
        self.output_sample_rate_hz = 0.0
        self.passband_hz = 0.0
        self.window_s = 0.0
        self.capacity = 0
        self.x = np.array([], dtype=np.float64)
        self.y = np.array([], dtype=np.float64)
        self.start = 0
        self.count = 0

    def append(
        self,
        time_s: np.ndarray,
        values: np.ndarray,
        window_s: float,
        source_sample_rate_hz: float,
        max_points: int,
    ) -> None:
        if not len(time_s):
            return
        latest_value = float(values[-1])
        if np.isfinite(latest_value):
            self.latest_value = latest_value

        filter_changed = self.resampler.configure(
            source_sample_rate_hz,
            max_points / window_s,
        )
        self.output_sample_rate_hz = self.resampler.output_sample_rate_hz
        self.passband_hz = self.resampler.passband_hz
        self.window_s = window_s
        target_capacity = self._target_capacity(
            window_s,
            self.output_sample_rate_hz,
            max_points,
        )
        if filter_changed or target_capacity != self.capacity:
            self._resize(
                target_capacity,
                self.output_sample_rate_hz,
                preserve=not filter_changed,
            )

        display_values = self.resampler.process(values)
        if not len(display_values):
            return
        self._append_to_ring(display_values)

    def display_segments(self) -> list[tuple[np.ndarray, np.ndarray]]:
        if self.count == 0:
            return []
        if self.count < self.capacity:
            return [(self.x[-self.count :], self.y[: self.count])]

        end = self.start + self.count
        if end <= self.capacity:
            return [(self.x, self.y[self.start:end])]

        first_count = self.capacity - self.start
        second_count = end - self.capacity
        return [
            (self.x[:first_count], self.y[self.start :]),
            (self.x[first_count : first_count + second_count], self.y[:second_count]),
        ]

    def _target_capacity(
        self,
        window_s: float,
        output_sample_rate_hz: float,
        max_points: int,
    ) -> int:
        return max(
            2,
            min(max_points, int(np.ceil(window_s * output_sample_rate_hz))),
        )

    def _resize(
        self,
        capacity: int,
        output_sample_rate_hz: float,
        *,
        preserve: bool,
    ) -> None:
        old_segments = self.display_segments()
        old_values = (
            np.concatenate([segment[1] for segment in old_segments])
            if preserve and old_segments
            else np.array([])
        )

        self.capacity = capacity
        self.x = (
            np.arange(-capacity + 1, 1, dtype=np.float64)
            / output_sample_rate_hz
        )
        self.y = np.empty(capacity, dtype=np.float64)
        self.start = 0
        self.count = 0

        if len(old_values):
            self._append_to_ring(old_values[-capacity:])

    def _append_to_ring(self, values: np.ndarray) -> None:
        if not len(values):
            return
        if len(values) >= self.capacity:
            self.y[:] = values[-self.capacity :]
            self.start = 0
            self.count = self.capacity
            return

        end = (self.start + self.count) % self.capacity
        overflow = max(0, self.count + len(values) - self.capacity)
        if overflow:
            self.start = (self.start + overflow) % self.capacity
            self.count = self.capacity
        else:
            self.count += len(values)

        first_count = min(len(values), self.capacity - end)
        self.y[end : end + first_count] = values[:first_count]
        remaining = len(values) - first_count
        if remaining:
            self.y[:remaining] = values[first_count:]


def infer_signal_type(product_type: str) -> SignalType | None:
    product = product_type.lower()
    if "9234" in product:
        return SignalType.ACCELERATION
    if "9216" in product:
        return SignalType.TEMPERATURE_RTD
    return None


def plot_signal_type_for(signal_type: SignalType) -> SignalType:
    if signal_type in TEMPERATURE_SIGNAL_TYPES:
        return SignalType.TEMPERATURE_NTC
    return signal_type


def plot_channel_label(signal_type: SignalType, channel: str) -> str:
    if signal_type == SignalType.TEMPERATURE_NTC:
        return f"NTC {channel}"
    if signal_type == SignalType.TEMPERATURE_RTD:
        return f"RTD {channel}"
    if signal_type == SignalType.FORCE:
        return f"Force {channel}"
    return channel


def plot_channel_sort_key(channel: str) -> tuple[int, str]:
    if channel.startswith("NTC "):
        return (0, channel)
    if channel.startswith("RTD "):
        return (1, channel)
    if channel.startswith("Force "):
        return (0, channel)
    return (0, channel)


def plot_color_for_channel(channel: str) -> str:
    if channel.startswith("NTC "):
        return "#b42318"
    if channel.startswith("RTD "):
        return "#0f766e"
    if channel.startswith("Force "):
        return "#2563eb"
    return "#1f77b4"


def has_sensor_metadata(metadata: SensorMetadata) -> bool:
    return any(
        (
            metadata.sensor_id,
            metadata.measurement_position,
            metadata.direction,
            metadata.mounting_method,
        )
    )


def plot_title(channel: str, buffer: PlotBuffer) -> str:
    if buffer.latest_value is None:
        return channel
    if channel.startswith(("NTC ", "RTD ")):
        return f"{channel} | {buffer.latest_value:.1f} {buffer.unit}"
    if channel.startswith("Force "):
        unit_suffix = f" {buffer.unit}" if buffer.unit else ""
        return f"{channel} | {buffer.latest_value:.3f}{unit_suffix}"
    output_rate = format_plot_frequency(buffer.output_sample_rate_hz)
    passband = format_plot_frequency(buffer.passband_hz)
    return f"{channel} | plot {output_rate} | AA <= {passband} | {buffer.window_s:.3f} s"


def format_plot_frequency(frequency_hz: float) -> str:
    if frequency_hz >= 1000.0:
        return f"{frequency_hz / 1000.0:.2f} kHz"
    return f"{frequency_hz:.0f} Hz"


def format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def run_self_test(override_reservation: bool = False) -> int:
    reserved_devices = []
    try:
        for result in reserve_network_devices(override=override_reservation):
            print(f"{result.device}: {'reserved' if result.ok else 'reservation failed'} {result.message}")
            if result.ok:
                reserved_devices.append(result.device)

        snapshot = get_system_snapshot()
        supported = []
        for device in snapshot["devices"]:
            signal = infer_signal_type(str(device.get("product_type") or ""))
            if signal is not None:
                supported.extend(device.get("ai_channels", []))
        print(f"NI-DAQmx driver: {snapshot['driver_version']}")
        print(f"Supported channels: {len(supported)}")
        for channel in supported:
            print(f"  {channel}")
        return 0 if supported else 1
    finally:
        for result in unreserve_network_devices(reserved_devices):
            print(f"{result.device}: {'released' if result.ok else 'release failed'} {result.message}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="NI data collector desktop application.")
    parser.add_argument("--self-test", action="store_true", help="List supported hardware without opening the UI.")
    parser.add_argument(
        "--override-reservation",
        action="store_true",
        help="Override an existing network device reservation during self-test.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.self_test:
        return run_self_test(override_reservation=args.override_reservation)

    app = QtWidgets.QApplication.instance()
    owns_app = app is None
    if app is None:
        app = QtWidgets.QApplication(sys.argv[:1])
    window = DataCollectorQtApp()
    window.show()
    if owns_app:
        return app.exec()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
