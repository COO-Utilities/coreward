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


def summary(runs: Sequence[Run], path: Path) -> None:
    """Plot, per scenario and mode, the median to worst wake with p99.9 marked, log scale."""
    scenarios = scenario_order(runs)
    figure = Figure(figsize=WIDE, facecolor=SURFACE)
    axes = figure.add_subplot()
    style(axes)
    repeats: dict[str, int] = {}
    for run in runs:
        scenario = run.run["plan"]["scenario"]
        repeat = repeats[scenario] = repeats.get(scenario, -1) + 1
        # The first arm of each mode only: a repeated released arm comes after the others
        firsts = {arm["arm"]: arm for arm in reversed(run.arms) if arm["lateness_us"]}
        for index, mode in enumerate(MODE_COLORS):
            if mode in firsts:
                x = scenarios.index(scenario) + (index - 1) * 0.25 + repeat * 0.07
                first = scenario == scenarios[0] and repeat == 0
                spread(axes, x, firsts[mode]["lateness_us"], mode, labeled=first)
    log_scale(axes)
    axes.set_xticks(range(len(scenarios)), scenarios)
    axes.set_xlim(-0.5, len(scenarios) - 0.5)
    axes.set_ylabel("lateness (µs): median to worst, dot at p99.9", color=TEXT_SECONDARY)
    axes.set_title(
        f"{runs[0].run['host']['host']}: the probe under each load", color=TEXT_PRIMARY, loc="left"
    )
    axes.legend(frameon=False, loc="upper left", labelcolor=TEXT_PRIMARY)
    save(figure, path)


def spread(axes: Axes, x: float, late: Report, mode: str, *, labeled: bool) -> None:
    """Draw one arm's median-to-worst line with a dot at p99.9."""
    axes.vlines(x, late["p50"], late["max"], color=MODE_COLORS[mode], linewidth=2)
    axes.plot(
        x,
        late["p99.9"],
        marker="o",
        markersize=8,
        color=MODE_COLORS[mode],
        markeredgecolor=SURFACE,
        markeredgewidth=2,
        label=mode if labeled else None,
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
        f"- coreward program {host['coreward_program']}, config {host['coreward_config']}",
        (
            f"- Probe `{plan['probe_name']}` every {plan['period_us']} µs, its rules on core "
            f"{plan['probe_core']}; {plan['arm_seconds']:g} s per arm, the first "
            f"{plan['guard_s']:g} s after each switch left out"
        ),
        (
            f"- Load: {', '.join(plan['load']) or 'none'}; interrupts counted on core "
            f"{plan['probe_core']}"
        ),
        "",
        "| " + " | ".join(COLUMNS) + " |",
        "|" + "---|" * len(COLUMNS),
    ]
    lines += [
        "| " + " | ".join(row(arm, label)) + " |"
        for arm, label in zip(run.arms, run.labels(), strict=True)
    ]
    return "\n".join(lines) + "\n"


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
