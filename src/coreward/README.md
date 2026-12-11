# coreward source

How coreward does its job, for anyone reading or changing the code. To use coreward, start with
the [README](../../README.md) and the [guide](../../docs/guide.md).

## Standard calls, kept in place

coreward adds nothing to the kernel and invents no new mechanism. It makes the calls the standard
tools make, from one daemon, and keeps the result in place:

| Job | By hand | What coreward uses |
|---|---|---|
| Keep other work off a core | `isolcpus=` at boot | The same; it reads `/sys/devices/system/cpu/isolated` and warns if a shielded core is not isolated, but never changes boot settings |
| Pin a thread to a core | `taskset` | `sched_setaffinity`, the call `taskset` makes |
| Give it real-time priority | `chrt` | `sched_setscheduler`, the call `chrt` makes |
| Move interrupts | Writing `/proc/irq/<n>/smp_affinity_list`, or irqbalance | Writes the same file |
| Reserve L3 cache | `wrmsr` from msr-tools (Intel CAT) | The same registers, through `/dev/cpu/<n>/msr` |
| Find threads as they are named | Nothing; someone runs `taskset` later | The kernel's process events (the proc connector, over netlink) |

## The modules

```
config.py   the TOML file  ──>  Host, Mode, rules        (no system access)
system.py   /proc, /sys, /dev/cpu  ──>  Snapshot         (reads and writes the machine)
plan.py     Mode + Snapshot + Held  ──>  Plan            (decides; no I/O)
daemon.py   applies each Plan, logs, writes status.json  (the loop)
cli.py      check, status, verify, mode, run             (reads status.json, writes requests)
```

| File | Contents |
|---|---|
| `config.py` | Load the file (required keys, types, unknown keys), validate it against the host, and lay out cache way masks |
| `system.py` | Read threads, interrupts, cache registers and the host's capabilities; place threads, route interrupts, write registers; subscribe to process events; the runtime files in `/run/coreward` |
| `plan.py` | Compare a snapshot with the active mode and return the changes, what coreward then holds, and the problems found. Every decision lives here, so it is tested without a host |
| `daemon.py` | The loop: events, audits, mode requests, applying plans, logging problems once, `status.json` |
| `cli.py` | The commands. `status` and `verify` take their own snapshot and plan without changing anything, and merge in what the daemon reports |

## The daemon's cycle

1. **Start.** Log one `capability` line per thing the host may lack (process events, a real-time
   kernel, cgroup v2, interrupt reporting, the cache), read what an earlier run held from
   `status.json`, and apply the requested mode (`default_mode` after a boot).
2. **Wait for events,** at most until the next audit. Each rename or new program is placed at
   once with `plan_thread`, typically within a millisecond of being named.
3. **Follow requests.** `coreward mode <name>` writes `/run/coreward/active`; the daemon sees a new
   request, reloads the config and applies the mode. Only plain files of its own directory are
   read, since the operator group can replace them.
4. **Audit** every `audit_interval_s` (2 s by default): read everything, plan, put back what
   drifted, and publish `status.json`.

Everything runs in one thread, on the housekeeping cores, at normal priority.

## What coreward holds, and giving it back

For each item it changes, coreward keeps what it set and what the item had before (`Held` in
`plan.py`): a thread's placement, an interrupt's cores, each cache register's value. Leaving a
mode gives every item it no longer covers its earlier value back; nothing coreward did not set is
touched. The held state is written to `status.json` with every audit, so a restarted daemon can
still give things back.

Timer slack is the one exception: the kernel resets it when a thread leaves a real-time policy,
and coreward does not restore it (see the guide's Modes section).

## Problems and capabilities

Every problem has a stable code, a level and an item (`plan.py`, `Code`). A problem is logged
once when it appears, when its level changes and when it clears; `status.json` lists the current
ones. A problem may carry a detail that explains it: the detail goes to the journal only, so
`status` and `verify` stay one line per problem.

A capability the host lacks is a warning, never a failure: `read_capabilities` in `system.py`
says what was found and what coreward does without it.

## The cache registers

Cache is written through Intel's L3 allocation MSRs (`IA32_L3_QOS_MASK_n` at `0xC90+n`,
`IA32_PQR_ASSOC` at `0xC8F`), which also works on some CPUs that do not advertise CAT, plus the
integrated GPU's mask (`0x18B0`) where there is one. It needs root and the `msr` module, and is
refused while resctrl is mounted (the kernel then sets each core's class itself) or on a CPU that
is not Intel. The vendor comes from `/sys/devices/system/cpu/modalias`, not `/proc/cpuinfo`,
which asks every core for its clock.

Reaching a register on another core runs code on that core, so the shared masks go through the
lowest housekeeping core, and each core's class is read only on a mode switch. Audits take it to
be what coreward set; a reboot, the one thing that resets it, also restarts coreward.

## Development

```
python3 -m venv .venv && .venv/bin/pip install -e '.[dev,bench]'
.venv/bin/pytest
.venv/bin/pylint src tests bench && .venv/bin/ruff check src tests bench
.venv/bin/mypy --strict src bench
.venv/bin/coreward check --config example.toml
```

CI (`.github/workflows/ci.yml`) runs the same on Python 3.11 and 3.14 for every push and pull
request.

| Path | Contents |
|---|---|
| `tests/` | pytest, without root. `conftest.py` builds a fake `/proc`, `/sys` and `/run` tree; `test_plan.py` covers every decision; `test_daemon.py` runs the loop against an in-memory host; `test_integration.py` places real threads end to end |
| `bench/` | Measure what coreward does for a thread; see [its README](../../bench/README.md) |
| `docs/results.md` | What the bench and the hardware checks found |
| `install.sh`, `coreward.service` | The installer and the systemd unit |
