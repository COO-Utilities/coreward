# coreward guide

Everything needed to configure and run coreward: the config file, modes, commands, what each
log line means, and what to do about it. The [README](../README.md) has the overview,
requirements and quickstart; [`src/coreward/README.md`](../src/coreward/README.md) explains how
the code does it.

**Contents:** [Terms](#terms) · [Common tasks](#common-tasks) · [Config](#config) ·
[Modes](#modes) · [Commands](#commands) ·
[Errors and warnings](#errors-and-warnings) · [Troubleshooting](#troubleshooting) ·
[Install](#install)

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

## Common tasks

Short recipes for everyday use, assuming the [Quickstart](../README.md#quickstart) is done.
Snippets go inside a mode; replace `acquire` with your mode's name.

**Change the config.** Edit your copy, then validate, install and reload. The old mode stays
in effect if the new config is invalid.

```
coreward check --config coreward.toml
sudo install -m 0644 coreward.toml /etc/coreward/coreward.toml
coreward mode acquire          # a request reloads the config
```

**Place another thread.** Name it in the program, then add a rule with its own shielded core:

```toml
[[modes.acquire.thread]]
name = "ctl:loop"
cpu = 3
policy = "fifo"
priority = 60
required = true                # warn while it is not running
```

Match a family of threads with a pattern (`name = "cam:*"`), or only one service's threads with
`unit = "camera.service"`.

**Keep a device's interrupts off the shielded cores.** Find its handler name in the last column
of `/proc/interrupts`, give it an alias, and route it:

```toml
[host.interrupts]
camera_nic = "mlx5_comp*@pci:0000:02:00.1"

[[modes.acquire.irq]]
name = "camera_nic"
cpus = "4-7"                   # housekeeping cores; one core, for example "7", keeps it fixed
```

**Reserve L3 cache for a shielded core** (Intel only). Set the host's way count from the CPU
data sheet, then give ways per core; `coreward check` prints the resulting masks.

```toml
[host]
cache_ways = 12

[modes.acquire]
cache_ways = { 2 = 3 }         # core 2 gets 3 ways to itself
```

**Add a second way to run the host.** Define another `[modes.<name>]` with its own rules (nothing
is inherited) and switch with `coreward mode <name>`. Make one the boot default with
`default_mode`; use `released` there until the modes are tested on the hardware.

**Work by hand for a while** (`taskset`, `chrt`, a test). Run `coreward mode released`, which
gives everything back and stops coreward reverting your changes. Switch back when done.

**Check from a script or monitoring.** `coreward verify` exits 0 when the host matches the
mode and 5 when it does not; add `--strict` to also fail on warnings, and `--json` for a
machine-readable report. `/run/coreward/status.json` holds the same state.

**Upgrade.** From the new checkout, `sudo ./install.sh coreward` then
`sudo systemctl restart coreward`. The restarted daemon resumes the requested mode.

**Remove.** See [Install](#install).

## Config

One file per host. [`example.toml`](../example.toml) is a complete config with every key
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
| `description` | string | no | One line on what the mode is for, shown by `coreward check` |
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
| `coreward check` | Validate the config and list each mode with its description and cache masks. No root needed |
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
| `released` | info | A thread, interrupt or cache register the mode no longer covers was given back |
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

**`cache-unavailable`.** The message names the cause and the journal line says what to do. The
usual one on a fresh host is the `msr` module: `modprobe msr`, and list it in
`/etc/modules-load.d/` so it loads at boot.

**`drift` turning into an error.** Something keeps changing a placement back: an older build of
the program pinning itself, a script using `taskset` or `chrt`, or a tuning service. Stop it; to
work by hand meanwhile, switch to `released`.

**`not-isolated` or `conflicting-service`.** Add the shielded cores to `isolcpus=` and reboot, or
stop and disable irqbalance or tuned (`systemctl disable --now irqbalance`).

## Install

The commands are in the [Quickstart](../README.md#quickstart). `install.sh` first checks the
[requirements](../README.md#requirements) and stops if one is not met, then installs:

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
