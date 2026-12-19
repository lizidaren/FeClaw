#!/usr/bin/env python3
"""给 share_mappings 加 revoked_at（软删除列，幂等）。

用法：python scripts/migrate_share_revoke.py --plan|--apply
"""
import argparse
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import inspect, text
from models.database import engine


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    insp = inspect(engine)
    cols = {c["name"] for c in insp.get_columns("share_mappings")}
    if "revoked_at" in cols:
        print("revoked_at: present")
        return 0
    print("revoked_at: missing")
    if args.apply:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE share_mappings ADD COLUMN revoked_at DATETIME NULL"))
        print("applied: revoked_at")
    else:
        print("dry-run: use --apply to add column")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
