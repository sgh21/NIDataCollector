from __future__ import annotations

import argparse
import json
from pathlib import Path

from lpmc import JogRequest, ZMotionController, ensure_ethercat_ready, execute_guarded_jog
from lpmc.config import MachineConfig


ARM_PHRASE = "IDENTIFY_AXIS"
LARGE_ARM_PHRASE = "IDENTIFY_AXIS_EXPERT"
ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    parser = argparse.ArgumentParser(description="Guarded single-axis commissioning movement")
    parser.add_argument("--config", type=Path, default=ROOT / "config" / "machine.toml")
    parser.add_argument("--ip", help="Override controller IP")
    parser.add_argument("--axis", type=int, choices=(0, 1), required=True)
    parser.add_argument("--distance", type=float, default=10.0)
    parser.add_argument("--speed", type=float, default=10.0)
    parser.add_argument("--accel", type=float, default=100.0)
    parser.add_argument("--decel", type=float, default=100.0)
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--hold", type=float, default=0.0)
    parser.add_argument("--torque-limit", type=int, default=200)
    parser.add_argument("--arm", required=True)
    args = parser.parse_args()

    required_phrase = LARGE_ARM_PHRASE if abs(args.distance) > 100 else ARM_PHRASE
    if args.arm != required_phrase:
        raise SystemExit(f"Refusing movement: --arm must be exactly {required_phrase}")

    config = MachineConfig.load(args.config)
    request = JogRequest(
        axis=args.axis,
        distance=args.distance,
        speed=args.speed,
        acceleration=args.accel,
        deceleration=args.decel,
        torque_limit_per_mille=args.torque_limit,
        hold_seconds=args.hold,
        timeout_seconds=args.timeout,
    )
    with ZMotionController() as controller:
        controller.connect(args.ip or config.ip)
        ensure_ethercat_ready(controller, config.ethercat, config.axes, progress=print)
        result = execute_guarded_jog(controller, request)

    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    if not result.succeeded:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
