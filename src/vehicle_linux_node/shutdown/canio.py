"""Platform-bus frames of the handshake: DBC codec (defs) and a stdlib SocketCAN port.

Only this module touches SocketCAN; it receives ``ShutdownRequest`` and sends ``ShutdownAck``
on the platform bus (the OTA/UDS-style service exception of the repo rule; the vehicle bus is
never used here, invariant 1). IDs, signal names and choice values come from ``platform.dbc``.
"""

from __future__ import annotations

import socket
import struct
from typing import Any

from vehicle_linux_node import defs
from vehicle_linux_node.shutdown.core import Ack, Request

CAN_FRAME = struct.Struct("=IB3x8s")
# linux/can.h: the top bits of can_id. In the filter mask they must be 0, so an extended frame
# with the same low 11 bits, or a remote frame, never reads as a request.
CAN_EFF_FLAG = 0x80000000
CAN_RTR_FLAG = 0x40000000
CAN_SFF_MASK = 0x7FF
REQUEST_MESSAGE = "ShutdownRequest"
ACK_MESSAGE = "ShutdownAck"


class Codec:
    """Encode/decode the two messages from the pinned platform DBC."""

    def __init__(self, db: Any | None = None) -> None:
        self._db: Any = db if db is not None else defs.load_platform_dbc()
        self._req: Any = self._db.get_message_by_name(REQUEST_MESSAGE)
        self._ack: Any = self._db.get_message_by_name(ACK_MESSAGE)
        choices: Any = self._ack.get_signal_by_name("SHUTDOWN_ACK_STATE").choices
        self._state_value: dict[str, int] = {str(n): int(v) for v, n in choices.items()}

    @property
    def request_frame_id(self) -> int:
        return int(self._req.frame_id)

    @property
    def ack_frame_id(self) -> int:
        return int(self._ack.frame_id)

    def decode_request(self, data: bytes) -> Request | None:
        """A request, or ``None`` when the frame is malformed; reserved values read as NONE."""
        if len(data) != self._req.length:
            return None
        values: Any = self._req.decode(data, decode_choices=True, scaling=True)
        request = str(values["SHUTDOWN_REQUEST"])
        reason = str(values["SHUTDOWN_REASON"])
        known = {str(c) for c in self._req.get_signal_by_name("SHUTDOWN_REASON").choices.values()}
        return Request(
            requested=request == "SHUTDOWN",
            reason=reason if reason in known else "NONE",
            request_id=int(values["SHUTDOWN_REQUEST_ID"]),
            deadline_s=int(values["SHUTDOWN_DEADLINE"]),
        )

    def encode_ack(self, ack: Ack) -> bytes:
        data = self._ack.encode(
            {
                "SHUTDOWN_ACK_STATE": self._state_value[ack.state],
                "SHUTDOWN_ACK_ID": ack.request_id,
            },
            scaling=True,
        )
        return bytes(data)


class SocketCan:
    """Raw SocketCAN socket on one platform-bus interface (Linux only)."""

    def __init__(self, ifname: str, request_frame_id: int) -> None:
        af_can = getattr(socket, "AF_CAN", None)
        if af_can is None:  # pragma: no cover - non-Linux host
            raise OSError("SocketCAN is not available on this platform")
        # The CAN constants exist only on Linux; read them by name so mypy passes on every host.
        can_raw = getattr(socket, "CAN_RAW")  # noqa: B009
        sol_can_raw = getattr(socket, "SOL_CAN_RAW")  # noqa: B009
        can_raw_filter = getattr(socket, "CAN_RAW_FILTER")  # noqa: B009
        self._sock = socket.socket(af_can, socket.SOCK_RAW, can_raw)
        self._sock.setsockopt(
            sol_can_raw,
            can_raw_filter,
            struct.pack("=II", request_frame_id, CAN_EFF_FLAG | CAN_RTR_FLAG | CAN_SFF_MASK),
        )
        self._sock.bind((ifname,))

    def settimeout(self, seconds: float) -> None:
        self._sock.settimeout(seconds)

    def recv(self) -> tuple[int, bytes] | None:
        try:
            raw = self._sock.recv(CAN_FRAME.size)
        except TimeoutError:
            return None
        can_id, dlc, data = CAN_FRAME.unpack(raw)
        return can_id, data[:dlc]  # flags stay: an extended frame never equals a standard id

    def send(self, frame_id: int, data: bytes) -> None:
        self._sock.send(CAN_FRAME.pack(frame_id, len(data), data.ljust(8, b"\0")))

    def close(self) -> None:
        self._sock.close()
