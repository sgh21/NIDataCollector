from __future__ import annotations

import argparse
from pathlib import Path

from lpmc import JogRequest, ZMotionController, ensure_ethercat_ready, execute_guarded_jog
from lpmc.config import MachineConfig
from lpmc.conversion import torque_percent_to_per_mille


ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one guarded absolute move in raw counts")
    parser.add_argument("--config", type=Path, default=ROOT / "config" / "machine.toml")
    parser.add_argument("--ip", help="Override controller IP")
    parser.add_argument("--axis", type=int, choices=(0, 1, 2), required=True)
    parser.add_argument("--target-counts", type=float, required=True)
    parser.add_argument("--speed-counts-s", type=float, required=True)
    parser.add_argument("--accel-counts-s2", type=float, required=True)
    parser.add_argument("--decel-counts-s2", type=float, required=True)
    parser.add_argument("--soft-min-counts", type=float, required=True)
    parser.add_argument("--soft-max-counts", type=float, required=True)
    parser.add_argument("--torque-guard-percent", type=float, default=20.0)
    parser.add_argument("--arm", required=True, help="Must be exactly MOVE")
    args = parser.parse_args()
    if args.arm != "MOVE":
        raise SystemExit("Refusing movement: pass --arm MOVE after all safety checks")

    config = MachineConfig.load(args.config)
    with ZMotionController() as controller:
        controller.connect(args.ip or config.ip)
        ensure_ethercat_ready(controller, config.ethercat, config.axes, progress=print)
        result = execute_guarded_jog(
            controller,
            JogRequest(
                axis=args.axis,
                target_position=args.target_counts,
                speed=args.speed_counts_s,
                acceleration=args.accel_counts_s2,
                deceleration=args.decel_counts_s2,
                torque_limit_per_mille=torque_percent_to_per_mille(
                    args.torque_guard_percent
                ),
                hold_seconds=0.0,
                soft_limit_min=args.soft_min_counts,
                soft_limit_max=args.soft_max_counts,
            ),
        )
    print(result)
    if not result.succeeded:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
