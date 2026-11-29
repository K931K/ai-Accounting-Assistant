"""查账工具的执行与参数校验：校验模型给的参数后调用 operations 的原生 SQL。

工具只返回 SQL 查到的结果，不做任何本地估算，保证回答里的数字可追溯到数据库。
金额口径：返回的 amount_cents / total_cents 一律是「分」；只有 summary 换算成元，
方便模型直接复述。
"""

import re
from datetime import UTC, date, datetime, time, timedelta

from app.core.database import Connection

from app import operations
from app.models import Category, Direction, IncomeCategory
from app.utils import APP_TZ


class ToolError(Exception):
    """工具不存在、参数不合法或查询失败。

    消息是可直接展示的中文；调用方把它作为 tool 结果回填给模型，让它改参数重试。
    """


# 明细工具最多返回多少笔：够模型说清「最近几笔」，又不会把上下文撑爆。
_LIST_LIMIT = 20

# 商户名与 transactions.merchant varchar(30) 对齐。
_MERCHANT_MAX = 30

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

# 参数校验用的取值，与工具 schema 的 enum 保持一致；本模块处在依赖链下层，不反向 import tools。
_CATEGORY_VALUES: tuple[str, ...] = tuple(item.value for item in Category)
_INCOME_CATEGORY_VALUES: tuple[str, ...] = tuple(item.value for item in IncomeCategory)
_DIRECTION_VALUES: tuple[str, ...] = tuple(item.value for item in Direction)
_INTENT_VALUES: tuple[str, ...] = ("total", "count", "top", "list")


def _yuan(cents: int) -> str:
    """金额从分转成元，保留两位小数，供摘要文案使用。"""
    return f"{cents / 100:.2f}"


def _parse_day(value: object, field: str) -> date | None:
    """校验 YYYY-MM-DD 并返回日期；空值返回 None，格式或取值非法抛 ToolError。"""
    if value is None:
        return None
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value.strip()):
        raise ToolError(f"{field} 的格式必须是 YYYY-MM-DD，例如 2026-11-01")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ToolError(f"{field} 不是有效日期：{value}") from exc


def _parse_direction(value: object) -> Direction:
    """校验查询方向；空值默认支出，与接口默认口径一致。"""
    if value is None:
        return Direction.EXPENSE
    if not isinstance(value, str) or value.strip() not in _DIRECTION_VALUES:
        raise ToolError(f"direction 只能是：{'、'.join(_DIRECTION_VALUES)}")
    return Direction(value.strip())


def _parse_category(value: object, direction: Direction = Direction.EXPENSE) -> Category | IncomeCategory | None:
    """校验类别落在对应方向的枚举内；空值返回 None。"""
    if value is None:
        return None
    allowed = _INCOME_CATEGORY_VALUES if direction is Direction.INCOME else _CATEGORY_VALUES
    if not isinstance(value, str) or value.strip() not in allowed:
        raise ToolError(f"category 只能是：{'、'.join(allowed)}")
    text = value.strip()
    return IncomeCategory(text) if direction is Direction.INCOME else Category(text)


def _parse_merchant(value: object) -> str | None:
    """校验商户关键词并去首尾空格；空串视为不限。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ToolError("merchant 必须是字符串")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > _MERCHANT_MAX:
        raise ToolError(f"merchant 最多 {_MERCHANT_MAX} 个字符")
    return cleaned


def _day_start(day: date) -> datetime:
    """当天 00:00:00（东八区），转成 UTC 后交给 operations。"""
    return datetime.combine(day, time.min, tzinfo=APP_TZ).astimezone(UTC)


def _day_end(day: date) -> datetime:
    """当天 23:59:59.999999（东八区），转成 UTC 后交给 operations。"""
    return datetime.combine(day, time.max, tzinfo=APP_TZ).astimezone(UTC)


def _month_range(month: str) -> tuple[datetime, datetime]:
    """把 YYYY-MM 转成当月首尾时间（东八区）。

    结束时间取「下月 1 日 00:00」减 1 微秒，与预算接口的月份口径一致。
    """
    year, month_number = int(month[:4]), int(month[5:])
    start = datetime(year, month_number, 1, tzinfo=APP_TZ)
    next_month = datetime(
        year + (month_number == 12),
        month_number % 12 + 1,
        1,
        tzinfo=APP_TZ,
    )
    return start, next_month - timedelta(microseconds=1)


def _status_of(ratio: float, threshold: float) -> str:
    """按已用比例与预算阈值给出状态字符串，口径与预算接口一致。"""
    if ratio >= 1:
        return "exceeded"
    if ratio >= threshold:
        return "warning"
    return "normal"


def _range_text(day_from: date | None, day_to: date | None) -> str:
    """把日期范围转成中文描述，供摘要文案使用。"""
    if day_from is None and day_to is None:
        return "全部时间"
    if day_from is None:
        return f"截至 {day_to.isoformat()}"
    if day_to is None:
        return f"{day_from.isoformat()} 起"
    return f"{day_from.isoformat()} 至 {day_to.isoformat()}"


def _scope_label(category: Category | None, merchant: str | None) -> str:
    """拼出「餐饮」「星巴克」这类限定词，没有限定时返回空串。"""
    parts = ([category.value] if category else []) + ([merchant] if merchant else [])
    return f"「{'/'.join(parts)}」" if parts else ""


def _scope_prefix(scope: str, label: str) -> str:
    """拼出摘要前缀：有限定词时直接相接，没有时补逗号避免日期与中文粘连。"""
    return f"{scope}{label}" if label else f"{scope}，"


def _query_transactions(arguments: dict, conn: Connection) -> dict:
    """query_transactions 的实现：按 intent 走汇总、分类排名或明细查询。"""
    intent = arguments.get("intent")
    if intent not in _INTENT_VALUES:
        raise ToolError(f"intent 必须是：{'、'.join(_INTENT_VALUES)}")
    direction = _parse_direction(arguments.get("direction"))
    category = _parse_category(arguments.get("category"), direction)
    merchant = _parse_merchant(arguments.get("merchant"))
    day_from = _parse_day(arguments.get("date_from"), "date_from")
    day_to = _parse_day(arguments.get("date_to"), "date_to")
    if day_from and day_to and day_from > day_to:
        raise ToolError("date_from 不能晚于 date_to")

    date_from = _day_start(day_from) if day_from else None
    date_to = _day_end(day_to) if day_to else None
    prefix = _scope_prefix(_range_text(day_from, day_to), _scope_label(category, merchant))
    filters = {
        "intent": intent,
        "direction": direction.value,
        "category": category.value if category else None,
        "merchant": merchant,
        "date_from": day_from.isoformat() if day_from else None,
        "date_to": day_to.isoformat() if day_to else None,
    }

    if intent in ("total", "count"):
        total_cents, count = operations.totals(
            conn,
            category=category,
            direction=direction,
            merchant_like=merchant,
            date_from=date_from,
            date_to=date_to,
        )
        return {
            **filters,
            "total_cents": total_cents,
            "count": count,
            "summary": f"{prefix}合计 {_yuan(total_cents)} 元，共 {count} 笔",
        }

    if intent == "top":
        ranking, _ = operations.category_totals(
            conn,
            direction=direction,
            merchant_like=merchant,
            date_from=date_from,
            date_to=date_to,
        )
        if category is not None:
            ranking = [item for item in ranking if item.category == category.value]
        items = [
            {
                "category": item.category,
                "total_cents": item.total_cents,
                "count": item.count,
            }
            for item in ranking
        ]
        if not items:
            return {
                **filters,
                "ranking": [],
                "top": None,
                "total_cents": 0,
                "count": 0,
                "summary": f"{prefix}没有符合条件的账目",
            }
        best = items[0]
        label = "收入最多" if direction is Direction.INCOME else "支出最多"
        return {
            **filters,
            "ranking": items,
            "top": best,
            "total_cents": sum(item["total_cents"] for item in items),
            "count": sum(item["count"] for item in items),
            "summary": (
                f"{prefix}{label}的是「{best['category']}」，"
                f"{_yuan(best['total_cents'])} 元（{best['count']} 笔）"
            ),
        }

    total_cents, count = operations.totals(
        conn,
        category=category,
        direction=direction,
        merchant_like=merchant,
        date_from=date_from,
        date_to=date_to,
    )
    rows, _ = operations.list_transactions(
        conn,
        date_from=date_from,
        date_to=date_to,
        category=category,
        direction=direction,
        merchant_like=merchant,
        limit=_LIST_LIMIT,
        offset=0,
    )
    items = [
        {
            "id": row.id,
            "direction": row.direction.value,
            "amount_cents": row.amount_cents,
            "merchant": row.merchant,
            "category": row.category.value,
            # 展示给模型的时间按东八区，避免它把 UTC 当本地时间复述给用户。
            "occurred_at": row.occurred_at.astimezone(APP_TZ).isoformat(timespec="seconds"),
        }
        for row in rows
    ]
    return {
        **filters,
        "items": items,
        "returned": len(items),
        "total_cents": total_cents,
        "count": count,
        "summary": (
            f"{prefix}共 {count} 笔，合计 {_yuan(total_cents)} 元，"
            f"返回最近 {len(items)} 笔"
        ),
    }


def _budget_status(arguments: dict, conn: Connection) -> dict:
    """budget_status 的实现：预算额度与当月实际支出按类别配对。"""
    month = arguments.get("month")
    if month is None:
        month = datetime.now(APP_TZ).strftime("%Y-%m")
    if not isinstance(month, str) or not _MONTH_RE.fullmatch(month.strip()):
        raise ToolError("month 的格式必须是 YYYY-MM，例如 2026-11")
    month = month.strip()

    date_from, date_to = _month_range(month)
    rows = operations.list_budgets(conn, month)
    category_items, month_spent = operations.category_totals(
        conn,
        date_from=date_from,
        date_to=date_to,
    )
    spent_by_category = {item.category: item.total_cents for item in category_items}

    items: list[dict] = []
    for row in rows:
        category = Category(row.category) if row.category in _CATEGORY_VALUES else None
        spent = spent_by_category.get(category, 0) if category else month_spent
        ratio = spent / row.amount_cents
        items.append(
            {
                "category": category.value if category else None,
                "amount_cents": row.amount_cents,
                "spent_cents": spent,
                "ratio": round(ratio, 4),
                "status": _status_of(ratio, row.threshold),
            }
        )

    if items:
        parts = [
            f"{item['category'] or '总预算'} {_yuan(item['amount_cents'])} 元，"
            f"已用 {item['ratio']:.0%}（{item['status']}）"
            for item in items
        ]
        summary = f"{month} 共支出 {_yuan(month_spent)} 元；" + "；".join(parts)
    else:
        summary = f"{month} 共支出 {_yuan(month_spent)} 元，本月还没设置预算"
    return {"month": month, "spent_cents": month_spent, "items": items, "summary": summary}


def _category_list() -> dict:
    """category_list 的实现：返回类别枚举，供模型对齐参数取值。"""
    options = [{"value": item.value, "label": item.value} for item in Category]
    return {
        "categories": options,
        "summary": f"共 {len(options)} 个类别：" + "、".join(item.value for item in Category),
    }
