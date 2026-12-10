# 14-core i5-13500E, overhead-idle

- Host 14-core i5-13500E: 13th Gen Intel(R) Core(TM) i5-13500E, kernel 7.0.0-38-realtime, isolated cores 0-5, governor powersave (performance during the run)
- coreward program 80b137be02e3ba51 (main at 8a3693b, before the cache audit fix), config 09235ff49a1189ff
- Probe `bench:probe` every 1000 µs, its rules on core 4; 60 s per arm, the first 1 s after each switch left out
- Load: a real-time spinner keeping shielded core 5 100% busy; interrupts counted on core 4

| arm | wakes | missed | p50 µs | p99 µs | p99.9 µs | worst µs | waited ms | preempted | migrations | interrupts | slack after switch ns | switch ms | coreward CPU % |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| manual | 59000 | 0 | 9.0 | 9.3 | 9.8 | 12.8 | 0.0 | 0 | 0 | IWI 1, LOC 55842, MCP 1 |  |  |  |
| coreward | 58558 | 0 | 9.0 | 9.3 | 9.8 | 12.6 | 0.0 | 0 | 0 | LOC 54742, RES 1 |  | 289 | 1.024 |
| fast-audit | 58317 | 0 | 9.0 | 9.3 | 9.8 | 11.7 | 0.0 | 0 | 0 | LOC 52613, RES 8 |  | 239 | 8.986 |
| cache | 58416 | 0 | 9.0 | 9.3 | 9.8 | 11.6 | 0.001 | 0 | 0 | LOC 52111, RES 1 |  | 190 | 1.06 |
| cache-fast | 58315 | 0 | 9.0 | 9.3 | 9.7 | 14.3 | 0.0 | 0 | 0 | CAL 4, LOC 51184, RES 4 |  | 239 | 9.306 |
| manual (again) | 58756 | 0 | 9.0 | 9.2 | 9.8 | 11.7 | 0.0 | 0 | 0 | LOC 55548, RES 4 |  |  |  |

| arm | daemon | audit every s | cache | expected audits | coreward CPU % | interrupts on idle shielded cores | interrupts on the busy shielded core |
|---|---|---|---|---|---|---|---|
| manual | stopped |  | no | 0 |  | 1-3: IWI 3, LOC 3, MCP 3 | 5: LOC 16159 |
| coreward | running | 2 | no | 29 | 1.024 | 1-3: 0 | 5: LOC 59558 |
| fast-audit | running | 0.2 | no | 296 | 8.986 | 1-3: 0 | 5: LOC 59317 |
| cache | running | 2 | yes | 29 | 1.06 | 1-3: 0 | 5: CAL 29, LOC 59416 |
| cache-fast | running | 0.2 | yes | 296 | 9.306 | 1-3: 0 | 5: CAL 269, LOC 59315 |
| manual (again) | stopped |  | no | 0 |  | 1-3: 0 | 5: LOC 59756 |
