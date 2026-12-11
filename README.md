# coreward

[![CI](https://github.com/COO-Utilities/coreward/actions/workflows/ci.yml/badge.svg)](https://github.com/COO-Utilities/coreward/actions/workflows/ci.yml)

coreward keeps timing-critical threads on time. It moves each named thread onto its own
isolated CPU core at a real-time priority, sends interrupts to other cores, and can reserve part
of the L3 cache for it. Applications only name their threads; one host config file,
`/etc/coreward/coreward.toml`, says where each name runs.

**Contents:** [Results](#results) · [Requirements](#requirements) · [Quickstart](#quickstart) · [Why](#why) ·
[How it works](#how-it-works) · [Terms](#terms) · [Config](#config) · [Modes](#modes) ·
[Commands](#commands) ·
[Errors and warnings](#errors-and-warnings) · [Troubleshooting](#troubleshooting) ·
[Install](#install) · [Hardware notes](#hardware-notes) · [Development](#development)

## Results

One thread that must wake every 1 ms, measured three ways on the same machine: left to Linux,
pinned with `taskset`, and placed by coreward. Lower is better; a delay over 1 ms misses a cycle.

![Worst wake-up delay of a 1 ms thread: Linux default, pinned with taskset, and coreward, on a quiet machine, a busy machine, and a busy machine with a stray process](docs/results/i5-13500e-2026-12-09/summary.svg)

| Situation | Placement | Typical delay (median) | 1 wake in 1,000 is later than | Worst delay | Cycles missed (of ~58,000) |
|---|---|---|---|---|---|
| Quiet | Linux default | 34.8 µs | 38.4 µs | 349 µs | 0 |
| | Pinned with `taskset` | 13.4 µs | 19.0 µs | 89 µs | 0 |
| | **coreward** | **9.0 µs** | **13.6 µs** | **24 µs** | **0** |
| Busy | Linux default | 9.9 µs | 2,793 µs | 19,809 µs | 359 |
| | Pinned with `taskset` | 14.0 µs | 22.3 µs | 57 µs | 0 |
| | **coreward** | **8.4 µs** | **11.7 µs** | **22 µs** | **0** |
| Busy, plus a stray process on the thread's core | Linux default | 10.0 µs | 2,851 µs | 9,862 µs | 349 |
| | Pinned with `taskset` | 9.0 µs | 839 µs | 841 µs | 0 |
| | **coreward** | **4.6 µs** | **7.6 µs** | **14 µs** | **0** |

Each row is the worse of two 60 s runs; the other run of every row is in
[docs/results.md](docs/results.md#results).

- **coreward held the worst delay to 11 to 24 µs in all six runs**, whatever else ran.
- **Linux alone looks fine on average and fails in the tail.** Under load the median stays
  near 10 µs, but 1 wake in 1,000 is 2.4 to 2.9 ms late and up to 1 in 160 misses its cycle.
- **`taskset` survives load elsewhere, not on its own core.** A stray process sharing the core
  stalls the pinned thread for up to 0.84 ms; coreward's real-time priority lets the thread take
  the core back on every wake.

### How it was measured

| | |
|---|---|
| Machine | Intel Core i5-13500E: 14 cores, cores 0-5 performance cores (up to 4.6 GHz), cores 6-13 efficient cores; 24 MiB shared L3; 61.5 GiB RAM |
| OS | Ubuntu 26.04.1, Linux 7.0.0-38 with PREEMPT_RT, governor `performance` |
| Boot tuning | `isolcpus=domain,0-5 nohz_full=0-5 rcu_nocbs=0-5 irqaffinity=6-13 kthread_cpus=6-13`, already in place for every test, so the results show what coreward adds to a tuned real-time host |
| The thread | [`bench/probe.py`](bench/probe.py), a Python thread that sleeps to an absolute deadline every 1 ms (`clock_nanosleep`, `CLOCK_MONOTONIC`) and records how late it woke. Timer slack 1 ns, garbage collection off |
| One test | 60 s, about 58,000 wakes; the first second after each change is left out. The same thread runs throughout and coreward switches its placement |
| Repeats | Each situation twice, in the order quiet, busy, stray, quiet, busy, stray, on 2026-12-09 |
| Not tested here | Network traffic (no device was busy) and cache partitioning (no ways reserved) |

| Placement | Where the thread ran |
|---|---|
| Linux default | Wherever the scheduler put it: cores 6-13, normal priority |
| Pinned with `taskset` | Isolated core 4, normal priority (`SCHED_OTHER`) |
| coreward | Isolated core 4, `SCHED_FIFO` priority 70, network card interrupts on cores 6-13 |

| Situation | What else ran |
|---|---|
| Quiet | Nothing started; the machine's usual services, idle |
| Busy | A busy loop on each of cores 6-12, and a process copying 64 MiB back and forth on core 13 to churn the shared cache |
| Busy, plus a stray process | Busy, plus one busy loop on core 4, the thread's own core: what a forgotten script does |

### What coreward itself costs

The same thread, placed by hand on core 4 at `SCHED_FIFO` 70 so nothing about it changes,
measured for 60 s per arm with the daemon stopped, then running. Core 5 ran a real-time busy
loop, as a spinning camera thread would; cores 1-3 ran nothing. Same machine, 2026-12-10.

| | Daemon stopped | Running (check every 2 s, the default) | Running, checking every 0.2 s | Running, 2 of 12 cache ways reserved |
|---|---|---|---|---|
| 1 wake in 1,000 is later than | 12.4 µs | 12.4 µs | 12.8 µs | 12.3 µs |
| Worst delay | 14.7 µs | 14.7 µs | 16.7 µs | 17.0 µs |
| Interrupts coreward caused on shielded cores | 0 | 0 | 0 | 0 |
| CPU used by coreward | none | 1.0 % of one housekeeping core | 8.9 % of one core | 1.0 % of one core |

coreward runs only on the housekeeping cores (6-13 here), at normal priority. A mode switch
takes 0.3 to 0.6 s. Full method, data and limits: [docs/results.md](docs/results.md).

Status: in use on that host with a camera, where thread placement and interrupt routing have
been tested end to end. Cache partitioning has run there only in the cost test above.

## Requirements

coreward needs current Linux and refuses to install on anything older:

| | Minimum | Why |
|---|---|---|
| Kernel | Linux 6.6 | Process events without extra privilege, so threads are placed the moment they are named |
| Service manager | systemd 245 | The service's sandboxing; logs go to the journal |
| Python | 3.11, standard library only | `tomllib` reads the config; nothing to install from PyPI |
| To install | root, and the tools of a base install (`sh`, `install`, `getent`, `systemctl`) | `install.sh` checks the kernel, systemd and Python first |

Everything else is used when the host has it. Each one the host lacks is a warning, never a
failure: coreward does without it and says what that costs.

| Capability | Needs | Without it |
|---|---|---|
| Isolated cores | `isolcpus=` (with `nohz_full=`, `rcu_nocbs=`) on the kernel command line | Threads are still placed; kernel work can still reach the shielded cores (`not-isolated`) |
| Real-time kernel | `PREEMPT_RT`, recommended for the shortest delays | Placement is the same; wake-up delays are longer and less steady |
| `unit` in thread rules | cgroup v2 (the unified hierarchy) | Rules with a `unit` cannot match; rules without one work |
| Where interrupts fire | `/proc/irq/<n>/effective_affinity_list` | `status` shows only the cores asked for |
| Cache partitioning | Intel CPU with L3 cache allocation, the `msr` module, resctrl not mounted | The cache is skipped (`cache-unavailable`, naming the cause) |

When the daemon starts it logs one `capability` line for each, saying what it found and how
coreward uses it (`journalctl -u coreward -g capability`). By version these releases meet the
minimum: Ubuntu 24.04 and newer, Debian 13, RHEL and Rocky Linux 10, Fedora 40 and newer.
Ubuntu 22.04, Debian 12 and RHEL 9 do not. Tested on Ubuntu 26.04 with Linux 7.0 `PREEMPT_RT`.

## Quickstart

Check the [requirements](#requirements) first; root is needed to install.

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

## How it works

coreward adds nothing to the kernel and invents no new mechanism. It makes the same calls the
standard tools make, from one daemon, and keeps the result in place:

| Job | By hand | What coreward uses |
|---|---|---|
| Keep other work off a core | `isolcpus=` at boot | The same; it reads `/sys/devices/system/cpu/isolated` and warns if a shielded core is not isolated, but never changes boot settings |
| Pin a thread to a core | `taskset` | `sched_setaffinity`, the call `taskset` makes |
| Give it real-time priority | `chrt` | `sched_setscheduler`, the call `chrt` makes |
| Move interrupts | Writing `/proc/irq/<n>/smp_affinity_list`, or irqbalance | Writes the same file |
| Reserve L3 cache | `wrmsr` from msr-tools (Intel CAT) | The same registers, through `/dev/cpu/<n>/msr` |

What it adds is doing this by name, at the right moment, and keeping it that way:

1. **Find threads as they appear.** The daemon subscribes to the kernel's process events (the
   proc connector, over netlink), so a thread is placed as soon as it is named or its program
   starts, not when someone remembers to run `taskset`. Rules match the thread name and,
   optionally, the systemd unit from its cgroup.
2. **Check everything regularly.** Every 2 s it reads `/proc` and `/sys`, compares them with
   the active mode, puts back anything that changed and logs a warning.
3. **Give it back.** Switching to another mode, or to `released`, undoes what the old mode set:
   a thread gets back the core and priority it had before, an interrupt its cores, and each
   cache register its value.

It is Python with no dependencies beyond the standard library, runs as one systemd service
holding only `CAP_SYS_NICE` and `CAP_SYS_RAWIO`, and logs to the journal; `coreward status`
and `coreward verify` read the same state without root (the cache registers excepted).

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

Given several cores, the kernel delivers each interrupt to one of them, and a network card with
one queue per core can end up on a different core each time a connection is made. To keep a
device on one known core, give its rule a single core, for example `cpus = "13"`. The receive
work for its packets follows the interrupt to that core, unless RPS or threaded NAPI is turned
on for the interface. `coreward status` shows the core each interrupt fires on:
`cores 6-13, fires on core 9`.

That core may be a shielded one: routing a network card's interrupts to the core of the thread
that reads its socket keeps the arriving data in that core's cache. On a PREEMPT_RT kernel each
interrupt is handled by a kernel thread at fifo 50. Below a reader with a higher priority it
runs only while the reader waits, which suits a reader that sleeps in `poll()` or `recv()`; a
reader that spins needs the interrupt thread above it, set with an `irq/*-<handler>` thread
rule.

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
- **What a switch does:** items the new mode covers are placed. Items it no longer covers get
  back what they had before coreward first changed them: a thread its cores and priority, an
  interrupt its cores, each cache register its value (the iGPU mask included). Nothing coreward
  did not set is touched.
- **Timer slack is the one thing not given back.** The kernel sets a thread's timer slack to 0
  while it runs real-time and, when it leaves, to the slack the thread started with. A thread
  that changed its own slack (`prctl(PR_SET_TIMERSLACK)`) must set it again after a release.
- **After editing the config,** install the file and run `coreward mode <current mode>`: a
  request reloads the config.
- **Restarts:** a restarted daemon resumes the requested mode and takes back what it had placed.
  A reboot clears the request and starts again in `default_mode`.

## Commands

| Command | What it does |
|---|---|
| `coreward check` | Validate the config and print each mode's cache masks. No root needed |
| `coreward status` | The active mode, everything it covers with ok or FAIL (and for interrupts, the core each fires on), and current problems |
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

`status` and `verify` show the same short message. Where the cause is in the host (a missing
capability, a kernel refusal), the log line goes on to explain it, for example:

```
warning [cache-unavailable] cache: resctrl is mounted at /sys/fs/resctrl; while it is mounted the kernel sets each core's class of service itself ...
```

Under systemd each line carries its priority, so `journalctl -u coreward -p warning` shows
warnings and errors only.

| Code | Level | Meaning |
|---|---|---|
| `capability` | info, warning | At start, one line per capability: what the host has and how coreward uses it; a warning for one it lacks |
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
| `cache-unavailable` | warning | A mode uses the cache but the host cannot give it: not Intel, resctrl mounted, no `msr` module, no permission, or the CPU lacks the registers; cache is skipped |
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

The commands are in the [Quickstart](#quickstart). `install.sh` first checks the
[requirements](#requirements) and stops if one is not met, then installs:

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
  integrated GPU's mask (`0x18B0`) where there is one. It needs root and the `msr` module, and
  is refused while resctrl is mounted: the kernel then sets each core's class itself.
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
