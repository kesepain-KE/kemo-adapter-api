"""Offline maintenance. Only run after draining and stopping the sole gateway writer."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
import math
from pathlib import Path
import shutil
import sqlite3
import time
from uuid import uuid4

from storage import details, telemetry


DATABASES = ("gateway.sqlite3", "details/attempt_details.sqlite3", "executions/executions.sqlite3")


def check(db):
    if db.execute("PRAGMA quick_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
        raise RuntimeError("存储完整性检查失败")


def require_offline(root: Path):
    from core.restart_control import RestartPaths, process_exists, read_json

    if root.name != "data":
        return
    paths = RestartPaths(root.resolve().parent)
    pid = (read_json(paths.pid) or {}).get("pid")
    if isinstance(pid, int) and process_exists(pid):
        raise RuntimeError("网关仍在运行，请先排空请求并停机再迁移")


def snapshot(root: Path, names=DATABASES):
    require_offline(root)
    sources = [name for name in names if (root / name).is_file()]
    size = sum((root / name).stat().st_size for name in sources)
    if shutil.disk_usage(root).free < size * 3 + 64 * 1024**2:
        raise OSError("日志迁移空间不足，需要预留备份和重建空间")
    folder = root / "migration-backups" / (datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:8])
    folder.mkdir(parents=True, mode=0o700)
    for name in sources:
        target = folder / name
        target.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(root / name)) as source:
            # Compact snapshots include committed WAL frames but not the unused pages.
            source.execute("VACUUM INTO ?", (str(target),))
        with closing(sqlite3.connect(target)) as backup:
            check(backup)
    (folder / "snapshot.json").write_text(json.dumps(sources), encoding="utf-8")
    return folder


def balances(db):
    return dict(db.execute("""SELECT key_id,sum(amount) FROM (
        SELECT key_id,reserved_cost amount FROM admission
        UNION ALL SELECT key_id,spent FROM key_usage_ledger) GROUP BY key_id"""))


def optimize(root: Path):
    from gateway.store import Store

    folder = snapshot(root)
    with closing(Store(root, backed_up=True)) as store:
        db = store._db
        before = balances(db)
        count = db.execute("SELECT count(*) FROM cold.attempt_details").fetchone()[0]
        with store.transaction():
            archived = telemetry.archive(db, time.time() - 86400, -1)
            after = balances(db)
            if before.keys() != after.keys() or not all(
                    math.isclose(amount, after[key], abs_tol=1e-10, rel_tol=1e-12) for key, amount in before.items()):
                raise RuntimeError("密钥账本不平，归档已回滚")
        cursor = 0
        while cursor is not None:
            cursor = details.compact_batch(db, cursor)
        if db.execute("SELECT count(*) FROM cold.attempt_details").fetchone()[0] != count:
            raise RuntimeError("迁移前后详情数量不符")
    sizes = {}
    for name in DATABASES:
        path = root / name
        if not path.is_file():
            continue
        with closing(sqlite3.connect(path)) as db:
            check(db)
            if db.execute("PRAGMA auto_vacuum").fetchone()[0] != 2 or db.execute("PRAGMA freelist_count").fetchone()[0]:
                db.execute("PRAGMA auto_vacuum=INCREMENTAL")
                db.execute("VACUUM")
            check(db)
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        sizes[name] = path.stat().st_size
    report = {"archived": archived, "details": count, "bytes": sizes}
    (folder / "verified.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return folder
