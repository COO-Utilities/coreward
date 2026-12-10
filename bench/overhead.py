#!/usr/bin/env python3
"""Measure what the coreward daemon itself costs the host, its shielded cores and a placed thread.

The probe runs for the whole run on its shielded core at fifo, placed by hand at the start of
every arm, so its placement never changes. The arms differ only in the daemon: not running,
running at its usual audit, auditing ten times as often, and, with --cache-ways, the same two
with the cache in the config, which makes every audit read the cache registers of every core.
Interrupts are counted on the probe's core and on the other shielded cores, which run nothing,
so anything that reaches them while the daemon runs is the daemon's doing. An idle core can be
woken without an interrupt being counted, so --busy-core keeps one shielded core busy at fifo,
as a camera thread that spins would, and counts its interrupts on their own.

--coreward runs a given coreward program instead of the installed one, to measure a change
before it is installed.

Needs root: it stops coreward.service for the run and starts a daemon per arm with a variant of
bench.toml (audit interval and cache are host settings, so each arm needs its own daemon).
Every exit path switches the daemon to released, stops it, and starts the service again.

    sudo python3 overhead.py --cache-ways 12 --busy-core 5 --performance
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import functools
import os
import shutil
import socket
import subprocess
import sys
import time
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NoReturn

import collect
import run
from collect import Report

MODE: Final = "coreward"  # the bench.toml mode that places the probe
USUAL_AUDIT_S: Final = 2.0  # coreward's default
FAST_AUDIT_S: Final = 0.2  # ten times as often, to make any effect of the audit easier to see
PROBE_CACHE_WAYS: Final = 2


@dataclass(frozen=True)
class Arm:
    """One arm: whether the daemon runs, how often it audits, and whether it reads the cache."""

    name: str
    daemon: bool = False
    audit_interval_s: float = USUAL_AUDIT_S
    cache: bool = False


ARMS: Final = (
    Arm("manual"),
    Arm("coreward", daemon=True),
    Arm("fast-audit", daemon=True, audit_interval_s=FAST_AUDIT_S),
    Arm("cache", daemon=True, cache=True),
    Arm("cache-fast", daemon=True, audit_interval_s=FAST_AUDIT_S, cache=True),
    Arm("manual"),
)


# One field per setting of the run
@dataclass(frozen=True)
class Plan:  # pylint: disable=too-many-instance-attributes
    """What one overhead run does; a dry run (live False) touches nothing and needs no root."""

    scenario: run.Scenario
    live: bool
    performance: bool
    arm_seconds: float
    config: Path
    cores: run.Cores
    shielded: frozenset[int]
    priority: int
    cache_ways: int  # the host's L3 ways; 0 leaves out the cache arms
    busy_core: int | None
    program: str

    @property
    def arms(self) -> tuple[Arm, ...]:
        """Return the arms to run, in order."""
        return tuple(arm for arm in ARMS if self.cache_ways or not arm.cache)

    def describe(self) -> Report:
        """Return the plan as JSON-ready values, with the keys report.py reads."""
        return {
            "scenario": f"overhead-{self.scenario}",
            "arms": [dataclasses.asdict(arm) for arm in self.arms],
            "live": self.live,
            "performance": self.performance,
            "arm_seconds": self.arm_seconds,
            "settle_s": run.SETTLE_S,
            "guard_s": run.GUARD_S,
            "period_us": run.PERIOD_US,
            "probe_name": run.PROBE_NAME,
            "config": str(self.config),
            "probe_core": self.cores.probe,
            "probe_priority": self.priority,
            "shielded": collect.format_cpus(self.shielded),
            "housekeeping": collect.format_cpus(self.cores.housekeeping),
            "cache_ways": self.cache_ways,
            "busy_core": self.busy_core,
            "coreward": self.program,
            "load": [
                f"{worker.__name__.strip('_')} {core}"
                for worker, core in run.workers(self.scenario, self.cores)
            ],
        }

    def workers(self) -> list[run.Worker]:
        """Return the scenario's load and, if asked for, the busy shielded core."""
        found = run.workers(self.scenario, self.cores)
        if self.busy_core is not None:
            # Real-time only when live: a dry run has no root
            spin = functools.partial(_spin_at, priority=self.priority if self.live else 0)
            found.append((spin, self.busy_core))
        return found


def _spin_at(core: int, priority: int) -> NoReturn:
    os.sched_setaffinity(0, {core})
    if priority:
        os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(priority))
    while True:
        pass


# Configs: bench.toml with the arm's host settings


def read_probe_rule(config: Path) -> tuple[frozenset[int], int]:
    """Return the shielded cores and the probe's priority in the mode that places it."""
    data = tomllib.loads(config.read_text(encoding="utf-8"))
    rules = [
        rule for rule in data["modes"][MODE].get("thread", []) if rule.get("name") == run.PROBE_NAME
    ]
    if len(rules) != 1:
        raise ValueError(f"{config}: mode {MODE} needs one rule for {run.PROBE_NAME!r}")
    return collect.parse_cpus(data["host"]["shielded"]), int(rules[0]["priority"])


def arm_config(base: str, arm: Arm, cache_ways: int, probe_core: int) -> str:
    """Return the base config with the arm's audit interval and, for a cache arm, the cache."""
    host = [f"audit_interval_s = {arm.audit_interval_s}"]
    text = base
    if arm.cache:
        host.append(f"cache_ways = {cache_ways}")
        mode = f"cache_ways = {{ {probe_core} = {PROBE_CACHE_WAYS} }}"
        text = _insert_after(text, f"[modes.{MODE}]\n", mode)
    return _insert_after(text, "[host]\n", "\n".join(host))


def _insert_after(text: str, header: str, lines: str) -> str:
    # The settings go first in their table, which TOML allows in any order
    if text.count(header) != 1:
        raise ValueError(f"the config needs exactly one {header.strip()} table")
    return text.replace(header, f"{header}{lines}\n")


def write_configs(out: Path, plan: Plan) -> dict[str, Path]:
    """Write one config per daemon arm into the results folder and check each with coreward."""
    base = plan.config.read_text(encoding="utf-8")
    configs = {}
    for arm in plan.arms:
        if arm.daemon and arm.name not in configs:
            path = out / f"{arm.name}.toml"
            path.write_text(
                arm_config(base, arm, plan.cache_ways, plan.cores.probe), encoding="utf-8"
            )
            configs[arm.name] = path
    if shutil.which(plan.program) is not None:
        for path in configs.values():
            done = subprocess.run(
                [plan.program, "check", "--config", str(path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if done.returncode != 0:
                raise RuntimeError(f"{path.name}: {done.stdout}{done.stderr}".strip())
    return configs


# The measurement


def place_by_hand(tid: int, core: int, priority: int) -> None:
    """Pin a thread to one core at fifo, as coreward does, without coreward."""
    os.sched_setaffinity(tid, {core})
    os.sched_setscheduler(tid, os.SCHED_FIFO | os.SCHED_RESET_ON_FORK, os.sched_param(priority))


def run_arms(
    plan: Plan, configs: Mapping[str, Path], out: Path, tid: int, origin_ns: int
) -> list[Report]:
    """Run every arm on the schedule, each with its own daemon or none, and return them."""
    arm_ns = int(plan.arm_seconds * 1e9)
    results = []
    for index, arm in enumerate(plan.arms):
        start_ns = origin_ns + index * arm_ns
        run.sleep_until(start_ns)
        if plan.live:
            place_by_hand(tid, plan.cores.probe, plan.priority)
        with contextlib.ExitStack() as stack:
            switch_ms = None
            if plan.live and arm.daemon:
                config = configs[arm.name]
                log = out / f"daemon-{index}-{arm.name}.log"
                stack.enter_context(run.bench_daemon(config, log, plan.program))
                switch_ms = run.switch(config, MODE, plan.program)
            measured = measure_arm(plan, arm, tid, start_ns + arm_ns)
        results.append({"arm": arm.name, "start_ns": start_ns, "switch_ms": switch_ms, **measured})
    return results


def measure_arm(plan: Plan, arm: Arm, tid: int, end_ns: int) -> Report:
    """Count what the probe, its core, the other shielded cores and the daemon went through."""
    settled_ns = time.monotonic_ns()
    running = plan.live and arm.daemon
    daemon = collect.coreward_pid() if running else None
    tids = [tid] if daemon is None else [tid, daemon]
    before = collect.take(tids)
    run.sleep_until(end_ns)
    after = collect.take(tids)
    measured = collect.delta(before, after, frozenset({plan.cores.probe}))
    busy = frozenset() if plan.busy_core is None else frozenset({plan.busy_core})
    others = collect.delta(before, after, plan.shielded - {plan.cores.probe} - busy)
    return {
        "settled_ns": settled_ns,
        "end_ns": end_ns,
        "daemon": running,
        "audit_interval_s": arm.audit_interval_s if running else None,
        "cache": arm.cache,
        # From the interval, not counted: the daemon does not report its audits
        "expected_audits": int(measured["seconds"] / arm.audit_interval_s) if running else 0,
        "mode": collect.coreward_mode() if running else None,
        "collect": measured,
        "other_shielded": _interrupts(others),
        "busy_core": None if not busy else _interrupts(collect.delta(before, after, busy)),
    }


def _interrupts(delta: Report) -> Report:
    return {"cpus": delta["cpus"], "interrupts": delta["interrupts"]}


def summary(arm: Report) -> str:
    """Return run.py's line for the arm plus the other shielded cores and the audits."""
    busy = arm["busy_core"]
    return (
        f"{run.summary(arm)}  {_counts('other shielded', arm['other_shielded'])}"
        f"{'' if busy is None else '  ' + _counts('busy', busy)}  audits {arm['expected_audits']}"
    )


def _counts(label: str, counted: Report) -> str:
    counts = ", ".join(f"{key} {count}" for key, count in counted["interrupts"].items())
    return f"{label} {counted['cpus']}: {counts or 0}"


# Command line


def parse_plan(argv: list[str] | None) -> tuple[Plan, Path]:
    """Return the plan and output folder from the command line, checking what it needs."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--scenario",
        type=run.Scenario,
        choices=[run.Scenario.IDLE, run.Scenario.BUSY],
        default=run.Scenario.IDLE,
    )
    parser.add_argument("--arm-seconds", type=float, default=60.0)
    parser.add_argument("--config", type=Path, default=run.HERE / "bench.toml")
    parser.add_argument(
        "--cache-ways", type=int, default=0, help="ways of this host's L3; 0 leaves out cache arms"
    )
    parser.add_argument(
        "--busy-core", type=int, help="a shielded core to keep busy at fifo, as a spinning thread"
    )
    parser.add_argument(
        "--coreward", default=run.PROGRAM, help="coreward program to run; default the installed"
    )
    parser.add_argument("--performance", action="store_true", help="performance governor")
    parser.add_argument(
        "--dry-run", action="store_true", help="no daemon, no placement, no root; arms labeled"
    )
    parser.add_argument("--out", type=Path, help="results folder; default results/<host>-...")
    args = parser.parse_args(argv)
    if (not args.dry_run or args.performance) and os.geteuid() != 0:
        parser.error("the daemon, placement and the governor need root; --dry-run without")
    # A path is made absolute, since the daemon and the checks run from other directories
    program = str(Path(args.coreward).resolve()) if "/" in args.coreward else args.coreward
    if not args.dry_run and shutil.which(program) is None:
        parser.error(f"{program} is not an executable coreward")
    shielded, priority = read_probe_rule(args.config)
    cores = run.read_cores(args.config)
    if args.busy_core is not None and args.busy_core not in shielded - {cores.probe}:
        parser.error(f"--busy-core must be a shielded core other than the probe's {cores.probe}")
    plan = Plan(
        scenario=args.scenario,
        live=not args.dry_run,
        performance=args.performance,
        arm_seconds=args.arm_seconds,
        config=args.config.resolve(),
        cores=cores,
        shielded=shielded,
        priority=priority,
        cache_ways=args.cache_ways,
        busy_core=args.busy_core,
        program=program,
    )
    name = f"{socket.gethostname()}-{time.strftime(run.FOLDER_TIME)}-overhead-{plan.scenario}"
    return plan, args.out or run.RESULTS / name


def main(argv: list[str] | None = None) -> int:
    """Run every arm and write the results folder."""
    plan, out = parse_plan(argv)
    out.mkdir(parents=True)
    try:
        configs = write_configs(out, plan)
        host = collect.host(plan.config, plan.program)
        with contextlib.ExitStack() as stack:
            if plan.live:
                stack.enter_context(run.service_stopped())
            stack.enter_context(run.performance_governor(plan.performance))
            stack.enter_context(run.load(plan.workers()))
            probe_summary, arms = run.run_probe(
                len(plan.arms) * plan.arm_seconds,
                out / "samples.bin",
                lambda tid, origin_ns: run_arms(plan, configs, out, tid, origin_ns),
            )
        # Written before analysis, so the raw arms survive if the analysis fails
        run.write_json(out / "arms.json", arms)
        arms = run.write_results(out, plan.describe(), host, probe_summary)
    finally:
        run.give_back(out)
    run.print_results(arms, out, summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
