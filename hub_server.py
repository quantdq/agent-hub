#!/usr/bin/env python3
"""
Agent-Hub: A Model-Independent Governance Protocol for Persistent AI Organizations
L3 Minimal Reference Implementation (Zero-Dependency Python 3 + SQLite)
"""

import argparse
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import sys
import threading
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB_LOCK = threading.Lock()
DB_PATH = "org_ledger.db"
WEBHOOK_URL = os.environ.get("AGENT_HUB_WEBHOOK_URL", "")
AUTH_MODE = os.environ.get("AGENT_HUB_AUTH_MODE", "local").strip().lower()  # "local" | "strict"

# Valid permissions: decide, execute, supervise, verify, appoint
ALL_RIGHTS = {"decide", "execute", "supervise", "verify", "appoint"}
VALID_TICKET_STATES = {"open", "claimed", "in_review", "escalated", "done", "cancelled"}
TERMINAL_TICKET_STATES = {"done", "cancelled"}
ALLOWED_TRANSITIONS = {
    "open": {"claimed", "in_review", "escalated", "cancelled"},
    "claimed": {"open", "in_review", "escalated", "done", "cancelled"},
    "in_review": {"open", "claimed", "escalated", "done", "cancelled"},
    "escalated": {"open", "claimed", "in_review", "done", "cancelled"},
    "done": set(),
    "cancelled": set(),
}
# Limited explicit reopen paths reserved for governance admins (decide + appoint)
ADMIN_EXTRA_TRANSITIONS = {
    "open": {"done"},
    "done": {"open"},
    "cancelled": {"open"},
}


def check_ticket_transition(current: str, target: str, is_admin: bool) -> tuple[int, str] | None:
    """Centralized ticket state machine check. Returns None if allowed, else (status_code, error)."""
    if target not in VALID_TICKET_STATES:
        return 400, f"Invalid target status: {target}"
    if current == target:
        return None
    allowed = set(ALLOWED_TRANSITIONS.get(current, set()))
    if is_admin:
        allowed |= ADMIN_EXTRA_TRANSITIONS.get(current, set())
    if target not in allowed:
        return 409, f"Invalid state transition: {current} -> {target}"
    return None


def reject_identity_spoof(data: dict, actor_id: str, ignore_fields: tuple[str, ...] = ()) -> tuple[int, str] | None:
    """Reject requests whose self-reported node identity fields disagree with the authenticated token."""
    for field in ("node_id", "actor", "actor_id", "agent", "from"):
        if field in ignore_fields:
            continue
        val = data.get(field)
        if val is None or str(val).strip() == "":
            continue
        if str(val).strip() != actor_id:
            return 403, f"Identity mismatch: field '{field}' ({val}) does not match authenticated node '{actor_id}'"
    return None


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
    <div style="display:flex;gap:10px;align-items:center;">
      <a href="/admin" style="color:var(--accent);text-decoration:none;font-size:0.9rem;font-weight:600;border:1px solid var(--border);padding:7px 12px;border-radius:6px;">Manage (/admin)</a>
      <button onclick="loadState()" style="background:var(--accent);color:#0f172a;border:none;padding:8px 14px;border-radius:6px;font-weight:600;cursor:pointer;">Refresh State</button>
    </div>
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
    const ALLOWED_NODE_STATUS = new Set(['active', 'standby', 'frozen', 'retired']);
    const ALLOWED_TICKET_STATUS = new Set(['open', 'claimed', 'in_review', 'escalated', 'done', 'cancelled']);
    const ALLOWED_PRIORITIES = new Set(['p0', 'p1', 'p2']);

    function el(tag, className, text) {
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (text !== undefined && text !== null) node.textContent = String(text);
      return node;
    }

    function safeRights(raw) {
      try {
        const parsed = JSON.parse(raw || '[]');
        return Array.isArray(parsed) ? parsed : [];
      } catch (_) {
        return [];
      }
    }

    async function loadState() {
      const res = await fetch('/api/governance/overview', { credentials: 'same-origin' });
      if (!res.ok) {
        const logsEl = document.getElementById('logs');
        logsEl.replaceChildren(el('div', 'meta', `Failed to load state (HTTP ${res.status}).`));
        return;
      }
      const data = await res.json();

      const nodesEl = document.getElementById('nodes');
      nodesEl.replaceChildren();
      for (const n of (data.nodes || [])) {
        const item = el('div', 'node-item');
        const header = el('div', 'node-header');
        header.appendChild(el('span', '', `${n.name || ''} (${n.node_id || ''})`));
        const st = String(n.status || '').toLowerCase();
        const badgeCls = ALLOWED_NODE_STATUS.has(st) ? st : 'standby';
        header.appendChild(el('span', `badge ${badgeCls}`, n.status || ''));
        item.appendChild(header);

        const meta = el('div', 'meta');
        meta.appendChild(document.createTextNode(`${n.role_title || ''} · Type: `));
        meta.appendChild(el('strong', '', n.node_type || ''));
        item.appendChild(meta);

        const rightsDiv = el('div', 'rights');
        for (const r of safeRights(n.rights)) {
          rightsDiv.appendChild(el('span', 'right-tag', r));
        }
        item.appendChild(rightsDiv);
        nodesEl.appendChild(item);
      }

      const relEl = document.getElementById('relations');
      relEl.replaceChildren();
      if (Array.isArray(data.relations) && data.relations.length) {
        for (const r of data.relations) {
          const item = el('div', 'node-item');
          item.appendChild(el('strong', '', r.source_node || ''));
          const arrow = el('span', '', ` —[${r.relation_type || ''}]→ `);
          arrow.style.color = 'var(--accent)';
          item.appendChild(arrow);
          item.appendChild(el('strong', '', r.target_node || ''));
          relEl.appendChild(item);
        }
      } else {
        relEl.appendChild(el('div', 'meta', 'No explicit edges defined yet.'));
      }

      const ticketsEl = document.getElementById('tickets');
      ticketsEl.replaceChildren();
      for (const t of (data.tickets || [])) {
        const tr = document.createElement('tr');
        const idTd = document.createElement('td');
        idTd.appendChild(el('code', '', t.ticket_id || ''));
        tr.appendChild(idTd);

        const p = String(t.priority || '').toLowerCase();
        tr.appendChild(el('td', ALLOWED_PRIORITIES.has(p) ? p : '', t.priority || ''));
        tr.appendChild(el('td', '', t.ticket_type || ''));
        tr.appendChild(el('td', '', t.title || ''));

        const stTd = document.createElement('td');
        const tst = String(t.status || '').toLowerCase();
        const stCls = tst === 'done' || tst === 'claimed' || tst === 'open' ? 'active' : (tst === 'cancelled' ? 'frozen' : 'standby');
        stTd.appendChild(el('span', `badge ${ALLOWED_TICKET_STATUS.has(tst) ? stCls : 'standby'}`, t.status || ''));
        tr.appendChild(stTd);

        tr.appendChild(el('td', '', t.assignee || '-'));
        tr.appendChild(el('td', '', t.outcome_summary || '-'));
        ticketsEl.appendChild(tr);
      }

      const logsEl = document.getElementById('logs');
      logsEl.replaceChildren();
      for (const l of (data.logs || [])) {
        const line = el('div', 'log-line');
        line.appendChild(document.createTextNode(`[${l.timestamp || ''}] `));
        line.appendChild(el('strong', '', l.actor_id || ''));
        line.appendChild(document.createTextNode(` :: ${l.action || ''} (${l.target_id || ''}) — ${l.details || ''}`));
        logsEl.appendChild(line);
      }
    }
    loadState();
    setInterval(loadState, 10000);
  </script>
</body>
</html>
"""


ADMIN_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Agent-Hub | Admin Console</title>
  <style>
    :root { --bg: #0f172a; --card: #1e293b; --border: #334155; --text: #f8fafc; --muted: #94a3b8; --accent: #38bdf8; --green: #22c55e; --amber: #f59e0b; --red: #ef4444; }
    * { box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
    body { margin: 0; background: var(--bg); color: var(--text); padding: 24px; }
    header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; border-bottom: 1px solid var(--border); padding-bottom: 16px; margin-bottom: 20px; }
    h1 { margin: 0; font-size: 1.35rem; letter-spacing: 0.4px; }
    h2 { margin: 0 0 12px 0; font-size: 0.95rem; color: var(--accent); text-transform: uppercase; letter-spacing: 0.6px; }
    .subtitle { color: var(--muted); font-size: 0.85rem; margin-top: 4px; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 18px; margin-bottom: 20px; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 16px; margin-bottom: 18px; }
    .row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 10px; }
    input, select, textarea { background: #0f172a; color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 7px 10px; font-size: 0.85rem; }
    textarea { width: 100%; min-height: 64px; resize: vertical; }
    button { background: var(--accent); color: #0f172a; border: none; padding: 7px 12px; border-radius: 6px; font-size: 0.82rem; font-weight: 600; cursor: pointer; }
    button.sec { background: #334155; color: var(--text); }
    button.ok { background: rgba(34,197,94,0.22); color: var(--green); border: 1px solid rgba(34,197,94,0.4); }
    button.warn { background: rgba(245,158,11,0.2); color: var(--amber); border: 1px solid rgba(245,158,11,0.4); }
    button.danger { background: rgba(239,68,68,0.2); color: var(--red); border: 1px solid rgba(239,68,68,0.4); }
    a.nav { color: var(--accent); text-decoration: none; font-size: 0.88rem; border: 1px solid var(--border); padding: 7px 12px; border-radius: 6px; }
    .msg { padding: 10px 12px; border-radius: 8px; font-size: 0.85rem; margin-bottom: 16px; border: 1px solid var(--border); background: #0f172a; white-space: pre-wrap; word-break: break-all; }
    .msg.err { border-color: rgba(239,68,68,0.6); color: #fca5a5; }
    .msg.ok { border-color: rgba(34,197,94,0.6); color: #86efac; }
    .badge { padding: 2px 8px; border-radius: 999px; font-size: 0.72rem; font-weight: 600; text-transform: uppercase; }
    .active { background: rgba(34,197,94,0.2); color: var(--green); }
    .frozen, .retired { background: rgba(239,68,68,0.2); color: var(--red); }
    .standby { background: rgba(245,158,11,0.2); color: var(--amber); }
    table { width: 100%; border-collapse: collapse; font-size: 0.84rem; }
    th, td { text-align: left; padding: 9px 6px; border-bottom: 1px solid var(--border); vertical-align: top; }
    th { color: var(--muted); font-weight: 600; }
    .rights label { font-size: 0.8rem; color: var(--muted); display: inline-flex; align-items: center; gap: 4px; margin-right: 10px; }
    .log-line { font-family: monospace; font-size: 0.78rem; padding: 5px 0; border-bottom: 1px dashed var(--border); color: #cbd5e1; }
    .token-box { background: #0f172a; border: 1px solid var(--amber); padding: 10px; border-radius: 8px; margin-top: 10px; font-family: monospace; font-size: 0.82rem; word-break: break-all; }
    .hidden { display: none; }
    .muted { color: var(--muted); font-size: 0.82rem; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>AGENT-HUB // ADMIN CONSOLE</h1>
      <div class="subtitle">Manage nodes, governance edges, tickets &amp; accountability via authenticated API calls</div>
    </div>
    <div class="row" style="margin:0;">
      <a class="nav" href="/governance">Read-Only Topology (/governance)</a>
      <button class="sec" id="refreshBtn" type="button">Refresh</button>
    </div>
  </header>

  <section class="card">
    <h2>1. Session Authentication</h2>
    <div class="row">
      <input id="tokenInput" type="password" placeholder="Paste Owner / Admin Bearer token (kept in memory only)" style="flex:1;min-width:240px;" autocomplete="off" />
      <button id="connectBtn" type="button">Connect</button>
      <button class="sec hidden" id="disconnectBtn" type="button">Disconnect</button>
    </div>
    <div id="sessionInfo" class="muted">Not connected. Token is never stored in URLs, localStorage, or server logs.</div>
  </section>

  <div id="notice" class="msg hidden"></div>

  <div class="grid">
    <section class="card">
      <h2>2. Appoint Node</h2>
      <form id="nodeForm">
        <div class="row">
          <input id="nId" placeholder="node_id (e.g. coder-1)" required />
          <input id="nName" placeholder="Display name" required />
        </div>
        <div class="row">
          <select id="nType">
            <option value="cli_agent">cli_agent</option>
            <option value="cloud_agent">cloud_agent</option>
            <option value="human">human</option>
            <option value="script">script</option>
          </select>
          <input id="nRole" placeholder="Role title" value="Member" style="flex:1;" />
        </div>
        <div class="row rights" id="nRights">
          <label><input type="checkbox" value="execute" checked />execute</label>
          <label><input type="checkbox" value="decide" />decide</label>
          <label><input type="checkbox" value="supervise" />supervise</label>
          <label><input type="checkbox" value="verify" />verify</label>
          <label><input type="checkbox" value="appoint" />appoint</label>
        </div>
        <button type="submit">Create Node &amp; Issue Token</button>
      </form>
      <div id="issuedToken" class="token-box hidden"></div>
    </section>

    <section class="card">
      <h2>3. Add Governance Relation</h2>
      <form id="relForm">
        <div class="row">
          <select id="rSrc" required style="flex:1;"></select>
          <select id="rType">
            <option value="reports_to">reports_to</option>
            <option value="manages">manages</option>
            <option value="audits">audits</option>
            <option value="delegates">delegates</option>
            <option value="escalates_to">escalates_to</option>
          </select>
          <select id="rTgt" required style="flex:1;"></select>
        </div>
        <button type="submit">Add Relation</button>
      </form>
      <div id="relList" style="margin-top:12px;"></div>
    </section>
  </div>

  <section class="card">
    <h2>4. Nodes Directory</h2>
    <table>
      <thead><tr><th>Node ID</th><th>Name</th><th>Type / Role</th><th>Rights</th><th>Status</th><th>Actions</th></tr></thead>
      <tbody id="nodesBody"></tbody>
    </table>
  </section>

  <section class="card">
    <h2>5. Create Ticket</h2>
    <form id="ticketForm">
      <div class="row">
        <input id="tTitle" placeholder="Ticket title" required style="flex:2;min-width:200px;" />
        <select id="tPrio">
          <option value="P2">P2</option>
          <option value="P1">P1</option>
          <option value="P0">P0</option>
        </select>
        <select id="tType">
          <option value="task">task</option>
          <option value="audit">audit</option>
          <option value="escalation">escalation</option>
        </select>
        <select id="tAssignee"><option value="">(Unassigned)</option></select>
      </div>
      <div class="row">
        <textarea id="tDesc" placeholder="Description / acceptance criteria"></textarea>
      </div>
      <button type="submit">Create Ticket</button>
    </form>
  </section>

  <section class="card">
    <div class="row" style="justify-content:space-between;">
      <h2 style="margin:0;">6. Tickets &amp; Quick Actions</h2>
      <select id="statusFilter">
        <option value="">All statuses</option>
        <option value="open">open</option>
        <option value="claimed">claimed</option>
        <option value="in_review">in_review</option>
        <option value="escalated">escalated</option>
        <option value="done">done</option>
        <option value="cancelled">cancelled</option>
      </select>
    </div>
    <table>
      <thead><tr><th>ID</th><th>Prio</th><th>Title</th><th>Status</th><th>Assignee</th><th>Outcome</th><th>Actions</th></tr></thead>
      <tbody id="ticketsBody"></tbody>
    </table>
  </section>

  <section class="card">
    <h2>7. Audit Trail</h2>
    <div id="logsBody"></div>
  </section>

  <script>
    const ALLOWED_NODE_STATUS = new Set(['active', 'standby', 'frozen', 'retired']);
    let currentToken = '';
    let currentActor = null;

    function el(tag, className, text) {
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (text !== undefined && text !== null) node.textContent = String(text);
      return node;
    }

    function showNotice(text, isErr) {
      const box = document.getElementById('notice');
      box.textContent = String(text || '');
      box.className = 'msg ' + (isErr ? 'err' : 'ok');
    }

    function authHeaders() {
      const h = { 'Content-Type': 'application/json' };
      if (currentToken) h['Authorization'] = 'Bearer ' + currentToken;
      return h;
    }

    async function api(method, path, payload) {
      const opts = { method, headers: authHeaders(), credentials: 'same-origin' };
      if (payload !== undefined) opts.body = JSON.stringify(payload);
      const res = await fetch(path, opts);
      let data = {};
      try { data = await res.json(); } catch (_) {}
      if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
      return data;
    }

    function fillNodeSelects(nodes) {
      for (const id of ['rSrc', 'rTgt', 'tAssignee']) {
        const sel = document.getElementById(id);
        const prev = sel.value;
        sel.replaceChildren();
        if (id === 'tAssignee') sel.appendChild(el('option', '', '(Unassigned)'));
        if (id === 'tAssignee') sel.firstChild.value = '';
        for (const n of nodes) {
          if (n.status === 'retired') continue;
          const opt = el('option', '', `${n.node_id} (${n.name})`);
          opt.value = n.node_id;
          sel.appendChild(opt);
        }
        if (prev) sel.value = prev;
      }
    }

    function makeActionBtn(label, cls, onClick) {
      const b = el('button', cls, label);
      b.type = 'button';
      b.style.marginRight = '4px';
      b.style.marginBottom = '4px';
      b.addEventListener('click', onClick);
      return b;
    }

    async function refresh() {
      try {
        const filter = document.getElementById('statusFilter').value;
        const [ov, tk] = await Promise.all([
          api('GET', '/api/governance/overview'),
          api('GET', filter ? '/api/tickets?status=' + encodeURIComponent(filter) : '/api/tickets'),
        ]);
        const nodes = ov.nodes || [];
        fillNodeSelects(nodes);

        const relList = document.getElementById('relList');
        relList.replaceChildren();
        for (const r of (ov.relations || [])) {
          relList.appendChild(el('div', 'muted', `${r.source_node} —[${r.relation_type}]→ ${r.target_node}`));
        }

        const nBody = document.getElementById('nodesBody');
        nBody.replaceChildren();
        for (const n of nodes) {
          const tr = document.createElement('tr');
          tr.appendChild(el('td', '', n.node_id));
          tr.appendChild(el('td', '', n.name));
          tr.appendChild(el('td', '', `${n.node_type} / ${n.role_title}`));
          let rights = [];
          try { rights = JSON.parse(n.rights || '[]'); } catch (_) {}
          tr.appendChild(el('td', '', rights.join(', ')));
          const stTd = document.createElement('td');
          const st = ALLOWED_NODE_STATUS.has(n.status) ? n.status : 'standby';
          stTd.appendChild(el('span', `badge ${st}`, n.status));
          tr.appendChild(stTd);

          const actTd = document.createElement('td');
          if (currentToken && n.node_id !== 'owner') {
            for (const target of ['active', 'standby', 'frozen', 'retired']) {
              if (target === n.status) continue;
              const cls = target === 'active' ? 'ok' : (target === 'standby' ? 'warn' : 'danger');
              actTd.appendChild(makeActionBtn(target, cls, async () => {
                try {
                  await api('POST', `/api/nodes/${encodeURIComponent(n.node_id)}/status`, { status: target });
                  showNotice(`Updated ${n.node_id} -> ${target}`, false);
                  await refresh();
                } catch (err) { showNotice(err.message, true); }
              }));
            }
          } else {
            actTd.appendChild(el('span', 'muted', '-'));
          }
          tr.appendChild(actTd);
          nBody.appendChild(tr);
        }

        const tBody = document.getElementById('ticketsBody');
        tBody.replaceChildren();
        for (const t of (tk.tickets || [])) {
          const tr = document.createElement('tr');
          const idTd = document.createElement('td');
          idTd.appendChild(el('code', '', t.ticket_id));
          tr.appendChild(idTd);
          tr.appendChild(el('td', '', t.priority));
          tr.appendChild(el('td', '', t.title));
          tr.appendChild(el('td', '', t.status));
          tr.appendChild(el('td', '', t.assignee || '-'));
          tr.appendChild(el('td', '', t.outcome_summary || '-'));

          const actTd = document.createElement('td');
          if (currentToken) {
            const doTrans = async (target, askNote) => {
              let note = '';
              if (askNote) {
                note = window.prompt(`Outcome note for ${t.ticket_id} -> ${target}:`, '') || '';
              }
              try {
                await api('POST', `/api/tickets/${encodeURIComponent(t.ticket_id)}/transition`, {
                  status: target, outcome_summary: note,
                });
                showNotice(`${t.ticket_id} -> ${target}`, false);
                await refresh();
              } catch (err) { showNotice(err.message, true); }
            };
            if (t.status === 'open') {
              actTd.appendChild(makeActionBtn('Claim', 'ok', async () => {
                try {
                  await api('POST', `/api/tickets/${encodeURIComponent(t.ticket_id)}/claim`, {});
                  showNotice(`Claimed ${t.ticket_id}`, false);
                  await refresh();
                } catch (err) { showNotice(err.message, true); }
              }));
            }
            if (['open', 'claimed'].includes(t.status)) {
              actTd.appendChild(makeActionBtn('In Review', 'sec', () => doTrans('in_review', true)));
            }
            if (['open', 'claimed', 'in_review'].includes(t.status)) {
              actTd.appendChild(makeActionBtn('Escalate', 'warn', () => doTrans('escalated', true)));
              actTd.appendChild(makeActionBtn('Done', 'ok', () => doTrans('done', true)));
              actTd.appendChild(makeActionBtn('Cancel', 'danger', () => doTrans('cancelled', true)));
            }
            if (['done', 'cancelled'].includes(t.status)) {
              actTd.appendChild(makeActionBtn('Reopen', 'warn', () => doTrans('open', true)));
            }
          } else {
            actTd.appendChild(el('span', 'muted', 'Connect token'));
          }
          tr.appendChild(actTd);
          tBody.appendChild(tr);
        }

        const lBody = document.getElementById('logsBody');
        lBody.replaceChildren();
        for (const l of (ov.logs || [])) {
          const line = el('div', 'log-line');
          line.appendChild(document.createTextNode(`[${l.timestamp || ''}] `));
          line.appendChild(el('strong', '', l.actor_id || ''));
          line.appendChild(document.createTextNode(` :: ${l.action || ''} (${l.target_id || ''}) — ${l.details || ''}`));
          lBody.appendChild(line);
        }
      } catch (err) {
        showNotice('Load failed: ' + err.message, true);
      }
    }

    document.getElementById('connectBtn').addEventListener('click', async () => {
      const tok = document.getElementById('tokenInput').value.trim();
      if (!tok) return showNotice('Please paste a valid Bearer token.', true);
      currentToken = tok;
      try {
        currentActor = await api('GET', '/api/whoami');
        document.getElementById('sessionInfo').textContent =
          `Connected as ${currentActor.node_id} (${currentActor.name}) · rights: ${(currentActor.rights || []).join(', ')}`;
        document.getElementById('tokenInput').value = '';
        document.getElementById('disconnectBtn').classList.remove('hidden');
        showNotice(`Authenticated as ${currentActor.node_id}`, false);
        await refresh();
      } catch (err) {
        currentToken = '';
        currentActor = null;
        showNotice('Authentication failed: ' + err.message, true);
      }
    });

    document.getElementById('disconnectBtn').addEventListener('click', () => {
      currentToken = '';
      currentActor = null;
      document.getElementById('sessionInfo').textContent = 'Disconnected.';
      document.getElementById('disconnectBtn').classList.add('hidden');
      document.getElementById('issuedToken').classList.add('hidden');
      refresh();
    });

    document.getElementById('refreshBtn').addEventListener('click', refresh);
    document.getElementById('statusFilter').addEventListener('change', refresh);

    document.getElementById('nodeForm').addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const rights = [...document.querySelectorAll('#nRights input:checked')].map(i => i.value);
      try {
        const res = await api('POST', '/api/nodes', {
          node_id: document.getElementById('nId').value.trim(),
          name: document.getElementById('nName').value.trim(),
          node_type: document.getElementById('nType').value,
          role_title: document.getElementById('nRole').value.trim(),
          rights,
        });
        const box = document.getElementById('issuedToken');
        box.replaceChildren(
          el('div', '', `Node '${res.node_id}' created. SAVE THIS TOKEN ONCE (shown only now):`),
          el('div', '', res.access_token),
        );
        box.classList.remove('hidden');
        showNotice(`Created node ${res.node_id}`, false);
        ev.target.reset();
        await refresh();
      } catch (err) { showNotice(err.message, true); }
    });

    document.getElementById('relForm').addEventListener('submit', async (ev) => {
      ev.preventDefault();
      try {
        const res = await api('POST', '/api/relations', {
          source_node: document.getElementById('rSrc').value,
          relation_type: document.getElementById('rType').value,
          target_node: document.getElementById('rTgt').value,
        });
        showNotice(`Added relation: ${res.source_node} -> ${res.target_node} (${res.relation_type})`, false);
        await refresh();
      } catch (err) { showNotice(err.message, true); }
    });

    document.getElementById('ticketForm').addEventListener('submit', async (ev) => {
      ev.preventDefault();
      try {
        const res = await api('POST', '/api/tickets', {
          title: document.getElementById('tTitle').value.trim(),
          priority: document.getElementById('tPrio').value,
          ticket_type: document.getElementById('tType').value,
          assignee: document.getElementById('tAssignee').value,
          description: document.getElementById('tDesc').value.trim(),
        });
        showNotice(`Created ticket ${res.ticket_id}`, false);
        ev.target.reset();
        await refresh();
      } catch (err) { showNotice(err.message, true); }
    });

    refresh();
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
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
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
        if not row or not hmac.compare_digest(row["token_hash"], t_hash):
            return None
        node = dict(row)
        if node["status"] != "active":
            return None
        node["rights_list"] = json.loads(node["rights"])
        return node

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/health":
            self._send_json(200, {"status": "ok", "protocol": "Agent-Hub/1.0", "auth_mode": AUTH_MODE})
            return

        conn = get_db()
        try:
            if AUTH_MODE == "strict":
                actor = self._authenticate(conn)
                if not actor:
                    self._send_json(401, {"error": "Unauthorized: valid active Bearer token required in strict mode"})
                    return

            if path in ("/", "/governance", "/admin"):
                page = ADMIN_HTML if path == "/admin" else GOVERNANCE_HTML
                body = page.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/whoami":
                me = self._authenticate(conn)
                if not me:
                    self._send_json(401, {"error": "Unauthorized or inactive/frozen node token"})
                    return
                self._send_json(200, {
                    "node_id": me["node_id"],
                    "name": me["name"],
                    "role_title": me["role_title"],
                    "rights": me["rights_list"],
                })
                return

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
                is_admin = {"decide", "appoint"}.issubset(rights)

                # Reject self-reported identity mismatch (except /api/nodes creation where node_id is the target)
                ignore = ("node_id",) if path == "/api/nodes" else ()
                if err := reject_identity_spoof(data, actor["node_id"], ignore_fields=ignore):
                    self._send_json(err[0], {"error": err[1]})
                    return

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
                    # If ticket is explicitly assigned to someone else while open, disallow unauthorized claim stealing
                    if ticket["status"] == "open" and ticket["assignee"] and ticket["assignee"] != actor["node_id"]:
                        if not rights.intersection({"decide", "appoint"}):
                            self._send_json(403, {"error": f"Permission denied: ticket is assigned to '{ticket['assignee']}'"})
                            return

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
                    log_event(conn, actor["node_id"], "TICKET_CLAIMED", ticket_id, f"{ticket['status']} -> claimed | Takeover={can_takeover}")
                    conn.commit()
                    self._send_json(200, {"ticket_id": ticket_id, "status": "claimed", "assignee": actor["node_id"]})
                    return

                if path.startswith("/api/tickets/") and path.endswith("/transition"):
                    ticket_id = path.split("/")[3]
                    new_status = str(data.get("status", "")).strip()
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
                    ticket = dict(row)
                    current_status = ticket["status"]

                    if new_status == "done" and not rights.intersection({"verify", "decide"}):
                        self._send_json(403, {"error": "Permission denied: 'verify' or 'decide' right required to mark done"})
                        return

                    if not rights.intersection({"execute", "verify", "decide"}):
                        self._send_json(403, {"error": "Permission denied: Read-only node cannot transition ticket state"})
                        return

                    # Accountability check: non-admin/non-verifier may only update tickets assigned to them (or unassigned open tickets)
                    if not rights.intersection({"verify", "decide", "appoint"}):
                        if ticket["assignee"] and ticket["assignee"] != actor["node_id"]:
                            self._send_json(403, {"error": f"Permission denied: ticket is assigned to '{ticket['assignee']}'"})
                            return

                    # Centralized state machine check
                    if err := check_ticket_transition(current_status, new_status, is_admin):
                        self._send_json(err[0], {"error": err[1]})
                        return

                    if next_assignee is not None and next_assignee != "":
                        target_node = conn.execute("SELECT status FROM nodes WHERE node_id = ?", (next_assignee,)).fetchone()
                        if not target_node or target_node["status"] == "retired":
                            self._send_json(400, {"error": f"Invalid or retired assignee node: '{next_assignee}'"})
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
                    log_event(conn, actor["node_id"], "TICKET_TRANSITION", ticket_id, f"-> {new_status} (from {current_status}) | {outcome_summary}")
                    conn.commit()

                    if new_status == "escalated":
                        dispatch_webhook("TICKET_ESCALATED", {"ticket_id": ticket_id, "by": actor["node_id"], "reason": outcome_summary})

                    self._send_json(200, {"ticket_id": ticket_id, "status": new_status})
                    return

                self._send_json(404, {"error": "Unknown API endpoint"})
            finally:
                conn.close()


def main():
    global DB_PATH, WEBHOOK_URL, AUTH_MODE
    parser = argparse.ArgumentParser(description="Agent-Hub Governance State Bus")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Bind port (default: 8080)")
    parser.add_argument("--db", default="org_ledger.db", help="SQLite ledger path")
    parser.add_argument("--webhook", default="", help="Optional external escalation webhook URL")
    parser.add_argument("--auth-mode", choices=("local", "strict"), default=AUTH_MODE, help="Auth mode: local (default) or strict (requires Bearer token on reads & dashboard)")
    parser.add_argument("--allow-non-loopback", action="store_true", help="Explicitly confirm binding to a non-loopback address (use HTTPS reverse proxy)")
    args = parser.parse_args()

    DB_PATH = args.db
    AUTH_MODE = args.auth_mode
    if args.webhook:
        WEBHOOK_URL = args.webhook

    is_loopback = args.host in ("127.0.0.1", "localhost", "::1")
    if not is_loopback:
        if not args.allow_non_loopback:
            sys.exit(f"Refusing to bind non-loopback address {args.host}: use an HTTPS reverse proxy or pass --allow-non-loopback explicitly.")
        if AUTH_MODE != "strict":
            print(f"[SECURITY WARNING] Binding non-loopback {args.host}:{args.port} with --auth-mode=local is NOT safe for untrusted nodes!", file=sys.stderr, flush=True)

    owner_token = init_db()
    print("=" * 64)
    print("  AGENT-HUB GOVERNANCE BUS STARTED")
    print(f"  Topology UI     : http://{args.host}:{args.port}/governance")
    print(f"  Admin Console   : http://{args.host}:{args.port}/admin")
    print(f"  Auth Mode       : {AUTH_MODE}")
    print(f"  Ledger Storage  : {os.path.abspath(DB_PATH)}")
    if AUTH_MODE == "local":
        print("  [NOTE] Local compatibility mode: NOT a security boundary for untrusted nodes.")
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
