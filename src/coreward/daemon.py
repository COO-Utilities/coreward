"""The coreward daemon: keep the host in its active mode.

On start it resumes the requested mode (default_mode after a boot) and applies it. Then, in one
thread, it places threads as they name themselves, follows mode requests, and audits everything
every audit_interval_s, reapplying anything that drifted. Problems are logged when they appear,
change level or clear, and published with everything coreward holds in status.json.
"""

from __future__ import annotations

import errno
import logging
import os
import pwd
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Final, NoReturn, Protocol, TypeVar

from coreward.config import (
    Config,
    ConfigError,
    Host,
    Mode,
    Policy,
    format_cpus,
    load,
    parse_cpus,
    validate,
)
from coreward.plan import (
    DRIFT_WINDOW_S,
    CacheChange,
    Change,
    Code,
    DriftCounter,
    Held,
    HeldCache,
    HeldIrq,
    HeldThread,
    IrqChange,
    Level,
    Plan,
    Problem,
    ThreadChange,
    drift_problem,
    plan,
    plan_thread,
)
from coreward.system import (
    CacheRead,
    Capability,
    EventsLost,
    Placement,
    Register,
    RegisterKind,
    Registers,
    Report,
    Request,
    Snapshot,
    Thread,
    ThreadEvent,
    UnsafeFileError,
)

LOG: Final = logging.getLogger("coreward")
Value = TypeVar("Value")
EVENT_POLL_S: Final = 0.25  # longest wait before checking for a mode request
SLOW_PLACEMENT_NS: Final = 1_000_000  # warn when placed later than 1 ms after naming
REALTIME_REFUSED: Final = (
    "the kernel refused: a real-time policy needs CAP_SYS_NICE (the coreward service has it), "
    "and kernels built with CONFIG_RT_GROUP_SCHED also need a real-time budget "
    "(cpu.rt_runtime_us) in the thread's cgroup"
)
JOURNAL_PRIORITIES: Final = {
    logging.DEBUG: 7,
    logging.INFO: 6,
    logging.WARNING: 4,
    logging.ERROR: 3,
    logging.CRITICAL: 2,
}


class System(Protocol):
    """What the daemon reads from and changes on the host; LiveSystem is the real one."""

    def snapshot(self, host: Host, cache_read: CacheRead) -> Snapshot:
        """Read everything coreward manages, and the cache registers asked for."""

    def thread(self, tid: int) -> Thread | None:
        """Read one thread, or return None if it has exited."""

    def capabilities(self, host: Host) -> tuple[Capability, ...]:
        """Read what this host offers of what coreward uses."""

    def request(self) -> Request | None:
        """Return the mode last requested; raise UnsafeFileError if the file is not plain."""

    def set_thread(self, tid: int, placement: Placement) -> None:
        """Place one thread."""

    def set_irq(self, number: int, cpus: frozenset[int]) -> None:
        """Route one interrupt."""

    def write_cache(self, writes: Registers, package_core: int) -> None:
        """Write cache registers, the package-wide ones on package_core."""

    def read_status(self) -> Report | None:
        """Return the status last published; raise ValueError if it cannot be trusted."""

    def write_status(self, status: Report) -> None:
        """Publish the daemon's state."""


class Events(Protocol):
    """Thread events; ProcessEvents is the real source."""

    def wait(self, timeout: float) -> list[ThreadEvent]:
        """Return the events that arrive within the timeout."""


@dataclass(frozen=True)
class _Active:
    """The config in force, its active mode, and the request that chose the mode."""

    config: Config
    mode: Mode
    request: Request | None = None


class Daemon:
    """Keep the host in its active mode; see the module docstring for the cycle."""

    def __init__(
        self, config_path: Path, system: System, clock: Callable[[], float] = time.monotonic
    ) -> None:
        config = _load_valid(config_path)
        self._config_path = config_path
        self._system = system
        self._clock = clock
        self._active = _Active(config, config.mode(config.host.default_mode))
        self._held = Held()
        self._problems = Problems(clock)
        self._next_audit = 0.0

    def run(self, events: Events) -> NoReturn:
        """Start, then serve forever; systemd stops the daemon with a signal."""
        self.start()
        while True:
            self.tick(events)

    def start(self) -> None:
        """Take over what an earlier run held, then apply the requested mode."""
        for capability in self._system.capabilities(self._active.config.host):
            level = logging.INFO if capability.ok else logging.WARNING
            LOG.log(level, "[%s] %s: %s", Code.CAPABILITY, capability.name, capability.detail)
        self._held = _previous_held(self._system)
        request = self._requested()
        self._switch(request, f"at start, {_origin(request)}")

    def tick(self, events: Events) -> None:
        """Wait for events until the next check is due, place them, then do what is due."""
        try:
            arrived = events.wait(min(self._next_audit - self._clock(), EVENT_POLL_S))
            # Publish once per batch: placing comes first, status can wait a moment
            if [event for event in arrived if self._place(event)]:
                self._publish()
        except EventsLost:
            message = "the kernel dropped rename events; scanning every thread"
            self._problems.event(Problem(Level.WARNING, Code.EVENTS_LOST, "events", message))
            self._next_audit = self._clock()
        if (request := self._requested()) != self._active.request:
            self._switch(request, f"from {self._active.mode.name}, {_origin(request)}")
        elif self._clock() >= self._next_audit:
            self._audit()

    def _requested(self) -> Request | None:
        # A request file that is not a plain file changes nothing: the mode stays as it is
        try:
            return self._system.request()
        except UnsafeFileError as error:
            message = f"{error}; ignored, staying in {self._active.mode.name}"
            self._problems.event(Problem(Level.ERROR, Code.CONFIG_INVALID, "request", message))
            return self._active.request

    def _switch(self, request: Request | None, reason: str) -> None:
        # A request reloads the config, so `coreward mode <current>` applies an edited file
        current = self._active
        name = current.config.host.default_mode if request is None else request.name
        try:
            config = _load_valid(self._config_path)
            self._active = _Active(config, config.mode(name), request)
            LOG.info("[%s] %s: applying (%s)", Code.MODE, name, reason)
        except (ConfigError, KeyError) as error:
            self._active = replace(current, request=request)
            message = f"cannot apply mode {name!r} ({error}); staying in {current.mode.name}"
            self._problems.event(Problem(Level.ERROR, Code.CONFIG_INVALID, "config", message))
        self._audit(switching=True)

    def _audit(self, *, switching: bool = False) -> None:
        host, mode, held = self._active.config.host, self._active.mode, self._held.cache
        cache_read = _cache_read(mode, held, switching=switching)
        snapshot = self._system.snapshot(host, cache_read)
        if cache_read is CacheRead.SHARED and held is not None and snapshot.cache is not None:
            # The class registers were not read: take them to be what coreward set
            classes = {
                key: value
                for key, value in held.registers.items()
                if key.kind is RegisterKind.CORE_CLASS
            }
            snapshot = replace(snapshot, cache=MappingProxyType(classes | dict(snapshot.cache)))
        result = plan(mode, host, snapshot, self._held)
        self._held, failures = self._apply(result)
        self._problems.audit([*result.problems, *failures])
        self._next_audit = self._clock() + host.audit_interval_s
        self._publish()

    def _place(self, event: ThreadEvent) -> bool:
        # Return True if something changed
        thread = self._system.thread(event.tid)
        if thread is None:
            LOG.debug("[%s] tid %d: exited before it could be placed", Code.THREAD_GONE, event.tid)
            return False
        host, mode = self._active.config.host, self._active.mode
        step = plan_thread(mode, host, thread, self._held.threads.get(event.tid))
        threads = dict(self._held.threads)
        if step.held is None:
            threads.pop(event.tid, None)
        else:
            threads[event.tid] = step.held
        changes = () if step.change is None else (step.change,)
        result = Plan(changes, (), replace(self._held, threads=MappingProxyType(threads)))
        self._held, failures = self._apply(result, event.timestamp_ns)
        for failure in failures:
            self._problems.event(failure)
        return bool(changes)

    def _apply(self, result: Plan, named_ns: int | None = None) -> tuple[Held, list[Problem]]:
        # A change that fails leaves its item held as before, so the next audit retries it
        held, failures = result.held, []
        for change in result.changes:
            try:
                self._make(change)
            except ProcessLookupError:
                LOG.debug(
                    "[%s] %s: exited before it could be placed", Code.THREAD_GONE, change.item
                )
                held = _revert(held, self._held, change)
            except OSError as error:
                failures.append(_failure(change, error))
                held = _revert(held, self._held, change)
            else:
                self._report(change, named_ns)
        return held, failures

    def _make(self, change: Change) -> None:
        match change:
            case ThreadChange():
                self._system.set_thread(change.thread.tid, change.placement)
            case IrqChange():
                self._system.set_irq(change.irq.number, change.cpus)
            case CacheChange():
                self._system.write_cache(change.writes, self._active.config.host.package_core)

    def _report(self, change: Change, named_ns: int | None) -> None:
        if change.code is Code.DRIFT:
            self._problems.drift(change)
            return
        if named_ns is None:
            LOG.info("[%s] %s: %s", change.code, change.item, change.expected)
            return
        latency_ns = time.monotonic_ns() - named_ns
        latency = f"{latency_ns / 1e6:.2f} ms"
        LOG.info("[%s] %s: %s, in %s", change.code, change.item, change.expected, latency)
        if latency_ns > SLOW_PLACEMENT_NS:
            message = f"placed {latency} after it was named; the target is 1 ms"
            self._problems.event(Problem(Level.WARNING, Code.PLACE_SLOW, change.item, message))

    def _publish(self) -> None:
        request = self._active.request
        status = {
            "mode": self._active.mode.name,
            "request": None if request is None else list(request.stamp),
            "updated": time.time(),
            "pid": os.getpid(),
            "audit_interval_s": self._active.config.host.audit_interval_s,
            "held": held_report(self._held),
            "problems": self._problems.publish(),
        }
        try:
            self._system.write_status(status)
        except OSError as error:
            # Logged like any problem: once while it lasts, then when it clears
            failure = Problem(Level.ERROR, Code.STATUS_FAILED, "status.json", str(error.strerror))
            self._problems.event(failure)


@dataclass
class _Record:
    """A problem while it lasts: when it was first and last seen, and how many checks saw it."""

    problem: Problem
    first: float
    last: float
    count: int = 1


class Problems:
    """Current problems, logged once when they appear, change level or clear.

    Audit problems last until the next audit. Event problems (drift, slow placement, lost events,
    failures between audits) last DRIFT_WINDOW_S after they last happened.
    """

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._drift = DriftCounter()
        self._audit: list[Problem] = []
        self._events: dict[tuple[Code, str], tuple[Problem, float]] = {}
        self._records: dict[tuple[Code, str], _Record] = {}

    def audit(self, problems: Iterable[Problem]) -> None:
        """Replace the problems found by the last audit."""
        self._audit = list(problems)

    def event(self, problem: Problem) -> None:
        """Record a problem that happened once."""
        self._events[problem.code, problem.item] = (problem, self._clock())
        self.publish()

    def drift(self, change: Change) -> None:
        """Record a drift that was just reapplied; repeats make it an error."""
        self.event(drift_problem(change, self._drift.record(change.item, self._clock())))

    def publish(self) -> list[Report]:
        """Log what appeared, changed level or cleared since the last call; return the list."""
        now = self._clock()
        self._events = {
            key: (problem, seen)
            for key, (problem, seen) in self._events.items()
            if now - seen < DRIFT_WINDOW_S
        }
        current = {(problem.code, problem.item): problem for problem in self._audit}
        current |= {key: problem for key, (problem, _) in self._events.items()}
        for key in self._records.keys() - current.keys():
            LOG.info("[%s] %s: cleared", *key)
            del self._records[key]
        wall = time.time()
        for key, problem in current.items():
            record = self._records.get(key)
            if record is None or record.problem.level != problem.level:
                text = f"{problem.message}; {problem.detail}" if problem.detail else problem.message
                LOG.log(problem.level, "[%s] %s: %s", problem.code, problem.item, text)
            if record is None:
                self._records[key] = _Record(problem, wall, wall)
            else:
                record.problem, record.last, record.count = problem, wall, record.count + 1
        return [_record_report(record) for record in self._records.values()]


# Helpers


def _cache_read(mode: Mode, held: HeldCache | None, *, switching: bool) -> CacheRead:
    # Reading a core's class register interrupts that core. Only coreward writes it, and a
    # reboot that resets it also restarts coreward, so it is read on a switch or while coreward
    # has set nothing yet, and otherwise taken as set
    if not mode.cache_ways and held is None:
        return CacheRead.NONE
    if switching or held is None:
        return CacheRead.ALL
    return CacheRead.SHARED


def _load_valid(path: Path) -> Config:
    config = load(path)
    if problems := validate(config):
        raise ConfigError("; ".join(problems))
    return config


def _revert(held: Held, before: Held, change: Change) -> Held:
    # Hold the item as it was before the change was tried
    match change:
        case ThreadChange():
            return replace(held, threads=_reverted(held.threads, before.threads, change.thread.tid))
        case IrqChange():
            return replace(held, irqs=_reverted(held.irqs, before.irqs, change.irq.number))
        case CacheChange():
            return replace(held, cache=before.cache)


def _reverted(
    items: Mapping[int, Value], before: Mapping[int, Value], key: int
) -> Mapping[int, Value]:
    values = dict(items)
    if key in before:
        values[key] = before[key]
    else:
        values.pop(key, None)
    return MappingProxyType(values)


def _failure(change: Change, error: OSError) -> Problem:
    match change:
        case IrqChange() if error.errno == errno.EIO:
            message = (
                "the kernel manages this interrupt and will not move it; limit the device's "
                "queues to housekeeping cores, or add managed_irq to isolcpus="
            )
            return Problem(Level.ERROR, Code.IRQ_MANAGED, change.item, message)
        case CacheChange():
            message = f"cannot write {change.expected}: {error.strerror}"
            return Problem(Level.ERROR, Code.CACHE_FAILED, change.item, message)
        case ThreadChange(placement=placement) if (
            error.errno == errno.EPERM and placement.policy is not Policy.OTHER
        ):
            message = f"cannot set {change.expected}: {error.strerror}"
            return Problem(Level.ERROR, Code.PLACE_FAILED, change.item, message, REALTIME_REFUSED)
        case _:
            message = f"cannot set {change.expected}: {error.strerror}"
            return Problem(Level.ERROR, Code.PLACE_FAILED, change.item, message)


def _record_report(record: _Record) -> Report:
    return record.problem.report() | {
        "first": record.first,
        "last": record.last,
        "count": record.count,
    }


# What coreward holds, saved in status.json so that a restarted daemon can still release it


def held_report(held: Held) -> Report:
    """Return held state as JSON-ready values."""
    return {
        "threads": {
            str(tid): {
                "placement": _placement_report(thread.placement),
                "original": _placement_report(thread.original),
            }
            for tid, thread in held.threads.items()
        },
        "irqs": {
            str(number): {"cpus": format_cpus(irq.cpus), "original": format_cpus(irq.original)}
            for number, irq in held.irqs.items()
        },
        "cache": None
        if held.cache is None
        else {
            "registers": _registers_report(held.cache.registers),
            "original": _registers_report(held.cache.original),
        },
    }


def held_from_report(report: Report) -> Held:
    """Rebuild held state; raise KeyError, TypeError or ValueError if the report is malformed."""
    cache = report["cache"]
    return Held(
        threads=MappingProxyType(
            {
                int(tid): HeldThread(
                    _placement(thread["placement"]), _placement(thread["original"])
                )
                for tid, thread in report["threads"].items()
            }
        ),
        irqs=MappingProxyType(
            {
                int(number): HeldIrq(parse_cpus(irq["cpus"]), parse_cpus(irq["original"]))
                for number, irq in report["irqs"].items()
            }
        ),
        cache=None
        if cache is None
        else HeldCache(_registers(cache["registers"]), _registers(cache["original"])),
    )


def _registers_report(registers: Registers) -> list[list[str | int]]:
    return [[str(register.kind), register.index, value] for register, value in registers.items()]


def _registers(report: list[list[str | int]]) -> Registers:
    return MappingProxyType(
        {Register(RegisterKind(str(kind)), int(index)): int(value) for kind, index, value in report}
    )


def _placement_report(placement: Placement) -> Report:
    cpus = None if placement.cpus is None else format_cpus(placement.cpus)
    return {"cpus": cpus, "policy": str(placement.policy), "priority": placement.priority}


def _placement(report: Report) -> Placement:
    cpus = None if report["cpus"] is None else parse_cpus(report["cpus"])
    return Placement(cpus, Policy(report["policy"]), int(report["priority"]))


def _origin(request: Request | None) -> str:
    if request is None:
        return "the default mode"
    if request.owner is None:
        return "requested"
    try:
        return f"requested by {pwd.getpwuid(request.owner).pw_name}"
    except KeyError:
        return f"requested by uid {request.owner}"


def _previous_held(system: System) -> Held:
    try:
        status = system.read_status()
        return Held() if status is None else held_from_report(status["held"])
    except (KeyError, TypeError, ValueError) as error:
        LOG.warning(
            "[%s] status.json: cannot read what was held (%s); starting empty",
            Code.STATUS_FAILED,
            error,
        )
        return Held()


# Logging


class JournalFormatter(logging.Formatter):
    """Format `<level> [<code>] <item>: <detail>`, with a syslog priority prefix for journald."""

    def __init__(self, priority_prefix: bool) -> None:
        super().__init__()
        self._priority_prefix = priority_prefix

    def format(self, record: logging.LogRecord) -> str:
        line = f"{record.levelname.lower()} {record.getMessage()}"
        if not self._priority_prefix:
            return line
        return f"<{JOURNAL_PRIORITIES.get(record.levelno, JOURNAL_PRIORITIES[logging.INFO])}>{line}"


def configure_logging(debug: bool = False) -> None:
    """Log to stderr, each line prefixed with its journald priority when stderr is the journal."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JournalFormatter(priority_prefix=_stderr_is_journal()))
    LOG.handlers = [handler]
    LOG.setLevel(logging.DEBUG if debug else logging.INFO)
    LOG.propagate = False


def _stderr_is_journal() -> bool:
    # systemd sets JOURNAL_STREAM to the device and inode of the stream it connected; children
    # inherit the variable even when their stderr goes elsewhere, so compare (systemd.exec(5))
    try:
        details = os.fstat(sys.stderr.fileno())
    except OSError:
        return False
    return os.environ.get("JOURNAL_STREAM") == f"{details.st_dev}:{details.st_ino}"
