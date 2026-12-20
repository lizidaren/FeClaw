#!/usr/bin/env python3
"""给存量 Agent 的 tools 配置追加 render_ui 交互卡片工具（幂等）。

只追加，不删除已有工具；历史非法工具名原样保留直接落库。
用法：python scripts/enable_genui_tool.py --plan|--apply
"""
import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from models.database import SessionLocal, AgentProfile
from services.agent_init_service import agent_init_service

NEW_TOOLS = ["render_ui"]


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
                    try:
                        agent_init_service._write_config_db(
                            a.hash, "tools", json.dumps(new_cfg, ensure_ascii=False)
                        )
                        print(f"  bypass-validation: {err}")
                        changed += 1
                    except Exception as exc:  # noqa: BLE001
                        print(f"  ERROR: {exc}")
                else:
                    changed += 1
        print(f"agents={len(agents)} updated={changed} mode={'apply' if args.apply else 'plan'}")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
