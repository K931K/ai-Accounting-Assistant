"""小票识别：把图片交给视觉模型抽取消费信息，并清洗识别结果；模型不可用时返回空结果。"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.ai import client, prompts
from app.ai.cleaning import amount_cents, category, confidence, merchant, occurred_at
from app.models import Category
from app.utils import APP_TZ, MAX_AMOUNT_CENTS

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ReceiptRecognition:
    """一次小票识别的结果。

    raw_text 保留识别到的文字，便于人工核对；warnings 记录拿不准的地方。
    """

    raw_text: str | None
    amount_cents: int | None
    merchant: str | None
    occurred_at: datetime | None
    category: Category | None
    confidence: float
    engine: str
    warnings: tuple[str, ...] = ()


def recognize(image: bytes, mime: str) -> ReceiptRecognition:
    """识别一张小票或支付截图。

    参数:
        image: 上传文件的内容字节，MIME 和大小已由接口层校验。
        mime: 图片的 MIME 类型，用于拼 data URL。

    返回:
        ReceiptRecognition：未识别字段为 None，engine 恒为 llm。

    异常:
        AiUnavailable：没接视觉模型或调用失败，由路由转成明确错误，不做本地兜底。
    """
    try:
        payload = client.extract_json(
            client.TASK_RECEIPT,
            prompts.render(prompts.RECEIPT_PROMPT, datetime.now(APP_TZ)),
            "请识别这张消费凭证。",
            image=image,
            mime=mime,
        )
    except client.AiUnavailable as exc:
        # 没有本地兜底：失败向上抛，由路由转成 400/503。
        logger.warning("小票识别失败：%s", exc)
        raise

    warnings: list[str] = []
    raw_warnings = payload.get("warnings")
    if isinstance(raw_warnings, list):
        warnings.extend(str(item).strip()[:120] for item in raw_warnings if str(item).strip())

    cents = amount_cents(payload.get("amount"))
    if cents is not None and cents > MAX_AMOUNT_CENTS:
        cents = None
        warnings.append("金额超出可记录范围，已置空")

    parsed_at = occurred_at(payload.get("occurred_at"))
    if parsed_at is not None and parsed_at > datetime.now(UTC) + timedelta(days=1):
        parsed_at = None
        warnings.append("识别出的时间晚于今天，已置空")

    raw_text = payload.get("raw_text")
    raw_text = raw_text.strip()[:2000] if isinstance(raw_text, str) and raw_text.strip() else None

    return ReceiptRecognition(
        raw_text=raw_text,
        amount_cents=cents,
        merchant=merchant(payload.get("merchant")),
        occurred_at=parsed_at,
        category=category(payload.get("category")),
        confidence=confidence(payload.get("confidence")),
        engine="llm",
        warnings=tuple(warnings),
    )
