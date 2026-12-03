"""Error types mapped to HTTP status codes at the API edge."""

from __future__ import annotations


class AdbError(RuntimeError):
    """Generic adb failure."""


class AdbTimeout(AdbError):
    """The command exceeded its deadline and was killed."""


class CommandForbidden(AdbError):
    """Refused before spawn: the verb or shell command is not allowed."""


class AdbServerDown(AdbError):
    """The host adb server on 127.0.0.1:5037 is not answering."""


class DeviceOffline(AdbError):
    """The device is not attached or not in 'device' state."""
