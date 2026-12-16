# coreward

[![CI](https://github.com/COO-Utilities/coreward/actions/workflows/ci.yml/badge.svg)](https://github.com/COO-Utilities/coreward/actions/workflows/ci.yml)

coreward keeps timing-critical threads on time. It moves each named thread onto its own
isolated CPU core at a real-time priority, sends interrupts to other cores, and can reserve part
of the L3 cache for it. Applications only name their threads; one host config file,
`/etc/coreward/coreward.toml`, says where each name runs.

**Contents:** [Results](#results) · [Requirements](#requirements) · [Quickstart](#quickstart) ·
[Why](#why) · [How it works](#how-it-works) · [Commands](#commands) · [Learn more](#learn-more) ·
[License](#license)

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

Status: in use on that host with a camera. Checked there on the hardware: threads placed as
they are named, interrupts routed and given back to the cores they had, cache ways reserved and
every register given back, and the capability report at start
([details](docs/results.md#checked-on-the-hardware)).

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

**1. Shield cores at boot.** coreward checks isolation but does not create it. Pick cores other
than 0 (`lscpu -e` lists them), add `isolcpus=2-3 nohz_full=2-3 rcu_nocbs=2-3` to the kernel
command line and reboot:

```
# Ubuntu, Debian: append it to GRUB_CMDLINE_LINUX_DEFAULT in /etc/default/grub, then
sudo update-grub
# RHEL, Rocky, Fedora:
sudo grubby --update-kernel=ALL --args="isolcpus=2-3 nohz_full=2-3 rcu_nocbs=2-3"
# After the reboot, this prints the shielded cores:
cat /sys/devices/system/cpu/isolated
```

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
shielded = "2-3"              # the cores isolated in step 1
housekeeping = "0-1,4-7"      # every other core (this is an 8-core host)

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
sudo groupadd -f coreward                         # the group allowed to switch modes
sudo usermod -aG coreward "$USER"                 # then log in again to switch modes
sudo ./install.sh coreward
sudo install -m 0644 coreward.toml /etc/coreward/coreward.toml
coreward check                                    # validate, no root needed
sudo systemctl enable --now coreward
```

**5. Use it.** Start your program; its `cam:acq` thread moves to core 2 at fifo 70,
typically within a millisecond of being named.

```
coreward status               # the active mode and everything it placed
coreward verify               # exit 0 if the host matches the mode
coreward mode released        # undo everything (members of the coreward group)
coreward mode acquire         # and back
journalctl -u coreward -f     # placements, drift, warnings and errors
```

To see it from the program's side, `ps -T -o tid,psr,cls,rtprio,comm -p <pid>` should show the
thread on core (`PSR`) 2, class `FF`, priority 70. If it does not, see
[Troubleshooting](docs/guide.md#troubleshooting).

**Next:** after editing the config, re-install it and run `coreward mode acquire` to reload.
Routing interrupts, reserving cache, adding modes and other everyday tasks are in the
[guide's common tasks](docs/guide.md#common-tasks).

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

coreward is one small daemon. It adds nothing to the kernel: it uses the same interfaces as
`taskset`, `chrt` and the `/proc/irq` files, and keeps their result in place.

1. **Places threads as they appear.** The kernel tells coreward each time a thread is named or a
   program starts, so a thread is placed within about a millisecond, not when someone remembers
   to run `taskset`. Rules match the thread name and, optionally, its systemd service.
2. **Keeps everything in place.** Every 2 s it compares the machine with the active mode, puts
   back anything that changed, and logs a warning.
3. **Gives it back.** Switching to another mode, or to `released`, undoes what the old mode set:
   each thread, interrupt and cache setting gets back what it had before.

At start it reports what the host offers (a real-time kernel, cache allocation, and so on). Each
thing the host lacks is a warning that says what coreward does without it, never a failure. It is
Python with no dependencies beyond the standard library, runs as one systemd service with only the
privileges it needs, and logs to the journal. How the code does all this:
[`src/coreward/README.md`](src/coreward/README.md).

## Commands

| Command | What it does |
|---|---|
| `coreward check` | Validate the config and list each mode with its description and cache masks. No root needed |
| `coreward status` | The active mode, everything it covers with ok or FAIL (for interrupts, the core each fires on), and current problems |
| `coreward verify [--strict]` | Like status, but lists only what differs, and exits 5 if anything does |
| `coreward mode` | Print the active mode |
| `coreward mode <name>` | Switch to a mode and wait for the daemon to apply it |
| `coreward run` | The daemon; systemd runs it |

Every command takes `--config <file>` and `--json`, and none ever prompts. Exit codes, options
and every log message are in the [guide](docs/guide.md#commands).

## Learn more

| Where | What |
|---|---|
| [`docs/guide.md`](docs/guide.md) | The config reference, modes, every log code, troubleshooting, install and removal |
| [`example.toml`](example.toml) | A complete config with every key explained |
| [`docs/results.md`](docs/results.md) | The full results: method, data, what was checked on the hardware, and limits |
| [`bench/README.md`](bench/README.md) | The bench, to run the measurements on another machine |
| [`src/coreward/README.md`](src/coreward/README.md) | How the code works, and development |

## License

MIT, copyright Caltech Optical Observatories; see [LICENSE](LICENSE).
