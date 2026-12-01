"""AI 模型配置的持久化与加密读取。

单用户全局配置，库里只有一行（id=1）：模型密钥用 APP_SECRET 派生的 Fernet 密钥加密后
落库，明文只在内存里出现，对外只给掩码。表结构由 schema_sqlite.sql 统一建，
本模块 import 时不连数据库；读取结果带 5 秒内存缓存，避免每次模型调用都查库。

依赖方向：本模块只依赖 core.database 与标准库，不 import app.ai.*，避免与 client 形成循环。
"""

import base64
import hashlib
import logging
import os
import threading
import time
from contextlib import closing
from datetime import UTC, datetime
from typing import TypedDict, cast

from cryptography.fernet import Fernet, InvalidToken

from app.core.database import create_conn

logger = logging.getLogger(__name__)

# 环境变量缺省值：与 client 的默认配置保持一致，来源为数据库或环境变量时都返回非空值。
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
# 视觉模型缺省值：小票识别使用，与文本模型互不影响；
# 换服务商时用设置页的「视觉模型」或 AI_VISION_MODEL 单独指定。
DEFAULT_VISION_MODEL = "deepseek-flash"

# 配置缓存的存活时间（秒）。设置页保存/删除后会立即刷新，这里的过期只影响外部直接改库。
CACHE_TTL = 5.0

# 单行表的读写语句：写入用 INSERT OR REPLACE 覆盖 id=1 这一行。
_SELECT_SQL = (
    "SELECT base_url, model, vision_model, key_ciphertext, key_masked, updated_at "
    "FROM ai_settings WHERE id = 1"
)
_REPLACE_SQL = (
    "INSERT OR REPLACE INTO ai_settings "
    "(id, base_url, model, vision_model, key_ciphertext, key_masked, updated_at) "
    "VALUES (1, ?, ?, ?, ?, ?, ?)"
)
_DELETE_SQL = "DELETE FROM ai_settings WHERE id = 1"


class AiSettings(TypedDict):
    """一次读取得到的生效配置。

    key_plain 是解密后的明文密钥，只允许在进程内存与出站请求头里出现，
    不写日志、不进接口响应；接口和日志一律使用 key_masked。
    source 取值：db=数据库里保存的配置，env=环境变量兜底，none=两处都没有。
    """

    base_url: str
    model: str
    vision_model: str
    key_plain: str | None
    key_masked: str | None
    updated_at: datetime | None
    source: str


class SettingsSecretMissing(ValueError):
    """APP_SECRET 未配置，无法派生加解密密钥。

    前端保存密钥时由路由转成 400 SETTINGS_SECRET_MISSING，提示部署方补环境变量。
    """


def mask_key(key: str) -> str:
    """把密钥转成可展示的掩码。

    长度 >= 8 时保留前 3 位与后 4 位（例如 sk-…4f2a），否则统一显示 ****，
    保证短密钥也不会被完整回显。
    """
    if len(key) >= 8:
        return f"{key[:3]}…{key[-4:]}"
    return "****"


def _fernet() -> Fernet:
    """用 APP_SECRET 派生 Fernet 密钥。

    每次调用时读环境变量，便于测试进程内设置；缺失时抛 SettingsSecretMissing，
    调用方据此区分「没配置加密密钥」与数据库异常。
    """
    secret = os.getenv("APP_SECRET", "").strip()
    if not secret:
        raise SettingsSecretMissing("APP_SECRET 未配置")
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _decrypt(ciphertext: str) -> str | None:
    """解密数据库里的密钥；APP_SECRET 缺失、密文损坏或换了密钥都返回 None。"""
    try:
        plain = _fernet().decrypt(ciphertext.encode("ascii"))
        return plain.decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError):
        return None


def _parse_updated_at(value: object) -> datetime | None:
    """把库里保存的 ISO 时间字符串还原成 UTC datetime；格式不认识时返回 None。"""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _env_config() -> tuple[str, str, str, str]:
    """读环境变量里的密钥、地址、文本模型与视觉模型，返回四元组。

    地址与两个模型名都有缺省值，因此返回的 base_url / model / vision_model 恒为非空串；
    key 没配置时为空串，由调用方决定 source 是 env 还是 none。
    """
    key = os.getenv("AI_API_KEY", "").strip()
    base_url = os.getenv("AI_BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/")
    model = os.getenv("AI_MODEL", DEFAULT_MODEL).strip()
    vision_model = os.getenv("AI_VISION_MODEL", "").strip() or DEFAULT_VISION_MODEL
    return key, base_url or DEFAULT_BASE_URL, model or DEFAULT_MODEL, vision_model


def _env_settings() -> AiSettings:
    """构造完全来自环境变量的生效配置。"""
    key, base_url, model, vision_model = _env_config()
    return AiSettings(
        base_url=base_url,
        model=model,
        vision_model=vision_model,
        key_plain=key or None,
        key_masked=mask_key(key) if key else None,
        updated_at=None,
        source="env" if key else "none",
    )


def _row_to_settings(row: dict) -> AiSettings:
    """把 ai_settings 的一行转成生效配置。

    密文解不开（APP_SECRET 缺失或与保存时不一致）时按环境变量兜底，
    避免把无法使用的密钥继续当成当前配置。
    """
    ciphertext = row.get("key_ciphertext")
    key_plain = _decrypt(ciphertext) if ciphertext else None
    if not key_plain:
        return _env_settings()
    base_url = str(row.get("base_url") or "").strip().rstrip("/") or DEFAULT_BASE_URL
    model = str(row.get("model") or "").strip() or DEFAULT_MODEL
    vision_model = str(row.get("vision_model") or "").strip() or DEFAULT_VISION_MODEL
    return AiSettings(
        base_url=base_url,
        model=model,
        vision_model=vision_model,
        key_plain=key_plain,
        key_masked=str(row.get("key_masked") or "") or mask_key(key_plain),
        updated_at=_parse_updated_at(row.get("updated_at")),
        source="db",
    )


def _load_from_db() -> AiSettings:
    """读数据库里的配置行；没有行时返回环境变量配置。"""
    conn = create_conn()
    try:
        with closing(conn.cursor()) as cur:
            cur.execute(_SELECT_SQL)
            row = cur.fetchone()
    finally:
        conn.close()
    return _row_to_settings(cast(dict, row)) if row else _env_settings()


# 读取缓存：客户端每次模型调用都会读配置，5 秒内直接复用，避免高频查库。
_cache: AiSettings | None = None
_cache_at = 0.0
_cache_lock = threading.Lock()


def _set_cache(value: AiSettings) -> None:
    """写入缓存并记录读取时间。"""
    global _cache, _cache_at
    with _cache_lock:
        _cache = value
        _cache_at = time.monotonic()


def clear_cache() -> None:
    """清空内存缓存，下一次读取重新查库；配置变更与测试时使用。"""
    global _cache, _cache_at
    with _cache_lock:
        _cache = None
        _cache_at = 0.0


def load() -> AiSettings:
    """读取当前生效的配置：数据库优先，环境变量兜底，并刷新缓存。

    数据库不可用（连不上、表建不出来、查询失败）时静默回落到环境变量，
    不向上抛异常，保证记账、查账等主流程不受设置表异常影响。

    返回:
        AiSettings：base_url / model 恒为非空串；key_plain 可能为 None（未配置密钥）。
    """
    try:
        result = _load_from_db()
    except Exception as exc:  # noqa: BLE001 设置表异常不允许影响主流程
        logger.warning("读取 AI 配置失败，改用环境变量：%s", exc)
        result = _env_settings()
    _set_cache(result)
    return result


def read_cached() -> AiSettings:
    """带 5 秒缓存的读取，供模型调用等高频路径使用。"""
    cached = _cache
    if cached is not None and time.monotonic() - _cache_at < CACHE_TTL:
        return cached
    return load()


def save(
    api_key: str,
    *,
    base_url: str | None = None,
    model: str | None = None,
    vision_model: str | None = None,
) -> AiSettings:
    """保存密钥与可选的地址、文本模型、视觉模型，覆盖 id=1 这一行。

    参数:
        api_key: 明文密钥；空串或 None 视为非法，不做加密入库。
        base_url / model / vision_model: 为空时沿用当前生效值（已有数据库配置或环境变量默认值）。

    异常:
        SettingsSecretMissing：APP_SECRET 未配置，无法加密；不产生半截写入。
    """
    key = (api_key or "").strip()
    if not key:
        raise ValueError("密钥不能为空")
    fernet = _fernet()

    current = load()
    stored_base_url = (base_url or "").strip().rstrip("/") or current["base_url"]
    stored_model = (model or "").strip() or current["model"]
    stored_vision_model = (vision_model or "").strip() or current["vision_model"]
    ciphertext = fernet.encrypt(key.encode("utf-8")).decode("ascii")
    masked = mask_key(key)
    # 入库精度到秒，返回内存值时也截到秒，保证 PUT 与随后 GET 的 updated_at 一致。
    updated_at = datetime.now(UTC).replace(microsecond=0)

    conn = create_conn()
    try:
        with closing(conn.cursor()) as cur:
            cur.execute(
                _REPLACE_SQL,
                (
                    stored_base_url,
                    stored_model,
                    stored_vision_model,
                    ciphertext,
                    masked,
                    updated_at.isoformat(timespec="seconds"),
                ),
            )
        conn.commit()
    finally:
        conn.close()

    result = AiSettings(
        base_url=stored_base_url,
        model=stored_model,
        vision_model=stored_vision_model,
        key_plain=key,
        key_masked=masked,
        updated_at=updated_at,
        source="db",
    )
    _set_cache(result)
    return result


def clear() -> AiSettings:
    """删除数据库里的配置行，之后回落环境变量，返回回落后的生效配置。"""
    conn = create_conn()
    try:
        with closing(conn.cursor()) as cur:
            cur.execute(_DELETE_SQL)
        conn.commit()
    finally:
        conn.close()

    result = _env_settings()
    _set_cache(result)
    return result
