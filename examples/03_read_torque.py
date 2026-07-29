from __future__ import annotations

import argparse
from pathlib import Path

from lpmc import ZMotionController
from lpmc.config import MachineConfig


ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description="Read actual torque for one or all configured axes")
    parser.add_argument("--config", type=Path, default=ROOT / "config" / "machine.toml")
    parser.add_argument("--ip", help="Override controller IP from machine.toml")
    parser.add_argument("--axis", type=int, choices=(0, 1, 2), help="Omit to read X/Y/Z")
    args = parser.parse_args()
    config = MachineConfig.load(args.config)
    axes = config.axes if args.axis is None else (args.axis,)
    ratings = {axis: config.axis_config[axis].rated_torque_nm for axis in axes}

    with ZMotionController() as controller:
        controller.connect(args.ip or config.ip)
        states = controller.read_axes(axes)
        invalid = [
            state.axis
            for state in states
            if state.axis_type not in (65, 66, 67) or state.drive_profile != 30
        ]
        if invalid:
            raise SystemExit(f"Torque feedback configuration is invalid for axes: {invalid}")
        readings = controller.read_drive_torques(axes, ratings)
        for axis in axes:
            axis_config = config.axis_config[axis]
            reading = readings[axis]
            print(
                f"{axis_config.name}(axis {axis}): {reading.per_mille:+d} per-mille, "
                f"{reading.percent:+.3f} %, {reading.newton_metre:+.6f} N*m"
            )


if __name__ == "__main__":
    main()
