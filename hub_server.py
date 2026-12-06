#!/usr/bin/env python3
"""
Agent-Hub: A Model-Independent Governance Protocol for Persistent AI Organizations
L3 Minimal Reference Implementation (Zero-Dependency Python 3 + SQLite)
"""

import argparse
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB_LOCK = threading.Lock()
DB_PATH = "org_ledger.db"
WEBHOOK_URL = os.environ.get("AGENT_HUB_WEBHOOK_URL", "")

# Valid permissions: decide, execute, supervise, verify, appoint
ALL_RIGHTS = {"decide", "execute", "supervise", "verify", "appoint"}
VALID_TICKET_STATES = {"open", "claimed", "in_review", "escalated", "done", "cancelled"}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db() -> str | None:
    """Initialize tables and create initial Owner token if org is brand new."""
    with DB_LOCK:
        conn = get_db()
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS nodes (
                node_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                node_type TEXT NOT NULL, -- cli_agent, cloud_agent, human, script
                role_title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active', -- active, standby, frozen, retired
                rights TEXT NOT NULL, -- JSON array of rights
                token_hash TEXT NOT NULL,
                profile TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS relations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_node TEXT NOT NULL,
                relation_type TEXT NOT NULL, -- reports_to, manages, audits, delegates, escalates_to
                target_node TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(source_node, relation_type, target_node)
            );

            CREATE TABLE IF NOT EXISTS tickets (
                ticket_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                priority TEXT NOT NULL DEFAULT 'P2', -- P0, P1, P2
                ticket_type TEXT NOT NULL DEFAULT 'task', -- task, audit, escalation
                status TEXT NOT NULL DEFAULT 'open',
                created_by TEXT NOT NULL,
                assignee TEXT DEFAULT '',
                verifier TEXT DEFAULT '',
                outcome_summary TEXT DEFAULT '',
                outcome_metric TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                action TEXT NOT NULL,
                target_id TEXT NOT NULL,
                details TEXT NOT NULL
            );
            """
        )
        cur = conn.execute("SELECT COUNT(*) as cnt FROM nodes WHERE node_type = 'human' AND node_id = 'owner'")
        owner_bootstrap_token = None
        if cur.fetchone()["cnt"] == 0:
            owner_bootstrap_token = f"ah_owner_{secrets.token_hex(16)}"
            now = utc_now()
            conn.execute(
                """
                INSERT INTO nodes (node_id, name, node_type, role_title, status, rights, token_hash, profile, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "owner",
                    "Organization Owner",
                    "human",
                    "Supreme Authority & Red-Line Approver",
                    "active",
                    json.dumps(list(ALL_RIGHTS)),
                    hash_token(owner_bootstrap_token),
                    "Human sovereign authority",
                    now,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO audit_logs (timestamp, actor_id, action, target_id, details) VALUES (?, ?, ?, ?, ?)",
                (now, "system", "ORG_INITIALIZED", "owner", "Organization governance ledger initialized."),
            )
        conn.commit()
        conn.close()
        return owner_bootstrap_token


def log_event(conn: sqlite3.Connection, actor_id: str, action: str, target_id: str, details: str):
    conn.execute(
        "INSERT INTO audit_logs (timestamp, actor_id, action, target_id, details) VALUES (?, ?, ?, ?, ?)",
        (utc_now(), actor_id, action, target_id, details),
    )


def dispatch_webhook(event_type: str, payload: dict):
    """Optional non-blocking external hook (Escalation / Governance events)."""
    if not WEBHOOK_URL:
        return

    def _send():
        try:
            data = json.dumps({"event": event_type, "timestamp": utc_now(), "data": payload}).encode("utf-8")
            req = urllib.request.Request(
                WEBHOOK_URL,
                data=data,
                headers={"Content-Type": "application/json", "User-Agent": "Agent-Hub-Protocol/1.0"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=5)
        except Exception:
            pass

    threading.Thread(target=_send, daemon=True).start()


GOVERNANCE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Agent-Hub | Governance Topology</title>
  <style>
    :root { --bg: #0f172a; --card: #1e293b; --border: #334155; --text: #f8fafc; --muted: #94a3b8; --accent: #38bdf8; --green: #22c55e; --amber: #f59e0b; --red: #ef4444; }
    * { box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
    body { margin: 0; background: var(--bg); color: var(--text); padding: 24px; }
    header { display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid var(--border); padding-bottom: 16px; margin-bottom: 24px; }
    h1 { margin: 0; font-size: 1.4rem; letter-spacing: 0.5px; }
    .subtitle { color: var(--muted); font-size: 0.88rem; margin-top: 4px; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 20px; margin-bottom: 24px; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 16px; }
    .card h2 { margin: 0 0 12px 0; font-size: 1rem; color: var(--accent); text-transform: uppercase; letter-spacing: 0.8px; }
    .node-item { border: 1px solid var(--border); border-radius: 8px; padding: 12px; margin-bottom: 10px; background: rgba(15, 23, 42, 0.5); }
    .node-header { display: flex; justify-content: space-between; align-items: center; font-weight: 600; }
    .badge { padding: 2px 8px; border-radius: 999px; font-size: 0.75rem; font-weight: 600; text-transform: uppercase; }
    .active { background: rgba(34, 197, 94, 0.2); color: var(--green); }
    .frozen, .retired { background: rgba(239, 68, 68, 0.2); color: var(--red); }
    .standby { background: rgba(245, 158, 11, 0.2); color: var(--amber); }
    .meta { font-size: 0.82rem; color: var(--muted); margin-top: 6px; }
    .rights { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 8px; }
    .right-tag { background: #334155; color: #e2e8f0; font-size: 0.72rem; padding: 2px 6px; border-radius: 4px; }
    table { width: 100%; border-collapse: collapse; font-size: 0.85rem; }
    th, td { text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--border); }
    th { color: var(--muted); font-weight: 600; }
    .p0 { color: var(--red); font-weight: bold; }
    .p1 { color: var(--amber); font-weight: bold; }
    .log-line { font-family: monospace; font-size: 0.8rem; padding: 6px 0; border-bottom: 1px dashed var(--border); color: #cbd5e1; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>AGENT-HUB // ORGANIZATIONAL GOVERNANCE</h1>
      <div class="subtitle">Model-Independent Governance Protocol for Persistent AI Organizations</div>
    </div>
    <button onclick="loadState()" style="background:var(--accent);color:#0f172a;border:none;padding:8px 14px;border-radius:6px;font-weight:600;cursor:pointer;">Refresh State</button>
  </header>
  <div class="grid">
    <div class="card"><h2>Active & Standby Nodes</h2><div id="nodes"></div></div>
    <div class="card"><h2>Governance Relations (Checks & Balances)</h2><div id="relations"></div></div>
  </div>
  <div class="card" style="margin-bottom:24px;">
    <h2>Ticket & Accountability Ledger</h2>
    <table>
      <thead><tr><th>ID</th><th>Priority</th><th>Type</th><th>Title</th><th>Status</th><th>Assignee</th><th>Outcome</th></tr></thead>
      <tbody id="tickets"></tbody>
    </table>
  </div>
  <div class="card">
    <h2>Institutional Audit Trail</h2>
    <div id="logs"></div>
  </div>
  <script>
    async function loadState() {
      const res = await fetch('/api/governance/overview');
      const data = await res.json();
      document.getElementById('nodes').innerHTML = data.nodes.map(n => `
        <div class="node-item">
          <div class="node-header"><span>${n.name} (${n.node_id})</span><span class="badge ${n.status}">${n.status}</span></div>
          <div class="meta">${n.role_title} · Type: <strong>${n.node_type}</strong></div>
          <div class="rights">${JSON.parse(n.rights).map(r => `<span class="right-tag">${r}</span>`).join('')}</div>
        </div>
      `).join('');
      document.getElementById('relations').innerHTML = data.relations.length ? data.relations.map(r => `
        <div class="node-item"><strong>${r.source_node}</strong> <span style="color:var(--accent)">—[${r.relation_type}]→</span> <strong>${r.target_node}</strong></div>
      `).join('') : '<div class="meta">No explicit edges defined yet.</div>';
      document.getElementById('tickets').innerHTML = data.tickets.map(t => `
        <tr>
          <td><code>${t.ticket_id}</code></td>
          <td class="${t.priority.toLowerCase()}">${t.priority}</td>
          <td>${t.ticket_type}</td>
          <td>${t.title}</td>
          <td><span class="badge active">${t.status}</span></td>
          <td>${t.assignee || '-'}</td>
          <td>${t.outcome_summary || '-'}</td>
        </tr>
      `).join('');
      document.getElementById('logs').innerHTML = data.logs.map(l => `
        <div class="log-line">[${l.timestamp}] <strong>${l.actor_id}</strong> :: ${l.action} (${l.target_id}) — ${l.details}</div>
      `).join('');
    }
    loadState();
    setInterval(loadState, 10000);
  </script>
</body>
</html>
"""


class AgentHubHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        print(f"[{utc_now()}] {self.address_string()} - {format % args}")

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length == 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw)

    def _authenticate(self, conn: sqlite3.Connection) -> dict | None:
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        token = auth[7:].strip()
        if not token:
            return None
        t_hash = hash_token(token)
        row = conn.execute("SELECT * FROM nodes WHERE token_hash = ?", (t_hash,)).fetchone()
        if not row:
            return None
        node = dict(row)
        if node["status"] != "active":
            return None
        node["rights_list"] = json.loads(node["rights"])
        return node

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/governance"):
            body = GOVERNANCE_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/health":
            self._send_json(200, {"status": "ok", "protocol": "Agent-Hub/1.0"})
            return

        conn = get_db()
        try:
            if path == "/api/governance/overview":
                nodes = [
                    {k: v for k, v in dict(r).items() if k != "token_hash"}
                    for r in conn.execute("SELECT * FROM nodes ORDER BY created_at ASC").fetchall()
                ]
                relations = [dict(r) for r in conn.execute("SELECT * FROM relations ORDER BY id ASC").fetchall()]
                tickets = [dict(r) for r in conn.execute("SELECT * FROM tickets ORDER BY created_at DESC LIMIT 50").fetchall()]
                logs = [dict(r) for r in conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 40").fetchall()]
                self._send_json(200, {"nodes": nodes, "relations": relations, "tickets": tickets, "logs": logs})
                return

            if path == "/api/tickets":
                qs = parse_qs(parsed.query)
                status_filter = qs.get("status", [None])[0]
                if status_filter:
                    rows = conn.execute("SELECT * FROM tickets WHERE status = ? ORDER BY priority ASC, created_at ASC", (status_filter,)).fetchall()
                else:
                    rows = conn.execute("SELECT * FROM tickets ORDER BY priority ASC, created_at ASC").fetchall()
                self._send_json(200, {"tickets": [dict(r) for r in rows]})
                return

            self._send_json(404, {"error": "Not found"})
        finally:
            conn.close()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            data = self._read_json()
        except Exception:
            self._send_json(400, {"error": "Invalid JSON body"})
            return

        with DB_LOCK:
            conn = get_db()
            try:
                actor = self._authenticate(conn)
                if not actor:
                    self._send_json(401, {"error": "Unauthorized or inactive/frozen node token"})
                    return

                rights = set(actor["rights_list"])

                if path == "/api/nodes":
                    if "appoint" not in rights:
                        self._send_json(403, {"error": "Permission denied: 'appoint' right required"})
                        return
                    node_id = data.get("node_id", "").strip()
                    name = data.get("name", "").strip()
                    node_type = data.get("node_type", "cli_agent").strip()
                    role_title = data.get("role_title", "Member").strip()
                    req_rights = data.get("rights", ["execute"])
                    if not node_id or not name or not set(req_rights).issubset(ALL_RIGHTS):
                        self._send_json(400, {"error": "Invalid node_id, name, or rights"})
                        return
                    raw_token = f"ah_{node_id}_{secrets.token_hex(12)}"
                    now = utc_now()
                    conn.execute(
                        """
                        INSERT INTO nodes (node_id, name, node_type, role_title, status, rights, token_hash, profile, created_at, updated_at)
                        VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)
                        """,
                        (node_id, name, node_type, role_title, json.dumps(req_rights), hash_token(raw_token), data.get("profile", ""), now, now),
                    )
                    log_event(conn, actor["node_id"], "NODE_APPOINTED", node_id, f"Role: {role_title}, Rights: {req_rights}")
                    conn.commit()
                    self._send_json(201, {"node_id": node_id, "access_token": raw_token, "notice": "Store this token securely; it will not be shown again."})
                    return

                if path.startswith("/api/nodes/") and path.endswith("/status"):
                    if "appoint" not in rights:
                        self._send_json(403, {"error": "Permission denied: 'appoint' right required"})
                        return
                    target_id = path.split("/")[3]
                    new_status = data.get("status", "")
                    if new_status not in ("active", "standby", "frozen", "retired"):
                        self._send_json(400, {"error": "Invalid status"})
                        return
                    cur = conn.execute("UPDATE nodes SET status = ?, updated_at = ? WHERE node_id = ?", (new_status, utc_now(), target_id))
                    if cur.rowcount == 0:
                        self._send_json(404, {"error": "Target node not found"})
                        return
                    log_event(conn, actor["node_id"], "NODE_STATUS_CHANGED", target_id, f"New status: {new_status}")
                    conn.commit()
                    self._send_json(200, {"node_id": target_id, "status": new_status})
                    return

                if path == "/api/relations":
                    if "appoint" not in rights:
                        self._send_json(403, {"error": "Permission denied: 'appoint' right required"})
                        return
                    src = data.get("source_node", "")
                    rel = data.get("relation_type", "")
                    tgt = data.get("target_node", "")
                    if rel not in ("reports_to", "manages", "audits", "delegates", "escalates_to"):
                        self._send_json(400, {"error": "Invalid relation_type"})
                        return
                    conn.execute(
                        "INSERT OR IGNORE INTO relations (source_node, relation_type, target_node, created_at) VALUES (?, ?, ?, ?)",
                        (src, rel, tgt, utc_now()),
                    )
                    log_event(conn, actor["node_id"], "RELATION_DEFINED", f"{src}->{tgt}", f"Relation: {rel}")
                    conn.commit()
                    self._send_json(201, {"source_node": src, "relation_type": rel, "target_node": tgt})
                    return

                if path == "/api/tickets":
                    if not rights.intersection({"execute", "supervise", "decide"}):
                        self._send_json(403, {"error": "Permission denied to create tickets"})
                        return
                    ticket_id = data.get("ticket_id") or f"TKT-{secrets.token_hex(4).upper()}"
                    title = data.get("title", "").strip()
                    desc = data.get("description", "").strip()
                    priority = data.get("priority", "P2")
                    t_type = data.get("ticket_type", "task")
                    assignee = data.get("assignee", "")
                    if not title:
                        self._send_json(400, {"error": "Title is required"})
                        return
                    now = utc_now()
                    conn.execute(
                        """
                        INSERT INTO tickets (ticket_id, title, description, priority, ticket_type, status, created_by, assignee, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)
                        """,
                        (ticket_id, title, desc, priority, t_type, actor["node_id"], assignee, now, now),
                    )
                    log_event(conn, actor["node_id"], "TICKET_CREATED", ticket_id, f"[{priority}/{t_type}] {title}")
                    conn.commit()
                    if t_type == "escalation" or priority == "P0":
                        dispatch_webhook("RED_LINE_OR_P0", {"ticket_id": ticket_id, "title": title, "by": actor["node_id"]})
                    self._send_json(201, {"ticket_id": ticket_id, "status": "open"})
                    return

                if path.startswith("/api/tickets/") and path.endswith("/claim"):
                    if not rights.intersection({"execute", "decide"}):
                        self._send_json(403, {"error": "Permission denied: Read-only/supervise nodes cannot claim execution tickets"})
                        return
                    ticket_id = path.split("/")[3]
                    force_takeover = bool(data.get("force_takeover", False))
                    row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
                    if not row:
                        self._send_json(404, {"error": "Ticket not found"})
                        return
                    ticket = dict(row)
                    can_takeover = False
                    if ticket["status"] == "claimed" and ticket["assignee"]:
                        prev_node = conn.execute("SELECT status FROM nodes WHERE node_id = ?", (ticket["assignee"],)).fetchone()
                        if prev_node and prev_node["status"] in ("frozen", "retired"):
                            can_takeover = True
                        elif force_takeover and "appoint" in rights:
                            can_takeover = True

                    if ticket["status"] != "open" and not can_takeover:
                        self._send_json(409, {"error": f"Atomic lock conflict: ticket is currently '{ticket['status']}' by '{ticket['assignee']}'"})
                        return

                    conn.execute(
                        "UPDATE tickets SET status = 'claimed', assignee = ?, updated_at = ? WHERE ticket_id = ?",
                        (actor["node_id"], utc_now(), ticket_id),
                    )
                    log_event(conn, actor["node_id"], "TICKET_CLAIMED", ticket_id, f"Takeover={can_takeover}")
                    conn.commit()
                    self._send_json(200, {"ticket_id": ticket_id, "status": "claimed", "assignee": actor["node_id"]})
                    return

                if path.startswith("/api/tickets/") and path.endswith("/transition"):
                    ticket_id = path.split("/")[3]
                    new_status = data.get("status", "")
                    outcome_summary = data.get("outcome_summary", "")
                    outcome_metric = data.get("outcome_metric", "")
                    next_assignee = data.get("assignee")

                    if new_status not in VALID_TICKET_STATES:
                        self._send_json(400, {"error": "Invalid target status"})
                        return

                    row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
                    if not row:
                        self._send_json(404, {"error": "Ticket not found"})
                        return

                    if new_status == "done" and not rights.intersection({"verify", "decide"}):
                        self._send_json(403, {"error": "Permission denied: 'verify' or 'decide' right required to mark done"})
                        return

                    if not rights.intersection({"execute", "verify", "decide"}):
                        self._send_json(403, {"error": "Permission denied: Read-only node cannot transition ticket state"})
                        return

                    updates = ["status = ?", "updated_at = ?"]
                    params = [new_status, utc_now()]
                    if outcome_summary:
                        updates.append("outcome_summary = ?")
                        params.append(outcome_summary)
                    if outcome_metric:
                        updates.append("outcome_metric = ?")
                        params.append(outcome_metric)
                    if next_assignee is not None:
                        updates.append("assignee = ?")
                        params.append(next_assignee)
                    if new_status == "done":
                        updates.append("verifier = ?")
                        params.append(actor["node_id"])

                    params.append(ticket_id)
                    conn.execute(f"UPDATE tickets SET {', '.join(updates)} WHERE ticket_id = ?", params)
                    log_event(conn, actor["node_id"], "TICKET_TRANSITION", ticket_id, f"-> {new_status} | {outcome_summary}")
                    conn.commit()

                    if new_status == "escalated":
                        dispatch_webhook("TICKET_ESCALATED", {"ticket_id": ticket_id, "by": actor["node_id"], "reason": outcome_summary})

                    self._send_json(200, {"ticket_id": ticket_id, "status": new_status})
                    return

                self._send_json(404, {"error": "Unknown API endpoint"})
            finally:
                conn.close()


def main():
    global DB_PATH, WEBHOOK_URL
    parser = argparse.ArgumentParser(description="Agent-Hub Governance State Bus")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Bind port (default: 8080)")
    parser.add_argument("--db", default="org_ledger.db", help="SQLite ledger path")
    parser.add_argument("--webhook", default="", help="Optional external escalation webhook URL")
    args = parser.parse_args()

    DB_PATH = args.db
    if args.webhook:
        WEBHOOK_URL = args.webhook

    owner_token = init_db()
    print("=" * 64)
    print("  AGENT-HUB GOVERNANCE BUS STARTED")
    print(f"  Dashboard & API : http://{args.host}:{args.port}/governance")
    print(f"  Ledger Storage  : {os.path.abspath(DB_PATH)}")
    if owner_token:
        print("-" * 64)
        print("  [INITIAL BOOTSTRAP] Organization Owner Token (SAVE THIS ONCE):")
        print(f"  {owner_token}")
    print("=" * 64)

    server = ThreadingHTTPServer((args.host, args.port), AgentHubHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Agent-Hub gracefully...")
        server.server_close()


if __name__ == "__main__":
    main()
