from __future__ import annotations

import argparse
from pathlib import Path

from lpmc import JogRequest, ZMotionController, ensure_ethercat_ready, execute_guarded_jog
from lpmc.config import MachineConfig
from lpmc.conversion import mm_to_counts, torque_percent_to_per_mille


ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description="Move one axis using measured millimetre scaling")
    parser.add_argument("--config", type=Path, default=ROOT / "config" / "machine.toml")
    parser.add_argument("--ip", help="Override controller IP")
    parser.add_argument("--axis", type=int, choices=(0, 1, 2), required=True)
    move = parser.add_mutually_exclusive_group(required=True)
    move.add_argument("--relative-mm", type=float)
    move.add_argument("--absolute-mm", type=float)
    parser.add_argument("--speed-mm-s", type=float, required=True)
    parser.add_argument("--accel-mm-s2", type=float, required=True)
    parser.add_argument("--decel-mm-s2", type=float, required=True)
    parser.add_argument("--soft-min-mm", type=float)
    parser.add_argument("--soft-max-mm", type=float)
    parser.add_argument("--torque-guard-percent", type=float, default=20.0)
    parser.add_argument("--arm", required=True, help="Must be exactly MOVE")
    args = parser.parse_args()
    if args.arm != "MOVE":
        raise SystemExit("Refusing movement: pass --arm MOVE after all safety checks")

    config = MachineConfig.load(args.config)
    axis_config = config.axis_config[args.axis]
    assert axis_config.counts_per_mm is not None
    cpm = axis_config.counts_per_mm
    if (args.soft_min_mm is None) != (args.soft_max_mm is None):
        raise SystemExit("Provide both --soft-min-mm and --soft-max-mm together")
    low = None if args.soft_min_mm is None else mm_to_counts(args.soft_min_mm, cpm)
    high = None if args.soft_max_mm is None else mm_to_counts(args.soft_max_mm, cpm)
    if args.absolute_mm is not None and (low is None or high is None):
        raise SystemExit("Absolute movement requires --soft-min-mm and --soft-max-mm")

    with ZMotionController() as controller:
        controller.connect(args.ip or config.ip)
        ensure_ethercat_ready(controller, config.ethercat, config.axes, progress=print)
        if args.relative_mm is not None:
            distance = mm_to_counts(args.relative_mm, cpm)
            request_position = {"distance": distance}
        else:
            target = mm_to_counts(args.absolute_mm, cpm)
            request_position = {"target_position": target}
        result = execute_guarded_jog(
            controller,
            JogRequest(
                axis=args.axis,
                speed=mm_to_counts(args.speed_mm_s, cpm),
                acceleration=mm_to_counts(args.accel_mm_s2, cpm),
                deceleration=mm_to_counts(args.decel_mm_s2, cpm),
                torque_limit_per_mille=torque_percent_to_per_mille(
                    args.torque_guard_percent
                ),
                hold_seconds=0.0,
                soft_limit_min=low,
                soft_limit_max=high,
                max_distance_counts=mm_to_counts(
                    config.position_limits.max_step_mm, cpm
                ),
                max_speed_counts_s=mm_to_counts(
                    config.position_limits.max_speed_mm_per_second, cpm
                ),
                max_acceleration_counts_s2=mm_to_counts(
                    config.position_limits.max_acceleration_mm_per_second2, cpm
                ),
                **request_position,
            ),
        )
    print(result)
    if not result.succeeded:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
