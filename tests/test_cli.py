"""The command line: exit codes, text and JSON output of check, status and verify."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from conftest import EXAMPLE, HOUSEKEEPING, ConfigWriter, FakeHost
from coreward import __version__, cli, system
from coreward.cli import ExitCode, main
from coreward.system import (
    CORE_CLASS_MSR,
    IGPU_MASK_MSR,
    WAY_MASK_MSR,
    read_request,
    write_status,
)


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    """Run the CLI in-process and return its exit code and stdout."""
    code = main(list(argv))
    return code, capsys.readouterr().out


def test_check_passes_on_the_example(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(capsys, "check", "--config", str(EXAMPLE))
    assert code == ExitCode.OK
    assert "ok    mode tracking: Camera acquisition, tracking loop and mirror" in out
    assert "core 2 0xe00" in out


def test_check_json_is_one_document(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(capsys, "check", "--config", str(EXAMPLE), "--json")
    report = json.loads(out)
    assert code == ExitCode.OK and report["ok"]
    assert report["modes"][0]["cache"]["cores"]["2"] == "0xe00"


def test_check_fails_on_a_bad_mode(
    capsys: pytest.CaptureFixture[str], write_config: ConfigWriter
) -> None:
    path = write_config('[[modes.test.thread]]\nname = "a"\npolicy = "fifo"\npriority = 0\n')
    code, out = run(capsys, "check", "--config", str(path))
    assert code == ExitCode.INVALID
    assert "FAIL  mode test" in out and "priority must be 1-99" in out


def test_check_fails_on_an_unreadable_file(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(capsys, "check", "--config", str(Path("/nonexistent/coreward.toml")))
    assert code == ExitCode.INVALID
    assert "cannot read" in out


def test_the_package_runs_as_a_program() -> None:
    command = [sys.executable, "-m", "coreward", "check", "--config", str(EXAMPLE)]
    assert subprocess.run(command, capture_output=True, check=False).returncode == ExitCode.OK


def test_version_prints_the_package_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        main(["--version"])
    assert raised.value.code == ExitCode.OK
    assert capsys.readouterr().out == f"coreward {__version__}\n"


def test_bad_arguments_exit_with_error_not_refused() -> None:
    with pytest.raises(SystemExit) as raised:
        main(["check", "--bogus"])
    assert raised.value.code == ExitCode.ERROR


# Status and verify


NIC = "mlx5_comp0@pci:0000:02:00.1"


def tracking_host(host: FakeHost) -> FakeHost:
    """Fill a fake host so that it matches the example's tracking mode, cache aside."""
    host.isolate("1-5")
    host.process(500)
    host.thread(500, 500, "camera")
    host.thread(500, 501, "cam:acq", cpus="2", policy=1, priority=70)
    host.process(600, "0::/system.slice/tracking.service\n")
    host.thread(600, 601, "track:loop", cpus="3", policy=1, priority=60)
    host.irq(205, NIC, "6-13")
    return host


def inspect(capsys: pytest.CaptureFixture[str], host: FakeHost, *argv: str) -> tuple[int, str]:
    """Run a command against the fake host and the example config."""
    return run(capsys, *argv, "--config", str(EXAMPLE), "--root", str(host.root))


def daemon_status(host: FakeHost, mode: str = "tracking", **fields: object) -> None:
    """Publish a status as a running daemon would."""
    (host.root / "run/coreward").mkdir(parents=True, exist_ok=True)
    status = {"mode": mode, "request": None, "updated": time.time(), "pid": os.getpid()}
    write_status(status | {"audit_interval_s": 2.0, "problems": []} | fields, host.root)


STOPPED = "warning [daemon-stopped] daemon: coreward is not running, so nothing is kept in place"


def test_status_shows_each_item_and_the_problems(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost
) -> None:
    code, out = inspect(capsys, tracking_host(fake_host), "status")
    assert code == ExitCode.OK
    assert out.splitlines() == [
        "host example, mode tracking (default; daemon not running)",
        "ok    cam:acq tid 501                      core 2, fifo 70",
        "ok    track:loop tid 601                   core 3, fifo 60",
        f"ok    irq 205 {NIC}  cores 6-13",
        "warning [cache-unavailable] cache: no /dev/cpu/<n>/msr: the msr module is not loaded",
        STOPPED,
    ]


def test_status_and_verify_show_the_core_an_interrupt_fires_on(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost
) -> None:
    fake_host.irq(206, NIC.replace("comp0", "comp1"), "1", effective="1")
    tracking_host(fake_host).irq(207, NIC.replace("comp0", "comp2"), "6-13", effective="9")
    _, out = inspect(capsys, fake_host, "status")
    assert f"irq 207 {NIC.replace('comp0', 'comp2')}  cores 6-13, fires on core 9" in out
    _, out = inspect(capsys, fake_host, "verify")
    assert (
        f"irq 206 {NIC.replace('comp0', 'comp1')}  core 1, fires on core 1; expected cores 6-13"
        in out
    )


def test_status_shows_the_daemon_and_its_problems(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost
) -> None:
    managed = {"level": "error", "code": "irq-managed", "item": f"irq 205 {NIC}", "message": "x"}
    daemon_status(tracking_host(fake_host), problems=[managed])
    code, out = inspect(capsys, fake_host, "status")
    assert code == ExitCode.OK
    assert out.splitlines()[0] == f"host example, mode tracking (daemon pid {os.getpid()})"
    assert out.splitlines()[-1] == f"error [irq-managed] irq 205 {NIC}: x"
    code, _ = inspect(capsys, fake_host, "verify")
    assert code == ExitCode.MISMATCH


def test_status_shows_the_cache_when_its_registers_can_be_read(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    masks = [0x03F, 0xE00, 0x180, 0x040, 0xFFF, 0xFFF]
    package = min(HOUSEKEEPING)
    values = {(package, WAY_MASK_MSR + clos): mask for clos, mask in enumerate(masks)}
    values[package, IGPU_MASK_MSR] = 0x03F
    values |= {(core, CORE_CLASS_MSR): {2: 1, 3: 2, 4: 3}.get(core, 0) << 32 for core in range(14)}
    monkeypatch.setattr(
        system, "msr_reader", lambda root: lambda core, address: values[core, address]
    )
    daemon_status(tracking_host(fake_host))
    code, out = inspect(capsys, fake_host, "verify", "--strict")
    assert code == ExitCode.OK
    values[3, CORE_CLASS_MSR] = 0
    code, out = inspect(capsys, fake_host, "status")
    assert (
        out.splitlines()[-1]
        == "FAIL  cache                                core 3 class 0; expected core 3 class 2"
    )


def test_status_follows_the_requested_mode(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost
) -> None:
    tracking_host(fake_host).request("engineering")
    code, out = inspect(capsys, fake_host, "status", "--json")
    report = json.loads(out)
    assert code == ExitCode.OK
    assert (report["mode"], report["origin"]) == ("engineering", "requested; daemon not running")
    assert [item["item"] for item in report["items"]] == ["track:loop tid 601"]


def test_verify_passes_with_warnings_unless_strict(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost
) -> None:
    tracking_host(fake_host)
    code, out = inspect(capsys, fake_host, "verify")
    assert code == ExitCode.OK
    assert out.startswith("ok    host example, mode tracking\nwarning [cache-unavailable]")
    code, _ = inspect(capsys, fake_host, "verify", "--strict")
    assert code == ExitCode.MISMATCH


def test_verify_fails_and_lists_what_differs(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost
) -> None:
    tracking_host(fake_host).thread(600, 602, "track:loop", cpus="9", policy=1, priority=60)
    code, out = inspect(capsys, fake_host, "verify", "--json")
    report = json.loads(out)
    assert code == ExitCode.MISMATCH and not report["ok"]
    assert report["items"] == [
        {
            "item": "track:loop tid 602",
            "ok": False,
            "found": "core 9, fifo 60",
            "expected": "core 3, fifo 60",
        }
    ]


def test_status_refuses_an_unknown_requested_mode(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost
) -> None:
    fake_host.request("observing")
    code, out = inspect(capsys, fake_host, "status")
    assert code == ExitCode.INVALID
    assert "active mode 'observing' is not in the config" in out


def test_status_refuses_an_invalid_config(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost, write_config: ConfigWriter
) -> None:
    path = write_config('[[modes.test.thread]]\nname = "a"\npolicy = "fifo"\npriority = 0\n')
    root = str(fake_host.root)
    code, out = run(capsys, "verify", "--config", str(path), "--root", root)
    assert code == ExitCode.INVALID and "priority must be 1-99" in out
    code, out = run(capsys, "status", "--config", "/nonexistent.toml", "--root", root)
    assert code == ExitCode.INVALID and "cannot read" in out


# Mode and run


def acknowledge(host: FakeHost, problems: list[dict[str, str]] | None = None) -> threading.Thread:
    """Start a stand-in daemon that applies the next mode request it sees."""

    def serve() -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if request := read_request(host.root):
                daemon_status(
                    host, request.name, request=list(request.stamp), problems=problems or []
                )
                return
            time.sleep(0.01)

    server = threading.Thread(target=serve)
    server.start()
    return server


def test_mode_without_a_name_prints_the_active_mode(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost
) -> None:
    daemon_status(fake_host, "engineering")
    code, out = inspect(capsys, fake_host, "mode")
    assert (code, out) == (ExitCode.OK, f"engineering (daemon pid {os.getpid()})\n")


def test_mode_waits_for_the_daemon_to_apply_it(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost
) -> None:
    (fake_host.root / "run/coreward").mkdir(parents=True)
    server = acknowledge(fake_host)
    code, out = inspect(capsys, fake_host, "mode", "engineering")
    server.join()
    assert (code, out) == (ExitCode.OK, "ok    mode engineering applied\n")


def test_mode_applied_with_errors_exits_3(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost
) -> None:
    (fake_host.root / "run/coreward").mkdir(parents=True)
    failed = {"level": "error", "code": "place-failed", "item": "a tid 1", "message": "x"}
    server = acknowledge(fake_host, [failed])
    code, out = inspect(capsys, fake_host, "mode", "engineering", "--json")
    server.join()
    assert code == ExitCode.APPLY_FAILED
    assert json.loads(out)["problems"] == [failed]


def test_mode_reports_a_daemon_that_does_not_answer(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "MODE_WAIT_S", 0.1)
    (fake_host.root / "run/coreward").mkdir(parents=True)
    code, out = inspect(capsys, fake_host, "mode", "engineering")
    assert code == ExitCode.ERROR and "is it running?" in out


def test_mode_needs_the_run_directory(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost
) -> None:
    code = main(["mode", "engineering", "--config", str(EXAMPLE), "--root", str(fake_host.root)])
    assert code == ExitCode.ERROR
    assert "operator group" in capsys.readouterr().err


def test_mode_rejects_an_unknown_name(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost
) -> None:
    code, out = inspect(capsys, fake_host, "mode", "observing")
    assert code == ExitCode.INVALID and "no mode named 'observing'" in out


def test_mode_refuses_while_protected_threads_run_unless_forced(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost, write_config: ConfigWriter
) -> None:
    path = write_config(
        '[[modes.test.thread]]\nname = "cam:*"\npolicy = "fifo"\npriority = 5\nprotect = true\n'
    )
    fake_host.process(500)
    fake_host.thread(500, 501, "cam:acq")
    (fake_host.root / "run/coreward").mkdir(parents=True)
    argv = ("mode", "released", "--config", str(path), "--root", str(fake_host.root))
    code, out = run(capsys, *argv)
    assert code == ExitCode.REFUSED and "cam:acq tid 501" in out
    server = acknowledge(fake_host)
    code, _ = run(capsys, *argv, "--force")
    server.join()
    assert code == ExitCode.OK


def test_run_stops_on_an_invalid_config(capsys: pytest.CaptureFixture[str]) -> None:
    code, _ = run(capsys, "run", "--config", "/nonexistent.toml")
    assert code == ExitCode.INVALID


def test_run_stops_without_process_events(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse() -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(cli, "ProcessEvents", refuse)
    code, _ = run(capsys, "run", "--config", str(EXAMPLE))
    assert code == ExitCode.ERROR


def test_run_serves_until_interrupted(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt(self: object, events: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.Daemon, "run", interrupt)
    code, _ = inspect(capsys, fake_host, "run")
    assert code == ExitCode.OK


def test_a_status_from_a_process_that_exited_means_the_daemon_is_not_running(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost
) -> None:
    with subprocess.Popen([sys.executable, "-c", "pass"]) as finished:
        finished.wait()
    daemon_status(fake_host, pid=finished.pid)
    _, out = inspect(capsys, fake_host, "status")
    assert out.splitlines()[-1] == STOPPED


def test_a_corrupt_or_stale_status_means_the_daemon_is_not_running(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost
) -> None:
    daemon_status(fake_host, updated=time.time() - 60)
    _, out = inspect(capsys, fake_host, "status")
    assert out.splitlines()[-1] == STOPPED
    (fake_host.root / "run/coreward/status.json").write_text("{", encoding="utf-8")
    _, out = inspect(capsys, fake_host, "status")
    assert out.splitlines()[-1] == STOPPED


def test_mode_refuses_an_invalid_config(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost
) -> None:
    code, _ = run(
        capsys, "mode", "x", "--config", "/nonexistent.toml", "--root", str(fake_host.root)
    )
    assert code == ExitCode.INVALID


def test_mode_leaving_an_unknown_mode_checks_no_protect_rules(
    capsys: pytest.CaptureFixture[str], fake_host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "MODE_WAIT_S", 0.1)
    fake_host.request("observing")
    (fake_host.root / "run/coreward/status.json").write_text("{", encoding="utf-8")
    code, _ = inspect(capsys, fake_host, "mode", "engineering")
    assert code == ExitCode.ERROR
