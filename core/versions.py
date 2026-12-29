"""Wording and naming for runs that add several versions of a library at once."""

from __future__ import annotations

import hashlib

MAX_LISTED_VERSIONS = 5
MAX_BRANCH_VERSIONS_LENGTH = 80


def format_versions(versions: list[str], prefix: str = "") -> str:
    """List versions in a sentence: "1.0", "1.0 and 1.1" or "1.0, 1.1 and 1.2" """
    names = [f"{prefix}{version}" for version in versions]
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def summarise_versions(versions: list[str], prefix: str = "") -> str:
    """Like format_versions, but short enough for a PR title however many versions there are"""
    if len(versions) <= MAX_LISTED_VERSIONS:
        return format_versions(versions, prefix)
    shown = ", ".join(f"{prefix}{version}" for version in versions[: MAX_LISTED_VERSIONS - 1])
    return f"{shown} and {len(versions) - MAX_LISTED_VERSIONS + 1} more versions"


def describe_versions(versions: list[str]) -> str:
    """ "version 1.0" or "versions 1.0 and 1.1", for PR descriptions"""
    return f"{'version' if len(versions) == 1 else 'versions'} {format_versions(versions)}"


def branch_versions(versions: list[str]) -> str:
    """The versions part of a branch name, unique to this set of versions"""
    joined = "-".join(versions)
    if len(joined) <= MAX_BRANCH_VERSIONS_LENGTH:
        return joined
    digest = hashlib.sha256(joined.encode()).hexdigest()[:8]
    return f"{versions[0]}-and-{len(versions) - 1}-more-{digest}"
