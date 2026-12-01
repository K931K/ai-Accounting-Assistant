"""路由依赖：请求级数据库连接，以及大模型调用的统一守卫。

没有本地兜底：未接入大模型时返回 400 提示去配置，调用失败返回 503，
避免静默降级成规则解析让用户以为功能正常。
"""

from collections.abc import Callable
from typing import Annotated, TypeVar

from fastapi import Depends

from app.ai import client
from app.core.database import Connection, get_conn
from app.core.errors import ApiError

ConnDep = Annotated[Connection, Depends(get_conn)]

_T = TypeVar("_T")

# 未接入模型 / 调用失败时对外的错误码与文案；两条链路共用同一套口径。
_NOT_CONFIGURED_CODE = "AI_NOT_CONFIGURED"
_UNAVAILABLE_CODE = "AI_UNAVAILABLE"


def call_ai(action: str, func: Callable[..., _T], *args, **kwargs) -> _T:
    """执行一次文本模型调用。

    参数:
        action: 动作名，拼进「无法{action}」的提示，例如「解析这句话」。
        func / args / kwargs: 实际调用。

    异常:
        ApiError 400 AI_NOT_CONFIGURED：没配置密钥；
        ApiError 503 AI_UNAVAILABLE：调用失败或返回无法解析。
    """
    try:
        client.require_chat(action)
        return func(*args, **kwargs)
    except client.AiNotConfigured as exc:
        raise ApiError(code=_NOT_CONFIGURED_CODE, message=str(exc), status_code=400) from exc
    except client.AiUnavailable as exc:
        raise ApiError(
            code=_UNAVAILABLE_CODE,
            message="大模型调用失败，请稍后重试或检查模型配置",
            status_code=503,
        ) from exc


def call_vision(func: Callable[..., _T], *args, **kwargs) -> _T:
    """执行一次视觉模型调用，错误口径与 call_ai 一致。

    调用失败时把模型名和上游原因一并带出，避免只给一句「请稍后重试」看不出是配置问题。
    """
    try:
        client.require_vision()
        return func(*args, **kwargs)
    except client.AiNotConfigured as exc:
        raise ApiError(code=_NOT_CONFIGURED_CODE, message=str(exc), status_code=400) from exc
    except client.AiUnavailable as exc:
        raise ApiError(
            code=_UNAVAILABLE_CODE,
            message=(
                f"视觉模型调用失败（模型 {client.vision_model_name()}）：{str(exc)[:200]}"
            ),
            status_code=503,
        ) from exc
