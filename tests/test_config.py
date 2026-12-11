"""Config: CPU lists, loading, validation rules and cache masks."""

import re
from dataclasses import replace

import pytest

from conftest import BASE, EXAMPLE, HOUSEKEEPING, ConfigWriter
from coreward.config import (
    RELEASED,
    ConfigError,
    CoreClass,
    Mode,
    Policy,
    cache_layout,
    format_cpus,
    load,
    parse_cpus,
    validate,
)


def thread(name: str = "a", **fields: object) -> str:
    """Return one thread rule for the test mode, fifo priority 10 unless overridden."""
    values = {"name": name, "policy": "fifo", "priority": 10} | fields
    lines = [f"{key} = {_toml(value)}" for key, value in values.items()]
    return "[[modes.test.thread]]\n" + "\n".join(lines) + "\n"


def _toml(value: object) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    return f'"{value}"' if isinstance(value, str) else str(value)


# CPU lists


@pytest.mark.parametrize(
    ("text", "cores"),
    [("3", {3}), ("1-5", {1, 2, 3, 4, 5}), ("0,6-8, 13", {0, 6, 7, 8, 13})],
)
def test_parse_cpus(text: str, cores: set[int]) -> None:
    assert parse_cpus(text) == cores


@pytest.mark.parametrize("text", ["", "a", "1-", "-3", "5-2", "1,,2"])
def test_parse_cpus_rejects_malformed(text: str) -> None:
    with pytest.raises(ValueError):
        parse_cpus(text)


def test_format_cpus() -> None:
    assert format_cpus({0, 6, 7, 8, 13, 5}) == "0,5-8,13"


# Loading


def test_example_loads_and_is_valid() -> None:
    config = load(EXAMPLE)
    assert not validate(config)
    assert config.host.shielded == {1, 2, 3, 4, 5}
    assert config.host.interrupts == {"camera_nic": "mlx5_comp*@pci:0000:02:00.1"}
    tracking = config.mode("tracking")
    acquisition = tracking.threads[0]
    assert (acquisition.name, acquisition.cpu, acquisition.policy) == ("cam:acq", 2, Policy.FIFO)
    assert acquisition.required and not acquisition.protect
    assert tracking.threads[1].required
    assert tracking.cache_ways == {2: 3, 3: 2, 4: 1}
    assert tracking.irqs[0].cpus == set(range(6, 14))
    assert list(config.modes) == ["tracking", "engineering"]


def test_released_is_built_in() -> None:
    released = load(EXAMPLE).mode(RELEASED)
    assert (released.threads, released.irqs, dict(released.cache_ways)) == ((), (), {})


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (thread(colour=1), "modes.test.thread[1]: unknown key(s): colour"),
        ("extra = true\n", "modes.test: unknown key(s): extra"),
        ('[[modes.test.thread]]\nname = "a"\npolicy = "fifo"\n', "missing 'priority'"),
        (thread(priority="10"), "'priority' must be int, not str"),
        (thread(cpu=True), "'cpu' must be int, not bool"),
        (thread() + "cpu = [2, 3]\n", "'cpu' must be int, not list"),
        (thread(policy="deadline"), "'policy' must be one of fifo, rr, other"),
        ('[[modes.test.irq]]\nname = "x"\ncpus = "6-"\n', "bad CPU list"),
        ("cache_ways = { two = 3 }\n", "cache_ways keys must be core numbers, not two"),
        ('thread = ["a"]\n', "must be written as [[...thread]] tables"),
    ],
)
def test_schema_errors(write_config: ConfigWriter, body: str, message: str) -> None:
    with pytest.raises(ConfigError, match=re.escape(message)):
        load(write_config(body))


def test_a_mode_needs_no_description(write_config: ConfigWriter) -> None:
    base = BASE.replace('description = "test mode"\n', "")
    assert load(write_config("", base=base)).modes["test"].description == ""


def test_whole_seconds_are_accepted(write_config: ConfigWriter) -> None:
    base = BASE.replace("cache_ways = 12\n", "cache_ways = 12\naudit_interval_s = 3\n")
    assert load(write_config("", base=base)).host.audit_interval_s == 3.0


def test_schema_version_and_bad_files(write_config: ConfigWriter) -> None:
    with pytest.raises(ConfigError, match="schema_version must be 1"):
        load(write_config("", base=BASE.replace("schema_version = 1", "schema_version = 2")))
    with pytest.raises(ConfigError, match="Expected"):
        load(write_config("[[modes.test.thread]\n"))
    with pytest.raises(ConfigError, match="cannot read"):
        load(EXAMPLE.with_name("missing.toml"))


# Validation: one case per rule


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (thread(cpu=7), "cpu 7 is not shielded (1-5)"),
        (thread(cpu=0), "cpu 0 is not shielded"),
        (thread(priority=0), "priority must be 1-99 for policy fifo"),
        (thread(policy="rr", priority=100), "priority must be 1-99 for policy rr"),
        (thread(policy="other", priority=5), "priority must be 0 for policy other"),
        (thread("sixteen_bytes_ab", unit="a.service"), "longer than 15 bytes"),
        (thread("irq/" + "x" * 60), "longer than 63 bytes"),
        ('[[modes.test.irq]]\nname = "camera"\ncpus = "6"\n', "not an interrupt alias"),
        ('[[modes.test.irq]]\nname = "nic"\ncpus = "14-15"\n', "cpus 14-15 are neither"),
        ("cache_ways = { 7 = 2 }\n", "cache_ways core 7 is not shielded"),
        ("cache_ways = { 2 = 0 }\n", "cache_ways core 2 must have at least 1 way"),
        ("cache_ways = { 2 = 6, 3 = 6 }\n", "cache_ways use 12 of 12 ways; class 0 needs one"),
    ],
)
def test_mode_rules(write_config: ConfigWriter, body: str, message: str) -> None:
    problems = validate(load(write_config(body)))
    assert len(problems) == 1, problems
    assert problems[0].startswith("mode test: ") and message in problems[0]


def test_accepted_edge_cases(write_config: ConfigWriter) -> None:
    body = (
        "cache_ways = { 2 = 4, 3 = 7 }\n"
        + thread("a", cpu=2)
        + thread("b", cpu=2)
        + thread("irq/*-mlx5_comp*@pci:0000:02:00.1")
        + thread("idle", policy="other", priority=0)
        + '[[modes.test.irq]]\nname = "*ahci*"\ncpus = "1"\n'
    )
    assert not validate(load(write_config(body)))


def test_cache_ways_need_host_cache(write_config: ConfigWriter) -> None:
    base = BASE.replace("cache_ways = 12\n", "")
    problems = validate(load(write_config("cache_ways = { 2 = 3 }\n", base=base)))
    assert problems == ["mode test: cache_ways is used but [host] has no cache_ways"]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"shielded": frozenset({0, 1})}, "core 0 cannot be shielded"),
        ({"shielded": frozenset()}, "no shielded cores"),
        ({"housekeeping": frozenset()}, "no housekeeping cores"),
        ({"housekeeping": frozenset({5, 6})}, "cores 5 are both shielded and housekeeping"),
        ({"cache_ways": 1}, "cache_ways must be at least 2"),
        ({"audit_interval_s": 0.0}, "audit_interval_s must be positive"),
        ({"default_mode": "missing"}, "default_mode 'missing' is not defined"),
    ],
)
def test_host_rules(write_config: ConfigWriter, change: dict[str, object], message: str) -> None:
    config = load(write_config(""))
    problems = validate(replace(config, host=replace(config.host, **change)))  # type: ignore[arg-type]
    assert len(problems) == 1, problems
    assert message in problems[0]


def test_released_can_be_the_default_mode(write_config: ConfigWriter) -> None:
    config = load(write_config(""))
    assert not validate(replace(config, host=replace(config.host, default_mode=RELEASED)))


def test_released_cannot_be_redefined(write_config: ConfigWriter) -> None:
    config = load(write_config(""))
    modes = dict(config.modes) | {RELEASED: Mode(RELEASED, "mine")}
    assert validate(replace(config, modes=modes)) == [
        "mode released: 'released' is built in and cannot be redefined"
    ]


# Cache layout


def test_cores_take_runs_from_the_top() -> None:
    layout = cache_layout(load(EXAMPLE).mode("tracking"), total_ways=12)
    assert layout.cores == (
        CoreClass(clos=1, core=2, mask=0b1110_0000_0000),
        CoreClass(clos=2, core=3, mask=0b0001_1000_0000),
        CoreClass(clos=3, core=4, mask=0b0000_0100_0000),
    )
    assert layout.others == 0b0000_0011_1111


def test_no_cache_ways_leaves_everything_to_class_0() -> None:
    layout = cache_layout(Mode("plain", "x"), total_ways=12)
    assert (layout.cores, layout.others) == ((), 0xFFF)


def test_class_0_always_keeps_a_way() -> None:
    with pytest.raises(ValueError, match="no cache way for class 0"):
        cache_layout(Mode("full", "x", cache_ways={2: 6, 3: 6}), total_ways=12)


def test_package_registers_go_through_the_lowest_housekeeping_core() -> None:
    assert load(EXAMPLE).host.package_core == min(HOUSEKEEPING)
