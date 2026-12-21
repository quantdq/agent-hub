# Approved Operational Baseline

适用角色：`coordinator`、`code`
标签：`ops`, `baseline`

- All external side-effects must carry a stable `idempotency_key`.
- When an external action outcome cannot be verified after a crash or timeout, transition to `review` instead of blindly retrying.
