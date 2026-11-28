"""SQLite 连接管理与建表。

表结构见 schema.sql，核心表：
- job           一次校对任务（一段录音），含时长与两侧标注版本号
- annotation    标注区间（按 job + 标注员 A/B + 版本）
- adjudication  审核员裁决（区间 + 裁决时的双侧原判快照，支持作废标记）
"""
from __future__ import annotations

import sqlite3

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
"""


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
