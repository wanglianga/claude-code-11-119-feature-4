"""SQLite 存储层：所有同步事实（适配器登记、请求号、基线、操作、冲突、隔离区）都落在这里。"""
import os
import sqlite3
import threading
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  k TEXT PRIMARY KEY,
  v TEXT
);
CREATE TABLE IF NOT EXISTS roots (
  id TEXT PRIMARY KEY,
  path TEXT NOT NULL,
  created_at TEXT NOT NULL
);
-- 目录适配器登记表：相对路径、内容摘要、单调修订；删除保留墓碑（deleted=1）保证修订单调
CREATE TABLE IF NOT EXISTS entries (
  root TEXT NOT NULL,
  rel TEXT NOT NULL,
  type TEXT NOT NULL,            -- file | dir
  digest TEXT,                   -- sha256（目录为 NULL）
  revision INTEGER NOT NULL,     -- 每路径单调递增
  size INTEGER NOT NULL DEFAULT 0,
  deleted INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (root, rel)
);
-- 写/删/建目录请求：支持提交成功后丢响应时按请求号查询结果（幂等）
CREATE TABLE IF NOT EXISTS requests (
  request_id TEXT PRIMARY KEY,
  root TEXT NOT NULL,
  op TEXT NOT NULL,              -- write | delete | mkdir
  rel TEXT NOT NULL,
  status TEXT NOT NULL,          -- staged | committed | failed
  expected_revision INTEGER,
  result_revision INTEGER,
  digest TEXT,
  size INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
-- 共同基线：最近一次两端已核对相同的逐路径内容
CREATE TABLE IF NOT EXISTS baseline (
  rel TEXT PRIMARY KEY,
  type TEXT NOT NULL,
  digest TEXT,
  rev_a INTEGER NOT NULL,
  rev_b INTEGER NOT NULL,
  updated_at TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS operations (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,            -- sync | resolve | init
  status TEXT NOT NULL,          -- running | completed | completed_with_conflicts | completed_with_failures | cancelled | interrupted
  scope TEXT NOT NULL DEFAULT '[]',
  faults TEXT NOT NULL DEFAULT '{}',
  conflict_mode TEXT NOT NULL DEFAULT 'vault',
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  log TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  finished_at TEXT
);
-- 每个文件单独一条：动作、两端确认、操作号、请求号
CREATE TABLE IF NOT EXISTS items (
  id TEXT PRIMARY KEY,
  op_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  rel TEXT NOT NULL,
  type TEXT NOT NULL,
  action TEXT NOT NULL,
  status TEXT NOT NULL,          -- pending | staging | staged | committed | commit_unknown | in_progress | done | failed | conflict | cancelled | aborted | skipped_stale
  planned_digest TEXT,
  planned_rev_src INTEGER NOT NULL DEFAULT 0,
  planned_rev_dst INTEGER NOT NULL DEFAULT 0,
  request_id TEXT,
  result_rev_src INTEGER,
  result_rev_dst INTEGER,
  confirm_src INTEGER NOT NULL DEFAULT 0,
  confirm_dst INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  detail TEXT,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_items_op ON items(op_id);
CREATE TABLE IF NOT EXISTS conflicts (
  id TEXT PRIMARY KEY,
  rel TEXT NOT NULL,
  ctype TEXT NOT NULL,           -- edit_edit | edit_delete
  status TEXT NOT NULL,          -- open | resolved
  mode TEXT NOT NULL,            -- vault | both_ends
  baseline_digest TEXT,
  a_digest TEXT,
  b_digest TEXT,
  a_rev INTEGER NOT NULL DEFAULT 0,
  b_rev INTEGER NOT NULL DEFAULT 0,
  a_ref TEXT,                    -- 副本获取路径（vault URL 或适配器保留区路径）
  b_ref TEXT,
  baseline_ref TEXT,
  op_id TEXT,
  item_id TEXT,
  resolution TEXT,
  merged_digest TEXT,
  created_at TEXT NOT NULL,
  resolved_at TEXT
);
-- 服务端冲突库（mode=vault 时副本集中保存在这里）
CREATE TABLE IF NOT EXISTS vault (
  id TEXT PRIMARY KEY,
  conflict_id TEXT NOT NULL,
  side TEXT NOT NULL,            -- A | B
  rel TEXT NOT NULL,
  digest TEXT NOT NULL,
  size INTEGER NOT NULL,
  path TEXT NOT NULL,
  created_at TEXT NOT NULL
);
-- 可恢复隔离区：删除先转这里，不直接永久清除
CREATE TABLE IF NOT EXISTS quarantine (
  id TEXT PRIMARY KEY,
  root TEXT NOT NULL,
  rel TEXT NOT NULL,
  type TEXT NOT NULL DEFAULT 'file',
  digest TEXT,
  revision INTEGER NOT NULL,
  qpath TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'quarantined',  -- quarantined | restored | purged
  created_at TEXT NOT NULL,
  resolved_at TEXT
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class DB:
    """单连接 + 可重入锁；所有写操作经 execute 序列化。"""

    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.lock = threading.RLock()
        with self.lock, self.conn:
            self.conn.executescript(SCHEMA)

    def execute(self, sql, params=()):
        with self.lock, self.conn:
            return self.conn.execute(sql, params)

    def query(self, sql, params=()):
        with self.lock:
            cur = self.conn.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]

    def one(self, sql, params=()):
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def close(self):
        with self.lock:
            self.conn.close()
