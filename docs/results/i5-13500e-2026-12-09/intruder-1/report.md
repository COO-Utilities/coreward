# 14-core i5-13500E, intruder

- Host 14-core i5-13500E: 13th Gen Intel(R) Core(TM) i5-13500E, kernel 7.0.0-38-realtime, isolated cores 0-5, governor powersave (performance during the run)
- coreward program 80b137be02e3ba51, config 09235ff49a1189ff
- Probe `bench:probe` every 1000 µs, its rules on core 4; 60 s per arm, the first 1 s after each switch left out
- Load: spin 6, spin 7, spin 8, spin 9, spin 10, spin 11, spin 12, stream 13, spin 4; interrupts counted on core 4

| arm | wakes | missed | p50 µs | p99 µs | p99.9 µs | worst µs | waited ms | preempted | migrations | interrupts | slack after switch ns | switch ms | coreward CPU % |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| released | 58195 | 349 | 10.0 | 13.6 | 2851.0 | 9861.7 | 744.722 | 10 | 6 | CAL 2 | 1 | 454 | 1.092 |
| pinned | 58410 | 0 | 9.0 | 13.8 | 839.0 | 841.1 | 576.954 | 0 | 0 | CAL 58908, IWI 507, LOC 60120 | 1 | 585 | 1.229 |
| coreward | 58398 | 0 | 4.0 | 5.9 | 6.9 | 11.2 | 0.0 | 0 | 0 | CAL 4, RES 59399 | 0 | 600 | 1.212 |
| released (again) | 58171 | 223 | 6.8 | 13.4 | 2840.8 | 3850.5 | 485.591 | 6 | 7 | CAL 3, IWI 1, LOC 1, MCP 1, TLB 1 | 50000 | 602 | 1.145 |
