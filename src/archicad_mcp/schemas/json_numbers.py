"""Bounded JSON numbers with exact canonical decimal round trips."""

from __future__ import annotations

from decimal import Decimal, DecimalException
from typing import Final

from archicad_mcp.schemas.semver import SAFE_INTEGER_MAXIMUM

MAX_JSON_NUMBER_LENGTH: Final[int] = 128


class JsonNumberError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def parse_number(raw: str) -> int | float:
    if len(raw) > MAX_JSON_NUMBER_LENGTH:
        raise JsonNumberError("numeric-literal-too-long")
    try:
        value = Decimal(raw)
        if not value.is_finite():
            raise JsonNumberError("numeric-literal-out-of-range")
        if value.is_zero():
            return 0
        integral = value == value.to_integral_value()
        if value.copy_abs() > SAFE_INTEGER_MAXIMUM:
            raise JsonNumberError("integer-out-of-range" if integral else "fractional-out-of-range")
        if integral:
            return int(value)
        if value.adjusted() < -324:
            raise JsonNumberError("fractional-underflow")
        converted = float(value)
        if converted == 0:
            raise JsonNumberError("fractional-underflow")
        if Decimal(repr(converted)) != value:
            raise JsonNumberError("fractional-precision-loss")
        return converted
    except (DecimalException, OverflowError) as exc:
        raise JsonNumberError("numeric-literal-out-of-range") from exc
