"""Process tree safety and bounded drain contracts."""

import asyncio
import errno
import sys

from onechat.executors.process import AsyncProcessRunner


def test_process_table_and_protected_groups() -> None:
    from onechat.executors.process_tree import collect_signal_targets, parse_process_table

    rows = parse_process_table(
        "1 0 1 Mon Dec 21 08:25:20 2026\n"
        "20 1 20 Mon Dec 21 08:25:21 2026\n"
        "21 20 21 Mon Dec 21 08:25:22 2026\n"
        "22 21 22 Mon Dec 21 08:25:23 2026\n"
        "23 20 10 Mon Dec 21 08:25:24 2026"
    )
    assert rows[0].lstart == "Mon Dec 21 08:25:20 2026"
    known = set()
    targets = collect_signal_targets(20, rows, known, {1, 10}, {1, 10})
    assert targets == {20, 21, 22}
    reparented = [row for row in rows if row.pid != 21]
    assert 22 in collect_signal_targets(20, reparented, known, {1, 10}, {1, 10})
    reused = parse_process_table("20 1 20 Tue Dec 22 08:25:21 2026")
    assert not collect_signal_targets(
        20, reused, known, {1, 10}, {1, 10}, root_start=rows[1].lstart
    )


def test_process_probe_permission_denied_is_alive() -> None:
    from onechat.executors.process_tree import pid_alive

    def denied(pid, sig):
        raise PermissionError(errno.EPERM, "denied")

    def missing(pid, sig):
        raise ProcessLookupError(errno.ESRCH, "missing")

    assert pid_alive(20, denied)
    assert not pid_alive(20, missing)
    assert not pid_alive(0, denied)


def test_leader_exit_drains_then_cleans_inherited_pipes(tmp_path) -> None:
    runner = AsyncProcessRunner()
    program = (
        "import subprocess,sys; "
        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)']); "
        "print('completed',flush=True)"
    )
    result = asyncio.run(
        runner.run([sys.executable, "-c", program], tmp_path, None, None, 5, lambda _: None)
    )
    assert not result.timed_out and result.exit_code == 0
    assert "completed" in result.stdout_lines


def test_stderr_retains_fatal_line_after_noise(tmp_path) -> None:
    runner = AsyncProcessRunner()
    program = (
        "import sys; print('FATAL ERROR: heap out of memory',file=sys.stderr); "
        "[print('(node:123) Warning: reconnecting...',file=sys.stderr) for _ in range(100)]"
    )
    result = asyncio.run(
        runner.run([sys.executable, "-c", program], tmp_path, None, None, 5, lambda _: None)
    )
    assert "FATAL ERROR" in result.stderr_tail
    assert "reconnecting" not in result.stderr_tail
