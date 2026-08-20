# Path Inventory

`path_inventory.py` validates repository-relative paths and emits one deterministic JSON summary using only the Python 3.11 standard library.

Pass one or more paths as positional arguments:

```console
$ python3 examples/path_inventory/path_inventory.py src/main.py tests/test_main.py README.md
{"source":["src/main.py"],"tests":["tests/test_main.py"],"docs":[],"config":[],"other":["README.md"],"total":3}
```

With no positional arguments, the command reads one path per standard-input line. Empty lines are ignored:

```console
$ printf 'docs/guide.md\n\n.github/workflows/ci.yml\n' | python3 examples/path_inventory/path_inventory.py
{"source":[],"tests":[],"docs":["docs/guide.md"],"config":[".github/workflows/ci.yml"],"other":[],"total":2}
```

## Output and classification

Backslashes inside relative paths are normalized to `/`, then duplicate normalized paths are removed. Every accepted path appears once. The JSON keys always occur in this order: `source`, `tests`, `docs`, `config`, `other`, `total`. Every category is present, its paths are sorted lexicographically, and `total` is the number of unique paths.

Classification uses this precedence:

1. `tests`: any component is `test` or `tests`, or the basename starts with `test_`.
2. `docs`: the first component is `doc` or `docs`.
3. `config`: the basename is `pyproject.toml`, `setup.cfg`, `tox.ini`, `ruff.toml`, or `.editorconfig`, or the first component is `.github`.
4. `source`: the first component is `src`, `lib`, or `app`.
5. `other`: all remaining paths.

## Invalid input

Paths must be nonempty and repository-relative. Leading `/` or `\\`, Windows drive paths, and paths containing empty, `.`, or `..` components are invalid. If any input is invalid, the command writes a diagnostic identifying that value to standard error, exits nonzero, and writes nothing to standard output. Validation is all-or-nothing, so a failure never emits a partial summary.

Run the automated tests with:

```console
$ python3 -m unittest examples/path_inventory/test_path_inventory.py
```
