"""数据库连接与建表：SQLite 连接、请求级依赖、启动建表。"""

import logging
import sqlite3
from contextlib import closing
from collections.abc import Iterator
from pathlib import Path

from app.core.config import DB_PATH, _SCHEMA_PATH

logger = logging.getLogger(__name__)

# 其他模块的 Connection 类型注解统一从这里再导出，不再直接依赖驱动模块。
Connection = sqlite3.Connection


def _dict_row(cursor: sqlite3.Cursor, row: tuple) -> dict:
    """替代 pymysql 的 DictCursor：查询结果按 {列名: 值} 返回。"""
    return {column[0]: value for column, value in zip(cursor.description, row)}


def create_conn() -> Connection:
    """新建一条 SQLite 连接。

    返回的 Connection 已配置：
        - row_factory：查询返回 dict，与旧 MySQL 层行为对齐；
        - timeout=15：写锁等待上限，防 "database is locked" 秒失败；
        - check_same_thread=False：FastAPI 的同步依赖与接口函数可能落在不同线程，
          连接在依赖里创建、在接口里使用，不做跨线程检查；
        - WAL 日志：读写并发友好；
        - foreign_keys 开启：SQLite 默认不开，外键约束必须显式打开。
    """
    conn = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
    conn.row_factory = _dict_row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def get_conn() -> Iterator[Connection]:
    """为单个请求创建连接，请求结束后关闭。

    路由处理中抛异常时先回滚，避免半截写入留在事务里；
    正常结束时由各 store 函数自己 commit。
    """
    conn = create_conn()
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _column_exists(cur: sqlite3.Cursor, table: str, column: str) -> bool:
    """用 PRAGMA table_info 判断表里是否已有该列（替代 information_schema）。"""
    cur.execute(f"PRAGMA table_info({table})")
    return any(row["name"] == column for row in cur.fetchall())


def _index_exists(cur: sqlite3.Cursor, index: str) -> bool:
    """用 sqlite_master 判断索引是否已存在。"""
    cur.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
        (index,),
    )
    return cur.fetchone() is not None


def _upgrade_schema(cur: sqlite3.Cursor) -> None:
    """给老库补齐新增的列与索引，只做加法。"""
    if not _column_exists(cur, "transactions", "note"):
        cur.execute("ALTER TABLE transactions ADD COLUMN note TEXT")
    # 收入功能上线后补的方向列：老数据统一按支出处理，和加列前的语义一致。
    if not _column_exists(cur, "transactions", "direction"):
        cur.execute(
            "ALTER TABLE transactions ADD COLUMN direction TEXT NOT NULL DEFAULT 'expense'"
        )
    if not _column_exists(cur, "transaction_drafts", "direction"):
        cur.execute(
            "ALTER TABLE transaction_drafts "
            "ADD COLUMN direction TEXT NOT NULL DEFAULT 'expense'"
        )
    # 视觉模型列：小票识别用的模型名，缺列时补上，值为空表示用默认视觉模型。
    if not _column_exists(cur, "ai_settings", "vision_model"):
        cur.execute("ALTER TABLE ai_settings ADD COLUMN vision_model TEXT")
    if not _index_exists(cur, "ix_transactions_occurred"):
        cur.execute(
            "CREATE INDEX IF NOT EXISTS ix_transactions_occurred "
            "ON transactions (occurred_at)"
        )
    if not _index_exists(cur, "ix_transactions_category_occurred"):
        cur.execute(
            "CREATE INDEX IF NOT EXISTS ix_transactions_category_occurred "
            "ON transactions (category, occurred_at)"
        )
    if not _index_exists(cur, "ix_transactions_direction_occurred"):
        cur.execute(
            "CREATE INDEX IF NOT EXISTS ix_transactions_direction_occurred "
            "ON transactions (direction, occurred_at)"
        )


def init_db() -> None:
    """应用启动时确保表存在：直接执行 schema_sqlite.sql（幂等）。"""
    script = Path(_SCHEMA_PATH).read_text(encoding="utf-8")
    conn = create_conn()
    try:
        try:
            conn.executescript(script)
        except sqlite3.OperationalError as exc:
            # 老库缺新增列时，schema 里针对新列的索引会先失败；
            # 补列之后重跑脚本即可把索引建出来，新库不会走这个分支。
            logger.info("建表脚本首次执行未完成，补列后重试：%s", exc)
        with closing(conn.cursor()) as cur:
            _upgrade_schema(cur)
        conn.executescript(script)
        conn.commit()
    finally:
        conn.close()