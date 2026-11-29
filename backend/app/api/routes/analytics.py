"""分析接口：CSV 账单导入、月度支出趋势、按条件导出 CSV。"""

from datetime import datetime
from typing import Annotated, Self

from fastapi import APIRouter, File, Query, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app import analytics, operations
from app.api.dependencies import ConnDep
from app.core.errors import VALIDATION_ERROR_RESPONSES, ApiError
from app.models import Category, Direction, IncomeCategory, Source
from app.utils import APP_TZ, ensure_utc

analytics_router = APIRouter(
    prefix="/analytics",
    tags=["分析"],
    # 422 使用统一 ErrorResponse，与其余业务路由保持一致。
    responses=VALIDATION_ERROR_RESPONSES,
)

# 路由实例别名，注册时 analytics_router / router 两种引用名都可用。
router = analytics_router

# CSV 导入行的固定备注，用于区分数据来源，也便于清理导入数据。
_IMPORT_NOTE = "CSV导入"

# 趋势与导出单次最多处理的账目数，避免超大表拖慢请求。
_MAX_ROWS = 10_000

# 导入响应里最多回传的错误条数，防止坏文件返回过长响应。
_MAX_IMPORT_ERRORS = 20


class ImportErrorItem(BaseModel):
    """一条导入失败记录。"""

    row: int = Field(..., description="数据行号，从 1 开始，不含表头")
    reason: str = Field(..., description="失败原因，可直接展示")


class ImportResult(BaseModel):
    """POST /analytics/import 的响应。

    imported + failed = total；errors 最多 20 条，
    失败行数超过 20 时只返回前 20 条原因，failed 仍为真实失败总数。
    """

    imported: int = Field(..., description="成功入库的数据行数")
    failed: int = Field(..., description="校验失败的数据行数，不写库")
    total: int = Field(..., description="CSV 数据行总数，不含表头")
    errors: list[ImportErrorItem] = Field(
        default_factory=list,
        description=f"失败原因，最多 {_MAX_IMPORT_ERRORS} 条",
    )


class TrendItem(BaseModel):
    """月度趋势中的一个自然月。"""

    month: str = Field(..., description="月份，格式 YYYY-MM")
    total_cents: int = Field(..., description="当月支出合计，单位「分」")
    count: int = Field(..., description="当月账目笔数")
    mom_ratio: float | None = Field(
        None,
        description="环比，(本月-上月)/上月，保留 4 位小数；首月或上月为 0 时为 null",
    )
    moving_avg_cents: int = Field(..., description="含当月的最近 3 个月移动平均，单位「分」")


class TrendResult(BaseModel):
    """GET /analytics/trend 的响应。"""

    months: int = Field(..., description="查询的月份数，与请求参数一致")
    direction: Direction = Field(..., description="趋势方向：expense=支出，income=收入")
    total_cents: int = Field(..., description="items 各月合计，单位「分」")
    items: list[TrendItem] = Field(..., description="从最早到本月，月份连续")


class ExportQuery(BaseModel):
    """GET /analytics/export 的查询参数。

    from / to 的语义与 schemas.DateRangeQuery 一致：闭区间、
    必须带时区（无时区直接报错），转成 UTC 后比较，且 from 不能晚于 to。
    category 为空表示不限类别。
    """

    model_config = ConfigDict(populate_by_name=True)

    date_from: datetime | None = Field(None, alias="from", description="起始时间（含），ISO 8601 带时区")
    date_to: datetime | None = Field(None, alias="to", description="结束时间（含），ISO 8601 带时区")
    category: Category | IncomeCategory | None = Field(
        None, description="按类别筛选；不传表示全部类别"
    )
    direction: Direction | None = Field(
        None, description="按方向筛选；不传表示收支都导出"
    )

    @field_validator("date_from", "date_to")
    @classmethod
    def _normalize(cls, value: datetime | None) -> datetime | None:
        """把每个非空时间转成 UTC；None 原样返回。"""
        return None if value is None else ensure_utc(value)

    @model_validator(mode="after")
    def _check_order(self) -> Self:
        """校验起始时间不晚于结束时间，避免导出空文件让人误以为没有数据。"""
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("from 不能晚于 to")
        return self


def _export_filename(date_from: datetime | None, date_to: datetime | None) -> str:
    """生成导出文件名：有边界的按 +08:00 日期命名，没有边界的写 all。"""
    start = date_from.astimezone(APP_TZ).strftime("%Y%m%d") if date_from else "all"
    end = date_to.astimezone(APP_TZ).strftime("%Y%m%d") if date_to else "all"
    return f"transactions_{start}_{end}.csv"


@analytics_router.post(
    "/import",
    response_model=ImportResult,
    summary="导入 CSV 账单",
    description=(
        "上传 CSV 导入账目。列名兼容 amount/merchant/category/occurred_at 与中文别名"
        "（金额/商户/类别/时间），编码先按 UTF-8（含 BOM）读取，失败回退 GBK。\n\n"
        "金额按「分」入库，支持 25、25.5、¥25、1,234.5 等写法；"
        "时间支持 2026-10-12 12:30、ISO 8601 与纯日期，无时区按 +08:00 解释，"
        "晚于今天的行拒绝导入；类别必须是 7 个固定中文值之一。\n\n"
        "校验失败的行不写库，失败原因见 errors；成功的行逐笔写入 transactions，"
        "来源记为 manual，备注记为「CSV导入」。"
    ),
)
def import_csv(
    conn: ConnDep,
    file: Annotated[UploadFile, File(description="CSV 文件，UTF-8 或 GBK 编码")],
) -> ImportResult:
    """解析上传的 CSV，并把通过校验的行逐笔写入 transactions。

    参数:
        conn: 请求级连接，交给 operations.create_transaction() 写入。
        file: multipart 字段 file；按 utf-8-sig -> gbk 的顺序解码。

    返回:
        ImportResult：imported 为成功写入行数，failed 为校验失败行数，
        total 为数据行总数，errors 为前 20 条失败原因（行号从 1 开始）。

    异常:
        ApiError(INVALID_CSV, 400)：文件编码、表头或 CSV 结构不可用。
    """
    content = file.file.read()
    try:
        frame = analytics.load_csv(content)
    except analytics.CsvImportError as exc:
        raise ApiError(
            code="INVALID_CSV",
            message=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from exc

    parsed = analytics.parse_rows(frame)
    for row in parsed.rows:
        operations.create_transaction(
            conn,
            amount_cents=row.amount_cents,
            merchant=row.merchant,
            occurred_at=row.occurred_at,
            category=row.category,
            source=Source.MANUAL,
            note=_IMPORT_NOTE,
        )
    return ImportResult(
        imported=len(parsed.rows),
        failed=len(parsed.errors),
        total=len(parsed.rows) + len(parsed.errors),
        errors=[
            ImportErrorItem(row=error.row, reason=error.reason)
            for error in parsed.errors[:_MAX_IMPORT_ERRORS]
        ],
    )


@analytics_router.get(
    "/trend",
    response_model=TrendResult,
    summary="月度支出趋势",
    description=(
        "返回最近 N 个自然月的支出合计、笔数、环比与 3 个月移动平均。\n\n"
        "月份按 +08:00 划分，items 从最早到本月连续排列，没有账目的月份补 0；"
        "mom_ratio 首月为 null，上月为 0 时也为 null；moving_avg_cents 为整数分。"
    ),
)
def expense_trend(
    conn: ConnDep,
    months: Annotated[
        int,
        Query(ge=1, le=24, description="统计最近几个自然月，1~24"),
    ] = 6,
    direction: Annotated[
        Direction, Query(description="趋势方向：expense=支出（默认），income=收入")
    ] = Direction.EXPENSE,
) -> TrendResult:
    """查询最近 N 个自然月的支出并按月聚合。

    参数:
        conn: 请求级连接，交给 operations.list_transactions() 取数。
        months: 月份数量，1~24，默认 6。

    返回:
        TrendResult：months 原样返回；total_cents 为各月合计；
        items 按月份升序，每项含 total_cents / count / mom_ratio / moving_avg_cents。

    调用关系:
        起点由 analytics.trend_window() 按 +08:00 算出 ->
        operations.list_transactions(date_from=起点, limit=10000) 取数 ->
        analytics.monthly_trend() 用 pandas 按月聚合。
    """
    date_from, labels = analytics.trend_window(months)
    items, _ = operations.list_transactions(
        conn,
        date_from=date_from,
        direction=direction,
        limit=_MAX_ROWS,
        offset=0,
    )
    trend = analytics.monthly_trend(items, labels)
    return TrendResult(
        months=months,
        direction=direction,
        total_cents=trend.total_cents,
        items=[
            TrendItem(
                month=item.month,
                total_cents=item.total_cents,
                count=item.count,
                mom_ratio=item.mom_ratio,
                moving_avg_cents=item.moving_avg_cents,
            )
            for item in trend.items
        ],
    )


@analytics_router.get(
    "/export",
    summary="导出账单 CSV",
    description=(
        "按 from / to 时间范围与 category 类别导出账目，返回 text/csv 附件。\n\n"
        "文件为 UTF-8 BOM 编码，Excel 直接打开不乱码；"
        "列为 id, amount_cents, amount_yuan, merchant, category, occurred_at, source, note，"
        "occurred_at 为 UTC 的 ISO 8601 时间。最多导出 10000 条，"
        "响应头 X-Total-Count 是筛选命中的总条数。"
    ),
)
def export_csv(
    params: Annotated[ExportQuery, Query()],
    conn: ConnDep,
) -> Response:
    """按筛选条件导出账目为 CSV 文件。

    参数:
        params: from / to / category；from、to 已转 UTC 且校验先后顺序。
        conn: 请求级连接，交给 operations.list_transactions() 取数。

    返回:
        text/csv 响应，正文为带 BOM 的 CSV，Content-Disposition 带文件名
        transactions_<from>_<to>.csv；时间为空的边界写作 all。

    调用关系:
        operations.list_transactions(date_from, date_to, category,
        limit=10000, offset=0) -> analytics.build_export_csv()。
    """
    items, total = operations.list_transactions(
        conn,
        date_from=params.date_from,
        date_to=params.date_to,
        category=params.category,
        direction=params.direction,
        limit=_MAX_ROWS,
        offset=0,
    )
    return Response(
        content=analytics.build_export_csv(items),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{_export_filename(params.date_from, params.date_to)}"'
            ),
            "X-Total-Count": str(total),
        },
    )
