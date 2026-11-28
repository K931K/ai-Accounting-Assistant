"""智能助手：多轮对话的编排与会话持久化。

两种生成方式，按可用性依次降级：
- OpenAI 兼容接口：模型可多轮调用后端查账工具，数字来自 SQL，再由模型组织回答；
- 本地单轮解析：没有模型服务或调用失败时，至少把这句话解析成一笔草稿。

记账写入仍然走「草稿 -> 用户确认 -> POST /transactions」，助手不会直接落库。
"""

import logging
from dataclasses import dataclass, field

from pymysql.connections import Connection

from app import operations
from app.ai import agent as ai_agent
from app.ai import client, text_extract
from app.ai.client import AiUnavailable

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AgentReply:
    """一次对话的结果。

    engine 为 llm 表示由兼容接口按历史生成，local 表示本地单轮兜底。
    actions 是模型本轮实际执行的查账工具记录，本地兜底时为空列表。
    conversation_id 只为兼容旧响应保留，接入纯兼容接口后恒为 None。
    """

    session_id: str
    reply: str
    engine: str
    conversation_id: str | None
    actions: list[dict] = field(default_factory=list)


def _local_reply(extraction: text_extract.TextExtraction) -> str:
    """把本地单轮解析结果转成一句可读回复。"""
    if extraction.items:
        item = extraction.items[0]
        if item.amount_cents:
            category = item.category.value if item.category else "其他"
            merchant = item.merchant or "未识别商户"
            return (
                f"我识别到一笔支出：{item.amount_cents / 100:.2f} 元，"
                f"类别「{category}」，商户「{merchant}」。确认后我再帮你记进账本。"
            )
    if extraction.ignored:
        return f"「{extraction.ignored[0].text}」看起来不是一笔消费，我先不动账本。"
    return "这句里还没看出金额。可以具体一点，例如「午饭 25」；也可以问我「这个月花了多少」。"


def chat(conn: Connection, message: str, session_id: str | None = None) -> AgentReply:
    """处理一条用户消息，返回助手回复并落库。

    参数:
        conn: 请求级连接。
        message: 用户输入，长度由 schema 校验。
        session_id: 前端持有的会话 id；为空时新建会话。

    返回:
        AgentReply：会话 id、回复文本、生成方式与本轮工具调用记录。
    """
    session = operations.get_or_create_chat_session(conn, session_id)
    operations.add_chat_message(conn, session.session_id, "user", message)

    actions: list[dict] = []
    if not client.chat_configured():
        reply = _local_reply(text_extract.extract(message))
        engine = "local"
    else:
        try:
            result = ai_agent.respond(conn, session.session_id, message)
            reply, actions, engine = result.reply, result.actions, result.engine
        except AiUnavailable as exc:
            logger.warning("模型对话失败，退回本地解析：%s", exc)
            reply = _local_reply(text_extract.extract(message))
            engine = "local"

    operations.add_chat_message(conn, session.session_id, "assistant", reply)
    return AgentReply(
        session_id=session.session_id,
        reply=reply,
        engine=engine,
        conversation_id=None,
        actions=actions,
    )
