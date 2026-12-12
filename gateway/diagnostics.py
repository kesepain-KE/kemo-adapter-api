"""Aggregate persisted upstream attempts without loading request/response bodies."""
from __future__ import annotations

from calendar import monthrange
from concurrent.futures import Future
from copy import deepcopy
from datetime import datetime, time, timedelta, timezone
from functools import lru_cache
import re
from time import monotonic
from zoneinfo import ZoneInfo

import yaml

from gateway.currency import display_cost


_USAGE_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


@lru_cache(maxsize=8192)
def _usage(body):
    # Cache immutable serialized evidence, not totals: updated evidence gets a new key.
    return yaml.load(body, Loader=_USAGE_LOADER)


_USAGE_LINES = re.compile(
    r"^(cached_input_tokens|input_tokens|output_tokens|total_tokens):([^\n]*)$"
    r"|^(?=\S)(?![a-z_][a-z0-9_]*:(?: |$)|- )",
    re.MULTILINE,
)
_USAGE_COUNT = re.compile(r" (?:0|[1-9][0-9]*)")


def _usage_scalars(body):
    if not body:
        return {}
    # Metering dumps a block mapping with plain keys and decimal integers or null.
    fields = _USAGE_LINES.findall(body)
    if len(fields) != 4:
        return _usage(body)
    values = {}
    for name, value in fields:
        if not name or name in values:
            return _usage(body)
        if value == " null":
            values[name] = None
        elif _USAGE_COUNT.fullmatch(value):
            values[name] = int(value)
        else:
            return _usage(body)
    return values


def new_metrics():
    return {
        "calls": 0, "successful": 0, "finished": 0,
        "input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cached_tokens": 0,
        "token_samples": 0, "input_samples": 0, "output_samples": 0, "cache_samples": 0,
        "cache_input_tokens": 0, "cache_hits_for_rate": 0, "latency_sum": 0, "latency_samples": 0,
        "first_token_sum": 0, "first_token_samples": 0,
        "costs": {}, "unknown_cost_calls": 0, "estimated_calls": 0,
    }


def accumulate(metrics, row, usage):
    metrics["calls"] += 1
    metrics["successful"] += row["status"] == "completed"
    metrics["finished"] += row["status"] != "running"
    for name, samples in (("input_tokens", "input_samples"), ("output_tokens", "output_samples"),
                          ("total_tokens", "token_samples"), ("cached_input_tokens", "cache_samples")):
        value = usage.get(name)
        if value is not None:
            metrics["cached_tokens" if name == "cached_input_tokens" else name] += value
            metrics[samples] += 1
    if usage.get("cached_input_tokens") is not None and usage.get("input_tokens") is not None:
        metrics["cache_input_tokens"] += usage["input_tokens"]
        metrics["cache_hits_for_rate"] += usage["cached_input_tokens"]
    for field, prefix in (("latency_ms", "latency"), ("first_token_ms", "first_token")):
        if row[field] is not None:
            metrics[prefix + "_sum"] += row[field]
            metrics[prefix + "_samples"] += 1
    if row["cost"] is None:
        metrics["unknown_cost_calls"] += 1
    else:
        currency = row["currency"]
        metrics["costs"][currency] = metrics["costs"].get(currency, 0) + row["cost"]
    metrics["estimated_calls"] += row["source"] == "estimate"


def finish(metrics, display_currency=None):
    result = {**metrics}
    result["success_rate"] = metrics["successful"] / metrics["finished"] if metrics["finished"] else None
    result["cache_hit_rate"] = metrics["cache_hits_for_rate"] / metrics["cache_input_tokens"] if metrics["cache_input_tokens"] else None
    for prefix in ("latency", "first_token"):
        result[prefix + "_ms"] = metrics[prefix + "_sum"] / metrics[prefix + "_samples"] if metrics[prefix + "_samples"] else None
        del result[prefix + "_sum"]
    for field, samples in (("input_tokens", "input_samples"), ("output_tokens", "output_samples"),
                          ("total_tokens", "token_samples"), ("cached_tokens", "cache_samples")):
        if metrics["calls"] and not metrics[samples]:
            result[field] = None
    if display_currency is not None:
        result["display_cost"] = display_cost(
            metrics["costs"], display_currency,
            approximate=bool(metrics["unknown_cost_calls"] or metrics["estimated_calls"]),
        )
    return result


def _overview_window(db, start, end):
    # Both seeks use attempts_time. A moving clock only invalidates the
    # estimate when it changes which rows are inside the window.
    version, first, last = db.execute("""SELECT
        (SELECT data_version FROM pragma_data_version),
        (SELECT started_at FROM attempts WHERE started_at>=? ORDER BY started_at LIMIT 1),
        (SELECT started_at FROM attempts WHERE started_at<=? ORDER BY started_at DESC LIMIT 1)
    """, (start, end)).fetchone()
    return (db, db.total_changes, version), first, last


def usage_overview(store, period, timezone_name, *, now=None, display_currency="USD"):
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(ZoneInfo(timezone_name))
    if period == "today":
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == "24h":
        start = now - timedelta(hours=24)
    else:
        start = now - timedelta(days=int(period[:-1])) if period != "all" else None
    header = {
        "period": period, "timezone": timezone_name,
        "start": start.isoformat() if start is not None else None, "end": now.isoformat(),
    }
    since = start.astimezone(timezone.utc).isoformat() if start is not None else None
    until = now.astimezone(timezone.utc).isoformat()
    clauses = ["(a.log_type='request' OR a.log_type IS NULL)", "a.started_at<=?"]
    params = [until]
    if since is not None:
        clauses.append("a.started_at>=?")
        params.append(since)
    query = f"""SELECT a.deployment_id,a.upstream_id,a.upstream_name,a.model,a.key_id,a.key_name,a.status,
        a.latency_ms,a.first_token_ms,u.body AS usage,u.source,c.cost,c.currency
        FROM attempts a LEFT JOIN usage_evidence u USING(request_id,attempt_no)
        LEFT JOIN cost_records c USING(request_id,attempt_no) WHERE {' AND '.join(clauses)}
        ORDER BY a.started_at, a.rowid"""
    with store._lock:
        db = store._db
        key = None
        if not db.in_transaction:
            version, first, last = _overview_window(db, since, until)
            key = (version, period, timezone_name, display_currency, first, last)
            cached = getattr(store, "_last_usage_overview", None)
            if cached is not None and cached[0] == key:
                return {**header, **deepcopy(cached[1])}
        providers = db.execute("SELECT id,body FROM upstreams").fetchall()
        keys = db.execute("SELECT id,body FROM downstream_keys").fetchall()
        rows = db.execute(query, params).fetchall()
    total = new_metrics()
    groups = {"provider": {}, "model": {}, "key": {}}
    deployments = set()
    provider_names = {row["id"]: yaml.safe_load(row["body"])["name"] for row in providers}
    key_names = {row["id"]: yaml.safe_load(row["body"]).get("name") for row in keys}
    for row in rows:
        usage = _usage_scalars(row["usage"])
        accumulate(total, row, usage)
        deployments.add(row["deployment_id"])
        for dimension, identity, name in (
            ("provider", row["upstream_id"], row["upstream_name"] or provider_names.get(row["upstream_id"]) or row["upstream_id"]),
            ("model", row["model"], row["model"]),
            ("key", row["key_id"] or "/unattributed", row["key_name"] or key_names.get(row["key_id"])),
        ):
            group = groups[dimension].get(identity)
            if group is None:
                group = groups[dimension][identity] = {"id": identity, **new_metrics()}
            group["name"] = name
            accumulate(group, row, usage)
    result = {
        "summary": {**finish(total, display_currency), "upstream_count": len(groups["provider"]), "deployment_count": len(deployments)},
        "rankings": {dimension: sorted((finish(group, display_currency) for group in values.values()),
                                      key=lambda item: (-item["calls"], item["id"]))
                     for dimension, values in groups.items()},
    }
    if key is not None:
        with store._lock:
            current = (store._db, db.total_changes, db.execute("PRAGMA data_version").fetchone()[0])
            if not db.in_transaction and current == version:
                store._last_usage_overview = key, deepcopy(result)
    return {**header, **result}


# Keep repeat views cheap, while letting the 60-second console poll see new traffic.
_ACTIVITY_FRESH_SECONDS = 45


def request_activity(store, period, timezone_name, *, granularity="day", day=None, now=None, refresh=False):
    now = now or datetime.now(timezone.utc)
    zone = ZoneInfo(timezone_name)
    local_now = now.astimezone(zone)
    today = local_now.date()
    day = day or today
    if period == "month":
        start = day.replace(day=1)
        length = monthrange(start.year, start.month)[1]
    else:
        start = day - timedelta(days=day.weekday())
        length = 182 if period == "26w" else 7
        if period == "26w":
            start -= timedelta(weeks=25)
    end = start + timedelta(days=length)
    until = now.astimezone(timezone.utc).isoformat()
    key = (period, granularity, timezone_name, start, end)
    snapshot = _cached_activity(store, key, until, refresh)
    today = today.isoformat()
    return {
        "period": period, "granularity": granularity, "timezone": timezone_name, "today": today,
        "start": start.isoformat(), "end": (end - timedelta(days=1)).isoformat(),
        "hours" if granularity == "hour" else "days": [
            {**bucket, "future": bucket["date"] > today or (
                bucket["date"] == today and "hour" in bucket and bucket["hour"] > local_now.hour)}
            for bucket in snapshot
        ],
    }


def _cached_activity(store, key, until, refresh):
    with store._activity_lock:
        cached = None if refresh else store._activity_cache.get(key)
        if cached is not None and cached["until"] > until:
            cached = None
        if cached is not None and monotonic() < cached["fresh_until"]:
            return cached["buckets"]
        working = store._activity_loads.get(key)
        if working is None:
            store._activity_loads[key] = future = Future()
    if working is not None:
        snapshot = working.result()
        if snapshot["until"] <= until:
            return deepcopy(snapshot["buckets"])
        return _activity_snapshot(store, key, until, None)["buckets"]
    try:
        snapshot = _activity_snapshot(store, key, until, cached)
        with store._activity_lock:
            store._activity_cache.put(key, snapshot)
    except BaseException as error:
        future.set_exception(error)
        raise
    finally:
        with store._activity_lock:
            del store._activity_loads[key]
    future.set_result(snapshot)
    return deepcopy(snapshot["buckets"])


def _activity_snapshot(store, key, until, cached):
    _, granularity, timezone_name, start, end = key
    zone = ZoneInfo(timezone_name)
    since = datetime.combine(start, time.min, zone).astimezone(timezone.utc).isoformat()
    before = datetime.combine(end, time.min, zone).astimezone(timezone.utc).isoformat()
    query = """SELECT a.started_at,a.status,a.latency_ms,a.first_token_ms,
        u.body AS usage,u.source,c.cost,c.currency FROM attempts a
        LEFT JOIN usage_evidence u USING(request_id,attempt_no)
        LEFT JOIN cost_records c USING(request_id,attempt_no)
        WHERE (a.log_type='request' OR a.log_type IS NULL)
        AND a.started_at>=? AND a.started_at<? AND a.started_at<=?
        ORDER BY a.started_at"""
    with store._lock:
        db = store._db
        version = [db.total_changes, db.execute("PRAGMA data_version").fetchone()[0]]
        # Revalidate expired snapshots without scanning usage when the database is unchanged.
        if cached is not None and cached["version"] == version and db.execute("""SELECT 1 FROM attempts
            WHERE started_at>? AND started_at<=? AND started_at>=? AND started_at<?
            AND (log_type='request' OR log_type IS NULL) LIMIT 1""",
            (cached["until"], until, since, before),
        ).fetchone() is None:
            return {**cached, "until": until, "fresh_until": monotonic() + _ACTIVITY_FRESH_SECONDS}
        rows = db.execute(query, (since, before, until)).fetchall()
    dates = [(start + timedelta(days=index)).isoformat() for index in range((end - start).days)]
    # A repeated DST hour shares one local clock bucket.
    buckets = {(date, hour): new_metrics()
               for date in dates for hour in (range(24) if granularity == "hour" else (None,))}
    for row in rows:
        at = datetime.fromisoformat(row["started_at"]).astimezone(zone)
        bucket = (at.date().isoformat(), at.hour if granularity == "hour" else None)
        usage = _usage_scalars(row["usage"])
        accumulate(buckets[bucket], row, usage)
    return {
        "version": version, "until": until, "fresh_until": monotonic() + _ACTIVITY_FRESH_SECONDS,
        "buckets": [
            {"date": date, **({"hour": hour} if hour is not None else {}),
             **finish(metrics)}
            for (date, hour), metrics in buckets.items()
        ],
    }
