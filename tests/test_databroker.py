"""The databroker subscribers against a stream that ends without an error."""

from __future__ import annotations

import sys
import threading
import types
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from vehicle_linux_node.blackbox import service as blackbox
from vehicle_linux_node.databroker import StreamEnded
from vehicle_linux_node.live import service as live
from vehicle_linux_node.nodehealth import cli as nodehealth_cli
from vehicle_linux_node.nodehealth import service as nodehealth

ADDRESS = "127.0.0.1:55555"


class _Transport:
    connected = True

    def publish(self, topic: str, payload: bytes, qos: int, retain: bool) -> bool:
        return True


def _run_blackbox(stop: threading.Event, tmp_path: Path) -> object:
    return blackbox.run(ADDRESS, tmp_path, paths=["Vehicle.Speed"], stop=stop)


def _run_live(stop: threading.Event, tmp_path: Path) -> object:
    return live.run(ADDRESS, _Transport(), "dev1", paths=["Vehicle.Speed"], stop=stop)


def _run_nodehealth(stop: threading.Event, tmp_path: Path) -> object:
    return nodehealth.run(ADDRESS, stop=stop, out=lambda _panel: None)


RUNNERS = [_run_blackbox, _run_live, _run_nodehealth]


def _fake_kuksa(monkeypatch: pytest.MonkeyPatch, at_end: Callable[[], None]) -> None:
    class FakeVSS:
        def __init__(self, host: str, port: int) -> None:
            pass

        def __enter__(self) -> FakeVSS:
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

        def subscribe_current_values(self, paths: object) -> Iterator[dict[str, object]]:
            yield {"Vehicle.Speed": types.SimpleNamespace(value=5.0, timestamp=None)}
            at_end()

    mod = types.ModuleType("kuksa_client.grpc")
    mod.VSSClient = FakeVSS  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "kuksa_client", types.ModuleType("kuksa_client"))
    monkeypatch.setitem(sys.modules, "kuksa_client.grpc", mod)


@pytest.mark.parametrize("run", RUNNERS)
def test_a_stream_that_ends_by_itself_is_a_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    run: Callable[[threading.Event, Path], object],
) -> None:
    _fake_kuksa(monkeypatch, at_end=lambda: None)
    with pytest.raises(StreamEnded):
        run(threading.Event(), tmp_path)


@pytest.mark.parametrize("run", RUNNERS)
def test_a_requested_stop_returns(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    run: Callable[[threading.Event, Path], object],
) -> None:
    stop = threading.Event()
    _fake_kuksa(monkeypatch, at_end=stop.set)
    assert run(stop, tmp_path) is not None


def test_nodehealth_cli_reports_the_end(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_kuksa(monkeypatch, at_end=lambda: None)
    assert nodehealth_cli.main(["--refresh-s", "60"]) == 1
    assert "ended the subscription" in capsys.readouterr().err
