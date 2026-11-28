"""模型输出字段清洗：把模型返回的金额、时间、类别、商户与置信度收敛成本系统认识的类型。"""

from datetime import datetime
from decimal import Decimal, InvalidOperation

from app.models import Category
from app.utils import APP_TZ, ensure_utc

# 商户名与数据库 varchar(30) 对齐。
MERCHANT_MAX = 30


def amount_cents(value: object) -> int | None:
    """金额从「元」转「分」；非法或非正数返回 None。"""
    if value is None:
        return None
    try:
        cents = int((Decimal(str(value)) * 100).to_integral_value())
    except (InvalidOperation, ValueError):
        return None
    return cents if cents > 0 else None


def occurred_at(value: object) -> datetime | None:
    """时间字符串转成带 UTC 时区的 datetime；解析失败返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=APP_TZ)
    return ensure_utc(parsed)


def category(value: object) -> Category | None:
    """类别必须落在枚举内，其余一律视为未识别。"""
    if not isinstance(value, str):
        return None
    try:
        return Category(value.strip())
    except ValueError:
        return None


def merchant(value: object) -> str | None:
    """商户名去空格并截断到列宽；空串返回 None。"""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned[:MERCHANT_MAX] if cleaned else None


def confidence(value: object) -> float:
    """置信度收敛到 0~1；非法时给 0.5。"""
    try:
        parsed = float(str(value))
    except (TypeError, ValueError):
        return 0.5
    return min(max(parsed, 0.0), 1.0)


def date_range(
    start: object,
    end: object,
) -> tuple[datetime | None, datetime | None]:
    """解析问句里的起止时间，返回带 UTC 时区的闭区间。"""
    return occurred_at(start), occurred_at(end)
