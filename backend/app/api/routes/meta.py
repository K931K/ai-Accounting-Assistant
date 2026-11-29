"""元数据与运维接口：类别下拉、健康检查、模型接入状态。"""

from typing import Annotated

from fastapi import APIRouter, Query

from app.ai import client
from app.core.config import API_VERSION
from app.models import Category, Direction, IncomeCategory
from app.schemas import AiStatusResponse, CategoryOption, HealthResponse

router = APIRouter()


@router.get("/health", tags=["运维"], summary="健康检查", response_model=HealthResponse)
def health() -> HealthResponse:
    """返回服务状态与版本号，用于部署探活。"""
    return HealthResponse(status="ok", version=API_VERSION)


@router.get(
    "/ai/status",
    tags=["运维"],
    summary="大模型接入状态",
    response_model=AiStatusResponse,
)
def ai_status() -> AiStatusResponse:
    """返回当前模型配置，供前端显示「AI 已接入 / 未接入」。"""
    return AiStatusResponse(
        configured=client.configured(),
        provider="openai",
        model=client.model_name(),
        vision_model=client.vision_model_name(),
        vision_configured=client.vision_configured(),
        missing_config=client.missing_config(),
        fallback="不兜底：未接入模型时接口直接返回错误并提示配置",
    )


@router.get(
    "/categories",
    tags=["元数据"],
    summary="列出类别（支出或收入）",
    response_model=list[CategoryOption],
)
def list_categories(
    direction: Annotated[
        Direction, Query(description="expense=消费类别（默认），income=收入类别")
    ] = Direction.EXPENSE,
) -> list[CategoryOption]:
    """返回指定方向的类别枚举，供前端下拉框使用。

    direction 默认 expense，保持旧前端不传参时的行为不变。
    """
    source = IncomeCategory if direction is Direction.INCOME else Category
    return [CategoryOption(value=item.value, label=item.value) for item in source]
