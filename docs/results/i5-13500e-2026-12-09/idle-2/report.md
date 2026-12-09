# 14-core i5-13500E, idle

- Host 14-core i5-13500E: 13th Gen Intel(R) Core(TM) i5-13500E, kernel 7.0.0-38-realtime, isolated cores 0-5, governor powersave (performance during the run)
- coreward program 80b137be02e3ba51, config 09235ff49a1189ff
- Probe `bench:probe` every 1000 µs, its rules on core 4; 60 s per arm, the first 1 s after each switch left out
- Load: none; interrupts counted on core 4

| arm | wakes | missed | p50 µs | p99 µs | p99.9 µs | worst µs | waited ms | preempted | migrations | interrupts | slack after switch ns | switch ms | coreward CPU % |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| released | 58608 | 0 | 34.8 | 37.0 | 38.4 | 349.0 | 0.336 | 1 | 59608 | 0 | 1 | 392 | 0.973 |
| pinned | 58706 | 0 | 14.1 | 25.1 | 28.3 | 84.7 | 110.565 | 0 | 0 | IWI 1, LOC 52667, RES 21 | 1 | 292 | 1.022 |
| coreward | 58705 | 0 | 9.7 | 13.7 | 15.0 | 21.6 | 0.0 | 0 | 0 | LOC 53283, RES 7 | 0 | 294 | 1.022 |
| released (again) | 58705 | 0 | 34.6 | 36.8 | 38.6 | 62.2 | 0.012 | 0 | 59705 | CAL 2, TLB 2 | 50000 | 293 | 0.971 |
