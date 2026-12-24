"""Adapted from sideboard (Apache-2.0). Retain useful bounded stderr lines."""

import re
from collections import deque

_NOISE_LINE = re.compile(
    r"^(?:node\.js v\d+(?:\.\d+)*\s*|"
    r"\(node:\d+\)\s+\S*warning\b.*|"
    r"\(use `node --trace-warnings.*|"
    r"reconnecting(?:\.{3}|\s+\d+/\d+.*)?)$",
    re.I,
)


class StderrLines:
    def __init__(self) -> None:
        self.lines: deque[str] = deque(maxlen=12)
        self.fatal: str | None = None
        self.pending = b""

    def feed(self, chunk: bytes, *, max_bytes: int = 4096) -> bytes:
        self.pending += chunk
        while b"\n" in self.pending:
            line, _, self.pending = self.pending.partition(b"\n")
            self._add(line.decode("utf-8", "replace"))
        if len(self.pending) > max_bytes:
            self.pending = self.pending[-max_bytes:]
        lines = list(self.lines)
        fatal_bytes = b""
        if self.fatal and self.fatal not in lines:
            fatal_bytes = (self.fatal + "\n").encode()[: min(512, max_bytes)]
        elif self.fatal:
            lines = [line for line in lines if line != self.fatal]
            fatal_bytes = (self.fatal + "\n").encode()[: min(512, max_bytes)]
        if not fatal_bytes and not lines and not self.pending:
            return b""
        tail = (("\n".join(lines) + "\n").encode() if lines else b"") + self.pending
        room = max(0, max_bytes - len(fatal_bytes))
        return fatal_bytes + (tail[-room:] if room else b"")

    def _add(self, line: str) -> None:
        lowered = line.lower()
        if _NOISE_LINE.match(line.strip()):
            return
        if any(
            marker in lowered
            for marker in ("fatal error", "heap out of memory", "err_module_not_found")
        ):
            self.fatal = line
        self.lines.append(line)
