"""What the databroker subscribers share."""

from __future__ import annotations

import threading


class StreamEnded(ConnectionError):
    """The databroker closed the subscription; nobody asked this service to stop."""


def check_stopped(stop: threading.Event) -> None:
    """Call after the subscription loop. A databroker that shuts down in order ends the
    stream without an error; returning then means exit code 0, and systemd
    (`Restart=on-failure`) would leave the service off for the rest of the ride."""
    if not stop.is_set():
        raise StreamEnded("the databroker ended the subscription")
