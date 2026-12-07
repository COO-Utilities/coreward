# coreward

Keeps timing-critical threads on shielded CPU cores with a fixed real-time priority, routes
interrupts away from those cores, and gives each placed core its own share of L3 cache. A host
has named modes; exactly one is active.

Standalone: no dependency on any instrument. An instrument installs its host config to
`/etc/coreward/coreward.toml` and names its threads to match. HISPEC is the first user.

Status: complete and packaged; tested unprivileged on hispecfei. Root runs on hardware are next.

## How it works

- One daemon, `coreward run`, as a systemd unit: root, limited to `CAP_SYS_NICE` and
  `CAP_SYS_RAWIO`, on housekeeping cores.
- It hears thread renames from the kernel, pins matching threads with their policy and priority,
  routes interrupts, programs L3 cache classes through MSRs, and audits all of it every few
  seconds, reapplying anything that drifted.
- Threads a mode no longer covers get back the core and priority they had before; interrupts
  go to the housekeeping cores.
- `coreward mode <name>` switches modes by writing `/run/coreward/active` (operator group);
  the daemon applies it. A reboot returns to `default_mode`; `released` undoes everything.

## Commands

| Command | Effect |
|---|---|
| `coreward check` | Validate the config offline, without root |
| `coreward mode [<name>] [--force]` | Switch mode and wait for the daemon to apply it, or print the active one |
| `coreward status` | Active mode and, for everything it covers, what is in place |
| `coreward verify [--strict]` | Exit 5 on errors or mismatches; `--strict` adds warnings |
| `coreward run [--debug]` | The daemon; systemd runs it |

Every command takes `--config` and `--json` and never prompts. Exit codes: 0 ok, 1 invalid,
2 refused (a protected thread is alive), 3 mode applied with errors, 4 other error, 5 host does
not match.

## Errors and warnings

An error means the active mode is not in effect for an item and coreward cannot fix it; a person
must act. A warning means something unexpected that coreward fixed or that may be fine (drift, a
`required` thread not running). Problems are logged once when they appear and once when they
clear, as `<level> [<code>] <item>: <detail>`, and listed in `/run/coreward/status.json`. Under
systemd each line carries its priority, so `journalctl -u coreward -p warning` filters by level.
The full case list is in the [design document](docs/coreward-design-and-requirements.docx),
Section 10.

## Config

See `example.toml`. `[host]` says what the machine is; each `[modes.<name>]` says how it is
used:

- `[[modes.<name>.thread]]`: `name` glob (at most 15 bytes with a `unit`; kernel threads, which
  have no unit, show up to 63), optional `unit`, optional `cpu`
  (omit to set priority only), `policy` (`fifo`, `rr`, `other`), `priority`, `protect`
  (refuse mode switches while alive), `required` (should always exist; warn when missing).
- `[[modes.<name>.irq]]`: `name` (an alias from `[host.interrupts]`, or a glob) and `cpus`.
- `cache_ways = { <core> = <ways> }`: each core gets a contiguous run from the top way down;
  class 0 and the iGPU keep the rest.

## Step-0 findings

Prototypes written before coreward measured, in short:

- Python places a renamed thread in p99 206 us on hispecfei (target: 1 ms); none missed.
- Subscribing to kernel process events needs no capability on Linux 6.6+.
- hispecfei's Archon NIC interrupts fire on shielded cores; they can be moved, and its queue
  count belongs in the host's network config.
- The CPU has no CAT flags; cache is programmed through MSRs (`0xC90+n`, `0xC8F`, `0x18B0`),
  with at least 16 classes and 12 ways, none set after a reboot.

## Install

Needs Python 3.11 or newer and nothing else. As root, from this directory:

```
sudo ./install.sh <operator group>          # HISPEC: hispec-ops
sudo install -m 0644 <host config> /etc/coreward/coreward.toml
coreward check
sudo systemctl enable --now coreward
```

`install.sh` installs the command as one file, `/usr/local/bin/coreward` (a Python zipapp, run in
isolated mode), the unit `coreward.service`, and a drop-in giving the operator group write access
to `/run/coreward`, so its members can run `coreward mode`. Shielded cores must already be
isolated by boot parameters. To remove it:

```
sudo systemctl disable --now coreward
sudo rm -r /usr/local/bin/coreward /etc/systemd/system/coreward.service{,.d} /etc/coreward /run/coreward
sudo systemctl daemon-reload
```

## Development

```
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/pylint src tests && .venv/bin/ruff check src tests && .venv/bin/mypy --strict src
.venv/bin/coreward check --config example.toml
```

| Path | Contents |
|---|---|
| `src/coreward/config.py` | Load, validate and lay out the config; no system access |
| `src/coreward/system.py` | Read and change the system: threads, interrupts, cache, events |
| `src/coreward/plan.py` | Decide what to change for a mode: placement, drift, release; no I/O |
| `src/coreward/daemon.py` | The loop: events, audits, mode requests, logging, `status.json` |
| `src/coreward/cli.py` | The command line |
| `tests/` | pytest; `test_integration.py` places real threads end to end, without root |
| `example.toml` | A complete example host config |
| `docs/` | Design and requirements document |
| `coreward.service`, `install.sh` | The systemd unit (root limited to two capabilities, sandboxed) and its installer |
