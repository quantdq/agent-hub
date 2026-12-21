#!/usr/bin/env python3
"""CLI for Agent-Hub v2.1 asset validation, publishing, migration verification, and maintenance."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from .assets import AssetManager, generate_readme_index, validate_org_pack
from .store import HubStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agent-Hub v2.1 Kernel CLI")
    parser.add_argument("--org-pack", default="./org-pack", help="Path to org-pack directory")
    parser.add_argument("--snapshots", default="./data/snapshots", help="Path to read-only asset snapshots")
    parser.add_argument("--db", default="./data/hub.db", help="Path to SQLite hub.db")

    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("validate", help="Validate org-pack without committing")
    p_pub = sub.add_parser("publish", help="Generate README index, validate, git commit, and snapshot")
    p_pub.add_argument("-m", "--message", default="publish org-pack")
    p_tag = sub.add_parser("weekly-tag", help="Tag active published revision as weekly-YYYYMMDD")
    p_tag.add_argument("yyyymmdd")
    sub.add_parser("verify-chain", help="Verify STATE/decisions.jsonl hash chain")
    p_bak = sub.add_parser("backup-db", help="Create consistent SQLite backup")
    p_bak.add_argument("dest")

    args = parser.parse_args(argv)
    org_pack = Path(args.org_pack)
    snapshots = Path(args.snapshots)
    db_path = Path(args.db)

    if args.cmd == "validate":
        bundle = validate_org_pack(org_pack)
        print(json.dumps({
            "ok": True,
            "roles": sorted(bundle.roles),
            "workflows": sorted(bundle.workflows),
            "knowledge": sorted(bundle.knowledge),
            "file_count": len(bundle.file_hashes),
        }, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "publish":
        mgr = AssetManager(org_pack, snapshots)
        bundle = mgr.publish(args.message)
        print(json.dumps({
            "ok": True,
            "asset_rev": bundle.asset_rev,
            "roles": sorted(bundle.roles),
            "workflows": sorted(bundle.workflows),
            "knowledge": sorted(bundle.knowledge),
            "file_hashes": bundle.file_hashes,
        }, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "weekly-tag":
        mgr = AssetManager(org_pack, snapshots)
        mgr.load_latest()
        tag = mgr.tag_weekly(args.yyyymmdd)
        print(json.dumps({"ok": True, "tag": tag, "asset_rev": mgr.active_rev}, ensure_ascii=False))
        return 0

    if args.cmd == "verify-chain":
        ok, count = HubStore.verify_decisions_chain(org_pack / "STATE" / "decisions.jsonl")
        print(json.dumps({"ok": ok, "entries": count}, ensure_ascii=False))
        return 0 if ok else 1

    if args.cmd == "backup-db":
        store = HubStore(db_path)
        store.backup_to(Path(args.dest))
        print(json.dumps({"ok": True, "backup": str(Path(args.dest).resolve())}, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
