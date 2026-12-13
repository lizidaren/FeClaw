#!/usr/bin/env python3
"""邀请码管理脚本（命令行，不在 Web UI）。

用法：

    # 生成一个最多用 1 次的随机码
    python scripts/manage_invite_codes.py --create
    # 生成一个最多用 N 次、带过期日期与备注的码
    python scripts/manage_invite_codes.py --create --max-uses 50 --expires 2026-12-31 --note "班级A"

    # 列出全部邀请码
    python scripts/manage_invite_codes.py --list

    # 禁用某个码
    python scripts/manage_invite_codes.py --disable CODE

随机码用 ``secrets`` 生成（16 字符大写字母数字，去掉易混字符），撞库时重试。
"""

from __future__ import annotations

import argparse
import os
import secrets
import string
import sys
from datetime import datetime

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# 去易混字符（0/O、1/I）的码表
_ALPHABET = "".join(c for c in string.ascii_uppercase + string.digits
                    if c not in "0O1I")


def _generate_code(length: int = 16) -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(length))


def _parse_expires(value: str):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise SystemExit(f"ERROR: --expires 必须是 YYYY-MM-DD，得到 {value!r}")


def _connect_db():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    url = os.environ.get("DATABASE_URL") or "mysql+pymysql://root:@localhost:3306/FeClaw"
    engine = create_engine(url, pool_pre_ping=True)
    return engine, sessionmaker(bind=engine)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="FeClaw 邀请码管理")
    parser.add_argument("--create", action="store_true", help="生成随机邀请码并打印")
    parser.add_argument("--max-uses", type=int, default=1, help="每个码最多使用次数（默认 1）")
    parser.add_argument("--expires", default="", help="过期日期 YYYY-MM-DD（可空 = 永不过期）")
    parser.add_argument("--note", default="", help="备注")
    parser.add_argument("--list", action="store_true", help="列出全部邀请码")
    parser.add_argument("--disable", default="", help="禁用指定 CODE")
    args = parser.parse_args(argv)

    engine, session_factory = _connect_db()

    # 确保表存在（幂等；只建缺失表）
    from models.database import load_all_models
    from models.orm import Base
    load_all_models(strict=True)
    Base.metadata.tables["invite_codes"].create(bind=engine, checkfirst=True)

    from models.student_verification import InviteCode

    db = session_factory()
    try:
        if args.create:
            max_uses = max(1, int(args.max_uses or 1))
            expires_at = _parse_expires(args.expires)
            note = (args.note or "").strip() or None
            for _ in range(10):
                code = _generate_code()
                if db.query(InviteCode).filter(InviteCode.code == code).first() is None:
                    break
            else:
                print("ERROR: 生成邀请码连续撞库，请重试", file=sys.stderr)
                return 1
            row = InviteCode(
                code=code,
                max_uses=max_uses,
                used_count=0,
                expires_at=expires_at,
                is_active=True,
                note=note,
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            )
            db.add(row)
            db.commit()
            print(f"created code: {code}  (max_uses={max_uses}, expires={args.expires or '-'})")
            return 0

        if args.list:
            rows = db.query(InviteCode).order_by(InviteCode.id.desc()).all()
            print(f"invite codes: {len(rows)}")
            for r in rows:
                print(f"  {r.code}  used={r.used_count}/{r.max_uses} "
                      f"active={bool(r.is_active)} expires={r.expires_at} note={r.note or ''}")
            return 0

        if args.disable:
            row = db.query(InviteCode).filter(InviteCode.code == args.disable).first()
            if row is None:
                print(f"ERROR: code {args.disable!r} not found", file=sys.stderr)
                return 1
            row.is_active = False
            row.updated_at = datetime.utcnow()
            db.commit()
            print(f"disabled: {row.code}")
            return 0

        parser.print_help()
        return 1
    finally:
        db.close()
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
