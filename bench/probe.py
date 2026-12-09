#!/usr/bin/env python3
"""Measure how late a named thread wakes, to judge placement by what a thread experiences.

The worker thread names itself, since coreward finds threads by name, then wakes on an absolute
period and records each wake's target time and lateness. It does not care what places it: run
it alone, or let run.py switch coreward's modes underneath it and split the samples by mode
afterwards. The samples go to a binary file; a summary goes to stdout as JSON.

    probe.py --name bench:probe --period-us 1000 --seconds 60 --out samples.bin
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import gc
import json
import os
import sys
import threading
import time
from array import array
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Final

PR_SET_NAME: Final = 15
PR_SET_TIMERSLACK: Final = 29
CLOCK_MONOTONIC: Final = 1
TIMER_ABSTIME: Final = 1
MAX_NAME_BYTES: Final = 15
NS_PER_US: Final = 1_000
NS_PER_S: Final = 1_000_000_000
PERCENTILES: Final = (50.0, 90.0, 99.0, 99.9, 99.99)
_LIBC: Final = ctypes.CDLL(None, use_errno=True)


class _Timespec(ctypes.Structure):  # pylint: disable=too-few-public-methods
    """struct timespec, for clock_nanosleep."""

    _fields_ = (("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long))


@dataclass(frozen=True)
class Samples:
    """Every wake's target time and lateness, both in CLOCK_MONOTONIC nanoseconds."""

    targets: array[int]
    lateness: array[int]

    def write(self, path: Path) -> None:
        """Write targets then lateness as native 64-bit integers."""
        with path.open("wb") as file:
            self.targets.tofile(file)
            self.lateness.tofile(file)

    @classmethod
    def read(cls, path: Path) -> Samples:
        """Read what write() wrote."""
        values: array[int] = array("q", path.read_bytes())
        half = len(values) // 2
        return cls(targets=values[:half], lateness=values[half:])

    def between(self, start_ns: int, end_ns: int) -> list[int]:
        """Return the lateness of wakes whose target lies in [start_ns, end_ns)."""
        return [
            late
            for target, late in zip(self.targets, self.lateness, strict=True)
            if start_ns <= target < end_ns
        ]


@dataclass(frozen=True)
class Window:
    """The worst wake of one stretch of time; `start_s` counts from the given origin."""

    start_s: float
    worst_us: float
    wakes: int


# One field per reported quantity
@dataclass(frozen=True)
class Summary:  # pylint: disable=too-many-instance-attributes
    """What the probe printed: who it was, how long it ran, and how late it woke."""

    name: str
    tid: int
    period_us: int
    timer_slack_ns: int
    start_ns: int
    wakes: int
    missed_periods: int
    lateness_us: dict[str, float]


def name_thread(name: str) -> None:
    """Name the calling thread, which is what coreward's rules match."""
    encoded = name.encode()
    if len(encoded) > MAX_NAME_BYTES:
        raise ValueError(f"{name!r} is longer than {MAX_NAME_BYTES} bytes")
    if _LIBC.prctl(PR_SET_NAME, ctypes.c_char_p(encoded), 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_NAME) failed")


def set_timer_slack(slack_ns: int) -> None:
    """Set how far the kernel may delay this thread's timers to batch them.

    Normal threads get 50 us by default and real-time threads none, so without this an
    unmanaged run would mostly measure the slack rather than interference.
    """
    if _LIBC.prctl(PR_SET_TIMERSLACK, ctypes.c_ulong(slack_ns), 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_TIMERSLACK) failed")


def sleep_until(deadline_ns: int) -> None:
    """Sleep until a CLOCK_MONOTONIC time, the clock time.monotonic_ns reads."""
    request = _Timespec(deadline_ns // NS_PER_S, deadline_ns % NS_PER_S)
    while (
        error := _LIBC.clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, ctypes.byref(request), None)
    ) == errno.EINTR:
        pass
    if error:
        raise OSError(error, os.strerror(error))


def measure(period_ns: int, seconds: float) -> tuple[Samples, int]:
    """Wake every period for the given time; return the samples and the periods missed."""
    samples = Samples(targets=array("q"), lateness=array("q"))
    missed = 0
    target = time.monotonic_ns() + period_ns
    end = target + int(seconds * NS_PER_S)
    # A collection mid-run would show up as lateness that is the probe's own
    gc.disable()
    try:
        while target < end:
            sleep_until(target)
            late = time.monotonic_ns() - target
            samples.targets.append(target)
            samples.lateness.append(late)
            skipped = late // period_ns
            missed += skipped
            target += (skipped + 1) * period_ns
    finally:
        gc.enable()
    return samples, missed


def percentiles(lateness_ns: Sequence[int]) -> dict[str, float]:
    """Return lateness percentiles, worst and mean in microseconds; empty for no wakes."""
    if not lateness_ns:
        return {}
    ordered = sorted(lateness_ns)
    count = len(ordered)
    stats = {
        f"p{percentile:g}": ordered[min(count - 1, int(count * percentile / 100))] / NS_PER_US
        for percentile in PERCENTILES
    }
    stats["max"] = ordered[-1] / NS_PER_US
    stats["mean"] = round(sum(ordered) / count / NS_PER_US, 3)
    return stats


def windows(samples: Samples, origin_ns: int, width_ns: int) -> list[Window]:
    """Return the worst wake of every stretch of width_ns, counted from origin_ns."""
    worst: dict[int, int] = {}
    wakes: dict[int, int] = {}
    for target, late in zip(samples.targets, samples.lateness, strict=True):
        index = (target - origin_ns) // width_ns
        worst[index] = max(worst.get(index, 0), late)
        wakes[index] = wakes.get(index, 0) + 1
    return [
        Window(
            start_s=round(index * width_ns / NS_PER_S, 3),
            worst_us=worst[index] / NS_PER_US,
            wakes=wakes[index],
        )
        for index in sorted(worst)
    ]


def run(name: str, period_us: int, seconds: float, timer_slack_ns: int) -> tuple[Summary, Samples]:
    """Run the probe in a named worker thread and return what it saw."""
    outcome: list[tuple[Summary, Samples]] = []

    def worker() -> None:
        name_thread(name)
        set_timer_slack(timer_slack_ns)
        samples, missed = measure(period_us * NS_PER_US, seconds)
        summary = Summary(
            name=name,
            tid=threading.get_native_id(),
            period_us=period_us,
            timer_slack_ns=timer_slack_ns,
            start_ns=samples.targets[0] if samples.targets else 0,
            wakes=len(samples.lateness),
            missed_periods=missed,
            lateness_us=percentiles(samples.lateness),
        )
        outcome.append((summary, samples))

    thread = threading.Thread(target=worker, name=name)
    thread.start()
    thread.join()
    if not outcome:
        raise RuntimeError("the probe thread failed; its error is above")
    return outcome[0]


def main(argv: list[str] | None = None) -> int:
    """Run one probe, write its samples if asked, and print its summary as JSON."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--name", default="bench:probe", help="thread name for coreward to match")
    parser.add_argument("--period-us", type=int, default=1000)
    parser.add_argument("--seconds", type=float, default=10.0)
    parser.add_argument(
        "--timer-slack-ns",
        type=int,
        default=1,
        help="timer slack for the probe thread; 1 makes normal and real-time runs comparable",
    )
    parser.add_argument("--out", type=Path, help="write every wake's samples here")
    args = parser.parse_args(argv)
    summary, samples = run(args.name, args.period_us, args.seconds, args.timer_slack_ns)
    if args.out is not None:
        samples.write(args.out)
    json.dump(asdict(summary), sys.stdout, indent=2)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
