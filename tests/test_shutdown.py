"""Shutdown listener: request handling, acknowledgements, DBC codec, loop, unit file."""

from __future__ import annotations

import configparser
import struct
import types
from pathlib import Path

import pytest

from vehicle_linux_node import defs
from vehicle_linux_node.shutdown import canio, cli
from vehicle_linux_node.shutdown.canio import Codec
from vehicle_linux_node.shutdown.core import (
    CONFIRM_FRAMES,
    POWEROFF_COMMAND,
    STOP_LLM_COMMAND,
    SYNC_COMMAND,
    Ack,
    Request,
    ShutdownListener,
)

UNIT = Path(__file__).resolve().parents[1] / "deploy" / "systemd" / "vehicle-shutdown.service"


class FakeRun:
    def __init__(self, rc: int = 0) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.rc = rc

    def __call__(self, argv: tuple[str, ...]) -> int:
        self.calls.append(argv)
        return self.rc


def req(requested: bool = True, reason: str = "KEY_OFF", rid: int = 3, deadline: int = 25):
    return Request(requested, reason, rid, deadline)


def confirm(listener, request_):
    """The frames rt-core sends while a sequence stands: enough to commit."""
    for _ in range(CONFIRM_FRAMES):
        listener.on_request(request_)


def test_a_request_powers_off_once_and_acknowledges_halting():
    run = FakeRun()
    listener = ShutdownListener(run_command=run)
    assert listener.ack() is None
    confirm(listener, req())
    listener.on_request(req())  # repeated frames of the same sequence
    assert run.calls == [STOP_LLM_COMMAND, POWEROFF_COMMAND]
    assert listener.ack() == Ack("HALTING", 3)
    assert listener.shutting_down


@pytest.mark.parametrize("request_", [req(requested=False), req(reason="NONE")])
def test_no_request_or_no_reason_does_nothing(request_):
    run = FakeRun()
    listener = ShutdownListener(run_command=run)
    listener.on_request(request_)
    assert run.calls == [] and listener.ack() is None and not listener.shutting_down


def test_the_llm_is_stopped_before_the_power_off():
    run = FakeRun()
    confirm(ShutdownListener(run_command=run), req())
    assert run.calls.index(STOP_LLM_COMMAND) < run.calls.index(POWEROFF_COMMAND)
    assert STOP_LLM_COMMAND[-1] == "vehicle-llama.service" and "--no-block" in STOP_LLM_COMMAND


def test_finalize_syncs_then_reports_ready_to_cut():
    run = FakeRun()
    listener = ShutdownListener(run_command=run)
    confirm(listener, req(rid=9))
    listener.finalize()
    listener.finalize()
    assert run.calls == [STOP_LLM_COMMAND, POWEROFF_COMMAND, SYNC_COMMAND]
    assert listener.ack() == Ack("READY_TO_CUT", 9)


def test_a_one_pass_request_never_halts_the_pi():
    """A cancelled sequence or a corrupted rt-core phase sends SHUTDOWN for one pass only."""
    run = FakeRun()
    listener = ShutdownListener(run_command=run)
    for _ in range(CONFIRM_FRAMES - 1):
        listener.on_request(req())
    listener.on_request(req(requested=False))  # rt-core cancelled before HALTING
    for _ in range(CONFIRM_FRAMES - 1):
        listener.on_request(req())
    assert run.calls == [] and listener.ack() is None and not listener.shutting_down


def test_a_new_request_id_restarts_the_confirmation():
    run = FakeRun()
    listener = ShutdownListener(run_command=run)
    for _ in range(CONFIRM_FRAMES - 1):
        listener.on_request(req(rid=3))
    listener.on_request(req(rid=4))
    assert run.calls == []
    confirm(listener, req(rid=4))
    assert run.calls == [STOP_LLM_COMMAND, POWEROFF_COMMAND] and listener.ack() == Ack("HALTING", 4)


def test_finalize_without_a_request_does_nothing():
    run = FakeRun()
    listener = ShutdownListener(run_command=run)
    listener.finalize()
    assert run.calls == [] and listener.ack() is None


def test_a_failed_poweroff_is_visible_but_the_ack_still_goes_out():
    listener = ShutdownListener(run_command=FakeRun(rc=1))
    confirm(listener, req())
    assert listener.poweroff_failed
    assert listener.ack() == Ack("HALTING", 3)


@pytest.fixture(scope="module")
def codec():
    return Codec()


def request_bytes(codec, **fields):
    msg = codec._req
    values = {
        "SHUTDOWN_REQUEST": 0,
        "SHUTDOWN_REASON": 0,
        "SHUTDOWN_REQUEST_ID": 0,
        "SHUTDOWN_DEADLINE": 0,
    }
    values.update(fields)
    return bytes(msg.encode(values, scaling=True))


def test_codec_ids_come_from_the_defs(codec):
    assert codec.request_frame_id == 0x121
    assert codec.ack_frame_id == 0x122


def test_decode_a_key_off_request(codec):
    data = request_bytes(
        codec, SHUTDOWN_REQUEST=1, SHUTDOWN_REASON=1, SHUTDOWN_REQUEST_ID=5, SHUTDOWN_DEADLINE=25
    )
    assert codec.decode_request(data) == Request(True, "KEY_OFF", 5, 25)


def test_reserved_request_value_reads_as_not_requested(codec):
    data = request_bytes(codec, SHUTDOWN_REQUEST=2, SHUTDOWN_REASON=1)
    assert codec.decode_request(data).requested is False


def test_unknown_reason_reads_as_none(codec):
    data = request_bytes(codec, SHUTDOWN_REQUEST=1, SHUTDOWN_REASON=9)
    assert codec.decode_request(data).reason == "NONE"


def test_wrong_length_frame_is_ignored(codec):
    assert codec.decode_request(b"\x01") is None


def test_ack_round_trip(codec):
    data = codec.encode_ack(Ack("READY_TO_CUT", 7))
    values = codec._ack.decode(data, decode_choices=False, scaling=True)
    assert values == {"SHUTDOWN_ACK_STATE": 2, "SHUTDOWN_ACK_ID": 7}


class FakeBus:
    def __init__(self, frames):
        self.frames = list(frames)
        self.sent: list[tuple[int, bytes]] = []

    def recv(self):
        return self.frames.pop(0) if self.frames else None

    def send(self, frame_id, data):
        self.sent.append((frame_id, data))


def test_loop_acks_each_cycle_and_ends_with_ready(codec):
    data = request_bytes(codec, SHUTDOWN_REQUEST=1, SHUTDOWN_REASON=1, SHUTDOWN_REQUEST_ID=4)
    frames = [(codec.request_frame_id, data)] * CONFIRM_FRAMES + [(0x123, b"\0" * 8)]
    bus = FakeBus(frames)
    run = FakeRun()
    listener = ShutdownListener(run_command=run)
    ticks = iter(range(100))
    stops = iter([False] * (len(frames) + 1) + [True])
    cli.loop(bus, codec, listener, stop=lambda: next(stops), clock=lambda: float(next(ticks)))
    states = [codec._ack.decode(d, decode_choices=True)["SHUTDOWN_ACK_STATE"] for _, d in bus.sent]
    assert [str(s) for s in states][0] == "HALTING"
    assert str(states[-1]) == "READY_TO_CUT"
    assert all(fid == codec.ack_frame_id for fid, _ in bus.sent)
    assert run.calls == [STOP_LLM_COMMAND, POWEROFF_COMMAND, SYNC_COMMAND]


def test_loop_without_request_sends_nothing(codec):
    bus = FakeBus([])
    stops = iter([False, False, True])
    cli.loop(bus, codec, ShutdownListener(run_command=FakeRun()), stop=lambda: next(stops))
    assert bus.sent == []


def test_message_names_exist_in_the_pinned_defs():
    db = defs.load_platform_dbc()
    assert db.get_message_by_name("ShutdownRequest").senders == ["RT_CORE"]
    assert db.get_message_by_name("ShutdownAck").senders == ["LINUX"]


def test_unit_is_disabled_by_default_and_hardened():
    unit = configparser.ConfigParser(strict=False, interpolation=None)
    unit.optionxform = str  # type: ignore[assignment]
    unit.read(UNIT)
    assert unit.get("Service", "ExecStart").endswith(
        "vehicle-linux-node-shutdown --interface ${VEHICLE_CAN_PLATFORM_IF}"
    )
    assert unit.get("Service", "RestrictAddressFamilies") == "AF_CAN AF_UNIX"
    assert "disabled by default" in UNIT.read_text(encoding="utf-8").lower()


class FakeRawSocket:
    """A SocketCAN raw socket with the kernel's rule: received & mask == id & mask."""

    def __init__(self, *_args):
        self.queue: list[bytes] = []
        self.filter = (0, 0)

    def setsockopt(self, _level, _name, value):
        self.filter = struct.unpack("=II", value)

    def bind(self, _address):
        pass

    def deliver(self, can_id: int, data: bytes) -> bool:
        wanted, mask = self.filter
        if can_id & mask != wanted & mask:
            return False
        self.queue.append(struct.pack("=IB3x8s", can_id, len(data), data.ljust(8, b"\0")))
        return True

    def recv(self, _size):
        return self.queue.pop(0)


def test_only_the_standard_data_frame_reaches_the_listener(codec, monkeypatch):
    raw = FakeRawSocket()
    fake = types.SimpleNamespace(
        AF_CAN=29, SOCK_RAW=3, CAN_RAW=1, SOL_CAN_RAW=101, CAN_RAW_FILTER=1, socket=lambda *_: raw
    )
    monkeypatch.setattr(canio, "socket", fake)
    bus = canio.SocketCan("can0", codec.request_frame_id)
    data = request_bytes(codec, SHUTDOWN_REQUEST=1, SHUTDOWN_REASON=1, SHUTDOWN_REQUEST_ID=4)
    rid = codec.request_frame_id
    assert not raw.deliver(0x80000000 | rid, data)  # extended, same low 11 bits
    assert not raw.deliver(0x80000000 | 0x18DA0000 | rid, data)
    assert not raw.deliver(0x40000000 | rid, b"")  # remote frame
    assert raw.deliver(rid, data)
    assert bus.recv() == (rid, data)
