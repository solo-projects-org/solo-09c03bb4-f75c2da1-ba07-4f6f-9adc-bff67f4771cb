"""SQLite 连接管理与建表。

核心表：
- job             一次校对任务（一段录音），含时长与两侧标注版本号
- annotation      标注区间（按 job + 标注员 A/B + 版本）
- adjudication    审核员裁决（区间 + 裁决时的双侧原判快照，支持作废标记）
- prediction_set  一次「新旧两版预测」上传批次（两份 CSV 同批提交，失败整批回滚）
- prediction      该批次内 old/new 两侧的预测区间
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

from flask import Flask, current_app, g

SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS job (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    duration_ms     INTEGER NOT NULL,                  -- 录音毫秒时长（全段 [0, duration_ms)）
    version_a       INTEGER NOT NULL DEFAULT 0,        -- A 侧当前表版本
    version_b       INTEGER NOT NULL DEFAULT 0,        -- B 侧当前表版本
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS annotation (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      INTEGER NOT NULL REFERENCES job(id),
    annotator   TEXT NOT NULL CHECK (annotator IN ('A', 'B')),
    version     INTEGER NOT NULL,
    start_ms    INTEGER NOT NULL,
    end_ms      INTEGER NOT NULL,
    label       TEXT NOT NULL CHECK (label IN ('voice', 'silence')),
    UNIQUE (job_id, annotator, version, start_ms, end_ms)
);
CREATE INDEX IF NOT EXISTS idx_annotation_lookup
    ON annotation (job_id, annotator, version);

CREATE TABLE IF NOT EXISTS adjudication (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      INTEGER NOT NULL REFERENCES job(id),
    start_ms    INTEGER NOT NULL,
    end_ms      INTEGER NOT NULL,
    label       TEXT NOT NULL CHECK (label IN ('voice', 'silence')),
    -- 裁决时该区间上 A/B 两侧的原始标签（缺标的一侧为 NULL），作为保留裁决的比对依据
    basis_a     TEXT,
    basis_b     TEXT,
    active      INTEGER NOT NULL DEFAULT 1,            -- 1 有效；0 已作废（永不恢复）
    void_reason TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    voided_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_adjudication_job ON adjudication (job_id, active);

-- 一次「新旧两版预测」上传：两份 CSV 必须同批有效；任一份无效则整批不落库，
-- 任务上仍保留上一次成功上传的批次。
CREATE TABLE IF NOT EXISTS prediction_set (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      INTEGER NOT NULL REFERENCES job(id),
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_prediction_set_job ON prediction_set (job_id, id);

-- version: 'old' = 旧版预测，'new' = 新版预测
CREATE TABLE IF NOT EXISTS prediction (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    set_id      INTEGER NOT NULL REFERENCES prediction_set(id),
    version     TEXT NOT NULL CHECK (version IN ('old', 'new')),
    start_ms    INTEGER NOT NULL,
    end_ms      INTEGER NOT NULL,
    label       TEXT NOT NULL CHECK (label IN ('voice', 'silence'))
);
CREATE INDEX IF NOT EXISTS idx_prediction_set_version ON prediction (set_id, version);
"""


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """以 SAVEPOINT 提供「同一已提交状态」的读/写原子性。

    嵌套在请求级事务中也安全；异常时回滚到进入点，不牵连更早的数据。
    """
    conn.execute("SAVEPOINT vad_txn")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK TO SAVEPOINT vad_txn")
        conn.execute("RELEASE SAVEPOINT vad_txn")
        raise
    else:
        conn.execute("RELEASE SAVEPOINT vad_txn")


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        conn = sqlite3.connect(
            current_app.config["DATABASE"],
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.db = conn
    return g.db


def close_db(_exc: BaseException | None = None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_app(app: Flask) -> None:
    app.teardown_appcontext(close_db)
    with app.app_context():
        conn = get_db()
        conn.executescript(SCHEMA)
        conn.commit()
