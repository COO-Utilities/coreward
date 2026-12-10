#!/usr/bin/env python3
"""Run the probe under load while coreward switches modes, and write a results folder.

One probe runs for the whole run. After a settling time, coreward switches through the arms on a
fixed schedule (released, pinned, coreward, released by default) while the probe's counters are
snapshotted around each arm. The load comes from this script: busy processes on the
housekeeping cores, one of them copying memory to churn the shared cache, and in the `intruder`
scenario one more on the probe's own core.

Needs root: it stops coreward.service for the run and starts a daemon with bench.toml instead.
Every exit path switches that daemon to released, stops it, and starts the service again.

    sudo python3 run.py --scenario intruder --performance
"""

from __future__ import annotations

import argparse
import contextlib
import json
import multiprocessing
import os
import shutil
import socket
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, NoReturn

import collect
import probe
from collect import Report

HERE: Final = Path(__file__).resolve().parent
RESULTS: Final = HERE / "results"
ARMS: Final = ("released", "pinned", "coreward", "released")
PROBE_NAME: Final = "bench:probe"
PERIOD_US: Final = 1000
SETTLE_S: Final = 10.0  # load running, no arm yet
GUARD_S: Final = 1.0  # left out of each arm's numbers after its switch
SERVICE: Final = "coreward"
PROGRAM: Final = "coreward"  # the installed one, on PATH
STREAM_BYTES: Final = 64 << 20  # well beyond any L3, so every copy goes to memory
WINDOW_NS: Final = 100_000_000
TAIL_S: Final = 1.0
PROBE_SLACK_NS: Final = 1
POLL_S: Final = 0.05
START_TIMEOUT_S: Final = 10.0
FOLDER_TIME: Final = "%Y%m%d-%H%M%S"

Worker = tuple[Callable[[int], NoReturn], int]


class Scenario(StrEnum):
    """What else runs while the probe does."""

    IDLE = "idle"  # nothing: the floor
    BUSY = "busy"  # every housekeeping core busy
    INTRUDER = "intruder"  # busy, and one more process on the probe's core


@dataclass(frozen=True)
class Cores:
    """The probe's core and the housekeeping cores, as bench.toml gives them."""

    probe: int
    housekeeping: frozenset[int]


@dataclass(frozen=True)
class Plan:
    """What one run does."""

    scenario: Scenario
    switch: bool
    performance: bool
    arm_seconds: float
    config: Path
    cores: Cores

    def describe(self) -> Report:
        """Return the plan as JSON-ready values."""
        return {
            "scenario": str(self.scenario),
            "arms": list(ARMS),
            "switch": self.switch,
            "performance": self.performance,
            "arm_seconds": self.arm_seconds,
            "settle_s": SETTLE_S,
            "guard_s": GUARD_S,
            "period_us": PERIOD_US,
            "probe_name": PROBE_NAME,
            "config": str(self.config),
            "probe_core": self.cores.probe,
            "housekeeping": collect.format_cpus(self.cores.housekeeping),
            "load": [f"{worker.__name__.strip('_')} {core}" for worker, core in self.workers()],
        }

    def workers(self) -> list[Worker]:
        """Return the load processes the scenario calls for, each with its core."""
        return workers(self.scenario, self.cores)


# Cores and load


def read_cores(config: Path) -> Cores:
    """Return the probe's core and the housekeeping cores from a coreward config."""
    data = tomllib.loads(config.read_text(encoding="utf-8"))
    cpus = {
        rule["cpu"]
        for mode in data.get("modes", {}).values()
        for rule in mode.get("thread", [])
        if rule.get("name") == PROBE_NAME and "cpu" in rule
    }
    if len(cpus) != 1:
        raise ValueError(f"{config}: rules for {PROBE_NAME!r} must name one cpu, not {cpus}")
    return Cores(probe=cpus.pop(), housekeeping=collect.parse_cpus(data["host"]["housekeeping"]))


def workers(scenario: Scenario, cores: Cores) -> list[Worker]:
    """Return the load processes a scenario calls for, each with its core."""
    if scenario is Scenario.IDLE:
        return []
    *spinning, streaming = sorted(cores.housekeeping)
    found: list[Worker] = [(_spin, core) for core in spinning]
    found.append((_stream, streaming))
    if scenario is Scenario.INTRUDER:
        found.append((_spin, cores.probe))
    return found


def _spin(core: int) -> NoReturn:
    os.sched_setaffinity(0, {core})
    while True:
        pass


def _stream(core: int) -> NoReturn:
    os.sched_setaffinity(0, {core})
    source, target = bytearray(STREAM_BYTES), bytearray(STREAM_BYTES)
    while True:
        target[:] = source
        source[:] = target


@contextlib.contextmanager
def load(jobs: list[Worker]) -> Iterator[None]:
    """Keep the given load processes running while the block runs."""
    # fork, not the default start method, so the workers need no importable __main__
    context = multiprocessing.get_context("fork")
    processes = [context.Process(target=work, args=(core,), daemon=True) for work, core in jobs]
    for process in processes:
        process.start()
    try:
        yield
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            process.join()


# The host: governor, the installed service, the bench daemon


@contextlib.contextmanager
def performance_governor(wanted: bool) -> Iterator[None]:
    """Run every core at the performance governor while the block runs, then restore it."""
    before = collect.governors() if wanted else {}
    _set_governors(dict.fromkeys(before, "performance"))
    try:
        yield
    finally:
        _set_governors(before)


def _set_governors(governors: Mapping[int, str]) -> None:
    for core, governor in governors.items():
        Path(collect.GOVERNOR.format(core)).write_text(governor, encoding="utf-8")


@contextlib.contextmanager
def service_stopped() -> Iterator[None]:
    """Stop the installed coreward service while the block runs, if it is running."""
    active = subprocess.run(["systemctl", "is-active", "--quiet", SERVICE], check=False)
    if active.returncode != 0:
        yield
        return
    if (mode := collect.coreward_mode()) != "released":
        raise RuntimeError(f"{SERVICE}.service is in mode {mode}; switch it to released first")
    subprocess.run(["systemctl", "stop", SERVICE], check=True)
    try:
        yield
    finally:
        subprocess.run(["systemctl", "start", SERVICE], check=True)
        # Return only once the service has published, so `coreward status` right after is true
        main_pid = subprocess.run(
            ["systemctl", "show", "--property=MainPID", "--value", SERVICE],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        wait_for(lambda: str(collect.coreward_pid()) == main_pid, f"{SERVICE}.service to start")


@contextlib.contextmanager
def bench_daemon(config: Path, log: Path, program: str = PROGRAM) -> Iterator[None]:
    """Run coreward with the bench config while the block runs, released when it ends."""
    command = [program, "run", "--config", str(config)]
    with (
        log.open("w", encoding="utf-8") as output,
        # Its own session, so a Ctrl-C reaches this script but not the daemon it must release
        subprocess.Popen(
            command, stdout=output, stderr=subprocess.STDOUT, start_new_session=True
        ) as daemon,
    ):
        try:
            wait_for(lambda: collect.coreward_pid() == daemon.pid, "the bench daemon to start")
            yield
        finally:
            try:
                switch(config, "released", program)
            finally:
                daemon.terminate()


def switch(config: Path, mode: str, program: str = PROGRAM) -> float:
    """Switch coreward's mode and return the milliseconds until the daemon confirmed it."""
    start = time.monotonic_ns()
    command = [program, "mode", mode, "--config", str(config)]
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise RuntimeError(f"coreward mode {mode} failed: {done.stdout}{done.stderr}".strip())
    return (time.monotonic_ns() - start) / 1e6


def wait_for(ready: Callable[[], bool], what: str) -> None:
    """Poll until ready() is true, or fail after a few seconds."""
    deadline = time.monotonic() + START_TIMEOUT_S
    while not ready():
        if time.monotonic() > deadline:
            raise RuntimeError(f"gave up waiting for {what} after {START_TIMEOUT_S} s")
        time.sleep(POLL_S)


def sleep_until(deadline_ns: int) -> None:
    """Sleep until a time.monotonic_ns() value."""
    time.sleep(max(0.0, (deadline_ns - time.monotonic_ns()) / 1e9))


# The measurement


def probe_tid(name: str) -> int:
    """Return the tid of the one thread with the probe's name, once it has started."""
    found: list[tuple[int, int]] = []

    def started() -> bool:
        found[:] = collect.find_threads(name)
        return bool(found)

    wait_for(started, f"a thread named {name}")
    if len(found) > 1:
        raise RuntimeError(f"{len(found)} threads are named {name}; stop the others")
    return found[0][1]


def run_arms(plan: Plan, tid: int, origin_ns: int) -> list[Report]:
    """Switch through the arms on the schedule and return each arm's times and counters."""
    arm_ns = int(plan.arm_seconds * 1e9)
    arms = []
    for index, arm in enumerate(ARMS):
        start_ns = origin_ns + index * arm_ns
        sleep_until(start_ns)
        switch_ms = switch(plan.config, arm) if plan.switch else None
        # Leaving a real-time policy resets a thread's timer slack to the default; put the
        # probe's back so every arm measures interference, not slack
        slack_after_switch = collect.read_timer_slack(tid)
        if plan.switch and slack_after_switch != PROBE_SLACK_NS:
            collect.write_timer_slack(tid, PROBE_SLACK_NS)
        settled_ns = time.monotonic_ns()
        before = collect.take([tid])
        sleep_until(start_ns + arm_ns)
        after = collect.take([tid])
        arms.append(
            {
                "arm": arm,
                "mode": collect.coreward_mode(),
                "start_ns": start_ns,
                "settled_ns": settled_ns,
                "end_ns": start_ns + arm_ns,
                "switch_ms": switch_ms,
                "slack_after_switch_ns": slack_after_switch,
                "collect": collect.delta(before, after, frozenset({plan.cores.probe})),
            }
        )
    return arms


def measure(plan: Plan, samples_path: Path) -> tuple[Report, list[Report]]:
    """Run the probe across every arm; return its summary and the arms."""
    return run_probe(
        len(ARMS) * plan.arm_seconds,
        samples_path,
        lambda tid, origin_ns: run_arms(plan, tid, origin_ns),
    )


def run_probe(
    arms_seconds: float, samples_path: Path, arms: Callable[[int, int], list[Report]]
) -> tuple[Report, list[Report]]:
    """Run the probe through the settling time and the arms; return its summary and the arms.

    arms(tid, origin_ns) runs the arms from origin_ns on, the end of the settling time.
    """
    seconds = SETTLE_S + arms_seconds + TAIL_S
    command = [
        sys.executable,
        str(HERE / "probe.py"),
        f"--name={PROBE_NAME}",
        f"--period-us={PERIOD_US}",
        f"--seconds={seconds}",
        f"--timer-slack-ns={PROBE_SLACK_NS}",
        f"--out={samples_path}",
    ]
    launched_ns = time.monotonic_ns()
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as process:
        results = arms(probe_tid(PROBE_NAME), launched_ns + int(SETTLE_S * 1e9))
        output, _ = process.communicate()
    if process.returncode:
        raise subprocess.CalledProcessError(process.returncode, command)
    return json.loads(output), results


def analyze(arms: list[Report], samples: probe.Samples) -> None:
    """Add each arm's lateness to it, leaving out the guard time after each switch."""
    guard_ns = int(GUARD_S * 1e9)
    period_ns = PERIOD_US * 1000
    for arm in arms:
        lateness = samples.between(arm["settled_ns"] + guard_ns, arm["end_ns"])
        arm["wakes"] = len(lateness)
        arm["missed_periods"] = sum(late // period_ns for late in lateness)
        arm["lateness_us"] = probe.percentiles(lateness)


def summary(arm: Report) -> str:
    """Return one line with the numbers to glance at after a run."""
    late = arm["lateness_us"]
    thread: Report = next(iter(arm["collect"]["threads"].values()), {})
    return (
        f"{arm['arm']:>9}: p50 {late['p50']:8.1f} us  p99.9 {late['p99.9']:8.1f} us  "
        f"max {late['max']:8.1f} us  preempted {thread.get('involuntary', '?'):>5}  "
        f"interrupts on {arm['collect']['cpus']}: {sum(arm['collect']['interrupts'].values())}"
    )


# Command line and results


def parse_plan(argv: list[str] | None) -> tuple[Plan, Path]:
    """Return the plan and output folder from the command line, checking what it needs."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--scenario", type=Scenario, choices=list(Scenario), required=True)
    parser.add_argument("--arm-seconds", type=float, default=60.0)
    parser.add_argument("--config", type=Path, default=HERE / "bench.toml")
    parser.add_argument("--performance", action="store_true", help="performance governor")
    parser.add_argument(
        "--no-switch", action="store_true", help="dry run: label arms, touch nothing; no root"
    )
    parser.add_argument("--out", type=Path, help="results folder; default results/<host>-...")
    args = parser.parse_args(argv)
    needs_root = not args.no_switch or args.performance
    if needs_root and os.geteuid() != 0:
        parser.error("switching modes and the governor need root; --no-switch for a dry run")
    if not args.no_switch and shutil.which("coreward") is None:
        parser.error("coreward is not on PATH")
    plan = Plan(
        scenario=args.scenario,
        switch=not args.no_switch,
        performance=args.performance,
        arm_seconds=args.arm_seconds,
        config=args.config.resolve(),
        cores=read_cores(args.config),
    )
    name = f"{socket.gethostname()}-{time.strftime(FOLDER_TIME)}-{plan.scenario}"
    return plan, args.out or RESULTS / name


def write_json(path: Path, report: Report | list[Report], *, indent: int | None = 2) -> None:
    """Write one report as JSON, indented unless asked not to."""
    path.write_text(json.dumps(report, indent=indent) + "\n", encoding="utf-8")


def give_back(folder: Path) -> None:
    """Hand the results to the user who ran sudo, so they can move and delete them."""
    uid, gid = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if os.geteuid() != 0 or uid is None or gid is None:
        return
    for path in [folder, *folder.iterdir()]:
        os.chown(path, int(uid), int(gid))


def write_results(out: Path, plan: Report, host: Report, probe_summary: Report) -> list[Report]:
    """Analyze the samples against the arms and write run.json, arms.json and timeline.json."""
    arms: list[Report] = json.loads((out / "arms.json").read_text(encoding="utf-8"))
    samples = probe.Samples.read(out / "samples.bin")
    analyze(arms, samples)
    write_json(out / "arms.json", arms)
    write_json(out / "run.json", {"host": host, "plan": plan, "probe": probe_summary})
    windows = probe.windows(samples, samples.targets[0], WINDOW_NS)
    write_json(
        out / "timeline.json",
        {
            "origin_ns": samples.targets[0],
            "window_s": WINDOW_NS / 1e9,
            "start_s": [window.start_s for window in windows],
            "worst_us": [window.worst_us for window in windows],
            "wakes": [window.wakes for window in windows],
        },
        indent=None,  # thousands of numbers; one per line would triple the file
    )
    return arms


def print_results(arms: list[Report], out: Path, line: Callable[[Report], str]) -> None:
    """Print one line per arm and where the results are."""
    for arm in arms:
        print(line(arm))
    print(f"results in {out}")


def main(argv: list[str] | None = None) -> int:
    """Run every arm of the plan and write the results folder."""
    plan, out = parse_plan(argv)
    out.mkdir(parents=True)
    host = collect.host(plan.config)
    try:
        with contextlib.ExitStack() as stack:
            if plan.switch:
                stack.enter_context(service_stopped())
                stack.enter_context(bench_daemon(plan.config, out / "daemon.log"))
            stack.enter_context(performance_governor(plan.performance))
            stack.enter_context(load(plan.workers()))
            probe_summary, arms = measure(plan, out / "samples.bin")
        # Written before analysis, so the raw arms survive if the analysis fails
        write_json(out / "arms.json", arms)
        arms = write_results(out, plan.describe(), host, probe_summary)
    finally:
        give_back(out)
    print_results(arms, out, summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
