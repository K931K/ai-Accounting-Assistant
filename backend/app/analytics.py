"""账单分析的 pandas 逻辑：CSV 读取清洗、月度聚合、导出文件生成。

本模块不访问数据库：取数与写库由调用方通过 operations 完成，
这里只处理 DataFrame、金额与时间文本解析、CSV 编码。

约定：金额统一为整数「分」，时间统一为 UTC；
CSV 导入的错误行只返回原因、不写库。
"""

import io
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import pandas as pd

from app.models import Category, TransactionRow
from app.utils import APP_TZ, MAX_AMOUNT_CENTS


class CsvImportError(ValueError):
    """整个 CSV 文件不可用（编码、表头或结构错误）；路由据此返回 400。"""


@dataclass(frozen=True, slots=True)
class RowError:
    """一条数据行的校验失败原因。row 从 1 开始，只计数据行、不含表头。"""

    row: int
    reason: str


@dataclass(frozen=True, slots=True)
class ParsedRow:
    """通过校验、可以入库的一行账目。"""

    row: int
    amount_cents: int
    merchant: str
    category: Category
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class ParsedCsv:
    """CSV 解析结果：可入库的行与逐行错误。"""

    rows: list[ParsedRow]
    errors: list[RowError]


@dataclass(frozen=True, slots=True)
class MonthAggregate:
    """一个自然月的支出汇总与派生指标。"""

    month: str
    total_cents: int
    count: int
    mom_ratio: float | None
    moving_avg_cents: int


@dataclass(frozen=True, slots=True)
class TrendResult:
    """月度趋势聚合结果；total_cents 为 items 的合计。"""

    total_cents: int
    items: list[MonthAggregate]


# CSV 表头别名 -> 内部列名；内部列名与账目字段一致。
_COLUMN_ALIASES = {
    "amount": "amount",
    "金额": "amount",
    "merchant": "merchant",
    "商户": "merchant",
    "category": "category",
    "类别": "category",
    "occurred_at": "occurred_at",
    "时间": "occurred_at",
}

# 必需列及其在错误提示里展示的名称。
_REQUIRED_COLUMNS = (
    ("amount", "金额"),
    ("merchant", "商户"),
    ("category", "类别"),
    ("occurred_at", "时间"),
)

# 金额解析前去掉千分位逗号、空白与人民币符号。
_AMOUNT_NOISE = re.compile(r"[,\s¥￥]")

# 商户名上限：导出的商户列要能在表格里一屏读完，超过的行提前记错误。
_MERCHANT_MAX = 30

# 导出列顺序即接口契约，Excel 打开后按此顺序显示。
_EXPORT_COLUMNS = (
    "id",
    "direction",
    "amount_cents",
    "amount_yuan",
    "merchant",
    "category",
    "occurred_at",
    "source",
    "note",
)


def _decode_csv(content: bytes) -> str:
    """按 utf-8-sig -> gbk 的顺序解码上传的 CSV 字节。

    先试 utf-8-sig 是因为 Excel 导出的 UTF-8 CSV 常带 BOM；
    gbk 兜住 Windows 中文环境导出的老文件。
    """
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise CsvImportError("CSV 编码无法识别，请使用 UTF-8 或 GBK 编码")


def load_csv(content: bytes) -> pd.DataFrame:
    """把上传的 CSV 字节读成只含四个必需列、单元格全为字符串的 DataFrame。

    参数:
        content: 上传文件的原始字节。

    返回:
        列名为 amount / merchant / category / occurred_at 的 DataFrame；
        未知列被忽略，空单元格保留为空字符串而不是 NaN。

    异常:
        CsvImportError: 编码无法识别、缺少必需列、同一字段出现多列或 CSV 结构损坏。
    """
    text = _decode_csv(content)
    try:
        frame = pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False)
    except pd.errors.EmptyDataError as exc:
        raise CsvImportError("CSV 内容为空或缺少表头") from exc
    except pd.errors.ParserError as exc:
        raise CsvImportError(f"CSV 格式错误：{exc}") from exc

    frame.columns = [str(column).strip().lstrip("\ufeff") for column in frame.columns]
    selected: dict[str, str] = {}
    for column in frame.columns:
        canonical = _COLUMN_ALIASES.get(column)
        if canonical is None:
            continue
        if canonical in selected:
            raise CsvImportError(
                f"CSV 中「{selected[canonical]}」和「{column}」对应同一字段 {canonical}，只保留一列"
            )
        selected[canonical] = column
    missing = [
        f"{label}（{canonical}）"
        for canonical, label in _REQUIRED_COLUMNS
        if canonical not in selected
    ]
    if missing:
        raise CsvImportError("CSV 缺少必需列：" + "、".join(missing))
    return frame[
        [selected[canonical] for canonical, _ in _REQUIRED_COLUMNS]
    ].rename(
        columns={selected[canonical]: canonical for canonical, _ in _REQUIRED_COLUMNS}
    )


def parse_amount_cents(raw: str) -> int:
    """把 CSV 里的金额文本解析成整数分。

    支持 "25"、"25.5"、"¥25"、"1,234.5" 等写法：先去掉货币符号与千分位，
    再按 Decimal 换算到分；超过两位小数的按四舍五入保留到分。

    异常:
        ValueError: 金额为空、不是数字、不大于 0 或超出单笔上限；消息可直接作为失败原因。
    """
    text = _AMOUNT_NOISE.sub("", raw.strip())
    if not text:
        raise ValueError("金额为空")
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"金额不是数字：{raw.strip()}") from exc
    if not amount.is_finite():
        raise ValueError(f"金额不是数字：{raw.strip()}")
    if amount < 0:
        raise ValueError(f"金额不能为负数：{raw.strip()}")
    if amount == 0:
        raise ValueError("金额不能为 0")
    cents = int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP))
    if cents <= 0:
        raise ValueError("金额不足一分")
    if cents > MAX_AMOUNT_CENTS:
        raise ValueError("金额超出单笔上限")
    return cents


def parse_merchant(raw: str) -> str:
    """校验并返回商户名：去首尾空格，不能为空，长度不超过 30 字。"""
    merchant = raw.strip()
    if not merchant:
        raise ValueError("商户为空")
    if len(merchant) > _MERCHANT_MAX:
        raise ValueError(f"商户名超过 {_MERCHANT_MAX} 字")
    return merchant


def parse_category(raw: str) -> Category:
    """把类别文本转成 Category；只接受 7 个固定中文值。"""
    text = raw.strip()
    if not text:
        raise ValueError("类别为空")
    try:
        return Category(text)
    except ValueError as exc:
        allowed = "、".join(category.value for category in Category)
        raise ValueError(f"类别「{text}」不在允许范围（{allowed}）") from exc


def parse_occurred_at(raw: str, now: datetime | None = None) -> datetime:
    """把 CSV 里的时间文本解析成 UTC datetime。

    支持 "2026-10-12 12:30"、"2026-10-12" 与 ISO 8601（含 Z 或时区偏移）；
    不带时区的按项目时区 +08:00 解释。

    参数:
        raw: 单元格原文。
        now: 判定「今天」用的当前时间，默认取系统时间；按 +08:00 比较日期。

    异常:
        ValueError: 时间为空、格式无法识别、晚于今天或早于数据库可存范围。
    """
    text = raw.strip()
    if not text:
        raise ValueError("时间为空")
    # fromisoformat 认 "YYYY-MM-DD HH:MM" 与带偏移的 ISO；"Z" 需换成显式偏移。
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        occurred_at = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"时间格式无法识别：{text}") from exc
    if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
        occurred_at = occurred_at.replace(tzinfo=APP_TZ)
    occurred_utc = occurred_at.astimezone(UTC)
    today = (now or datetime.now(UTC)).astimezone(APP_TZ).date()
    if occurred_utc.astimezone(APP_TZ).date() > today:
        raise ValueError("消费时间不能晚于今天")
    return occurred_utc


def _validate_record(
    record: dict[str, str],
    row_number: int,
    now: datetime,
) -> ParsedRow | RowError:
    """校验一行记录；同一行多个字段有问题时用「；」拼接全部原因。"""
    problems: list[str] = []

    amount_cents = 0
    try:
        amount_cents = parse_amount_cents(record["amount"])
    except ValueError as exc:
        problems.append(str(exc))

    merchant = ""
    try:
        merchant = parse_merchant(record["merchant"])
    except ValueError as exc:
        problems.append(str(exc))

    category: Category | None = None
    try:
        category = parse_category(record["category"])
    except ValueError as exc:
        problems.append(str(exc))

    occurred_at: datetime | None = None
    try:
        occurred_at = parse_occurred_at(record["occurred_at"], now)
    except ValueError as exc:
        problems.append(str(exc))

    if problems:
        return RowError(row=row_number, reason="；".join(problems))
    assert category is not None and occurred_at is not None
    return ParsedRow(
        row=row_number,
        amount_cents=amount_cents,
        merchant=merchant,
        category=category,
        occurred_at=occurred_at,
    )


def parse_rows(frame: pd.DataFrame) -> ParsedCsv:
    """逐行校验 DataFrame，返回可入库行与错误行。

    行号从 1 开始，只计数据行、不含表头；
    校验失败的行不产生任何写库动作，失败原因即 dry-run 说明。
    """
    now = datetime.now(UTC)
    rows: list[ParsedRow] = []
    errors: list[RowError] = []
    for row_number, record in enumerate(frame.to_dict(orient="records"), start=1):
        result = _validate_record(record, row_number, now)
        if isinstance(result, RowError):
            errors.append(result)
        else:
            rows.append(result)
    return ParsedCsv(rows=rows, errors=errors)


def trend_window(months: int, now: datetime | None = None) -> tuple[datetime, list[str]]:
    """算出最近 N 个自然月的查询起点与月份标签。

    参数:
        months: 月份数量，1~24，由路由的参数校验保证。
        now: 当前时间，默认取系统时间；按 +08:00 确定「本月」。

    返回:
        (起点时间, 月份标签列表)；起点为最早月份 1 日 00:00（+08:00），
        标签从最早到本月，格式 YYYY-MM。
    """
    current = (now or datetime.now(UTC)).astimezone(APP_TZ)
    month_index = current.year * 12 + current.month - 1
    labels = [
        f"{(month_index - step) // 12:04d}-{(month_index - step) % 12 + 1:02d}"
        for step in range(months - 1, -1, -1)
    ]
    year, month = int(labels[0][:4]), int(labels[0][5:])
    return datetime(year, month, 1, tzinfo=APP_TZ), labels


def _moving_average_cents(totals: list[int]) -> list[int]:
    """按含当月的最近 3 个月计算移动平均，四舍五入到整数分。"""
    averages: list[int] = []
    for index in range(len(totals)):
        window = totals[max(0, index - 2) : index + 1]
        averages.append(
            int((Decimal(sum(window)) / Decimal(len(window))).to_integral_value(rounding=ROUND_HALF_UP))
        )
    return averages


def monthly_trend(items: list[TransactionRow], labels: list[str]) -> TrendResult:
    """按自然月汇总支出，并计算环比与 3 个月移动平均。

    参数:
        items: 账目列表，occurred_at 必须带时区；调用方已按起始月份过滤。
        labels: trend_window() 给出的连续月份标签，从早到晚。

    返回:
        TrendResult：items 与 labels 一一对应，没有账目的月份补 0；
        mom_ratio 是相对上一月的环比，首月或上月支出为 0 时为 None；
        moving_avg_cents 是含当月的最近 3 个月合计均值，四舍五入到分。
    """
    if not labels:
        return TrendResult(total_cents=0, items=[])
    grouped: dict[str, tuple[int, int]] = {}
    if items:
        frame = pd.DataFrame(
            {
                "occurred_at": [item.occurred_at for item in items],
                "amount_cents": [item.amount_cents for item in items],
            }
        )
        frame["occurred_at"] = pd.to_datetime(frame["occurred_at"], utc=True)
        frame["month"] = frame["occurred_at"].dt.tz_convert(APP_TZ).dt.strftime("%Y-%m")
        aggregated = frame.groupby("month").agg(
            total_cents=("amount_cents", "sum"),
            count=("amount_cents", "count"),
        )
        grouped = {
            str(month): (int(row["total_cents"]), int(row["count"]))
            for month, row in aggregated.iterrows()
        }

    monthly = [grouped.get(label, (0, 0)) for label in labels]
    monthly_totals = [total for total, _ in monthly]
    moving_averages = _moving_average_cents(monthly_totals)
    aggregates: list[MonthAggregate] = []
    for index, (label, (month_total, count)) in enumerate(zip(labels, monthly, strict=True)):
        previous = monthly[index - 1][0] if index > 0 else 0
        mom_ratio = (
            None
            if index == 0 or previous == 0
            else round((month_total - previous) / previous, 4)
        )
        aggregates.append(
            MonthAggregate(
                month=label,
                total_cents=month_total,
                count=count,
                mom_ratio=mom_ratio,
                moving_avg_cents=moving_averages[index],
            )
        )
    return TrendResult(total_cents=sum(monthly_totals), items=aggregates)


def build_export_csv(items: list[TransactionRow]) -> bytes:
    """把账目列表生成带 UTF-8 BOM 的 CSV 字节。

    参数:
        items: 按接口筛选条件查到的账目，输出顺序与传入顺序一致。

    返回:
        utf-8-sig 编码的 CSV 字节，表头固定为
        id, direction, amount_cents, amount_yuan, merchant, category, occurred_at, source, note；
        occurred_at 统一为 UTC 的 ISO 8601 字符串，note 为空时输出空串。
    """
    frame = pd.DataFrame(
        [
            {
                "id": item.id,
                "direction": item.direction.value,
                "amount_cents": item.amount_cents,
                "amount_yuan": str(
                    (Decimal(item.amount_cents) / 100).quantize(Decimal("0.01"))
                ),
                "merchant": item.merchant,
                "category": item.category.value,
                "occurred_at": item.occurred_at.astimezone(UTC).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "source": item.source.value,
                "note": item.note or "",
            }
            for item in items
        ],
        columns=list(_EXPORT_COLUMNS),
    )
    return frame.to_csv(index=False).encode("utf-8-sig")
