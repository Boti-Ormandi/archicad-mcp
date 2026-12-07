"""SemVer precedence and strict release identity validation."""

from itertools import pairwise

import pytest

from archicad_mcp.schemas.semver import SemverValidationError, compare_semver, validate_semver


def test_semver_precedence() -> None:
    ordered = (
        "1.0.0-alpha",
        "1.0.0-alpha.1",
        "1.0.0-alpha.beta",
        "1.0.0-beta",
        "1.0.0-beta.2",
        "1.0.0-beta.11",
        "1.0.0-rc1",
        "1.0.0",
        "1.0.1",
        "1.9.0",
        "1.10.0",
        "2.0.0",
    )
    for earlier, later in pairwise(ordered):
        assert compare_semver(earlier, later) < 0
        assert compare_semver(later, earlier) > 0
    assert compare_semver("1.0.0-rc1", "1.0.0-rc1") == 0


def test_large_numeric_components_order_without_precision_loss() -> None:
    assert compare_semver("1.2.9007199254740992", "1.2.9007199254740993") < 0
    assert compare_semver("1.0.0-2", "1.0.0-10") < 0
    assert compare_semver("1.0.0-10", "1.0.0-a1") < 0
    assert compare_semver("1.2." + "9" * 20, "1.2.1" + "0" * 20) < 0


@pytest.mark.parametrize(
    "value",
    [
        "1.2",
        "v1.2.3",
        "1.2.3 ",
        "01.2.3",
        "1.2.3-alpha.01",
        "1.2.3-alpha..1",
        "1.2.3-alpha_1",
        "1.2.3+build",
        None,
    ],
)
def test_invalid_release_identities_are_refused(value: object) -> None:
    with pytest.raises(SemverValidationError) as caught:
        validate_semver(value)
    assert caught.value.code == "semver"
