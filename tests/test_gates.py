from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from dev_troupe.gates import CommandGate


def test_command_gate_reports_failure_without_a_shell(tmp_path: Path) -> None:
    gate = CommandGate(
        (
            sys.executable,
            "-c",
            "import sys; print('gate detail'); raise SystemExit(3)",
        )
    )

    result = asyncio.run(gate.run(tmp_path))

    assert not result.passed
    assert result.diagnostics == ("gate detail",)
