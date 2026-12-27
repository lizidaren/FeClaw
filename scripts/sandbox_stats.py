#!/usr/bin/env python3
"""打印 AGSX 沙箱观测摘要（与 /internal/metrics/sandbox 同口径）。

用法：
    python scripts/sandbox_stats.py --days 14
    python scripts/sandbox_stats.py --days 7 --json
    python scripts/sandbox_stats.py --database-url mysql+pymysql://...
"""

from __future__ import annotations

import argparse
import json
import os
import sys

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="AGSX sandbox stats")
    parser.add_argument("--days", type=int, default=14, help="统计窗口天数（默认 14）")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    parser.add_argument("--database-url", default="", help="覆盖 DATABASE_URL")
    args = parser.parse_args(argv)

    if args.database_url:
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        engine = create_engine(args.database_url, pool_pre_ping=True)
        Session = sessionmaker(bind=engine)
    else:
        from models.database import SessionLocal as Session

    from services.agsx_sandbox import compute_sandbox_metrics

    db = Session()
    try:
        stats = compute_sandbox_metrics(db, days=args.days)
    finally:
        db.close()

    if args.json:
        print(json.dumps(stats, ensure_ascii=False, default=str, indent=2))
        return 0

    print(f"AGSX sandbox stats (last {stats['days']} days)")
    print(f"  current: {stats['current']}")
    print(f"  fallback_rate: {stats['fallback_rate']}")
    dur = stats["bash_duration_ms"]
    print(f"  bash_duration_ms: count={dur['count']} avg={dur['avg']} p95={dur['p95']}")
    gaps = stats["gaps"]
    print(f"  gaps: count={gaps['count']} p50={gaps['p50']} p90={gaps['p90']} p99={gaps['p99']}")
    for name, cnt in gaps["buckets"].items():
        print(f"    {name}: {cnt}")
    print("  daily:")
    for row in stats["last_14_days"]:
        print(
            f"    {row['day']} bash={row['bash']} bash_bg={row['bash_bg']} "
            f"agents={row['agents']} fallback={row['fallback']} "
            f"pause={row['pause']} kill={row['kill']} resume={row['resume']} "
            f"create={row['create']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
