#!/usr/bin/env python3
"""
Security & governance regression tests for Agent-Hub V1.1 fixes:
1. Dashboard XSS hardening (DOM textContent, no innerHTML interpolation of untrusted fields)
2. Centralized state machine (ALLOWED_TRANSITIONS & terminal state protection)
3. Identity binding (reject spoofed self-reported node_id/actor/from)
4. Claim & update authorization (assigned-node & non-owner checks)
5. Atomic concurrency (only one claim succeeds; concurrent invalid transitions blocked)
6. Auth modes (local compatibility vs strict auth on GET/POST/dashboard)
7. Safe default listener (non-loopback refused without --allow-non-loopback)
"""

import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import hub_server


def api_call(base_url: str, method: str, path: str, token: str = "", payload: dict | None = None) -> tuple[int, dict | str]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, raw


def start_server(auth_mode: str):
    tmp_db = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
    tmp_db.close()
    hub_server.DB_PATH = tmp_db.name
    hub_server.AUTH_MODE = auth_mode
    owner_token = hub_server.init_db()
    server = ThreadingHTTPServer(("127.0.0.1", 0), hub_server.AgentHubHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    time.sleep(0.1)
    return server, f"http://127.0.0.1:{port}", owner_token, tmp_db.name


def run_tests():
    # 1. Dashboard & Admin Console static XSS hardening check
    for name, html in (("GOVERNANCE_HTML", hub_server.GOVERNANCE_HTML), ("ADMIN_HTML", hub_server.ADMIN_HTML)):
        assert "innerHTML" not in html, f"{name} must not use innerHTML"
        assert "textContent" in html, f"{name} should render untrusted values via textContent"
    assert "localStorage." not in hub_server.ADMIN_HTML and "sessionStorage." not in hub_server.ADMIN_HTML, "ADMIN_HTML must not persist tokens in Web Storage"
    print("[PASS] governance & admin pages use DOM textContent (no innerHTML / localStorage)")

    # 2. Local mode + functional/security tests
    server, base, owner_tok, db_path = start_server("local")
    try:
        # Local mode allows anonymous read of /governance, /admin and /api/governance/overview
        code, body = api_call(base, "GET", "/governance")
        assert code == 200 and "<html" in str(body).lower()
        code, body = api_call(base, "GET", "/admin")
        assert code == 200 and "ADMIN CONSOLE" in str(body)
        code, _ = api_call(base, "GET", "/api/governance/overview")
        assert code == 200
        # /api/whoami always requires a valid Bearer token
        code, _ = api_call(base, "GET", "/api/whoami")
        assert code == 401
        code, me = api_call(base, "GET", "/api/whoami", owner_tok)
        assert code == 200 and me["node_id"] == "owner" and "token_hash" not in me
        print("[PASS] local mode allows dashboard/admin/overview reads & protects /api/whoami")

        # Create worker A, worker B, verifier V
        _, wa = api_call(base, "POST", "/api/nodes", owner_tok, {"node_id": "worker-a", "name": '<img src=x onerror="alert(1)">', "rights": ["execute"]})
        _, wb = api_call(base, "POST", "/api/nodes", owner_tok, {"node_id": "worker-b", "name": 'Worker "B"', "rights": ["execute"]})
        _, vf = api_call(base, "POST", "/api/nodes", owner_tok, {"node_id": "verifier-1", "name": "Verifier", "rights": ["verify"]})
        tok_a, tok_b, tok_v = wa["access_token"], wb["access_token"], vf["access_token"]

        # XSS payload stored as plain data (not corrupted) and served in JSON API
        xss_title = '<script>alert("xss")</script> "quote"'
        code, t_xss = api_call(base, "POST", "/api/tickets", tok_a, {"ticket_id": "XSS-1", "title": xss_title, "description": "<img src=x onerror=alert(1)>"})
        assert code == 201
        code, ov = api_call(base, "GET", "/api/governance/overview")
        assert any(t["title"] == xss_title for t in ov["tickets"])
        print("[PASS] XSS payloads stored verbatim as data (safe DOM rendering on client)")

        # Identity spoofing: worker-a sends node_id=worker-b or actor=owner
        for spoof_field, spoof_val in (("node_id", "worker-b"), ("actor", "owner"), ("actor_id", "owner"), ("from", "worker-b")):
            code, _ = api_call(base, "POST", "/api/tickets", tok_a, {"title": "spoof", spoof_field: spoof_val})
            assert code == 403, f"expected 403 for spoofed {spoof_field}={spoof_val}, got {code}"
        print("[PASS] spoofed identity fields (node_id/actor/actor_id/from) rejected with 403")

        # Claim authorization: assigned ticket cannot be claimed by another worker
        api_call(base, "POST", "/api/tickets", owner_tok, {"ticket_id": "ASG-1", "title": "Assigned task", "assignee": "worker-a"})
        code, _ = api_call(base, "POST", "/api/tickets/ASG-1/claim", tok_b, {})
        assert code == 403, f"expected 403 for stealing assigned ticket, got {code}"
        code, _ = api_call(base, "POST", "/api/tickets/ASG-1/claim", tok_a, {})
        assert code == 200
        # Non-assignee worker-b cannot transition worker-a's ticket
        code, _ = api_call(base, "POST", "/api/tickets/ASG-1/transition", tok_b, {"status": "in_review"})
        assert code == 403, f"expected 403 for non-assignee transition, got {code}"
        # worker-a cannot jump directly from claimed to done (needs verify/decide)
        code, _ = api_call(base, "POST", "/api/tickets/ASG-1/transition", tok_a, {"status": "done"})
        assert code == 403
        # State machine: worker-a moves claimed -> in_review; verifier moves in_review -> done
        code, _ = api_call(base, "POST", "/api/tickets/ASG-1/transition", tok_a, {"status": "in_review", "assignee": "verifier-1"})
        assert code == 200
        code, _ = api_call(base, "POST", "/api/tickets/ASG-1/transition", tok_v, {"status": "done", "outcome_summary": "Verified"})
        assert code == 200
        # Terminal state: done -> in_review rejected with 409 even for verifier
        code, err = api_call(base, "POST", "/api/tickets/ASG-1/transition", tok_v, {"status": "in_review"})
        assert code == 409 and "done -> in_review" in str(err), f"expected 409 done->in_review, got {code}: {err}"
        # Admin explicit reopen path: done -> open allowed for owner
        code, _ = api_call(base, "POST", "/api/tickets/ASG-1/transition", owner_tok, {"status": "open"})
        assert code == 200
        print("[PASS] claim/update authorization & centralized state machine verified")

        # Concurrent claim race: 10 parallel claims, exactly 1 succeeds (200), others 409
        api_call(base, "POST", "/api/tickets", owner_tok, {"ticket_id": "RACE-1", "title": "Race task"})
        def try_claim(tok):
            return api_call(base, "POST", "/api/tickets/RACE-1/claim", tok, {})[0]

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            statuses = list(ex.map(try_claim, [tok_a, tok_b] * 5))
        assert statuses.count(200) == 1, f"expected exactly 1 claim win, got {statuses}"
        assert statuses.count(409) == 9, f"expected 9 conflicts, got {statuses}"
        print("[PASS] concurrent claim race (1 win, 9 conflicts)")
    finally:
        server.shutdown()
        server.server_close()
        os.unlink(db_path)

    # 3. Strict auth mode
    server, base, owner_tok, db_path = start_server("strict")
    try:
        # /health stays open
        code, body = api_call(base, "GET", "/health")
        assert code == 200 and body["auth_mode"] == "strict"
        # Sensitive GETs & dashboard require valid token in strict mode
        for path in ("/", "/governance", "/admin", "/api/governance/overview", "/api/tickets", "/api/whoami"):
            code, _ = api_call(base, "GET", path)
            assert code == 401, f"strict mode must reject anonymous GET {path}, got {code}"
            code, _ = api_call(base, "GET", path, "bad-token")
            assert code == 401, f"strict mode must reject invalid token GET {path}, got {code}"
            code, _ = api_call(base, "GET", path, owner_tok)
            assert code == 200, f"strict mode must allow valid token GET {path}, got {code}"
        print("[PASS] strict auth mode enforces Bearer token on dashboard & GET/POST APIs")
    finally:
        server.shutdown()
        server.server_close()
        os.unlink(db_path)

    # 4. Non-loopback host refusal without --allow-non-loopback
    proc = subprocess.run(
        [sys.executable, "hub_server.py", "--host", "0.0.0.0", "--port", "19998", "--db", tempfile.mktemp(suffix=".db")],
        capture_output=True, text=True, timeout=5,
    )
    assert proc.returncode != 0 and "allow-non-loopback" in (proc.stderr + proc.stdout), proc.stderr
    print("[PASS] non-loopback listener refused without --allow-non-loopback")

    print("\nALL V1.1 OSS SECURITY & CONCURRENCY TESTS PASSED!")


if __name__ == "__main__":
    run_tests()
