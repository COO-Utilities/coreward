"""The running system as coreward sees it: threads, interrupts and L3 cache registers.

The daemon compares these with the active mode to decide what to change. Every reader takes a
root directory, so tests can point it at a fake /proc, /sys and /dev tree. Everything except the
cache registers can be read without privilege.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import select
import socket
import struct
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from stat import S_ISREG
from types import MappingProxyType, TracebackType
from typing import Any, Final, Self

from coreward.config import Host, Policy, format_cpus, parse_cpus

ROOT: Final = Path("/")
ACTIVE_FILE: Final = Path("run/coreward/active")
STATUS_FILE: Final = Path("run/coreward/status.json")
REQUEST_PERMISSIONS: Final = 0o664  # the operator group may replace it
STATUS_PERMISSIONS: Final = 0o644
RUNTIME_FILE_LIMIT: Final = 1024 * 1024  # bytes; status.json is a few kilobytes
KERNEL_THREAD_FLAG: Final = 0x00200000  # PF_KTHREAD in the flags field of /proc/<pid>/stat
UNIT_SUFFIXES: Final = (".service", ".scope")

# Intel L3 cache allocation registers (MSRs)
WAY_MASK_MSR: Final = 0xC90  # IA32_L3_QOS_MASK_0; class n is at 0xC90 + n
CORE_CLASS_MSR: Final = 0xC8F  # IA32_PQR_ASSOC; the class is in the high 32 bits
IGPU_MASK_MSR: Final = 0x18B0
MSR_BYTES: Final = 8
LOW_32_BITS: Final = 0xFFFF_FFFF

# Process connector (linux/cn_proc.h): events for renames (comm) and new programs (exec)
NETLINK_CONNECTOR: Final = 11
CN_IDX_PROC: Final = 1
CN_VAL_PROC: Final = 1
NLMSG_DONE: Final = 3
PROC_CN_MCAST_LISTEN: Final = 1
PROC_EVENT_ACK: Final = 0x0
PROC_EVENT_EXEC: Final = 0x2
PROC_EVENT_COMM: Final = 0x200
RECEIVE_BUFFER_BYTES: Final = 8 * 1024 * 1024
DATAGRAM_BYTES: Final = 65536
ACK_TIMEOUT_S: Final = 1.0
_NLMSG_HEADER: Final = struct.Struct("=IHHII")
_CN_MSG_HEADER: Final = struct.Struct("=IIIIHH")
_PROC_EVENT_HEADER: Final = struct.Struct("=IIQ")
_FIRST_ID: Final = struct.Struct("=i")

# Batch, idle and deadline threads count as normal: coreward never sets those policies
_POLICIES: Final = {0: Policy.OTHER, 1: Policy.FIFO, 2: Policy.RR}
_POLICY_NUMBERS: Final = {Policy.OTHER: 0, Policy.FIFO: 1, Policy.RR: 2}

# A thread or process can exit between listing /proc and reading its files
_GONE: Final = (FileNotFoundError, ProcessLookupError)


def cores_text(cpus: frozenset[int]) -> str:
    """Write cores for a message: "core 2" or "cores 6-13"."""
    return f"core{'s' if len(cpus) > 1 else ''} {format_cpus(cpus)}"


@dataclass(frozen=True)
class Placement:
    """Where and how a thread runs; cpus None leaves its affinity as it is."""

    cpus: frozenset[int] | None
    policy: Policy
    priority: int

    def __str__(self) -> str:
        scheduling = f"{self.policy} {self.priority}"
        return scheduling if self.cpus is None else f"{cores_text(self.cpus)}, {scheduling}"


@dataclass(frozen=True)
class Thread:
    """One thread as /proc shows it; unit is its process's systemd unit, from the cgroup."""

    tid: int
    name: str
    unit: str | None
    kernel: bool
    cpus: frozenset[int]
    policy: Policy
    priority: int

    def __str__(self) -> str:
        return f"{self.name} tid {self.tid}"

    @property
    def placement(self) -> Placement:
        """Return where and how the thread runs now."""
        return Placement(self.cpus, self.policy, self.priority)

    def runs_as(self, placement: Placement) -> bool:
        """Return True if the thread already runs as the placement asks."""
        if (self.policy, self.priority) != (placement.policy, placement.priority):
            return False
        return placement.cpus is None or placement.cpus == self.cpus


@dataclass(frozen=True)
class Irq:
    """One interrupt: its number, its name in /proc/interrupts and the cores it may run on.

    ``effective`` is where the kernel delivers it now, one core of ``cpus`` on x86; None when the
    kernel does not report it. It is shown, never compared: audits check ``cpus`` only.
    """

    number: int
    name: str
    cpus: frozenset[int]
    effective: frozenset[int] | None = None

    def __str__(self) -> str:
        return f"irq {self.number} {self.name}"


class RegisterKind(StrEnum):
    """The three kinds of L3 cache register coreward writes."""

    CORE_CLASS = "core class"  # one per core: the class of service it runs in
    IGPU_MASK = "igpu mask"  # the ways the integrated GPU may fill
    WAY_MASK = "way mask"  # one per class: the ways its cores may fill


@dataclass(frozen=True, order=True)
class Register:
    """One L3 cache register; index is the core or the class, and unused for the iGPU."""

    kind: RegisterKind
    index: int = 0

    def show(self, value: int) -> str:
        """Write the register and a value for a message."""
        if self.kind is RegisterKind.CORE_CLASS:
            return f"core {self.index} class {value}"
        owner = "igpu" if self.kind is RegisterKind.IGPU_MASK else f"class {self.index}"
        return f"{owner} mask {value:#x}"


Registers = Mapping[Register, int]
MsrReader = Callable[[int, int], int]  # (core, address) to value; raises OSError
MsrWriter = Callable[[int, int, int], None]  # (core, address, value); raises OSError
Report = dict[str, Any]


class CacheRead(StrEnum):
    """Which cache registers a snapshot reads.

    Reading a register on another core runs code on that core, so the per-core class registers,
    one on every core, are read only when there is reason to.
    """

    NONE = "none"  # the cache is left alone
    SHARED = "shared"  # the package-wide way masks only, through a housekeeping core
    ALL = "all"  # the way masks and every core's class register


@dataclass(frozen=True)
class Snapshot:
    """Everything coreward manages, read at one moment.

    cache holds every register coreward may write, or is None when the registers cannot be read.
    isolated is None when the kernel's isolated cores were not read.
    """

    threads: tuple[Thread, ...] = ()
    irqs: tuple[Irq, ...] = ()
    cache: Registers | None = None
    isolated: frozenset[int] | None = None


def read_snapshot(host: Host, root: Path = ROOT, cache_read: CacheRead = CacheRead.ALL) -> Snapshot:
    """Read everything coreward manages on this host, and the cache registers asked for."""
    cpu = root / "sys/devices/system/cpu"
    cache = None
    if host.cache_ways is not None and cache_read is not CacheRead.NONE:
        cores = _read_cpus(cpu / "online") if cache_read is CacheRead.ALL else frozenset()
        # One class per shielded core plus class 0 is the most a mode can use
        cache = read_cache(
            msr_reader(root), host.package_core, cores, classes=len(host.shielded) + 1
        )
    return Snapshot(
        threads=tuple(read_threads(root)),
        irqs=tuple(read_irqs(root)),
        cache=cache,
        isolated=_read_cpus(cpu / "isolated"),
    )


@dataclass(frozen=True)
class Request:
    """A mode requested with `coreward mode`; stamp changes on every request, even a repeat.

    owner is the user who wrote the request, as the file's owner shows.
    """

    name: str
    stamp: tuple[int, int]
    owner: int | None = None


def read_request(root: Path = ROOT) -> Request | None:
    """Return the mode last requested, or None if none was requested since boot.

    Raise UnsafeFileError if the request file is not a plain file.
    """
    try:
        text, details = _read_runtime(root / ACTIVE_FILE)
    except FileNotFoundError:
        return None
    name = text.strip()
    return Request(name, _stamp(details), details.st_uid) if name else None


def write_request(name: str, root: Path = ROOT) -> Request:
    """Request a mode for the daemon to apply, and return the request."""
    details = _write_atomically(root / ACTIVE_FILE, f"{name}\n", REQUEST_PERMISSIONS)
    return Request(name, _stamp(details), details.st_uid)


def _stamp(details: os.stat_result) -> tuple[int, int]:
    # Each request replaces the file, so its inode and time identify the request
    return details.st_ino, details.st_mtime_ns


def read_status(root: Path = ROOT, owner: int | None = None) -> Report | None:
    """Return what the daemon last reported, or None if it never ran since boot.

    Raise UnsafeFileError if the file is not a plain file or, given an owner, that user did not
    write it; raise ValueError if it is not JSON.
    """
    try:
        text, _ = _read_runtime(root / STATUS_FILE, owner)
    except FileNotFoundError:
        return None
    status: Report = json.loads(text)
    return status


def write_status(status: Report, root: Path = ROOT) -> None:
    """Publish the daemon's state for the command line."""
    _write_atomically(root / STATUS_FILE, json.dumps(status, indent=2) + "\n", STATUS_PERMISSIONS)


# Threads


def read_threads(root: Path = ROOT) -> Iterator[Thread]:
    """Yield every thread on the host, skipping any that exit while being read."""
    # Plain strings, not Path objects: an audit reads every thread and Path overhead dominates
    proc = f"{root}/proc"
    for pid in os.listdir(proc):
        if not pid.isdigit():
            continue
        try:
            tids = os.listdir(f"{proc}/{pid}/task")
        except _GONE:
            continue
        for tid in tids:
            if thread := _read_thread(f"{proc}/{pid}/task/{tid}", int(tid)):
                yield thread


def read_thread(tid: int, root: Path = ROOT) -> Thread | None:
    """Read one thread by tid, or return None if it has exited."""
    return _read_thread(f"{root}/proc/{tid}/task/{tid}", tid)


def read_affinity(tid: int) -> frozenset[int]:
    """Return the cores a thread may run on; much cheaper than parsing /proc/<tid>/status."""
    return frozenset(os.sched_getaffinity(tid))


def _read_thread(task: str, tid: int) -> Thread | None:
    try:
        stat = _read(f"{task}/stat")
        # The name is in parentheses and may itself contain spaces and parentheses
        head, _, tail = stat.rpartition(")")
        fields = tail.split()

        def field(number: int) -> int:
            # Numbered as in proc(5); the split starts at field 3
            return int(fields[number - 3])

        kernel = bool(field(9) & KERNEL_THREAD_FLAG)
        return Thread(
            tid=tid,
            name=head.partition("(")[2],
            unit=None if kernel else _unit(_read(f"{task}/cgroup")),
            kernel=kernel,
            cpus=read_affinity(tid),
            policy=_POLICIES.get(field(41), Policy.OTHER),
            priority=field(40),
        )
    except _GONE:
        return None


def _unit(cgroup: str) -> str | None:
    # cgroup v2 line "0::/system.slice/camera.service"; the innermost unit wins
    for line in cgroup.splitlines():
        if line.startswith("0::"):
            units = [part for part in line[3:].split("/") if part.endswith(UNIT_SUFFIXES)]
            return units[-1] if units else None
    return None


# Interrupts


def read_irqs(root: Path = ROOT) -> list[Irq]:
    """Return every interrupt with a handler, in number order.

    Names come from /sys/kernel/irq/<n>/actions rather than /proc/interrupts, whose columns
    cannot be split reliably when a name contains spaces.
    """
    irqs = []
    for directory in (root / "sys/kernel/irq").iterdir():
        affinity = root / "proc/irq" / directory.name
        try:
            name = _read(directory / "actions").strip()
            cpus = _read(affinity / "smp_affinity_list").strip()
        except _GONE:
            continue
        if name:
            effective = _read_optional_cpus(affinity / "effective_affinity_list")
            irqs.append(Irq(int(directory.name), name, parse_cpus(cpus), effective))
    return sorted(irqs, key=lambda irq: irq.number)


def _read_optional_cpus(path: Path) -> frozenset[int] | None:
    # Kernels without CONFIG_GENERIC_IRQ_EFFECTIVE_AFF_MASK have no such file, and an interrupt
    # that is not active can list no core
    try:
        cpus = _read(path).strip()
    except _GONE:
        return None
    return parse_cpus(cpus) if cpus else None


# Cache


def read_cache(
    read_msr: MsrReader, package_core: int, cores: Iterable[int], classes: int
) -> Registers | None:
    """Read the cache registers, or return None if they cannot be read (no root, no msr module).

    The way masks and the iGPU mask are the same on every core, so they are read on
    package_core; the class register of each of cores is read on that core. The iGPU mask is
    included only on CPUs that have one (integrated graphics).
    """
    try:
        values = {
            Register(RegisterKind.WAY_MASK, clos): read_msr(package_core, WAY_MASK_MSR + clos)
            for clos in range(classes)
        }
        values |= {
            Register(RegisterKind.CORE_CLASS, core): read_msr(core, CORE_CLASS_MSR) >> 32
            for core in cores
        }
    except OSError:
        return None
    # Reading a register the CPU lacks fails, which here just means there is no iGPU
    with contextlib.suppress(OSError):
        values[Register(RegisterKind.IGPU_MASK)] = read_msr(package_core, IGPU_MASK_MSR)
    return MappingProxyType(values)


def msr_reader(root: Path = ROOT) -> MsrReader:
    """Return a reader for /dev/cpu/<core>/msr, which serves each register at its address."""

    def read(core: int, address: int) -> int:
        with open(root / "dev/cpu" / str(core) / "msr", "rb", buffering=0) as device:
            data = os.pread(device.fileno(), MSR_BYTES, address)
        if len(data) != MSR_BYTES:
            raise OSError(f"short read of MSR {address:#x} on core {core}")
        return int.from_bytes(data, "little")

    return read


# Changing the system


def set_thread(tid: int, placement: Placement) -> None:
    """Pin a thread, then set its scheduling; children of real-time threads start normal."""
    if placement.cpus is not None:
        os.sched_setaffinity(tid, placement.cpus)
    policy = _POLICY_NUMBERS[placement.policy]
    if placement.policy is not Policy.OTHER:
        policy |= os.SCHED_RESET_ON_FORK
    os.sched_setscheduler(tid, policy, os.sched_param(placement.priority))


def set_irq(number: int, cpus: frozenset[int], root: Path = ROOT) -> None:
    """Route an interrupt; the kernel refuses with EIO for interrupts it manages itself."""
    with open(root / "proc/irq" / str(number) / "smp_affinity_list", "w", encoding="ascii") as file:
        file.write(f"{format_cpus(cpus)}\n")


def write_cache(
    writes: Registers, package_core: int, read_msr: MsrReader, write_msr: MsrWriter
) -> None:
    """Write cache registers, way masks first so that no core joins a class before its mask.

    The way masks and the iGPU mask are written on package_core, each class on its own core.
    """
    for register, value in sorted(
        writes.items(), key=lambda item: item[0].kind is RegisterKind.CORE_CLASS
    ):
        match register.kind:
            case RegisterKind.WAY_MASK:
                write_msr(package_core, WAY_MASK_MSR + register.index, value)
            case RegisterKind.IGPU_MASK:
                write_msr(package_core, IGPU_MASK_MSR, value)
            case RegisterKind.CORE_CLASS:
                # The low 32 bits hold the core's monitoring id, which is not ours to change
                current = read_msr(register.index, CORE_CLASS_MSR)
                write_msr(register.index, CORE_CLASS_MSR, value << 32 | current & LOW_32_BITS)


def msr_writer(root: Path = ROOT) -> MsrWriter:
    """Return a writer for /dev/cpu/<core>/msr."""

    def write(core: int, address: int, value: int) -> None:
        with open(root / "dev/cpu" / str(core) / "msr", "wb", buffering=0) as device:
            os.pwrite(device.fileno(), value.to_bytes(MSR_BYTES, "little"), address)

    return write


@dataclass(frozen=True)
class LiveSystem:
    """The running host, as the daemon reads and changes it."""

    root: Path = ROOT

    def snapshot(self, host: Host, cache_read: CacheRead) -> Snapshot:
        """Read everything coreward manages, and the cache registers asked for."""
        return read_snapshot(host, self.root, cache_read)

    def thread(self, tid: int) -> Thread | None:
        """Read one thread, or return None if it has exited."""
        return read_thread(tid, self.root)

    def request(self) -> Request | None:
        """Return the mode last requested."""
        return read_request(self.root)

    def set_thread(self, tid: int, placement: Placement) -> None:
        """Place one thread."""
        set_thread(tid, placement)

    def set_irq(self, number: int, cpus: frozenset[int]) -> None:
        """Route one interrupt."""
        set_irq(number, cpus, self.root)

    def write_cache(self, writes: Registers, package_core: int) -> None:
        """Write cache registers, the package-wide ones on package_core."""
        write_cache(writes, package_core, msr_reader(self.root), msr_writer(self.root))

    def read_status(self) -> Report | None:
        """Return the status last published, from before a restart, if this user wrote it."""
        # Operators can replace it, and what it says was held is restored with root's rights
        return read_status(self.root, owner=os.geteuid())

    def write_status(self, status: Report) -> None:
        """Publish the daemon's state."""
        write_status(status, self.root)


# Process events


@dataclass(frozen=True)
class ThreadEvent:
    """A thread renamed itself, or its process started a new program."""

    tid: int
    timestamp_ns: int  # CLOCK_MONOTONIC, comparable with time.monotonic_ns()


class EventsLost(Exception):
    """The kernel dropped process events because the socket buffer was full."""


class ProcessEvents:
    """Thread renames and new programs, from the kernel's process connector.

    Subscribing needs no privilege on Linux 6.6 and newer. The first request asks for every
    event so that the kernel's acknowledgement comes through; the second narrows the stream.
    """

    def __init__(self) -> None:
        self._socket = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_CONNECTOR)
        try:
            self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RECEIVE_BUFFER_BYTES)
            self._socket.bind((0, CN_IDX_PROC))
            self._listen(None)
            self._wait_for_ack()
            self._listen(PROC_EVENT_COMM | PROC_EVENT_EXEC)
        except OSError:
            self._socket.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        error_type: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._socket.close()

    def wait(self, timeout: float) -> list[ThreadEvent]:
        """Return the events that arrive within the timeout; raise EventsLost if any were lost."""
        if not select.select([self._socket], [], [], max(timeout, 0.0))[0]:
            return []
        events: list[ThreadEvent] = []
        while True:
            try:
                datagram = self._socket.recv(DATAGRAM_BYTES, socket.MSG_DONTWAIT)
            except BlockingIOError:
                return events
            except OSError as error:
                if error.errno == errno.ENOBUFS:
                    raise EventsLost from error
                raise
            events += [
                ThreadEvent(_FIRST_ID.unpack_from(body)[0], timestamp_ns)
                for kind, timestamp_ns, body in _proc_events(datagram)
                if kind in (PROC_EVENT_COMM, PROC_EVENT_EXEC)
            ]

    def _listen(self, event_mask: int | None) -> None:
        # 4 bytes ask for every event; 8 add a mask of event types (Linux 6.6+)
        request = struct.pack("=I", PROC_CN_MCAST_LISTEN)
        if event_mask is not None:
            request += struct.pack("=I", event_mask)
        message = _CN_MSG_HEADER.pack(CN_IDX_PROC, CN_VAL_PROC, 0, 0, len(request), 0) + request
        length = _NLMSG_HEADER.size + len(message)
        header = _NLMSG_HEADER.pack(length, NLMSG_DONE, 0, 0, os.getpid())
        self._socket.sendto(header + message, (0, 0))

    def _wait_for_ack(self) -> None:
        deadline = time.monotonic() + ACK_TIMEOUT_S
        while select.select([self._socket], [], [], max(deadline - time.monotonic(), 0.0))[0]:
            for kind, _, body in _proc_events(self._socket.recv(DATAGRAM_BYTES)):
                if kind == PROC_EVENT_ACK:
                    # The error is in the event body; the connector header's ack field is not it
                    if code := _FIRST_ID.unpack_from(body)[0]:
                        raise OSError(code, f"process events refused: {os.strerror(code)}")
                    return
        raise OSError(errno.ETIMEDOUT, "process events: no acknowledgement from the kernel")


def _proc_events(datagram: bytes) -> Iterator[tuple[int, int, bytes]]:
    # Yield (event type, timestamp, body) for each process event in one netlink datagram
    offset = 0
    while offset + _NLMSG_HEADER.size <= len(datagram):
        length = _NLMSG_HEADER.unpack_from(datagram, offset)[0]
        if length < _NLMSG_HEADER.size + _CN_MSG_HEADER.size:
            return
        start = offset + _NLMSG_HEADER.size
        index, _, _, _, size, _ = _CN_MSG_HEADER.unpack_from(datagram, start)
        start += _CN_MSG_HEADER.size
        if index == CN_IDX_PROC and size >= _PROC_EVENT_HEADER.size:
            kind, _, timestamp_ns = _PROC_EVENT_HEADER.unpack_from(datagram, start)
            yield kind, timestamp_ns, datagram[start + _PROC_EVENT_HEADER.size : start + size]
        offset += (length + 3) & ~3


# Files


class UnsafeFileError(ValueError):
    """A runtime file that is a link, not a plain file, too large, or not written by its owner."""


def _write_atomically(path: Path, text: str, permissions: int) -> os.stat_result:
    # Readers see the old file or the new one, never half of one. The directory is group-writable,
    # so the temporary name is random and created exclusively: a predictable one could be a link
    # planted to redirect a root write
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fchmod(file.fileno(), permissions)
            details = os.fstat(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise
    return details


def _read_runtime(path: Path, owner: int | None = None) -> tuple[str, os.stat_result]:
    # Refuse links, so an operator cannot point a root read at another file, and anything but a
    # plain file, so a FIFO cannot block the daemon. Errors never quote the contents
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise UnsafeFileError(f"{path} is a symbolic link") from error
        raise
    with os.fdopen(descriptor, "rb") as file:
        details = os.fstat(file.fileno())
        if not S_ISREG(details.st_mode) or details.st_nlink != 1:
            raise UnsafeFileError(f"{path} is not a plain file with one link")
        if owner is not None and details.st_uid != owner:
            raise UnsafeFileError(f"{path} is owned by uid {details.st_uid}, not {owner}")
        data = file.read(RUNTIME_FILE_LIMIT + 1)
    if len(data) > RUNTIME_FILE_LIMIT:
        raise UnsafeFileError(f"{path} is larger than {RUNTIME_FILE_LIMIT} bytes")
    return data.decode("utf-8", errors="replace"), details


def _read(path: str | Path) -> str:
    # Unbuffered and undecoded until the end: /proc files are small and an audit reads thousands
    with open(path, "rb", buffering=0) as file:
        return file.read().decode("utf-8", errors="replace")


def _read_cpus(path: Path) -> frozenset[int]:
    text = _read(path).strip()
    return parse_cpus(text) if text else frozenset()
