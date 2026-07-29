from __future__ import annotations

import argparse

from lpmc import ZMotionController


def main() -> None:
    parser = argparse.ArgumentParser(description="Read ECI controller and three-axis state without writes")
    parser.add_argument("--ip", default="192.168.0.11")
    parser.add_argument("--axes", nargs="+", type=int, default=[0, 1, 2])
    parser.add_argument("--expected-nodes", type=int, default=3)
    args = parser.parse_args()

    with ZMotionController() as controller:
        info = controller.connect(args.ip)
        specification = controller.system_specification()
        print(info)
        print(specification)
        print(controller.read_bus_state(slot=0, expected_nodes=args.expected_nodes))
        for node in controller.read_drive_nodes(range(args.expected_nodes), slot=0):
            print(node)
        for state in controller.read_axes(args.axes):
            print(state)


if __name__ == "__main__":
    main()
