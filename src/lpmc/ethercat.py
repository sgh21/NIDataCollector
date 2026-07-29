from __future__ import annotations

import time
from collections.abc import Callable, Iterable

from .config import EtherCATConfig
from .controller import ZMotionController
from .errors import SafetyError
from .models import AxisState, BusNodeState, BusState, EtherCATInitializationReport


ProgressCallback = Callable[[str], None]


def ensure_ethercat_ready(
    controller: ZMotionController,
    config: EtherCATConfig,
    axes: Iterable[int],
    *,
    progress: ProgressCallback | None = None,
) -> EtherCATInitializationReport:
    """Prepare the configured EtherCAT bus without enabling or moving an axis.

    The operation is idempotent. A fully valid Operational bus is returned without
    writes. Re-initialization is only allowed when WDOG is off and every configured
    axis is disabled.
    """

    axis_list = tuple(int(axis) for axis in axes)
    started = time.monotonic()
    phases: list[str] = []

    def report(message: str) -> None:
        phases.append(message)
        if progress is not None:
            progress(message)

    report("检查 EtherCAT 当前状态")
    bus = controller.read_bus_state(config.slot, config.expected_node_count)
    axis_states = controller.read_axes(axis_list)
    master_enabled = controller.master_enabled()

    if _ready(bus, axis_states, master_enabled, config, axis_list):
        report("三节点已处于 Operational，跳过初始化写入")
        return EtherCATInitializationReport(
            already_ready=True,
            slot=config.slot,
            node_count=config.expected_node_count,
            elapsed_seconds=time.monotonic() - started,
            phases=tuple(phases),
        )

    if not config.auto_initialize_on_control_connect:
        raise SafetyError("EtherCAT 未就绪，且自动初始化已在配置中关闭")
    if master_enabled:
        raise SafetyError("拒绝自动初始化：WDOG 当前为 1")
    enabled_axes = [state.axis for state in axis_states if state.enabled]
    if enabled_axes:
        raise SafetyError(f"拒绝自动初始化：轴仍处于使能状态 {enabled_axes}")

    initialization_started = False
    phase = "停止总线"
    try:
        report(f"停止槽位 {config.slot} 总线，保持 WDOG=0 和三轴禁能")
        controller.stop_bus(config.slot)
        initialization_started = True

        phase = "扫描从站"
        report(f"扫描 EtherCAT {config.expected_node_count} 个从站")
        controller.scan_bus(config.slot)
        scan_deadline = time.monotonic() + config.scan_timeout_seconds
        while True:
            bus = controller.read_bus_state(config.slot, config.expected_node_count)
            if bus.node_count == config.expected_node_count:
                break
            if time.monotonic() >= scan_deadline:
                raise SafetyError(
                    f"EtherCAT 扫描超时：期望 {config.expected_node_count} 个节点，"
                    f"实际 {bus.node_count}"
                )
            time.sleep(config.poll_interval_seconds)

        _require_expected_identities(bus, config)

        phase = "建立轴映射"
        report("建立固定轴号到 EtherCAT 节点的 CSP 映射")
        for axis in axis_list:
            controller.configure_ethercat_axis(
                axis,
                axis_address=axis + 1,
                axis_type=config.axis_type,
                drive_profile=config.drive_profile,
            )

        phase = "启动总线并等待 Operational"
        report("启动 EtherCAT 并等待三个节点进入 Operational")
        controller.start_bus(config.slot)
        operational_deadline = time.monotonic() + config.operational_timeout_seconds
        while True:
            bus = controller.read_bus_state(config.slot, config.expected_node_count)
            axis_states = controller.read_axes(axis_list)
            master_enabled = controller.master_enabled()
            if _ready(bus, axis_states, master_enabled, config, axis_list):
                break
            if master_enabled or any(state.enabled for state in axis_states):
                raise SafetyError("初始化过程中出现非预期的 WDOG 或轴使能状态")
            if time.monotonic() >= operational_deadline:
                statuses = [
                    f"node{node.node}:status={node.raw_status}"
                    for node in bus.nodes[: config.expected_node_count]
                ]
                raise SafetyError("等待 Operational 超时：" + ", ".join(statuses))
            time.sleep(config.poll_interval_seconds)

        report("三节点 Operational；WDOG=0，三轴保持禁能")
        return EtherCATInitializationReport(
            already_ready=False,
            slot=config.slot,
            node_count=config.expected_node_count,
            elapsed_seconds=time.monotonic() - started,
            phases=tuple(phases),
        )
    except BaseException as exc:
        cleanup_errors: list[str] = []
        if initialization_started:
            for axis in axis_list:
                try:
                    controller.set_axis_enabled(axis, False)
                except BaseException as cleanup_exc:
                    cleanup_errors.append(f"axis {axis} disable: {cleanup_exc}")
            try:
                controller.set_master_enabled(False)
            except BaseException as cleanup_exc:
                cleanup_errors.append(f"WDOG off: {cleanup_exc}")
            try:
                controller.stop_bus(config.slot)
            except BaseException as cleanup_exc:
                cleanup_errors.append(f"SLOT_STOP: {cleanup_exc}")
        suffix = "" if not cleanup_errors else "；清理异常：" + "；".join(cleanup_errors)
        raise SafetyError(f"EtherCAT 自动初始化失败（{phase}）：{exc}{suffix}") from exc


def _ready(
    bus: BusState,
    axis_states: list[AxisState],
    master_enabled: bool,
    config: EtherCATConfig,
    axes: tuple[int, ...],
) -> bool:
    if master_enabled or bus.node_count != config.expected_node_count:
        return False
    if len(bus.nodes) < config.expected_node_count:
        return False
    for node in bus.nodes[: config.expected_node_count]:
        if not _identity_matches(node, config):
            return False
        if node.raw_status != 1 or node.communication_error or node.node_error:
            return False
    if len(axis_states) != len(axes):
        return False
    expected_by_axis = {axis: axis + 1 for axis in axes}
    return all(
        not state.enabled
        and state.axis_type == config.axis_type
        and state.axis_address == expected_by_axis[state.axis]
        and state.drive_profile == config.drive_profile
        for state in axis_states
    )


def _require_expected_identities(bus: BusState, config: EtherCATConfig) -> None:
    if len(bus.nodes) < config.expected_node_count:
        raise SafetyError("扫描结果没有包含全部预期节点的身份信息")
    mismatches = [
        node.node
        for node in bus.nodes[: config.expected_node_count]
        if not _identity_matches(node, config)
    ]
    if mismatches:
        raise SafetyError(f"EtherCAT 节点身份与固定 SV630N 配置不一致：{mismatches}")


def _identity_matches(node: BusNodeState, config: EtherCATConfig) -> bool:
    return (
        node.exists
        and node.read_error is None
        and node.vendor_id == config.vendor_id
        and node.product_code == config.product_code
        and node.revision == config.revision
    )
