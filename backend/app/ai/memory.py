"""多轮对话历史：取最近若干条消息作为模型上下文。"""

from pymysql.connections import Connection

from app import operations


def history(conn: Connection, session_id: str, message: str, limit: int = 10) -> list[dict]:
    """取最近的历史消息作为模型上下文。

    本轮用户消息在调用前已由 chat.py 落库，会出现在最后一条；
    内容和 message 一致时去掉，避免同一句话发两遍。

    参数:
        conn: 请求级连接。
        session_id: 会话 id。
        message: 本轮用户输入，用于识别并去掉已落库的重复消息。
        limit: 返回的消息条数上限。

    返回:
        OpenAI 消息格式的列表，按时间正序，只含 user / assistant 两种角色。
    """
    rows = operations.list_chat_messages(conn, session_id, limit=limit + 1)
    if rows and rows[-1]["role"] == "user" and rows[-1]["content"] == message:
        rows = rows[:-1]
    return [
        {"role": row["role"], "content": row["content"]}
        for row in rows
        if row["role"] in ("user", "assistant")
    ][-limit:]
