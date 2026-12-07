"""End to end on this machine, without privilege: the daemon places our own threads by name.

Real kernel events, /proc and system calls; normal priority only, since real-time needs root.
Runs with the other tests; select it alone with -m integration.
"""

import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coreward.config import format_cpus
from coreward.daemon import LOG, Daemon
from coreward.system import LiveSystem, ProcessEvents

pytestmark = pytest.mark.integration

THREADS = 100
LIFETIME_S = 0.3  # longer than an audit here, which events wait behind
GAP_S = 0.01  # between threads, as a program creating workers might


def config(path: Path, core: int, others: list[int]) -> Path:
    """Write a host config that shields one core and places cwtest:* threads on it."""
    path.write_text(
        f"""schema_version = 1
[host]
name = "integration"
default_mode = "test"
shielded = "{core}"
housekeeping = "{format_cpus(others)}"
audit_interval_s = 2.0
[modes.test]
description = "place cwtest threads"
[[modes.test.thread]]
name = "cwtest:*"
cpu = {core}
policy = "other"
priority = 0
""",
        encoding="utf-8",
    )
    return path


# Run in another process, as a camera would: name a thread, live briefly, report its cores
WORKERS = f"""
import ctypes, json, os, threading, time
seen = []
# Python passes thread names to the kernel only from 3.14, so name them directly (PR_SET_NAME)
set_name = lambda name: ctypes.CDLL(None).prctl(15, name.encode(), 0, 0, 0)
def work(index):
    set_name(f"cwtest:{{index}}")
    time.sleep({LIFETIME_S})
    seen.append(sorted(os.sched_getaffinity(0)))
threads = []
for index in range({THREADS}):
    threads.append(threading.Thread(target=work, args=(index,)))
    threads[-1].start()
    time.sleep({GAP_S})
for thread in threads:
    thread.join()
print(json.dumps(seen))
"""


def test_short_lived_named_threads_are_all_placed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cores = sorted(os.sched_getaffinity(0) - {0})
    if len(cores) < 2:
        pytest.skip("needs three cores")
    caplog.set_level(logging.INFO, logger=LOG.name)
    daemon = Daemon(config(tmp_path / "coreward.toml", cores[-1], cores[:-1]), LiveSystem())
    with ProcessEvents() as events:
        daemon.start()
        with subprocess.Popen([sys.executable, "-c", WORKERS], stdout=subprocess.PIPE) as workers:
            deadline = time.monotonic() + 10
            while workers.poll() is None and time.monotonic() < deadline:
                daemon.tick(events)
            output, _ = workers.communicate()

    assert json.loads(output) == [[cores[-1]]] * THREADS
    latencies = sorted(
        float(message.rsplit(" in ", 1)[1].removesuffix(" ms"))
        for message in caplog.messages
        if message.startswith("[placed] cwtest:") and " in " in message
    )
    assert len(latencies) == THREADS
    median, p99, worst = latencies[THREADS // 2], latencies[int(THREADS * 0.99) - 1], latencies[-1]
    print(f"placement ms: median {median:.3f}, p99 {p99:.3f}, max {worst:.3f}")
