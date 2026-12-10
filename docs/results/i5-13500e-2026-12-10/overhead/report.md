# 14-core i5-13500E, overhead-idle

- Host 14-core i5-13500E: 13th Gen Intel(R) Core(TM) i5-13500E, kernel 7.0.0-38-realtime, isolated cores 0-5, governor powersave (performance during the run)
- coreward program 2655b289a8cb3ff9 (with the cache audit fix), config 09235ff49a1189ff
- Probe `bench:probe` every 1000 µs, its rules on core 4; 60 s per arm, the first 1 s after each switch left out
- Load: a real-time spinner keeping shielded core 5 100% busy; interrupts counted on core 4

| arm | wakes | missed | p50 µs | p99 µs | p99.9 µs | worst µs | waited ms | preempted | migrations | interrupts | slack after switch ns | switch ms | coreward CPU % |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| manual | 59000 | 0 | 9.2 | 11.2 | 12.4 | 14.7 | 0.0 | 0 | 1 | LOC 55008, RES 8 |  |  |  |
| coreward | 58506 | 0 | 9.2 | 11.3 | 12.4 | 14.7 | 0.0 | 0 | 0 | LOC 54624, RES 7 |  | 341 | 1.008 |
| fast-audit | 58316 | 0 | 9.2 | 11.7 | 12.8 | 16.7 | 0.0 | 0 | 0 | LOC 52179, RES 8 |  | 239 | 8.918 |
| cache | 58215 | 0 | 9.2 | 11.3 | 12.3 | 17.0 | 0.0 | 0 | 0 | LOC 53670, RES 3 |  | 240 | 1.047 |
| cache-fast | 58316 | 0 | 9.2 | 11.7 | 13.0 | 15.5 | 0.0 | 0 | 0 | LOC 51562, RES 7 |  | 240 | 9.003 |
| manual (again) | 58756 | 0 | 9.0 | 11.2 | 12.3 | 14.7 | 0.0 | 0 | 0 | IWI 1, LOC 55067, MCP 1, RES 5 |  |  |  |

| arm | daemon | audit every s | cache | expected audits | coreward CPU % | interrupts on idle shielded cores | interrupts on the busy shielded core |
|---|---|---|---|---|---|---|---|
| manual | stopped |  | no | 0 |  | 1-3: 0 | 5: 0 |
| coreward | running | 2 | no | 29 | 1.008 | 1-3: 0 | 5: 0 |
| fast-audit | running | 0.2 | no | 296 | 8.918 | 1-3: 0 | 5: 0 |
| cache | running | 2 | yes | 29 | 1.047 | 1-3: 0 | 5: 0 |
| cache-fast | running | 0.2 | yes | 296 | 9.003 | 1-3: 0 | 5: LOC 5926 |
| manual (again) | stopped |  | no | 0 |  | 1-3: IWI 3, LOC 3, MCP 3 | 5: LOC 59756 |
