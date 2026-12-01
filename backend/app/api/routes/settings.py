"""AI 模型配置接口：读取、保存、连通性测试与清空。

单用户全局配置，密钥加密入库，接口只返回掩码。四个接口的生效规则一致：
数据库里有配置就用数据库的，没有（或被删除）时回落 backend/.env 的 AI_API_KEY / AI_BASE_URL / AI_MODEL。
"""

import time

from fastapi import APIRouter, status
from pydantic import BaseModel, Field

from app.ai import client
from app.core import settings
from app.core.errors import VALIDATION_ERROR_RESPONSES, ApiError, ErrorResponse
from app.schemas import AiSettingsOut, AiSettingsTestResult, AiSettingsUpdate

# 连通性测试的单次预算：比常规模型调用更短，设置页点「测试」不用长时间等待。
_TEST_TIMEOUT = 10.0

# 错误信息回显给前端前的截断长度，避免把整段网关 HTML 带出去。
_ERROR_MAX_LEN = 300


class _TestRequest(BaseModel):
    """POST /settings/ai/test 的请求体。

    api_key 可选：传了就用它做一次临时测试（不保存），不传则用当前生效的密钥。
    """

    api_key: str | None = Field(
        None,
        max_length=200,
        description="临时测试的密钥；不传或为空时使用已保存/环境变量里的密钥",
    )


settings_router = APIRouter(
    prefix="/settings",
    tags=["设置"],
    responses={
        # 密钥格式不合法、服务端缺少 APP_SECRET 都走 400 + 统一错误结构。
        400: {"model": ErrorResponse, "description": "密钥格式不合法或服务端缺少 APP_SECRET"},
        **VALIDATION_ERROR_RESPONSES,
    },
)


def _to_out(current: settings.AiSettings) -> AiSettingsOut:
    """把内部生效配置转成接口响应，明文密钥不参与转换。"""
    return AiSettingsOut(
        configured=bool(current["key_plain"]),
        provider="openai",
        model=current["model"],
        vision_model=current["vision_model"],
        base_url=current["base_url"],
        key_masked=current["key_masked"],
        updated_at=current["updated_at"],
        source=current["source"],
    )


def _validate_api_key(value: str) -> str:
    """去掉首尾空白后校验密钥：长度至少 8 位，且中间不能有空白字符。"""
    key = value.strip()
    if len(key) < 8 or any(character.isspace() for character in key):
        raise ApiError(
            code="INVALID_API_KEY",
            message="密钥长度至少 8 位，且不能包含空白字符",
        )
    return key


def _validate_base_url(value: str | None) -> str | None:
    """可选地址去空白；非空时必须是 http(s) 地址，空串按未传处理。"""
    if value is None:
        return None
    base_url = value.strip()
    if not base_url:
        return None
    if not base_url.startswith(("http://", "https://")):
        raise ApiError(
            code="INVALID_BASE_URL",
            message="base_url 必须以 http:// 或 https:// 开头",
        )
    return base_url


@settings_router.get(
    "/ai",
    response_model=AiSettingsOut,
    summary="读取模型配置",
    description="返回当前生效的模型地址、模型名、密钥掩码与配置来源，不回显明文密钥。",
)
def get_ai_settings() -> AiSettingsOut:
    """读取当前生效的模型配置。

    返回:
        AiSettingsOut：configured 表示是否有可用密钥；
        source 为 db（页面保存）、env（环境变量兜底）或 none（两处都没有）。
    """
    return _to_out(settings.load())


@settings_router.put(
    "/ai",
    response_model=AiSettingsOut,
    summary="保存模型配置",
    description=(
        "校验后把密钥加密写入数据库，返回与 GET 相同的结构。"
        "不传 base_url / model 时沿用当前生效值。"
    ),
)
def put_ai_settings(payload: AiSettingsUpdate) -> AiSettingsOut:
    """加密保存密钥与可选的地址、文本模型名、视觉模型名。

    参数:
        payload.api_key: 明文密钥，去首尾空白后长度至少 8 位且不含空白字符。
        payload.base_url: 可选，OpenAI 兼容地址；为空时沿用当前值。
        payload.model: 可选，文本模型名；为空时沿用当前值。
        payload.vision_model: 可选，小票识别用的视觉模型名；为空时沿用当前值。

    异常:
        400 INVALID_API_KEY：密钥格式不合法；
        400 INVALID_BASE_URL：地址不是 http(s) URL；
        400 SETTINGS_SECRET_MISSING：服务端未配置 APP_SECRET，无法加密保存。
    """
    api_key = _validate_api_key(payload.api_key)
    base_url = _validate_base_url(payload.base_url)
    model = payload.model.strip() if payload.model is not None else None
    vision_model = (
        payload.vision_model.strip() if payload.vision_model is not None else None
    )
    try:
        saved = settings.save(
            api_key,
            base_url=base_url,
            model=model or None,
            vision_model=vision_model or None,
        )
    except settings.SettingsSecretMissing as exc:
        raise ApiError(
            code="SETTINGS_SECRET_MISSING",
            message="服务端未配置 APP_SECRET，暂时无法保存密钥",
            detail={"env": "APP_SECRET"},
        ) from exc
    return _to_out(saved)


@settings_router.post(
    "/ai/test",
    response_model=AiSettingsTestResult,
    summary="测试模型连通性",
    description=(
        "用传入的密钥或当前生效的密钥发一次最小 /chat/completions 请求。"
        "请求失败只返回 ok=false 与错误信息，不抛 5xx。"
    ),
)
def test_ai_settings(payload: _TestRequest | None = None) -> AiSettingsTestResult:
    """测试模型服务是否可用。

    参数:
        payload.api_key: 可选，优先用这次传入的密钥；不传或为空时用已保存/环境变量里的密钥。

    返回:
        AiSettingsTestResult：ok 表示 HTTP 调用是否成功；
        latency_ms 是本次请求耗时（毫秒）；error 成功时为 null，失败时是可直接展示的原因。
    """
    current = settings.load()
    candidate = (payload.api_key or "").strip() if payload else ""
    api_key = candidate or current["key_plain"] or ""
    model = current["model"]
    started = time.perf_counter()

    if not api_key:
        return AiSettingsTestResult(
            ok=False,
            latency_ms=0,
            model=model,
            error="没有可用密钥：请先保存密钥，或在 .env 里配置 AI_API_KEY",
        )

    error: str | None = None
    try:
        client.post_json(
            f"{current['base_url']}/chat/completions",
            {
                "model": model,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 1,
            },
            {"Authorization": f"Bearer {api_key}"},
            timeout_s=min(client.timeout(), _TEST_TIMEOUT),
            retries_n=0,
        )
    except (client.AiUnavailable, client.BadRequest) as exc:
        error = str(exc)[:_ERROR_MAX_LEN]
    except Exception as exc:  # noqa: BLE001 连通性测试失败只回 ok=false，不把异常抛给前端
        error = f"请求失败：{exc}"[:_ERROR_MAX_LEN]

    # 网关返回的报错里理论上可能带上请求头里的密钥，回显前统一遮掉。
    if error and api_key in error:
        error = error.replace(api_key, settings.mask_key(api_key))

    latency_ms = int((time.perf_counter() - started) * 1000)
    return AiSettingsTestResult(
        ok=error is None,
        latency_ms=latency_ms,
        model=model,
        error=error,
    )


@settings_router.delete(
    "/ai",
    response_model=AiSettingsOut,
    status_code=status.HTTP_200_OK,
    summary="清空模型配置",
    description="删除数据库里保存的配置，密钥回落环境变量 AI_API_KEY；返回清空后的生效配置。",
)
def delete_ai_settings() -> AiSettingsOut:
    """删除数据库配置并返回回落后的生效配置。"""
    return _to_out(settings.clear())
