#!/usr/bin/env python3
"""FeClaw MySQL 每日备份 → 腾讯云 COS（保留 180 天）。

- `mysqldump --single-transaction` 导出 FeClaw 主库；
- gzip 校验 + 表数量核对 + 临时库恢复校验（默认开启）；
- 上传 COS `feclaw-db-backup/YYYY/MM/`；
- 删除 COS 上超过 30 天的备份，本机只留 7 天。

运行身份：root（使用 MySQL root socket，不落密码）。由 systemd timer 调用。
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ENV_FILE = REPO / ".env"
LOCAL_DIR = Path("/home/ubuntu/backups/feclaw-db")
COS_PREFIX = "feclaw-db-backup/"
RETENTION_DAYS = 180
LOCAL_KEEP_DAYS = 7
VERIFY_DB = "feclaw_backup_verify"


def load_env() -> dict:
    env = {}
    if not ENV_FILE.exists():
        return env
    for line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def db_name(env: dict) -> str:
    url = env.get("DATABASE_URL", "")
    m = re.search(r"/([^/?]+)(?:\?|$)", url)
    return m.group(1) if m else "feclaw"


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def mysql_scalar(sql: str) -> str:
    r = run(["mysql", "-N", "-B", "-e", sql])
    if r.returncode != 0:
        raise RuntimeError(f"mysql failed: {r.stderr[:300]}")
    return r.stdout.strip()


def dump(db: str, out: Path) -> int:
    """mysqldump | gzip；返回 dump 内 CREATE TABLE 数。"""
    dump_cmd = [
        "mysqldump", "--single-transaction", "--quick", "--routines",
        "--triggers", "--no-tablespaces", "--set-gtid-purged=OFF", db,
    ]
    with open(out, "wb") as f:
        p1 = subprocess.Popen(dump_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        p2 = subprocess.Popen(["gzip", "-9"], stdin=p1.stdout, stdout=f, stderr=subprocess.PIPE)
        if p1.stdout:
            p1.stdout.close()
        p2.communicate()
        err1 = p1.stderr.read().decode("utf-8", "replace") if p1.stderr else ""
        rc1 = p1.wait()
        if rc1 != 0 or p2.returncode != 0:
            raise RuntimeError(f"mysqldump failed rc={rc1}/{p2.returncode}: {err1[:400]}")
    # gzip integrity
    r = run(["gzip", "-t", str(out)])
    if r.returncode != 0:
        raise RuntimeError("gzip integrity check failed")
    # count CREATE TABLE
    r = run(["bash", "-c", f"zcat {str(out)!r} | grep -c '^CREATE TABLE' || true"])
    return int((r.stdout or "0").strip() or 0)


def verify_restore(path: Path, expected_tables: int) -> int:
    """恢复到临时库并核对表数量；失败抛异常。"""
    run(["mysql", "-e", f"DROP DATABASE IF EXISTS `{VERIFY_DB}`"])
    run(["mysql", "-e", f"CREATE DATABASE `{VERIFY_DB}` CHARACTER SET utf8mb4"])
    try:
        r = run(["bash", "-c", f"zcat {str(path)!r} | mysql {VERIFY_DB}"])
        if r.returncode != 0:
            raise RuntimeError(f"restore failed: {r.stderr[:400]}")
        n = int(mysql_scalar(
            f"SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='{VERIFY_DB}'"
        ))
        if n != expected_tables:
            raise RuntimeError(f"restored tables={n}, expected={expected_tables}")
        return n
    finally:
        run(["mysql", "-e", f"DROP DATABASE IF EXISTS `{VERIFY_DB}`"])


def upload(env: dict, path: Path, key: str) -> None:
    from qcloud_cos import CosConfig, CosS3Client

    region = env.get("TENCENT_COS_REGION", "ap-guangzhou")
    bucket = env["TENCENT_COS_BUCKET"]
    cfg = CosConfig(
        Region=region,
        SecretId=env["TENCENT_COS_SECRET_ID"],
        SecretKey=env["TENCENT_COS_SECRET_KEY"],
        Scheme="https",
    )
    client = CosS3Client(cfg)
    client.upload_file(
        Bucket=bucket, Key=key, LocalFilePath=str(path),
        PartSize=1, MAXThread=5,
    )
    meta = client.head_object(Bucket=bucket, Key=key)
    if int(meta.get("Content-Length", 0)) != path.stat().st_size:
        raise RuntimeError("COS size mismatch after upload")


def prune_cos(env: dict) -> int:
    from qcloud_cos import CosConfig, CosS3Client

    region = env.get("TENCENT_COS_REGION", "ap-guangzhou")
    bucket = env["TENCENT_COS_BUCKET"]
    client = CosS3Client(CosConfig(
        Region=region, SecretId=env["TENCENT_COS_SECRET_ID"],
        SecretKey=env["TENCENT_COS_SECRET_KEY"], Scheme="https",
    ))
    cutoff = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
    deleted = 0
    marker = ""
    while True:
        resp = client.list_objects(
            Bucket=bucket, Prefix=COS_PREFIX, Marker=marker, MaxKeys=1000
        )
        for item in resp.get("Contents", []):
            lm = item.get("LastModified", "")
            try:
                dt = datetime.strptime(lm, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
                    tzinfo=timezone.utc
                )
            except ValueError:
                continue
            if dt < cutoff:
                client.delete_object(Bucket=bucket, Key=item["Key"])
                deleted += 1
        if str(resp.get("IsTruncated", "false")).lower() == "true":
            marker = resp.get("NextMarker", "")
            if not marker:
                break
        else:
            break
    return deleted


def prune_local() -> int:
    if not LOCAL_DIR.exists():
        return 0
    cutoff = time.time() - LOCAL_KEEP_DAYS * 86400
    deleted = 0
    for p in LOCAL_DIR.glob("feclaw-*.sql.gz"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                deleted += 1
        except OSError:
            pass
    return deleted


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-restore-verify", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    env = load_env()
    missing = [k for k in ("TENCENT_COS_SECRET_ID", "TENCENT_COS_SECRET_KEY",
                           "TENCENT_COS_BUCKET") if not env.get(k)]
    if missing:
        print(json.dumps({"ok": False, "error": "missing env: " + ",".join(missing)}))
        return 2

    db = db_name(env)
    expected = int(mysql_scalar(
        f"SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='{db}'"
    ))
    if expected <= 0:
        raise RuntimeError(f"database {db} has no tables")

    LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    name = f"feclaw-{now.strftime('%Y%m%d-%H%M%S')}.sql.gz"
    out = LOCAL_DIR / name
    try:
        tables = dump(db, out)
        if tables != expected:
            raise RuntimeError(f"dump tables={tables}, expected={expected}")
        restored = None
        if not args.no_restore_verify:
            restored = verify_restore(out, expected)
        size = out.stat().st_size
        key = f"{COS_PREFIX}{now.strftime('%Y/%m')}/{name}"
        if not args.dry_run:
            upload(env, out, key)
        # 清理失败只告警，不影响"本次备份已成功"的结论（边界 2）。
        deleted_cos = 0
        deleted_local = 0
        prune_warnings = []
        if not args.dry_run:
            try:
                deleted_cos = prune_cos(env)
            except Exception as exc:  # noqa: BLE001
                prune_warnings.append(f"cos_prune: {type(exc).__name__}")
            try:
                deleted_local = prune_local()
            except Exception as exc:  # noqa: BLE001
                prune_warnings.append(f"local_prune: {type(exc).__name__}")
        payload = {
            "ok": True, "db": db, "file": name, "size": size,
            "tables": tables, "restored_tables": restored,
            "key": key, "deleted_cos": deleted_cos, "deleted_local": deleted_local,
        }
        if prune_warnings:
            payload["prune_warnings"] = prune_warnings
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                         ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
