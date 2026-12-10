# coreward

[![CI](https://github.com/COO-Utilities/coreward/actions/workflows/ci.yml/badge.svg)](https://github.com/COO-Utilities/coreward/actions/workflows/ci.yml)

coreward keeps timing-critical threads on time. It moves each named thread onto its own
isolated CPU core at a real-time priority, sends interrupts to other cores, and can reserve part
of the L3 cache for it. Applications only name their threads; one host config file,
`/etc/coreward/coreward.toml`, says where each name runs.

## What it does for a thread

![Worst wake-up delay of a 1 ms thread: Linux default, pinned with taskset, and coreward, on a quiet machine, a busy machine, and a busy machine with a stray process](docs/results/i5-13500e-2026-12-09/summary.svg)

**What was tested:** one thread that must wake every 1 ms, on a 14-core Intel i5-13500E with a
real-time Linux kernel. It was measured for 60 s in each of three situations and three
placements, and every test was run twice.

- **With coreward**, the thread was never more than 24 µs late, whatever the rest of the machine
  was doing.
- **Without it**, the same thread woke up to 19.8 ms late on a busy machine, missing up to 359
  cycles a minute. Pinning it with `taskset` fixes that until another process lands on its core:
  then it stalls for up to 0.84 ms.

## What coreward itself costs

**What was tested:** the same thread, placed by hand so nothing about it changes, measured for
60 s with the daemon stopped and then running. Another shielded core ran a busy loop, as a
spinning camera thread would.

| | Daemon stopped | Daemon running | Running, with cache ways reserved |
|---|---|---|---|
| Thread's delay, 1 wake in 1,000 is later | 12.4 µs | 12.4 µs | 12.3 µs |
| Thread's worst delay | 14.7 µs | 14.7 µs | 17.0 µs |
| Interrupts on the other shielded cores | 0 | 0 | 0 |
| CPU used by coreward | none | 1.0 % of one housekeeping core | 1.0 % of one housekeeping core |

coreward runs only on the housekeeping cores, at normal priority, and checks every placement
every 2 s. Checking ten times as often costs about 9 % of one core; the thread's worst delay stayed
within 2 µs of the stopped daemon's.

[Method, data and limits](docs/results.md).

Status: in use on a 14-core Intel host with a real-time kernel, where thread placement and
interrupt routing have been tested end to end. Cache partitioning has run on that host in the
cost measurements above; what it does for a thread has not been measured yet.

**Contents:** [Why](#why) · [Terms](#terms) · [Quickstart](#quickstart) ·
[Config](#config) · [Modes](#modes) · [Commands](#commands) ·
[Errors and warnings](#errors-and-warnings) · [Troubleshooting](#troubleshooting) ·
[Install](#install) · [Hardware notes](#hardware-notes) · [Development](#development)

## Why

A thread that must react within microseconds, such as a camera readout or a control loop,
misses its deadline when something else gets in its way. Three things usually do:

| Interference | What coreward does |
|---|---|
| Other threads scheduled on the same core | Pins each named thread to its own shielded core at a real-time priority |
| Interrupts, for example from a busy network card, handled on that core | Routes the interrupts to the housekeeping cores |
| Other cores evicting its data from the shared L3 cache | Reserves a share of the cache ways for each shielded core |

It keeps all of that in place: threads are placed the moment they are named, and anything that
changes afterwards (a script running `taskset`, a driver reload resetting interrupts) is put
back within seconds.

## Terms

| Term | Meaning |
|---|---|
| Shielded core | A core reserved for placed threads. The kernel must isolate it at boot (`isolcpus=`); coreward then decides what runs there |
| Housekeeping core | Every other core: the operating system, services, interrupts, and coreward itself |
| Host config | The one TOML file describing a machine and its modes, `/etc/coreward/coreward.toml` |
| Mode | A named set of placements: which threads go where, where interrupts go, how the cache is shared. Exactly one is active |
| `released` | A built-in mode that places nothing and gives back everything coreward placed |
| Rule | One entry of a mode: a thread rule matches threads by name, an interrupt rule matches interrupts |
| Drift | Something other than coreward changed a placement; coreward puts it back and warns |
| Operator group | The Unix group whose members may switch modes, chosen at install |

## Quickstart

You need Linux 6.6 or newer, Python 3.11 or newer, and root to install.

**1. Shield cores at boot.** coreward checks isolation but does not create it. Add the cores to
the kernel command line, for example `isolcpus=2-3`, and reboot.

**2. Name the threads to place.** Names are what coreward matches, at most 15 bytes:

- C or C++: `pthread_setname_np(pthread_self(), "cam:acq");`
- Python 3.14 and newer: `threading.Thread(target=..., name="cam:acq")`
- Older Python, from inside the thread: `ctypes.CDLL(None).prctl(15, b"cam:acq", 0, 0, 0)`
  (15 is `PR_SET_NAME`)

**3. Write the host config**, `coreward.toml`:

```toml
schema_version = 1

[host]
name = "myhost"
default_mode = "acquire"
shielded = "2-3"              # isolated at boot, for example isolcpus=2-3
housekeeping = "0-1,4-7"

[modes.acquire]
description = "Camera acquisition on its own core"

[[modes.acquire.thread]]
name = "cam:acq"              # the name the program gives its thread
cpu = 2
policy = "fifo"
priority = 70
```

**4. Install, check and start**, from a clone of this repository:

```
sudo ./install.sh <operator group>                # the group allowed to switch modes
sudo install -m 0644 coreward.toml /etc/coreward/coreward.toml
coreward check                                    # validate, no root needed
sudo systemctl enable --now coreward
```

**5. Use it.** Start your program; its `cam:acq` thread moves to core 2 at fifo 70,
typically within a millisecond of being named.

```
coreward status               # the active mode and everything it placed
coreward verify               # exit 0 if the host matches the mode
coreward mode released        # undo everything (members of the operator group)
coreward mode acquire         # and back
journalctl -u coreward -f     # placements, drift, warnings and errors
```

## Config

One file per host. [`example.toml`](example.toml) is a complete config with every key
explained; this section is the reference. The file belongs to the application that uses
coreward: keep it under version control there and install it to `/etc/coreward/coreward.toml`.
`coreward check` validates it without root, and unknown keys are errors, so a typo never passes
silently.

Core lists are written as the kernel writes them: `"3"`, `"1-5"`, `"0,6-8,13"`.

### `[host]`: the machine

| Key | Type | Required | Meaning |
|---|---|---|---|
| `name` | string | yes | A label, shown by `status` |
| `default_mode` | string | yes | The mode applied at every boot; a mode defined below, or `released` |
| `shielded` | core list | yes | Cores for placed threads. Must be isolated by the kernel; never core 0 |
| `housekeeping` | core list | yes | Every other core in use. No core can be both shielded and housekeeping |
| `cache_ways` | integer | no | Number of L3 cache ways (from the CPU's data sheet). Omit it and the cache is never touched |
| `audit_interval_s` | number | no | Seconds between full checks; default 2.0 |

`[host.interrupts]` (optional) gives interrupts names that do not change between boots:
`alias = "pattern"`, where the pattern matches handler names as the last column of
`/proc/interrupts` shows them, for example `camera_nic = "mlx5_comp*@pci:0000:02:00.1"`.

### `[modes.<name>]`: a mode

| Key | Type | Required | Meaning |
|---|---|---|---|
| `description` | string | yes | One line on what the mode is for |
| `cache_ways` | table | no | Cache ways per shielded core, `{ <core> = <ways> }`. Omit it and the mode leaves the cache as it is |

Each mode is complete on its own: nothing is inherited from other modes. A mode cannot be named
`released`.

### `[[modes.<name>.thread]]`: a thread rule

| Key | Type | Required | Meaning |
|---|---|---|---|
| `name` | string | yes | Thread name or pattern. At most 15 bytes; up to 63 without `unit`, for kernel threads |
| `unit` | string | no | Only threads of this systemd service (`camera.service`, `app@one.service`) |
| `cpu` | integer | no | The one shielded core to run on. Omit it to set policy and priority only |
| `policy` | string | yes | `fifo` or `rr` (real-time), or `other` (normal scheduling) |
| `priority` | integer | yes | 1 to 99 for `fifo` and `rr`, higher runs first; 0 for `other` |
| `required` | boolean | no | Warn while no thread matches. For threads that should always be running |
| `protect` | boolean | no | Refuse a switch away from this mode while a matching thread is alive. For short-lived threads only |

How threads are matched:

- The name is the one the program set, which `ps -T -o tid,comm -p <pid>` shows. Linux keeps
  the first 15 bytes of a user thread's name, so a longer rule could never match. Kernel threads
  show up to 63, and have no unit.
- Patterns use `*` (anything), `?` (one character) and `[...]` (one of), and are case sensitive.
- With `unit`, the thread's process must belong to that systemd service. Without it, any
  process's thread of that name matches.
- The first matching rule in the file wins; a thread matching two rules gets a warning.
- Real-time threads are set so that their children start with normal scheduling.

### `[[modes.<name>.irq]]`: an interrupt rule

| Key | Type | Required | Meaning |
|---|---|---|---|
| `name` | string | yes | An alias from `[host.interrupts]`, or a pattern of its own (containing `*`, `?` or `[`) |
| `cpus` | core list | yes | Cores the interrupts may run on, usually the housekeeping cores |

The kernel thread that handles an interrupt follows the interrupt's cores; set its priority with
a thread rule without `cpu`, named `irq/*-<handler>`.

### Cache ways, worked through

Each core listed in a mode's `cache_ways` gets its own class of service with a contiguous run of
ways, packed from the top way down in core order. Class 0, which every other core uses (and the
integrated GPU, on CPUs with one), keeps the low ways. With `cache_ways = 12` and
`{ 2 = 3, 3 = 2, 4 = 1 }`:

```
way:     11 10  9 |  8  7 |  6 |  5  4  3  2  1  0
         core 2   | core 3| c4 |  everything else (class 0)
mask:    0xe00      0x180   0x040  0x03f
```

No two classes share a way, and class 0 always keeps at least one. `coreward check` prints the
masks for every mode.

### What `coreward check` rejects

- Missing or unknown keys, wrong types, a `schema_version` other than 1.
- Host: no shielded or housekeeping cores, core 0 shielded, a core in both, `cache_ways` below 2,
  `audit_interval_s` not positive, a `default_mode` that is not defined.
- Threads: a `cpu` that is not shielded, a priority outside its policy's range, a name too long
  to ever match.
- Interrupts: a name that is neither a defined alias nor a pattern, `cpus` outside the host's
  cores.
- Cache: `cache_ways` in a mode while the host has none, on a core that is not shielded, below 1,
  or using every way so class 0 has none.
- A mode named `released`.

## Modes

- **At boot** the daemon applies `default_mode`. Starting in `released` changes nothing, which
  makes it the safe default until your modes are tested on the hardware.
- **Switching:** `coreward mode <name>` validates the whole config, refuses if a `protect`
  thread of the current mode is alive (exit 2; `--force` overrides), writes the request, and
  waits for the daemon to confirm. Members of the operator group and root may switch.
- **What a switch does:** threads the new mode covers are placed; threads it no longer covers
  get back the core and priority they had before coreward placed them; interrupts it no longer
  covers go to the housekeeping cores; cache classes coreward set and the new mode does not use
  go back to every way for every core. Nothing coreward did not set is touched.
- **After editing the config,** install the file and run `coreward mode <current mode>`: a
  request reloads the config.
- **Restarts:** a restarted daemon resumes the requested mode and takes back what it had placed.
  A reboot clears the request and starts again in `default_mode`.

## Commands

| Command | What it does |
|---|---|
| `coreward check` | Validate the config and print each mode's cache masks. No root needed |
| `coreward status` | The active mode, everything it covers with ok or FAIL, and current problems |
| `coreward verify [--strict]` | Like status, but lists only what differs, and exits 5 if anything does or an error is active. `--strict` also fails on warnings |
| `coreward mode` | Print the active mode and where it came from |
| `coreward mode <name> [--force]` | Switch to a mode and wait for the daemon to apply it |
| `coreward run [--debug]` | The daemon. systemd runs it; `--debug` also logs threads that exited before they could be placed |
| `coreward --version` | Print the installed version |

Every command takes `--config <file>` (default `/etc/coreward/coreward.toml`) and `--json`
(one JSON document instead of text), and none ever prompts.

| Exit code | Meaning |
|---|---|
| 0 | Done; the host matches |
| 1 | The config is invalid, or the mode does not exist; nothing changed |
| 2 | Refused: a `protect` thread is alive |
| 3 | The mode was applied, with errors (listed) |
| 4 | Another error: bad arguments, the daemon did not answer, or the request could not be written |
| 5 | `verify`: the host does not match the mode |

## Errors and warnings

An error means the active mode is not in effect for an item and coreward cannot fix it; a person
must act. A warning means something unexpected that coreward fixed or that may be fine (drift, a
`required` thread not running). Each problem is logged once when it appears and once when it
clears, as `<level> [<code>] <item>: <detail>`:

```
info [placed] cam:acq tid 51877: core 2, fifo 70, in 0.18 ms
warning [drift] cam:acq tid 51877: core 9, fifo 70, expected core 2, fifo 70; reapplied (1 in 60 s)
error [irq-managed] irq 205 mlx5_comp2@pci:0000:02:00.1: the kernel manages this interrupt ...
```

Under systemd each line carries its priority, so `journalctl -u coreward -p warning` shows
warnings and errors only.

| Code | Level | Meaning |
|---|---|---|
| `mode` | info | A mode is being applied, with why: at start or the mode it replaces, and who requested it (the request file's owner) or the default mode |
| `placed` | info | A thread, interrupt or cache register was set as the mode asks |
| `released` | info | A thread or interrupt the mode no longer covers was given back |
| `thread-gone` | debug | A thread exited before it could be placed |
| `drift` | warning | Something changed an item coreward set; reapplied. An error at 5 in 60 s |
| `thread-missing` | warning | No thread matches a `required` rule |
| `rule-overlap` | warning | An item matches two rules; the first wins |
| `unmanaged-thread` | warning | A user thread runs only on shielded cores and no rule covers it |
| `irq-unmatched` | warning | An interrupt rule matches no interrupt |
| `place-slow` | warning | A thread was placed more than 1 ms after it was named |
| `events-lost` | warning | The kernel dropped rename events; every thread is scanned |
| `cache-unavailable` | warning | The cache registers cannot be read; cache is skipped |
| `not-isolated` | warning | A shielded core is not isolated by the kernel |
| `conflicting-service` | warning | irqbalance or tuned is running and will fight coreward |
| `daemon-stopped` | warning | Shown by `status` and `verify`: the daemon is not running |
| `place-failed` | error | A thread or interrupt could not be set |
| `irq-managed` | error | The kernel manages an interrupt and will not move it |
| `cache-failed` | error | A cache register could not be written |
| `config-invalid` | error | A requested mode or edited config cannot be applied; the old mode stays |
| `status-failed` | error | `status.json` cannot be written (a warning if, at start, it is unreadable or was not written by the daemon's user) |

The daemon also publishes its state in `/run/coreward/status.json`, readable by anyone: the
active mode, when it last checked, its pid, every problem with when it was first and last seen,
and what it has placed (so that a restarted daemon can give it back). `status` and `verify` read
it; scripts can too.

## Troubleshooting

**A thread is not placed.** Run `coreward status`: it lists every thread a rule matched. If
yours is missing, compare its name with `ps -T -o tid,comm -p <pid>` (names are cut to 15 bytes)
and, if the rule has a `unit`, its service with `cat /proc/<pid>/cgroup`. A thread matching an
earlier rule goes there instead (`rule-overlap`).

**`coreward mode` exits 2.** A `protect` thread of the current mode is running. Wait for it to
finish, or add `--force`.

**`coreward mode` cannot write `/run/coreward/active`.** You are not in the operator group, or
joined it after logging in (log in again), or coreward is not installed.

**`coreward mode` says the daemon did not apply the mode.** Check `systemctl status coreward`
and `journalctl -u coreward`.

**`config-invalid` on `request`.** `/run/coreward/active` is a link, a FIFO or another
non-plain file, so the daemon ignored it without reading it. Remove it and switch again with
`coreward mode`, which writes a plain file. The daemon only ever reads these two files as plain
files of its own directory, since the operator group can replace them.

**`irq-managed`.** The kernel spreads some devices' interrupts itself and refuses to move them.
Limit the device's queues to the housekeeping cores (for a network card, `ethtool -L` in the
host's network config), or add `managed_irq` to the `isolcpus=` boot parameter.

**`cache-unavailable`.** The cache registers need root and the `msr` module: `modprobe msr`, and
add it to `/etc/modules-load.d/` so it loads at boot.

**`drift` turning into an error.** Something keeps changing a placement back: an older build of
the program pinning itself, a script using `taskset` or `chrt`, or a tuning service. Stop it; to
work by hand meanwhile, switch to `released`.

**`not-isolated` or `conflicting-service`.** Add the shielded cores to `isolcpus=` and reboot, or
stop and disable irqbalance or tuned (`systemctl disable --now irqbalance`).

## Install

The commands are in the [Quickstart](#quickstart). `install.sh` needs nothing but Python 3.11 or
newer, and installs:

- the command, as one file, `/usr/local/bin/coreward` (a Python zipapp, run in isolated mode);
- the unit `coreward.service`: root, but limited to the `CAP_SYS_NICE` and `CAP_SYS_RAWIO`
  capabilities, sandboxed, and restarted on failure;
- a drop-in giving the operator group write access to `/run/coreward`, so its members can switch
  modes.

Shielded cores must already be isolated by boot parameters. To remove coreward:

```
sudo systemctl disable --now coreward
sudo rm -r /usr/local/bin/coreward /etc/systemd/system/coreward.service{,.d} /etc/coreward /run/coreward
sudo systemctl daemon-reload
```

## Hardware notes

- Placement: on a 14-core Intel host, 200 short-lived threads named 10 ms apart were all placed,
  median 0.41 ms and p99 0.63 ms after naming. Renames that arrive during an audit wait for it
  (about 20 ms for 500 threads).
- Subscribing to the kernel's process events needs no capability on Linux 6.6 and newer.
- Network drivers often spread their interrupts over every core, isolated ones included. Route
  them with an `irq` rule; if the kernel manages them (`irq-managed`), limit the device's queues to
  the housekeeping cores in the host's network config instead.
- Cache is written through Intel's L3 allocation MSRs (`IA32_L3_QOS_MASK_n` at `0xC90+n`,
  `IA32_PQR_ASSOC` at `0xC8F`), which also works on some CPUs that do not advertise CAT, plus the
  integrated GPU's mask (`0x18B0`) where there is one. It needs root and the `msr` module.
  Reaching a register on another core runs code on that core, so the shared masks go through the
  lowest housekeeping core, and each core's class is read only on a mode switch. Audits take it to
  be what coreward set; a reboot, the one thing that resets it, also restarts coreward.
- `/proc` shows kernel thread names in full on recent kernels; user thread names are cut to 15
  bytes, which is why rules with a `unit` are limited to 15.

## Development

```
python3 -m venv .venv && .venv/bin/pip install -e '.[dev,bench]'
.venv/bin/pytest
.venv/bin/pylint src tests bench && .venv/bin/ruff check src tests bench
.venv/bin/mypy --strict src bench
.venv/bin/coreward check --config example.toml
```

| Path | Contents |
|---|---|
| `src/coreward/config.py` | Load, validate and lay out the config; no system access |
| `src/coreward/system.py` | Read and change the system: threads, interrupts, cache, events |
| `src/coreward/plan.py` | Decide what to change for a mode: placement, drift, release; no I/O |
| `src/coreward/daemon.py` | The loop: events, audits, mode requests, logging, `status.json` |
| `src/coreward/cli.py` | The command line |
| `bench/` | Measure what coreward does for a thread under load: probe, collectors, runner, charts |
| `docs/results.md` | What the bench measured on real hardware, with the data under `docs/results/` |
| `tests/` | pytest; `test_integration.py` places real threads end to end, without root |
| `example.toml` | A complete example host config, every key explained |
| `coreward.service`, `install.sh` | The systemd unit and its installer |
| `.github/workflows/ci.yml` | Lint and test on every push and pull request |
