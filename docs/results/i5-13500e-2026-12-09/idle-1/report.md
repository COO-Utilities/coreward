# 14-core i5-13500E, idle

- Host 14-core i5-13500E: 13th Gen Intel(R) Core(TM) i5-13500E, kernel 7.0.0-38-realtime, isolated cores 0-5, governor powersave (performance during the run)
- coreward program 80b137be02e3ba51, config 09235ff49a1189ff
- Probe `bench:probe` every 1000 µs, its rules on core 4; 60 s per arm, the first 1 s after each switch left out
- Load: none; interrupts counted on core 4

| arm | wakes | missed | p50 µs | p99 µs | p99.9 µs | worst µs | waited ms | preempted | migrations | interrupts | slack after switch ns | switch ms | coreward CPU % |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| released | 58608 | 0 | 8.8 | 15.0 | 30.7 | 110.6 | 0.049 | 5 | 59608 | IWI 1, LOC 1, MCP 1 | 1 | 392 | 0.973 |
| pinned | 58706 | 0 | 13.4 | 15.1 | 19.0 | 89.0 | 114.798 | 0 | 0 | LOC 55062, RES 3 | 1 | 293 | 1.022 |
| coreward | 58706 | 0 | 9.0 | 10.8 | 13.6 | 24.2 | 0.0 | 0 | 0 | LOC 53410, RES 4 | 0 | 292 | 1.022 |
| released (again) | 58707 | 0 | 8.8 | 14.2 | 30.5 | 52.4 | 0.071 | 5 | 59707 | CAL 2, TLB 2 | 50000 | 292 | 0.988 |
