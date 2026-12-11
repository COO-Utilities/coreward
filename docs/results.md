# What coreward does for a timing-critical thread

A thread that must wake on time was measured under three kinds of load, with coreward switched
between three modes underneath it. With coreward's placement in force, its worst wake in every
60 s run stayed between 11 and 24 µs late. Left alone it reached 2.8 to 19.8 ms under load, and
pinning it to a core without a real-time priority still left stalls of up to 0.84 ms when
another process shared that core. coreward itself costs about 1 % of one housekeeping core and
made no measurable difference to the thread ([below](#what-coreward-itself-costs)).

![Wake lateness per scenario and mode](results/i5-13500e-2026-12-09/summary.svg)

Each bar is the worst wake of the worse of two runs. The axis is logarithmic: each gridline is ten
times the one before. Every run's median, p99.9 and worst are in [the table](#results).

## The host

The host's usual services stayed up, idle; nothing else was started during the measurements.

| | |
|---|---|
| CPU | Intel Core i5-13500E, one socket, 14 cores, no SMT: cores 0-5 performance cores at up to 4.6 GHz, 1.25 MiB L2 each; cores 6-13 efficient cores, 2 MiB L2 per four |
| Cache | 24 MiB L3, shared by all cores |
| Memory | 61.5 GiB usable, one NUMA node |
| Network | Mellanox ConnectX-6 Lx, two ports (the card coreward routes); onboard Intel gigabit ports |
| OS | Ubuntu 26.04.1 LTS, Python 3.14.4 |
| Kernel | Linux 7.0.0-38-realtime (PREEMPT_RT) |
| Boot flags | `isolcpus=domain,0-5 nohz_full=0-5 rcu_nocbs=0-5 irqaffinity=6-13 kthread_cpus=6-13` |
| Governor | `performance` during the runs (`powersave` otherwise) |
| coreward | 8a3693b, run with [`bench/bench.toml`](../bench/bench.toml) |
| Date | 2026-12-09, 21:50 to 22:15 UTC |

This is a host already tuned for real-time work: cores 0-5 are isolated at boot, so the results
show what coreward adds on top of that tuning, not what it adds to a stock desktop.

## Method

**The probe** ([`bench/probe.py`](../bench/probe.py)) is one thread named `bench:probe`. It
sleeps until an absolute deadline every 1 ms (`clock_nanosleep` on `CLOCK_MONOTONIC`) and
records how late it woke. Its timer slack is set to 1 ns and garbage collection is off while it
runs, so the lateness is interference, not the probe's own doing.

**The modes**, switched by coreward while the same probe keeps running:

| Mode | What coreward does with the probe |
|---|---|
| `released` | Nothing. The probe runs where a shell's processes run: cores 6-13, normal priority |
| `pinned` | Core 4 (isolated), normal priority. What `taskset` alone would do |
| `coreward` | Core 4, `SCHED_FIFO` priority 70, and the network card's interrupts on cores 6-13 |

**One run** is 250 s: 10 s with the load running before anything is switched, then 60 s each of
`released`, `pinned`, `coreward` and `released` again. The first second after each switch is left
out of the numbers. [`bench/run.py`](../bench/run.py) does all of this, including the load.

**The scenarios** differ only in the load:

| Scenario | Load |
|---|---|
| `idle` | None |
| `busy` | A busy loop on each of cores 6-12, and a process copying 64 MiB back and forth on core 13 to churn the shared cache |
| `intruder` | `busy`, plus one busy loop on core 4, the probe's core: a stray script or thread on a shielded core |

Each scenario was run twice, in the order idle, busy, intruder, idle, busy, intruder.

## Results

| scenario | round | mode | median µs | p99.9 µs | worst µs | periods missed | waiting ms per s |
|---|---|---|---|---|---|---|---|
| idle | 1 | released | 8.8 | 30.7 | 110.6 | 0 | 0.00 |
| idle | 1 | pinned | 13.4 | 19.0 | 89.0 | 0 | 1.92 |
| idle | 1 | coreward | 9.0 | 13.6 | 24.2 | 0 | 0.00 |
| idle | 2 | released | 34.8 | 38.4 | 349.0 | 0 | 0.01 |
| idle | 2 | pinned | 14.1 | 28.3 | 84.7 | 0 | 1.85 |
| idle | 2 | coreward | 9.7 | 15.0 | 21.6 | 0 | 0.00 |
| busy | 1 | released | 9.9 | 2792.5 | 19808.6 | 359 | 12.05 |
| busy | 1 | pinned | 14.2 | 22.1 | 44.0 | 0 | 0.00 |
| busy | 1 | coreward | 8.5 | 11.6 | 21.6 | 0 | 0.00 |
| busy | 2 | released | 9.1 | 2822.2 | 2834.7 | 260 | 10.02 |
| busy | 2 | pinned | 14.0 | 22.3 | 57.4 | 0 | 0.00 |
| busy | 2 | coreward | 8.4 | 11.7 | 21.7 | 0 | 0.00 |
| intruder | 1 | released | 10.0 | 2851.0 | 9861.7 | 349 | 12.51 |
| intruder | 1 | pinned | 9.0 | 839.0 | 841.1 | 0 | 9.71 |
| intruder | 1 | coreward | 4.0 | 6.9 | 11.2 | 0 | 0.00 |
| intruder | 2 | released | 9.6 | 2444.5 | 3451.3 | 359 | 10.00 |
| intruder | 2 | pinned | 10.2 | 432.5 | 434.8 | 0 | 4.98 |
| intruder | 2 | coreward | 4.6 | 7.6 | 14.0 | 0 | 0.00 |

*Periods missed* counts wakes more than 1 ms late, about 58,000 wakes per row. *Waiting* is the
time the probe was ready to run but not running, from the kernel's scheduler statistics.

The `intruder` scenario, first round, over time (worst wake in each second):

![Worst wake per second, intruder scenario](results/i5-13500e-2026-12-09/intruder-1/timeline.svg)

**What the numbers say:**

- **Unplaced, the median hides the problem.** Under load the median wake is still about 10 µs,
  but 1 wake in 1,000 is 2.4 to 2.9 ms late, and about 1 wake in 200 misses its period.
- **Isolation plus pinning handles load elsewhere.** In `busy`, moving the probe to its own
  isolated core brings the worst wake to 44 to 57 µs. A real-time priority halves that again.
- **Only priority handles load on the same core.** In `intruder`, pinning alone leaves the probe
  sharing core 4 with the busy loop: 0.4 to 0.8 ms stalls. With coreward's fifo priority the
  probe takes the core whenever it wakes: worst 11 to 14 µs, no time spent waiting.
- **coreward repeats.** Its worst wake was 11 to 24 µs in all six runs. The unplaced tails vary by
  up to 7 times between rounds, which is why both rounds are shown.

Each run's full table (interrupts by source, timer slack, switch time, coreward's CPU) is in its
folder under [`results/i5-13500e-2026-12-09/`](results/i5-13500e-2026-12-09/), next to the data
the tables and charts were drawn from.

## Other things the runs showed

- **coreward noticed the intruder.** In both `intruder` runs it warned
  `unmanaged-thread python3: runs only on shielded core 4 but no rule covers it`.
- **Leaving a real-time policy resets a thread's timer slack.** When coreward released the probe
  from fifo, its timer slack read 50,000 ns, the kernel's default, although the probe had set
  1 ns. This happened in every run. A thread that sets its own slack gets it back only if it sets
  it again; the bench does that after each switch. coreward leaves this to the thread (README,
  Modes).
- **Interrupts on core 4 followed the probe's own wakes:** about 1,000 per second in `idle` and
  `intruder` (the timer that wakes it, or a signal from another core), close to none in `busy`.
  None came from devices, because nothing used the network during the runs.
- **coreward's own cost:** about 1 % of one housekeeping core (0.97 to 1.28 %), with a full
  check every 2 s; measured on its own [below](#what-coreward-itself-costs). A mode switch
  (`coreward mode`, until the daemon confirms) took 0.3 to 0.6 s.

## What coreward itself costs

A second bench, [`bench/overhead.py`](../bench/overhead.py), holds the probe still and changes
only the daemon. The probe is placed by hand on core 4 at fifo priority 70 at the start of every
arm, so its placement never changes. Core 5 runs a fifo busy loop, as a spinning camera thread
would; cores 1-3 run nothing. Anything that reaches cores 1-3 or 5 while the daemon runs is the
daemon's doing. An idle core can be woken without an interrupt being counted; the busy one
cannot, which is why it is there.

| Arm | Daemon |
|---|---|
| `manual` | Not running (first and last) |
| `coreward` | Running, a full check every 2 s (the default) |
| `fast-audit` | A full check every 0.2 s |
| `cache` | Every 2 s, with 2 of the 12 L3 ways reserved for core 4 |
| `cache-fast` | Every 0.2 s, with the cache ways |

Same host and boot flags as above, the fixed coreward described below, `performance` governor,
60 s per arm, 2026-12-10 01:18 UTC:

| arm | p99.9 µs | worst µs | coreward CPU, % of one core | interrupts on cores 1-3 | interrupts on core 5 |
|---|---|---|---|---|---|
| manual | 12.4 | 14.7 | | 0 | 0 |
| coreward | 12.4 | 14.7 | 1.01 | 0 | 0 |
| fast-audit | 12.8 | 16.7 | 8.92 | 0 | 0 |
| cache | 12.3 | 17.0 | 1.05 | 0 | 0 |
| cache-fast | 13.0 | 15.5 | 9.00 | 0 | timer tick (LOC) 5,926 |
| manual (again) | 12.3 | 14.7 | | 3 each of IWI, LOC, MCP | timer tick (LOC) 59,756 |

**What the numbers say:**

- **The thread cannot tell the daemon is there.** Its p99.9 stayed at 12.3 to 13.0 µs in every
  arm. The worst single wake out of about 58,000 moved by up to 2.3 µs, and not in a consistent
  direction: in the run before the fix, the `cache` arm's worst was 1.2 µs *lower* than with the
  daemon stopped.
- **coreward stays off the shielded cores.** Its threads ran only on cores 6-13, at normal
  priority, and no interrupt reached a shielded core because of it.
- **The cost is the check rate.** About 1 % of one housekeeping core at the default 2 s, about
  9 % at 0.2 s. Reserving cache ways adds almost nothing.
- **Core 5's timer tick is not coreward's.** `nohz_full` stops the tick on a core running one
  task; it came back during `cache-fast` and stayed on in the last arm, with the daemon stopped.
  In the run before the fix it was on throughout, `manual` included.

**The fix this bench found.** Reading a cache register that belongs to another core makes that
core run the read. coreward 8a3693b read every core's cache registers on every check, so with
cache ways reserved the busy core took one interrupt (`CAL`) per check: 29 in `cache` and 269 in
`cache-fast`. Idle cores are woken without a counted interrupt, which is why a first run with no
busy core showed only 7, on the probe's core. coreward now reads each core's cache class only on a mode switch
and the shared cache masks through a housekeeping core; the run above has no `CAL` on any
shielded core. Both runs:
[`overhead/`](results/i5-13500e-2026-12-10/overhead/report.md) and
[`overhead-before-fix/`](results/i5-13500e-2026-12-10/overhead-before-fix/report.md).

## Checked on the hardware

Beyond timing, each of coreward's jobs was checked on the same host, with its own commands and
the kernel's files as evidence.

| What | How | Result |
|---|---|---|
| Threads placed as they are named | 200 short-lived threads, named 10 ms apart | All placed; median 0.41 ms and p99 0.63 ms after naming |
| Interrupts routed away | A camera streaming over a network card whose interrupts were spread over every core | The card's interrupts on shielded cores went from about 300,000 per 5 minutes to none |
| Interrupts given back | One of the card's interrupts moved by hand to core 7; a mode routed the card to cores 6-13; then that mode was left | Back on core 7, and firing there (`effective_affinity_list`) |
| Cache ways reserved | A mode giving core 2 two of the 12 ways | Class 0 and the iGPU went from `0xfff` to `0x3ff`, core 2 joined class 1 (`0xc00`) |
| Cache given back | Then `released` | All 6 way masks, the iGPU mask and the class of each of the 14 cores read exactly as before the mode |
| Capability report | Daemon restarted | Five `capability` lines, all present: process events, `PREEMPT_RT`, cgroup v2, interrupt reporting, Intel L3 allocation with an iGPU |

The registers were read with `/dev/cpu/<n>/msr` before the mode, in it and after it (2026-12-12).
Class 1's mask already read `0xc00` before the check; coreward found it so, never wrote it, and
left it as it was.

The test suite (pytest, without root or special hardware) covers what this host cannot show: the
cache refused when resctrl is mounted or the CPU is not Intel, each way a register read can fail
(no `msr` module, no permission, a register the CPU lacks), and the held state surviving a
restart through `status.json`.

## Limits

- **One host, already tuned.** Isolated cores, `nohz_full` and a real-time kernel are the best
  case. On a host without `isolcpus`, other threads can still land on a shielded core.
- **No interrupt traffic.** Interrupt routing made no difference here because no device was busy.
  In separate tests on the same host, with a camera streaming data over the ConnectX card,
  routing took the card's interrupts on the shielded cores from about 300,000 per 5 minutes to
  none.
- **Cache partitioning was not measured for its benefit.** `bench.toml` reserves no cache ways;
  the cost bench reserved some only to measure what holding them costs.
- **One thread, one config.** The cost was measured with one placed thread. How it grows with
  many threads, or with threads that rename often, is not measured yet.
- **The probe is Python.** Its median of 4 to 9 µs includes the interpreter; a C probe would sit
  lower, but the differences between modes are hundreds to thousands of times larger.
- **`idle` is the least repeatable.** Its unplaced median was 8.8 µs in one round and 34.8 µs in
  the other: idle cores sleep more or less deeply, and waking takes time. coreward does not
  manage sleep states; a host that needs short wake-ups from idle can hold them off with
  `/dev/cpu_dma_latency`.

## Run it yourself

The host under test needs Python 3.11 or newer and coreward installed; nothing else. Adapt
[`bench/bench.toml`](../bench/bench.toml) to the host (its comments say what to change), then:

```
sudo python3 bench/run.py --scenario intruder --performance      # about 4.5 minutes
sudo python3 bench/overhead.py --cache-ways 12 --busy-core 5 --performance   # about 6 minutes
```

For `overhead.py`, `--cache-ways` is the number of ways in the host's L3 (0 leaves out the cache
arms) and `--busy-core` a shielded core other than the probe's. `--irq-core 13` adds an arm that
routes `bench.toml`'s interrupt rule to core 13 alone, and makes every arm record where those
interrupts fired and what they cost the cores that took them. It makes no traffic of its own:
run it while the device is in use. It refuses to start while the device fires fewer than 100
interrupts a second (`--min-irq-rate`), since a network card fires a few with no traffic at all.

`run.py` stops `coreward.service` if it is running (it must be in `released`), runs its own
daemon with `bench.toml`, and on every exit, including Ctrl-C, switches back to `released` and
starts the service again. Results go to `bench/results/<host>-<time>-<scenario>/`. On a machine
with matplotlib (`pip install -e '.[bench]'`):

```
python3 bench/report.py --summary summary.svg bench/results/<folder> ...
```
