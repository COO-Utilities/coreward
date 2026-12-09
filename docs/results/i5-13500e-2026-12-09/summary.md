| scenario | round | mode | median µs | p99.9 µs | worst µs | periods missed | waiting ms per s |
|---|---|---|---|---|---|---|---|
| idle | 1 | released | 8.8 | 30.7 | 110.6 | 0 | 0.00 |
| idle | 1 | pinned | 13.4 | 19.0 | 89.0 | 0 | 1.92 |
| idle | 1 | coreward | 9.0 | 13.6 | 24.2 | 0 | 0.00 |
| idle | 2 | released | 34.8 | 38.4 | 349.0 | 0 | 0.01 |
| idle | 2 | pinned | 14.1 | 28.3 | 84.7 | 0 | 1.85 |
| idle | 2 | coreward | 9.7 | 15.0 | 21.6 | 0 | 0.00 |
| busy | 1 | released | 9.9 | 2792.5 | 19808.6 | 359 | 12.05 |
| busy | 1 | pinned | 14.2 | 22.1 | 44.0 | 0 | 0.00 |
| busy | 1 | coreward | 8.5 | 11.6 | 21.6 | 0 | 0.00 |
| busy | 2 | released | 9.1 | 2822.2 | 2834.7 | 260 | 10.02 |
| busy | 2 | pinned | 14.0 | 22.3 | 57.4 | 0 | 0.00 |
| busy | 2 | coreward | 8.4 | 11.7 | 21.7 | 0 | 0.00 |
| intruder | 1 | released | 10.0 | 2851.0 | 9861.7 | 349 | 12.51 |
| intruder | 1 | pinned | 9.0 | 839.0 | 841.1 | 0 | 9.71 |
| intruder | 1 | coreward | 4.0 | 6.9 | 11.2 | 0 | 0.00 |
| intruder | 2 | released | 9.6 | 2444.5 | 3451.3 | 359 | 10.00 |
| intruder | 2 | pinned | 10.2 | 432.5 | 434.8 | 0 | 4.98 |
| intruder | 2 | coreward | 4.6 | 7.6 | 14.0 | 0 | 0.00 |
