# 14-core i5-13500E, intruder

- Host 14-core i5-13500E: 13th Gen Intel(R) Core(TM) i5-13500E, kernel 7.0.0-38-realtime, isolated cores 0-5, governor powersave (performance during the run)
- coreward program 80b137be02e3ba51, config 09235ff49a1189ff
- Probe `bench:probe` every 1000 µs, its rules on core 4; 60 s per arm, the first 1 s after each switch left out
- Load: spin 6, spin 7, spin 8, spin 9, spin 10, spin 11, spin 12, stream 13, spin 4; interrupts counted on core 4

| arm | wakes | missed | p50 µs | p99 µs | p99.9 µs | worst µs | waited ms | preempted | migrations | interrupts | slack after switch ns | switch ms | coreward CPU % |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| released | 58092 | 359 | 9.6 | 14.8 | 2444.5 | 3451.3 | 594.43 | 0 | 7 | 0 | 1 | 549 | 1.127 |
| pinned | 58396 | 0 | 10.2 | 14.0 | 432.5 | 434.8 | 296.022 | 0 | 0 | CAL 59113, IWI 283, LOC 59822, MCP 1 | 1 | 600 | 1.145 |
| coreward | 58392 | 0 | 4.6 | 6.5 | 7.6 | 14.0 | 0.0 | 0 | 0 | RES 59392 | 0 | 603 | 1.145 |
| released (again) | 58120 | 276 | 7.7 | 14.1 | 2436.1 | 3437.4 | 477.959 | 0 | 6 | CAL 1, TLB 1 | 50000 | 603 | 1.078 |
