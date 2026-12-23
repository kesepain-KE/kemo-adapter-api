from contextlib import closing
from datetime import datetime, timezone
import json
import os
import sqlite3
from types import SimpleNamespace
import zlib

import pytest

from gateway.access.keys import KeyPolicyError, KeyService
from gateway.diagnostics import usage_overview
from gateway.store import Store
from storage import details, maintenance, telemetry


def attempt(db, identity, key="k"):
    db.execute("""INSERT INTO attempts(request_id,attempt_no,response_id,deployment_id,upstream_id,
        model,key_id,started_at,status,price,log_type) VALUES(?,1,?,'d','u','m',?,
        '2026-01-05T01:20:00+00:00','completed','{}','request')""", (identity, identity, key))


def test_offline_migration_resumes_after_cold_copy_and_preserves_bytes(tmp_path):
    raw = json.dumps({"text": "abc" * 90000}).encode()
    with closing(sqlite3.connect(tmp_path / "gateway.sqlite3")) as db, db:
        db.execute("CREATE TABLE attempt_details(request_id TEXT,attempt_no INTEGER,body TEXT)")
        db.execute("INSERT INTO attempt_details VALUES('a',1,?)", (zlib.compress(raw),))
        db.execute("INSERT INTO attempt_details VALUES('b',1,'value: old')")
    folder = tmp_path / "details"
    folder.mkdir()
    cold = folder / "attempt_details.sqlite3"
    with closing(sqlite3.connect(cold)) as db, db:
        db.execute("""CREATE TABLE attempt_details(request_id TEXT,attempt_no INTEGER,body BLOB,
                    PRIMARY KEY(request_id,attempt_no))""")
        db.execute("INSERT INTO attempt_details VALUES('a',1,?)", (zlib.compress(raw),))
    with closing(Store(tmp_path)) as store:
        with store.transaction() as db:
            attempt(db, "a")
            attempt(db, "b")
    snapshot, = (tmp_path / "migration-backups").iterdir()
    with closing(sqlite3.connect(snapshot / "gateway.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM attempt_details").fetchone()[0] == 2
    for _ in range(2):
        report = maintenance.optimize(tmp_path)
        assert json.loads((report / "verified.json").read_text())["details"] == 2
        with closing(Store(tmp_path)) as store:
            assert store.attempt_detail("a", 1) == json.loads(raw)
            assert store.attempt_detail("b", 1) == {"value": "old"}
            assert store._db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
    cold.rename(folder / "detached.sqlite3")
    with pytest.raises(RuntimeError, match="缺少日志详情库"):
        Store(tmp_path)


def test_blocks_respect_identity_and_survive_until_last_reference(tmp_path):
    raw = b"x" * (3 * details.BLOCK)
    with closing(Store(tmp_path)) as store, store.transaction() as db:
        for name, scope in (("a", "one"), ("b", "one"), ("c", "two")):
            packed = details.pack(raw, scope)
            details.insert(db, name, 1, packed)
            assert details.unpack(db, packed[0], scope) == raw
        with pytest.raises(ValueError, match="校验失败"):
            details.unpack(db, packed[0], "one")
        for name, count in (("a", 2), ("b", 1), ("c", 0)):
            db.execute("DELETE FROM cold.attempt_details WHERE request_id=?", (name,))
            assert db.execute("SELECT count(*) FROM cold.blocks").fetchone()[0] == count


def test_archiving_preserves_budget_inflight_reservations_and_duplicate_guard(tmp_path):
    with closing(Store(tmp_path)) as store:
        with store.transaction() as db:
            db.execute("""INSERT INTO downstream_keys(id,prefix,key_hash,body,created_at)
                VALUES('k','p','h','budget: 10','today')""")
            db.executemany("INSERT INTO admission VALUES('k',?,?,0,?,'USD',?)", [
                ("old", 1, 8, 1), ("pending", 2, 1, 0), ("recent", 100, 0, 1)])
            assert telemetry.archive(db, 50) == 1
            assert telemetry.archive(db, 50) == 0
            assert maintenance.balances(db) == {"k": 9}
            assert {r[0] for r in db.execute("SELECT response_id FROM admission")} == {"pending", "recent"}
        keys = KeyService(store, None)
        ctx = SimpleNamespace(gateway_key_id="k", response_id="old")
        keys.admit(ctx, None, [])
        ctx.response_id = "new"
        model = SimpleNamespace(task="llm", declaration=lambda: SimpleNamespace(
            limits=SimpleNamespace(context_window=2)))
        deployment = SimpleNamespace(price=SimpleNamespace(
            currency="USD", input_per_million=1000000, output_per_million=1000000))
        with pytest.raises(KeyPolicyError, match="预算不足"):
            keys.admit(ctx, model, [deployment])


def test_clean_rollup_and_late_evidence_match_direct_scan(tmp_path):
    now = datetime(2026, 1, 6, tzinfo=timezone.utc)
    with closing(Store(tmp_path)) as store:
        with store.transaction() as db:
            attempt(db, "a")
            attempt(db, "b")
            db.execute("INSERT INTO usage_evidence VALUES('a',1,'exact','total_tokens: 25')")
            db.execute("INSERT INTO cost_records VALUES('b',1,0.1,'USD',1)")
        before = usage_overview(store, "all", "UTC", now=now)
        store.refresh_metrics()
        assert len(telemetry.read_window(db, None, now.isoformat())[0]) == 1
        assert usage_overview(store, "all", "UTC", now=now) == before
        with store.transaction() as db:
            db.execute("UPDATE usage_evidence SET body='total_tokens: 30'")
        assert usage_overview(store, "all", "UTC", now=now)["summary"]["total_tokens"] == 30
        store.refresh_metrics()
        assert usage_overview(store, "all", "UTC", now=now)["summary"]["total_tokens"] == 30


def test_migration_refuses_running_gateway_and_does_not_change_legacy_table(tmp_path):
    from core.restart_control import RestartPaths, atomic_json

    root = tmp_path / "data"
    root.mkdir()
    with closing(sqlite3.connect(root / "gateway.sqlite3")) as db:
        db.execute("CREATE TABLE attempt_details(request_id TEXT,attempt_no INTEGER,body TEXT)")
    paths = RestartPaths(tmp_path)
    paths.directory.mkdir(parents=True)
    atomic_json(paths.pid, {"pid": os.getpid()})
    with pytest.raises(RuntimeError, match="网关仍在运行"):
        Store(root)
    with pytest.raises(RuntimeError, match="网关仍在运行"):
        maintenance.optimize(root)
    assert not (root / "details").exists()
    with closing(sqlite3.connect(root / "gateway.sqlite3")) as db:
        assert db.execute("SELECT COUNT(*) FROM attempt_details").fetchone()[0] == 0
