"""Cold diagnostics. Blocks are shared only within a downstream identity."""
from __future__ import annotations

import hashlib
import sqlite3
import zlib
from pathlib import Path

BLOCK = 64 * 1024
MAGIC = b"KDL1"
MAX_BLOCKED = 64 * 1024 * 1024


def pack(raw: bytes, scope: str):
    if not 2 * BLOCK <= len(raw) <= MAX_BLOCKED:
        return zlib.compress(raw), {}
    blocks, refs = {}, bytearray(MAGIC)
    prefix = scope.encode() + b"\0"
    for pos in range(0, len(raw), BLOCK):
        part = raw[pos:pos + BLOCK]
        digest = hashlib.sha256(prefix + part).digest()
        refs.extend(digest)
        if digest not in blocks:
            blocks[digest] = zlib.compress(part, 3)
    return bytes(refs), blocks


def insert(db, identity, number, packed):
    body, blocks = packed
    db.execute("INSERT INTO cold.attempt_details VALUES(?,?,?)", (identity, number, body))
    for digest, payload in blocks.items():
        db.execute("INSERT OR IGNORE INTO cold.blocks VALUES(?,?)", (digest, payload))
        db.execute("INSERT INTO cold.block_refs VALUES(?,?,?)", (identity, number, digest))


def unpack(db, body, scope):
    if not isinstance(body, bytes) or not body.startswith(MAGIC):
        return zlib.decompress(body) if isinstance(body, bytes) else body
    refs = memoryview(body)[len(MAGIC):]
    if not refs or len(refs) % 32 or len(refs) > MAX_BLOCKED // BLOCK * 32:
        raise ValueError("无效的日志块索引")
    raw = bytearray()
    for i in range(0, len(refs), 32):
        digest = refs[i:i+32]
        row = db.execute("SELECT payload FROM cold.blocks WHERE digest=?", (digest,)).fetchone()
        if not row:
            raise ValueError("日志内容块缺失")
        decoder = zlib.decompressobj()
        chunk = decoder.decompress(row[0], BLOCK + 1)
        if (not decoder.eof or decoder.unused_data or len(chunk) > BLOCK or
                hashlib.sha256(scope.encode() + b"\0" + chunk).digest() != digest):
            raise ValueError("日志内容块校验失败")
        raw.extend(chunk)
    return bytes(raw)


def attach(db: sqlite3.Connection, root: Path):
    folder = root / "details"
    folder.mkdir(exist_ok=True)
    path = folder / "attempt_details.sqlite3"
    legacy = db.execute("SELECT 1 FROM main.sqlite_master WHERE name='attempt_details'").fetchone()
    bound = db.execute("SELECT id FROM main.detail_store").fetchone()
    if bound and not path.is_file():
        raise RuntimeError("缺少日志详情库，请同时恢复主库与 data/details")
    db.execute("ATTACH DATABASE ? AS cold", (str(path),))
    db.executescript("""
        PRAGMA cold.auto_vacuum=INCREMENTAL;
        PRAGMA cold.journal_mode=WAL;
        PRAGMA cold.synchronous=FULL;
        CREATE TABLE IF NOT EXISTS cold.identity(id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS cold.attempt_details(
            request_id TEXT NOT NULL,attempt_no INTEGER NOT NULL,body BLOB NOT NULL,
            PRIMARY KEY(request_id,attempt_no));
        CREATE TABLE IF NOT EXISTS cold.blocks(digest BLOB PRIMARY KEY,payload BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS cold.block_refs(
            request_id TEXT NOT NULL,attempt_no INTEGER NOT NULL,digest BLOB NOT NULL REFERENCES blocks,
            PRIMARY KEY(request_id,attempt_no,digest),
            FOREIGN KEY(request_id,attempt_no) REFERENCES attempt_details ON DELETE CASCADE) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS cold.block_users ON block_refs(digest);
        CREATE TRIGGER IF NOT EXISTS cold.release_block AFTER DELETE ON block_refs BEGIN
            DELETE FROM blocks WHERE digest=old.digest AND NOT EXISTS(
                SELECT 1 FROM block_refs WHERE digest=old.digest);
        END;
    """)
    identity = db.execute("SELECT id FROM cold.identity").fetchone()
    if bound and (not identity or bound[0] != identity[0]):
        raise RuntimeError("主库与日志详情库不匹配")
    if not bound and db.execute("SELECT 1 FROM cold.attempt_details LIMIT 1").fetchone():
        if not legacy or db.execute("""SELECT 1 FROM cold.attempt_details c LEFT JOIN main.attempt_details a
                                       USING(request_id,attempt_no) WHERE a.body IS NOT c.body LIMIT 1""").fetchone():
            raise RuntimeError("详情库包含不属于当前主库的日志，请恢复匹配的备份")
    if not identity:
        with db:
            db.execute("INSERT INTO cold.identity VALUES(lower(hex(randomblob(16))))")
    if legacy:
        # Separate durable copy and cutover: WAL does not promise atomicity across files.
        with db:
            db.execute("""INSERT OR IGNORE INTO cold.attempt_details
                          SELECT request_id,attempt_no,body FROM main.attempt_details""")
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("""SELECT 1 FROM main.attempt_details a LEFT JOIN cold.attempt_details c
                             USING(request_id,attempt_no) WHERE c.body IS NOT a.body LIMIT 1""").fetchone():
                raise RuntimeError("详情库迁移校验失败，原表未删除")
            db.execute("DROP TABLE main.attempt_details")
            db.execute("INSERT OR IGNORE INTO main.detail_store SELECT id FROM cold.identity")
    elif not bound:
        with db:
            db.execute("INSERT INTO main.detail_store SELECT id FROM cold.identity")


def compact_batch(db, after, limit=12):
    """Offline, resumable repacking of existing compressed logs without re-serializing them."""
    rows = db.execute("""SELECT d.rowid,d.request_id,d.attempt_no,d.body,COALESCE(a.key_id,'')
        FROM cold.attempt_details d JOIN main.attempts a USING(request_id,attempt_no)
        WHERE d.rowid>? AND length(d.body)>=? AND typeof(d.body)='blob' AND substr(d.body,1,4)<>?
        ORDER BY d.rowid LIMIT ?""", (after, BLOCK, MAGIC, limit)).fetchall()
    for position, identity, number, body, scope in rows:
        decoder = zlib.decompressobj()
        raw = decoder.decompress(body, MAX_BLOCKED + 1)
        if not decoder.eof or decoder.unused_data or not 2 * BLOCK <= len(raw) <= MAX_BLOCKED:
            continue
        packed = pack(raw, scope)
        with db:
            if db.execute("DELETE FROM cold.attempt_details WHERE request_id=? AND attempt_no=? AND body=?",
                          (identity, number, body)).rowcount:
                insert(db, identity, number, packed)
                if unpack(db, packed[0], scope) != raw:
                    raise ValueError("历史日志压缩校验失败")
    return rows[-1][0] if rows else None
