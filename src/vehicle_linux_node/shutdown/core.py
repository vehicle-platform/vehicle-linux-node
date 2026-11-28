"""Shutdown handshake logic, no CAN and no systemd: injectable power-off and acknowledgement.

rt-core sends ``ShutdownRequest`` (platform 0x121) when the key is off or the battery is low.
The listener accepts it once, starts the power-off through the injected command and answers
``ShutdownAck`` (0x122): HALTING while it shuts down, READY_TO_CUT as the last frame after a
``sync`` (``finalize``). A missing acknowledgement never blocks rt-core: it cuts the supply
at its own deadline (D-138 item 2). Raw values and names come from the defs DBC (rule 2).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

POWEROFF_COMMAND = ("systemctl", "poweroff")
SYNC_COMMAND = ("sync",)


@dataclass(frozen=True)
class Request:
    """One decoded ``ShutdownRequest`` frame."""

    requested: bool
    reason: str
    request_id: int
    deadline_s: int


@dataclass(frozen=True)
class Ack:
    """The ``ShutdownAck`` to send: choice name from the DBC value table and the echoed id."""

    state: str
    request_id: int


class ShutdownListener:
    """Accepts the first valid request, powers off once, reports the state each cycle."""

    def __init__(self, *, run_command: Callable[[tuple[str, ...]], int]) -> None:
        self._run = run_command
        self._request_id: int | None = None
        self._halting = False
        self._ready = False
        self._poweroff_rc: int | None = None

    @property
    def shutting_down(self) -> bool:
        return self._halting

    def on_request(self, req: Request) -> None:
        """Handle one request frame; a repeat of the accepted sequence changes nothing."""
        if not req.requested or req.reason == "NONE":
            return
        if self._halting:
            return
        self._request_id = req.request_id
        self._halting = True
        self._poweroff_rc = self._run(POWEROFF_COMMAND)

    def finalize(self) -> None:
        """Last act before the process ends: flush filesystems, then allow the supply cut."""
        if self._halting and not self._ready:
            self._run(SYNC_COMMAND)
            self._ready = True

    def ack(self) -> Ack | None:
        """The acknowledgement for this cycle, ``None`` while no request was accepted."""
        if self._request_id is None:
            return None
        return Ack("READY_TO_CUT" if self._ready else "HALTING", self._request_id)

    @property
    def poweroff_failed(self) -> bool:
        return self._poweroff_rc not in (None, 0)
