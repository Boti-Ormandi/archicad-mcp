"""Validation of script timeout values not exercised by MCP protocol tests."""

import math

import pytest

from archicad_mcp.config import validate_script_timeout


@pytest.mark.parametrize("value", [math.nan, math.inf, -1, "5", 10**400])
def test_timeout_requires_a_positive_finite_number(value: object) -> None:
    with pytest.raises(ValueError, match="positive finite number"):
        validate_script_timeout(value)


def test_large_finite_timeout_has_no_arbitrary_cap() -> None:
    assert validate_script_timeout(1_000_000) == 1_000_000.0
