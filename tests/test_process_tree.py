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


def test_cancel_during_initial_snapshot_cleans_up_child(tmp_path) -> None:
    import asyncio
    import contextlib
    import os
    import signal
    import sys
    from threading import Event

    import pytest

    from onechat.executors.process_tree import read_process_table

    entered, release = Event(), Event()
    calls = []

    def reader():
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            release.wait(5)
        return read_process_table()

    async def scenario():
        pid_file = tmp_path / "pid"
        runner = AsyncProcessRunner(process_table_reader=reader)
        script = (
            "import os,time,pathlib; "
            "pathlib.Path('pid').write_text(str(os.getpid())); time.sleep(30)"
        )
        task = asyncio.create_task(
            runner.run([sys.executable, "-c", script], tmp_path, None, None, 40, lambda _: None)
        )
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            for _ in range(100):
                if pid_file.exists():
                    break
                await asyncio.sleep(0.02)
            pid = int(pid_file.read_text())
            task.cancel()
            release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
        finally:
            release.set()
            if pid_file.exists():
                with contextlib.suppress(ProcessLookupError):
                    os.kill(int(pid_file.read_text()), signal.SIGKILL)

    asyncio.run(scenario())


def test_terminate_group_waits_unreaped_and_falls_back_when_ps_fails() -> None:
    from onechat.executors.process_tree import ProcessRow

    class FakeProc:
        def __init__(self) -> None:
            self.pid = 99999
            self.returncode: int | None = None
            self.waited = 0

        async def wait(self) -> int:
            self.waited += 1
            self.returncode = -15
            return -15

    proc = FakeProc()
    runner = AsyncProcessRunner(process_table_reader=lambda: None)
    runner._trees[proc.pid] = ("Mon Dec 21 08:25:20 2026", {proc.pid}, {1}, {1})

    async def scenario() -> None:
        targets = await runner._targets(proc.pid, unreaped=True)
        assert targets == {proc.pid}
        await runner._terminate_group(proc)  # type: ignore[arg-type]
        assert proc.waited >= 1
        assert proc.returncode == -15

    asyncio.run(scenario())
    # Verify protected groups stay excluded even when ps returns None.
    runner2 = AsyncProcessRunner(process_table_reader=lambda: None)
    runner2._trees[42] = ("Mon Dec 21 08:25:20 2026", {42, 99}, {1}, {1, 99})
    assert asyncio.run(runner2._targets(42, unreaped=True)) == {42}
    rows = [ProcessRow(42, 1, 42, "Mon Dec 21 08:25:20 2026")]
    assert rows[0].pid == 42


def test_timeout_terminates_group_exactly_once(tmp_path) -> None:
    calls = 0
    runner = AsyncProcessRunner()
    orig = runner._terminate_group

    async def spy(proc):
        nonlocal calls
        calls += 1
        await orig(proc)

    runner._terminate_group = spy  # type: ignore[method-assign]
    result = asyncio.run(
        runner.run(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            tmp_path,
            None,
            None,
            1,
            lambda _: None,
        )
    )
    assert result.timed_out is True
    assert calls == 1


def test_stderr_noise_filter_keeps_reconnecting_error_and_empty_noise() -> None:
    from onechat.executors.process_stderr import StderrLines

    s = StderrLines()
    assert s.feed(b"Error: failed while reconnecting to proxy: connection refused\n") == (
        b"Error: failed while reconnecting to proxy: connection refused\n"
    )
    only_noise = StderrLines()
    assert only_noise.feed(b"Node.js v23.6.0\n(node:12) Warning: test\n") == b""


def test_terminate_group_kills_union_and_exited_leader_when_ps_fails(monkeypatch) -> None:
    import signal

    killed: list[tuple[int, int]] = []
    monkeypatch.setattr("os.killpg", lambda pgid, sig: killed.append((pgid, sig)))

    class ExitedProc:
        pid = 55555
        returncode = 0

        async def wait(self) -> int:
            return 0

    # Exited leader + ps failure must still SIGKILL known leader group.
    runner = AsyncProcessRunner(process_table_reader=lambda: None)
    runner._trees[55555] = ("Mon Dec 21 08:25:20 2026", {55555}, {1}, {1})
    asyncio.run(runner._terminate_group(ExitedProc()))  # type: ignore[arg-type]
    assert (55555, signal.SIGKILL) in killed

    # Group seen in pass 1 but absent from pass 2 must still receive SIGKILL.
    killed.clear()
    passes = iter([{55555, 66666}, {55555}])
    runner2 = AsyncProcessRunner(process_table_reader=lambda: [])
    runner2._trees[55555] = ("Mon Dec 21 08:25:20 2026", {55555, 66666}, {1}, {1})

    async def fake_targets(_pid: int, *, unreaped: bool = False) -> set[int]:
        return next(passes)

    runner2._targets = fake_targets  # type: ignore[method-assign]
    asyncio.run(runner2._terminate_group(ExitedProc()))  # type: ignore[arg-type]
    assert (66666, signal.SIGKILL) in killed


def test_empty_ps_table_falls_back_and_fatal_survives_long_stderr() -> None:
    from onechat.executors.process_stderr import StderrLines

    runner = AsyncProcessRunner(process_table_reader=lambda: [])
    runner._trees[42424] = ("Mon Dec 21 08:25:20 2026", {42424}, {1}, {1})
    assert asyncio.run(runner._targets(42424, unreaped=True)) == {42424}

    s = StderrLines()
    s.feed(b"FATAL ERROR: heap out of memory\n")
    tail = b""
    for i in range(20):
        tail = s.feed(f"line {i}: {'x' * 350}\n".encode())
    assert len(tail) <= 4096
    assert b"FATAL ERROR: heap out of memory" in tail


def test_terminate_untracked_reaps_killed_process(monkeypatch) -> None:
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr("os.getpgid", lambda pid: pid)
    monkeypatch.setattr("os.killpg", lambda pgid, sig: killed.append((pgid, sig)))

    class LiveProc:
        def __init__(self) -> None:
            self.pid = 77777
            self.returncode: int | None = None
            self.waited = 0

        async def wait(self) -> int:
            self.waited += 1
            self.returncode = -15
            return -15

    proc = LiveProc()
    runner = AsyncProcessRunner()
    asyncio.run(runner._terminate_untracked(proc))  # type: ignore[arg-type]
    assert proc.waited >= 1
    assert proc.returncode == -15


def test_signal_plan_never_signals_foreign_groups_and_rechecks_child_start(monkeypatch) -> None:
    import signal

    from onechat.executors.process_tree import ProcessRow, collect_signal_plan

    rows = [
        ProcessRow(55555, 1, 55555, "root"),
        ProcessRow(55556, 55555, 99999, "child"),
        ProcessRow(99998, 1, 99999, "protected"),
        ProcessRow(55557, 55555, 77777, "foreign"),
    ]
    groups, direct = collect_signal_plan(55555, rows, {55555}, {1, 99998}, {1, 99999})
    assert groups == {55555}
    assert direct == {55556: "child"}
    signals = []
    monkeypatch.setattr("os.killpg", lambda pid, sig: signals.append(("group", pid, sig)))
    monkeypatch.setattr("os.kill", lambda pid, sig: signals.append(("pid", pid, sig)))
    passes = iter(
        [rows, [r if r.pid != 55556 else ProcessRow(55556, 55555, 99999, "reused") for r in rows]]
    )
    runner = AsyncProcessRunner(process_table_reader=lambda: next(passes))
    runner._trees[55555] = ("root", {55555}, {1, 99998}, {1, 99999})

    class Proc:
        pid = 55555
        returncode = 0

    asyncio.run(runner._terminate_group(Proc()))  # type: ignore[arg-type]
    assert ("group", 55555, signal.SIGTERM) in signals
    assert ("group", 55555, signal.SIGSTOP) in signals
    assert ("group", 55555, signal.SIGKILL) in signals
    assert not any(pid in (99999, 77777, 55556) for _, pid, _ in signals)


def test_terminate_group_kills_targets_even_when_second_scan_empty(monkeypatch) -> None:
    import signal

    signals = []
    monkeypatch.setattr("os.killpg", lambda pid, sig: signals.append((pid, sig)))
    passes = iter([{55555}, set()])
    runner = AsyncProcessRunner(process_table_reader=lambda: [])
    runner._trees[55555] = ("root", {55555}, {1}, {1})

    async def fake_targets(_pid: int, *, unreaped: bool = False) -> set[int]:
        return next(passes)

    runner._targets = fake_targets  # type: ignore[method-assign]

    class Proc:
        pid = 55555
        returncode = 0

    asyncio.run(runner._terminate_group(Proc()))  # type: ignore[arg-type]
    assert (55555, signal.SIGTERM) in signals
    assert (55555, signal.SIGSTOP) in signals
    assert (55555, signal.SIGKILL) in signals


def test_signal_plan_keeps_known_pgid_when_leader_exited() -> None:
    from onechat.executors.process_tree import ProcessRow, collect_signal_plan

    rows = [ProcessRow(55556, 1, 55555, "child")]
    groups, direct = collect_signal_plan(55555, rows, {55555}, {1}, {1})
    assert groups == {55555}
    assert direct == {}


def test_terminate_group_skips_direct_sigkill_when_second_ps_fails(monkeypatch) -> None:
    import signal

    from onechat.executors.process_tree import ProcessRow

    rows = [
        ProcessRow(55555, 1, 55555, "root"),
        ProcessRow(55556, 55555, 99999, "child"),
        ProcessRow(99998, 1, 99999, "protected"),
    ]
    scans = iter([rows, None])
    direct_killed: list[tuple[int, int]] = []
    monkeypatch.setattr("os.killpg", lambda pid, sig: None)
    monkeypatch.setattr("os.kill", lambda pid, sig: direct_killed.append((pid, sig)))
    runner = AsyncProcessRunner(process_table_reader=lambda: next(scans))
    runner._trees[55555] = ("root", {55555}, {1, 99998}, {1, 99999})

    class Proc:
        pid = 55555
        returncode = 0

    asyncio.run(runner._terminate_group(Proc()))  # type: ignore[arg-type]
    assert direct_killed == []
    assert signal.SIGKILL == 9
