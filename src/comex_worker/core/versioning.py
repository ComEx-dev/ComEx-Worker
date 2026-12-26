from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

ContractCompatibility = Literal["ok", "warn", "refuse"]

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?$")


@dataclass(frozen=True, slots=True)
class SemVer:
    major: int
    minor: int
    patch: int
    prerelease: tuple[int | str, ...] = ()
    build: str | None = None


def parse_semver(value: str | None) -> SemVer | None:
    if not isinstance(value, str):
        return None
    match = _SEMVER_RE.fullmatch(value)
    if match is None:
        return None
    major, minor, patch = (int(part) for part in match.group(1, 2, 3))
    prerelease: tuple[int | str, ...] = ()
    raw_prerelease = match.group(4)
    if raw_prerelease is not None:
        identifiers = raw_prerelease.split(".")
        if any(not identifier for identifier in identifiers):
            return None
        prerelease = tuple(
            int(identifier) if identifier.isdigit() else identifier for identifier in identifiers
        )
    return SemVer(major, minor, patch, prerelease, match.group(5))


def _compare_semver(left: SemVer, right: SemVer) -> int:
    left_core = (left.major, left.minor, left.patch)
    right_core = (right.major, right.minor, right.patch)
    if left_core != right_core:
        return -1 if left_core < right_core else 1
    if not left.prerelease and not right.prerelease:
        return 0
    if not left.prerelease:
        return 1
    if not right.prerelease:
        return -1
    for left_id, right_id in zip(left.prerelease, right.prerelease, strict=False):
        if left_id == right_id:
            continue
        left_numeric = isinstance(left_id, int)
        right_numeric = isinstance(right_id, int)
        if left_numeric and right_numeric:
            return -1 if int(left_id) < int(right_id) else 1
        if left_numeric != right_numeric:
            return -1 if left_numeric else 1
        return -1 if str(left_id) < str(right_id) else 1
    if len(left.prerelease) == len(right.prerelease):
        return 0
    return -1 if len(left.prerelease) < len(right.prerelease) else 1


def version_in_range(
    version: str | None,
    minimum: str | None = None,
    maximum: str | None = None,
) -> bool:
    """Return whether a version sits in an inclusive-min, exclusive-max window.

    A missing or malformed worker version is never compatible. A missing bound
    means no bound on that side; a declared but malformed bound fails closed.
    """
    parsed = parse_semver(version)
    if parsed is None:
        return False
    if minimum is not None:
        floor = parse_semver(minimum)
        if floor is None or _compare_semver(parsed, floor) < 0:
            return False
    if maximum is not None:
        ceiling = parse_semver(maximum)
        if ceiling is None or _compare_semver(parsed, ceiling) >= 0:
            return False
    return True


def contract_compatibility(version: str | None, pinned: str) -> ContractCompatibility:
    """Exact match is ok; same major drift warns; a different major refuses."""
    expected = parse_semver(pinned)
    observed = parse_semver(version)
    if expected is None or observed is None:
        return "refuse"
    if observed.major != expected.major:
        return "refuse"
    if version != pinned:
        return "warn"
    return "ok"
