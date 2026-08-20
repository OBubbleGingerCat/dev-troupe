"""Integration tests for the path inventory command."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

COMMAND = Path(__file__).with_name("path_inventory.py")
CATEGORY_KEYS = ["source", "tests", "docs", "config", "other", "total"]


def run_command(*arguments: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(COMMAND), *arguments],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


class PathInventoryTests(unittest.TestCase):
    def assert_success(self, result: subprocess.CompletedProcess[str]) -> dict[str, object]:
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertTrue(result.stdout.endswith("\n"))
        self.assertEqual(result.stdout.count("\n"), 1)
        return json.loads(result.stdout)

    def test_positional_arguments_are_complete_input(self) -> None:
        result = run_command("src/main.py", "README.md", stdin="tests/test_ignored.py\n")

        summary = self.assert_success(result)
        self.assertEqual(summary["source"], ["src/main.py"])
        self.assertEqual(summary["other"], ["README.md"])
        self.assertEqual(summary["tests"], [])
        self.assertEqual(summary["total"], 2)

    def test_stdin_mode_ignores_blank_lines(self) -> None:
        result = run_command(stdin="\nsrc/main.py\n\nREADME.md\n")

        summary = self.assert_success(result)
        self.assertEqual(summary["source"], ["src/main.py"])
        self.assertEqual(summary["other"], ["README.md"])
        self.assertEqual(summary["total"], 2)

    def test_normalizes_deduplicates_and_sorts(self) -> None:
        result = run_command(
            "src\\z.py",
            "src/a.py",
            "src/z.py",
            "src\\a.py",
        )

        summary = self.assert_success(result)
        self.assertEqual(summary["source"], ["src/a.py", "src/z.py"])
        self.assertEqual(summary["total"], 2)

    def test_every_category_and_precedence(self) -> None:
        result = run_command(
            "app/module.py",
            "lib/tests/helper.py",
            "docs/test_examples.md",
            ".github/tests/check.yml",
            "docs/pyproject.toml",
            ".github/workflows/ci.yml",
            "nested/ruff.toml",
            "notes/todo.txt",
        )

        summary = self.assert_success(result)
        self.assertEqual(list(summary), CATEGORY_KEYS)
        self.assertEqual(summary["source"], ["app/module.py"])
        self.assertEqual(
            summary["tests"],
            [".github/tests/check.yml", "docs/test_examples.md", "lib/tests/helper.py"],
        )
        self.assertEqual(summary["docs"], ["docs/pyproject.toml"])
        self.assertEqual(
            summary["config"],
            [".github/workflows/ci.yml", "nested/ruff.toml"],
        )
        self.assertEqual(summary["other"], ["notes/todo.txt"])
        self.assertEqual(summary["total"], 8)

    def test_output_is_byte_for_byte_deterministic(self) -> None:
        first = run_command("z.txt", "src/b.py", "src/a.py")
        second = run_command("src/a.py", "z.txt", "src/b.py")

        self.assert_success(first)
        self.assert_success(second)
        self.assertEqual(first.stdout, second.stdout)
        self.assertEqual(
            first.stdout,
            '{"source":["src/a.py","src/b.py"],"tests":[],"docs":[],"config":[],"other":["z.txt"],"total":3}\n',
        )

    def test_no_stdin_values_produces_empty_summary(self) -> None:
        result = run_command(stdin="\n\n")

        summary = self.assert_success(result)
        self.assertEqual(list(summary), CATEGORY_KEYS)
        self.assertEqual(summary["total"], 0)
        for category in CATEGORY_KEYS[:-1]:
            self.assertEqual(summary[category], [])

    def test_rejects_representative_invalid_paths_atomically(self) -> None:
        invalid_values = (
            "",
            "/absolute.py",
            "\\absolute.py",
            "src//module.py",
            "src/./module.py",
            "src/../module.py",
            "src/module.py/",
            "C:\\absolute.py",
        )

        for invalid in invalid_values:
            with self.subTest(invalid=invalid):
                result = run_command("src/valid.py", invalid)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn("invalid path", result.stderr)
                self.assertIn(repr(invalid), result.stderr)


if __name__ == "__main__":
    unittest.main()
