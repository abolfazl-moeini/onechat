"""Adapted from sideboard (Apache-2.0). Retain useful bounded stderr lines."""

from collections import deque


class StderrLines:
    def __init__(self) -> None:
        self.lines: deque[str] = deque(maxlen=12)
        self.fatal: str | None = None
        self.pending = b""

    def feed(self, chunk: bytes) -> bytes:
        self.pending += chunk
        while b"\n" in self.pending:
            line, _, self.pending = self.pending.partition(b"\n")
            self._add(line.decode("utf-8", "replace"))
        if len(self.pending) > 4096:
            self.pending = self.pending[-4096:]
        lines = list(self.lines)
        if self.fatal and self.fatal not in lines:
            lines.insert(0, self.fatal)
        return ("\n".join(lines) + "\n").encode() + self.pending

    def _add(self, line: str) -> None:
        lowered = line.lower()
        if any(
            noise in lowered
            for noise in ("node.js v", "(node:", "--trace-warnings", "reconnecting")
        ):
            return
        if any(
            marker in lowered
            for marker in ("fatal error", "heap out of memory", "err_module_not_found")
        ):
            self.fatal = line
        self.lines.append(line)
