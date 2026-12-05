"""Shutdown handshake logic, no CAN and no systemd: injectable power-off and acknowledgement.

rt-core sends ``ShutdownRequest`` (platform 0x121) when the key is off or the battery is low.
The listener accepts it after ``CONFIRM_FRAMES`` consecutive frames, starts the power-off
through the injected command and answers
``ShutdownAck`` (0x122): HALTING while it shuts down, READY_TO_CUT as the last frame after a
``sync`` (``finalize``). A missing acknowledgement never blocks rt-core: it cuts the supply
at its own deadline (D-138 item 2). Raw values and names come from the defs DBC (rule 2).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

# Stopped first (T82): the LLM is not worth any of the D-138 shutdown budget. Non-blocking, best
# effort (a failure is ignored; the power-off stops it anyway).
STOP_LLM_COMMAND = ("systemctl", "stop", "--no-block", "vehicle-llama.service")
POWEROFF_COMMAND = ("systemctl", "poweroff")
# A request is accepted only after this many consecutive frames with the same id (0x121 is
# sent every 100 ms, so ~0.5 s): a one-pass request (a cancelled sequence, a corrupted rt-core
# phase) or a frame that turns NONE before that never halts the Pi.
CONFIRM_FRAMES = 5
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
        self._pending_id: int | None = None
        self._pending_count = 0
        self._halting = False
        self._ready = False
        self._poweroff_rc: int | None = None

    @property
    def shutting_down(self) -> bool:
        return self._halting

    def on_request(self, req: Request) -> None:
        """Handle one request frame; commit only after ``CONFIRM_FRAMES`` consecutive frames.

        A NONE frame (rt-core cancelled before HALTING) resets the count; a repeat of the
        accepted sequence changes nothing.
        """
        if self._halting:
            return
        if not req.requested or req.reason == "NONE":
            self._pending_id = None
            self._pending_count = 0
            return
        if req.request_id == self._pending_id:
            self._pending_count += 1
        else:
            self._pending_id = req.request_id
            self._pending_count = 1
        if self._pending_count < CONFIRM_FRAMES:
            return
        self._request_id = req.request_id
        self._halting = True
        self._run(STOP_LLM_COMMAND)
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
