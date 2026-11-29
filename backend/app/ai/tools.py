"""查账工具：模型通过 function calling 调用的三个只读工具。

TOOLS 是给模型的 OpenAI function schema，可选取值（类别、intent）都写死在 enum 里；
execute() 只按工具名分发，参数校验与 SQL 查询在 tool_queries 里，
结果只来自数据库，不做任何本地估算。

金额口径：返回的 amount_cents / total_cents 一律是「分」；只有 summary 换算成元，
方便模型直接复述。
"""

from app.core.database import Connection

from app.ai import tool_queries
from app.ai.tool_queries import ToolError
from app.models import Category, Direction, IncomeCategory

# 与枚举同步的取值；工具 schema 使用。
CATEGORY_VALUES: tuple[str, ...] = tuple(item.value for item in Category)
INCOME_CATEGORY_VALUES: tuple[str, ...] = tuple(item.value for item in IncomeCategory)
DIRECTION_VALUES: tuple[str, ...] = tuple(item.value for item in Direction)

# query_transactions 支持的查询意图。
INTENT_VALUES: tuple[str, ...] = ("total", "count", "top", "list")


TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "query_transactions",
            "description": (
                "查询账本流水：按方向、类别、商户关键词和日期范围做统计或列明细。"
                "默认只查支出；查收入时传 direction=income。金额单位是分。intent 必填。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "intent": {
                        "type": "string",
                        "enum": list(INTENT_VALUES),
                        "description": (
                            "total=合计金额，count=笔数，top=哪类花得最多，list=逐笔明细"
                        ),
                    },
                    "direction": {
                        "type": "string",
                        "enum": list(DIRECTION_VALUES),
                        "description": (
                            "收支方向：expense=支出（默认），income=收入；"
                            "用户问工资、奖金、退款时传 income"
                        ),
                    },
                    "category": {
                        "type": "string",
                        "enum": list(CATEGORY_VALUES + INCOME_CATEGORY_VALUES),
                        "description": (
                            "限定类别；不传表示全部类别。支出用消费类别，收入用收入类别"
                        ),
                    },
                    "merchant": {
                        "type": "string",
                        "description": "商户关键词，按包含匹配，例如「星巴克」；不传表示不限商户",
                    },
                    "date_from": {
                        "type": "string",
                        "description": "起始日期 YYYY-MM-DD，含当天，按东八区解析",
                    },
                    "date_to": {
                        "type": "string",
                        "description": "结束日期 YYYY-MM-DD，含当天，按东八区解析",
                    },
                },
                "required": ["intent"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "budget_status",
            "description": (
                "查询某个月的预算使用情况：每条预算的额度、已用金额、已用比例和状态"
                "（normal=正常，warning=接近上限，exceeded=已超支）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "month": {
                        "type": "string",
                        "description": "月份 YYYY-MM；不传表示当前月份",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "category_list",
            "description": "列出账本支持的 7 个消费类别。",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
]


def execute(name: str, arguments: dict, conn: Connection) -> dict:
    """执行一个查账工具，返回可直接 JSON 序列化的结果。

    参数:
        name: 工具名，必须是 TOOLS 里的三个之一。
        arguments: 模型给出的参数对象，已解析成 dict；本函数再做一次校验。
        conn: 请求级数据库连接。

    返回:
        dict：查询结果。金额字段单位统一为「分」（amount_cents / total_cents），
        summary 是一条可直接展示的中文摘要。

    异常:
        ToolError：工具不存在、参数不合法或查询失败；调用方把消息回填给模型重试。
    """
    if not isinstance(arguments, dict):
        raise ToolError("工具参数必须是一个 JSON 对象")
    if name == "query_transactions":
        return tool_queries._query_transactions(arguments, conn)
    if name == "budget_status":
        return tool_queries._budget_status(arguments, conn)
    if name == "category_list":
        return tool_queries._category_list()
    raise ToolError(
        f"没有名为 {name} 的工具；可用工具：query_transactions、budget_status、category_list"
    )
