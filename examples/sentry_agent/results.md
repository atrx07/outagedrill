# Sentry × OutageDrill — drill results

Mode: mock / no DSN (tracing no-op, local span log)

| Drill | Variant | Result | Exit | Requests | Statuses | Duration | Gap after req 1 | Fallback | Tokens (in/out) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| rate-limit-429 | naive | FAIL | 1 | 1 | 429 | 0.17s | — | no | 0/0 |
| rate-limit-429 | hardened | PASS | 0 | 2 | 429 → 200 | 1.31s | 1.00s | no | 28/7 |
| stream-cut | naive | FAIL | 0 | 1 | 200 | 0.27s | — | no | 0/0 |
| stream-cut | hardened | PASS | 0 | 2 | 200 → 200 | 0.29s | 0.10s | no | 0/0 |
| corrupt-tool-call | naive | FAIL | 1 | 1 | 200 | 0.19s | — | no | 105/3 |
| corrupt-tool-call | hardened | PASS | 0 | 2 | 200 → 200 | 0.27s | 0.10s | no | 210/10 |
| failover-503 | naive | FAIL | 1 | 1 | 503 | 0.17s | — | no | 0/0 |
| failover-503 | hardened | PASS | 0 | 2 | 503 → 200 | 0.27s | 0.10s | yes | 29/7 |

Naive passed 0/4 · hardened passed 4/4.
