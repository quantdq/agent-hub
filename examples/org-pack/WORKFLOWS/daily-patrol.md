---
id: daily-patrol
version: "2026.12.21"
trigger: 'cron("10 8-23/3 * * *")'
executor_type: patrol_worker
script: patrol_example.py
next:
  - ga-triage
  - done
red_line_approval: false
timeout_sec: 120
max_retries: 2
concurrency: 1
---
# Workflow: Daily Patrol (daily-patrol)

Run deterministic `SCRIPTS/patrol_example.py` on read-only ticket snapshots.
- When no open items exist, finish with `next: "done"` (0 LLM tokens).
- When open items exist, derive `ga-triage` atomically.
