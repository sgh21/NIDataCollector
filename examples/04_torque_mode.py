from __future__ import annotations

import argparse
from pathlib import Path

from lpmc import TorqueTestRequest, ZMotionController, ensure_ethercat_ready, execute_guarded_torque
from lpmc.config import MachineConfig
from lpmc.conversion import mm_to_counts, torque_nm_to_per_mille, torque_percent_to_per_mille


ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one guarded constant-torque SV630N CST task")
    parser.add_argument("--config", type=Path, default=ROOT / "config" / "machine.toml")
    parser.add_argument("--ip", help="Override controller IP")
    parser.add_argument("--axis", type=int, choices=(0, 1, 2), required=True)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--target-percent", type=float, help="Default: machine.toml")
    target.add_argument("--target-nm", type=float)
    parser.add_argument("--max-actual-percent", type=float, help="Default: machine.toml")
    parser.add_argument("--ramp-percent-s", type=float, help="Default: machine.toml")
    parser.add_argument("--unload-percent-s", type=float, help="Default: machine.toml")
    parser.add_argument(
        "--hold-seconds",
        "--duration",
        dest="hold_seconds",
        type=float,
        help="Target-torque hold time; default: machine.toml",
    )
    parser.add_argument("--max-displacement-mm", type=float, help="Default: machine.toml")
    parser.add_argument("--max-speed-mm-s", type=float, help="Default: machine.toml")
    parser.add_argument("--allow-z", action="store_true", help="Explicitly acknowledge vertical-axis risk")
    parser.add_argument("--arm", required=True, help="Must be exactly TORQUE_TEST")
    args = parser.parse_args()
    if args.arm != "TORQUE_TEST":
        raise SystemExit("Refusing torque output: pass --arm TORQUE_TEST after all safety checks")

    config = MachineConfig.load(args.config)
    axis_config = config.axis_config[args.axis]
    defaults = config.torque_defaults
    assert axis_config.rated_torque_nm is not None
    assert axis_config.counts_per_mm is not None
    assert axis_config.command_counts_per_motor_revolution is not None
    target_per_mille = (
        torque_percent_to_per_mille(args.target_percent)
        if args.target_percent is not None
        else (
            torque_nm_to_per_mille(args.target_nm, axis_config.rated_torque_nm)
            if args.target_nm is not None
            else torque_percent_to_per_mille(defaults.target_percent)
        )
    )
    request = TorqueTestRequest(
        axis=args.axis,
        target_per_mille=target_per_mille,
        max_actual_per_mille=torque_percent_to_per_mille(
            defaults.max_actual_percent
            if args.max_actual_percent is None
            else args.max_actual_percent
        ),
        command_counts_per_motor_revolution=(
            axis_config.command_counts_per_motor_revolution
        ),
        hold_seconds=(
            defaults.hold_seconds if args.hold_seconds is None else args.hold_seconds
        ),
        ramp_per_mille_per_second=torque_percent_to_per_mille(
            defaults.ramp_percent_per_second
            if args.ramp_percent_s is None
            else args.ramp_percent_s
        ),
        torque_fall_per_mille_per_second=torque_percent_to_per_mille(
            defaults.torque_fall_percent_per_second
            if args.unload_percent_s is None
            else args.unload_percent_s
        ),
        max_displacement_counts=mm_to_counts(
            defaults.max_displacement_mm
            if args.max_displacement_mm is None
            else args.max_displacement_mm,
            axis_config.counts_per_mm,
        ),
        max_feedback_speed_counts_s=mm_to_counts(
            defaults.max_speed_mm_per_second
            if args.max_speed_mm_s is None
            else args.max_speed_mm_s,
            axis_config.counts_per_mm,
        ),
        displacement_hard_limit_counts=mm_to_counts(
            50.0, axis_config.counts_per_mm
        ),
        feedback_speed_hard_limit_counts_s=mm_to_counts(
            20.0, axis_config.counts_per_mm
        ),
        rated_torque_nm=axis_config.rated_torque_nm,
        allow_vertical_axis=args.allow_z,
    )

    with ZMotionController() as controller:
        controller.connect(args.ip or config.ip)
        ensure_ethercat_ready(controller, config.ethercat, config.axes, progress=print)
        result = execute_guarded_torque(controller, request)
    print(result)
    if not result.succeeded:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
