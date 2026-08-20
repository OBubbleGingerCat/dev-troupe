#!/usr/bin/env python3
"""Validate and categorize repository-relative paths."""

from __future__ import annotations

import json
import ntpath
import sys
from collections.abc import Iterable

CATEGORIES = ("source", "tests", "docs", "config", "other")
CONFIG_BASENAMES = {
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    "ruff.toml",
    ".editorconfig",
}


class InvalidPath(ValueError):
    """Raised when an input is not a repository-relative path."""

    def __init__(self, value: str) -> None:
        super().__init__(f"invalid path: {value!r}")


def normalize_path(value: str) -> str:
    """Normalize separators and validate one repository-relative path."""
    normalized = value.replace("\\", "/")
    drive, _ = ntpath.splitdrive(normalized)
    components = normalized.split("/")

    if (
        not normalized
        or normalized.startswith("/")
        or drive
        or any(component in {"", ".", ".."} for component in components)
    ):
        raise InvalidPath(value)

    return normalized


def classify(path: str) -> str:
    """Return the highest-precedence category for a normalized path."""
    components = path.split("/")
    first = components[0]
    basename = components[-1]

    if "test" in components or "tests" in components or basename.startswith("test_"):
        return "tests"
    if first in {"doc", "docs"}:
        return "docs"
    if basename in CONFIG_BASENAMES or first == ".github":
        return "config"
    if first in {"src", "lib", "app"}:
        return "source"
    return "other"


def summarize(values: Iterable[str]) -> dict[str, list[str] | int]:
    """Validate all values and return a deterministic category summary."""
    normalized_paths = {normalize_path(value) for value in values}
    summary: dict[str, list[str] | int] = {category: [] for category in CATEGORIES}

    for path in sorted(normalized_paths):
        category = classify(path)
        paths = summary[category]
        assert isinstance(paths, list)
        paths.append(path)

    summary["total"] = len(normalized_paths)
    return summary


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    values = arguments if arguments else [line for line in sys.stdin.read().splitlines() if line]

    try:
        summary = summarize(values)
    except InvalidPath as error:
        print(error, file=sys.stderr)
        return 2

    print(json.dumps(summary, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
