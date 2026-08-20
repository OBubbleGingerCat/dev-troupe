---
schema: dev-troupe.design-spec/v1
spec_id: path-inventory
---

# Path Inventory

## Context

Developers and automation often receive a plain list of changed repository paths but need a compact, deterministic summary before deciding which checks or reviewers are relevant. The dev-troupe repository needs a small standalone example that demonstrates a complete Spec-to-Pull-Request flow without relying on third-party packages.

## Goals

- Provide a command-line utility that validates and classifies repository-relative paths.
- Produce deterministic machine-readable output suitable for scripts and tests.
- Keep the example runnable with the Python 3.11 standard library alone.

## Non-goals

- Inspect Git history, filesystem contents, file status, or ignore rules.
- Infer programming languages, ownership, risk, or required CI jobs.
- Support platform-specific absolute path formats beyond rejecting them as invalid input.

## Design

The example lives under `examples/path_inventory/` and exposes a Python command at `examples/path_inventory/path_inventory.py`. The command accepts paths as positional arguments. When no positional paths are supplied, it reads one path per line from standard input. Blank input lines are ignored.

Each accepted path is normalized to forward-slash separators, validated as repository-relative, deduplicated, and placed into exactly one category. The command prints one JSON object to standard output. Category arrays and their paths use a stable order so identical logical input always produces byte-for-byte equivalent JSON apart from the final newline.

Invalid input produces no JSON on standard output, writes a concise diagnostic to standard error, and exits nonzero. Processing is all-or-nothing: one invalid path prevents a partial summary.

## Global constraints

- Runtime code and tests must use only the Python 3.11 standard library.
- The example must not modify files outside `examples/path_inventory/`.

## Feature `path-summary`: Validate and summarize changed paths

### Intent

Give humans and automation one predictable summary of which broad repository areas are touched by a list of paths.

### Design

The five output categories, in order, are `source`, `tests`, `docs`, `config`, and `other`.

A path belongs to `tests` when any path component is `test` or `tests`, or its basename begins with `test_`. A path belongs to `docs` when its first component is `doc` or `docs`. A path belongs to `config` when its basename is one of `pyproject.toml`, `setup.cfg`, `tox.ini`, `ruff.toml`, or `.editorconfig`, or when its first component is `.github`. A path belongs to `source` when its first component is `src`, `lib`, or `app`. Remaining paths belong to `other`. The precedence is tests, docs, config, source, then other.

The JSON object contains every category as an array, including empty categories, followed by `total`, the number of unique accepted paths. Paths inside each category are sorted lexicographically after normalization.

A valid path is nonempty, relative, and remains inside the repository. It must not contain an empty component, `.` component, or `..` component. A leading slash or backslash is invalid. Backslashes within an otherwise relative path are normalized before validation.

### Requirements

- Positional arguments must be used as the complete input when at least one is supplied; otherwise input must come from standard input one line at a time.
- Blank standard-input lines must be ignored, while an empty positional argument must be rejected.
- Duplicate normalized paths must appear only once and count once toward `total`.
- Every valid path must appear in exactly one of the five categories using the defined precedence.
- JSON key order and array order must be deterministic.
- Any invalid path must cause a nonzero exit, a concise standard-error diagnostic identifying the invalid value, and no standard-output summary.
- Automated tests must cover argument input, standard input, normalization, deduplication, every category, precedence, stable ordering, and representative invalid paths.
- `examples/path_inventory/README.md` must document invocation, standard-input mode, output shape, and failure behavior.

### Out of scope

- Symlink resolution, path existence checks, case folding, or Unicode normalization.
