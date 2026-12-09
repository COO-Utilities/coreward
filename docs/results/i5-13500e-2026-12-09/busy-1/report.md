# 14-core i5-13500E, busy

- Host 14-core i5-13500E: 13th Gen Intel(R) Core(TM) i5-13500E, kernel 7.0.0-38-realtime, isolated cores 0-5, governor powersave (performance during the run)
- coreward program 80b137be02e3ba51, config 09235ff49a1189ff
- Probe `bench:probe` every 1000 µs, its rules on core 4; 60 s per arm, the first 1 s after each switch left out
- Load: spin 6, spin 7, spin 8, spin 9, spin 10, spin 11, spin 12, stream 13; interrupts counted on core 4

| arm | wakes | missed | p50 µs | p99 µs | p99.9 µs | worst µs | waited ms | preempted | migrations | interrupts | slack after switch ns | switch ms | coreward CPU % |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| released | 58071 | 359 | 9.9 | 13.4 | 2792.5 | 19808.6 | 716.175 | 1 | 11 | 0 | 1 | 567 | 1.06 |
| pinned | 58405 | 0 | 14.2 | 17.6 | 22.1 | 44.0 | 0.0 | 0 | 0 | CAL 6, RES 2 | 1 | 594 | 1.279 |
| coreward | 58400 | 0 | 8.5 | 10.6 | 11.6 | 21.6 | 0.011 | 0 | 0 | CAL 4, IWI 1, LOC 1, MCP 1, RES 2 | 0 | 598 | 1.246 |
| released (again) | 58164 | 238 | 6.9 | 14.1 | 2782.0 | 5804.4 | 506.302 | 2 | 7 | CAL 5, TLB 2 | 50000 | 597 | 1.162 |
