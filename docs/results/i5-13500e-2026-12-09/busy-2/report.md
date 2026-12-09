# 14-core i5-13500E, busy

- Host 14-core i5-13500E: 13th Gen Intel(R) Core(TM) i5-13500E, kernel 7.0.0-38-realtime, isolated cores 0-5, governor powersave (performance during the run)
- coreward program 80b137be02e3ba51, config 09235ff49a1189ff
- Probe `bench:probe` every 1000 µs, its rules on core 4; 60 s per arm, the first 1 s after each switch left out
- Load: spin 6, spin 7, spin 8, spin 9, spin 10, spin 11, spin 12, stream 13; interrupts counted on core 4

| arm | wakes | missed | p50 µs | p99 µs | p99.9 µs | worst µs | waited ms | preempted | migrations | interrupts | slack after switch ns | switch ms | coreward CPU % |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| released | 58174 | 260 | 9.1 | 13.0 | 2822.2 | 2834.7 | 595.598 | 1 | 8 | IWI 1, LOC 1, MCP 1 | 1 | 566 | 1.11 |
| pinned | 58391 | 0 | 14.0 | 17.0 | 22.3 | 57.4 | 0.0 | 0 | 0 | RES 1 | 1 | 608 | 1.145 |
| coreward | 58401 | 0 | 8.4 | 10.3 | 11.7 | 21.7 | 0.0 | 0 | 0 | 0 | 0 | 597 | 1.162 |
| released (again) | 58052 | 359 | 10.1 | 14.0 | 2832.4 | 2843.2 | 747.01 | 3 | 14 | CAL 1, TLB 2 | 50000 | 587 | 1.077 |
