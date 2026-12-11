"""Decide what to change so the system matches the active mode.

plan() compares a snapshot of the system with a mode and returns the changes to make, the problems
found, and what coreward holds once the changes are made. It does no I/O, so every rule can be
tested without root.

Drift and release both depend on what coreward set earlier (Held): an item that coreward set and
that no longer matches is drift; an item coreward set that the mode no longer covers is released.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from fnmatch import fnmatchcase
from types import MappingProxyType
from typing import Any, Final, Generic, TypeVar

from coreward.config import CacheLayout, Host, IrqRule, Mode, ThreadRule, cache_layout
from coreward.system import (
    Irq,
    Placement,
    Register,
    RegisterKind,
    Registers,
    Snapshot,
    Thread,
    Unavailable,
    cores_text,
)

DRIFT_LIMIT: Final = 5
DRIFT_WINDOW_S: Final = 60.0
CACHE_ITEM: Final = "cache"
# Only for a snapshot taken without the cache, as tests make; the daemon always says why
NOT_READ: Final = Unavailable("the registers were not read", "")
NOT_ISOLATED: Final = (
    "coreward still places threads there, but isolcpus=, nohz_full= and rcu_nocbs= are what keep "
    "the kernel's scheduler balancing, timer ticks and RCU callbacks off those cores"
)
# Programs that also move interrupts or threads, and so fight coreward
CONFLICTING: Final = {
    "irqbalance": "moves interrupts every few seconds; stop and disable it",
    "tuned": "may change scheduling and interrupt affinity; stop and disable it",
}

Target = TypeVar("Target")
Rule = TypeVar("Rule", ThreadRule, IrqRule)


class Level(IntEnum):
    """How serious a problem is, as a logging level."""

    WARNING = logging.WARNING
    ERROR = logging.ERROR


class Code(StrEnum):
    """Stable codes for log lines and status: what happened or what is wrong."""

    PLACED = "placed"
    CAPABILITY = "capability"
    RELEASED = "released"
    DRIFT = "drift"
    THREAD_MISSING = "thread-missing"
    RULE_OVERLAP = "rule-overlap"
    UNMANAGED_THREAD = "unmanaged-thread"
    IRQ_UNMATCHED = "irq-unmatched"
    CACHE_UNAVAILABLE = "cache-unavailable"
    NOT_ISOLATED = "not-isolated"
    CONFLICTING_SERVICE = "conflicting-service"
    MODE = "mode"
    CONFIG_INVALID = "config-invalid"
    EVENTS_LOST = "events-lost"
    PLACE_FAILED = "place-failed"
    PLACE_SLOW = "place-slow"
    IRQ_MANAGED = "irq-managed"
    CACHE_FAILED = "cache-failed"
    THREAD_GONE = "thread-gone"
    STATUS_FAILED = "status-failed"
    DAEMON_STOPPED = "daemon-stopped"


@dataclass(frozen=True)
class Problem:
    """Something wrong with one item, logged when it appears and when it clears.

    message is what people see in status and verify; detail, if any, explains it in the log.
    """

    level: Level
    code: Code
    item: str
    message: str
    detail: str = field(default="", compare=False)

    def __str__(self) -> str:
        return f"{self.level.name.lower()} [{self.code}] {self.item}: {self.message}"

    def report(self) -> dict[str, str]:
        """Return the problem as JSON-ready values, as status.json and --json show it."""
        level = self.level.name.lower()
        return {"level": level, "code": str(self.code), "item": self.item, "message": self.message}


@dataclass(frozen=True)
class ThreadChange:
    """Give one thread a placement."""

    thread: Thread
    placement: Placement
    code: Code

    @property
    def item(self) -> str:
        """Return the thread's name and tid."""
        return str(self.thread)

    @property
    def found(self) -> str:
        """Return what the thread has now, limited to what the placement sets."""
        cpus = None if self.placement.cpus is None else self.thread.cpus
        return str(Placement(cpus, self.thread.policy, self.thread.priority))

    @property
    def expected(self) -> str:
        """Return the placement being set."""
        return str(self.placement)


@dataclass(frozen=True)
class IrqChange:
    """Route one interrupt to a set of cores."""

    irq: Irq
    cpus: frozenset[int]
    code: Code

    @property
    def item(self) -> str:
        """Return the interrupt's number and name."""
        return str(self.irq)

    @property
    def found(self) -> str:
        """Return the cores the interrupt may run on now."""
        return cores_text(self.irq.cpus)

    @property
    def expected(self) -> str:
        """Return the cores being set."""
        return cores_text(self.cpus)


@dataclass(frozen=True)
class CacheChange:
    """Write the cache registers that differ from the mode's layout."""

    before: Registers
    writes: Registers
    code: Code

    @property
    def item(self) -> str:
        """Return the item name shared by all cache registers."""
        return CACHE_ITEM

    @property
    def found(self) -> str:
        """Return the current values of the registers being written."""
        return ", ".join(register.show(self.before[register]) for register in sorted(self.writes))

    @property
    def expected(self) -> str:
        """Return the values being written."""
        return ", ".join(register.show(value) for register, value in sorted(self.writes.items()))


Change = ThreadChange | IrqChange | CacheChange


@dataclass(frozen=True)
class HeldThread:
    """A thread coreward placed: the placement it set and the one to give back on release."""

    placement: Placement
    original: Placement


@dataclass(frozen=True)
class HeldIrq:
    """An interrupt coreward routed: the cores it set and the ones to give back on release."""

    cpus: frozenset[int]
    original: frozenset[int]


@dataclass(frozen=True)
class HeldCache:
    """The cache registers coreward set, and each one's value before coreward first wrote it."""

    registers: Registers
    original: Registers


@dataclass(frozen=True)
class Held:
    """What coreward set and still owns, keyed by tid and interrupt number."""

    threads: Mapping[int, HeldThread] = field(default_factory=lambda: MappingProxyType({}))
    irqs: Mapping[int, HeldIrq] = field(default_factory=lambda: MappingProxyType({}))
    cache: HeldCache | None = None


@dataclass(frozen=True)
class Plan:
    """The changes that bring the system to the mode, the problems found, and what is then held."""

    changes: tuple[Change, ...]
    problems: tuple[Problem, ...]
    held: Held


@dataclass(frozen=True)
class Step(Generic[Target]):
    """The outcome for one item: a change if needed, what coreward holds for it, any problems."""

    change: Change | None = None
    held: Target | None = None
    problems: tuple[Problem, ...] = ()


def plan(mode: Mode, host: Host, snapshot: Snapshot, held: Held) -> Plan:
    """Compare the system with the mode and return what to change."""
    threads = {
        thread.tid: plan_thread(mode, host, thread, held.threads.get(thread.tid))
        for thread in snapshot.threads
    }
    irqs = {
        irq.number: _plan_irq(mode, host, irq, held.irqs.get(irq.number)) for irq in snapshot.irqs
    }
    cache = _plan_cache(mode, host, snapshot, held.cache)
    steps: list[Step[Any]] = [*threads.values(), *irqs.values(), cache]
    problems = [
        *_host_problems(host, snapshot),
        *_missing_threads(mode, snapshot.threads),
        *_unmatched_irqs(mode, host, snapshot.irqs),
        *(problem for step in steps for problem in step.problems),
    ]
    return Plan(
        changes=tuple(step.change for step in steps if step.change is not None),
        problems=tuple(problems),
        held=Held(_held(threads), _held(irqs), cache.held),
    )


def plan_thread(
    mode: Mode, host: Host, thread: Thread, held: HeldThread | None
) -> Step[HeldThread]:
    """Decide one thread: used for every thread in a scan and for each rename event."""
    rules = _thread_rules(mode, thread)
    if not rules:
        return _unmatched_thread(host, thread, held)
    rule = rules[0][1]
    cpus = None if rule.cpu is None else frozenset({rule.cpu})
    target = Placement(cpus, rule.policy, rule.priority)
    original = thread.placement if held is None else held.original
    code = _code(None if held is None else held.placement, target, thread.runs_as(target))
    return Step(
        change=None if code is None else ThreadChange(thread, target, code),
        held=HeldThread(target, original),
        problems=_overlap(str(thread), [label for label, _ in rules]),
    )


def protected(mode: Mode, threads: Iterable[Thread]) -> list[Thread]:
    """Return the live threads of protect rules, which refuse a switch away from the mode."""
    return [
        thread
        for thread in threads
        if (rules := _thread_rules(mode, thread)) and rules[0][1].protect
    ]


class DriftCounter:
    """Count drift per item over the last DRIFT_WINDOW_S seconds."""

    def __init__(self) -> None:
        self._times: dict[str, list[float]] = {}

    def record(self, item: str, now: float) -> int:
        """Record one drift of an item and return how many it had within the window."""
        cutoff = now - DRIFT_WINDOW_S
        recent = {
            key: [seen for seen in times if seen > cutoff] for key, times in self._times.items()
        }
        recent.setdefault(item, []).append(now)
        self._times = {key: times for key, times in recent.items() if times}
        return len(self._times[item])


def drift_problem(change: Change, count: int) -> Problem:
    """Return the problem for a drift just reapplied; it becomes an error at DRIFT_LIMIT."""
    message = (
        f"{change.found}, expected {change.expected}; reapplied ({count} in {DRIFT_WINDOW_S:g} s)"
    )
    if count < DRIFT_LIMIT:
        return Problem(Level.WARNING, Code.DRIFT, change.item, message)
    return Problem(Level.ERROR, Code.DRIFT, change.item, f"{message}; something keeps changing it")


# Host


def _host_problems(host: Host, snapshot: Snapshot) -> list[Problem]:
    problems = [
        Problem(Level.WARNING, Code.CONFLICTING_SERVICE, name, CONFLICTING[name])
        for name in sorted({thread.name for thread in snapshot.threads} & CONFLICTING.keys())
    ]
    if snapshot.isolated is not None and (exposed := host.shielded - snapshot.isolated):
        message = f"shielded {cores_text(exposed)} not isolated by the kernel (boot parameters)"
        problems.append(Problem(Level.WARNING, Code.NOT_ISOLATED, "host", message, NOT_ISOLATED))
    return problems


# Threads


def _thread_rules(mode: Mode, thread: Thread) -> list[tuple[str, ThreadRule]]:
    return [
        (label, rule)
        for label, rule in _labelled(mode, "thread", mode.threads)
        if fnmatchcase(thread.name, rule.name) and rule.unit in (None, thread.unit)
    ]


def _unmatched_thread(host: Host, thread: Thread, held: HeldThread | None) -> Step[HeldThread]:
    if held is not None:
        if thread.runs_as(held.original):
            return Step()
        return Step(ThreadChange(thread, held.original, Code.RELEASED))
    # Kernel threads bound to each core belong there; a user thread there was put there by hand
    if not thread.kernel and thread.cpus <= host.shielded:
        message = f"runs only on shielded {cores_text(thread.cpus)} but no rule covers it"
        return Step(problems=(Problem(Level.WARNING, Code.UNMANAGED_THREAD, str(thread), message),))
    return Step()


def _missing_threads(mode: Mode, threads: Iterable[Thread]) -> list[Problem]:
    found = {rules[0][0] for thread in threads if (rules := _thread_rules(mode, thread))}
    return [
        Problem(Level.WARNING, Code.THREAD_MISSING, f"{rule.name} ({label})", "no matching thread")
        for label, rule in _labelled(mode, "thread", mode.threads)
        if rule.required and label not in found
    ]


# Interrupts


def _irq_rules(mode: Mode, host: Host, irq: Irq) -> list[tuple[str, IrqRule]]:
    return [
        (label, rule)
        for label, rule in _labelled(mode, "irq", mode.irqs)
        if fnmatchcase(irq.name, _pattern(rule, host))
    ]


def _pattern(rule: IrqRule, host: Host) -> str:
    return host.interrupts.get(rule.name, rule.name)


def _plan_irq(mode: Mode, host: Host, irq: Irq, held: HeldIrq | None) -> Step[HeldIrq]:
    rules = _irq_rules(mode, host, irq)
    if not rules:
        if held is None or irq.cpus == held.original:
            return Step()
        return Step(IrqChange(irq, held.original, Code.RELEASED))
    target = rules[0][1].cpus
    original = irq.cpus if held is None else held.original
    code = _code(None if held is None else held.cpus, target, irq.cpus == target)
    return Step(
        change=None if code is None else IrqChange(irq, target, code),
        held=HeldIrq(target, original),
        problems=_overlap(str(irq), [label for label, _ in rules]),
    )


def _unmatched_irqs(mode: Mode, host: Host, irqs: Sequence[Irq]) -> list[Problem]:
    return [
        Problem(
            Level.WARNING,
            Code.IRQ_UNMATCHED,
            f"{rule.name} ({label})",
            f"no interrupt matches {_pattern(rule, host)!r}",
        )
        for label, rule in _labelled(mode, "irq", mode.irqs)
        if not any(fnmatchcase(irq.name, _pattern(rule, host)) for irq in irqs)
    ]


# Cache


def _plan_cache(
    mode: Mode, host: Host, snapshot: Snapshot, held: HeldCache | None
) -> Step[HeldCache]:
    # Like threads and interrupts, the cache is only touched when a mode asks for it, or to give
    # back what coreward set for an earlier mode
    if host.cache_ways is None or (not mode.cache_ways and held is None):
        return Step()
    if (found := snapshot.cache) is None:
        # Keep what is held, so the registers can still be given back once readable again
        missing = snapshot.cache_unavailable or NOT_READ
        problem = Problem(
            Level.WARNING, Code.CACHE_UNAVAILABLE, CACHE_ITEM, missing.reason, missing.detail
        )
        return Step(held=held, problems=(problem,))
    if not mode.cache_ways and held is not None:
        # Give each register back the value it had before coreward first wrote it, then hold
        # nothing, as for a released thread
        writes = _differing(held.original, found)
        return Step(CacheChange(found, writes, Code.RELEASED) if writes else None)
    cores = [register.index for register in found if register.kind is RegisterKind.CORE_CLASS]
    igpu = Register(RegisterKind.IGPU_MASK) in found
    target = _cache_registers(cache_layout(mode, host.cache_ways), cores, igpu)
    # A register is added the first time a mode writes it, with the value found then
    original = dict(held.original) if held is not None else {}
    original |= {
        register: found[register]
        for register in target.keys() - original.keys()
        if register in found
    }
    writes = _differing(target, found)
    code = _code(None if held is None else held.registers, target, not writes)
    change = None if code is None else CacheChange(found, writes, code)
    return Step(change, HeldCache(target, MappingProxyType(original)))


def _differing(values: Registers, found: Registers) -> Registers:
    return MappingProxyType(
        {register: value for register, value in values.items() if found.get(register) != value}
    )


def _cache_registers(layout: CacheLayout, cores: Iterable[int], igpu: bool) -> Registers:
    # Cores without their own class share class 0, and so does the iGPU where there is one
    classes = {placed.core: placed.clos for placed in layout.cores}
    values = {Register(RegisterKind.WAY_MASK, 0): layout.others}
    if igpu:
        values[Register(RegisterKind.IGPU_MASK)] = layout.others
    values |= {Register(RegisterKind.WAY_MASK, placed.clos): placed.mask for placed in layout.cores}
    values |= {Register(RegisterKind.CORE_CLASS, core): classes.get(core, 0) for core in cores}
    return MappingProxyType(values)


# Shared


def _labelled(mode: Mode, kind: str, rules: Sequence[Rule]) -> list[tuple[str, Rule]]:
    return [(f"{mode.name} {kind}[{index}]", rule) for index, rule in enumerate(rules, 1)]


def _code(held: Target | None, target: Target, in_place: bool) -> Code | None:
    # An item that needs a change is drift if coreward had already set this same target
    if in_place:
        return None
    return Code.DRIFT if held == target else Code.PLACED


def _overlap(item: str, labels: Sequence[str]) -> tuple[Problem, ...]:
    if len(labels) < 2:
        return ()
    message = f"matches {', '.join(labels)}; the first wins"
    return (Problem(Level.WARNING, Code.RULE_OVERLAP, item, message),)


def _held(steps: Mapping[int, Step[Target]]) -> Mapping[int, Target]:
    return MappingProxyType(
        {key: step.held for key, step in steps.items() if step.held is not None}
    )
