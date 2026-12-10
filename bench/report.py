#!/usr/bin/env python3
"""Turn results folders into tables and charts.

Each folder gets report.md, a table per arm, and timeline.svg, the worst wake per second across
the run with the arms shaded (if its timeline.json is there). With --summary, also one chart
across every folder given (per scenario and mode, the range from median to worst wake with
p99.9 marked, repeat runs side by side) and the same numbers as a Markdown table next to it.

Needs matplotlib, which only the machine making reports has; the host under test does not.

    report.py --summary summary.svg results/<host>-<time>-<scenario> ...
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from matplotlib import rc_context
from matplotlib.axes import Axes
from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter, NullFormatter

from collect import Report

# Categorical slots 1 to 3 of the reference palette: one color per mode, in every chart
MODE_COLORS: Final = {"released": "#257de0", "pinned": "#f47230", "coreward": "#00b894"}
OTHER_MODE: Final = "#8a8a8a"
TEXT_PRIMARY: Final = "#191919"
TEXT_SECONDARY: Final = "#666666"
GRIDLINE: Final = "#e7e7e7"
BASELINE: Final = "#c2c2c2"
SURFACE: Final = "#ffffff"
TRACE: Final = "#3d3d3d"
BAND_ALPHA: Final = 0.14
WIDE: Final = (8.0, 4.0)
TIMELINE_STEP_S: Final = 1.0  # coarser than run.py's windows, so rare spikes do not become a wall
NS_PER_S: Final = 1e9


@dataclass(frozen=True)
class Run:
    """One results folder, as run.py wrote it."""

    folder: Path
    run: Report
    arms: list[Report]
    timeline: Report | None

    @classmethod
    def load(cls, folder: Path) -> Run:
        """Read run.json, arms.json and, if there, timeline.json from a results folder."""

        def read(name: str) -> Any:
            return json.loads((folder / name).read_text(encoding="utf-8"))

        windows = read("timeline.json") if (folder / "timeline.json").exists() else None
        return cls(folder, read("run.json"), read("arms.json"), windows)

    @property
    def title(self) -> str:
        """Return the host and scenario, for chart titles."""
        return f"{self.run['host']['host']}, {self.run['plan']['scenario']}"

    def labels(self) -> list[str]:
        """Return a label per arm; a mode that comes back is marked as the repeat."""
        seen: set[str] = set()
        labels = []
        for arm in self.arms:
            labels.append(f"{arm['arm']} (again)" if arm["arm"] in seen else arm["arm"])
            seen.add(arm["arm"])
        return labels


def color(arm: Report) -> str:
    """Return the arm's mode color."""
    return MODE_COLORS.get(arm["arm"], OTHER_MODE)


def probe_thread(arm: Report) -> Report:
    """Return the probe's counters for an arm, or nothing if it was not seen."""
    found: Report = next(iter(arm["collect"]["threads"].values()), {})
    return found


def style(axes: Axes) -> None:
    """Make grid and axes recessive, as every chart here shares."""
    axes.set_facecolor(SURFACE)
    axes.grid(axis="y", color=GRIDLINE, linewidth=1)
    axes.set_axisbelow(True)
    axes.tick_params(colors=TEXT_SECONDARY, which="both")
    for side in ("top", "right", "left"):
        axes.spines[side].set_visible(False)
    axes.spines["bottom"].set_color(BASELINE)


def log_scale(axes: Axes) -> None:
    """Use a log y axis labeled with plain numbers (1,000 rather than 10 to the 3)."""
    axes.set_yscale("log")
    axes.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:,.0f}"))
    axes.yaxis.set_minor_formatter(NullFormatter())


# Charts


def worst_per_step(data: Report, step_s: float) -> tuple[list[float], list[float]]:
    """Merge the run's windows into steps of step_s; return each step's start and worst wake."""
    worst: dict[int, float] = {}
    for start, late in zip(data["start_s"], data["worst_us"], strict=True):
        index = int(start // step_s)
        worst[index] = max(worst.get(index, 0.0), late)
    starts = sorted(worst)
    return [index * step_s for index in starts], [worst[index] for index in starts]


def timeline(run: Run, data: Report, path: Path) -> None:
    """Plot the worst wake of every step, log scale, with each arm's span shaded."""
    figure = Figure(figsize=WIDE, facecolor=SURFACE)
    axes = figure.add_subplot()
    style(axes)
    origin = data["origin_ns"]
    first_arm = (run.arms[0]["start_ns"] - origin) / NS_PER_S
    axes.text(
        first_arm / 2,
        1.0,
        "settling",
        transform=axes.get_xaxis_transform(),
        ha="center",
        va="bottom",
        color=TEXT_SECONDARY,
    )
    for arm, label in zip(run.arms, run.labels(), strict=True):
        start = (arm["start_ns"] - origin) / NS_PER_S
        end = (arm["end_ns"] - origin) / NS_PER_S
        axes.axvspan(start, end, color=color(arm), alpha=BAND_ALPHA, linewidth=0)
        axes.text(
            (start + end) / 2,
            1.0,
            label,
            transform=axes.get_xaxis_transform(),
            ha="center",
            va="bottom",
            color=TEXT_PRIMARY,
        )
    starts, worst = worst_per_step(data, TIMELINE_STEP_S)
    axes.step(starts, worst, where="post", color=TRACE, linewidth=1.5)
    log_scale(axes)
    axes.set_xlim(0, starts[-1] + TIMELINE_STEP_S)
    axes.set_xlabel("seconds since the probe started", color=TEXT_SECONDARY)
    axes.set_ylabel(f"worst wake in each {TIMELINE_STEP_S:g} s (µs late)", color=TEXT_SECONDARY)
    axes.set_title(f"{run.title}: how late the probe woke", color=TEXT_PRIMARY, loc="left", pad=22)
    save(figure, path)


SCENARIO_ORDER: Final = ("idle", "busy", "intruder")


def scenario_order(runs: Sequence[Run]) -> list[str]:
    """Return the runs' scenarios, the known ones in their usual order first."""
    found = {run.run["plan"]["scenario"] for run in runs}
    return [name for name in SCENARIO_ORDER if name in found] + sorted(found - set(SCENARIO_ORDER))


# How the summary chart explains each scenario and mode to someone new to the bench
SCENARIO_TEXT: Final = {
    "idle": ("Quiet machine", "nothing else running"),
    "busy": ("Busy machine", "every other core 100% busy, one of them copying memory"),
    "intruder": (
        "Busy machine and a stray process",
        "plus a busy process on the thread's own core",
    ),
}
MODE_TEXT: Final = {
    "released": "Linux default: the thread runs wherever the scheduler puts it",
    "pinned": "Pinned with taskset: its own isolated core, normal priority",
    "coreward": "coreward: its own isolated core, real-time priority, interrupts moved away",
}
SUMMARY_SIZE: Final = (9.0, 7.6)
BAR_HEIGHT: Final = 0.7  # of one row, so neighbouring bars keep a gap
BLOCK_GAP: Final = 2.2  # rows between scenarios, room for each scenario's heading
AXIS_START_US: Final = 1.0
AXIS_END_US: Final = 80_000.0
PERIOD_LINE_US: Final = 1000.0


def worst_by_mode(runs: Sequence[Run]) -> dict[str, dict[str, list[float]]]:
    """Return, per scenario and mode, the worst wake of each run's first arm of that mode."""
    worst: dict[str, dict[str, list[float]]] = {}
    for run in runs:
        # The first arm of each mode only: a repeated released arm comes after the others
        firsts = {arm["arm"]: arm for arm in reversed(run.arms) if arm["lateness_us"]}
        scenario = worst.setdefault(run.run["plan"]["scenario"], {})
        for mode in MODE_COLORS:
            if mode in firsts:
                scenario.setdefault(mode, []).append(firsts[mode]["lateness_us"]["max"])
    return worst


def duration(microseconds: float) -> str:
    """Return a delay in the unit a reader expects: 22 µs, 841 µs, 19.8 ms."""
    if microseconds < 1000:
        return f"{microseconds:,.0f} µs"
    return f"{microseconds / 1000:,.1f} ms"


def times_lower(ratio: float) -> str:
    """Return a ratio rounded as a reader would say it: 15, 700, 900."""
    return f"{round(ratio, -2 if ratio >= 100 else 0):,.0f}×"


def summary(runs: Sequence[Run], path: Path) -> None:
    """Plot the worst wake per scenario and mode as bars, with what each one means."""
    worst = worst_by_mode(runs)
    scenarios = scenario_order(runs)
    figure = Figure(figsize=SUMMARY_SIZE, facecolor=SURFACE)
    axes = figure.add_subplot()
    style(axes)
    axes.grid(axis="y", visible=False)
    axes.grid(axis="x", color=GRIDLINE, linewidth=1)
    modes = list(MODE_COLORS)
    for block, scenario in enumerate(scenarios):
        top = block * (len(modes) + BLOCK_GAP)
        heading(axes, top, scenario, worst[scenario])
        for offset, mode in enumerate(modes):
            if mode not in worst[scenario]:
                continue
            value = max(worst[scenario][mode])
            axes.barh(
                top + offset,
                value - AXIS_START_US,
                left=AXIS_START_US,
                height=BAR_HEIGHT,
                color=MODE_COLORS[mode],
                label=MODE_TEXT[mode] if block == 0 else None,
            )
            axes.text(value * 1.2, top + offset, duration(value), va="center", color=TEXT_PRIMARY)
    period_line(axes)
    axes.set_xscale("log")
    axes.set_xlim(AXIS_START_US, AXIS_END_US)
    axes.set_xticks([1, 10, 100, 1000, 10_000], ["1 µs", "10 µs", "100 µs", "1 ms", "10 ms"])
    axes.xaxis.set_minor_formatter(NullFormatter())
    axes.set_yticks([])
    axes.set_ylim(len(scenarios) * (len(modes) + BLOCK_GAP) - BLOCK_GAP, -BLOCK_GAP)
    axes.set_xlabel("worst wake-up delay (log scale; lower is better)", color=TEXT_SECONDARY)
    figure.suptitle(
        "Worst wake-up delay of a thread that must run every 1 ms",
        x=0.01,
        ha="left",
        color=TEXT_PRIMARY,
        fontsize=14,
        weight="bold",
    )
    # The subtitle is the legend's title, so the layout makes room for both together
    legend = axes.legend(
        title=subtitle(runs, worst),
        title_fontsize=9,
        alignment="left",
        frameon=False,
        loc="lower left",
        bbox_to_anchor=(-0.01, 1.04),
        labelcolor=TEXT_PRIMARY,
        handlelength=1.2,
    )
    legend.get_title().set_color(TEXT_SECONDARY)
    save(figure, path)


def heading(axes: Axes, top: float, scenario: str, worst: dict[str, list[float]]) -> None:
    """Name a scenario above its bars, and how much lower coreward's worst wake was."""
    title, detail = SCENARIO_TEXT.get(scenario, (scenario, ""))
    left = axes.get_yaxis_transform()
    title_y, detail_y = top - 1.55, top - 0.9
    axes.text(0, title_y, title, transform=left, color=TEXT_PRIMARY, weight="bold", va="center")
    axes.text(0, detail_y, detail, transform=left, color=TEXT_SECONDARY, va="center", fontsize=9)
    if "released" in worst and "coreward" in worst:
        ratio = max(worst["released"]) / max(worst["coreward"])
        gain = f"coreward: {times_lower(ratio)} lower than default"
        axes.text(1, title_y, gain, transform=left, color=TEXT_PRIMARY, ha="right", va="center")


def period_line(axes: Axes) -> None:
    """Mark the thread's period: a wake later than this missed the next one."""
    axes.axvline(PERIOD_LINE_US, color=TEXT_SECONDARY, linewidth=1)
    axes.text(
        PERIOD_LINE_US * 1.1,
        1,
        "1 ms period: later than this misses a cycle",
        transform=axes.get_xaxis_transform(),
        color=TEXT_SECONDARY,
        fontsize=9,
        va="bottom",
    )


def subtitle(runs: Sequence[Run], worst: dict[str, dict[str, list[float]]]) -> str:
    """Return where and how the numbers were taken, and how steady coreward was."""
    host = runs[0].run["host"]["host"]
    seconds = runs[0].run["plan"]["arm_seconds"]
    every = [value for modes in worst.values() for value in modes.get("coreward", [])]
    return (
        f"{host}, real-time Linux. Each test ran {seconds:g} s, twice; bars show the worse run.\n"
        f"coreward stayed between {duration(min(every))} and {duration(max(every))} in every run; "
        "the Linux default varied widely from run to run."
    )


def save(figure: Figure, path: Path) -> None:
    """Lay out and save a chart; the suffix picks the format."""
    figure.tight_layout()
    if path.suffix != ".svg":
        figure.savefig(path)
        return
    # Text as text, not outlines, and no date or random ids, so a regenerated chart is small,
    # searchable, and only differs from the last one when the data does
    with rc_context({"svg.fonttype": "none", "svg.hashsalt": "coreward-bench"}):
        figure.savefig(path, metadata={"Date": None})


SUMMARY_COLUMNS: Final = (
    "scenario",
    "round",
    "mode",
    "median µs",
    "p99.9 µs",
    "worst µs",
    "periods missed",
    "waiting ms per s",
)


def summary_table(runs: Sequence[Run]) -> str:
    """Return the summary chart's numbers as Markdown: one row per scenario, round and mode."""
    rounds: dict[str, int] = {}
    numbered = []
    for run in runs:
        scenario = run.run["plan"]["scenario"]
        rounds[scenario] = rounds.get(scenario, 0) + 1
        numbered.append((scenario, rounds[scenario], run))
    order = scenario_order(runs)
    numbered.sort(key=lambda entry: (order.index(entry[0]), entry[1]))
    lines = ["| " + " | ".join(SUMMARY_COLUMNS) + " |", "|" + "---|" * len(SUMMARY_COLUMNS)]
    for scenario, number, run in numbered:
        firsts = {arm["arm"]: arm for arm in reversed(run.arms) if arm["lateness_us"]}
        for mode in (mode for mode in MODE_COLORS if mode in firsts):
            arm = firsts[mode]
            late = arm["lateness_us"]
            waiting = probe_thread(arm).get("wait_ms", 0) / arm["collect"]["seconds"]
            cells = [scenario, str(number), mode, f"{late['p50']:.1f}", f"{late['p99.9']:.1f}"]
            cells += [f"{late['max']:.1f}", str(arm["missed_periods"]), f"{waiting:.2f}"]
            lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


# Table


COLUMNS: Final = (
    "arm",
    "wakes",
    "missed",
    "p50 µs",
    "p99 µs",
    "p99.9 µs",
    "worst µs",
    "waited ms",
    "preempted",
    "migrations",
    "interrupts",
    "slack after switch ns",
    "switch ms",
    "coreward CPU %",
)


def row(arm: Report, label: str) -> list[str]:
    """Return one table row for an arm."""
    late = arm["lateness_us"]
    thread = probe_thread(arm)
    interrupts = arm["collect"]["interrupts"]
    sources = ", ".join(f"{key} {count}" for key, count in interrupts.items()) or "0"
    switch_ms = arm["switch_ms"]
    return [
        label,
        str(arm["wakes"]),
        str(arm["missed_periods"]),
        *(f"{late[key]:.1f}" for key in ("p50", "p99", "p99.9", "max")),
        str(thread.get("wait_ms", "")),
        str(thread.get("involuntary", "")),
        str(thread.get("migrations", "")),
        sources,
        "" if (slack := arm.get("slack_after_switch_ns")) is None else str(slack),
        "" if switch_ms is None else f"{switch_ms:.0f}",
        str(arm["collect"]["coreward_cpu_percent"] or ""),
    ]


def build_text(plan: Report) -> str:
    """Describe the coreward build a run used, when the run names one."""
    build = plan.get("coreward")
    return f" ({build})" if build else ""


def load_text(plan: Report) -> str:
    """Describe the load a run put on the machine."""
    if (core := plan.get("busy_core")) is not None:
        return f"a real-time spinner keeping shielded core {core} 100% busy"
    return ", ".join(plan.get("load", [])) or "none"


def table(run: Run) -> str:
    """Return the run's description and one row per arm as Markdown."""
    host, plan = run.run["host"], run.run["plan"]
    lines = [
        f"# {run.title}",
        "",
        (
            f"- Host {host['host']}: {host['cpu']}, kernel {host['kernel']}, isolated cores "
            f"{host['isolated'] or 'none'}, governor {', '.join(host['governors']) or 'none'}"
            f"{' (performance during the run)' if plan['performance'] else ''}"
        ),
        (
            f"- coreward program {host['coreward_program']}{build_text(plan)}, "
            f"config {host['coreward_config']}"
        ),
        (
            f"- Probe `{plan['probe_name']}` every {plan['period_us']} µs, its rules on core "
            f"{plan['probe_core']}; {plan['arm_seconds']:g} s per arm, the first "
            f"{plan['guard_s']:g} s after each switch left out"
        ),
        f"- Load: {load_text(plan)}; interrupts counted on core {plan['probe_core']}",
        "",
        "| " + " | ".join(COLUMNS) + " |",
        "|" + "---|" * len(COLUMNS),
    ]
    lines += [
        "| " + " | ".join(row(arm, label)) + " |"
        for arm, label in zip(run.arms, run.labels(), strict=True)
    ]
    if "other_shielded" in run.arms[0]:
        lines += ["", *shielded_table(run)]
    if run.arms[0].get("device") is not None:
        lines += ["", *device_table(run)]
    return "\n".join(lines) + "\n"


SHIELDED_COLUMNS: Final = (
    "arm",
    "daemon",
    "audit every s",
    "cache",
    "expected audits",
    "coreward CPU %",
    "interrupts on idle shielded cores",
    "interrupts on the busy shielded core",
)


def shielded_table(run: Run) -> list[str]:
    """Return an overhead run's daemon settings and the interrupts on the other shielded cores."""

    def counts(counted: Report | None) -> str:
        if counted is None:
            return ""
        found = ", ".join(f"{key} {count}" for key, count in counted["interrupts"].items())
        return f"{counted['cpus']}: {found or 0}"

    lines = [
        "| " + " | ".join(SHIELDED_COLUMNS) + " |",
        "|" + "---|" * len(SHIELDED_COLUMNS),
    ]
    for arm, label in zip(run.arms, run.labels(), strict=True):
        cells = [
            label,
            "running" if arm["daemon"] else "stopped",
            "" if arm["audit_interval_s"] is None else f"{arm['audit_interval_s']:g}",
            "yes" if arm["cache"] and arm["daemon"] else "no",
            str(arm["expected_audits"]),
            str(arm["collect"]["coreward_cpu_percent"] or ""),
            counts(arm["other_shielded"]),
            counts(arm.get("busy_core")),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


DEVICE_COLUMNS: Final = (
    "arm",
    "routed to",
    "device interrupts by core",
    "handler threads CPU ms",
    "NET_RX by core",
    "busy % of the cores that took them",
)


def device_table(run: Run) -> list[str]:
    """Return where the device's interrupts fired in each arm and what they cost those cores."""
    plan = run.run["plan"]

    def routed(arm: Report) -> str:
        if not arm["daemon"]:
            return "not routed (daemon stopped)"
        cores = str(plan["irq_core"]) if arm["one_irq_core"] else plan["housekeeping"]
        return f"cores {cores}" if "-" in cores or "," in cores else f"core {cores}"

    def per_core(counts: Report) -> str:
        return ", ".join(f"{core}: {count}" for core, count in counts.items()) or "none"

    lines = [
        f"Device: interrupts matching {', '.join(f'`{name}`' for name in plan['irq_patterns'])}",
        "",
        "| " + " | ".join(DEVICE_COLUMNS) + " |",
        "|" + "---|" * len(DEVICE_COLUMNS),
    ]
    for arm, label in zip(run.arms, run.labels(), strict=True):
        device = arm["device"]
        cells = [
            label,
            routed(arm),
            per_core(device["by_core"]),
            f"{device['handlers_run_ms']:g}",
            per_core(device["net_rx_by_core"]),
            per_core(device["busy_percent"]),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def main(argv: list[str] | None = None) -> int:
    """Write report.md and, where there is data for it, timeline.svg into each results folder."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("folders", type=Path, nargs="+")
    parser.add_argument("--summary", type=Path, help="also write the cross-scenario chart here")
    args = parser.parse_args(argv)
    if args.summary is not None:
        runs = [Run.load(folder) for folder in args.folders]
        summary(runs, args.summary)
        args.summary.with_suffix(".md").write_text(summary_table(runs), encoding="utf-8")
    for folder in args.folders:
        run = Run.load(folder)
        markdown = table(run)
        (folder / "report.md").write_text(markdown, encoding="utf-8")
        if run.timeline is not None:
            timeline(run, run.timeline, folder / "timeline.svg")
        sys.stdout.write(markdown + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
