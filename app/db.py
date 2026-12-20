# -*- coding: utf-8 -*-
"""SQLite 存储层。P1 用单文件 SQLite，后续换 Postgres 只需改这一层。"""
from __future__ import annotations

import os
import pathlib
import sqlite3
from typing import Any, Dict, List, Optional

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB_PATH = os.environ.get("GDJSZP_DB", str(ROOT / "data" / "gdjszp.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS source (
  id           TEXT PRIMARY KEY,
  name         TEXT NOT NULL,
  region       TEXT,
  url          TEXT,
  href_pattern TEXT,
  pages        INTEGER DEFAULT 1,
  enabled      INTEGER DEFAULT 1,
  last_run_at  TEXT,
  last_ok_at   TEXT,
  last_error   TEXT,
  new_count    INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS announcement (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  source_id       TEXT NOT NULL,
  url             TEXT NOT NULL UNIQUE,
  title           TEXT NOT NULL,
  title_key       TEXT,
  unit            TEXT,
  region          TEXT,
  published_at    TEXT,
  doc_type        TEXT,
  category        TEXT,
  relevant        INTEGER DEFAULT 1,
  is_establishment INTEGER,
  headcount       INTEGER,
  body            TEXT,
  body_hash       TEXT,
  attach_count    INTEGER DEFAULT 0,
  confidence      REAL DEFAULT 1.0,
  first_seen_at   TEXT,
  updated_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_ann_key    ON announcement(title_key);
CREATE INDEX IF NOT EXISTS idx_ann_pub    ON announcement(published_at DESC);
CREATE INDEX IF NOT EXISTS idx_ann_region ON announcement(region);
CREATE INDEX IF NOT EXISTS idx_ann_doctype ON announcement(doc_type);

CREATE TABLE IF NOT EXISTS position (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  announcement_id INTEGER NOT NULL,
  region          TEXT,
  subject         TEXT,
  stage           TEXT,
  school          TEXT,
  headcount       INTEGER,
  education       TEXT,
  major           TEXT,
  age             TEXT,
  cert            TEXT,
  note            TEXT,
  confidence      REAL DEFAULT 1.0,
  FOREIGN KEY(announcement_id) REFERENCES announcement(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_pos_subject ON position(subject);
CREATE INDEX IF NOT EXISTS idx_pos_ann     ON position(announcement_id);

CREATE TABLE IF NOT EXISTS exam_event (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  announcement_id INTEGER NOT NULL,
  kind            TEXT,
  start_date      TEXT,
  end_date        TEXT,
  place           TEXT,
  note            TEXT,
  FOREIGN KEY(announcement_id) REFERENCES announcement(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_ev_start ON exam_event(start_date);

CREATE TABLE IF NOT EXISTS attachment (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  announcement_id INTEGER NOT NULL,
  url             TEXT,
  filename        TEXT,
  ftype           TEXT,
  sha256          TEXT,
  parsed          INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS change_log (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  announcement_id INTEGER,
  kind            TEXT,
  detail          TEXT,
  created_at      TEXT
);

CREATE TABLE IF NOT EXISTS notify_seen (
  fp          TEXT PRIMARY KEY,
  created_at  TEXT
);

CREATE TABLE IF NOT EXISTS crawl_log (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  source_id   TEXT,
  started_at  TEXT,
  finished_at TEXT,
  new_count   INTEGER,
  err_count   INTEGER,
  message     TEXT
);
"""


def connect() -> sqlite3.Connection:
    p = pathlib.Path(DB_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


def rows(sql: str, params: Any = ()) -> List[Dict[str, Any]]:
    with connect() as conn:
        cur = conn.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def one(sql: str, params: Any = ()) -> Optional[Dict[str, Any]]:
    with connect() as conn:
        cur = conn.execute(sql, params)
        r = cur.fetchone()
        return dict(r) if r else None


def scalar(sql: str, params: Any = (), default: Any = 0) -> Any:
    with connect() as conn:
        cur = conn.execute(sql, params)
        r = cur.fetchone()
        return r[0] if r and r[0] is not None else default
