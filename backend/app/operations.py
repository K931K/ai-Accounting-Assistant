"""数据操作：全部原生 SQL，以及数据库行到结构体的映射。"""

import json
from contextlib import closing
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from app.core.database import Connection

from app.models import (
    BudgetRow,
    Category,
    CategoryTotal,
    ChatSession,
    Direction,
    IncomeCategory,
    Source,
    TransactionRow,
    parse_category,
)
from app.utils import _from_db_datetime, _to_amount, _to_cents, _to_db_datetime

if TYPE_CHECKING:
    from app.schemas import TransactionDraft


class DraftNotFound(LookupError):
    """请求带了 draft_id，但草稿不存在或已被另一次请求消费。

    路由据此返回 400 DRAFT_NOT_FOUND：草稿只能被消费一次，
    否则双击保存或客户端重试会把同一笔账记两遍。
    """


class CategoryDirectionMismatch(ValueError):
    """类别与账目方向不配套，例如收入账目用了消费类别。

    路由据此返回 422：这条只能在拿到草稿方向之后才判断，
    所以放在保存流程里而不是请求模型里。
    """


def _row_to_transaction(row: dict) -> TransactionRow:
    """把 transactions 的一行转成接口响应模型。

    类别按 direction 还原成对应枚举：支出用消费类别，收入用收入类别。
    """
    direction = Direction(row.get("direction") or Direction.EXPENSE.value)
    return TransactionRow(
        id=row["id"],
        amount_cents=_to_cents(row["amount"]) or 0,
        merchant=row["merchant"],
        occurred_at=_from_db_datetime(row["occurred_at"]),
        category=parse_category(row["category"], direction),
        source=Source(row["source"]),
        note=row["note"],
        created_at=_from_db_datetime(row["created_at"]),
        direction=direction,
    )


def new_draft_id() -> str:
    """生成 32 位 uuid4 hex，作为 transaction_drafts.draft_id 和接口 draft_id。"""
    return uuid4().hex


def save_draft(conn: Connection, draft: "TransactionDraft") -> "TransactionDraft":
    """把 TransactionDraft 写入 transaction_drafts 并提交。

    参数:
        conn: 请求级连接。
        draft: api 层构造的草稿，字段与 transaction_drafts 列一一对应。

    返回:
        传入的 draft 本身；调用方直接作为响应返回。
    """
    with closing(conn.cursor()) as cur:
        cur.execute(
            "INSERT INTO transaction_drafts "
            "(draft_id, source, amount, merchant, occurred_at, category, "
            " confidence, missing_fields, raw_text, direction, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                draft.draft_id,
                draft.source.value,
                _to_amount(draft.amount_cents) if draft.amount_cents is not None else None,
                draft.merchant,
                _to_db_datetime(draft.occurred_at),
                draft.category.value if draft.category else None,
                draft.confidence,
                json.dumps(draft.missing_fields, ensure_ascii=False),
                draft.raw_text,
                draft.direction.value,
                _to_db_datetime(datetime.now(UTC)),
            ),
        )
    conn.commit()
    return draft


def create_transaction(
    conn: Connection,
    *,
    amount_cents: int,
    merchant: str,
    occurred_at: datetime,
    category: Category | IncomeCategory,
    source: Source | None = None,
    note: str | None = None,
    draft_id: str | None = None,
    direction: Direction | None = None,
) -> TransactionRow:
    """保存一笔账，并处理 draft_id 对应的草稿。

    参数:
        conn: 请求级连接。
        amount_cents / merchant / occurred_at / category: 已由 CreateTransactionRequest 校验。
        source: 请求显式指定的来源；为 None 时尝试从草稿读取，最后回退 manual。
        note: 备注，可为 None。
        draft_id: 草稿 id；对应行存在时读取 source 与 direction 并删除。
        direction: 账目方向；为 None 时从草稿继承，最后回退支出。

    返回:
        Transaction：入库后的账目，包含自增 id 和 created_at。

    事务:
        查草稿、删草稿、插账目在同一次 commit 里完成，中途失败一起回滚。
    """
    with closing(conn.cursor()) as cur:
        if draft_id:
            # 带了 draft_id 就必须消费到草稿：查不到说明已被另一请求用掉，
            # 直接失败，避免同一份草稿落两笔账。
            cur.execute(
                "SELECT source, direction FROM transaction_drafts WHERE draft_id = ?",
                (draft_id,),
            )
            draft = cur.fetchone()
            if draft is None:
                raise DraftNotFound(draft_id)
            # 请求显式传了 source / direction 就优先用，否则继承草稿。
            source = source or Source(draft["source"])
            direction = direction or Direction(draft["direction"])
            cur.execute("DELETE FROM transaction_drafts WHERE draft_id = ?", (draft_id,))
            if cur.rowcount != 1:
                # 并发下被另一个请求抢先删除，这里也必须整体失败。
                raise DraftNotFound(draft_id)

        effective_direction = direction or Direction.EXPENSE
        # 方向确定后再校验类别配套：收入只能用收入类别，支出只能用消费类别。
        if effective_direction is Direction.INCOME and not isinstance(category, IncomeCategory):
            raise CategoryDirectionMismatch(
                "收入账目的 category 必须是收入类别（工资/奖金/理财/红包/退款/其他收入）"
            )
        if effective_direction is Direction.EXPENSE and isinstance(category, IncomeCategory):
            raise CategoryDirectionMismatch("支出账目的 category 必须是消费类别")

        cur.execute(
            "INSERT INTO transactions "
            "(amount, merchant, category, occurred_at, created_at, source, note, status, direction) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                _to_amount(amount_cents),
                merchant,
                category.value,
                _to_db_datetime(occurred_at),
                _to_db_datetime(datetime.now(UTC)),
                # 没有草稿且请求没传 source 时，视为手工录入。
                (source or Source.MANUAL).value,
                note,
                "confirmed",
                effective_direction.value,
            ),
        )
        transaction_id = cur.lastrowid
        cur.execute(
            "SELECT id, amount, merchant, category, occurred_at, created_at, source, note, direction "
            "FROM transactions WHERE id = ?",
            (transaction_id,),
        )
        row = cur.fetchone()
    conn.commit()
    return _row_to_transaction(row)


def delete_transaction(conn: Connection, transaction_id: int) -> bool:
    """按 id 删除一笔账目。

    返回:
        True 表示删除成功；False 表示 id 不存在。
    """
    with closing(conn.cursor()) as cur:
        cur.execute("DELETE FROM transactions WHERE id = ?", (transaction_id,))
        affected = cur.rowcount
    conn.commit()
    return affected > 0


# 商户模糊匹配显式声明反斜杠为转义符：SQLite 的 LIKE 没有默认转义字符，
# 不写 ESCAPE 时关键词里的 % 与 _ 会被当成通配符。
_LIKE_ESCAPE = " ESCAPE '\\'"


def _like_pattern(keyword: str) -> str:
    """把商户关键词转成包含匹配的 LIKE 模式。

    转义反斜杠、%、_ 三个特殊字符，保证关键词里的「%」「_」按字面匹配而不是通配。
    """
    escaped = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _transaction_where(
    *,
    category: Category | IncomeCategory | None = None,
    direction: Direction | None = None,
    merchant_like: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
) -> tuple[str, list[object]]:
    """拼出 transactions 查询的 WHERE 子句与参数。

    参数:
        category: 可选类别。
        direction: 可选方向；不传表示收支都要。
        merchant_like: 商户关键词，按包含匹配；空值表示不限。
        date_from / date_to: 可选时间边界，已转 UTC；闭区间。

    返回:
        (SQL 片段, 参数列表)；没有条件时片段为空字符串。
    """
    conditions: list[str] = []
    params: list[object] = []
    if date_from is not None:
        conditions.append("occurred_at >= ?")
        params.append(_to_db_datetime(date_from))
    if date_to is not None:
        conditions.append("occurred_at <= ?")
        params.append(_to_db_datetime(date_to))
    if category is not None:
        conditions.append("category = ?")
        params.append(category.value)
    if direction is not None:
        conditions.append("direction = ?")
        params.append(direction.value)
    if merchant_like:
        conditions.append(f"merchant LIKE ?{_LIKE_ESCAPE}")
        params.append(_like_pattern(merchant_like))
    where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    return where, params


def list_transactions(
    conn: Connection,
    *,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    category: Category | IncomeCategory | None = None,
    direction: Direction | None = None,
    merchant_like: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[TransactionRow], int]:
    """按时间、类别、方向和商户筛选 transactions，返回当前页与总数。

    参数:
        date_from / date_to: 可选的时间边界，已转 UTC；闭区间。
        category: 可选类别。
        direction: 可选方向；不传表示收支都要。
        merchant_like: 可选商户关键词，按包含匹配；空值表示不限。
        limit / offset: 分页参数，由 TransactionQuery 限制 limit 1~100、offset >= 0。

    返回:
        (当前页 Transaction 列表, 符合筛选条件的总条数)。

    SQL:
        先 COUNT(*) 得到 total，再执行带排序和分页的 SELECT；
        排序为 occurred_at DESC, id DESC，保证同一时间的账目分页稳定。
    """
    # COUNT 和 SELECT 复用同一组 WHERE 条件与参数。
    where, params = _transaction_where(
        category=category,
        direction=direction,
        merchant_like=merchant_like,
        date_from=date_from,
        date_to=date_to,
    )

    with closing(conn.cursor()) as cur:
        cur.execute(f"SELECT COUNT(*) AS total FROM transactions{where}", params)
        total = int(cur.fetchone()["total"])
        cur.execute(
            "SELECT id, amount, merchant, category, occurred_at, created_at, source, note, direction "
            f"FROM transactions{where} "
            "ORDER BY occurred_at DESC, id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )
        rows = cur.fetchall()
    return [_row_to_transaction(row) for row in rows], total


def category_totals(
    conn: Connection,
    *,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    direction: Direction = Direction.EXPENSE,
    merchant_like: str | None = None,
) -> tuple[list[CategoryTotal], int]:
    """按 category 聚合 transactions，返回各类汇总与合计。

    参数:
        date_from / date_to: 可选的时间边界，已转 UTC。
        direction: 统计方向，默认支出；传入收入时按收入类别聚合。
        merchant_like: 可选商户关键词，按包含匹配；空值表示不限。

    返回:
        (CategoryTotal 列表, 合计分)。列表按 total_cents 降序；
        没有数据时返回 ([], 0)。

    SQL:
        SELECT category, SUM(amount), COUNT(*)
        ... WHERE direction = ? ... GROUP BY category
    """
    where, params = _transaction_where(
        direction=direction,
        merchant_like=merchant_like,
        date_from=date_from,
        date_to=date_to,
    )

    with closing(conn.cursor()) as cur:
        cur.execute(
            "SELECT category, SUM(amount) AS total_amount, COUNT(*) AS count "
            f"FROM transactions{where} GROUP BY category",
            params,
        )
        rows = cur.fetchall()

    # 数据库返回浮点金额和计数，这里统一转成「分」并按金额降序。
    items = [
        CategoryTotal(
            category=row["category"],
            total_cents=_to_cents(row["total_amount"]) or 0,
            count=int(row["count"]),
        )
        for row in rows
    ]
    items.sort(key=lambda item: item.total_cents, reverse=True)
    return items, sum(item.total_cents for item in items)


def totals(
    conn: Connection,
    *,
    category: Category | IncomeCategory | None = None,
    direction: Direction | None = None,
    merchant_like: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
) -> tuple[int, int]:
    """按条件汇总 transactions，返回合计金额与笔数。

    参数:
        category: 可选类别。
        direction: 可选方向；不传表示收支都算。
        merchant_like: 可选商户关键词，按包含匹配；空值表示不限。
        date_from / date_to: 可选时间边界，已转 UTC；闭区间。

    返回:
        (合计金额「分」, 笔数)；没有命中时返回 (0, 0)。

    SQL:
        SELECT COALESCE(SUM(amount), 0), COUNT(*) FROM transactions WHERE ...
        聚合在数据库内完成，调用方拿到的金额来自 SQL 而不是本地求和。
    """
    where, params = _transaction_where(
        category=category,
        direction=direction,
        merchant_like=merchant_like,
        date_from=date_from,
        date_to=date_to,
    )
    with closing(conn.cursor()) as cur:
        cur.execute(
            f"SELECT COALESCE(SUM(amount), 0) AS total_amount, COUNT(*) AS count "
            f"FROM transactions{where}",
            params,
        )
        row = cur.fetchone()
    return _to_cents(row["total_amount"]) or 0, int(row["count"])


def _row_to_budget(row: dict) -> BudgetRow:
    """把 budgets 的一行转成 BudgetRow。"""
    return BudgetRow(
        id=row["id"],
        month=row["period"],
        category=row["category"] or "",
        amount_cents=_to_cents(row["amount"]) or 0,
        # threshold 可能为 NULL，缺省按 0.8 处理。
        threshold=float(row["threshold"]) if row["threshold"] is not None else 0.8,
    )


def list_budgets(conn: Connection, month: str) -> list[BudgetRow]:
    """读取某个月的全部预算行。

    参数:
        month: 月份，格式 YYYY-MM。

    返回:
        BudgetRow 列表；排序（总预算在前）由 api/budgets.py 负责。
    """
    with closing(conn.cursor()) as cur:
        cur.execute(
            "SELECT id, period, category, amount, threshold FROM budgets WHERE period = ?",
            (month,),
        )
        rows = cur.fetchall()
    return [_row_to_budget(row) for row in rows]


def upsert_budget(
    conn: Connection,
    *,
    month: str,
    category: str,
    amount_cents: int,
) -> BudgetRow:
    """按 period + category 写入或更新一条预算。

    参数:
        month: 月份，格式 YYYY-MM，写入 period 列。
        category: 类别中文值；空字符串表示整月总预算。
        amount_cents: 预算金额，单位「分」，已由请求模型确保大于 0。

    返回:
        落库后的 BudgetRow，包含自增 id。
    """
    with closing(conn.cursor()) as cur:
        cur.execute(
            "INSERT INTO budgets (period, category, amount) VALUES (?, ?, ?) "
            "ON CONFLICT(period, category) DO UPDATE SET amount = excluded.amount",
            (month, category, _to_amount(amount_cents)),
        )
        cur.execute(
            "SELECT id, period, category, amount, threshold FROM budgets "
            "WHERE period = ? AND category = ?",
            (month, category),
        )
        row = cur.fetchone()
    conn.commit()
    return _row_to_budget(row)


def delete_budget(conn: Connection, budget_id: int) -> bool:
    """删除一条预算。

    返回:
        True 表示删除成功；False 表示 id 不存在。
    """
    with closing(conn.cursor()) as cur:
        cur.execute("DELETE FROM budgets WHERE id = ?", (budget_id,))
        affected = cur.rowcount
    conn.commit()
    return affected > 0


def _row_to_chat_session(row: dict) -> ChatSession:
    """把数据库行转成 ChatSession，时间补回 UTC 时区。"""
    return ChatSession(
        session_id=row["session_id"],
        conversation_id=row["dify_conversation_id"],
        created_at=_from_db_datetime(row["created_at"]),
    )


def new_session_id() -> str:
    """生成会话 id；与草稿 id 一样用 32 位十六进制，对应 char(32)。"""
    return uuid4().hex


def get_chat_session(conn: Connection, session_id: str) -> ChatSession | None:
    """按 id 读会话；不存在返回 None。"""
    with closing(conn.cursor()) as cur:
        cur.execute(
            "SELECT session_id, dify_conversation_id, created_at "
            "FROM chat_sessions WHERE session_id = ?",
            (session_id,),
        )
        row = cur.fetchone()
    return _row_to_chat_session(row) if row else None


def create_chat_session(conn: Connection, session_id: str | None = None) -> ChatSession:
    """新建一条会话记录并提交。

    参数:
        session_id: 调用方指定的 id；为空时自动生成。
    """
    session_id = session_id or new_session_id()
    now = datetime.now(UTC)
    with closing(conn.cursor()) as cur:
        cur.execute(
            "INSERT INTO chat_sessions (session_id, created_at, updated_at) "
            "VALUES (?, ?, ?)",
            (session_id, _to_db_datetime(now), _to_db_datetime(now)),
        )
    conn.commit()
    return ChatSession(session_id=session_id, conversation_id=None, created_at=now)


def get_or_create_chat_session(conn: Connection, session_id: str | None) -> ChatSession:
    """按 id 取会话，取不到就新建；前端不传 id 时也会得到一条新会话。"""
    if session_id:
        existing = get_chat_session(conn, session_id)
        if existing:
            return existing
    return create_chat_session(conn, session_id)


def set_chat_conversation_id(conn: Connection, session_id: str, conversation_id: str) -> None:
    """保存外部会话平台返回的 conversation_id，并刷新 updated_at。

    当前只走兼容接口，没有调用方；保留是为了以后接外部会话平台时不用改表。
    """
    now = _to_db_datetime(datetime.now(UTC))
    with closing(conn.cursor()) as cur:
        cur.execute(
            "UPDATE chat_sessions SET dify_conversation_id = ?, updated_at = ? "
            "WHERE session_id = ?",
            (conversation_id, now, session_id),
        )
    conn.commit()


def add_chat_message(conn: Connection, session_id: str, role: str, content: str) -> None:
    """追加一条消息并刷新会话时间；role 由调用方保证是 user / assistant。"""
    now = _to_db_datetime(datetime.now(UTC))
    with closing(conn.cursor()) as cur:
        cur.execute(
            "INSERT INTO chat_messages (session_id, role, content, created_at) "
            "VALUES (?, ?, ?, ?)",
            (session_id, role, content, now),
        )
        cur.execute(
            "UPDATE chat_sessions SET updated_at = ? WHERE session_id = ?",
            (now, session_id),
        )
    conn.commit()


def list_chat_messages(conn: Connection, session_id: str, limit: int = 200) -> list[dict]:
    """按时间正序返回最近 limit 条消息，供前端渲染会话历史。"""
    with closing(conn.cursor()) as cur:
        cur.execute(
            "SELECT role, content, created_at FROM chat_messages "
            "WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        )
        rows = cur.fetchall()
    return [
        {
            "role": row["role"],
            "content": row["content"],
            "created_at": _from_db_datetime(row["created_at"]),
        }
        for row in reversed(rows)
    ]
