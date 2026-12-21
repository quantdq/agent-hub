#!/usr/bin/env python3
"""Example deterministic patrol script: reads JSON snapshot from stdin, emits unified JSON."""
import json
import sys


def main() -> int:
    raw = sys.stdin.read().strip()
    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        print(json.dumps({"status": "error", "next": "done", "result": {"error": str(exc)}}))
        return 1

    tickets = payload.get("open_tickets") or []
    if not isinstance(tickets, list):
        print(json.dumps({"status": "error", "next": "done", "result": {"error": "open_tickets must be list"}}))
        return 1

    if not tickets:
        out = {"status": "ok", "next": "done", "result": {"summary": "No open tickets", "count": 0}}
    else:
        out = {
            "status": "ok",
            "next": "ga-triage",
            "result": {"summary": f"Found {len(tickets)} open tickets", "count": len(tickets), "open_tickets": tickets[:20]},
        }
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
