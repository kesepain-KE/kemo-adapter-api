"""Rebuildable hourly statistics. Raw attempts and receipts remain authoritative."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import yaml


FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens", "total_tokens", "reasoning_tokens")
COLUMNS = (*FIELDS, "total_exact", "usage_source", "cost_amount", "cost_currency", "cost_complete")
REQUEST = "(a.log_type='request' OR a.log_type IS NULL)"
HOUR = "substr(started_at,1,13)"
UPDATE = ("UPDATE attempts SET " + ",".join(f"{k}=?" for k in COLUMNS)
          + ",metric_ready=1 WHERE request_id=? AND attempt_no=?")


def decode(body):
    if not body:
        return {}
    if body.startswith("{"):
        try:
            return json.loads(body)
        except ValueError:
            pass
    return yaml.load(body, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))


def values(usage, source, amount, currency, complete):
    exact = "total_tokens" in (usage.get("measurement") or {}).get("exact_fields", [])
    return (*(usage.get(k) for k in FIELDS), int(exact), source, amount, currency, complete)


def install(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(attempts)")}
    types = {"usage_source": "TEXT", "cost_currency": "TEXT", "cost_amount": "REAL",
             "metric_ready": "INTEGER NOT NULL DEFAULT 0"}
    for name in (*COLUMNS, "metric_ready"):
        if name not in columns:
            db.execute(f"ALTER TABLE attempts ADD COLUMN {name} {types.get(name, 'INTEGER')}")
    db.executescript("""
        CREATE INDEX IF NOT EXISTS attempts_response ON attempts(response_id,attempt_no);
        CREATE INDEX IF NOT EXISTS attempts_log_time ON attempts(log_type,started_at DESC,attempt_no DESC);
        CREATE INDEX IF NOT EXISTS attempts_model_time ON attempts(model,started_at DESC,attempt_no DESC);
        CREATE INDEX IF NOT EXISTS attempts_status_time ON attempts(status,started_at DESC,attempt_no DESC);
        CREATE INDEX IF NOT EXISTS pending_metrics ON attempts(metric_ready) WHERE metric_ready=0;
        CREATE TABLE IF NOT EXISTS telemetry_clock(id INTEGER PRIMARY KEY,revision INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS dirty_hours(hour TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS hourly_rollups(hour TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS key_usage_ledger(
            key_id TEXT NOT NULL,currency TEXT NOT NULL,spent REAL NOT NULL,PRIMARY KEY(key_id,currency));
        CREATE TABLE IF NOT EXISTS settled_ids(response_id TEXT PRIMARY KEY) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS finished_admission ON admission(started) WHERE finished=1;
    """)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("INSERT OR IGNORE INTO telemetry_clock VALUES(1,0)").rowcount:
            db.execute(f"INSERT OR IGNORE INTO dirty_hours SELECT DISTINCT {HOUR} FROM attempts")
        for event, refs in (("INSERT", ["new"]), ("DELETE", ["old"]), ("UPDATE", ["old", "new"])):
            markers = "".join(f"INSERT OR IGNORE INTO dirty_hours VALUES(substr({ref}.started_at,1,13));"
                              for ref in refs)
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS attempts_clock_{event} AFTER {event} ON attempts
                BEGIN {markers} UPDATE telemetry_clock SET revision=revision+1; END""")
            for table in ("usage_evidence", "cost_records"):
                ref = refs[-1]
                db.execute(f"""CREATE TRIGGER IF NOT EXISTS invalidate_{table}_{event} AFTER {event} ON {table}
                    BEGIN UPDATE attempts SET metric_ready=0 WHERE request_id={ref}.request_id
                    AND attempt_no={ref}.attempt_no AND metric_ready=1; END""")
            for table in ("upstreams", "downstream_keys"):
                db.execute(f"""CREATE TRIGGER IF NOT EXISTS names_{table}_{event} AFTER {event} ON {table}
                    BEGIN UPDATE telemetry_clock SET revision=revision+1; END""")


def backfill(db, limit=1000):
    rows = db.execute("""SELECT a.request_id,a.attempt_no,u.body,u.source,c.cost,c.currency,c.complete
        FROM attempts a LEFT JOIN usage_evidence u USING(request_id,attempt_no)
        LEFT JOIN cost_records c USING(request_id,attempt_no)
        WHERE a.metric_ready=0 LIMIT ?""", (limit,)).fetchall()
    db.executemany(UPDATE, ((*values(decode(body), source, cost, currency, complete), rid, no)
                            for rid, no, body, source, cost, currency, complete in rows))
    return len(rows)


def archive(db, cutoff, limit=1000):
    # Preserve response-id idempotency indefinitely, and book settled reservations exactly once.
    rows = db.execute("""SELECT response_id,key_id,currency,reserved_cost FROM admission
        WHERE finished=1 AND started<? ORDER BY started,response_id LIMIT ?""", (cutoff, limit)).fetchall()
    if not rows:
        return 0
    ids = [(r[0],) for r in rows]
    db.executemany("INSERT INTO settled_ids VALUES(?)", ids)
    db.execute("""INSERT INTO key_usage_ledger
        SELECT key_id,currency,sum(reserved_cost) FROM
        (SELECT * FROM admission WHERE finished=1 AND started<? ORDER BY started,response_id LIMIT ?)
        GROUP BY key_id,currency ON CONFLICT(key_id,currency) DO UPDATE SET spent=spent+excluded.spent""",
        (cutoff, limit))
    db.executemany("DELETE FROM admission WHERE response_id=?", ids)
    return len(ids)


def bounds(hour):
    start = datetime.fromisoformat(hour).replace(tzinfo=timezone.utc)
    return start.isoformat(), (start + timedelta(hours=1)).isoformat()


# The single MAX selects the last historical labels in each group, including timestamp ties.
GROUPS = f"""SELECT deployment_id,upstream_id,upstream_name,model,key_id,key_name,
    max(started_at || printf('%020d',rowid)) AS last_seen,
    count(*) calls,sum(status='completed') successful,sum(status<>'running') finished,
    coalesce(sum(input_tokens),0) input_tokens,count(input_tokens) input_samples,
    coalesce(sum(output_tokens),0) output_tokens,count(output_tokens) output_samples,
    coalesce(sum(total_tokens),0) total_tokens,count(total_tokens) token_samples,
    coalesce(sum(cached_input_tokens),0) cached_tokens,count(cached_input_tokens) cache_samples,
    coalesce(sum(input_tokens) FILTER(WHERE cached_input_tokens IS NOT NULL),0) cache_input_tokens,
    coalesce(sum(cached_input_tokens) FILTER(WHERE input_tokens IS NOT NULL),0) cache_hits_for_rate,
    total(latency_ms) latency_sum,count(latency_ms) latency_samples,
    total(first_token_ms) first_token_sum,count(first_token_ms) first_token_samples,
    cost_currency currency,sum(cost_amount) cost,count(*)-count(cost_amount) unknown_cost_calls,
    count(*) FILTER(WHERE usage_source='estimate') estimated_calls
    FROM attempts a WHERE {REQUEST} AND started_at>=? AND started_at<?
    GROUP BY deployment_id,upstream_id,model,key_id,cost_currency ORDER BY last_seen"""


def rebuild_hour(db, hour):
    window = bounds(hour)
    if db.execute("""SELECT 1 FROM attempts WHERE metric_ready=0 AND started_at>=?
                     AND started_at<? LIMIT 1""", window).fetchone():
        return False
    rows = [dict(row) for row in db.execute(GROUPS, window)]
    if rows:
        db.execute("INSERT OR REPLACE INTO hourly_rollups VALUES(?,?)",
                   (hour, json.dumps(rows, separators=(",", ":"), ensure_ascii=False)))
    else:
        db.execute("DELETE FROM hourly_rollups WHERE hour=?", (hour,))
    db.execute("DELETE FROM dirty_hours WHERE hour=?", (hour,))
    return True


def read_window(db, since, until, *, zone=None, hourly=False):
    """Only use complete, clean hours that fit a single requested local bucket."""
    first, last = since[:13] if since else "", until[:13]
    dirty = {r[0] for r in db.execute("SELECT hour FROM dirty_hours WHERE hour BETWEEN ? AND ?", (first, last))}
    groups = []
    for hour, payload in db.execute(
            "SELECT hour,payload FROM hourly_rollups WHERE hour BETWEEN ? AND ? ORDER BY hour", (first, last)):
        if hour in dirty or hour == last or hour == first:
            dirty.add(hour)
            continue
        if zone:
            start = datetime.fromisoformat(hour).replace(tzinfo=timezone.utc)
            stop = start + timedelta(hours=1) - timedelta(microseconds=1)
            size = 13 if hourly else 10
            if start.astimezone(zone).isoformat()[:size] != stop.astimezone(zone).isoformat()[:size]:
                dirty.add(hour)
                continue
        groups.append((hour, payload))
    rows = []
    for hour in sorted(dirty):
        lo, hi = bounds(hour)
        rows.extend(db.execute(f"""SELECT a.*,u.body AS usage,u.source,c.cost,c.currency
            FROM attempts a LEFT JOIN usage_evidence u ON a.metric_ready=0 AND u.request_id=a.request_id AND u.attempt_no=a.attempt_no
            LEFT JOIN cost_records c ON a.metric_ready=0 AND c.request_id=a.request_id AND c.attempt_no=a.attempt_no
            WHERE {REQUEST} AND a.started_at>=? AND a.started_at<? AND a.started_at<=?
            ORDER BY a.started_at,a.rowid""", (max(since or lo, lo), hi, until)).fetchall())
    return groups, rows


def expand(snapshot):
    groups, rows = snapshot
    merged = [(row["started_at"], row, None) for row in rows]
    for hour, payload in groups:
        for group in json.loads(payload):
            merged.append((hour + ":00:00+00:00", group, group))
    merged.sort(key=lambda item: item[0])
    for at, row, aggregate in merged:
        if aggregate is None:
            if row["metric_ready"]:
                row = dict(row)
                row.update(source=row["usage_source"], cost=row["cost_amount"], currency=row["cost_currency"])
                usage = row
            else:
                usage = decode(row["usage"])
        else:
            usage = None
        yield at, row, usage
