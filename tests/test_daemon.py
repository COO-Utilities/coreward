"""The daemon loop against an in-memory host, a fake clock and a fake event source."""

import errno
import json
import logging
import os
import pwd
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pytest

from conftest import ALL_WAYS, EXAMPLE, HOUSEKEEPING, NIC, ConfigWriter, make_thread
from coreward.config import ConfigError, Host, Policy, load
from coreward.daemon import (
    LOG,
    REALTIME_REFUSED,
    Daemon,
    JournalFormatter,
    configure_logging,
    held_from_report,
    held_report,
)
from coreward.plan import DRIFT_LIMIT, DRIFT_WINDOW_S, Held, HeldCache, HeldIrq, HeldThread
from coreward.system import (
    CacheRead,
    Capability,
    EventsLost,
    Irq,
    Placement,
    Register,
    RegisterKind,
    Registers,
    Report,
    Request,
    Snapshot,
    Thread,
    ThreadEvent,
    Unavailable,
    UnsafeFileError,
)

HOST = load(EXAMPLE).host


# One attribute per kind of host state, plus what the daemon asked of it
class FakeSystem:  # pylint: disable=too-many-instance-attributes
    """An in-memory host that the daemon reads and changes; failures are set per item."""

    def __init__(self, *threads: Thread) -> None:
        self.threads = {item.tid: item for item in threads}
        self.irqs = {205: Irq(205, NIC, frozenset({1, 3}))}
        self.cache: dict[Register, int] = {Register(RegisterKind.IGPU_MASK): ALL_WAYS}
        self.cache |= {Register(RegisterKind.WAY_MASK, clos): ALL_WAYS for clos in range(6)}
        self.cache |= {Register(RegisterKind.CORE_CLASS, core): 0 for core in range(14)}
        self.requested: Request | UnsafeFileError | None = None
        self.status: Report | None = None
        self.status_error: UnsafeFileError | None = None
        self.failures: dict[str, OSError] = {}
        self.cache_reads: list[CacheRead] = []
        self.package_cores: set[int] = set()
        self.host_capabilities: tuple[Capability, ...] = ()
        self.cache_unavailable: Unavailable | None = None

    def capabilities(self, _host: Host) -> tuple[Capability, ...]:
        """Return the capabilities set by the test."""
        return self.host_capabilities

    def snapshot(self, host: Host, cache_read: CacheRead) -> Snapshot:
        """Return everything, with the host's shielded cores isolated, and the cache asked for."""
        self.cache_reads.append(cache_read)
        if self.cache_unavailable is not None and cache_read is not CacheRead.NONE:
            cache, unavailable = None, self.cache_unavailable
        else:
            cache, unavailable = self._cache(cache_read), None
        return Snapshot(
            tuple(self.threads.values()),
            tuple(self.irqs.values()),
            cache,
            unavailable,
            isolated=host.shielded,
        )

    def _cache(self, cache_read: CacheRead) -> Registers | None:
        if cache_read is CacheRead.NONE:
            return None
        if cache_read is CacheRead.SHARED:
            shared = {
                register: value
                for register, value in self.cache.items()
                if register.kind is not RegisterKind.CORE_CLASS
            }
            return MappingProxyType(shared)
        return MappingProxyType(dict(self.cache))

    def thread(self, tid: int) -> Thread | None:
        """Return one thread, or None if there is none."""
        return self.threads.get(tid)

    def request(self) -> Request | None:
        """Return the request the test made, or raise the error it set."""
        if isinstance(self.requested, UnsafeFileError):
            raise self.requested
        return self.requested

    def set_thread(self, tid: int, placement: Placement) -> None:
        """Change one thread, as the kernel would."""
        if tid not in self.threads:
            raise ProcessLookupError(tid)
        self._fail(str(self.threads[tid]))
        found = self.threads[tid]
        cpus = found.cpus if placement.cpus is None else placement.cpus
        self.threads[tid] = replace(
            found, cpus=cpus, policy=placement.policy, priority=placement.priority
        )

    def set_irq(self, number: int, cpus: frozenset[int]) -> None:
        """Route one interrupt."""
        self._fail(str(self.irqs[number]))
        self.irqs[number] = replace(self.irqs[number], cpus=cpus)

    def write_cache(self, writes: Registers, package_core: int) -> None:
        """Write cache registers, noting the core the package-wide ones went through."""
        self._fail("cache")
        self.package_cores.add(package_core)
        self.cache |= writes

    def read_status(self) -> Report | None:
        """Return the status last written, or raise the error the test set."""
        if self.status_error is not None:
            raise self.status_error
        return self.status

    def write_status(self, status: Report) -> None:
        """Keep the status as JSON would carry it."""
        self._fail("status")
        self.status = json.loads(json.dumps(status))

    def _fail(self, item: str) -> None:
        if item in self.failures:
            raise self.failures[item]


class FakeEvents:
    """Events queued by the test, handed out on the next wait."""

    def __init__(self) -> None:
        self.queued: list[ThreadEvent] = []
        self.lost = False

    def wait(self, timeout: float) -> list[ThreadEvent]:
        """Return the queued events, or raise EventsLost once if asked to."""
        assert timeout <= 0.25
        if self.lost:
            self.lost = False
            raise EventsLost
        events, self.queued = self.queued, []
        return events

    def named(self, tid: int, age_ns: int = 0) -> None:
        """Queue a rename event that happened age_ns ago."""
        self.queued.append(ThreadEvent(tid, time.monotonic_ns() - age_ns))


class Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(name="logs")
def fixture_logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    """Capture everything coreward logs."""
    caplog.set_level(logging.DEBUG, logger=LOG.name)
    return caplog


def started(system: FakeSystem, clock: Clock | None = None) -> Daemon:
    """Return a daemon on the example config that has applied its first mode."""
    daemon = Daemon(EXAMPLE, system, clock or Clock())
    daemon.start()
    return daemon


def lines(logs: pytest.LogCaptureFixture, level: int = logging.INFO) -> list[str]:
    """Return the messages logged at exactly one level."""
    return [record.getMessage() for record in logs.records if record.levelno == level]


# Start and mode switches


def test_start_applies_the_default_mode_and_publishes_it(logs: pytest.LogCaptureFixture) -> None:
    system = FakeSystem(make_thread("cam:acq", 501), make_thread("track:loop", 601))
    started(system)
    assert system.threads[501].cpus == {2} and system.threads[501].policy is Policy.FIFO
    assert system.irqs[205].cpus == HOUSEKEEPING
    assert system.cache[Register(RegisterKind.CORE_CLASS, 2)] == 1
    assert system.status is not None
    assert (system.status["mode"], system.status["request"]) == ("tracking", None)
    assert set(system.status["held"]["threads"]) == {"501", "601"}
    assert lines(logs)[:3] == [
        "[mode] tracking: applying (at start, the default mode)",
        "[placed] cam:acq tid 501: core 2, fifo 70",
        "[placed] track:loop tid 601: core 3, fifo 60",
    ]


def test_a_request_switches_mode_and_releases_what_it_no_longer_covers() -> None:
    system = FakeSystem(make_thread("cam:acq", 501), make_thread("track:loop", 601))
    daemon = started(system)
    system.requested = Request("engineering", (1, 2))
    daemon.tick(FakeEvents())
    assert system.threads[501].placement == Placement(HOUSEKEEPING, Policy.OTHER, 0)
    assert system.threads[601].cpus == {3}
    assert system.cache[Register(RegisterKind.CORE_CLASS, 2)] == 0
    assert system.status is not None
    assert (system.status["mode"], system.status["request"]) == ("engineering", [1, 2])


def test_audits_read_core_classes_only_on_a_switch() -> None:
    clock = Clock()
    system = FakeSystem(make_thread("cam:acq", 501), make_thread("track:loop", 601))
    daemon = started(system, clock)
    assert system.cache_reads == [CacheRead.ALL]
    assert system.package_cores == {min(HOUSEKEEPING)}
    # A way mask that drifts is put back; a class register is taken as set until a switch
    system.cache[Register(RegisterKind.WAY_MASK, 1)] = ALL_WAYS
    system.cache[Register(RegisterKind.CORE_CLASS, 2)] = 0
    clock.now += HOST.audit_interval_s
    daemon.tick(FakeEvents())
    assert system.cache_reads[-1] is CacheRead.SHARED
    assert system.cache[Register(RegisterKind.WAY_MASK, 1)] != ALL_WAYS
    assert system.cache[Register(RegisterKind.CORE_CLASS, 2)] == 0
    system.requested = Request("tracking", (1, 2))
    daemon.tick(FakeEvents())
    assert system.cache_reads[-1] is CacheRead.ALL
    assert system.cache[Register(RegisterKind.CORE_CLASS, 2)] == 1


def test_a_mode_without_cache_reads_no_cache_registers() -> None:
    clock = Clock()
    system = FakeSystem(make_thread("cam:acq", 501))
    daemon = started(system, clock)
    system.requested = Request("released", (1, 2))
    daemon.tick(FakeEvents())
    assert system.cache_reads[-1] is CacheRead.ALL  # to give back what tracking set
    assert system.cache[Register(RegisterKind.CORE_CLASS, 2)] == 0
    clock.now += HOST.audit_interval_s
    daemon.tick(FakeEvents())
    assert system.cache_reads[-1] is CacheRead.NONE


UNKNOWN_UID = 3_999_999_999


@pytest.mark.parametrize(
    ("owner", "who"),
    [(os.getuid(), pwd.getpwuid(os.getuid()).pw_name), (UNKNOWN_UID, f"uid {UNKNOWN_UID}")],
)
def test_a_switch_logs_who_asked_and_the_mode_it_left(
    logs: pytest.LogCaptureFixture, owner: int, who: str
) -> None:
    system = FakeSystem()
    daemon = started(system)
    system.requested = Request("engineering", (1, 2), owner)
    daemon.tick(FakeEvents())
    assert f"[mode] engineering: applying (from tracking, requested by {who})" in lines(logs)


def test_a_restart_resumes_the_request_and_says_so(logs: pytest.LogCaptureFixture) -> None:
    system = FakeSystem()
    system.requested = Request("engineering", (1, 2), os.getuid())
    started(system)
    who = pwd.getpwuid(os.getuid()).pw_name
    assert lines(logs)[0] == f"[mode] engineering: applying (at start, requested by {who})"


def test_an_unknown_requested_mode_is_an_error_and_changes_nothing(
    logs: pytest.LogCaptureFixture,
) -> None:
    system = FakeSystem(make_thread("cam:acq", 501))
    daemon = started(system)
    system.requested = Request("observing", (1, 2))
    daemon.tick(FakeEvents())
    assert system.threads[501].cpus == {2}
    assert system.status is not None and system.status["mode"] == "tracking"
    assert lines(logs, logging.ERROR) == [
        "[config-invalid] config: cannot apply mode 'observing' ('observing'); staying in tracking"
    ]


def test_a_request_file_that_is_not_plain_is_reported_once_and_changes_nothing(
    logs: pytest.LogCaptureFixture,
) -> None:
    system = FakeSystem(make_thread("cam:acq", 501))
    daemon = started(system)
    system.requested = UnsafeFileError("active is a link")
    daemon.tick(FakeEvents())
    daemon.tick(FakeEvents())
    assert system.threads[501].cpus == {2}
    assert system.status is not None and system.status["mode"] == "tracking"
    assert lines(logs, logging.ERROR) == [
        "[config-invalid] request: active is a link; ignored, staying in tracking"
    ]


def test_held_state_that_cannot_be_trusted_starts_empty(logs: pytest.LogCaptureFixture) -> None:
    system = FakeSystem(make_thread("cam:acq", 501))
    system.status_error = UnsafeFileError("owned by uid 1000")
    started(system)
    assert "owned by uid 1000" in lines(logs, logging.WARNING)[0]


def test_a_request_reloads_the_config(write_config: ConfigWriter) -> None:
    path = write_config(
        '[[modes.test.thread]]\nname = "a"\ncpu = 2\npolicy = "fifo"\npriority = 5\n'
    )
    system = FakeSystem(make_thread("a", 7))
    daemon = Daemon(path, system, Clock())
    daemon.start()
    path.write_text(path.read_text().replace("priority = 5", "priority = 9"), encoding="utf-8")
    system.requested = Request("test", (1, 2))
    daemon.tick(FakeEvents())
    assert system.threads[7].priority == 9


def test_a_restart_takes_over_what_was_held() -> None:
    system = FakeSystem(make_thread("cam:acq", 501))
    started(system)
    system.requested = Request("released", (1, 2))
    started(system)
    assert system.threads[501].placement == Placement(HOUSEKEEPING, Policy.OTHER, 0)


# Events


def test_a_named_thread_is_placed_at_once(logs: pytest.LogCaptureFixture) -> None:
    system = FakeSystem()
    daemon = started(system)
    system.threads[501] = make_thread("cam:acq", 501)
    events = FakeEvents()
    events.named(501)
    daemon.tick(events)
    assert system.threads[501].cpus == {2}
    assert lines(logs)[-1].startswith("[placed] cam:acq tid 501: core 2, fifo 70, in ")
    assert not any("[place-slow]" in line for line in lines(logs, logging.WARNING))


def test_a_slow_placement_is_a_warning(logs: pytest.LogCaptureFixture) -> None:
    system = FakeSystem(make_thread("track:loop", 601))
    daemon = started(system)
    system.threads[501] = make_thread("cam:acq", 501)
    events = FakeEvents()
    events.named(501, age_ns=5_000_000)
    daemon.tick(events)
    assert any(
        line.startswith("[place-slow] cam:acq tid 501: placed 5.")
        for line in lines(logs, logging.WARNING)
    )


def test_a_named_thread_that_cannot_be_placed_is_an_error_at_once(
    logs: pytest.LogCaptureFixture,
) -> None:
    system = FakeSystem()
    daemon = started(system)
    system.threads[501] = make_thread("cam:acq", 501)
    system.failures["cam:acq tid 501"] = PermissionError(errno.EPERM, "Operation not permitted")
    events = FakeEvents()
    events.named(501)
    daemon.tick(events)
    assert lines(logs, logging.ERROR) == [
        "[place-failed] cam:acq tid 501: cannot set core 2, fifo 70: Operation not permitted; "
        + REALTIME_REFUSED
    ]


def test_capabilities_are_logged_at_start_and_a_lacking_one_warns(
    logs: pytest.LogCaptureFixture,
) -> None:
    system = FakeSystem()
    system.host_capabilities = (
        Capability("kernel", True, "real-time"),
        Capability("cache", False, "the CPU is not Intel"),
    )
    started(system)
    assert "[capability] kernel: real-time" in lines(logs)
    assert "[capability] cache: the CPU is not Intel" in lines(logs, logging.WARNING)


def test_a_problem_detail_is_logged_but_not_published(logs: pytest.LogCaptureFixture) -> None:
    system = FakeSystem()
    system.cache_unavailable = Unavailable("the CPU is not Intel", "other CPUs differ")
    started(system)
    assert "[cache-unavailable] cache: the CPU is not Intel; other CPUs differ" in lines(
        logs, logging.WARNING
    )
    assert system.status is not None
    published = [problem["message"] for problem in system.status["problems"]]
    assert "the CPU is not Intel" in published
    assert "other CPUs differ" not in json.dumps(system.status)


def test_events_for_gone_or_unmatched_threads_change_nothing(
    logs: pytest.LogCaptureFixture,
) -> None:
    system = FakeSystem(make_thread("bash", 9))
    daemon = started(system)
    events = FakeEvents()
    events.named(9)
    events.named(10)
    daemon.tick(events)
    assert system.threads[9].cpus == HOUSEKEEPING
    assert "[thread-gone] tid 10: exited before it could be placed" in lines(logs, logging.DEBUG)


def test_lost_events_warn_and_rescan(logs: pytest.LogCaptureFixture) -> None:
    system = FakeSystem()
    daemon = started(system)
    system.threads[501] = make_thread("cam:acq", 501)
    events = FakeEvents()
    events.lost = True
    daemon.tick(events)
    assert system.threads[501].cpus == {2}
    assert "[events-lost] events: the kernel dropped rename events; scanning every thread" in lines(
        logs, logging.WARNING
    )


# Audits, drift and failures


def test_drift_is_reapplied_and_logged_once_per_level_until_it_clears(
    logs: pytest.LogCaptureFixture,
) -> None:
    clock = Clock()
    system = FakeSystem(make_thread("cam:acq", 501), make_thread("track:loop", 601))
    daemon = started(system, clock)
    events = FakeEvents()
    for _ in range(DRIFT_LIMIT):
        system.threads[501] = replace(system.threads[501], cpus=frozenset({9}))
        clock.now += HOST.audit_interval_s
        daemon.tick(events)
        assert system.threads[501].cpus == {2}
    drift = [line for line in logs.messages if line.startswith("[drift]")]
    assert [record.levelname for record in logs.records if record.getMessage() in drift] == [
        "WARNING",
        "ERROR",
    ]
    assert drift[-1].endswith("reapplied (5 in 60 s); something keeps changing it")
    clock.now += DRIFT_WINDOW_S
    daemon.tick(events)
    assert lines(logs)[-1] == "[drift] cam:acq tid 501: cleared"


def test_a_failed_change_is_an_error_retried_quietly(logs: pytest.LogCaptureFixture) -> None:
    clock = Clock()
    system = FakeSystem(make_thread("cam:acq", 501), make_thread("track:loop", 601))
    system.failures[f"irq 205 {NIC}"] = OSError(errno.EIO, "Input/output error")
    system.failures["cam:acq tid 501"] = PermissionError(errno.EPERM, "Operation not permitted")
    daemon = started(system, clock)
    clock.now += HOST.audit_interval_s
    daemon.tick(FakeEvents())
    errors = lines(logs, logging.ERROR)
    assert len(errors) == 2
    assert (
        errors[0]
        == "[place-failed] cam:acq tid 501: cannot set core 2, fifo 70: Operation not permitted; "
        + REALTIME_REFUSED
    )
    assert errors[1].startswith(f"[irq-managed] irq 205 {NIC}: the kernel manages this interrupt")
    assert system.status is not None and not system.status["held"]["irqs"]
    del system.failures[f"irq 205 {NIC}"]
    clock.now += HOST.audit_interval_s
    daemon.tick(FakeEvents())
    assert system.irqs[205].cpus == HOUSEKEEPING
    assert f"[irq-managed] irq 205 {NIC}: cleared" in lines(logs)


def test_a_failed_cache_write_is_an_error_and_a_vanished_thread_is_not(
    logs: pytest.LogCaptureFixture,
) -> None:
    clock = Clock()
    system = FakeSystem(make_thread("cam:acq", 501), make_thread("track:loop", 601))
    system.failures["cache"] = PermissionError(errno.EPERM, "Operation not permitted")
    daemon = started(system, clock)
    assert lines(logs, logging.ERROR)[0].startswith("[cache-failed] cache: cannot write")
    assert system.status is not None and system.status["held"]["cache"] is None
    clock.now += HOST.audit_interval_s
    daemon.tick(FakeEvents())
    assert system.cache_reads[-1] is CacheRead.ALL  # nothing held yet, so every register
    system.threads[501] = replace(system.threads[501], cpus=frozenset({9}))
    system.failures["cam:acq tid 501"] = ProcessLookupError(501)
    clock.now += HOST.audit_interval_s
    daemon.tick(FakeEvents())
    assert "[thread-gone] cam:acq tid 501: exited before it could be placed" in lines(
        logs, logging.DEBUG
    )
    assert system.status["held"]["threads"]["501"]["placement"]["cpus"] == "2"


def test_an_invalid_config_stops_the_daemon_before_it_starts(write_config: ConfigWriter) -> None:
    path = write_config('[[modes.test.thread]]\nname = "a"\npolicy = "fifo"\npriority = 0\n')
    with pytest.raises(ConfigError, match="priority must be 1-99"):
        Daemon(path, FakeSystem(), Clock())


def test_a_status_that_cannot_be_written_is_logged_once(logs: pytest.LogCaptureFixture) -> None:
    clock = Clock()
    system = FakeSystem(make_thread("track:loop", 601))
    system.failures["status"] = PermissionError(errno.EACCES, "Permission denied")
    daemon = started(system, clock)
    clock.now += HOST.audit_interval_s
    daemon.tick(FakeEvents())
    assert lines(logs, logging.ERROR) == ["[status-failed] status.json: Permission denied"]


# Held state and logging


def test_held_state_survives_status_json() -> None:
    class_2 = Register(RegisterKind.CORE_CLASS, 2)
    held = Held(
        threads={
            7: HeldThread(
                Placement(frozenset({2}), Policy.FIFO, 70), Placement(None, Policy.OTHER, 0)
            )
        },
        irqs={205: HeldIrq(HOUSEKEEPING, frozenset(range(14)))},
        cache=HeldCache(MappingProxyType({class_2: 1}), MappingProxyType({class_2: 0})),
    )
    rebuilt = held_from_report(json.loads(json.dumps(held_report(held))))
    assert (dict(rebuilt.threads), dict(rebuilt.irqs)) == (dict(held.threads), dict(held.irqs))
    assert rebuilt.cache is not None and held.cache is not None
    assert dict(rebuilt.cache.registers) == dict(held.cache.registers)
    assert dict(rebuilt.cache.original) == dict(held.cache.original)


def test_unreadable_held_state_starts_empty(logs: pytest.LogCaptureFixture) -> None:
    system = FakeSystem(make_thread("cam:acq", 501))
    system.status = {"held": {"threads": "nonsense"}}
    started(system)
    assert lines(logs, logging.WARNING)[0].startswith("[status-failed] status.json: cannot read")


@pytest.mark.parametrize(
    ("prefix", "line"), [(True, "<4>warning [drift] x: y"), (False, "warning [drift] x: y")]
)
def test_journal_lines_carry_a_priority_under_systemd(prefix: bool, line: str) -> None:
    record = logging.LogRecord(
        "coreward", logging.WARNING, "", 0, "[drift] %s: %s", ("x", "y"), None
    )
    assert JournalFormatter(priority_prefix=prefix).format(record) == line


@pytest.mark.parametrize(
    ("matches", "line"), [(True, "<3>error [x] y: z"), (False, "error [x] y: z")]
)
def test_configure_logging_prefixes_only_when_stderr_is_the_journal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, matches: bool, line: str
) -> None:
    with open(tmp_path / "stderr", "w", encoding="utf-8") as stderr:
        details = os.fstat(stderr.fileno())
        inode = details.st_ino if matches else details.st_ino + 1
        monkeypatch.setattr(sys, "stderr", stderr)
        monkeypatch.setenv("JOURNAL_STREAM", f"{details.st_dev}:{inode}")
        configure_logging(debug=True)
    (handler,) = LOG.handlers
    assert LOG.level == logging.DEBUG and not LOG.propagate
    record = logging.LogRecord("coreward", logging.ERROR, "", 0, "[x] y: z", (), None)
    assert handler.format(record) == line
