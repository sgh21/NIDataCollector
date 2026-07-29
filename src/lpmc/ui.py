from __future__ import annotations

import math
import time
import tkinter as tk
from collections import deque
from pathlib import Path
from queue import Empty, SimpleQueue
from tkinter import messagebox, ttk

from .commissioning import GuardedJogResult, GuardedJogTask, JogRequest, force_safe_stop
from .config import AxisConfig, MachineConfig
from .controller import ZMotionController
from .conversion import (
    counts_to_mm,
    mm_to_counts,
    motor_rpm_from_command_speed,
    sv630n_profile_velocity_raw_from_command_speed,
    torque_nm_to_per_mille,
    torque_per_mille_to_nm,
    torque_per_mille_to_percent,
    torque_percent_to_per_mille,
)
from .errors import SafetyError, ZMotionError
from .ethercat import ensure_ethercat_ready
from .models import AxisState
from .realtime import TorqueFrame, TorqueSampler, symmetric_plot_scale
from .torque_commissioning import TorqueTestRequest, TorqueTestResult, TorqueTestTask
from .ui_units import convert_linear_texts, convert_torque_text


ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = ROOT / "config" / "machine.toml"
PLOT_SAMPLE_SECONDS = 0.02
PLOT_RENDER_MS = 33
PLOT_HISTORY_SECONDS = 10.0
AXIS_COLOURS = {0: "#2492ff", 1: "#ff9f1c", 2: "#21c55d"}


class SignalPlot(tk.Canvas):
    """Dependency-free, adaptive XYZ strip chart rendered by Tk Canvas."""

    def __init__(
        self,
        parent: tk.Misc,
        axis_names: dict[int, str],
        *,
        unit: str,
        minimum_scale: float,
    ) -> None:
        super().__init__(parent, background="#101820", highlightthickness=0, height=150)
        self.axis_names = axis_names
        self.unit = unit
        self.minimum_scale = float(minimum_scale)
        self.samples = {axis: deque(maxlen=1000) for axis in axis_names}
        self.status_text = "等待有效遥测样本"
        self.status_is_error = False
        self._dirty = True
        self.bind("<Configure>", lambda _event: self._mark_dirty())

    def add_sample(self, axis: int, monotonic_seconds: float, value: float) -> None:
        if axis not in self.samples or not math.isfinite(value):
            return
        self.samples[axis].append((float(monotonic_seconds), float(value)))
        self._dirty = True

    def set_status(self, text: str, *, error: bool = False) -> None:
        if text != self.status_text or error != self.status_is_error:
            self.status_text = text
            self.status_is_error = error
            self._dirty = True

    def clear(self) -> None:
        for values in self.samples.values():
            values.clear()
        self._dirty = True

    def redraw(self) -> None:
        if not self._dirty:
            return
        self._dirty = False
        self.delete("all")
        width = max(100, self.winfo_width())
        height = max(80, self.winfo_height())
        left, right, top, bottom = 64, 12, 12, 26
        plot_width = max(1, width - left - right)
        plot_height = max(1, height - top - bottom)
        all_points = [point for series in self.samples.values() for point in series]
        latest = max((point[0] for point in all_points), default=time.monotonic())
        earliest = latest - PLOT_HISTORY_SECONDS
        visible_values = [value for timestamp, value in all_points if timestamp >= earliest]
        scale = symmetric_plot_scale(visible_values, minimum=self.minimum_scale)

        for index in range(5):
            y = top + plot_height * index / 4
            value = scale * (1.0 - index / 2.0)
            colour = "#52616b" if index == 2 else "#283845"
            self.create_line(left, y, width - right, y, fill=colour)
            self.create_text(
                left - 5,
                y,
                text=self._format_axis_value(value, scale),
                fill="#b8c7d1",
                anchor=tk.E,
            )
        for index in range(6):
            x = left + plot_width * index / 5
            self.create_line(x, top, x, top + plot_height, fill="#20303d")
            seconds = -PLOT_HISTORY_SECONDS + PLOT_HISTORY_SECONDS * index / 5
            self.create_text(x, height - 8, text=f"{seconds:.0f}s", fill="#81939f")

        for axis, series in self.samples.items():
            points: list[float] = []
            for timestamp, value in series:
                if timestamp < earliest:
                    continue
                x = left + (timestamp - earliest) / PLOT_HISTORY_SECONDS * plot_width
                y = top + (scale - value) / (2.0 * scale) * plot_height
                points.extend((x, y))
            if len(points) >= 4:
                self.create_line(*points, fill=AXIS_COLOURS[axis], width=2, smooth=False)
        self.create_text(7, 6, text=self.unit, fill="#d7e3ea", anchor=tk.NW)
        if not all_points:
            self.create_text(
                left + plot_width / 2,
                top + plot_height / 2,
                text=self.status_text,
                fill="#ff7b72" if self.status_is_error else "#b8c7d1",
            )
        elif self.status_is_error:
            self.create_text(
                width - right,
                top,
                text=self.status_text,
                fill="#ff7b72",
                anchor=tk.NE,
            )

    @staticmethod
    def _format_axis_value(value: float, scale: float) -> str:
        absolute_scale = abs(scale)
        if absolute_scale >= 1000:
            return f"{value:+.0f}"
        if absolute_scale >= 100:
            return f"{value:+.1f}"
        if absolute_scale >= 10:
            return f"{value:+.2f}"
        return f"{value:+.3f}"

    def _mark_dirty(self) -> None:
        self._dirty = True


class TelemetryPlots(ttk.Frame):
    """Four synchronized XYZ charts using absolute MPOS for position."""

    def __init__(
        self,
        parent: tk.Misc,
        axis_names: dict[int, str],
        counts_per_mm: dict[int, float],
    ) -> None:
        super().__init__(parent)
        self.counts_per_mm = dict(counts_per_mm)
        self.accept_samples_after = 0.0
        definitions = (
            ("torque", "实际力矩", "N·m", 0.005),
            ("position", "编码器绝对位置（MPOS）", "mm", 0.01),
            ("speed", "反馈速度（MPOS 窗口估算/滤波）", "mm/s", 0.05),
            ("acceleration", "反馈加速度（滤波速度差分）", "mm/s²", 0.5),
        )
        self.plots: dict[str, SignalPlot] = {}
        for index, (key, title, unit, minimum_scale) in enumerate(definitions):
            container = ttk.LabelFrame(self, text=title, padding=3)
            container.grid(
                row=index // 2,
                column=index % 2,
                sticky=tk.NSEW,
                padx=2,
                pady=2,
            )
            plot = SignalPlot(
                container,
                axis_names,
                unit=unit,
                minimum_scale=minimum_scale,
            )
            plot.pack(fill=tk.BOTH, expand=True)
            self.plots[key] = plot
        for index in range(2):
            self.rowconfigure(index, weight=1)
            self.columnconfigure(index, weight=1)

    @property
    def torque(self) -> SignalPlot:
        return self.plots["torque"]

    def add_frame(
        self,
        frame: TorqueFrame,
        *,
        exclude_torque_axes: set[int] | None = None,
    ) -> None:
        if frame.monotonic_seconds < self.accept_samples_after:
            return
        excluded = exclude_torque_axes or set()
        for axis, reading in frame.readings.items():
            if axis in excluded:
                continue
            if reading.newton_metre is not None:
                self.plots["torque"].add_sample(
                    axis, frame.monotonic_seconds, reading.newton_metre
                )
        for axis, feedback in frame.kinematics.items():
            cpm = self.counts_per_mm[axis]
            if math.isfinite(feedback.feedback_position):
                self.plots["position"].add_sample(
                    axis,
                    frame.monotonic_seconds,
                    counts_to_mm(feedback.feedback_position, cpm),
                )
            estimated_speed = frame.estimated_feedback_speed_counts_s.get(axis)
            if estimated_speed is not None and math.isfinite(estimated_speed):
                self.plots["speed"].add_sample(
                    axis,
                    frame.monotonic_seconds,
                    counts_to_mm(estimated_speed, cpm),
                )
            acceleration = frame.feedback_acceleration_counts_s2.get(axis)
            if acceleration is not None:
                self.plots["acceleration"].add_sample(
                    axis,
                    frame.monotonic_seconds,
                    counts_to_mm(acceleration, cpm),
                )

    def add_torque_sample(self, axis: int, timestamp: float, newton_metre: float) -> None:
        if timestamp < self.accept_samples_after:
            return
        self.plots["torque"].add_sample(axis, timestamp, newton_metre)

    def clear(self) -> None:
        self.accept_samples_after = time.monotonic()
        for plot in self.plots.values():
            plot.clear()

    def set_status(self, text: str, *, error: bool = False) -> None:
        for plot in self.plots.values():
            plot.set_status(text, error=error)

    def redraw(self) -> None:
        for plot in self.plots.values():
            plot.redraw()


class MotionControlUI:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.config = MachineConfig.load(CONFIG_PATH)
        self.controller = ZMotionController()
        self.sampler: TorqueSampler | None = None
        self.jog_task: GuardedJogTask | None = None
        self.torque_task: TorqueTestTask | None = None
        self.events: SimpleQueue[tuple[str, object]] = SimpleQueue()
        self._next_status_refresh = 0.0
        self._last_sampler_error = ""
        self._last_sampler_error_time = 0.0
        self._last_good_torque_frame_time = 0.0
        self._sampler_started_time = 0.0

        self.axis_selections = {
            self.config.axis_config[axis].selector_label: axis for axis in self.config.axes
        }
        axis_values = list(self.axis_selections)
        initial_axis = axis_values[0]

        self.ip = tk.StringVar(value=self.config.ip)
        self.connection_status = tk.StringVar(value="未连接")
        self.operation_status = tk.StringVar(value="就绪")

        self.position_axis = tk.StringVar(value=initial_axis)
        self.position_mode = tk.StringVar(value="相对")
        self.position_unit = tk.StringVar(value="mm")
        self.position_armed = tk.BooleanVar(value=False)
        self.position_coordinates_confirmed = tk.BooleanVar(value=False)
        self.position_value = tk.StringVar(value="0.5")
        self.position_speed = tk.StringVar(value="1.0")
        self.position_acceleration = tk.StringVar(value="10.0")
        self.position_deceleration = tk.StringVar(value="10.0")
        self.position_min = tk.StringVar(value="")
        self.position_max = tk.StringVar(value="")
        self.position_torque_guard_percent = tk.StringVar(value="20.0")
        self.position_hold_seconds = tk.StringVar(value="0.0")
        self.position_preview = tk.StringVar(value="")
        self.position_value_label = tk.StringVar()
        self.position_speed_label = tk.StringVar()
        self.position_acceleration_label = tk.StringVar()
        self.position_deceleration_label = tk.StringVar()
        self.position_min_label = tk.StringVar()
        self.position_max_label = tk.StringVar()

        self.torque_axis = tk.StringVar(value=initial_axis)
        self.torque_direction = tk.StringVar(value="+")
        self.torque_unit = tk.StringVar(value="%")
        self.torque_armed = tk.BooleanVar(value=False)
        torque_defaults = self.config.torque_defaults
        self.torque_target = tk.StringVar(value=f"{torque_defaults.target_percent:g}")
        self.torque_actual_guard_percent = tk.StringVar(
            value=f"{torque_defaults.max_actual_percent:g}"
        )
        self.torque_ramp_percent_s = tk.StringVar(
            value=f"{torque_defaults.ramp_percent_per_second:g}"
        )
        self.torque_fall_percent_s = tk.StringVar(
            value=f"{torque_defaults.torque_fall_percent_per_second:g}"
        )
        self.torque_hold_seconds = tk.StringVar(value=f"{torque_defaults.hold_seconds:g}")
        self.torque_guard_unit = tk.StringVar(value="mm")
        self.torque_displacement_guard = tk.StringVar(
            value=f"{torque_defaults.max_displacement_mm:g}"
        )
        self.torque_speed_guard = tk.StringVar(
            value=f"{torque_defaults.max_speed_mm_per_second:g}"
        )
        self.torque_preview = tk.StringVar(value="")
        self.torque_target_label = tk.StringVar()
        self.torque_displacement_label = tk.StringVar()
        self.torque_speed_label = tk.StringVar()

        self._position_unit_current = self.position_unit.get()
        self._torque_unit_current = self.torque_unit.get()
        self._torque_guard_unit_current = self.torque_guard_unit.get()

        self.live_torque = {
            axis: tk.StringVar(value=f"{self.config.axis_config[axis].name}: -- N·m")
            for axis in self.config.axes
        }
        self.torque_stream_status = tk.StringVar(value="采样未启动")

        self._build(axis_values)
        self._attach_previews()
        self._update_unit_labels()
        self._position_mode_changed()
        self._update_task_controls()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(PLOT_RENDER_MS, self._poll_ui)

    def _build(self, axis_values: list[str]) -> None:
        self.root.title("三轴平台控制与力矩调试 - ECI3428 / SV630N")
        self.root.geometry("1500x1000")
        self.root.minsize(1180, 850)

        style = ttk.Style(self.root)
        style.configure("Danger.TButton", foreground="#a00000")
        style.configure("Status.TLabel", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Torque.TLabel", font=("Consolas", 12, "bold"))

        connection = ttk.LabelFrame(self.root, text="控制器连接", padding=8)
        connection.pack(fill=tk.X, padx=10, pady=(10, 4))
        ttk.Label(connection, text="IP").pack(side=tk.LEFT)
        ttk.Entry(connection, textvariable=self.ip, width=17).pack(side=tk.LEFT, padx=5)
        ttk.Button(connection, text="连接并读取三轴", command=self._connect).pack(side=tk.LEFT, padx=3)
        ttk.Button(connection, text="安全断开", command=self._disconnect).pack(side=tk.LEFT, padx=3)
        ttk.Button(connection, text="刷新状态", command=lambda: self._refresh_axes(True)).pack(
            side=tk.LEFT, padx=3
        )
        ttk.Button(
            connection,
            text="三轴软件安全停止",
            style="Danger.TButton",
            command=self._software_stop_all,
        ).pack(side=tk.LEFT, padx=12)
        ttk.Label(connection, textvariable=self.connection_status, style="Status.TLabel").pack(
            side=tk.LEFT, padx=8
        )
        ttk.Label(connection, textvariable=self.operation_status).pack(side=tk.RIGHT, padx=8)

        chart_frame = ttk.LabelFrame(
            self.root,
            text="XYZ 实时遥测（50 Hz 采样 / 约 30 FPS Canvas 绘制 / 最近 10 s）",
            padding=6,
        )
        chart_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        cards = ttk.Frame(chart_frame)
        cards.pack(fill=tk.X)
        for axis in self.config.axes:
            ttk.Label(
                cards,
                textvariable=self.live_torque[axis],
                style="Torque.TLabel",
                foreground=AXIS_COLOURS[axis],
            ).pack(side=tk.LEFT, padx=(8, 28), pady=2)
        ttk.Label(cards, textvariable=self.torque_stream_status).pack(side=tk.RIGHT, padx=8)
        ttk.Button(
            cards,
            text="清空曲线",
            command=self._reset_telemetry_plots,
        ).pack(side=tk.RIGHT, padx=5)
        self.telemetry = TelemetryPlots(
            chart_frame,
            {axis: self.config.axis_config[axis].name for axis in self.config.axes},
            {
                axis: self._counts_per_mm(self.config.axis_config[axis])
                for axis in self.config.axes
            },
        )
        self.telemetry.pack(fill=tk.BOTH, expand=True)

        centre = ttk.Panedwindow(self.root, orient=tk.HORIZONTAL)
        centre.pack(fill=tk.BOTH, expand=True, padx=10, pady=4)
        status_frame = ttk.LabelFrame(centre, text="三轴状态", padding=5)
        controls = ttk.LabelFrame(centre, text="安全调试控制", padding=5)
        centre.add(status_frame, weight=3)
        centre.add(controls, weight=4)
        self._build_status(status_frame)

        notebook = ttk.Notebook(controls)
        notebook.pack(fill=tk.BOTH, expand=True)
        position_tab = ttk.Frame(notebook, padding=10)
        torque_tab = ttk.Frame(notebook, padding=10)
        notebook.add(position_tab, text="位置控制 CSP")
        notebook.add(torque_tab, text="恒力矩 CST")
        self._build_position_tab(position_tab, axis_values)
        self._build_torque_tab(torque_tab, axis_values)

        log_frame = ttk.LabelFrame(self.root, text="操作日志", padding=5)
        log_frame.pack(fill=tk.BOTH, padx=10, pady=(4, 10))
        self.log_text = tk.Text(log_frame, height=6, wrap=tk.WORD, state=tk.DISABLED)
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _build_status(self, parent: ttk.Frame) -> None:
        columns = ("axis", "mode", "enabled", "dpos", "mpos", "speed", "torque")
        self.axis_tree = ttk.Treeview(parent, columns=columns, show="headings", height=8)
        headings = {
            "axis": "轴",
            "mode": "ATYPE/模式",
            "enabled": "使能",
            "dpos": "DPOS counts / mm",
            "mpos": "MPOS counts / mm",
            "speed": "速度 counts/s / mm/s",
            "torque": "实际力矩 % / N·m",
        }
        widths = {"axis": 50, "mode": 85, "enabled": 55, "dpos": 145, "mpos": 145, "speed": 160, "torque": 135}
        for column in columns:
            self.axis_tree.heading(column, text=headings[column])
            self.axis_tree.column(column, width=widths[column], anchor=tk.CENTER)
        self.axis_tree.pack(fill=tk.BOTH, expand=True)

    def _build_position_tab(self, tab: ttk.Frame, axis_values: list[str]) -> None:
        axis = self._add_field(tab, 0, "轴", self.position_axis, tuple(axis_values))
        mode = self._add_field(tab, 1, "运动方式", self.position_mode, ("相对", "绝对"))
        unit = self._add_field(tab, 2, "控制单位", self.position_unit, ("mm", "counts"))
        self._add_field(tab, 3, self.position_value_label, self.position_value)
        self._add_field(tab, 4, self.position_speed_label, self.position_speed)
        self._add_field(tab, 5, self.position_acceleration_label, self.position_acceleration)
        self._add_field(tab, 6, self.position_deceleration_label, self.position_deceleration)
        self._add_field(tab, 7, "实际力矩保护（%）", self.position_torque_guard_percent)
        self._add_field(tab, 8, "到位保持（s）", self.position_hold_seconds)
        self.position_min_entry = self._add_field(
            tab, 9, self.position_min_label, self.position_min
        )
        self.position_max_entry = self._add_field(
            tab, 10, self.position_max_label, self.position_max
        )

        axis.bind("<<ComboboxSelected>>", self._position_axis_changed)
        mode.bind("<<ComboboxSelected>>", self._position_mode_changed)
        unit.bind("<<ComboboxSelected>>", self._position_unit_changed)
        ttk.Label(tab, textvariable=self.position_preview, foreground="#305a8d").grid(
            row=6, column=0, columnspan=4, sticky=tk.W, pady=(8, 4)
        )
        self.position_buttons = ttk.Frame(tab)
        self.position_buttons.grid(row=7, column=0, columnspan=4, sticky=tk.W, pady=4)
        self.position_negative_button = ttk.Button(
            self.position_buttons, command=lambda: self._start_position(-1)
        )
        self.position_negative_button.grid(row=0, column=0, padx=4)
        self.position_positive_button = ttk.Button(
            self.position_buttons, command=lambda: self._start_position(1)
        )
        self.position_positive_button.grid(row=0, column=1, padx=4)
        self.position_absolute_button = ttk.Button(
            self.position_buttons,
            text="执行绝对位置运动",
            command=lambda: self._start_position(None),
        )
        self.position_absolute_button.grid(row=0, column=0, columnspan=2, padx=4)
        self.position_stop_button = ttk.Button(
            self.position_buttons,
            text="停止位置任务",
            style="Danger.TButton",
            command=self._stop_position,
        )
        self.position_stop_button.grid(row=0, column=2, padx=4)

        safety = ttk.Frame(tab)
        safety.grid(row=8, column=0, columnspan=4, sticky=tk.W, pady=(5, 2))
        ttk.Checkbutton(
            safety,
            text="解锁位置控制：已确认急停、硬限位、轴映射、行程和机械防护",
            variable=self.position_armed,
        ).pack(side=tk.LEFT)
        self.position_coordinate_check = ttk.Checkbutton(
            safety,
            text="绝对模式：已确认当前坐标基准及软件最小/最大边界",
            variable=self.position_coordinates_confirmed,
        )
        self.position_coordinate_check.pack(side=tk.LEFT, padx=(14, 0))
        ttk.Label(
            tab,
            text=(
                "相对模式不使用绝对软边界；绝对模式的目标和边界基于控制器 DPOS，"
                "不是硬限位或机械零点。任务会在预检时读取最新 DPOS，再计算实际位移。"
                "单次位移仍受 100000 counts（50 mm）保护。"
            ),
            foreground="#805000",
            wraplength=700,
        ).grid(row=9, column=0, columnspan=4, sticky=tk.W, pady=(8, 0))

    def _build_torque_tab(self, tab: ttk.Frame, axis_values: list[str]) -> None:
        axis = self._add_field(tab, 0, "轴", self.torque_axis, tuple(axis_values))
        direction = self._add_field(tab, 1, "输出方向", self.torque_direction, ("+", "-"))
        unit = self._add_field(tab, 2, "目标单位", self.torque_unit, ("%", "N·m"))
        self._add_field(tab, 3, self.torque_target_label, self.torque_target)
        self._add_field(tab, 4, "实际力矩保护（%）", self.torque_actual_guard_percent)
        self._add_field(tab, 5, "S 曲线最大升矩（%/s）", self.torque_ramp_percent_s)
        self._add_field(tab, 6, "目标保持时间（s）", self.torque_hold_seconds)
        self._add_field(tab, 7, "正常卸矩速率（%/s）", self.torque_fall_percent_s)
        guard_unit = self._add_field(
            tab, 8, "位移/速度保护单位", self.torque_guard_unit, ("mm", "counts")
        )
        self._add_field(
            tab, 9, self.torque_displacement_label, self.torque_displacement_guard
        )
        self._add_field(tab, 10, self.torque_speed_label, self.torque_speed_guard)

        axis.bind("<<ComboboxSelected>>", self._torque_axis_changed)
        direction.bind("<<ComboboxSelected>>", self._torque_direction_changed)
        unit.bind("<<ComboboxSelected>>", self._torque_unit_changed)
        guard_unit.bind("<<ComboboxSelected>>", self._torque_guard_unit_changed)
        ttk.Label(tab, textvariable=self.torque_preview, foreground="#7a3fb0").grid(
            row=6, column=0, columnspan=4, sticky=tk.W, pady=(8, 4)
        )
        buttons = ttk.Frame(tab)
        buttons.grid(row=7, column=0, columnspan=4, sticky=tk.W, pady=4)
        self.torque_start_button = ttk.Button(
            buttons, text="启动恒力矩任务", command=self._start_torque
        )
        self.torque_start_button.pack(
            side=tk.LEFT, padx=4
        )
        ttk.Button(
            buttons, text="力矩归零并停止", style="Danger.TButton", command=self._stop_torque
        ).pack(side=tk.LEFT, padx=4)
        ttk.Checkbutton(
            tab,
            text="解锁力矩控制：已确认急停、力矩/速度/位移保护、机械支撑和人员撤离",
            variable=self.torque_armed,
        ).grid(row=8, column=0, columnspan=4, sticky=tk.W, pady=(5, 2))
        ttk.Label(
            tab,
            text=(
                "1.27 N·m 为电机额定转矩；百分比与 N·m 可互换。最大速度是同时用于"
                "PC 反馈守护和 SV630N 驱动器限速的物理输入；程序自动换算 0x607F 与"
                "0x2007:14/15。通过 1% 命令链探测后，力矩按平滑 S 曲线上升；只有目标"
                "DAC 与 0x6071 确认到达后才开始保持计时，保持期间命令恒定，正常结束时"
                "平滑卸矩。该模式不是末端恒力闭环；未接触时仍可能持续加速。"
                "Z 轴启动时仍会确认重力风险。"
            ),
            foreground="#805000",
            wraplength=700,
        ).grid(row=9, column=0, columnspan=4, sticky=tk.W, pady=(8, 0))

    @staticmethod
    def _add_field(
        parent: ttk.Frame,
        index: int,
        label: str | tk.StringVar,
        variable: tk.StringVar,
        choices: tuple[str, ...] | None = None,
    ) -> ttk.Widget:
        row = (index // 4) * 2
        column = index % 4
        label_options = {"textvariable": label} if isinstance(label, tk.StringVar) else {"text": label}
        ttk.Label(parent, **label_options).grid(row=row, column=column, padx=4, sticky=tk.W)
        if choices is None:
            widget: ttk.Widget = ttk.Entry(parent, textvariable=variable, width=20)
        else:
            widget = ttk.Combobox(
                parent, textvariable=variable, values=choices, state="readonly", width=18
            )
        widget.grid(row=row + 1, column=column, padx=4, pady=(0, 7), sticky=tk.W)
        return widget

    def _attach_previews(self) -> None:
        for variable in (
            self.position_axis,
            self.position_unit,
            self.position_value,
            self.position_speed,
            self.position_acceleration,
            self.position_deceleration,
        ):
            variable.trace_add("write", lambda *_args: self._update_position_preview())
        for variable in (
            self.torque_axis,
            self.torque_direction,
            self.torque_unit,
            self.torque_target,
            self.torque_guard_unit,
            self.torque_speed_guard,
        ):
            variable.trace_add("write", lambda *_args: self._update_torque_preview())
        self._update_position_preview()
        self._update_torque_preview()

    def _position_unit_changed(self, _event: object | None = None) -> None:
        new_unit = self.position_unit.get()
        old_unit = self._position_unit_current
        if new_unit == old_unit:
            return
        variables = (
            self.position_value,
            self.position_speed,
            self.position_acceleration,
            self.position_deceleration,
            self.position_min,
            self.position_max,
        )
        try:
            cpm = self._counts_per_mm(self._axis_config(self.position_axis))
            converted = convert_linear_texts(
                (variable.get() for variable in variables), old_unit, new_unit, cpm
            )
        except Exception as exc:
            self.position_unit.set(old_unit)
            self._report_error("无法切换位置单位", exc)
            return
        for variable, value in zip(variables, converted, strict=True):
            variable.set(value)
        self._position_unit_current = new_unit
        self._update_unit_labels()
        self._log(f"位置输入已从 {old_unit} 同步换算为 {new_unit}")

    def _torque_unit_changed(self, _event: object | None = None) -> None:
        new_unit = self.torque_unit.get()
        old_unit = self._torque_unit_current
        if new_unit == old_unit:
            return
        try:
            rating = self._rated_torque(self._axis_config(self.torque_axis))
            converted = convert_torque_text(
                self.torque_target.get(), old_unit, new_unit, rating
            )
        except Exception as exc:
            self.torque_unit.set(old_unit)
            self._report_error("无法切换力矩单位", exc)
            return
        self.torque_target.set(converted)
        self._torque_unit_current = new_unit
        self._update_unit_labels()
        self._log(f"目标力矩已从 {old_unit} 同步换算为 {new_unit}")

    def _torque_guard_unit_changed(self, _event: object | None = None) -> None:
        new_unit = self.torque_guard_unit.get()
        old_unit = self._torque_guard_unit_current
        if new_unit == old_unit:
            return
        variables = (
            self.torque_displacement_guard,
            self.torque_speed_guard,
        )
        try:
            cpm = self._counts_per_mm(self._axis_config(self.torque_axis))
            converted = convert_linear_texts(
                (variable.get() for variable in variables), old_unit, new_unit, cpm
            )
        except Exception as exc:
            self.torque_guard_unit.set(old_unit)
            self._report_error("无法切换力矩保护单位", exc)
            return
        for variable, value in zip(variables, converted, strict=True):
            variable.set(value)
        self._torque_guard_unit_current = new_unit
        self._update_unit_labels()
        self._log(f"力矩位移/速度保护已从 {old_unit} 同步换算为 {new_unit}")

    def _update_unit_labels(self) -> None:
        position_unit = self.position_unit.get()
        quantity = "相对步幅" if self.position_mode.get() == "相对" else "绝对目标位置"
        self.position_value_label.set(f"{quantity}（{position_unit}）")
        self.position_speed_label.set(f"速度（{position_unit}/s）")
        self.position_acceleration_label.set(f"加速度（{position_unit}/s²）")
        self.position_deceleration_label.set(f"减速度（{position_unit}/s²）")
        self.position_min_label.set(f"绝对软件最小位置（{position_unit}）")
        self.position_max_label.set(f"绝对软件最大位置（{position_unit}）")
        self.torque_target_label.set(f"目标力矩幅值（{self.torque_unit.get()}）")
        guard_unit = self.torque_guard_unit.get()
        self.torque_displacement_label.set(f"最大位移（{guard_unit}）")
        self.torque_speed_label.set(f"最大速度（{guard_unit}/s）")

    def _position_axis_changed(self, _event: object | None = None) -> None:
        self.position_armed.set(False)
        self.position_coordinates_confirmed.set(False)
        config = self._axis_config(self.position_axis)
        self.position_negative_button.configure(text=f"执行 {config.direction_label(-1)} 步进")
        self.position_positive_button.configure(text=f"执行 {config.direction_label(1)} 步进")
        self._update_position_preview()

    def _torque_axis_changed(self, _event: object | None = None) -> None:
        self.torque_armed.set(False)
        self._update_torque_preview()

    def _torque_direction_changed(self, _event: object | None = None) -> None:
        self.torque_armed.set(False)
        self._update_torque_preview()

    def _position_mode_changed(self, _event: object | None = None) -> None:
        absolute = self.position_mode.get() == "绝对"
        self.position_armed.set(False)
        self.position_coordinates_confirmed.set(False)
        state = tk.NORMAL if absolute else tk.DISABLED
        self.position_min_entry.configure(state=state)
        self.position_max_entry.configure(state=state)
        if absolute:
            self.position_negative_button.grid_remove()
            self.position_positive_button.grid_remove()
            self.position_absolute_button.grid()
            self.position_coordinate_check.pack(side=tk.LEFT, padx=(14, 0))
        else:
            self.position_absolute_button.grid_remove()
            self.position_negative_button.grid()
            self.position_positive_button.grid()
            self.position_coordinate_check.pack_forget()
        self._update_unit_labels()
        self._position_axis_changed()
        self._update_task_controls()

    def _update_position_preview(self) -> None:
        try:
            config = self._axis_config(self.position_axis)
            value = self._float(self.position_value, "位置")
            speed = self._float(self.position_speed, "速度")
            acceleration = self._float(self.position_acceleration, "加速度")
            if self.position_unit.get() == "mm":
                counts = mm_to_counts(value, self._counts_per_mm(config))
                counts_s = mm_to_counts(speed, self._counts_per_mm(config))
                counts_s2 = mm_to_counts(acceleration, self._counts_per_mm(config))
                self.position_preview.set(
                    f"换算：{value:g} mm = {counts:g} counts；{speed:g} mm/s = "
                    f"{counts_s:g} counts/s；{acceleration:g} mm/s² = {counts_s2:g} counts/s²"
                )
            else:
                millimetres = counts_to_mm(value, self._counts_per_mm(config))
                mm_s = counts_to_mm(speed, self._counts_per_mm(config))
                mm_s2 = counts_to_mm(acceleration, self._counts_per_mm(config))
                self.position_preview.set(
                    f"换算：{value:g} counts = {millimetres:g} mm；{speed:g} counts/s = "
                    f"{mm_s:g} mm/s；{acceleration:g} counts/s² = {mm_s2:g} mm/s²"
                )
        except Exception:
            self.position_preview.set("请输入有效位置和速度")

    def _update_torque_preview(self) -> None:
        try:
            config = self._axis_config(self.torque_axis)
            rating = self._rated_torque(config)
            value = self._float(self.torque_target, "目标力矩")
            if value <= 0:
                raise ValueError("目标力矩幅值必须为正数")
            if self.torque_unit.get() == "%":
                per_mille = torque_percent_to_per_mille(value)
            else:
                per_mille = torque_nm_to_per_mille(value, rating)
            if self.torque_direction.get() == "-":
                per_mille = -per_mille
            speed = self._float(self.torque_speed_guard, "最大速度")
            if self.torque_guard_unit.get() == "mm":
                speed = mm_to_counts(speed, self._counts_per_mm(config))
            command_counts_per_revolution = self._command_counts_per_motor_revolution(config)
            rpm = motor_rpm_from_command_speed(speed, command_counts_per_revolution)
            raw = sv630n_profile_velocity_raw_from_command_speed(
                speed, command_counts_per_revolution
            )
            self.torque_preview.set(
                f"目标换算：{per_mille}‰ = {torque_per_mille_to_percent(per_mille):g}% = "
                f"{torque_per_mille_to_nm(per_mille, rating):.5f} N·m；"
                f"方向 {config.direction_label(1 if per_mille > 0 else -1)}；"
                f"硬限速 {max(1, math.floor(rpm + 1e-12))} rpm，0x607F={raw}"
            )
        except Exception:
            self.torque_preview.set("请输入有效目标力矩和最大速度")

    def _connect(self) -> None:
        try:
            self._lock_control_panels()
            self._stop_sampler()
            self.connection_status.set("正在连接控制器")
            self.root.update_idletasks()
            info = self.controller.connect(self.ip.get().strip())
            report = ensure_ethercat_ready(
                self.controller,
                self.config.ethercat,
                self.config.axes,
                progress=self._connection_progress,
            )
            bus = self.controller.read_bus_state(
                slot=self.config.ethercat.slot,
                expected_nodes=self.config.ethercat.expected_node_count,
            )
            if bus.node_count != self.config.ethercat.expected_node_count:
                raise SafetyError(
                    f"应发现 {self.config.ethercat.expected_node_count} 个 EtherCAT 节点，"
                    f"实际为 {bus.node_count}"
                )
            bad = [
                node.node
                for node in bus.nodes[: self.config.ethercat.expected_node_count]
                if not node.exists or node.communication_error or node.node_error or node.read_error
            ]
            if bad:
                raise SafetyError(f"EtherCAT 节点状态异常：{bad}")
            axes = self.controller.read_axes(self.config.axes)
            invalid_axes = [
                state.axis
                for state in axes
                if state.axis_type not in (65, 66, 67)
                or state.axis_address != state.axis + 1
                or state.drive_profile != 30
            ]
            if invalid_axes:
                raise SafetyError(f"轴映射/DRIVE_PROFILE 与固定配置不一致：{invalid_axes}")
            for axis in self.config.axes:
                parameters = self.controller.read_axis_motion_parameters(axis)
                if not math.isclose(parameters.units, 1.0, rel_tol=0.0, abs_tol=1e-6):
                    raise SafetyError(f"轴 {axis} UNITS 应为 1，实际为 {parameters.units:g}")
            self.connection_status.set(f"已连接 {info.model} / {info.firmware}")
            self._log(
                f"连接成功：{info.model}，固件 {info.firmware}，ID {info.controller_id}；"
                f"三节点正常；总线={'已就绪，零写入' if report.already_ready else '自动初始化完成'}"
            )
            ratings = {
                axis: self.config.axis_config[axis].rated_torque_nm for axis in self.config.axes
            }
            self.sampler = TorqueSampler(
                self.controller,
                self.config.axes,
                ratings,
                interval_seconds=PLOT_SAMPLE_SECONDS,
            )
            self.telemetry.clear()
            self._last_sampler_error = ""
            self._last_sampler_error_time = 0.0
            self.sampler.start()
            self._sampler_started_time = time.monotonic()
            self._last_good_torque_frame_time = 0.0
            self.torque_stream_status.set("等待第一帧遥测数据")
            self.telemetry.set_status("等待第一帧遥测数据")
            self._refresh_axes(True)
        except Exception as exc:
            self.connection_status.set("连接失败")
            self._lock_control_panels()
            self._stop_sampler()
            self.controller.disconnect()
            self._report_error("连接失败", exc)

    def _connection_progress(self, message: str) -> None:
        self.connection_status.set(message)
        self._log("连接流程：" + message)
        self.root.update_idletasks()

    def _disconnect(self) -> None:
        try:
            self._lock_control_panels()
            self._stop_tasks(wait=True)
            self._stop_sampler()
            if self.controller.connected:
                errors = force_safe_stop(self.controller, self.config.axes)
                if errors:
                    self._log("断开前安全停止警告：" + "；".join(errors))
            self.controller.disconnect()
            self.connection_status.set("未连接")
            self.operation_status.set("就绪")
            self._log("已安全断开控制器")
        except Exception as exc:
            self._report_error("断开失败", exc)

    def _start_position(self, direction: int | None) -> None:
        if not self._require_position_unlock() or not self._require_idle_tasks():
            return
        try:
            self._require_connected()
            axis = self._selected_axis(self.position_axis)
            config = self.config.axis_config[axis]
            cpm = self._counts_per_mm(config)
            unit = self.position_unit.get()
            value = self._float(self.position_value, "距离/位置")
            speed = self._float(self.position_speed, "速度")
            acceleration = self._float(self.position_acceleration, "加速度")
            deceleration = self._float(self.position_deceleration, "减速度")
            if unit == "mm":
                value, speed = mm_to_counts(value, cpm), mm_to_counts(speed, cpm)
                acceleration, deceleration = (
                    mm_to_counts(acceleration, cpm),
                    mm_to_counts(deceleration, cpm),
                )
            torque_guard = torque_percent_to_per_mille(
                self._float(self.position_torque_guard_percent, "力矩保护")
            )
            hold_seconds = self._float(self.position_hold_seconds, "到位保持时间")
            common = dict(
                axis=axis,
                speed=speed,
                acceleration=acceleration,
                deceleration=deceleration,
                torque_limit_per_mille=torque_guard,
                hold_seconds=hold_seconds,
            )
            if self.position_mode.get() == "相对":
                if direction not in (-1, 1):
                    raise ValueError("相对模式必须明确选择正向或负向")
                if value <= 0:
                    raise ValueError("相对步幅必须输入正数，方向由正/负按钮选择")
                distance = direction * value
                request = JogRequest(distance=distance, **common)
                direction_label = config.direction_label(direction)
                confirmation = (
                    f"轴：{axis} - {config.name}\n"
                    f"方向：{direction_label}\n"
                    f"步幅：{abs(distance):g} counts = {abs(counts_to_mm(distance, cpm)):g} mm\n"
                    f"速度：{speed:g} counts/s = {counts_to_mm(speed, cpm):g} mm/s\n"
                    f"加/减速度：{acceleration:g} / {deceleration:g} counts/s²\n"
                    f"目标：预检时最新 DPOS {direction_label} {abs(distance):g} counts\n"
                    f"实际力矩保护：{torque_guard / 10:g}%\n"
                    f"到位保持：{hold_seconds:g} s\n\n"
                    "确认机构周围无人、急停可用后继续。"
                )
                log_description = (
                    f"{direction_label} Δ={distance:g} counts "
                    f"({counts_to_mm(distance, cpm):g} mm)"
                )
            else:
                if direction is not None:
                    raise ValueError("绝对模式不使用方向按钮")
                if not self.position_coordinates_confirmed.get():
                    raise SafetyError("绝对模式必须确认当前坐标基准和软件边界")
                low = self._float(self.position_min, "绝对软件最小位置")
                high = self._float(self.position_max, "绝对软件最大位置")
                if unit == "mm":
                    low, high = mm_to_counts(low, cpm), mm_to_counts(high, cpm)
                if low >= high:
                    raise ValueError("软件最小位置必须小于最大位置")
                request = JogRequest(
                    target_position=value,
                    soft_limit_min=low,
                    soft_limit_max=high,
                    **common,
                )
                confirmation = (
                    f"轴：{axis} - {config.name}\n"
                    f"绝对目标：{value:g} counts = {counts_to_mm(value, cpm):g} mm\n"
                    f"软件边界：[{low:g}, {high:g}] counts\n"
                    f"速度：{speed:g} counts/s = {counts_to_mm(speed, cpm):g} mm/s\n"
                    f"加/减速度：{acceleration:g} / {deceleration:g} counts/s²\n"
                    f"实际力矩保护：{torque_guard / 10:g}%\n"
                    f"到位保持：{hold_seconds:g} s\n\n"
                    "实际位移将在任务预检读取最新 DPOS 后计算。当前坐标不是机械零点。\n"
                    "确认坐标基准、软件边界、机构周围无人且急停可用后继续。"
                )
                log_description = f"绝对目标={value:g} counts，边界=[{low:g}, {high:g}]"

            confirmed = messagebox.askyesno(
                "确认安全位置运动", confirmation, icon=messagebox.WARNING, parent=self.root
            )
            if not confirmed:
                self._log("用户取消了位置任务")
                return
            self.jog_task = GuardedJogTask(
                self.controller,
                request,
                on_sample=lambda sample: self.events.put(("jog_sample", sample)),
                on_finished=lambda result: self.events.put(("jog_finished", result)),
            )
            self._update_task_controls()
            self.jog_task.start()
            self.operation_status.set(f"轴 {axis} 位置任务运行中")
            self._log(f"启动轴 {axis}/{config.name} 位置任务：{log_description}")
        except Exception as exc:
            self.jog_task = None
            self._update_task_controls()
            self._report_error("启动位置任务失败", exc)

    def _stop_position(self) -> None:
        if self.jog_task is not None and self.jog_task.running:
            self.jog_task.stop()
            self.operation_status.set("正在停止位置任务")
            self._log("已请求停止位置任务")

    def _start_torque(self) -> None:
        if not self._require_torque_unlock() or not self._require_idle_tasks():
            return
        try:
            self._require_connected()
            axis = self._selected_axis(self.torque_axis)
            config = self.config.axis_config[axis]
            rating = self._rated_torque(config)
            target_value = self._float(self.torque_target, "目标力矩幅值")
            if target_value <= 0:
                raise ValueError("目标力矩幅值必须为正数，输出正负方向请使用“输出方向”")
            if self.torque_unit.get() == "%":
                target_per_mille = torque_percent_to_per_mille(target_value)
            else:
                target_per_mille = torque_nm_to_per_mille(target_value, rating)
            direction_sign = 1 if self.torque_direction.get() == "+" else -1
            target_per_mille = direction_sign * abs(target_per_mille)
            max_actual = torque_percent_to_per_mille(
                self._float(self.torque_actual_guard_percent, "实际力矩保护")
            )
            cpm = self._counts_per_mm(config)
            displacement = self._float(self.torque_displacement_guard, "最大位移")
            speed = self._float(self.torque_speed_guard, "最大速度")
            if self.torque_guard_unit.get() == "mm":
                displacement, speed = (
                    mm_to_counts(displacement, cpm),
                    mm_to_counts(speed, cpm),
                )
            allow_vertical = False
            if axis == 2:
                allow_vertical = messagebox.askyesno(
                    "确认 Z 轴力矩模式",
                    "Z 轴受重力影响。软件不保证断电、防坠或抱闸控制。\n\n"
                    "确认机械支撑、防坠、急停和人员撤离均已完成，并继续？",
                    icon=messagebox.WARNING,
                    parent=self.root,
                )
                if not allow_vertical:
                    self._log("用户取消了 Z 轴力矩任务")
                    return
            request = TorqueTestRequest(
                axis=axis,
                target_per_mille=target_per_mille,
                max_actual_per_mille=max_actual,
                command_counts_per_motor_revolution=(
                    self._command_counts_per_motor_revolution(config)
                ),
                hold_seconds=self._float(self.torque_hold_seconds, "目标保持时间"),
                ramp_per_mille_per_second=torque_percent_to_per_mille(
                    self._float(self.torque_ramp_percent_s, "S 曲线最大升矩速率")
                ),
                torque_fall_per_mille_per_second=torque_percent_to_per_mille(
                    self._float(self.torque_fall_percent_s, "卸矩速率")
                ),
                max_displacement_counts=displacement,
                max_feedback_speed_counts_s=speed,
                rated_torque_nm=rating,
                allow_vertical_axis=allow_vertical,
            )
            direction_label = config.direction_label(direction_sign)
            confirmed = messagebox.askyesno(
                "确认恒力矩 CST 输出",
                (
                    f"轴：{axis} - {config.name}\n"
                    f"方向：{direction_label}\n"
                    f"目标：{request.target_percent:+g}% = "
                    f"{request.target_newton_metre:+.5f} N·m\n"
                    f"目标保持：{request.hold_seconds:g} s（到达并确认目标后开始计时）\n"
                    f"最大位移：{counts_to_mm(request.max_displacement_counts, cpm):g} mm\n"
                    f"最大速度：{counts_to_mm(request.max_feedback_speed_counts_s, cpm):g} mm/s\n"
                    f"实际力矩保护：{request.max_actual_per_mille / 10:g}%\n\n"
                    "保持期间输出的是恒定电机转矩命令，不是力传感器恒力闭环。"
                    "确认末端弹簧、行程、急停和人员撤离后继续。"
                ),
                icon=messagebox.WARNING,
                parent=self.root,
            )
            if not confirmed:
                self._log("用户取消了恒力矩任务")
                return
            self.torque_task = TorqueTestTask(
                self.controller,
                request,
                on_sample=lambda sample: self.events.put(("torque_sample", sample)),
                on_finished=lambda result: self.events.put(("torque_finished", result)),
            )
            self._update_task_controls()
            self.torque_task.start()
            self.operation_status.set(f"轴 {axis} 恒力矩任务运行中")
            self._log(
                f"启动轴 {axis}/{config.name} 恒力矩任务：{request.target_percent:+g}% = "
                f"{request.target_newton_metre:.5f} N·m，力矩保护 {max_actual / 10:g}%，"
                f"目标保持 {request.hold_seconds:g}s，"
                f"位移保护 {counts_to_mm(request.max_displacement_counts, cpm):g} mm，"
                f"硬限速 {request.internal_speed_limit_rpm} rpm / "
                f"0x607F={request.max_profile_velocity_raw}"
            )
        except Exception as exc:
            self.torque_task = None
            self._update_task_controls()
            self._report_error("启动力矩任务失败", exc)

    def _stop_torque(self) -> None:
        if self.torque_task is not None and self.torque_task.running:
            self.torque_task.stop()
            self.operation_status.set("正在清零并停止力矩任务")
            self._log("已请求恒力矩任务立即清零并清理")
            return
        if self.controller.connected:
            self._software_stop_all()

    def _software_stop_all(self) -> None:
        if not self.controller.connected:
            return
        self._stop_tasks(wait=False)
        errors = force_safe_stop(self.controller, self.config.axes)
        if errors:
            self._log("软件安全停止存在错误：" + "；".join(errors))
            messagebox.showwarning("安全停止未完全成功", "\n".join(errors), parent=self.root)
        else:
            self._log("三轴已请求力矩归零、CANCEL(2)、去使能和 WDOG=0")
        self.operation_status.set("已执行软件安全停止")

    def _refresh_axes(self, report_errors: bool) -> None:
        if not self.controller.connected or self._task_active():
            return
        for axis in self.config.axes:
            try:
                config = self.config.axis_config[axis]
                state = self.controller.read_axis(axis, config.rated_torque_nm)
                self._upsert_axis_state(state)
            except Exception as exc:
                if report_errors:
                    self._report_error(f"读取轴 {axis} 失败", exc)

    def _upsert_axis_state(self, state: AxisState) -> None:
        axis = state.axis
        config = self.config.axis_config[axis]
        cpm = self._counts_per_mm(config)
        torque_text = "--"
        if state.torque is not None:
            nm = state.torque.newton_metre
            if nm is None:
                nm = torque_per_mille_to_nm(
                    state.torque.per_mille, self._rated_torque(config)
                )
            torque_text = f"{state.torque.percent:+.1f}% / {nm:+.4f} N·m"
        values = (
            f"{config.name}({axis})",
            f"{state.axis_type}/{state.drive_profile}",
            "是" if state.enabled else "否",
            f"{state.command_position:.0f} / {counts_to_mm(state.command_position, cpm):.4f}",
            f"{state.feedback_position:.0f} / {counts_to_mm(state.feedback_position, cpm):.4f}",
            f"{state.feedback_speed:.1f} / {counts_to_mm(state.feedback_speed, cpm):.4f}",
            torque_text,
        )
        iid = str(axis)
        if self.axis_tree.exists(iid):
            self.axis_tree.item(iid, values=values)
        else:
            self.axis_tree.insert("", tk.END, iid=iid, values=values)

    def _poll_ui(self) -> None:
        self._drain_events()
        self._drain_sampler()
        self.telemetry.redraw()
        now = time.monotonic()
        if self.controller.connected and not self._task_active() and now >= self._next_status_refresh:
            self._refresh_axes(False)
            self._next_status_refresh = now + self.config.poll_interval_ms / 1000.0
        if (
            self.sampler is not None
            and self.sampler.running
            and self._last_good_torque_frame_time == 0.0
            and now - self._sampler_started_time > 1.0
        ):
            self.torque_stream_status.set("采样线程运行，但尚无有效数据")
            self.telemetry.set_status("尚无有效数据，请查看操作日志", error=True)
        self.root.after(PLOT_RENDER_MS, self._poll_ui)

    def _drain_events(self) -> None:
        while True:
            try:
                kind, payload = self.events.get_nowait()
            except Empty:
                return
            if kind == "jog_sample":
                self._upsert_axis_state(payload.axis_state)
                self._show_task_drive_torque(
                    payload.axis_state.axis,
                    payload.drive_state.actual_torque_per_mille,
                )
                self.operation_status.set(
                    f"位置：{payload.phase}，0x6077 力矩峰值 "
                    f"{payload.max_abs_torque_per_mille / 10:.1f}%"
                )
            elif kind == "torque_sample":
                self._show_task_drive_torque(
                    payload.axis_state.axis,
                    payload.drive_state.actual_torque_per_mille,
                )
                dac = self._format_per_mille(payload.controller_dac_per_mille)
                target = self._format_per_mille(payload.drive_target_per_mille)
                actual = self._format_per_mille(payload.drive_state.actual_torque_per_mille)
                fast = self._format_per_mille(payload.fast_actual_per_mille)
                hold = ""
                if payload.target_reached:
                    hold = (
                        f" | 保持 {payload.hold_elapsed_seconds:.2f}s"
                        if payload.hold_remaining_seconds is None
                        else (
                            f" | 保持 {payload.hold_elapsed_seconds:.2f}s，"
                            f"剩余 {payload.hold_remaining_seconds:.2f}s"
                        )
                    )
                detail = f" | {payload.message}" if payload.message else ""
                self.operation_status.set(
                    f"力矩：{payload.phase} | 命令 {payload.commanded_per_mille:+d}‰ | "
                    f"DAC {dac} | 0x6071 {target} | 0x6077 {actual} | 快速API {fast}"
                    f"{hold}{detail}"
                )
            elif kind == "jog_finished":
                self._finish_jog(payload)
            elif kind == "torque_finished":
                self._finish_torque(payload)

    def _drain_sampler(self) -> None:
        if self.sampler is None:
            return
        for frame in self.sampler.drain():
            if frame.error:
                now = time.monotonic()
                if frame.error != self._last_sampler_error or now - self._last_sampler_error_time > 5.0:
                    self._log("实时遥测采样：" + frame.error)
                    self._last_sampler_error = frame.error
                    self._last_sampler_error_time = now
                active_axis = self._active_task_axis()
                if active_axis is None:
                    failure_text = "遥测读取失败：" + frame.error
                else:
                    axis_name = self.config.axis_config[active_axis].name
                    failure_text = (
                        f"遥测读取失败；任务轴 {axis_name} 的力矩仍由 0x6077 更新："
                        + frame.error
                    )
                self.torque_stream_status.set(failure_text)
                self.telemetry.set_status(failure_text, error=True)
                for axis in self.config.axes:
                    if axis == active_axis:
                        continue
                    config = self.config.axis_config[axis]
                    self.live_torque[axis].set(f"{config.name}: 读取失败")
                continue
            active_axis = self._active_task_axis()
            excluded = set() if active_axis is None else {active_axis}
            self.telemetry.add_frame(frame, exclude_torque_axes=excluded)
            self._last_good_torque_frame_time = time.monotonic()
            stream_text = (
                f"采样正常 #{frame.sequence} | 读取 {frame.read_duration_seconds * 1000:.1f} ms"
            )
            if active_axis is not None:
                axis_name = self.config.axis_config[active_axis].name
                stream_text += f" | 任务轴 {axis_name}=0x6077，其余=GetDriveTorque"
            self.torque_stream_status.set(stream_text)
            self.telemetry.set_status(stream_text)
            for axis, reading in frame.readings.items():
                if axis == active_axis:
                    continue
                config = self.config.axis_config[axis]
                if reading.newton_metre is None:
                    self.live_torque[axis].set(
                        f"{config.name}: {reading.per_mille:+d}‰（缺少额定转矩，无法换算 N·m）"
                    )
                else:
                    self.live_torque[axis].set(
                        f"{config.name}: {reading.newton_metre:+.5f} N·m  "
                        f"({reading.percent:+.1f}%, {reading.per_mille:+d}‰)"
                    )

    def _finish_jog(self, result: GuardedJogResult) -> None:
        if result.succeeded:
            movement_text = ""
            if result.before_axis is not None and result.movement_axis is not None:
                delta = (
                    result.movement_axis.feedback_position - result.before_axis.feedback_position
                )
                cpm = self._counts_per_mm(self.config.axis_config[result.request.axis])
                movement_text = (
                    f"，反馈位移 {delta:g} counts ({counts_to_mm(delta, cpm):g} mm)"
                )
            message = (
                f"位置任务完成，用时 {result.elapsed_seconds:.2f}s，"
                f"力矩峰值 {result.max_abs_torque_per_mille / 10:.1f}%{movement_text}"
            )
        else:
            message = "位置任务停止/失败：" + (result.failure or "未知原因")
            if result.cleanup_errors:
                message += "；清理错误：" + "；".join(result.cleanup_errors)
        self._log(message)
        self.operation_status.set(message)
        self.jog_task = None
        self._update_task_controls()
        self._refresh_axes(False)

    def _finish_torque(self, result: TorqueTestResult) -> None:
        if result.succeeded:
            dac = self._format_per_mille(result.target_controller_dac_per_mille)
            target = self._format_per_mille(result.target_drive_target_per_mille)
            message = (
                f"恒力矩任务完成并恢复 CSP，用时 {result.elapsed_seconds:.2f}s，"
                f"任务限速 {result.request.internal_speed_limit_rpm} rpm / "
                f"0x607F={result.request.max_profile_velocity_raw}；"
                f"目标命令链路已验证：DAC={dac}、0x6071={target}；"
                f"目标保持 {result.hold_elapsed_seconds:.2f}s，正常平滑卸矩完成；"
                f"0x6077 峰值 {result.max_abs_actual_per_mille / 10:.1f}%，"
                f"GetDriveTorque 峰值 {result.max_abs_fast_actual_per_mille / 10:.1f}%"
            )
        else:
            message = "恒力矩任务停止/失败：" + (result.failure or "未知原因")
            if result.cleanup_errors:
                message += "；清理错误：" + "；".join(result.cleanup_errors)
        self._log(message)
        self.operation_status.set(message)
        self.torque_task = None
        self._update_task_controls()
        self._refresh_axes(False)

    def _show_task_drive_torque(self, axis: int, per_mille: int | None) -> None:
        if per_mille is None:
            return
        config = self.config.axis_config[axis]
        rating = self._rated_torque(config)
        newton_metre = torque_per_mille_to_nm(per_mille, rating)
        self.telemetry.add_torque_sample(axis, time.monotonic(), newton_metre)
        self.live_torque[axis].set(
            f"{config.name}: {newton_metre:+.5f} N·m  "
            f"({per_mille / 10:+.1f}%, {per_mille:+d}‰，来源 0x6077)"
        )

    def _active_task_axis(self) -> int | None:
        if self.jog_task is not None:
            return self.jog_task.request.axis
        if self.torque_task is not None:
            return self.torque_task.request.axis
        return None

    @staticmethod
    def _format_per_mille(value: float | int | None) -> str:
        if value is None:
            return "--"
        number = float(value)
        return f"{number:+.1f}‰" if not number.is_integer() else f"{int(number):+d}‰"

    def _stop_tasks(self, *, wait: bool) -> None:
        tasks = [task for task in (self.jog_task, self.torque_task) if task is not None]
        for task in tasks:
            task.stop()
        if wait:
            for task in tasks:
                task.join(3.0)

    def _stop_sampler(self) -> None:
        if self.sampler is not None:
            self.sampler.stop()
            self.sampler.join(1.0)
            self.sampler = None
        self._sampler_started_time = 0.0
        self._last_good_torque_frame_time = 0.0
        self.torque_stream_status.set("采样未启动")
        if hasattr(self, "telemetry"):
            self.telemetry.clear()
            self.telemetry.set_status("采样未启动")

    def _reset_telemetry_plots(self, *, log: bool = True) -> None:
        self.telemetry.clear()
        if self.sampler is not None and self.sampler.running:
            text = "曲线已清空；位置仍按编码器绝对 MPOS 绘制"
        else:
            text = "采样未启动"
        self.telemetry.set_status(text)
        if log:
            self._log(text)

    def _require_idle_tasks(self) -> bool:
        if self.jog_task is not None:
            self._report_error("任务冲突", ZMotionError("位置任务仍在运行"))
            return False
        if self.torque_task is not None:
            self._report_error("任务冲突", ZMotionError("力矩任务仍在运行"))
            return False
        return True

    def _require_position_unlock(self) -> bool:
        if self.position_armed.get():
            return True
        messagebox.showwarning(
            "位置控制已锁定",
            "请在位置输入面板下确认急停、硬限位、轴映射、行程和机械防护。",
            parent=self.root,
        )
        return False

    def _require_torque_unlock(self) -> bool:
        if self.torque_armed.get():
            return True
        messagebox.showwarning(
            "力矩控制已锁定",
            "请在力矩输入面板下确认急停、力矩/速度/位移保护、机械支撑和人员撤离。",
            parent=self.root,
        )
        return False

    def _task_active(self) -> bool:
        return self.jog_task is not None or self.torque_task is not None

    def _update_task_controls(self) -> None:
        if not hasattr(self, "position_negative_button"):
            return
        state = tk.DISABLED if self._task_active() else tk.NORMAL
        self.position_negative_button.configure(state=state)
        self.position_positive_button.configure(state=state)
        self.position_absolute_button.configure(state=state)
        self.torque_start_button.configure(state=state)

    def _lock_control_panels(self) -> None:
        self.position_armed.set(False)
        self.position_coordinates_confirmed.set(False)
        self.torque_armed.set(False)

    def _require_connected(self) -> None:
        if not self.controller.connected:
            raise ZMotionError("控制器未连接")

    def _axis_config(self, variable: tk.StringVar) -> AxisConfig:
        return self.config.axis_config[self._selected_axis(variable)]

    def _selected_axis(self, variable: tk.StringVar) -> int:
        try:
            return self.axis_selections[variable.get()]
        except KeyError as exc:
            raise ValueError(f"未知轴选择：{variable.get()!r}") from exc

    @staticmethod
    def _counts_per_mm(config: AxisConfig) -> float:
        if config.counts_per_mm is None:
            raise ValueError(f"轴 {config.axis} 未配置 counts_per_mm")
        return config.counts_per_mm

    @staticmethod
    def _command_counts_per_motor_revolution(config: AxisConfig) -> float:
        if config.command_counts_per_motor_revolution is None:
            raise ValueError(f"轴 {config.axis} 未配置 command_counts_per_motor_revolution")
        return config.command_counts_per_motor_revolution

    @staticmethod
    def _rated_torque(config: AxisConfig) -> float:
        if config.rated_torque_nm is None:
            raise ValueError(f"轴 {config.axis} 未配置额定转矩")
        return config.rated_torque_nm

    @staticmethod
    def _float(variable: tk.StringVar, name: str) -> float:
        text = variable.get().strip()
        if not text:
            raise ValueError(f"{name} 不能为空")
        value = float(text)
        if not math.isfinite(value):
            raise ValueError(f"{name} 必须是有限数值")
        return value

    @staticmethod
    def _int(variable: tk.StringVar, name: str) -> int:
        text = variable.get().strip()
        if not text:
            raise ValueError(f"{name} 不能为空")
        return int(text, 0)

    def _report_error(self, title: str, exc: Exception) -> None:
        self._log(f"{title}：{exc}")
        messagebox.showerror(title, str(exc), parent=self.root)

    def _log(self, message: str) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, time.strftime("%H:%M:%S ") + message + "\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _on_close(self) -> None:
        try:
            self._stop_tasks(wait=True)
            self._stop_sampler()
            if self.controller.connected:
                force_safe_stop(self.controller, self.config.axes)
            self.controller.close()
        finally:
            self.root.destroy()


def main() -> None:
    root = tk.Tk()
    MotionControlUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
