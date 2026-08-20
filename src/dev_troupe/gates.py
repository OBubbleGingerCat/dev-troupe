from __future__ import annotations

import asyncio
from pathlib import Path

from .domain import GateResult
from .ports import GatePort


class CommandGate(GatePort):
    def __init__(self, command: tuple[str, ...]) -> None:
        if not command:
            raise ValueError("gate command must not be empty")
        self.command = command

    async def run(self, workspace: Path) -> GateResult:
        process = await asyncio.create_subprocess_exec(
            *self.command,
            cwd=workspace,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        if process.returncode == 0:
            return GateResult(passed=True)
        diagnostics = _diagnostics(stdout, stderr)
        return GateResult(
            passed=False,
            diagnostics=diagnostics or (f"gate exited with {process.returncode}",),
        )


def _diagnostics(stdout: bytes, stderr: bytes) -> tuple[str, ...]:
    combined = b"\n".join(value for value in (stdout, stderr) if value)
    text = combined.decode("utf-8", errors="replace")
    lines = [line for line in text.splitlines() if line.strip()]
    return tuple(lines[-100:])
