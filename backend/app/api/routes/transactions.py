"""记账接口：一句话解析、保存账目、列表与删除。"""

from typing import Annotated

from fastapi import APIRouter, Path, Query, status

from app import operations
from app.ai import text_extract
from app.api.dependencies import ConnDep, call_ai
from app.core.errors import VALIDATION_ERROR_RESPONSES, ApiError, ErrorResponse
from app.models import Source
from app.schemas import (
    CreateTransactionRequest,
    ParseTextRequest,
    Transaction,
    TransactionDraft,
    TransactionList,
    TransactionQuery,
)

transactions_router = APIRouter(
    prefix="/transactions",
    tags=["记账"],
    # 三个路由的 422 都使用统一 ErrorResponse，而不是 FastAPI 默认结构。
    responses=VALIDATION_ERROR_RESPONSES,
)

# POST /transactions/parse 的 OpenAPI 200 示例。
# 只用于文档展示；实际返回由 TransactionDraft 序列化，未识别字段会返回 null。
_DRAFT_EXAMPLE = {
    "draft_id": "6f1c9b2e8a4d4c1f9b7e5a3d2c1b0a9e",
    "source": "text",
    "amount_cents": 1250,
    "merchant": "沙县小吃",
    "occurred_at": "2026-11-27T04:00:00Z",
    "category": "餐饮",
    "confidence": 0.9,
    "missing_fields": [],
    "raw_text": "昨天在沙县小吃吃了 25，和同事 AA",
    "warnings": [],
    "engine": "llm",
}


def _ignored_warnings(ignored: tuple[text_extract.IgnoredItem, ...]) -> list[str]:
    """把模型判定为「不能记账」的片段转成给用户看的一句话。

    参数:
        ignored: text_extract.extract() 返回的忽略项，reason 为 income / transfer / question / other。

    返回:
        可直接展示的提示文案列表；没有忽略项时为空列表。
    """
    messages: list[str] = []
    for item in ignored:
        if item.reason == "income":
            messages.append(f"「{item.text}」看起来是收入，但没识别出金额，未保存")
        elif item.reason == "transfer":
            messages.append(f"「{item.text}」是还款或转账，不算消费，未保存")
        elif item.reason == "question":
            messages.append(f"「{item.text}」看起来是在提问，查账请用查账页")
        else:
            messages.append(f"「{item.text}」没识别成一笔账，未保存")
    return messages


def _missing_fields(item: text_extract.ExpenseItem | None) -> list[str]:
    """按草稿字段顺序列出未识别的字段名，供前端高亮。"""
    if item is None:
        return ["amount_cents", "merchant", "occurred_at", "category"]
    return [
        name
        for name, value in (
            ("amount_cents", item.amount_cents),
            ("merchant", item.merchant),
            ("occurred_at", item.occurred_at),
            ("category", item.category),
        )
        if value is None
    ]


@transactions_router.post(
    "/parse",
    response_model=TransactionDraft,
    summary="一句话记账：解析消费信息",
    description=(
        "将自然语言转换为结构化记账信息。\n\n"
        "engine 为 llm 表示大模型解析，rule 表示模型不可用时的规则兜底。"
        "amount_cents 可能为 null，表示未解析出金额，补齐后调用 POST /transactions 保存。\n\n"
        "warnings 里是识别过程中的提示：金额越界、类别不在枚举内、"
        "这句话其实是收入或还款等，前端应展示给用户。"
    ),
    responses={
        200: {"content": {"application/json": {"example": _DRAFT_EXAMPLE}}},
    },
)
def parse_text(payload: ParseTextRequest, conn: ConnDep) -> TransactionDraft:
    """将一句话解析成待确认的草稿，并写入 transaction_drafts。

    参数:
        payload: 请求体。text 已由 ParseTextRequest 去掉首尾空格，长度 1~500。
        conn: 请求级连接，交给 operations.save_draft() 写入草稿。

    返回:
        TransactionDraft：source 固定为 text；engine 标明解析引擎；
        missing_fields 列出所有值为 None 的字段；warnings 是识别提示。

    调用关系:
        call_ai() 先确认已接入大模型（没配置直接 400）-> text_extract.extract() 调模型
        -> operations.new_draft_id() 生成 draft_id -> operations.save_draft() 写入草稿。

    多笔处理:
        当前响应仍是一份草稿，模型识别出多笔时保存第一笔，其余在 warnings 里说明，
        等前端支持多张确认卡后，再改成返回草稿数组。
    """
    text = payload.text
    extraction = call_ai("解析这句话", text_extract.extract, text)

    warnings = _ignored_warnings(extraction.ignored) + list(extraction.warnings)
    primary = extraction.items[0] if extraction.items else None
    if len(extraction.items) > 1:
        warnings.append(
            f"识别到 {len(extraction.items)} 笔消费，当前一次只保存一笔，已取第一笔"
        )

    if primary is None:
        # 收入、还款、提问，或整句没看出消费：返回一份空草稿，让前端只展示提示。
        warnings.append("没识别出可记账的消费")
        draft = TransactionDraft(
            draft_id=operations.new_draft_id(),
            source=Source.TEXT,
            amount_cents=None,
            merchant=None,
            occurred_at=None,
            category=None,
            confidence=0.0,
            missing_fields=_missing_fields(None),
            raw_text=text,
            warnings=warnings,
            engine=extraction.engine,
        )
        return operations.save_draft(conn, draft)

    draft = TransactionDraft(
        # draft_id 与 transaction_drafts.draft_id 对应，保存账目时回传这个值。
        draft_id=operations.new_draft_id(),
        source=Source.TEXT,
        direction=primary.direction,
        amount_cents=primary.amount_cents,
        merchant=primary.merchant,
        occurred_at=primary.occurred_at,
        category=primary.category,
        confidence=primary.confidence,
        missing_fields=_missing_fields(primary),
        raw_text=primary.raw_text or text,
        warnings=warnings + list(primary.warnings),
        engine=extraction.engine,
    )
    # save_draft() 写入 transaction_drafts 并 commit；返回同一 draft 作为响应。
    return operations.save_draft(conn, draft)


@transactions_router.post(
    "",
    response_model=Transaction,
    status_code=status.HTTP_201_CREATED,
    summary="保存一笔账",
    description=(
        "保存一笔已确认的账目。\n\n"
        "传入 draft_id 时按草稿推断来源并删除草稿；不传时视为手工记账。"
    ),
    responses={
        201: {
            "content": {
                "application/json": {
                    "example": {
                        "id": 1,
                        "amount_cents": 2500,
                        "merchant": "食堂",
                        "occurred_at": "2026-11-11T04:30:00Z",
                        "category": "餐饮",
                        "source": "text",
                        "note": "和同事 AA",
                        "created_at": "2026-11-11T04:31:05Z",
                    }
                }
            }
        }
    },
)
def create_transaction(payload: CreateTransactionRequest, conn: ConnDep) -> Transaction:
    """把已确认的账目写入 transactions。

    参数:
        payload: CreateTransactionRequest；金额、商户、时间、类别已通过 schema 校验，
                 occurred_at 已转 UTC，note 空字符串已转 None。
        conn: 请求级连接，交给 operations.create_transaction()。

    返回:
        Transaction：入库后的账目，包含数据库生成的 id 和 created_at。

    调用关系:
        operations.create_transaction() 会按 payload.draft_id 查草稿：
        - 找到草稿：优先使用请求的 source，否则用草稿的 source，并删除草稿；
        - 传了 draft_id 但草稿不存在（已被消费）：返回 400 DRAFT_NOT_FOUND；
        - 不传 draft_id：source 为空时记为 manual。
        草稿删除与账目插入在同一次 commit 中完成。
    """
    # 字段原样交给 store；来源推断、草稿消费和事务提交都在 store 内完成。
    try:
        return operations.create_transaction(
            conn,
            amount_cents=payload.amount_cents,
            merchant=payload.merchant,
            occurred_at=payload.occurred_at,
            category=payload.category,
            source=payload.source,
            note=payload.note,
            draft_id=payload.draft_id,
            direction=payload.direction,
        )
    except operations.DraftNotFound as exc:
        raise ApiError(
            code="DRAFT_NOT_FOUND",
            message="草稿不存在或已被使用，请重新识别后再保存",
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from exc
    except operations.CategoryDirectionMismatch as exc:
        raise ApiError(
            code="INVALID_REQUEST",
            message=str(exc),
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        ) from exc


@transactions_router.delete(
    "/{transaction_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除一笔账",
    description="按 id 删除账目，成功返回 204 且没有响应体；id 不存在时返回 404。",
    responses={404: {"model": ErrorResponse, "description": "账目不存在"}},
)
def delete_transaction(
    transaction_id: Annotated[int, Path(description="账目 id", ge=1, le=2**63 - 1)],
    conn: ConnDep,
) -> None:
    """删除 transactions 中的一条记录。

    参数:
        transaction_id: 路径参数，对应 transactions.id，由 FastAPI 转成 int。
        conn: 请求级连接，交给 operations.delete_transaction()。

    返回:
        成功时无响应体（204）；id 不存在时抛 ApiError，由统一异常处理器转成
        {"code": "NOT_FOUND", "message": "账目不存在", "detail": {}}。
    """
    if not operations.delete_transaction(conn, transaction_id):
        raise ApiError(
            code="NOT_FOUND",
            message="账目不存在",
            status_code=status.HTTP_404_NOT_FOUND,
        )


@transactions_router.get(
    "",
    response_model=TransactionList,
    summary="查询账目列表",
    description="支持时间范围、类别筛选与分页。",
)
def list_transactions(
    params: Annotated[TransactionQuery, Query()],
    conn: ConnDep,
) -> TransactionList:
    """从 transactions 读取分页账目。

    参数:
        params: TransactionQuery；FastAPI 从 query string 解析
                from/to/category/direction/limit/offset。DateRangeQuery 已校验时区并转 UTC，
                且保证 from 不晚于 to。
        conn: 请求级连接，交给 operations.list_transactions()。

    返回:
        TransactionList：items 是当前页账目，total 是符合筛选条件的总条数。

    调用关系:
        operations.list_transactions() 先执行 COUNT 得到 total，再执行
        SELECT + ORDER BY occurred_at DESC, id DESC + LIMIT/OFFSET。
    """
    items, total = operations.list_transactions(
        conn,
        date_from=params.date_from,
        date_to=params.date_to,
        category=params.category,
        direction=params.direction,
        limit=params.limit,
        offset=params.offset,
    )
    return TransactionList(items=items, total=total)
