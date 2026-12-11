# coreward bench

The measurements behind coreward's published results, so anyone can run them again on their own
machine. The bench is not part of the tool: `install.sh` does not install it, and coreward does
not need it. What it found is in [`docs/results.md`](../docs/results.md).

## Two experiments

| Script | Question | How |
|---|---|---|
| `run.py` | What does coreward do for a timing-critical thread? | One probe thread runs throughout while coreward switches its placement every 60 s: `released` (Linux decides), `pinned` (its own core at normal priority, what `taskset` gives), `coreward` (the same core at fifo 70, interrupts kept away), `released` again |
| `overhead.py` | What does coreward itself cost? | The probe is placed by hand and never moves; only the daemon changes per arm: stopped, auditing every 2 s, every 0.2 s, and with `--cache-ways`, the same with cache ways reserved |

`run.py` makes its own load, chosen with `--scenario`:

| Scenario | Load |
|---|---|
| `idle` | Nothing beyond the host's usual services |
| `busy` | A busy loop on every housekeeping core but one, and a process copying 64 MiB back and forth on the last to churn the shared cache |
| `intruder` | `busy`, plus a busy loop on the probe's own core: what a forgotten script does |

## The files

| File | Role |
|---|---|
| `probe.py` | The test subject: a thread named `bench:probe` that wakes every 1 ms on an absolute deadline (`clock_nanosleep`) and records how late each wake was, into `samples.bin` |
| `bench.toml` | A coreward config with the bench's modes, `pinned` and `coreward`. Edit it for your host (below) |
| `run.py` | Experiment 1. Also holds what both experiments share: stopping and restarting `coreward.service`, the temporary daemon, the load |
| `overhead.py` | Experiment 2; one fresh daemon per arm, since the audit interval and the cache are host settings |
| `collect.py` | Before and after each arm, a snapshot of what the kernel reports: each thread's switches, migrations and run and wait time, interrupts per core, coreward's own CPU. The difference is what the arm did |
| `report.py` | Turns results folders into `report.md`, `timeline.svg` and, with `--summary`, one chart across runs. Needs matplotlib, so it runs where the reports are made, not on the host under test |

## A run, step by step

```
sudo python3 bench/run.py --scenario busy --performance
  stop coreward.service
  start a temporary coreward daemon with bench.toml
  start probe.py and the load
  for each arm (released, pinned, coreward, released):
      switch mode, snapshot, wait 60 s, snapshot
  write bench/results/<host>-<time>-busy/
  on every exit, Ctrl-C included: switch to released, stop the temporary
  daemon, start coreward.service again
```

A results folder holds `samples.bin` (every wake), `arms.json` (per arm: lateness percentiles
and counters), `run.json` (host, settings, probe summary), `timeline.json` and the daemon's log.

## Run it yourself

The host under test needs Python 3.11 or newer and coreward installed; nothing else. Edit
`bench.toml` for the host: `shielded`, `housekeeping`, the probe's `cpu` (a shielded core nothing
else uses) and the network card's pattern (the last column of `/proc/interrupts`). Then check it
and run:

```
coreward check --config bench/bench.toml
sudo python3 bench/run.py --scenario intruder --performance      # about 4.5 minutes
sudo python3 bench/overhead.py --cache-ways 12 --busy-core 5 --performance   # about 6 minutes
```

`--performance` holds the CPU governor at `performance` for the run. For `overhead.py`,
`--cache-ways` is the number of ways in the host's L3 (0 leaves out the cache arms) and
`--busy-core` a shielded core other than the probe's, kept busy at fifo as a spinning thread
would be. To try the scripts without root, `run.py --no-switch` and `overhead.py --dry-run` run
the probe and the load but start no daemon and place nothing.

`run.py` needs coreward in `released` if the service is running. Reports, on a machine with
matplotlib (`pip install -e '.[bench]'`):

```
python3 bench/report.py --summary summary.svg bench/results/<folder> ...
```
