"""查账问句解析：模型把问题转成类别、时间区间与意图，模型不可用时退回规则解析。"""

import logging
from dataclasses import dataclass
from datetime import datetime

from app.ai import client, prompts, rules
from app.ai.cleaning import category, confidence, date_range
from app.models import Category

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class QueryIntent:
    """一次问句解析的结果。"""

    category: Category | None
    date_from: datetime | None
    date_to: datetime | None
    intent: str
    confidence: float
    engine: str
    # False 表示问句里既没时间也没类别，且不像在问整体支出；
    # /query/ask 遇到 False 时给提示，不拿全量数据糊弄用户。
    understood: bool


def _intent(value: object) -> str:
    """模型给的意图必须落在四个取值内，其余按 total 处理。"""
    allowed = {"total", "count", "top", "list"}
    return value if isinstance(value, str) and value in allowed else "total"


def parse_query(question: str, now: datetime) -> QueryIntent:
    """把问句解析成查询条件。

    参数:
        question: 用户问题，已去首尾空格。
        now: 当前时间，用于规则兜底推算相对日期。

    返回:
        QueryIntent：没有限定条件时 category 与起止时间都为 None。
    """
    if client.configured():
        try:
            payload = client.extract_json(
                client.TASK_QUERY,
                prompts.render(prompts.QUERY_PROMPT, now),
                question,
            )
            date_from, date_to = date_range(
                payload.get("date_from"), payload.get("date_to")
            )
            parsed_category = category(payload.get("category"))
            return QueryIntent(
                category=parsed_category,
                date_from=date_from,
                date_to=date_to,
                intent=_intent(payload.get("intent")),
                confidence=confidence(payload.get("confidence")),
                engine="llm",
                understood=rules.question_understood(question, parsed_category, date_from, date_to),
            )
        except client.AiUnavailable as exc:
            logger.warning("查询解析退回规则：%s", exc)

    parsed = rules.parse_question(question, now)
    return QueryIntent(
        category=parsed["category"],
        date_from=parsed["date_from"],
        date_to=parsed["date_to"],
        intent=parsed["intent"],
        confidence=parsed["confidence"],
        engine="rule",
        understood=rules.question_understood(
            question, parsed["category"], parsed["date_from"], parsed["date_to"]
        ),
    )
