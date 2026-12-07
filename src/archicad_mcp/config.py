"""Runtime defaults shared by the server and command-line interface."""

from __future__ import annotations

import math
from typing import Literal, cast

DEFAULT_TRANSPORT: Literal["stdio"] = "stdio"
OFFICIAL_PORTS = tuple(range(19723, 19744))
EXECUTION_MODEL: Literal["local_user"] = "local_user"
DEFAULT_SCRIPT_TIMEOUT_SECONDS = 300.0


def validate_script_timeout(value: object) -> float | None:
    """Validate a public script timeout without imposing an arbitrary maximum."""
    if value is None:
        return None
    if type(value) not in (int, float):
        raise ValueError("timeout_seconds must be null or a positive finite number")
    try:
        timeout = float(cast(int | float, value))
    except OverflowError as exc:
        raise ValueError("timeout_seconds must be null or a positive finite number") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout_seconds must be null or a positive finite number")
    return timeout
