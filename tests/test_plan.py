"""Placement logic: what plan() changes, holds and reports for synthetic snapshots."""

from dataclasses import replace
from types import MappingProxyType

import pytest

from conftest import ALL_WAYS, EXAMPLE, HOUSEKEEPING, NIC, make_thread
from coreward.config import RELEASED, Mode, Policy, ThreadRule, load
from coreward.plan import (
    CACHE_ITEM,
    CONFLICTING,
    DRIFT_LIMIT,
    DRIFT_WINDOW_S,
    CacheChange,
    Code,
    DriftCounter,
    Held,
    HeldIrq,
    HeldThread,
    IrqChange,
    Level,
    Plan,
    Problem,
    ThreadChange,
    drift_problem,
    plan,
    protected,
)
from coreward.system import (
    Irq,
    Placement,
    Register,
    RegisterKind,
    Registers,
    Snapshot,
    Unavailable,
)

CONFIG = load(EXAMPLE)
HOST = CONFIG.host
TRACKING = CONFIG.mode("tracking")
ENGINEERING = CONFIG.mode("engineering")
NORMAL = Placement(HOUSEKEEPING, Policy.OTHER, 0)
EVERY_CORE = frozenset(range(14))
ACQUISITION = Placement(frozenset({2}), Policy.FIFO, 70)


def reset_cache() -> Registers:
    """Return the registers after a reboot: every way for everyone, every core in class 0."""
    values = {Register(RegisterKind.WAY_MASK, clos): ALL_WAYS for clos in range(16)}
    values |= {Register(RegisterKind.CORE_CLASS, core): 0 for core in range(14)}
    values[Register(RegisterKind.IGPU_MASK)] = ALL_WAYS
    return MappingProxyType(values)


def run(
    mode: Mode = TRACKING, held: Held | None = None, cache: Registers | None = None, **parts: object
) -> Plan:
    """Plan one snapshot; cache defaults to what the mode wants, so it adds no changes."""
    if cache is None:
        held_cache = run(mode, held, cache=reset_cache()).held.cache
        cache = None if held_cache is None else held_cache.registers
    snapshot = Snapshot(cache=cache, **parts)  # type: ignore[arg-type]
    return plan(mode, HOST, snapshot, held or Held())


def codes(result: Plan) -> list[Code]:
    """Return the codes of a plan's problems."""
    return [problem.code for problem in result.problems]


# Threads


def test_new_thread_is_placed_and_held() -> None:
    acquisition = make_thread("cam:acq")
    result = run(threads=(acquisition,))
    assert result.changes == (ThreadChange(acquisition, ACQUISITION, Code.PLACED),)
    assert result.held.threads == {100: HeldThread(ACQUISITION, original=NORMAL)}


def test_unit_narrows_the_match() -> None:
    assert not run(threads=(make_thread("cam:acq", unit="other.service"),)).changes


def test_thread_in_place_needs_no_change() -> None:
    result = run(
        threads=(make_thread("cam:acq", cpus=frozenset({2}), policy=Policy.FIFO, priority=70),)
    )
    assert not result.changes
    assert result.held.threads[100].placement == ACQUISITION


def test_held_thread_that_changed_is_drift() -> None:
    held = Held(threads={100: HeldThread(ACQUISITION, NORMAL)})
    moved = make_thread("cam:acq", cpus=frozenset({9}), policy=Policy.FIFO, priority=70)
    (change,) = run(held=held, threads=(moved,)).changes
    assert change == ThreadChange(moved, ACQUISITION, Code.DRIFT)
    assert (change.found, change.expected) == ("core 9, fifo 70", "core 2, fifo 70")


def test_new_target_after_a_mode_switch_is_placement_not_drift() -> None:
    elsewhere = Placement(frozenset({4}), Policy.FIFO, 10)
    held = Held(threads={100: HeldThread(elsewhere, NORMAL)})
    loop = make_thread("track:loop", cpus=frozenset({4}), policy=Policy.FIFO, priority=10)
    result = run(held=held, threads=(loop,))
    (change,) = result.changes
    assert change.code is Code.PLACED
    assert result.held.threads[100].original == NORMAL


def test_thread_the_mode_no_longer_covers_gets_its_original_back() -> None:
    held = Held(threads={100: HeldThread(ACQUISITION, NORMAL)})
    acquisition = make_thread("cam:acq", cpus=frozenset({2}), policy=Policy.FIFO, priority=70)
    result = run(ENGINEERING, held=held, threads=(acquisition,))
    assert result.changes == (ThreadChange(acquisition, NORMAL, Code.RELEASED),)
    assert not result.held.threads


def test_released_thread_already_back_needs_no_change() -> None:
    held = Held(threads={100: HeldThread(ACQUISITION, NORMAL)})
    result = run(ENGINEERING, held=held, threads=(make_thread("cam:acq"),))
    assert (result.changes, dict(result.held.threads)) == ((), {})


def test_rule_without_cpu_sets_priority_only() -> None:
    interrupt = make_thread(
        "irq/205-mlx5_comp2@pci:0000:02:00.1",
        unit=None,
        kernel=True,
        cpus=frozenset({6}),
        policy=Policy.FIFO,
        priority=50,
    )
    (change,) = run(threads=(interrupt,)).changes
    assert change == ThreadChange(interrupt, Placement(None, Policy.FIFO, 40), Code.PLACED)
    assert (change.found, change.expected) == ("fifo 50", "fifo 40")


def test_threads_that_exit_are_no_longer_held() -> None:
    held = Held(threads={999: HeldThread(ACQUISITION, NORMAL)})
    assert not run(held=held).held.threads


def test_first_rule_wins_and_the_overlap_is_a_warning() -> None:
    rules = (ThreadRule("cam:*", Policy.FIFO, 20, cpu=1), ThreadRule("cam:acq", Policy.FIFO, 70))
    acquisition = make_thread("cam:acq")
    result = run(Mode("overlap", "x", threads=rules), threads=(acquisition,))
    (change,) = result.changes
    assert change.placement == Placement(frozenset({1}), Policy.FIFO, 20)
    assert result.problems == (
        Problem(
            Level.WARNING,
            Code.RULE_OVERLAP,
            "cam:acq tid 100",
            "matches overlap thread[1], overlap thread[2]; the first wins",
        ),
    )


def test_missing_required_threads_are_warnings() -> None:
    missing = [problem for problem in run().problems if problem.code is Code.THREAD_MISSING]
    assert missing == [
        Problem(Level.WARNING, Code.THREAD_MISSING, item, "no matching thread")
        for item in ("cam:acq (tracking thread[1])", "track:loop (tracking thread[2])")
    ]
    present = (make_thread("cam:acq", tid=1), make_thread("track:loop", tid=2))
    assert Code.THREAD_MISSING not in codes(run(threads=present))


def test_user_thread_pinned_to_a_shielded_core_without_a_rule_is_a_warning() -> None:
    stray = make_thread("stress", cpus=frozenset({3}))
    kernel = make_thread("ktimers/3", tid=101, unit=None, kernel=True, cpus=frozenset({3}))
    roaming = make_thread("bash", tid=102, cpus=frozenset(range(14)))
    result = run(ENGINEERING, threads=(stray, kernel, roaming, make_thread("track:loop", tid=7)))
    assert result.problems == (
        Problem(
            Level.WARNING,
            Code.UNMANAGED_THREAD,
            "stress tid 100",
            "runs only on shielded core 3 but no rule covers it",
        ),
    )


def test_protect_rules_name_the_threads_that_refuse_a_switch() -> None:
    acquisition, loop = make_thread("cam:acq", tid=1), make_thread("track:loop", tid=2)
    guarded = replace(TRACKING, threads=(replace(TRACKING.threads[0], protect=True),))
    assert protected(guarded, [acquisition, loop]) == [acquisition]
    assert not protected(TRACKING, [acquisition, loop])


def test_conflicting_services_and_unisolated_cores_are_warnings() -> None:
    others = (
        make_thread("irqbalance", tid=5),
        make_thread("tuned", tid=6),
        make_thread("irqbalance", tid=7),
    )
    result = run(ENGINEERING, threads=others, isolated=frozenset({1, 2, 3}))
    assert result.problems == (
        Problem(Level.WARNING, Code.CONFLICTING_SERVICE, "irqbalance", CONFLICTING["irqbalance"]),
        Problem(Level.WARNING, Code.CONFLICTING_SERVICE, "tuned", CONFLICTING["tuned"]),
        Problem(
            Level.WARNING,
            Code.NOT_ISOLATED,
            "host",
            "shielded cores 4-5 not isolated by the kernel (boot parameters)",
        ),
    )
    assert not run(ENGINEERING, isolated=HOST.shielded).problems


# Interrupts


def test_interrupt_alias_routes_to_its_cores() -> None:
    vector = Irq(205, NIC, frozenset({1, 3}))
    result = run(irqs=(vector,))
    assert result.changes == (IrqChange(vector, HOUSEKEEPING, Code.PLACED),)
    assert result.held.irqs == {205: HeldIrq(HOUSEKEEPING, frozenset({1, 3}))}
    assert (result.changes[0].found, result.changes[0].expected) == ("cores 1,3", "cores 6-13")


def test_held_interrupt_that_moved_is_drift() -> None:
    vector = Irq(205, NIC, frozenset({1, 3}))
    held = Held(irqs={205: HeldIrq(HOUSEKEEPING, HOUSEKEEPING)})
    (change,) = run(held=held, irqs=(vector,)).changes
    assert (change.code, change.item) == (Code.DRIFT, f"irq 205 {NIC}")


def test_interrupt_the_mode_no_longer_covers_gets_its_original_cores_back() -> None:
    vector = Irq(205, NIC, frozenset({2}))
    held = Held(irqs={205: HeldIrq(frozenset({2}), EVERY_CORE)})
    result = run(ENGINEERING, held=held, irqs=(vector,))
    assert result.changes == (IrqChange(vector, EVERY_CORE, Code.RELEASED),)
    assert not result.held.irqs
    back = Irq(205, NIC, EVERY_CORE)
    assert not run(ENGINEERING, held=held, irqs=(back,)).changes


def test_interrupt_keeps_its_original_cores_across_modes() -> None:
    vector = Irq(205, NIC, HOUSEKEEPING)
    held = Held(irqs={205: HeldIrq(HOUSEKEEPING, EVERY_CORE)})
    assert run(held=held, irqs=(vector,)).held.irqs[205].original == EVERY_CORE


def test_interrupt_rule_that_matches_nothing_is_a_warning() -> None:
    other = Irq(30, "ahci[0000:00:17.0]", frozenset({6}))
    assert Code.IRQ_UNMATCHED in codes(run(irqs=(other,)))
    assert Code.IRQ_UNMATCHED not in codes(run(irqs=(other, Irq(205, NIC, HOUSEKEEPING))))


# Cache


def test_cache_writes_only_the_registers_that_differ() -> None:
    result = run(cache=reset_cache())
    (change,) = result.changes
    assert isinstance(change, CacheChange) and change.code is Code.PLACED
    assert dict(change.writes) == {
        Register(RegisterKind.IGPU_MASK): 0x03F,
        Register(RegisterKind.WAY_MASK, 0): 0x03F,
        Register(RegisterKind.WAY_MASK, 1): 0xE00,
        Register(RegisterKind.WAY_MASK, 2): 0x180,
        Register(RegisterKind.WAY_MASK, 3): 0x040,
        Register(RegisterKind.CORE_CLASS, 2): 1,
        Register(RegisterKind.CORE_CLASS, 3): 2,
        Register(RegisterKind.CORE_CLASS, 4): 3,
    }
    assert change.found.startswith("core 2 class 0, core 3 class 0")


def test_cpu_without_an_igpu_gets_no_igpu_write() -> None:
    found = MappingProxyType(
        {
            key: value
            for key, value in reset_cache().items()
            if key.kind is not RegisterKind.IGPU_MASK
        }
    )
    (change,) = run(cache=found).changes
    assert isinstance(change, CacheChange)
    assert Register(RegisterKind.IGPU_MASK) not in change.writes


def test_held_cache_that_changed_is_drift() -> None:
    target = run(cache=reset_cache()).held.cache
    assert target is not None
    changed = MappingProxyType(dict(target.registers) | {Register(RegisterKind.CORE_CLASS, 3): 0})
    (change,) = run(held=Held(cache=target), cache=changed).changes
    assert (change.code, change.item) == (Code.DRIFT, "cache")
    assert (change.found, change.expected) == ("core 3 class 0", "core 3 class 2")


def test_released_resets_cache_and_gives_everything_back() -> None:
    tracked = run(cache=reset_cache()).held.cache
    assert tracked is not None
    acquisition = make_thread("cam:acq", cpus=frozenset({2}), policy=Policy.FIFO, priority=70)
    held = Held(
        threads={100: HeldThread(ACQUISITION, NORMAL)},
        irqs={205: HeldIrq(HOUSEKEEPING, HOUSEKEEPING)},
        cache=tracked,
    )
    result = run(
        CONFIG.mode(RELEASED),
        held=held,
        cache=tracked.registers,
        threads=(acquisition,),
        irqs=(Irq(205, NIC, frozenset({7})),),
    )
    thread_change, irq_change, cache_change = result.changes
    assert thread_change == ThreadChange(acquisition, NORMAL, Code.RELEASED)
    assert irq_change.code is Code.RELEASED
    assert isinstance(cache_change, CacheChange) and cache_change.code is Code.RELEASED
    assert set(cache_change.writes.values()) == {ALL_WAYS, 0}
    assert (result.held.threads, result.held.irqs, result.held.cache) == ({}, {}, None)


def test_released_cache_gets_its_values_from_before_coreward() -> None:
    firmware = MappingProxyType(dict(reset_cache()) | {Register(RegisterKind.IGPU_MASK): 0x3})
    tracked = run(cache=firmware).held.cache
    assert tracked is not None and tracked.original[Register(RegisterKind.IGPU_MASK)] == 0x3
    smaller = replace(TRACKING, cache_ways=MappingProxyType({2: 2}))
    switched = run(smaller, held=Held(cache=tracked), cache=tracked.registers).held.cache
    assert switched is not None and switched.original == tracked.original
    (change,) = run(
        CONFIG.mode(RELEASED), held=Held(cache=switched), cache=switched.registers
    ).changes
    assert isinstance(change, CacheChange)
    assert change.writes[Register(RegisterKind.IGPU_MASK)] == 0x3


def test_unreadable_cache_keeps_what_is_held() -> None:
    tracked = run(cache=reset_cache()).held.cache
    result = plan(TRACKING, HOST, Snapshot(), Held(cache=tracked))
    assert result.held.cache == tracked


def test_a_mode_without_cache_ways_leaves_a_cache_it_never_set_alone() -> None:
    untouched = MappingProxyType(dict(reset_cache()) | {Register(RegisterKind.IGPU_MASK): 0x1})
    result = run(CONFIG.mode(RELEASED), cache=untouched)
    assert (result.changes, result.held.cache) == ((), None)


def test_unreadable_cache_is_a_warning_when_a_mode_uses_it() -> None:
    result = plan(TRACKING, HOST, Snapshot(threads=(make_thread("track:loop"),)), Held())
    assert Code.CACHE_UNAVAILABLE in codes(result)
    assert Code.CACHE_UNAVAILABLE not in codes(plan(ENGINEERING, HOST, Snapshot(), Held()))


def test_unavailable_cache_is_a_warning_that_says_why_and_changes_nothing() -> None:
    missing = Unavailable("resctrl is mounted at /sys/fs/resctrl", "the kernel sets the classes")
    result = plan(TRACKING, HOST, Snapshot(cache_unavailable=missing), Held())
    [problem] = [problem for problem in result.problems if problem.item == CACHE_ITEM]
    assert problem == Problem(Level.WARNING, Code.CACHE_UNAVAILABLE, CACHE_ITEM, missing.reason)
    assert problem.detail == missing.detail
    assert (result.changes, result.held.cache) == ((), None)


def test_host_without_cache_leaves_it_alone() -> None:
    host = replace(HOST, cache_ways=None)
    result = plan(ENGINEERING, host, Snapshot(), Held())
    assert (result.changes, result.problems, result.held.cache) == ((), (), None)


# Drift


def test_drift_becomes_an_error_at_the_limit() -> None:
    counter = DriftCounter()
    change = ThreadChange(make_thread("cam:acq"), ACQUISITION, Code.DRIFT)
    counts = [counter.record(change.item, now=float(second)) for second in range(DRIFT_LIMIT)]
    assert counts == list(range(1, DRIFT_LIMIT + 1))
    assert drift_problem(change, DRIFT_LIMIT - 1).level is Level.WARNING
    error = drift_problem(change, DRIFT_LIMIT)
    assert error.level is Level.ERROR
    assert str(error) == (
        "error [drift] cam:acq tid 100: cores 6-13, other 0, expected core 2, fifo 70; "
        "reapplied (5 in 60 s); something keeps changing it"
    )


def test_drift_counts_only_the_window_and_each_item_alone() -> None:
    counter = DriftCounter()
    assert counter.record("a", now=0.0) == 1
    assert counter.record("b", now=1.0) == 1
    assert counter.record("a", now=DRIFT_WINDOW_S - 1) == 2
    assert counter.record("a", now=DRIFT_WINDOW_S + 0.5) == 2


def test_guide_lists_every_code() -> None:
    guide = (EXAMPLE.parent / "docs/guide.md").read_text(encoding="utf-8")
    assert [code for code in Code if f"| `{code}` |" not in guide] == []


@pytest.mark.parametrize("level", list(Level))
def test_problem_line_format(level: Level) -> None:
    problem = Problem(level, Code.DRIFT, "x tid 1", "detail")
    assert str(problem) == f"{level.name.lower()} [drift] x tid 1: detail"
