"""Adapted from paradev (MIT) and sideboard (Apache-2.0). Safe process-group discovery."""

from __future__ import annotations

import errno
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class ProcessRow:
    pid: int
    ppid: int
    pgid: int
    lstart: str


def parse_process_table(text: str) -> list[ProcessRow]:
    rows = []
    for line in text.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) != 4:
            continue
        try:
            rows.append(ProcessRow(int(parts[0]), int(parts[1]), int(parts[2]), parts[3]))
        except ValueError:
            continue
    return rows


def read_process_table() -> list[ProcessRow] | None:
    try:
        result = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,pgid=,lstart="],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_process_table(result.stdout)


def pid_alive(pid: int, probe: Callable = os.kill) -> bool:
    if pid <= 1:
        return False
    try:
        probe(pid, 0)
    except OSError as exc:
        return exc.errno != errno.ESRCH
    return True


def protected_groups(rows: list[ProcessRow], pid: int) -> tuple[set[int], set[int]]:
    by_pid = {row.pid: row for row in rows}
    pids, groups = {1}, {1, os.getpgrp()}
    while pid > 1 and pid not in pids:
        pids.add(pid)
        row = by_pid.get(pid)
        if row is None:
            break
        groups.add(row.pgid)
        pid = row.ppid
    return pids, groups


def collect_signal_plan(
    root: int,
    rows: list[ProcessRow] | None,
    known_pgids: set[int],
    protected_pids: set[int],
    protected_pgids: set[int],
    *,
    root_start: str | None = None,
) -> tuple[set[int], dict[int, str]]:
    if rows is None or root <= 1 or root in protected_pids:
        return set(), {}
    root_row = next((row for row in rows if row.pid == root), None)
    if root_start and root_row and root_row.lstart != root_start:
        return set(), {}
    descendants = {root}
    while True:
        added = {row.pid for row in rows if row.ppid in descendants} - descendants
        if not added:
            break
        descendants.update(added)
    blocked = protected_pgids | {row.pgid for row in rows if row.pid in protected_pids}
    leaders = {
        row.pgid
        for row in rows
        if ((row.pid == row.pgid and row.pid in descendants) or row.pgid in known_pgids)
        and row.pgid > 1
        and row.pgid not in blocked
    }
    known_pgids.update(leaders)
    direct = {
        row.pid: row.lstart
        for row in rows
        if row.pid in descendants
        and row.pid not in protected_pids
        and row.pid > 1
        and row.pgid in blocked
    }
    return leaders, direct


def collect_signal_targets(
    root: int,
    rows: list[ProcessRow] | None,
    known_pgids: set[int],
    protected_pids: set[int],
    protected_pgids: set[int],
    *,
    root_start: str | None = None,
) -> set[int]:
    return collect_signal_plan(
        root, rows, known_pgids, protected_pids, protected_pgids, root_start=root_start
    )[0]
