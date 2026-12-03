"""Helpers for building adb shell command strings safely.

Every user-supplied value that ends up inside a ``shell`` command must go
through :func:`quote_arg`. The device-side shell is a real ``sh``: an unquoted
``;`` or ``"`` turns a read-only command into arbitrary execution as the
``shell`` user.
"""

from __future__ import annotations

import re
from shlex import quote

# Android package names: at least two segments, letters first, no separators
# that a shell would interpret.
PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
# package/Activity or package/.Activity (leading dot is a common shorthand).
COMPONENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.]*/[A-Za-z0-9_.$]+$")


def valid_package(value: str) -> str:
    value = value.strip()
    if not PACKAGE_RE.match(value):
        raise ValueError(f"invalid package name: {value!r}")
    return value


def valid_component(value: str) -> str:
    value = value.strip()
    if not COMPONENT_RE.match(value):
        raise ValueError("component must look like package/Activity")
    return value


def quote_arg(value: str) -> str:
    """Single-quote a value so the device shell treats it as one literal word."""
    return quote(str(value))
