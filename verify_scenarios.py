#!/usr/bin/env python3
"""
Agent-Hub Golden Verification Scenarios:
- Scenario A: Organizational Continuity (Cross-Vendor GA Hot-Swap)
- Scenario B: Dynamic Structural Evolution & Read-Only Checks/Balances
- Scenario C: Human-AI Hybrid Collaboration Loop
"""

import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import hub_server


def api_call(base_url: str, method: str, path: str, token: str = "", payload: dict | None = None) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def run_verification():
    tmp_db = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
    tmp_db.close()
    hub_server.DB_PATH = tmp_db.name
    owner_token = hub_server.init_db()

    server = ThreadingHTTPServer(("127.0.0.1", 0), hub_server.AgentHubHandler)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    time.sleep(0.2)

    try:
        print("\n=== SCENARIO A: Organizational Continuity (GA Hot-Swap) ===")
        code, ga_a = api_call(base_url, "POST", "/api/nodes", owner_token, {
            "node_id": "ga-vendor-a",
            "name": "Claude-GA-01",
            "node_type": "cli_agent",
            "role_title": "General Agent (Incumbent)",
            "rights": ["decide", "execute", "verify", "appoint"],
        })
        assert code == 201
        ga_a_token = ga_a["access_token"]
        print("[PASS] Appointed initial GA: ga-vendor-a")

        api_call(base_url, "POST", "/api/tickets", ga_a_token, {"ticket_id": "TKT-001", "title": "Migrate production ledger", "priority": "P1"})
        api_call(base_url, "POST", "/api/tickets", ga_a_token, {"ticket_id": "TKT-002", "title": "Audit external API keys", "priority": "P1"})
        code, _ = api_call(base_url, "POST", "/api/tickets/TKT-001/claim", ga_a_token, {})
        assert code == 200
        print("[PASS] ga-vendor-a claimed TKT-001 in-flight.")

        api_call(base_url, "POST", "/api/nodes/ga-vendor-a/status", owner_token, {"status": "frozen"})
        code, ga_b = api_call(base_url, "POST", "/api/nodes", owner_token, {
            "node_id": "ga-vendor-b",
            "name": "Gemini-GA-02",
            "node_type": "cli_agent",
            "role_title": "General Agent (Successor)",
            "rights": ["decide", "execute", "verify", "appoint"],
        })
        ga_b_token = ga_b["access_token"]

        code, _ = api_call(base_url, "POST", "/api/tickets/TKT-002/claim", ga_a_token, {})
        assert code == 401
        print("[PASS] Frozen ga-vendor-a access immediately revoked (HTTP 401).")

        code, _ = api_call(base_url, "POST", "/api/tickets/TKT-001/claim", ga_b_token, {})
        assert code == 200
        api_call(base_url, "POST", "/api/tickets/TKT-001/transition", ga_b_token, {
            "status": "done",
            "outcome_summary": "Ledger migrated safely after GA succession",
            "outcome_metric": "0 downtime",
        })
        print("[PASS] Successor ga-vendor-b took over in-flight TKT-001 and closed it.")

        print("\n=== SCENARIO B: Dynamic Structural Evolution & Checks/Balances ===")
        code, aud = api_call(base_url, "POST", "/api/nodes", ga_b_token, {
            "node_id": "auditor-ds",
            "name": "DeepSeek-Auditor",
            "node_type": "cloud_agent",
            "role_title": "Independent Read-Only Auditor",
            "rights": ["supervise"],
        })
        aud_token = aud["access_token"]
        api_call(base_url, "POST", "/api/relations", ga_b_token, {
            "source_node": "auditor-ds",
            "relation_type": "audits",
            "target_node": "ga-vendor-b",
        })

        code, _ = api_call(base_url, "POST", "/api/tickets", aud_token, {
            "ticket_id": "AUD-P0-1",
            "title": "Unencrypted backup endpoint detected",
            "priority": "P0",
            "ticket_type": "audit",
        })
        assert code == 201
        print("[PASS] Read-only auditor dynamically added and filed AUD-P0-1.")

        code, _ = api_call(base_url, "POST", "/api/tickets/AUD-P0-1/claim", aud_token, {})
        assert code == 403
        print("[PASS] Read-only auditor blocked from mutating execution state (HTTP 403).")

        print("\n=== SCENARIO C: Human-AI Hybrid Collaboration Loop ===")
        code, hum = api_call(base_url, "POST", "/api/nodes", ga_b_token, {
            "node_id": "human-ops-lead",
            "name": "Alice (Operations Lead)",
            "node_type": "human",
            "role_title": "Commercial & Offline Verifier",
            "rights": ["execute", "verify"],
        })
        hum_token = hum["access_token"]

        api_call(base_url, "POST", "/api/tickets", ga_b_token, {
            "ticket_id": "HUM-001",
            "title": "Verify offline vendor contract signature",
            "priority": "P1",
            "assignee": "human-ops-lead",
        })
        api_call(base_url, "POST", "/api/tickets/HUM-001/claim", hum_token, {})
        code, _ = api_call(base_url, "POST", "/api/tickets/HUM-001/transition", hum_token, {
            "status": "done",
            "outcome_summary": "Physical contract verified and stamped on-site.",
            "outcome_metric": "Signed PDF archived",
        })
        assert code == 200
        print("[PASS] Human node executed real-world task and closed the hybrid loop.")
        print("\nALL GOVERNANCE VERIFICATION SCENARIOS PASSED SUCCESSFULLY!")

    finally:
        server.shutdown()
        os.unlink(tmp_db.name)


if __name__ == "__main__":
    run_verification()
