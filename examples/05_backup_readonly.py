from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from lpmc import ZMotionController


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Save a read-only ECI/EtherCAT diagnostic snapshot; never writes to the device"
    )
    parser.add_argument("--ip", default="192.168.0.11")
    parser.add_argument("--axes", nargs="+", type=int, default=[0, 1, 2])
    parser.add_argument("--expected-nodes", type=int, default=3)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    timestamp = datetime.now().astimezone()
    output = args.output or (
        Path("backups")
        / "readonly"
        / f"eci3428_{timestamp.strftime('%Y%m%d_%H%M%S%z')}.json"
    )

    with ZMotionController() as controller:
        info = controller.connect(args.ip)
        payload = {
            "captured_at": timestamp.isoformat(),
            "read_only": True,
            "ip_address": args.ip,
            "controller": asdict(info),
            "system_specification": asdict(controller.system_specification()),
            "ethercat": asdict(
                controller.read_bus_state(slot=0, expected_nodes=args.expected_nodes)
            ),
            "drive_nodes": [
                asdict(state)
                for state in controller.read_drive_nodes(range(args.expected_nodes), slot=0)
            ],
            "axes": [asdict(state) for state in controller.read_axes(args.axes)],
        }

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(output.resolve())


if __name__ == "__main__":
    main()
