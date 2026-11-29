"""智能助手：多轮对话的编排与会话持久化。

模型可多轮调用后端查账工具，数字来自 SQL，再由模型组织回答。
没有本地兜底：未接入大模型时由路由报错提示配置，调用失败由路由转成 503。

记账写入仍然走「草稿 -> 用户确认 -> POST /transactions」，助手不会直接落库。
"""

import logging
from dataclasses import dataclass, field

from app.core.database import Connection

from app import operations
from app.ai import agent as ai_agent

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AgentReply:
    """一次对话的结果。

    engine 恒为 llm：没有本地兜底，未接入大模型时由路由直接报错。
    actions 是模型本轮实际执行的查账工具记录。
    conversation_id 只为兼容旧响应保留，接入纯兼容接口后恒为 None。
    """

    session_id: str
    reply: str
    engine: str
    conversation_id: str | None
    actions: list[dict] = field(default_factory=list)


def chat(conn: Connection, message: str, session_id: str | None = None) -> AgentReply:
    """处理一条用户消息，返回助手回复并落库。

    参数:
        conn: 请求级连接。
        message: 用户输入，长度由 schema 校验。
        session_id: 前端持有的会话 id；为空时新建会话。

    返回:
        AgentReply：会话 id、回复文本、生成方式与本轮工具调用记录。

    异常:
        AiUnavailable：没有本地兜底，模型不可用时向上抛，由路由转成明确错误。
    """
    session = operations.get_or_create_chat_session(conn, session_id)
    operations.add_chat_message(conn, session.session_id, "user", message)

    actions: list[dict] = []
    result = ai_agent.respond(conn, session.session_id, message)
    reply, actions, engine = result.reply, result.actions, result.engine

    operations.add_chat_message(conn, session.session_id, "assistant", reply)
    return AgentReply(
        session_id=session.session_id,
        reply=reply,
        engine=engine,
        conversation_id=None,
        actions=actions,
    )
