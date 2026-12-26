# Sentry × OutageDrill — live traced drill results

Run 2026-12-26 evening IST · Sentry org `atrx07` (US), project `outagedrill`, sentry-sdk 3.1.0.
Mode: live Sentry traces (DSN set via environment only; not recorded here).
Each run sent one envelope to Sentry ingest; HTTP status recorded per run below.
Durations include SDK flush/network time, so they run ~0.8–1s above the mock table in `results.md`.

| Drill | Variant | Result | Exit | Requests | Statuses | Duration | Gap after req 1 | Fallback | Tokens (in/out) | Spans | Ingest | Conversation ID |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| rate-limit-429 | naive | FAIL | 1 | 1 | 429 | 1.13s | — | no | 0/0 | 2 | HTTP 200 | `rate-limit-429-naive-ba7e744e` |
| rate-limit-429 | hardened | PASS | 0 | 2 | 429 → 200 | 1.99s | 1.00s | no | 28/7 | 3 | HTTP 200 | `rate-limit-429-hardened-8bfd3f9e` |
| stream-cut | naive | FAIL | 0 | 1 | 200 | 1.19s | — | no | 0/0 | 2 | HTTP 200 | `stream-cut-naive-5cccd190` |
| stream-cut | hardened | PASS | 0 | 2 | 200 → 200 | 1.11s | 0.10s | no | 0/0 | 3 | HTTP 200 | `stream-cut-hardened-1636470e` |
| corrupt-tool-call | naive | FAIL | 1 | 1 | 200 | 1.02s | — | no | 105/3 | 3 | HTTP 200 | `corrupt-tool-call-naive-b107105a` |
| corrupt-tool-call | hardened | PASS | 0 | 2 | 200 → 200 | 0.92s | 0.10s | no | 210/10 | 4 | HTTP 200 | `corrupt-tool-call-hardened-636b2b12` |
| failover-503 | naive | FAIL | 1 | 1 | 503 | 1.27s | — | no | 0/0 | 2 | HTTP 200 | `failover-503-naive-34761e28` |
| failover-503 | hardened | PASS | 0 | 2 | 503 → 200 | 1.12s | 0.10s | yes | 29/7 | 3 | HTTP 200 | `failover-503-hardened-33972a7c` |

Naive passed 0/4 · hardened passed 4/4. All 8 envelopes accepted by Sentry ingest (HTTP 200).
Streamed runs report 0/0 tokens: mock stream payloads carry no usage.
