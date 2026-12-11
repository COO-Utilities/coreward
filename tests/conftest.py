"""Shared fixtures: the example config and a writer for small test configs."""

from collections.abc import Callable
from pathlib import Path
from typing import Final

import pytest

from coreward import system
from coreward.config import Policy, parse_cpus
from coreward.daemon import LOG
from coreward.system import Thread

EXAMPLE = Path(__file__).parents[1] / "example.toml"
HOUSEKEEPING = frozenset(range(6, 14))  # as in the example config
NIC = "mlx5_comp0@pci:0000:02:00.1"
ALL_WAYS = 0xFFF


def make_thread(name: str, tid: int = 100, **fields: object) -> Thread:
    """Return a camera.service thread on the housekeeping cores at normal priority."""
    values: dict[str, object] = {
        "unit": "camera.service",
        "kernel": False,
        "cpus": HOUSEKEEPING,
        "policy": Policy.OTHER,
        "priority": 0,
    }
    return Thread(tid, name, **(values | fields))  # type: ignore[arg-type]


# A valid host with one empty mode named "test"; tests append keys and tables to that mode
BASE = """schema_version = 1
[host]
name = "test"
default_mode = "test"
shielded = "1-5"
housekeeping = "6-13"
cache_ways = 12
[host.interrupts]
nic = "mlx5_comp*"
[modes.test]
description = "test mode"
"""

ConfigWriter = Callable[[str], Path]


@pytest.fixture(name="write_config")
def fixture_write_config(tmp_path: Path) -> ConfigWriter:
    """Return a function that writes BASE plus a body and returns the file's path."""

    def write(body: str, base: str = BASE) -> Path:
        path = tmp_path / "coreward.toml"
        path.write_text(base + body, encoding="utf-8")
        return path

    return write


INTEL_MODALIAS: Final = "ven0000fam0006mod00BF:feature:,0000,0001"
AMD_MODALIAS: Final = "ven0002fam0019mod0061:feature:,0000,0001"


class FakeHost:
    """A fake /proc, /sys and /run tree, shaped like the kernel's, plus thread affinities."""

    def __init__(self, root: Path, cores: int = 14) -> None:
        self.root = root
        self.affinities: dict[int, frozenset[int]] = {}
        cpu = root / "sys/devices/system/cpu"
        cpu.mkdir(parents=True)
        (cpu / "online").write_text(f"0-{cores - 1}\n", encoding="utf-8")
        (cpu / "isolated").write_text("\n", encoding="utf-8")
        (cpu / "modalias").write_text(f"cpu:type:x86,{INTEL_MODALIAS}\n", encoding="utf-8")
        (root / "sys/kernel/irq").mkdir(parents=True)
        (root / "proc").mkdir(exist_ok=True)

    def isolate(self, cpus: str) -> None:
        """Set the kernel's isolated cores."""
        (self.root / "sys/devices/system/cpu/isolated").write_text(f"{cpus}\n", encoding="utf-8")

    def process(self, pid: int, cgroup: str = "0::/system.slice/camera.service\n") -> None:
        """Add a process with no threads yet; its threads share its cgroup."""
        (self.root / f"proc/{pid}/task").mkdir(parents=True)
        (self.root / f"proc/{pid}/cgroup").write_text(cgroup, encoding="utf-8")

    def affinity(self, tid: int) -> frozenset[int]:
        """Stand in for sched_getaffinity, which a fake tree cannot serve."""
        if tid not in self.affinities:
            raise ProcessLookupError(tid)
        return self.affinities[tid]

    def thread(self, pid: int, tid: int, name: str, **fields: object) -> None:
        """Add a thread; fields: cpus (list text), policy and priority (kernel numbers), flags."""
        values = {"cpus": "6-13", "policy": 0, "priority": 0, "flags": 0x400000} | fields
        # proc(5) fields 3 onwards; flags is field 9, rt_priority 40, policy 41
        stat = ["S"] + ["0"] * 49
        stat[9 - 3], stat[40 - 3], stat[41 - 3] = (
            str(values["flags"]),
            str(values["priority"]),
            str(values["policy"]),
        )
        task = self.root / f"proc/{pid}/task/{tid}"
        task.mkdir()
        (task / "stat").write_text(f"{tid} ({name}) {' '.join(stat)}\n", encoding="utf-8")
        (task / "cgroup").write_bytes((self.root / f"proc/{pid}/cgroup").read_bytes())
        self.affinities[tid] = parse_cpus(str(values["cpus"]))

    def irq(self, number: int, actions: str, cpus: str, effective: str | None = None) -> None:
        """Add an interrupt with its handler names, affinity and, if given, effective affinity."""
        (self.root / f"sys/kernel/irq/{number}").mkdir()
        (self.root / f"sys/kernel/irq/{number}/actions").write_text(
            f"{actions}\n", encoding="utf-8"
        )
        (self.root / f"proc/irq/{number}").mkdir(parents=True)
        affinity = self.root / f"proc/irq/{number}/smp_affinity_list"
        affinity.write_text(f"{cpus}\n", encoding="utf-8")
        if effective is not None:
            (affinity.parent / "effective_affinity_list").write_text(
                f"{effective}\n", encoding="utf-8"
            )

    def request(self, mode: str) -> None:
        """Write the active mode file, as `coreward mode` does."""
        path = self.root / "run/coreward/active"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{mode}\n", encoding="utf-8")


@pytest.fixture(autouse=True)
def fixture_restore_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo configure_logging after each test; `coreward run` calls it with pytest's stderr."""
    for attribute in ("handlers", "propagate", "level"):
        monkeypatch.setattr(LOG, attribute, getattr(LOG, attribute))


@pytest.fixture(name="fake_host")
def fixture_fake_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeHost:
    """Return an empty fake host with 14 cores and nothing isolated, serving affinities."""
    host = FakeHost(tmp_path / "root")
    monkeypatch.setattr(system, "read_affinity", host.affinity)
    return host
