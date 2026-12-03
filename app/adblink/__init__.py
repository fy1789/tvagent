"""ADB connection layer: guarded CLI access + presence tracking."""

from .client import AdbClient
from .errors import (
    AdbError,
    AdbServerDown,
    AdbTimeout,
    CommandForbidden,
    DeviceOffline,
)
from .probe import DeviceState, Probe

__all__ = [
    "AdbClient",
    "AdbError",
    "AdbServerDown",
    "AdbTimeout",
    "CommandForbidden",
    "DeviceOffline",
    "DeviceState",
    "Probe",
]
