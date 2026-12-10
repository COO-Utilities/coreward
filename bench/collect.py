"""Snapshot what the kernel reports about chosen threads and cores, and diff two snapshots.

A snapshot holds, per thread, its placement and scheduler counters (switches, migrations, time
run and time spent waiting to run), per interrupt and per softirq its count on every core, each
core's busy time, and coreward's own CPU time. The difference between two snapshots says what
the threads and cores went through in between.
Everything here reads /proc and /sys, without privilege except for other users' timer slack.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import socket
import time
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

PROC: Final = Path("/proc")
COREWARD_STATUS: Final = Path("/run/coreward/status.json")
COREWARD_CONFIG: Final = Path("/etc/coreward/coreward.toml")
ISOLATED: Final = Path("/sys/devices/system/cpu/isolated")
GOVERNOR: Final = "/sys/devices/system/cpu/cpu{}/cpufreq/scaling_governor"
NS_PER_S: Final = 1_000_000_000
STAT_UTIME_FIELD: Final = 13  # utime and stime follow it, counted after the command name
# /proc/stat per core: user nice system idle iowait irq softirq steal; guest time is in user
CPU_TIME_FIELDS: Final = 8
IDLE_FIELDS: Final = (3, 4)
POLICIES: Final = {
    os.SCHED_OTHER: "other",
    os.SCHED_FIFO: "fifo",
    os.SCHED_RR: "rr",
    os.SCHED_BATCH: "batch",
    os.SCHED_IDLE: "idle",
}

Report = dict[str, Any]


# One field per measured quantity
@dataclass(frozen=True)
class ThreadCounters:  # pylint: disable=too-many-instance-attributes
    """One thread's placement and scheduler counters at one moment."""

    tid: int
    name: str
    cpus: str
    policy: str
    priority: int
    voluntary: int
    involuntary: int
    migrations: int
    run_ns: int
    wait_ns: int
    timer_slack_ns: int | None  # None when not allowed to read it


@dataclass(frozen=True)
class Snapshot:
    """Threads, interrupts and coreward's CPU time, read together."""

    time_ns: int
    threads: Mapping[int, ThreadCounters]
    interrupts: Mapping[str, tuple[int, ...]]
    softirqs: Mapping[str, tuple[int, ...]]
    cpu_ticks: Mapping[int, tuple[int, int]]  # per core: busy and total, in clock ticks
    coreward_cpu_ns: int | None


# CPU lists


def parse_cpus(text: str) -> frozenset[int]:
    """Return the cores of a list such as `1-5,7`."""
    cores: set[int] = set()
    for part in filter(None, text.strip().split(",")):
        first, _, last = part.partition("-")
        cores.update(range(int(first), int(last or first) + 1))
    return frozenset(cores)


def format_cpus(cores: Iterable[int]) -> str:
    """Return the shortest list such as `1-5,7` for the given cores."""
    ordered = sorted(cores)
    runs: list[str] = []
    start = previous = None
    for core in [*ordered, None]:
        if previous is not None and core == previous + 1:
            previous = core
            continue
        if start is not None:
            runs.append(str(start) if start == previous else f"{start}-{previous}")
        start = previous = core
    return ",".join(runs)


# Threads


def find_threads(pattern: str) -> list[tuple[int, int]]:
    """Return (pid, tid) of every thread whose name matches the glob pattern."""
    found = []
    for comm in PROC.glob("[0-9]*/task/[0-9]*/comm"):
        try:
            name = comm.read_text(encoding="utf-8").strip()
        except (FileNotFoundError, ProcessLookupError):
            continue
        if fnmatch.fnmatchcase(name, pattern):
            found.append((int(comm.parts[2]), int(comm.parts[4])))
    return found


def read_thread(tid: int) -> ThreadCounters | None:
    """Read one thread's counters, or return None if it has exited."""
    task = PROC / str(tid)
    try:
        status = _fields(task / "status", ":")
        sched = _fields(task / "sched", ":")
        run_ns, wait_ns, _ = (int(value) for value in (task / "schedstat").read_text().split())
        # coreward sets real-time threads to reset on fork; the flag is not part of the policy
        policy = os.sched_getscheduler(tid) & ~os.SCHED_RESET_ON_FORK
        priority = os.sched_getparam(tid).sched_priority
    except (FileNotFoundError, ProcessLookupError):
        return None
    return ThreadCounters(
        tid=tid,
        name=status["Name"],
        cpus=status["Cpus_allowed_list"],
        policy=POLICIES.get(policy, str(policy)),
        priority=priority,
        voluntary=int(status["voluntary_ctxt_switches"]),
        involuntary=int(status["nonvoluntary_ctxt_switches"]),
        migrations=int(float(sched.get("se.nr_migrations", "0"))),
        run_ns=run_ns,
        wait_ns=wait_ns,
        timer_slack_ns=read_timer_slack(tid),
    )


def read_timer_slack(tid: int) -> int | None:
    """Return a thread's timer slack, or None if it has exited or this user may not read it."""
    try:
        return int((PROC / str(tid) / "timerslack_ns").read_text(encoding="utf-8"))
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None


def write_timer_slack(tid: int, slack_ns: int) -> None:
    """Set another thread's timer slack; needs CAP_SYS_NICE."""
    (PROC / str(tid) / "timerslack_ns").write_text(str(slack_ns), encoding="utf-8")


def _fields(path: Path, separator: str) -> dict[str, str]:
    # Lines of `key<separator> value`, as /proc/<tid>/status and /proc/<tid>/sched print them
    fields = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, found, value = line.partition(separator)
        if found:
            fields[key.strip()] = value.strip()
    return fields


# Interrupts


def read_interrupts() -> dict[str, tuple[int, ...]]:
    """Return every interrupt's count per core, keyed by number and handler, or by short name."""
    lines = (PROC / "interrupts").read_text(encoding="utf-8").splitlines()
    cores = len(lines[0].split())
    counts = {}
    for line in lines[1:]:
        label, _, rest = line.partition(":")
        fields = rest.split()
        values = tuple(int(value) for value in fields[:cores] if value.isdigit())
        if len(values) != cores:
            continue  # ERR and MIS have one column only
        handler = " ".join(fields[cores:])
        key = label.strip()
        counts[f"{key} {handler.split()[-1]}" if key.isdigit() and handler else key] = values
    return counts


def read_softirqs() -> dict[str, tuple[int, ...]]:
    """Return every softirq's count per core, keyed by its name, such as NET_RX."""
    lines = (PROC / "softirqs").read_text(encoding="utf-8").splitlines()
    counts = {}
    for line in lines[1:]:
        label, _, rest = line.partition(":")
        counts[label.strip()] = tuple(int(value) for value in rest.split())
    return counts


def read_cpu_ticks() -> dict[int, tuple[int, int]]:
    """Return each core's busy and total time since boot, in clock ticks."""
    ticks = {}
    for line in (PROC / "stat").read_text(encoding="utf-8").splitlines():
        label, *fields = line.split()
        if not label.startswith("cpu") or label == "cpu":
            continue
        values = [int(value) for value in fields[:CPU_TIME_FIELDS]]
        total = sum(values)
        ticks[int(label.removeprefix("cpu"))] = (total - sum(values[i] for i in IDLE_FIELDS), total)
    return ticks


# A device's interrupts


def device_interrupts(interrupts: Iterable[str], patterns: Iterable[str]) -> list[str]:
    """Return the interrupt keys ("<number> <handler>") whose handler matches any pattern."""
    return [
        key
        for key in interrupts
        if (handler := key.partition(" ")[2])
        and any(fnmatch.fnmatchcase(handler, pattern) for pattern in patterns)
    ]


def handler_threads(keys: Iterable[str]) -> list[int]:
    """Return the tids of the kernel threads that handle these interrupts (irq/<number>-...)."""
    prefixes = tuple(f"irq/{key.partition(' ')[0]}-" for key in keys)
    return [tid for _, tid in find_threads("irq/*") if _thread_name(tid).startswith(prefixes)]


def _thread_name(tid: int) -> str:
    try:
        return (PROC / str(tid) / "comm").read_text(encoding="utf-8").strip()
    except (FileNotFoundError, ProcessLookupError):
        return ""


def device_delta(
    before: Snapshot, after: Snapshot, keys: Collection[str], handlers: Collection[int]
) -> Report:
    """Return where a device's interrupts fired, their handlers' CPU time and the load there."""
    by_core: dict[int, int] = {}
    for key in keys:
        if key in before.interrupts and key in after.interrupts:
            for core, (old, new) in enumerate(zip(before.interrupts[key], after.interrupts[key])):
                if new > old:
                    by_core[core] = by_core.get(core, 0) + new - old
    run_ns = sum(
        after.threads[tid].run_ns - before.threads[tid].run_ns
        for tid in handlers
        if tid in before.threads and tid in after.threads
    )
    return {
        "interrupts": len(keys),
        "by_core": {str(core): count for core, count in sorted(by_core.items())},
        "handlers_run_ms": round(run_ns / 1e6, 3),
        "net_rx_by_core": _softirq_by_core(before, after, "NET_RX"),
        "busy_percent": {str(core): _busy_percent(before, after, core) for core in sorted(by_core)},
    }


def _softirq_by_core(before: Snapshot, after: Snapshot, name: str) -> dict[str, int]:
    old, new = before.softirqs.get(name, ()), after.softirqs.get(name, ())
    return {str(core): b - a for core, (a, b) in enumerate(zip(old, new)) if b > a}


def _busy_percent(before: Snapshot, after: Snapshot, core: int) -> float | None:
    if core not in before.cpu_ticks or core not in after.cpu_ticks:
        return None
    busy = after.cpu_ticks[core][0] - before.cpu_ticks[core][0]
    total = after.cpu_ticks[core][1] - before.cpu_ticks[core][1]
    return round(100 * busy / total, 2) if total else None


# coreward


def coreward_pid() -> int | None:
    """Return the running daemon's pid from its status file, or None."""
    try:
        return int(json.loads(COREWARD_STATUS.read_text(encoding="utf-8"))["pid"])
    except (FileNotFoundError, KeyError, ValueError):
        return None


def coreward_mode() -> str | None:
    """Return the mode the daemon last published, or None if it is not running."""
    try:
        mode = json.loads(COREWARD_STATUS.read_text(encoding="utf-8")).get("mode")
    except (FileNotFoundError, ValueError):
        return None
    return None if mode is None else str(mode)


def isolated_cpus() -> frozenset[int]:
    """Return the cores the kernel was told to isolate at boot."""
    return parse_cpus(ISOLATED.read_text(encoding="utf-8"))


def process_cpu_ns(pid: int) -> int | None:
    """Return a process's user and system CPU time, or None if it has exited."""
    try:
        stat = (PROC / str(pid) / "stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return None
    # The command name may hold spaces, so count fields after its closing parenthesis
    fields = stat.rpartition(")")[2].split()
    ticks = int(fields[STAT_UTIME_FIELD - 2]) + int(fields[STAT_UTIME_FIELD - 1])
    return ticks * NS_PER_S // os.sysconf("SC_CLK_TCK")


# Snapshots


def take(tids: Iterable[int]) -> Snapshot:
    """Read the given threads, all interrupts and coreward's CPU time."""
    threads = {tid: counters for tid in tids if (counters := read_thread(tid)) is not None}
    pid = coreward_pid()
    return Snapshot(
        time_ns=time.monotonic_ns(),
        threads=threads,
        interrupts=read_interrupts(),
        softirqs=read_softirqs(),
        cpu_ticks=read_cpu_ticks(),
        coreward_cpu_ns=None if pid is None else process_cpu_ns(pid),
    )


def delta(
    before: Snapshot, after: Snapshot, cpus: frozenset[int], tids: Collection[int] | None = None
) -> Report:
    """Return what changed between two snapshots, interrupts counted on the given cores only.

    Threads are reported in the order they were read; ``tids`` limits them to those given.
    """
    seconds = (after.time_ns - before.time_ns) / NS_PER_S
    threads = {
        str(tid): _thread_delta(before.threads[tid], counters)
        for tid, counters in after.threads.items()
        if tid in before.threads and (tids is None or tid in tids)
    }
    interrupts = {
        key: sum(counts[core] - before.interrupts[key][core] for core in cpus)
        for key, counts in after.interrupts.items()
        if key in before.interrupts
    }
    cpu = (
        None
        if before.coreward_cpu_ns is None or after.coreward_cpu_ns is None
        else after.coreward_cpu_ns - before.coreward_cpu_ns
    )
    return {
        "seconds": round(seconds, 3),
        "cpus": format_cpus(cpus),
        "threads": threads,
        "interrupts": {key: count for key, count in sorted(interrupts.items()) if count},
        "coreward_cpu_percent": None if cpu is None else round(100 * cpu / NS_PER_S / seconds, 3),
    }


def _thread_delta(before: ThreadCounters, after: ThreadCounters) -> Report:
    return {
        "name": after.name,
        "cpus": after.cpus,
        "policy": f"{after.policy} {after.priority}",
        "involuntary": after.involuntary - before.involuntary,
        "voluntary": after.voluntary - before.voluntary,
        "migrations": after.migrations - before.migrations,
        "run_ms": round((after.run_ns - before.run_ns) / 1e6, 3),
        "wait_ms": round((after.wait_ns - before.wait_ns) / 1e6, 3),
        "timer_slack_ns": after.timer_slack_ns,
    }


def host(config: Path = COREWARD_CONFIG, program: str = "coreward") -> Report:
    """Describe the host and coreward, so results can be compared later."""
    return {
        "host": socket.gethostname(),
        "kernel": os.uname().release,
        "cmdline": (PROC / "cmdline").read_text(encoding="utf-8").strip(),
        "isolated": format_cpus(isolated_cpus()),
        "cpu": _fields(PROC / "cpuinfo", ":").get("model name", ""),
        "governors": sorted(set(governors().values())),
        "coreward_mode": coreward_mode(),
        "coreward_program": _digest(shutil.which(program)),
        "coreward_config": _digest(config),
    }


def governors() -> dict[int, str]:
    """Return each core's frequency governor, for the cores that have one."""
    found = {}
    for core in range(os.cpu_count() or 1):
        path = Path(GOVERNOR.format(core))
        if path.exists():
            found[core] = path.read_text(encoding="utf-8").strip()
    return found


def _digest(path: Path | str | None) -> str | None:
    # A short hash names a program or config version without needing its source
    if path is None:
        return None
    try:
        text = Path(path).read_bytes()
    except FileNotFoundError:
        return None
    return hashlib.sha256(text).hexdigest()[:16]
