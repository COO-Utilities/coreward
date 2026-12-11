"""Read, validate and lay out coreward's config: one TOML file per host.

The file has a [host] table (what the machine is) and one [modes.<name>] table per mode (how it
is used). load() checks structure: required keys, types and unknown keys. validate() checks the
rules that relate values to each other and to the host. cache_layout() turns a mode's cache ways
into L3 way masks. Nothing here touches the running system.
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Any, Final, NoReturn, Self, TypeVar

SCHEMA_VERSION: Final = 1
DEFAULT_CONFIG: Final = Path("/etc/coreward/coreward.toml")
RELEASED: Final = "released"
MAX_NAME_BYTES: Final = 15  # user thread names; the kernel keeps 15 bytes
MAX_KERNEL_NAME_BYTES: Final = 63  # kernel thread names, as /proc shows them
GLOB_CHARACTERS: Final = frozenset("*?[")
REALTIME_PRIORITIES: Final = range(1, 100)
DEFAULT_AUDIT_INTERVAL_S: Final = 2.0

Value = TypeVar("Value")
Default = TypeVar("Default")


class ConfigError(Exception):
    """A config file that cannot be read or does not match the schema."""


class Policy(StrEnum):
    """Scheduling policy of a thread rule."""

    FIFO = "fifo"
    RR = "rr"
    OTHER = "other"


@dataclass(frozen=True)
class ThreadRule:
    """Threads matched by name (and optionally systemd unit) and where they go."""

    name: str
    policy: Policy
    priority: int
    unit: str | None = None
    cpu: int | None = None
    protect: bool = False
    required: bool = False


@dataclass(frozen=True)
class IrqRule:
    """Interrupts matched by host alias or name glob, and the cores they are routed to."""

    name: str
    cpus: frozenset[int]


@dataclass(frozen=True)
class Mode:
    """How the machine is used: thread rules, interrupt routing and cache ways per core."""

    name: str
    description: str = ""
    threads: tuple[ThreadRule, ...] = ()
    irqs: tuple[IrqRule, ...] = ()
    cache_ways: Mapping[int, int] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class Host:
    """What the machine is: its cores, cache, interrupt aliases and default mode."""

    name: str
    default_mode: str
    shielded: frozenset[int]
    housekeeping: frozenset[int]
    cache_ways: int | None = None
    audit_interval_s: float = DEFAULT_AUDIT_INTERVAL_S
    interrupts: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    @property
    def package_core(self) -> int:
        """Return the core through which the cache's package-wide registers are reached.

        Reading or writing a register on another core runs code on that core, so this is a
        housekeeping core: reaching the way masks never interrupts an isolated one.
        """
        return min(self.housekeeping)


@dataclass(frozen=True)
class Config:
    """One host and its modes, as read from the file."""

    host: Host
    modes: Mapping[str, Mode]

    def mode(self, name: str) -> Mode:
        """Return a mode by name, including the built-in released mode."""
        if name == RELEASED:
            return Mode(RELEASED, "Everything back to kernel defaults")
        return self.modes[name]


@dataclass(frozen=True)
class CoreClass:
    """One placed core's L3 class of service and its way mask."""

    clos: int
    core: int
    mask: int


@dataclass(frozen=True)
class CacheLayout:
    """Way masks: class 0 (all other work, and the iGPU if any) and one class per placed core."""

    others: int
    cores: tuple[CoreClass, ...]


# CPU lists


def parse_cpus(text: str) -> frozenset[int]:
    """Expand a kernel CPU list such as "1-5,7"; raise ValueError if it is malformed."""
    cores: set[int] = set()
    for part in text.replace(" ", "").split(","):
        first, dash, last = part.partition("-")
        if not first.isdigit() or (dash and not last.isdigit()):
            raise ValueError(f"bad CPU list {text!r}")
        low, high = int(first), int(last or first)
        if low > high:
            raise ValueError(f"bad CPU range {part!r} in {text!r}")
        cores.update(range(low, high + 1))
    return frozenset(cores)


def format_cpus(cores: Iterable[int]) -> str:
    """Write core numbers as a compact CPU list."""
    ranges: list[list[int]] = []
    for core in sorted(cores):
        if ranges and core == ranges[-1][1] + 1:
            ranges[-1][1] = core
        else:
            ranges.append([core, core])
    return ",".join(str(low) if low == high else f"{low}-{high}" for low, high in ranges)


# Loading


class _Table:
    """One TOML table, read key by key; keys left unread on exit are errors."""

    def __init__(self, data: Mapping[str, Any], where: str) -> None:
        self._data = dict(data)
        self._where = where

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        error_type: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if error_type is None and self._data:
            self.fail(f"unknown key(s): {', '.join(sorted(self._data))}")

    def fail(self, message: str) -> NoReturn:
        """Raise a ConfigError located at this table."""
        raise ConfigError(f"{self._where}: {message}")

    def take(self, key: str, kind: type[Value]) -> Value:
        """Remove and return a required value of the given type."""
        if key not in self._data:
            self.fail(f"missing {key!r}")
        return self._typed(key, self._data.pop(key), kind)

    def get(self, key: str, kind: type[Value], default: Default) -> Value | Default:
        """Remove and return an optional value of the given type."""
        if key not in self._data:
            return default
        return self._typed(key, self._data.pop(key), kind)

    def cpus(self, key: str) -> frozenset[int]:
        """Remove and return a required CPU list."""
        text = self.take(key, str)
        try:
            return parse_cpus(text)
        except ValueError as error:
            self.fail(f"{key!r}: {error}")

    def table(self, key: str) -> _Table:
        """Remove and return an optional sub-table (empty when absent)."""
        return _Table(self.get(key, dict, {}), f"{self._where}.{key}")

    def tables(self, key: str) -> list[_Table]:
        """Remove and return an optional array of tables, such as [[modes.x.thread]]."""
        items = self.get(key, list, [])
        if not all(isinstance(item, dict) for item in items):
            self.fail(f"{key!r} must be written as [[...{key}]] tables")
        return [_Table(item, f"{self._where}.{key}[{n}]") for n, item in enumerate(items, 1)]

    def remaining(self, kind: type[Value]) -> dict[str, Value]:
        """Remove and return every key not yet read, for tables whose keys are names."""
        return {key: self._typed(key, self._data.pop(key), kind) for key in list(self._data)}

    def _typed(self, key: str, value: object, kind: type[Value]) -> Value:
        # A Python bool is also an int, and a TOML int is fine where a float is wanted
        if kind is float and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        if not isinstance(value, kind) or (isinstance(value, bool) and kind is not bool):
            self.fail(f"{key!r} must be {kind.__name__}, not {type(value).__name__}")
        return value


def load(path: Path) -> Config:
    """Read the config file; raise ConfigError if it does not match the schema."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ConfigError(f"{path}: cannot read: {error.strerror}") from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{path}: {error}") from None
    with _Table(data, path.name) as top:
        if top.take("schema_version", int) != SCHEMA_VERSION:
            top.fail(f"schema_version must be {SCHEMA_VERSION}")
        host = _host(top.table("host"))
        with top.table("modes") as modes:
            names = modes.remaining(dict)
            loaded = {
                name: _mode(name, _Table(body, f"modes.{name}")) for name, body in names.items()
            }
    return Config(host, MappingProxyType(loaded))


def _host(table: _Table) -> Host:
    with table:
        with table.table("interrupts") as interrupts:
            aliases = interrupts.remaining(str)
        return Host(
            name=table.take("name", str),
            default_mode=table.take("default_mode", str),
            shielded=table.cpus("shielded"),
            housekeeping=table.cpus("housekeeping"),
            cache_ways=table.get("cache_ways", int, None),
            audit_interval_s=table.get("audit_interval_s", float, DEFAULT_AUDIT_INTERVAL_S),
            interrupts=MappingProxyType(aliases),
        )


def _mode(name: str, table: _Table) -> Mode:
    with table:
        with table.table("cache_ways") as cache:
            ways = cache.remaining(int)
        if bad := [core for core in ways if not core.isdigit()]:
            table.fail(f"cache_ways keys must be core numbers, not {', '.join(bad)}")
        return Mode(
            name=name,
            description=table.get("description", str, ""),
            threads=tuple(_thread_rule(rule) for rule in table.tables("thread")),
            irqs=tuple(_irq_rule(rule) for rule in table.tables("irq")),
            cache_ways=MappingProxyType({int(core): count for core, count in ways.items()}),
        )


def _thread_rule(table: _Table) -> ThreadRule:
    with table:
        policy = table.take("policy", str)
        if policy not in {member.value for member in Policy}:
            table.fail(f"'policy' must be one of {', '.join(Policy)}, not {policy!r}")
        return ThreadRule(
            name=table.take("name", str),
            policy=Policy(policy),
            priority=table.take("priority", int),
            unit=table.get("unit", str, None),
            cpu=table.get("cpu", int, None),
            protect=table.get("protect", bool, False),
            required=table.get("required", bool, False),
        )


def _irq_rule(table: _Table) -> IrqRule:
    with table:
        return IrqRule(name=table.take("name", str), cpus=table.cpus("cpus"))


# Validation


def validate(config: Config) -> list[str]:
    """Return every problem with the host and its modes; an empty list means valid."""
    host = config.host
    problems = [f"host: {problem}" for problem in _host_problems(host)]
    if host.default_mode != RELEASED and host.default_mode not in config.modes:
        problems.append(f"host: default_mode {host.default_mode!r} is not defined")
    for mode in config.modes.values():
        problems += [f"mode {mode.name}: {problem}" for problem in mode_problems(mode, host)]
    return problems


def _host_problems(host: Host) -> list[str]:
    problems = []
    if not host.shielded:
        problems.append("no shielded cores")
    if 0 in host.shielded:
        problems.append("core 0 cannot be shielded")
    if not host.housekeeping:
        problems.append("no housekeeping cores")
    if both := host.shielded & host.housekeeping:
        problems.append(f"cores {format_cpus(both)} are both shielded and housekeeping")
    if host.cache_ways is not None and host.cache_ways < 2:
        problems.append("cache_ways must be at least 2 (one for class 0, one to give away)")
    if host.audit_interval_s <= 0:
        problems.append("audit_interval_s must be positive")
    return problems


def mode_problems(mode: Mode, host: Host) -> list[str]:
    """Return the problems with one mode on the given host."""
    problems = []
    if mode.name == RELEASED:
        problems.append(f"{RELEASED!r} is built in and cannot be redefined")
    for index, rule in enumerate(mode.threads, 1):
        label = f"thread[{index}] {rule.name!r}"
        problems += [f"{label}: {problem}" for problem in _thread_problems(rule, host)]
    for index, irq in enumerate(mode.irqs, 1):
        label = f"irq[{index}] {irq.name!r}"
        problems += [f"{label}: {problem}" for problem in _irq_problems(irq, host)]
    return problems + _cache_problems(mode, host)


def _thread_problems(rule: ThreadRule, host: Host) -> list[str]:
    problems = []
    # Only kernel threads have longer names, and they never belong to a systemd unit. "*" can
    # match nothing, so ignore it here
    limit = MAX_NAME_BYTES if rule.unit is not None else MAX_KERNEL_NAME_BYTES
    if len(rule.name.replace("*", "").encode()) > limit:
        problems.append(f"name is longer than {limit} bytes, so no thread can match")
    if rule.policy is Policy.OTHER and rule.priority != 0:
        problems.append("priority must be 0 for policy other")
    if rule.policy is not Policy.OTHER and rule.priority not in REALTIME_PRIORITIES:
        problems.append(f"priority must be 1-99 for policy {rule.policy}")
    if rule.cpu is not None and rule.cpu not in host.shielded:
        problems.append(f"cpu {rule.cpu} is not shielded ({format_cpus(host.shielded)})")
    return problems


def _irq_problems(irq: IrqRule, host: Host) -> list[str]:
    problems = []
    # A name without glob characters is an alias, and aliases must be defined by the host
    if not GLOB_CHARACTERS & set(irq.name) and irq.name not in host.interrupts:
        problems.append("not an interrupt alias in [host.interrupts] (use a glob to match by name)")
    if outside := irq.cpus - host.shielded - host.housekeeping:
        problems.append(f"cpus {format_cpus(outside)} are neither shielded nor housekeeping")
    return problems


def _cache_problems(mode: Mode, host: Host) -> list[str]:
    if not mode.cache_ways:
        return []
    if host.cache_ways is None:
        return ["cache_ways is used but [host] has no cache_ways"]
    problems = [
        f"cache_ways core {core} is not shielded"
        for core in sorted(mode.cache_ways)
        if core not in host.shielded
    ]
    problems += [
        f"cache_ways core {core} must have at least 1 way"
        for core, ways in sorted(mode.cache_ways.items())
        if ways < 1
    ]
    if (used := sum(mode.cache_ways.values())) >= host.cache_ways:
        problems.append(f"cache_ways use {used} of {host.cache_ways} ways; class 0 needs one")
    return problems


# Cache layout


def cache_layout(mode: Mode, total_ways: int) -> CacheLayout:
    """Pack each core's ways into a contiguous run, from the top way down, in core order.

    Class 0 keeps the low ways, and an integrated GPU shares them, so neither touches a placed
    core's ways. Where there is an iGPU its mask is written too, since its BIOS value varies.
    """
    classes = []
    top = total_ways
    for clos, core in enumerate(sorted(mode.cache_ways), start=1):
        top -= mode.cache_ways[core]
        classes.append(CoreClass(clos, core, _way_run(top, mode.cache_ways[core])))
    if top < 1:
        raise ValueError(f"mode {mode.name} leaves no cache way for class 0")
    return CacheLayout(others=_way_run(0, top), cores=tuple(classes))


def _way_run(start: int, length: int) -> int:
    return ((1 << length) - 1) << start
