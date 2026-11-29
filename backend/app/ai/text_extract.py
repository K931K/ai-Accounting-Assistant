"""一句话记账的模型抽取：解析模型输出、校验字段与修复重试，模型不可用时退回规则解析。"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.ai import client, prompts
from app.ai.cleaning import amount_cents, category, merchant, occurred_at
from app.ai.prompts import CATEGORY_TEXT, INCOME_CATEGORY_TEXT
from app.models import Category, Direction, IncomeCategory
from app.utils import APP_TZ, MAX_AMOUNT_CENTS

logger = logging.getLogger(__name__)

# ignored 里只接受这几个原因，其余一律归到 other。
_IGNORE_REASONS = {"income", "question", "transfer", "other"}

# 修复重试最多提三条问题，太长会挤占用户原话的位置。
_MAX_PROBLEMS = 3


@dataclass(frozen=True, slots=True)
class ExpenseItem:
    """一笔识别结果。

    warnings 是字段级提示（金额越界、类别不在枚举内等），
    接口层会原样放进草稿响应，前端据此提醒用户核对。
    """

    amount_cents: int | None
    merchant: str | None
    occurred_at: datetime | None
    category: Category | IncomeCategory | None
    raw_text: str
    confidence: float
    warnings: tuple[str, ...] = ()
    direction: Direction = Direction.EXPENSE


@dataclass(frozen=True, slots=True)
class IgnoredItem:
    """模型判定为「不是消费」的一段话：收入、还款、提问等。"""

    text: str
    reason: str


@dataclass(frozen=True, slots=True)
class TextExtraction:
    """一次文本抽取的完整结果。

    items 为空表示这句话里没有可记账的消费；ignored 说明为什么。
    """

    items: tuple[ExpenseItem, ...]
    ignored: tuple[IgnoredItem, ...]
    engine: str
    warnings: tuple[str, ...] = ()


def _confidence(
    amount: int | None,
    merchant_name: str | None,
    occurred: datetime | None,
    category_value: Category | IncomeCategory | None,
    engine: str = "llm",
) -> float:
    """按字段完整度算置信度，不采用模型自评。

    参数:
        amount / merchant_name / occurred / category_value: 清洗后的字段，缺失传 None。
        engine: rule 表示规则兜底，分数封顶 0.6。

    返回:
        0.05~0.99 之间的小数；字段越全越接近 1。
    """
    score = 1.0
    if amount is None:
        score -= 0.5
    if category_value is None:
        score -= 0.2
    if occurred is None:
        score -= 0.15
    if merchant_name is None:
        score -= 0.1
    if engine == "rule":
        score = min(score, 0.6)
    return round(min(max(score, 0.05), 0.99), 2)


def _income_category(raw: object) -> IncomeCategory | None:
    """把模型给的收入类别文本转成 IncomeCategory；不认识返回 None。"""
    if not isinstance(raw, str):
        return None
    try:
        return IncomeCategory(raw.strip())
    except ValueError:
        return None


def _parse_item(raw: dict, text: str) -> tuple[ExpenseItem, str | None]:
    """清洗单笔模型输出，返回结果与一条可反馈给模型的问题描述。

    参数:
        raw: items 数组里的一项，字段可能缺失或类型不对。
        text: 用户原话，raw_text 缺失时用它兜底。

    返回:
        (ExpenseItem, problem)。problem 非空表示需要让模型修正，
        但这一项仍然保留，不整条丢弃。
    """
    warnings: list[str] = []
    problems: list[str] = []

    raw_amount = raw.get("amount")
    parsed_cents = amount_cents(raw_amount)
    cents = parsed_cents
    if parsed_cents is not None and parsed_cents > MAX_AMOUNT_CENTS:
        cents = None
        warnings.append("金额超出可记录范围，已置空")
    elif parsed_cents is None and raw_amount not in (None, ""):
        warnings.append("金额无法识别，已置空")
        problems.append("amount 不是有效数字")

    raw_direction = raw.get("direction")
    item_direction = (
        Direction.INCOME
        if str(raw_direction).strip().lower() == Direction.INCOME.value
        else Direction.EXPENSE
    )

    raw_category = raw.get("category")
    if item_direction is Direction.INCOME:
        # 收入类别与消费类别是两套枚举，按方向分别校验。
        parsed_category = _income_category(raw_category)
        allowed_text = INCOME_CATEGORY_TEXT
    else:
        parsed_category = category(raw_category)
        allowed_text = CATEGORY_TEXT
    if parsed_category is None and isinstance(raw_category, str) and raw_category.strip():
        warnings.append(f"类别「{raw_category.strip()[:10]}」不在可选范围，已置空")
        problems.append(f"category 不在 {allowed_text} 之内")

    parsed_at = occurred_at(raw.get("occurred_at"))
    if parsed_at is not None and parsed_at > datetime.now(UTC) + timedelta(days=1):
        parsed_at = None
        warnings.append("时间像是未来日期，已置空")
    if raw.get("occurred_at") and parsed_at is None:
        warnings.append("时间无法解析，已置空")
        problems.append("occurred_at 不是合法 ISO8601 时间")

    parsed_merchant = merchant(raw.get("merchant"))
    raw_text = raw.get("raw_text")
    raw_text = raw_text.strip()[:500] if isinstance(raw_text, str) and raw_text.strip() else text

    item = ExpenseItem(
        amount_cents=cents,
        merchant=parsed_merchant,
        occurred_at=parsed_at,
        category=parsed_category,
        raw_text=raw_text,
        confidence=_confidence(cents, parsed_merchant, parsed_at, parsed_category),
        warnings=tuple(warnings),
        direction=item_direction,
    )
    return item, (problems[0] if problems else None)


def _parse_payload(payload: dict, text: str) -> tuple[list[ExpenseItem], list[IgnoredItem], list[str]]:
    """把模型返回的对象拆成 items、ignored 与需要修复的问题列表。

    参数:
        payload: client.extract_json() 返回的 dict。
        text: 用户原话。

    返回:
        (items, ignored, problems)；problems 最多三条，用于修复重试。
    """
    items: list[ExpenseItem] = []
    ignored: list[IgnoredItem] = []
    problems: list[str] = []

    raw_items = payload.get("items")
    if isinstance(raw_items, list):
        for entry in raw_items:
            if not isinstance(entry, dict):
                problems.append("items 元素必须是对象")
                continue
            item, problem = _parse_item(entry, text)
            items.append(item)
            if problem:
                problems.append(problem)
    elif raw_items is not None:
        problems.append("items 必须是数组")

    raw_ignored = payload.get("ignored")
    if isinstance(raw_ignored, list):
        for entry in raw_ignored:
            if not isinstance(entry, dict):
                continue
            ignored_text = entry.get("text")
            if not isinstance(ignored_text, str) or not ignored_text.strip():
                continue
            reason = entry.get("reason")
            ignored.append(
                IgnoredItem(
                    text=ignored_text.strip()[:200],
                    reason=reason if reason in _IGNORE_REASONS else "other",
                )
            )

    return items, ignored, problems[:_MAX_PROBLEMS]


def _quality(items: list[ExpenseItem]) -> int:
    """粗略衡量一批结果的好坏：有金额记两分，有类别记一分。"""
    return sum((2 if item.amount_cents else 0) + (1 if item.category else 0) for item in items)


def _ask(text: str, hint: str) -> dict:
    """调用模型抽一句话，hint 非空时要求它修正上次的问题。"""
    return client.extract_json(
        client.TASK_TEXT,
        prompts.render(prompts.TEXT_PROMPT, datetime.now(APP_TZ)),
        text,
        hint=hint,
    )


def extract(text: str) -> TextExtraction:
    """把一句话解析成结构化支出。

    参数:
        text: 用户输入的自然语言，已去除首尾空格，长度 1~500。

    返回:
        TextExtraction：items 为空表示没有可记账的消费；engine 为 llm 或 rule。
    """
    try:
        items, ignored, problems = _parse_payload(_ask(text, ""), text)
        if problems:
            try:
                retry_payload = _ask(text, "；".join(problems))
                retry_items, retry_ignored, _ = _parse_payload(retry_payload, text)
                # 两次都保留，取字段更全的那次，避免修复反而变差。
                if _quality(retry_items) >= _quality(items):
                    items, ignored = retry_items, retry_ignored
            except client.AiUnavailable as exc:
                logger.warning("修复重试失败，沿用第一次结果：%s", exc)

        if items or ignored:
            return TextExtraction(tuple(items), tuple(ignored), "llm")
        return TextExtraction((), (), "llm", ("没识别出消费金额，可以补充金额再试",))
    except client.AiUnavailable as exc:
        # 没有本地兜底：模型调用失败向上抛，由路由转成 503。
        logger.warning("文本抽取失败：%s", exc)
        raise
