"""SQLite 存储层：连接、建表、事务与序号生成。"""
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  name         TEXT NOT NULL,
  filename     TEXT,
  n_rows       INTEGER NOT NULL,
  status       TEXT NOT NULL DEFAULT 'active',   -- active | withdrawn
  uploaded_at  TEXT NOT NULL,
  withdrawn_at TEXT,
  raw_csv      TEXT
);

CREATE TABLE IF NOT EXISTS observations (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id INTEGER NOT NULL REFERENCES batches(id),
  row_no   INTEGER NOT NULL,
  x        REAL NOT NULL,
  y        REAL NOT NULL,
  obs_time TEXT NOT NULL,
  mag      REAL NOT NULL,
  qc       TEXT NOT NULL,
  qc_pass  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_obs_batch ON observations(batch_id);

CREATE TABLE IF NOT EXISTS reviews (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at    TEXT NOT NULL,
  radius        REAL NOT NULL,
  mag_threshold REAL NOT NULL,
  radius_text   TEXT,                          -- 表单提交的十进制原值（如 "0.3"），临界比较以此为准
  mag_threshold_text TEXT
);

CREATE TABLE IF NOT EXISTS groups (
  id                INTEGER PRIMARY KEY AUTOINCREMENT,
  group_no          INTEGER NOT NULL UNIQUE,     -- 全局递增编号，撤回重算时其余组保留原编号
  review_id         INTEGER REFERENCES reviews(id),
  origin            TEXT NOT NULL,               -- review | withdrawal
  radius            REAL NOT NULL,               -- 形成本组所用参数的浮点镜像（展示/旧口径兼容）
  mag_threshold     REAL NOT NULL,
  radius_text       TEXT,                        -- 形成本组所用半径的十进制原值；非空=修复后口径，撤回按此精确重算
  mag_threshold_text TEXT,                       -- 星等差阈值的十进制原值
  mag_range_text    TEXT,                        -- 本组星等极差的精确十进制值
  n_obs             INTEGER NOT NULL,
  n_batches         INTEGER NOT NULL,
  has_conflict      INTEGER NOT NULL,
  all_qc            INTEGER NOT NULL,
  mag_range         REAL NOT NULL,
  selected          INTEGER NOT NULL,
  active            INTEGER NOT NULL DEFAULT 1,  -- 是否在现行名单中
  created_at        TEXT NOT NULL,
  superseded_at     TEXT,
  superseded_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_groups_active ON groups(active);

CREATE TABLE IF NOT EXISTS group_members (
  group_id       INTEGER NOT NULL REFERENCES groups(id),
  observation_id INTEGER NOT NULL REFERENCES observations(id),
  PRIMARY KEY (group_id, observation_id)
);
CREATE INDEX IF NOT EXISTS idx_gm_obs ON group_members(observation_id);

CREATE TABLE IF NOT EXISTS withdrawals (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  batch_id           INTEGER NOT NULL REFERENCES batches(id),
  created_at         TEXT NOT NULL,
  affected_group_ids TEXT NOT NULL,  -- JSON: 被重算而失效的原分组 id
  new_group_ids      TEXT NOT NULL   -- JSON: 重算产生的新分组 id
);

CREATE TABLE IF NOT EXISTS publications (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  publish_no TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL,
  n_items    INTEGER NOT NULL
);

-- 发布快照：条目在发布时刻固化（groups/group_members 行本身不可变，引用即快照，
-- 另冗余关键字段保证名单内容不随后续操作改变）
CREATE TABLE IF NOT EXISTS publication_items (
  publication_id INTEGER NOT NULL REFERENCES publications(id),
  group_id       INTEGER NOT NULL REFERENCES groups(id),
  group_no       INTEGER NOT NULL,
  n_obs          INTEGER NOT NULL,
  n_batches      INTEGER NOT NULL,
  mag_range      REAL NOT NULL,
  PRIMARY KEY (publication_id, group_id)
);
"""


def db_path():
    return os.environ.get("SKY_DB_PATH", os.path.join(os.getcwd(), "data", "skywatch.db"))


def connect():
    path = db_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)  # 自动提交，事务由 tx() 显式控制
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def migrate(conn):
    """对旧库（基线版本建表，无十进制原值列）做幂等加列。
    旧分组的 *_text 为 NULL，撤回时沿用旧的浮点口径，直到下次全量核查被新组取代。"""
    adds = {
        "reviews": [("radius_text", "TEXT"), ("mag_threshold_text", "TEXT")],
        "groups": [("radius_text", "TEXT"), ("mag_threshold_text", "TEXT"),
                   ("mag_range_text", "TEXT")],
    }
    for table, columns in adds.items():
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, decl in columns:
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def init_db():
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        migrate(conn)
        for key in ("group", "publish"):
            conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, 0)", (key,))
    finally:
        conn.close()


@contextmanager
def tx():
    """显式事务：正常结束提交，任何异常回滚（撤回与名单更新同事务生效/照旧）。"""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def next_seq(conn, key):
    """在事务内取全局递增序号（分组编号 / 发布编号）。"""
    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, 0)", (key,))
    conn.execute("UPDATE meta SET value = value + 1 WHERE key = ?", (key,))
    return conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()["value"]


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
