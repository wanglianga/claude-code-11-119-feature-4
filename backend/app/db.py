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

-- ==================== 三副本身份登记 / 离线重接 / 检查点 ====================
-- 登记副本：路径是当前位置，身份另立；退出后再登记开新纪元，旧资格失效
CREATE TABLE IF NOT EXISTS rg_replicas (
  id TEXT PRIMARY KEY,                    -- A | B | C
  label TEXT NOT NULL,
  root_path TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'online',  -- online | offline | retired
  epoch INTEGER NOT NULL DEFAULT 1,       -- 重新登记 +1；旧副本按旧 epoch 写回一律拒绝
  last_seen TEXT,
  baseline_missing INTEGER NOT NULL DEFAULT 0,  -- 本地不可变基线丢失 -> 待人工恢复
  note TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
);
-- 文件身份：永不复用；同路径重建 = 新身份，改名携带身份（path 只是当前位置）
CREATE TABLE IF NOT EXISTS rg_identities (
  file_id TEXT PRIMARY KEY,
  origin_replica TEXT NOT NULL,
  current_path TEXT NOT NULL,             -- 当前位置（可随改名/移动变化，不参与身份判定）
  type TEXT NOT NULL DEFAULT 'file',      -- file | dir
  live INTEGER NOT NULL DEFAULT 1,        -- 1 存活；0 已删除（墓碑，身份不复用）
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rg_id_path ON rg_identities(current_path);
-- 各副本保存的不可变已确认基线：它最后一次与登记处核对一致的（身份, 路径, 摘要）
CREATE TABLE IF NOT EXISTS rg_replica_baselines (
  replica TEXT NOT NULL,
  file_id TEXT NOT NULL,
  path TEXT NOT NULL,
  digest TEXT,
  seq INTEGER NOT NULL DEFAULT 0,         -- 该副本已覆盖到的登记操作位置
  updated_at TEXT NOT NULL,
  PRIMARY KEY (replica, file_id)
);
-- 各副本本地待上传操作（离线期间的真实改动）；dedup_key 保证同一操作重报不重复创建身份
CREATE TABLE IF NOT EXISTS rg_pending_ops (
  id TEXT PRIMARY KEY,
  replica TEXT NOT NULL,
  dedup_key TEXT NOT NULL,               -- 副本本地操作号，重报同一操作命中同键
  op TEXT NOT NULL,                       -- create | modify | rename | delete
  file_id TEXT,                           -- rename/modify/delete 指向既有身份
  old_path TEXT,
  new_path TEXT,
  digest TEXT,
  status TEXT NOT NULL DEFAULT 'pending', -- pending | applied | conflict | blocked | superseded
  session_id TEXT,
  detail TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE (replica, dedup_key)
);
CREATE INDEX IF NOT EXISTS idx_rg_pending_rep ON rg_pending_ops(replica, status);
-- 登记处全局操作日志：单调操作位置，检查点的“已覆盖操作位置”以此为准
CREATE TABLE IF NOT EXISTS rg_operations (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  op TEXT NOT NULL,                       -- register | create | modify | rename | delete | checkpoint | retire | reregister
  file_id TEXT,
  path TEXT,
  digest TEXT,
  actor TEXT NOT NULL,                    -- 发起副本/系统
  session_id TEXT,
  created_at TEXT NOT NULL
);
-- 逐身份删除墓碑（删除知识第一条路）；checkpoint_seq 之后可被检查点裁剪
CREATE TABLE IF NOT EXISTS rg_tombstones (
  file_id TEXT PRIMARY KEY,
  path TEXT NOT NULL,
  digest TEXT,
  deleted_seq INTEGER NOT NULL,
  deleted_by TEXT NOT NULL,
  confirmed_by TEXT NOT NULL DEFAULT '[]', -- 已确认删除的副本 JSON 数组
  checkpoint_seq INTEGER,                 -- 非空表示已被该检查点覆盖，旧明细可裁剪
  created_at TEXT NOT NULL
);
-- 检查点（删除知识第二条路）：仅在存活清单与覆盖操作位置全部固定后发布
CREATE TABLE IF NOT EXISTS rg_checkpoints (
  seq INTEGER PRIMARY KEY,                -- 发布时的全局操作位置
  status TEXT NOT NULL,                   -- building | published | superseded
  live_json TEXT NOT NULL DEFAULT '[]',   -- 全部存活身份：file_id/path/digest/type
  cover_seq INTEGER NOT NULL DEFAULT 0,   -- 已覆盖操作位置
  building_since TEXT,
  published_at TEXT,
  note TEXT NOT NULL DEFAULT ''
);
-- 离线重接会话：可中断继续，记录删除项、清单读取范围与等待状态
CREATE TABLE IF NOT EXISTS rg_sessions (
  id TEXT PRIMARY KEY,
  replica TEXT NOT NULL,
  replica_epoch INTEGER NOT NULL,
  mode TEXT NOT NULL,                     -- tombstone | checkpoint
  status TEXT NOT NULL,                   -- reading | comparing | waiting | resolving | done | aborted
  manifest_range TEXT NOT NULL DEFAULT '',-- 清单读取范围（读到哪个检查点/操作位置）
  compared_json TEXT NOT NULL DEFAULT '[]',
  wait_reason TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
-- 会话内逐身份核对结论：未改旧件 / 并发修改 / 真正新建 / 路径占用 / 人工恢复
CREATE TABLE IF NOT EXISTS rg_session_items (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  file_id TEXT,
  path TEXT NOT NULL,
  verdict TEXT NOT NULL,                  -- unchanged_old | concurrent_modify | genuine_new | path_occupied | manual_recovery | already_applied
  status TEXT NOT NULL DEFAULT 'open',    -- open | applied | conflict | blocked | done
  digest TEXT,
  baseline_digest TEXT,
  detail TEXT NOT NULL DEFAULT '',
  dedup_key TEXT,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rg_si_session ON rg_session_items(session_id);
-- 登记冲突（改删冲突、路径占用等），与原两端 conflicts 表并存
CREATE TABLE IF NOT EXISTS rg_conflicts (
  id TEXT PRIMARY KEY,
  session_id TEXT,
  file_id TEXT,
  path TEXT NOT NULL,
  ctype TEXT NOT NULL,                    -- edit_delete | path_occupied | recreated
  status TEXT NOT NULL DEFAULT 'open',    -- open | resolved
  replica TEXT NOT NULL,
  replica_digest TEXT,
  registry_state TEXT NOT NULL,           -- deleted | occupied_by_new
  occupant_id TEXT,
  detail TEXT NOT NULL DEFAULT '',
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
