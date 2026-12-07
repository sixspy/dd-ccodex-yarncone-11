"""yc_f11 回归：修复前的旧 schema 数据库必须能幂等迁移到回执口径。

复现的故障：旧库 ``outbound_slips`` 已存在但没有 ``receipt_id`` 列，而建表脚本
里的部分唯一索引先于补列创建，导致启动 ``init_db`` 报
``sqlite3.OperationalError: no such column: receipt_id``。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from backend.db import init_db


_OLD_SCHEMA = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password TEXT NOT NULL,
    display_name TEXT NOT NULL
);
CREATE TABLE yarn_lots (
    id INTEGER PRIMARY KEY,
    lot_code TEXT UNIQUE NOT NULL,
    color_name TEXT NOT NULL,
    fiber_blend TEXT NOT NULL,
    target_twist_cpm REAL NOT NULL,
    moisture_pct REAL NOT NULL,
    colorfast_pending INTEGER NOT NULL DEFAULT 1,
    archived INTEGER NOT NULL DEFAULT 0,
    sale_grade TEXT NOT NULL DEFAULT 'mass',
    upper_meters REAL,
    lower_meters REAL,
    meters_txn_id TEXT,
    vat_code TEXT,
    dye_case_closed INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE outbound_slips (
    id INTEGER PRIMARY KEY,
    lot_id INTEGER NOT NULL,
    slip_code TEXT UNIQUE NOT NULL,
    twist_printed INTEGER NOT NULL DEFAULT 0,
    twist_value REAL,
    dye_stamp_ok INTEGER NOT NULL DEFAULT 0,
    cone_stamp_ok INTEGER NOT NULL DEFAULT 0,
    signed_at TEXT,
    released INTEGER NOT NULL DEFAULT 0
);
"""


def _columns(path: Path, table: str) -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    finally:
        conn.close()


def test_init_db_migrates_legacy_outbound_db(tmp_path: Path):
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.executescript(_OLD_SCHEMA)
    conn.execute(
        "INSERT INTO users(username,password,display_name) VALUES('yarn01','yarn01','络筒一线')"
    )
    conn.execute(
        "INSERT INTO yarn_lots(lot_code,color_name,fiber_blend,target_twist_cpm,moisture_pct,"
        "colorfast_pending,sale_grade,dye_case_closed,status,created_at) "
        "VALUES('YC-2604-01','青瓷色','棉',820.5,6.2,0,'mass',1,'finished','2026-04-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO outbound_slips(lot_id,slip_code,twist_printed,twist_value,"
        "dye_stamp_ok,cone_stamp_ok,signed_at,released) VALUES(1,'OB-OLD-1',1,820.0,1,1,'t',1)"
    )
    conn.commit()
    conn.close()

    # 迁移不得抛错（修复前在这里报 no such column: receipt_id）
    init_db(db)
    init_db(db)  # 幂等：再跑一次也不应出错

    user_cols = _columns(db, "users")
    assert "role" in user_cols
    slip_cols = _columns(db, "outbound_slips")
    assert {"paper_ejected", "ejected_at", "receipt_id", "twist_source"} <= slip_cols

    conn = sqlite3.connect(db)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "print_receipts" in tables
        indexes = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        assert "idx_outbound_slips_receipt" in indexes

        # 旧脏数据：twist_printed=1/twist_value=820 但 paper_ejected 默认 0
        row = conn.execute(
            "SELECT twist_printed,twist_value,paper_ejected FROM outbound_slips WHERE slip_code='OB-OLD-1'"
        ).fetchone()
        assert row == (1, 820.0, 0)

        # 迁移后回执事务所需的写入路径可用
        conn.execute(
            "INSERT INTO print_receipts(receipt_id,slip_code,lot_id,twist_value,actor,role,created_at) "
            "VALUES('RCP-NEW-1','OB-OLD-1',1,820.5,'打印岗·老陈','printer','t')"
        )
        conn.execute(
            "UPDATE outbound_slips SET twist_value=820.5,twist_printed=1,paper_ejected=1,"
            "ejected_at='t',receipt_id='RCP-NEW-1' WHERE slip_code='OB-OLD-1' AND paper_ejected=0"
        )
        conn.commit()
        row = conn.execute(
            "SELECT paper_ejected,receipt_id,twist_value FROM outbound_slips WHERE slip_code='OB-OLD-1'"
        ).fetchone()
        assert row == (1, "RCP-NEW-1", 820.5)
    finally:
        conn.close()
