"""The coreward command line. Commands never prompt and accept --json."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Final, NoReturn

from coreward import __version__
from coreward.config import (
    DEFAULT_CONFIG,
    RELEASED,
    CacheLayout,
    Config,
    ConfigError,
    Mode,
    cache_layout,
    load,
    mode_problems,
    validate,
)
from coreward.daemon import LOG, Daemon, configure_logging
from coreward.plan import CACHE_ITEM, Change, Code, Held, Level, Plan, Problem, plan, protected
from coreward.system import (
    ACTIVE_FILE,
    ROOT,
    LiveSystem,
    ProcessEvents,
    Report,
    Request,
    Snapshot,
    UnsafeFileError,
    cores_text,
    read_request,
    read_snapshot,
    read_status,
    read_threads,
    write_request,
)

STALE_AFTER_AUDITS: Final = 3  # status older than this many audits means the daemon is not running
MODE_WAIT_S: Final = 10.0
MODE_POLL_S: Final = 0.05

MIN_KERNEL: Final = "6.6"  # the README's Requirements; install.sh checks it too


class ExitCode(IntEnum):
    """Exit codes; stable across versions."""

    OK = 0
    INVALID = 1
    REFUSED = 2
    APPLY_FAILED = 3
    ERROR = 4
    MISMATCH = 5


class _Parser(argparse.ArgumentParser):
    """An argument parser that exits with ERROR, since argparse's own 2 means REFUSED here."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(ExitCode.ERROR, f"{self.prog}: error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    """Return the parser for every command."""
    common = _Parser(add_help=False)
    common.add_argument("--json", action="store_true", help="print one JSON document")
    common.add_argument(
        "--config", type=Path, default=DEFAULT_CONFIG, help=f"default {DEFAULT_CONFIG}"
    )
    # Tests point this at a fake /proc, /sys and /run tree
    common.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    parser = _Parser(prog="coreward", description=__doc__)
    parser.add_argument("--version", action="version", version=f"coreward {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", parents=[common], help="validate the config offline")
    check.set_defaults(handler=run_check)
    status = commands.add_parser(
        "status", parents=[common], help="show the active mode and what is in place"
    )
    status.set_defaults(handler=run_status)
    verify = commands.add_parser(
        "verify", parents=[common], help="exit 5 unless the host matches the active mode"
    )
    verify.add_argument("--strict", action="store_true", help="also fail on warnings")
    verify.set_defaults(handler=run_verify)
    mode = commands.add_parser(
        "mode", parents=[common], help="switch mode, or print the active one without a name"
    )
    mode.add_argument("name", nargs="?", help="mode to switch to")
    mode.add_argument("--force", action="store_true", help="switch even if protected threads run")
    mode.set_defaults(handler=run_mode)
    run = commands.add_parser("run", parents=[common], help="run the daemon (systemd does this)")
    run.add_argument(
        "--debug", action="store_true", help="also log threads that exit before they are placed"
    )
    run.set_defaults(handler=run_daemon)
    return parser


def run_check(args: argparse.Namespace) -> ExitCode:
    """Validate the host and every mode, without root."""
    try:
        config = load(args.config)
    except ConfigError as error:
        return _unusable(args, [str(error)])
    problems = validate(config)
    report = {
        "file": str(args.config),
        "ok": not problems,
        "problems": problems,
        "modes": [_mode_report(config, name) for name in config.modes],
    }
    _print(report, args.json, _check_text)
    return ExitCode.OK if report["ok"] else ExitCode.INVALID


def _mode_report(config: Config, name: str) -> Report:
    mode = config.modes[name]
    ways = config.host.cache_ways
    valid = not mode_problems(mode, config.host)
    report: Report = {"mode": name, "description": mode.description, "ok": valid, "cache": None}
    if valid and ways and mode.cache_ways:
        report["cache"] = _layout_report(cache_layout(mode, ways), ways)
    return report


def _layout_report(layout: CacheLayout, ways: int) -> Report:
    digits = (ways + 3) // 4
    return {
        "others": f"0x{layout.others:0{digits}x}",
        "cores": {str(core.core): f"0x{core.mask:0{digits}x}" for core in layout.cores},
    }


def _layout_text(cache: Report) -> str:
    cores = "".join(f", core {core} {mask}" for core, mask in cache["cores"].items())
    return f"others {cache['others']}{cores}"


def _check_text(report: Report) -> str:
    lines = [f"{_verdict(report['ok'])}  {report['file']}"]
    lines += [f"      {problem}" for problem in report["problems"]]
    for mode in report.get("modes", []):
        about = f": {mode['description']}" if mode["description"] else ""
        lines.append(f"{_verdict(mode['ok'])}  mode {mode['mode']}{about}")
        if cache := mode["cache"]:
            lines.append(f"      cache: {_layout_text(cache)}")
    return "\n".join(lines)


def _unusable(args: argparse.Namespace, problems: list[str]) -> ExitCode:
    _print({"file": str(args.config), "ok": False, "problems": problems}, args.json, _check_text)
    return ExitCode.INVALID


# Status and verify


class _Unusable(Exception):
    """The config or the requested mode cannot be used, so there is nothing to compare with."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def run_status(args: argparse.Namespace) -> ExitCode:
    """Show the active mode and, for everything it covers, what is in place."""
    try:
        report = _host_report(args)
    except _Unusable as error:
        return _unusable(args, error.problems)
    _print(report, args.json, _status_text)
    return ExitCode.OK


def run_verify(args: argparse.Namespace) -> ExitCode:
    """Exit MISMATCH if anything differs from the active mode or has an error."""
    try:
        report = _host_report(args)
    except _Unusable as error:
        return _unusable(args, error.problems)
    failing = {Level.ERROR.name.lower()} | ({Level.WARNING.name.lower()} if args.strict else set())
    report["items"] = [item for item in report["items"] if not item["ok"]]
    report["ok"] = not report["items"] and not any(
        problem["level"] in failing for problem in report["problems"]
    )
    _print(report, args.json, _verify_text)
    return ExitCode.OK if report["ok"] else ExitCode.MISMATCH


def _host_report(args: argparse.Namespace) -> Report:
    config = _valid_config(args.config)
    active = _active(config, args.root)
    if active.name != RELEASED and active.name not in config.modes:
        raise _Unusable([f"active mode {active.name!r} is not in the config"])
    mode = config.mode(active.name)
    snapshot = read_snapshot(config.host, args.root)
    result = plan(mode, config.host, snapshot, Held())
    return {
        "host": config.host.name,
        "mode": active.name,
        "origin": active.origin,
        "items": _items(result, snapshot, _cache_text(config, mode)),
        "problems": _merged_problems(result.problems, active.daemon),
    }


@dataclass(frozen=True)
class _Active:
    """The mode in force as the command line sees it, and where that came from."""

    name: str
    origin: str
    daemon: Report | None  # the daemon's status, if it is running


def _active(config: Config, root: Path) -> _Active:
    if (status := _running_daemon(root)) is not None:
        return _Active(status["mode"], f"daemon pid {status['pid']}", status)
    try:
        request = read_request(root)
    except UnsafeFileError:
        request = None
    if request is not None:
        return _Active(request.name, "requested; daemon not running", None)
    return _Active(config.host.default_mode, "default; daemon not running", None)


def _running_daemon(root: Path) -> Report | None:
    try:
        status = read_status(root)
        if status is None:
            return None
        recent = time.time() - status["updated"] <= STALE_AFTER_AUDITS * status["audit_interval_s"]
        pid = int(status["pid"])
    except (KeyError, TypeError, ValueError):
        return None
    return status if recent and _alive(pid) else None


def _alive(pid: int) -> bool:
    # Signal 0 only checks that the process exists; a root daemon refuses other users, but exists
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _merged_problems(found: Sequence[Problem], daemon: Report | None) -> list[Report]:
    # The daemon also knows what this check cannot see, such as writes that failed
    problems: list[Report] = [problem.report() for problem in found]
    if daemon is None:
        message = "coreward is not running, so nothing is kept in place"
        stopped = Problem(Level.WARNING, Code.DAEMON_STOPPED, "daemon", message)
        return [*problems, stopped.report()]
    seen = {(problem["code"], problem["item"]) for problem in problems}
    return problems + [
        problem for problem in daemon["problems"] if (problem["code"], problem["item"]) not in seen
    ]


def _valid_config(path: Path) -> Config:
    try:
        config = load(path)
    except ConfigError as error:
        raise _Unusable([str(error)]) from None
    if problems := validate(config):
        raise _Unusable(problems)
    return config


def _items(result: Plan, snapshot: Snapshot, cache: str) -> list[Report]:
    # With nothing held, every item the mode covers is in result.held, and every one that
    # differs has a change
    threads = {thread.tid: thread for thread in snapshot.threads}
    irqs = {irq.number: irq for irq in snapshot.irqs}
    held = result.held
    expected = {str(threads[tid]): str(held.threads[tid].placement) for tid in sorted(held.threads)}
    expected |= {
        str(irqs[number]): cores_text(held.irqs[number].cpus) for number in sorted(held.irqs)
    }
    if held.cache is not None:
        expected[CACHE_ITEM] = cache
    changes = {change.item: change for change in result.changes}
    items = [_item(item, wanted, changes.get(item)) for item, wanted in expected.items()]
    # Where each interrupt fires now: a rule allows several cores, the kernel picks one
    fires_on = {
        str(irq): cores_text(irq.effective)
        for irq in (irqs[number] for number in held.irqs)
        if irq.effective
    }
    return [
        item | {"fires_on": fires_on[item["item"]]} if item["item"] in fires_on else item
        for item in items
    ]


def _item(item: str, expected: str, change: Change | None) -> Report:
    if change is None:
        return {"item": item, "ok": True, "found": expected, "expected": expected}
    return {"item": item, "ok": False, "found": change.found, "expected": change.expected}


def _cache_text(config: Config, mode: Mode) -> str:
    ways = config.host.cache_ways
    return "" if ways is None else _layout_text(_layout_report(cache_layout(mode, ways), ways))


def _status_text(report: Report) -> str:
    lines = [f"host {report['host']}, mode {report['mode']} ({report['origin']})"]
    return "\n".join(lines + _item_lines(report) + _problem_lines(report))


def _verify_text(report: Report) -> str:
    lines = [f"{_verdict(report['ok'])}  host {report['host']}, mode {report['mode']}"]
    return "\n".join(lines + _item_lines(report) + _problem_lines(report))


def _item_lines(report: Report) -> list[str]:
    width = max((len(item["item"]) for item in report["items"]), default=0)
    lines = []
    for item in report["items"]:
        found = item["found"] + (f", fires on {item['fires_on']}" if "fires_on" in item else "")
        detail = found if item["ok"] else f"{found}; expected {item['expected']}"
        lines.append(f"{_verdict(item['ok'])}  {item['item']:{width}}  {detail}")
    return lines


def _problem_lines(report: Report) -> list[str]:
    return [
        f"{problem['level']} [{problem['code']}] {problem['item']}: {problem['message']}"
        for problem in report["problems"]
    ]


# Mode


def run_mode(args: argparse.Namespace) -> ExitCode:
    """Switch to a mode and wait for the daemon to apply it, or print the active mode."""
    try:
        config = _valid_config(args.config)
    except _Unusable as error:
        return _unusable(args, error.problems)
    active = _active(config, args.root)
    if args.name is None:
        _print({"mode": active.name, "origin": active.origin}, args.json, _mode_name_text)
        return ExitCode.OK
    if args.name != RELEASED and args.name not in config.modes:
        return _unusable(args, [f"no mode named {args.name!r}"])
    if (refused := _refusal(config, active.name, args)) is not None:
        return refused
    return _request_mode(args)


def _request_mode(args: argparse.Namespace) -> ExitCode:
    try:
        request = write_request(args.name, args.root)
    except OSError as error:
        hint = "is coreward installed, and are you in its operator group?"
        print(f"cannot write {args.root / ACTIVE_FILE}: {error.strerror}; {hint}", file=sys.stderr)
        return ExitCode.ERROR
    if (status := _wait_for(request, args.root)) is None:
        print(f"coreward did not apply {args.name} within {MODE_WAIT_S:g} s; is it running?")
        return ExitCode.ERROR
    report = _mode_report_after(args.name, status)
    _print(report, args.json, _switch_text)
    return ExitCode.OK if report["ok"] else ExitCode.APPLY_FAILED


def _refusal(config: Config, current: str, args: argparse.Namespace) -> ExitCode | None:
    # Protect rules belong to the mode being left
    if current != RELEASED and current not in config.modes:
        return None
    alive = protected(config.mode(current), read_threads(args.root))
    if not alive:
        return None
    names = ", ".join(str(thread) for thread in alive)
    if args.force:
        print(f"warning: switching while protected threads run: {names}", file=sys.stderr)
        return None
    print(f"refused: protected threads of mode {current} are running: {names} (--force overrides)")
    return ExitCode.REFUSED


def _wait_for(request: Request, root: Path) -> Report | None:
    deadline = time.monotonic() + MODE_WAIT_S
    while time.monotonic() < deadline:
        try:
            status = read_status(root)
        except ValueError:
            status = None
        if status is not None and status.get("request") == list(request.stamp):
            return status
        time.sleep(MODE_POLL_S)
    return None


def _mode_report_after(name: str, status: Report) -> Report:
    problems = status["problems"]
    applied = status["mode"] == name
    errors = any(problem["level"] == Level.ERROR.name.lower() for problem in problems)
    return {"mode": name, "applied": applied, "ok": applied and not errors, "problems": problems}


def _mode_name_text(report: Report) -> str:
    return f"{report['mode']} ({report['origin']})"


def _switch_text(report: Report) -> str:
    outcome = (
        "applied" if report["ok"] else "applied with errors" if report["applied"] else "not applied"
    )
    return "\n".join(
        [f"{_verdict(report['ok'])}  mode {report['mode']} {outcome}", *_problem_lines(report)]
    )


# Daemon


def run_daemon(args: argparse.Namespace) -> ExitCode:
    """Run the daemon until stopped."""
    configure_logging(debug=args.debug)
    try:
        daemon = Daemon(args.config, LiveSystem(args.root))
    except ConfigError as error:
        LOG.critical("[%s] %s: %s", Code.CONFIG_INVALID, args.config, error)
        return ExitCode.INVALID
    try:
        events = ProcessEvents()
    except OSError as error:
        LOG.critical(
            "[%s] events: cannot subscribe to process events (%s); needs Linux %s or newer, "
            "where the kernel's process connector reports thread renames without privilege",
            Code.EVENTS_LOST,
            error,
            MIN_KERNEL,
        )
        return ExitCode.ERROR
    LOG.info(
        "[%s] events: the kernel's process connector reports each thread rename and new "
        "program, so a thread is placed as it is named",
        Code.CAPABILITY,
    )
    with events:
        try:
            daemon.run(events)
        except KeyboardInterrupt:
            return ExitCode.OK


# Output


def _verdict(ok: bool) -> str:
    return "ok  " if ok else "FAIL"


def _print(report: Report, as_json: bool, text: Callable[[Report], str]) -> None:
    print(json.dumps(report, indent=2) if as_json else text(report))


def main(argv: Sequence[str] | None = None) -> int:
    """Run one command and return its exit code."""
    args = build_parser().parse_args(argv)
    return int(args.handler(args))
