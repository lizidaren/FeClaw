#!/usr/bin/env python3
"""给老 Agent 的 tools 配置默认加上分享管理工具（幂等）。

将 list_share_links / revoke_share_link 加入 enabled；不删除已有工具。
用法：python scripts/enable_share_manage_tools.py --plan|--apply
"""
import argparse
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from models.database import SessionLocal, AgentProfile
from services.agent_init_service import agent_init_service

NEW_TOOLS = ["list_share_links", "revoke_share_link"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    db = SessionLocal()
    try:
        agents = db.query(AgentProfile).all()
        changed = 0
        for a in agents:
            cfg = agent_init_service.load_agent_tools(a.hash) or {}
            enabled = list(cfg.get("enabled") or [])
            missing = [t for t in NEW_TOOLS if t not in enabled]
            if not missing:
                continue
            enabled.extend(missing)
            new_cfg = dict(cfg)
            new_cfg["enabled"] = enabled
            print(f"{a.hash}: add {missing}")
            if args.apply:
                ok, err = agent_init_service.save_agent_tools(a.hash, new_cfg)
                if not ok:
                    print(f"  ERROR: {err}")
                else:
                    changed += 1
        print(f"agents={len(agents)} updated={changed} mode={'apply' if args.apply else 'plan'}")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
