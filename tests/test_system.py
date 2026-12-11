"""Reading and changing the system: fake roots for files, dicts for MSRs, and the live host."""

import ctypes
import errno
import os
import struct
import threading
from dataclasses import replace

import pytest

from conftest import AMD_MODALIAS, EXAMPLE, HOUSEKEEPING, NIC, FakeHost
from coreward import system
from coreward.config import Policy, load
from coreward.system import (
    CN_IDX_PROC,
    CORE_CLASS_MSR,
    IGPU_MASK_MSR,
    PROC_EVENT_COMM,
    RUNTIME_FILE_LIMIT,
    WAY_MASK_MSR,
    CacheRead,
    Irq,
    LiveSystem,
    Placement,
    ProcessEvents,
    Register,
    RegisterKind,
    Thread,
    Unavailable,
    UnsafeFileError,
    _proc_events,  # parsing is worth testing on its own
    cache_refusal,
    msr_reader,
    read_cache,
    read_capabilities,
    read_irqs,
    read_request,
    read_snapshot,
    read_status,
    read_thread,
    read_threads,
    set_irq,
    set_thread,
    write_cache,
    write_request,
    write_status,
)

HOST = load(EXAMPLE).host
PACKAGE = min(HOUSEKEEPING)
KERNEL_FLAGS = 0x00208040
PR_SET_NAME = 15


def test_threads_are_read_with_name_unit_and_scheduling(fake_host: FakeHost) -> None:
    fake_host.process(500, "0::/system.slice/camera.service/payload\n")
    fake_host.thread(500, 500, "camera")
    fake_host.thread(500, 501, "cam:acq", cpus="2", policy=1, priority=70)
    fake_host.thread(500, 502, "odd (name) x", policy=3)
    fake_host.process(2, "0::/\n")
    fake_host.thread(2, 2, "kthreadd", cpus="0-13", flags=KERNEL_FLAGS)
    threads = sorted(read_threads(fake_host.root), key=lambda thread: thread.tid)
    housekeeping = frozenset(range(6, 14))
    assert threads == [
        Thread(2, "kthreadd", None, True, frozenset(range(14)), Policy.OTHER, 0),
        Thread(500, "camera", "camera.service", False, housekeeping, Policy.OTHER, 0),
        Thread(501, "cam:acq", "camera.service", False, frozenset({2}), Policy.FIFO, 70),
        Thread(502, "odd (name) x", "camera.service", False, housekeeping, Policy.OTHER, 0),
    ]


@pytest.mark.parametrize(
    ("cgroup", "unit"),
    [
        ("0::/system.slice/camera@left.service\n", "camera@left.service"),
        ("0::/user.slice/user-1000.slice/session-3.scope\n", "session-3.scope"),
        ("0::/system.slice\n", None),
        ("12:cpuset:/camera\n", None),
    ],
)
def test_unit_is_the_innermost_cgroup_v2_unit(
    fake_host: FakeHost, cgroup: str, unit: str | None
) -> None:
    fake_host.process(7, cgroup)
    fake_host.thread(7, 7, "a")
    thread = read_thread(7, fake_host.root)
    assert thread is not None and thread.unit == unit


def test_threads_that_exit_while_read_are_skipped(fake_host: FakeHost) -> None:
    fake_host.process(500)
    (fake_host.root / "proc/500/task/501").mkdir()
    (fake_host.root / "proc/600").mkdir()
    (fake_host.root / "proc/self").mkdir()
    assert not list(read_threads(fake_host.root))
    assert read_thread(501, fake_host.root) is None
    assert read_thread(999, fake_host.root) is None


def test_thread_that_exits_before_its_affinity_is_read_is_skipped(fake_host: FakeHost) -> None:
    fake_host.process(7)
    fake_host.thread(7, 7, "a")
    del fake_host.affinities[7]
    assert read_thread(7, fake_host.root) is None


def test_interrupts_with_handlers_are_read_in_order(fake_host: FakeHost) -> None:
    fake_host.irq(205, "mlx5_comp0@pci:0000:02:00.1", "1,3", effective="3")
    fake_host.irq(9, "", "0-13")
    (fake_host.root / "sys/kernel/irq/77").mkdir()  # freed while being read
    fake_host.irq(124, "PCIe PME,aerdrv", "0-13")
    fake_host.irq(130, "i801_smbus", "0-13", effective="")
    assert read_irqs(fake_host.root) == [
        Irq(124, "PCIe PME,aerdrv", frozenset(range(14))),
        Irq(130, "i801_smbus", frozenset(range(14))),
        Irq(205, "mlx5_comp0@pci:0000:02:00.1", frozenset({1, 3}), frozenset({3})),
    ]


def test_cache_registers_are_read() -> None:
    values = {
        (PACKAGE, WAY_MASK_MSR): 0x03F,
        (PACKAGE, WAY_MASK_MSR + 1): 0xE00,
        (PACKAGE, IGPU_MASK_MSR): 0x1,
        (0, CORE_CLASS_MSR): 0,
        (2, CORE_CLASS_MSR): (1 << 32) | 5,  # the low bits are a monitoring id
    }

    def read(core: int, address: int) -> int:
        return values[core, address]

    assert read_cache(read, PACKAGE, cores=[0, 2], classes=2) == {
        Register(RegisterKind.WAY_MASK, 0): 0x03F,
        Register(RegisterKind.WAY_MASK, 1): 0xE00,
        Register(RegisterKind.IGPU_MASK): 0x1,
        Register(RegisterKind.CORE_CLASS, 0): 0,
        Register(RegisterKind.CORE_CLASS, 2): 1,
    }


def test_msr_reader_reads_a_register_at_its_address(fake_host: FakeHost) -> None:
    device = fake_host.root / "dev/cpu/0/msr"
    device.parent.mkdir(parents=True)
    device.write_bytes(bytes(IGPU_MASK_MSR) + (0x1).to_bytes(8, "little"))
    read_msr = msr_reader(fake_host.root)
    assert read_msr(0, IGPU_MASK_MSR) == 0x1
    with pytest.raises(OSError, match="short read"):
        read_msr(0, IGPU_MASK_MSR + 1)
    with pytest.raises(FileNotFoundError):
        read_msr(1, IGPU_MASK_MSR)


def test_cpu_without_an_igpu_has_no_igpu_register() -> None:
    values = {(0, WAY_MASK_MSR): 0x03F, (0, CORE_CLASS_MSR): 0}

    def read(core: int, address: int) -> int:
        if (core, address) not in values:
            raise OSError(5, "Input/output error")
        return values[core, address]

    assert read_cache(read, 0, cores=[0], classes=1) == {
        Register(RegisterKind.WAY_MASK, 0): 0x03F,
        Register(RegisterKind.CORE_CLASS, 0): 0,
    }


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (PermissionError(errno.EACCES, "denied"), "no permission to read the cache registers"),
        (FileNotFoundError(errno.ENOENT, "missing"), "the msr module is not loaded"),
        (OSError(errno.EIO, "Input/output error"), "cannot read MSR 0xc91 on core 0"),
    ],
)
def test_unreadable_cache_says_why(error: OSError, reason: str) -> None:
    def refuse_class_1(_core: int, address: int) -> int:
        if address == WAY_MASK_MSR + 1:
            raise error
        return 0

    missing = read_cache(refuse_class_1, 0, cores=[0], classes=2)
    assert isinstance(missing, Unavailable) and reason in missing.reason and missing.detail


def test_snapshot_reads_isolation_and_skips_cache_without_host_cache(fake_host: FakeHost) -> None:
    fake_host.isolate("1-5")
    snapshot = read_snapshot(replace(HOST, cache_ways=None), fake_host.root)
    assert (snapshot.isolated, snapshot.cache) == (frozenset(range(1, 6)), None)
    assert read_snapshot(HOST, fake_host.root).cache is None


def test_snapshot_reads_class_registers_only_when_asked(
    fake_host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[tuple[int, int]] = []

    def reader(core: int, address: int) -> int:
        read.append((core, address))
        return 0

    monkeypatch.setattr(system, "msr_reader", lambda root: reader)
    assert read_snapshot(HOST, fake_host.root, CacheRead.NONE).cache is None
    assert not read
    read_snapshot(HOST, fake_host.root, CacheRead.SHARED)
    assert {core for core, _ in read} == {PACKAGE}
    read.clear()
    read_snapshot(HOST, fake_host.root, CacheRead.ALL)
    assert {core for core, address in read if address == CORE_CLASS_MSR} == set(range(14))


def test_cache_is_refused_while_resctrl_is_mounted(
    fake_host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cache_refusal(fake_host.root) is None
    (fake_host.root / "sys/fs/resctrl").mkdir(parents=True)
    assert cache_refusal(fake_host.root) is None
    (fake_host.root / "sys/fs/resctrl/schemata").write_text("L3:0=fff\n", encoding="utf-8")
    monkeypatch.setattr(system, "msr_reader", lambda root: pytest.fail("read an MSR"))
    snapshot = read_snapshot(HOST, fake_host.root)
    assert snapshot.cache is None
    assert snapshot.cache_unavailable is not None
    assert snapshot.cache_unavailable.reason == "resctrl is mounted at /sys/fs/resctrl"


def test_cache_is_refused_on_cpus_other_than_intel(fake_host: FakeHost) -> None:
    modalias = fake_host.root / "sys/devices/system/cpu/modalias"
    modalias.write_text(f"cpu:type:x86,{AMD_MODALIAS}\n", encoding="utf-8")
    for _ in range(2):
        refused = cache_refusal(fake_host.root)
        assert refused is not None and refused.reason == "the CPU is not Intel"
        modalias.unlink(missing_ok=True)


def test_capabilities_say_what_the_host_offers(
    fake_host: FakeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(system, "msr_reader", lambda root: lambda core, address: 0)
    lacking = {item.name for item in read_capabilities(HOST, fake_host.root) if not item.ok}
    assert lacking == {"kernel", "cgroup", "interrupts"}
    (fake_host.root / "sys/kernel/realtime").write_text("1\n", encoding="utf-8")
    (fake_host.root / "sys/fs/cgroup").mkdir(parents=True)
    (fake_host.root / "sys/fs/cgroup/cgroup.controllers").write_text("cpu\n", encoding="utf-8")
    fake_host.irq(205, NIC, "6-13", effective="6")
    found = {item.name: item for item in read_capabilities(HOST, fake_host.root)}
    assert all(item.ok for item in found.values())
    assert "integrated GPU mask at 0x18b0" in found["cache"].detail
    assert read_capabilities(replace(HOST, cache_ways=None), fake_host.root)[-1].detail == (
        "not used: [host] has no cache_ways"
    )


def test_requests_are_told_apart_even_when_repeated(fake_host: FakeHost) -> None:
    assert read_request(fake_host.root) is None
    (fake_host.root / "run/coreward").mkdir(parents=True)
    first = write_request("engineering", fake_host.root)
    again = write_request("engineering", fake_host.root)
    assert read_request(fake_host.root) == again
    assert (first.name, again.name) == ("engineering", "engineering")
    assert again.owner == os.geteuid()
    assert first.stamp != again.stamp
    assert (fake_host.root / "run/coreward/active").stat().st_mode & 0o777 == 0o664


def test_status_round_trips(fake_host: FakeHost) -> None:
    assert read_status(fake_host.root) is None
    (fake_host.root / "run/coreward").mkdir(parents=True)
    write_status({"mode": "tracking"}, fake_host.root)
    assert read_status(fake_host.root) == {"mode": "tracking"}
    assert not list((fake_host.root / "run/coreward").glob(".*"))


def test_a_link_planted_at_a_temporary_name_is_not_written_through(fake_host: FakeHost) -> None:
    run = fake_host.root / "run/coreward"
    run.mkdir(parents=True)
    target = fake_host.root / "target"
    target.write_text("untouched", encoding="utf-8")
    (run / f".status.json.{os.getpid()}").symlink_to(target)
    write_status({"mode": "tracking"}, fake_host.root)
    assert target.read_text(encoding="utf-8") == "untouched"
    assert read_status(fake_host.root) == {"mode": "tracking"}


@pytest.mark.parametrize("kind", ["symlink", "hard link", "fifo", "too large"])
def test_a_request_that_is_not_one_plain_file_is_refused_unread(
    fake_host: FakeHost, kind: str
) -> None:
    run = fake_host.root / "run/coreward"
    run.mkdir(parents=True)
    secret = fake_host.root / "secret"
    secret.write_text("secret-content\n", encoding="utf-8")
    active = run / "active"
    match kind:
        case "symlink":
            active.symlink_to(secret)
        case "hard link":
            active.hardlink_to(secret)
        case "fifo":
            os.mkfifo(active)
        case _:
            active.write_bytes(b"x" * (RUNTIME_FILE_LIMIT + 1))
    with pytest.raises(UnsafeFileError) as refused:
        read_request(fake_host.root)
    assert "secret-content" not in str(refused.value)


def test_status_from_another_user_is_refused_when_an_owner_is_required(
    fake_host: FakeHost,
) -> None:
    (fake_host.root / "run/coreward").mkdir(parents=True)
    write_status({"mode": "tracking"}, fake_host.root)
    assert read_status(fake_host.root, owner=os.geteuid()) == {"mode": "tracking"}
    with pytest.raises(UnsafeFileError, match="owned by uid"):
        read_status(fake_host.root, owner=os.geteuid() + 1)


def test_interrupt_routing_writes_the_cpu_list(fake_host: FakeHost) -> None:
    fake_host.irq(205, "mlx5_comp0", "0-13")
    set_irq(205, frozenset({6, 7, 8, 13}), fake_host.root)
    assert read_irqs(fake_host.root)[0].cpus == {6, 7, 8, 13}


def test_cache_writes_masks_before_classes_and_keeps_monitoring_ids() -> None:
    registers = {(3, CORE_CLASS_MSR): 7}
    order: list[tuple[int, int]] = []

    def write(core: int, address: int, value: int) -> None:
        order.append((core, address))
        registers[core, address] = value

    writes = {
        Register(RegisterKind.CORE_CLASS, 3): 2,
        Register(RegisterKind.WAY_MASK, 2): 0x180,
        Register(RegisterKind.IGPU_MASK): 0x03F,
    }
    write_cache(writes, PACKAGE, lambda core, address: registers[core, address], write)
    assert order[-1] == (3, CORE_CLASS_MSR)
    assert registers == {
        (3, CORE_CLASS_MSR): 2 << 32 | 7,
        (PACKAGE, WAY_MASK_MSR + 2): 0x180,
        (PACKAGE, IGPU_MASK_MSR): 0x03F,
    }


def test_process_events_are_parsed_from_netlink_datagrams() -> None:
    def message(kind: int, body: bytes) -> bytes:
        event = struct.pack("=IIQ", kind, 0, 12345) + body
        connector = struct.pack("=IIIIHH", CN_IDX_PROC, 1, 0, 0, len(event), 0) + event
        length = 16 + len(connector)
        padding = b"\0" * (-length % 4)
        return struct.pack("=IHHII", length, 3, 0, 0, 0) + connector + padding

    comm = message(PROC_EVENT_COMM, struct.pack("=ii16s", 42, 40, b"cam:acq"))
    fork = message(0x1, struct.pack("=iiii", 1, 1, 43, 43))
    parsed = list(_proc_events(comm + fork))
    assert [(kind, stamp) for kind, stamp, _ in parsed] == [(PROC_EVENT_COMM, 12345), (0x1, 12345)]
    assert struct.unpack_from("=i", parsed[0][2]) == (42,)


def test_a_rename_arrives_as_an_event() -> None:
    renamed = threading.Event()
    done = threading.Event()

    def worker() -> None:
        ctypes.CDLL(None).prctl(PR_SET_NAME, b"cwtest:event", 0, 0, 0)
        renamed.set()
        done.wait(2)

    with ProcessEvents() as events:
        thread = threading.Thread(target=worker)
        thread.start()
        renamed.wait(2)
        tids = {event.tid for event in events.wait(1.0)}
        done.set()
        thread.join()
    assert thread.native_id in tids


def test_own_thread_can_be_placed_without_privilege() -> None:
    cores = sorted(os.sched_getaffinity(0))
    if len(cores) < 2:
        pytest.skip("needs two cores")
    placed: list[frozenset[int]] = []

    def worker() -> None:
        tid = threading.get_native_id()
        set_thread(tid, Placement(frozenset({cores[-1]}), Policy.OTHER, 0))
        placed.append(frozenset(os.sched_getaffinity(tid)))

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert placed == [frozenset({cores[-1]})]


def test_live_host_reads_this_thread() -> None:
    thread = read_thread(os.getpid())
    assert thread is not None and not thread.kernel
    assert thread.cpus == frozenset(os.sched_getaffinity(0))
    assert any(found.tid == os.getpid() for found in read_threads())


def test_live_system_reads_and_writes_under_its_root(fake_host: FakeHost) -> None:
    fake_host.process(7)
    fake_host.thread(7, 7, "a")
    fake_host.irq(205, "nic", "1")
    (fake_host.root / "run/coreward").mkdir(parents=True)
    live = LiveSystem(fake_host.root)
    assert [thread.tid for thread in live.snapshot(HOST, CacheRead.ALL).threads] == [7]
    assert live.thread(7) is not None and live.request() is None
    live.set_irq(205, frozenset({6}))
    live.write_status({"mode": "x"})
    assert live.read_status() == {"mode": "x"}
    with pytest.raises(FileNotFoundError):
        live.write_cache({Register(RegisterKind.IGPU_MASK): 1}, PACKAGE)
    with pytest.raises(ProcessLookupError):
        live.set_thread(2**22 + 1, Placement(None, Policy.OTHER, 0))
