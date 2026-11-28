"""多轮查账编排：模型通过 function calling 调后端工具，答案里的数字全部来自 SQL。

流程：系统提示（含参考时间与账本边界）→ 最近历史 + 本轮输入 → 带 tool_choice=auto
的模型调用 → 有 tool_calls 就执行并按 OpenAI 格式回填 assistant / tool 消息 → 最多三轮
→ 没有 tool_calls 的正文就是回答。工具参数不合法时把错误文本回填给模型，让它改参数重试。

模型不可用时抛 client.AiUnavailable，由 chat.py 降级到本地兜底。
"""

import json
import logging
from dataclasses import dataclass
from datetime import datetime

from pymysql.connections import Connection

from app.ai import client, memory, prompts, tools
from app.utils import APP_TZ

logger = logging.getLogger(__name__)

# 一次回答内最多几轮「模型请求工具 → 后端执行」的往返。
_MAX_TOOL_ROUNDS = 3

# 单轮模型调用的超时与重试预算：三轮最坏 30 秒，仍在前端 40 秒超时之内。
# 工具循环不能用默认的 15 秒 × 2 次，否则一次回答最坏会被拖到一分半。
_ROUND_TIMEOUT = 10.0
_ROUND_RETRIES = 0

_FALLBACK_REPLY = "这个统计我暂时算不出来，换个说法试试"


@dataclass(frozen=True, slots=True)
class AgentResult:
    """一次查账对话的结果。

    reply: 最终回复文本。
    actions: 本轮实际执行的工具调用记录，元素为 {tool, arguments, summary}。
    engine: 生成方式，模型路径固定为 llm；本地兜底由调用方处理。
    """

    reply: str
    actions: list[dict]
    engine: str


def _run_tool(call: dict, conn: Connection) -> tuple[str, dict, str]:
    """执行一次工具调用。

    参数:
        call: client.chat_with_tools() 返回的工具调用，含 name 与原始 arguments 字符串。
        conn: 请求级连接。

    返回:
        (回填给模型的 JSON 文本, 记录到 actions 的参数, 人类可读摘要)。

    工具抛出的错误不向上传：把错误文本作为工具结果回填，让模型改参数重试；
    JSON 解析失败与数据库异常同样按错误结果处理，避免一次参数错误打断整轮对话。
    """
    name = call.get("name") or ""
    raw_arguments = call.get("arguments")
    arguments: dict = {}
    try:
        parsed = (
            json.loads(raw_arguments)
            if isinstance(raw_arguments, str) and raw_arguments.strip()
            else {}
        )
        if not isinstance(parsed, dict):
            raise tools.ToolError("工具参数必须是一个 JSON 对象")
        arguments = parsed
        result = tools.execute(name, arguments, conn)
        summary = result.get("summary") or f"{name} 执行完成"
        return json.dumps(result, ensure_ascii=False), arguments, summary
    except json.JSONDecodeError:
        message = "工具参数不是合法 JSON"
    except tools.ToolError as exc:
        message = str(exc)
    except Exception as exc:  # 查询失败也要让对话继续，最终由模型向用户解释
        logger.exception("查账工具执行失败 tool=%s", name)
        message = f"工具执行失败：{exc.__class__.__name__}"
    return json.dumps({"error": message}, ensure_ascii=False), arguments, f"执行失败：{message}"


def respond(conn: Connection, session_id: str, message: str) -> AgentResult:
    """处理一条查账消息，必要时多轮调用工具。

    参数:
        conn: 请求级连接。
        session_id: 会话 id，用于取最近历史。
        message: 本轮用户输入。

    返回:
        AgentResult：reply 为最终回复，actions 为本轮实际执行的工具调用记录。

    异常:
        client.AiUnavailable：未配置模型、请求失败或模型没有任何输出，调用方走本地兜底。
    """
    now = datetime.now(APP_TZ)
    messages: list[dict] = [
        *memory.history(conn, session_id, message),
        {"role": "user", "content": message},
    ]
    actions: list[dict] = []
    last_content = ""

    for _ in range(_MAX_TOOL_ROUNDS):
        response = client.chat_with_tools(
            prompts.build_agent_system(now),
            messages,
            tools.TOOLS,
            timeout_s=_ROUND_TIMEOUT,
            retries_n=_ROUND_RETRIES,
        )
        content = response.get("content") or ""
        calls = response.get("tool_calls") or []
        if not calls:
            return AgentResult(reply=content.strip(), actions=actions, engine="llm")

        last_content = content.strip() or last_content
        # 按 OpenAI 格式回填 assistant(tool_calls)，再逐条追加 tool 结果。
        messages.append(
            {
                "role": "assistant",
                "content": content,
                "tool_calls": [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": call["arguments"],
                        },
                    }
                    for call in calls
                ],
            }
        )
        for call in calls:
            result_text, arguments, summary = _run_tool(call, conn)
            actions.append(
                {"tool": call["name"], "arguments": arguments, "summary": summary}
            )
            messages.append(
                {"role": "tool", "tool_call_id": call["id"], "content": result_text}
            )

    logger.warning(
        "查账工具调用达到轮数上限 tool=%s", [item["tool"] for item in actions]
    )
    return AgentResult(
        reply=last_content or _FALLBACK_REPLY,
        actions=actions,
        engine="llm",
    )
