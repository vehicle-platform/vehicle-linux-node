"""``vehicle-linux-node-shutdown``: run the shutdown listener on the platform bus (D-138)."""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import time
from collections.abc import Callable
from typing import Any

from vehicle_linux_node import canif
from vehicle_linux_node.shutdown.canio import Codec, SocketCan
from vehicle_linux_node.shutdown.core import ShutdownListener

DEFAULT_IF = os.environ.get("VEHICLE_CAN_PLATFORM_IF", "can0")
CYCLE_S = 0.1  # ShutdownAck cycle time of the DBC (100 ms)


def run_command(argv: tuple[str, ...]) -> int:
    """Run a fixed argv (never a shell string) and return its exit status."""
    return subprocess.run(list(argv), check=False).returncode


def loop(
    bus: Any,
    codec: Codec,
    listener: ShutdownListener,
    *,
    stop: Callable[[], bool],
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Receive requests and send the acknowledgement every cycle until ``stop()``."""
    next_ack = clock()
    while not stop():
        frame = bus.recv()
        if frame is not None and frame[0] == codec.request_frame_id:
            req = codec.decode_request(frame[1])
            if req is not None:
                listener.on_request(req)
        now = clock()
        if now >= next_ack:
            ack = listener.ack()
            if ack is not None:
                bus.send(codec.ack_frame_id, codec.encode_ack(ack))
            next_ack = now + CYCLE_S
    listener.finalize()
    ack = listener.ack()
    if ack is not None:
        bus.send(codec.ack_frame_id, codec.encode_ack(ack))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vehicle-linux-node-shutdown", description=__doc__)
    parser.add_argument("--interface", default=DEFAULT_IF, help="platform-bus SocketCAN interface")
    args = parser.parse_args(argv)
    ifname = canif.validate_ifname(args.interface)
    canif.refuse_tap(ifname, "the shutdown listener")
    codec = Codec()
    bus = SocketCan(ifname, codec.request_frame_id)
    bus.settimeout(CYCLE_S)
    listener = ShutdownListener(run_command=run_command)
    stopping = False

    def on_term(_signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    try:
        loop(bus, codec, listener, stop=lambda: stopping)
    finally:
        bus.close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
