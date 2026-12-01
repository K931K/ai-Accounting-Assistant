"""模型传输与协议：OpenAI 兼容接口的连接池、超时、重试、错误归类与响应解析。

- 传输层统一超时、重试与错误归类，调用方只需要捕获 AiUnavailable；
- 文本抽取、多轮对话与图片识别都走 /chat/completions；
- extract_json() 是抽取任务的统一入口：拼提示、调模型、把正文解析成 JSON 对象。

只支持 OpenAI 兼容接口，DeepSeek 官方地址与任意兼容网关都能直接换。
配置优先取设置接口保存到数据库的值，缺失时回落 backend/.env 的环境变量；
数据库读取失败静默回落环境变量。

没有本地兜底：未配置密钥时 require_chat()/require_vision() 抛 AiNotConfigured，
由路由转成 400 并提示去配置；调用失败抛 AiUnavailable，由路由转成 503。
"""

import base64
import json
import logging
import os
import re
import time

import httpx

from app.core import config as _config  # noqa: F401  触发 backend/.env 加载
from app.core import settings as _settings

logger = logging.getLogger(__name__)

# 重试退避基数（秒），第 n 次重试等待 RETRY_BACKOFF * n。
RETRY_BACKOFF = 0.8

# 进程级连接池：每次请求重建 TLS 连接既慢，也容易被网关中途断开（SSL EOF / RST）。
# httpx.Client 线程安全，FastAPI 的同步路由共用这一个即可；超时按请求传入，
# 因此 AI_TIMEOUT 改了也不用重建。
_client = httpx.Client(
    limits=httpx.Limits(max_connections=8, max_keepalive_connections=4),
)


class AiUnavailable(Exception):
    """模型服务不可用：超时、HTTP 错误或返回无法解析。

    没有本地兜底，调用方把异常交给路由，由路由转成 503 告知用户。
    """


class AiNotConfigured(AiUnavailable):
    """没有接入大模型：缺密钥或没有可用的配置。

    由 require_chat()/require_vision() 在调用模型之前抛出，
    路由据此返回 400 并提示用户去设置页或 .env 配置，而不是静默降级。
    """


class BadRequest(Exception):
    """服务端返回 400：通常是请求体里有它不认识的字段。

    由调用方判断能否降级（例如去掉 response_format）后再重试。
    """

    def __init__(self, body: str) -> None:
        super().__init__(body)
        self.body = body


def timeout() -> float:
    """单次请求超时（秒），每次调用时读环境变量，便于测试和热改。

    默认 15 秒：文本抽取通常 1 秒内返回，留出余量即可；配上默认 1 次重试，
    最坏 30.8 秒，仍在前端 40 秒超时之内。
    """
    return float(os.getenv("AI_TIMEOUT", "15"))


def retries() -> int:
    """额外重试次数，每次调用时读环境变量。"""
    return int(os.getenv("AI_RETRIES", "1"))


def _post(
    url: str,
    *,
    headers: dict[str, str],
    json_body: dict,
    timeout_s: float | None = None,
    retries_n: int | None = None,
) -> httpx.Response:
    """发送 POST 并按状态码决定重试、降级还是判不可用。

    参数:
        timeout_s / retries_n: 单次调用覆盖默认超时与重试次数；
            对话工具循环用更短的预算，避免一次回答把前端 40 秒占满。
    """
    call_timeout = timeout() if timeout_s is None else timeout_s
    attempts = retries() if retries_n is None else retries_n
    last_error = ""
    for attempt in range(attempts + 1):
        try:
            resp = _client.post(url, headers=headers, json=json_body, timeout=call_timeout)
        except httpx.TimeoutException:
            last_error = f"请求超时（{call_timeout:g}s）"
        except httpx.HTTPError as exc:
            last_error = f"网络错误：{exc}"
        else:
            if resp.status_code == 400:
                raise BadRequest(resp.text[:500])
            if resp.status_code in (429, 500, 502, 503, 504):
                last_error = f"HTTP {resp.status_code}：{resp.text[:200]}"
            elif resp.is_success:
                return resp
            else:
                raise AiUnavailable(
                    f"模型服务返回 HTTP {resp.status_code}：{resp.text[:200]}"
                )

        if attempt < attempts:
            delay = RETRY_BACKOFF * (attempt + 1)
            logger.warning(
                "模型请求失败，%.1fs 后重试（第 %s 次）：%s",
                delay,
                attempt + 1,
                last_error,
            )
            time.sleep(delay)

    raise AiUnavailable(f"模型请求失败：{last_error}")


def post_json(
    url: str,
    payload: dict,
    headers: dict[str, str],
    *,
    timeout_s: float | None = None,
    retries_n: int | None = None,
) -> httpx.Response:
    """发送 JSON 请求，返回 2xx 响应。"""
    return _post(
        url,
        headers=headers,
        json_body=payload,
        timeout_s=timeout_s,
        retries_n=retries_n,
    )


# 三种任务的日志标签，只用于区分调用来源。
TASK_TEXT = "text_extract"
TASK_RECEIPT = "receipt_ocr"
TASK_QUERY = "query_parse"


# 单次请求的输出上限。思考型模型先消耗思考 token 再输出正文，
# 800 这种小上限容易被思考占满、正文为空，这里留够余量。
MAX_TOKENS = 2000

# OpenAI 兼容服务未必都认这些可选字段：遇到 400 时按顺序逐个去掉重试。
_OPTIONAL_FIELDS = ("response_format", "thinking")


def _thinking_disabled() -> bool:
    """是否让模型跳过思考，默认跳过。

    字段抽取和意图解析都是短任务，思考过程只会多花 token 与等待时间；
    需要更强推理时设 AI_THINKING=on。发的是 DeepSeek 系接口的 thinking 字段，
    服务端不认这个字段返回 400 时，_post_chat() 会去掉它重试。
    """
    return os.getenv("AI_THINKING", "").strip().lower() not in {"on", "true", "1", "enabled"}


def _settings_value(name: str) -> str:
    """从数据库配置里读一个字符串字段，读不到返回空串。

    设置表异常（未建表、数据库连不上）时静默返回空串，调用方继续用环境变量，
    保证记账、查账等主流程不受设置表影响。
    """
    try:
        return str(_settings.read_cached().get(name) or "")
    except Exception:  # noqa: BLE001 配置读取失败按未配置处理
        return ""


def _api_key() -> str:
    """OpenAI 兼容接口的文本模型密钥：数据库配置优先，环境变量兜底。"""
    return _settings_value("key_plain") or os.getenv("AI_API_KEY", "").strip()


def configured() -> bool:
    """是否配置了可用的模型服务：有密钥即视为已配置。"""
    return bool(_api_key())


def missing_config() -> list[str]:
    """当前缺哪些配置项，用于排障时指名道姓。

    返回:
        缺失的配置项列表；空列表表示配置齐全，AI 链路会真的走模型而不是规则。
        只判断「有没有填」，不校验值是否有效，密钥写错由调用失败时的日志暴露。
    """
    return [] if _api_key() else ["AI_API_KEY"]


def vision_configured() -> bool:
    """图片识别是否可用：视觉模型名恒有默认值，有可用密钥即可用。"""
    return bool(_vision_api_key())


def chat_configured() -> bool:
    """多轮对话是否可用：与抽取任务同一套配置。"""
    return bool(_api_key())


def require_chat(action: str = "使用 AI 功能") -> None:
    """确认已接入文本大模型；没配置就抛 AiNotConfigured，由路由转成 400。

    参数:
        action: 拼进错误提示的动作名，例如「解析这句话」。
    """
    if not chat_configured():
        raise AiNotConfigured(
            f"未接入大模型，无法{action}：请先在设置页或 backend/.env 配置 AI_API_KEY"
        )


def require_vision() -> None:
    """确认已接入视觉模型；没配置就抛 AiNotConfigured，由路由转成 400。"""
    if not vision_configured():
        raise AiNotConfigured(
            "未接入视觉模型，无法识别小票：请先在设置页或 backend/.env 配置 AI_API_KEY"
        )


def model_name() -> str:
    """当前文本模型名：数据库配置优先，环境变量兜底，用于 /ai/status 展示与请求体。"""
    return _settings_value("model") or os.getenv("AI_MODEL", "deepseek-flash")


# ---- OCR / 视觉模型配置 ----
# 视觉模型与文本模型相互独立：默认用 core.settings.DEFAULT_VISION_MODEL，
# 可以由设置页保存的值或 AI_VISION_MODEL 覆盖，不跟随 AI_MODEL 变化。
# 地址与密钥可以单独指定，没单独配置时与服务共用同一套：
#   AI_VISION_MODEL     视觉模型名，例如 qwen-vl-max、gpt-4o
#   AI_VISION_BASE_URL  视觉模型的 OpenAI 兼容地址
#   AI_VISION_API_KEY   视觉模型的密钥
def _vision_model_name() -> str:
    """视觉模型名：AI_VISION_MODEL 优先，其次设置页保存的值，最后用默认视觉模型。"""
    return (
        os.getenv("AI_VISION_MODEL", "").strip()
        or _settings_value("vision_model")
        or _settings.DEFAULT_VISION_MODEL
    )


def _vision_base_url() -> str:
    """视觉模型的根地址：AI_VISION_BASE_URL 优先，否则与服务共用同一地址。"""
    return (os.getenv("AI_VISION_BASE_URL", "").strip() or _base_url()).rstrip("/")


def _vision_api_key() -> str:
    """视觉模型的密钥：AI_VISION_API_KEY 优先，否则与服务共用同一个密钥。"""
    return os.getenv("AI_VISION_API_KEY", "").strip() or _api_key()


def vision_model_name() -> str:
    """图片识别用的模型名，/ai/status 与请求体共用。"""
    return _vision_model_name()


def _base_url() -> str:
    """OpenAI 兼容服务的根地址：数据库配置优先，环境变量兜底，去掉结尾斜杠。"""
    base_url = _settings_value("base_url") or os.getenv(
        "AI_BASE_URL", "https://api.deepseek.com/v1"
    )
    return base_url.rstrip("/")


def _strip_code_fence(text: str) -> str:
    """去掉模型偶尔包在外面的 ```json 代码块标记。"""
    match = re.search(r"\{.*\}", text, re.S)
    return match.group(0) if match else text


def _parse_json(text: str) -> dict:
    """把模型返回的文本解析成 dict；解析失败视为模型不可用。"""
    try:
        data = json.loads(_strip_code_fence(text))
    except json.JSONDecodeError as exc:
        raise AiUnavailable(f"模型返回不是合法 JSON：{text[:120]}") from exc
    if not isinstance(data, dict):
        raise AiUnavailable("模型返回不是 JSON 对象")
    return data


def _to_data_url(image: bytes, mime: str) -> str:
    """图片转成 data URL，供视觉模型的 image_url 字段使用。"""
    encoded = base64.b64encode(image).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _post_chat(
    url: str,
    payload: dict,
    headers: dict[str, str],
    *,
    timeout_s: float | None = None,
    retries_n: int | None = None,
) -> httpx.Response:
    """发送 /chat/completions 请求，400 时按可选字段逐个去掉后重试。

    不同兼容服务对 response_format、thinking 这类可选字段的接受程度不一样，
    400 基本就是「不认识这个字段」；去掉再试一次，比直接判模型不可用划算。
    timeout_s / retries_n 透传给传输层，供工具循环收紧预算。
    """
    while True:
        try:
            return post_json(
                url,
                payload,
                headers,
                timeout_s=timeout_s,
                retries_n=retries_n,
            )
        except BadRequest as exc:
            dropped = next(
                (name for name in _OPTIONAL_FIELDS if name in payload and name in exc.body),
                None,
            )
            if dropped is None:
                raise AiUnavailable(f"模型服务拒绝请求：{exc.body[:200]}") from exc
            logger.warning("服务端不支持 %s，去掉后重试：%s", dropped, exc.body[:120])
            payload.pop(dropped, None)


def _response_text(resp: httpx.Response) -> str:
    """取 /chat/completions 响应里的正文，空正文视为模型不可用。

    思考型模型先输出 reasoning_content 再给 content，输出上限被思考占满时
    content 是空串；这种时候不能把思考过程当结果用，只能判定本次调用失败。
    """
    try:
        choice = resp.json()["choices"][0]
        content = (choice.get("message") or {}).get("content")
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise AiUnavailable("模型响应缺少 choices 内容") from exc
    if not isinstance(content, str) or not content.strip():
        raise AiUnavailable(
            "模型没有返回正文（finish_reason="
            f"{choice.get('finish_reason')}），可调大 max_tokens 或设置 AI_THINKING=off"
        )
    return content


def _call_openai(system: str, user: str, model: str, image: bytes, mime: str) -> str:
    """调用 OpenAI 兼容的 /chat/completions，返回模型输出的文本。

    image 非空时把图片作为 image_url 一起发送，用于小票识别；
    视觉链路使用视觉模型自己的模型名、地址与密钥，三者都能单独覆盖。
    """
    if image:
        content: object = [
            {"type": "text", "text": user},
            {"type": "image_url", "image_url": {"url": _to_data_url(image, mime)}},
        ]
    else:
        content = user

    payload: dict = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ],
        "temperature": 0.2,
        "max_tokens": MAX_TOKENS,
        # 兼容服务大多支持 JSON 模式；个别服务不认这个字段，_post_chat 会降级重试。
        "response_format": {"type": "json_object"},
    }
    if _thinking_disabled():
        payload["thinking"] = {"type": "disabled"}

    # 带图片时走视觉模型自己的地址与密钥；没单独配置时与服务共用。
    if image:
        api_key, base_url = _vision_api_key(), _vision_base_url()
    else:
        api_key, base_url = _api_key(), _base_url()
    headers = {"Authorization": f"Bearer {api_key}"}
    resp = _post_chat(f"{base_url}/chat/completions", payload, headers)
    return _response_text(resp)


def _normalize_tool_calls(message: dict) -> list[dict]:
    """把 OpenAI 的 tool_calls 收敛成 {id, name, arguments}。

    arguments 统一保留为模型给出的原始 JSON 字符串；个别兼容网关会直接回对象，
    这里转回字符串，交给调用方解析与二次校验。
    """
    raw_calls = message.get("tool_calls")
    if not isinstance(raw_calls, list):
        return []
    calls: list[dict] = []
    for index, raw in enumerate(raw_calls):
        if not isinstance(raw, dict):
            continue
        function = raw.get("function")
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        if not isinstance(name, str) or not name:
            continue
        arguments = function.get("arguments")
        if isinstance(arguments, dict):
            arguments = json.dumps(arguments, ensure_ascii=False)
        elif not isinstance(arguments, str):
            arguments = "{}"
        calls.append(
            {
                # 部分网关不回 id，这里补一个稳定的占位，保证 tool 消息能对上。
                "id": raw.get("id") or f"call_{index}",
                "name": name,
                "arguments": arguments,
            }
        )
    return calls


def chat_with_tools(
    system: str,
    messages: list[dict],
    tools: list[dict],
    *,
    timeout_s: float | None = None,
    retries_n: int | None = None,
) -> dict:
    """带工具调用的一轮对话：返回助手正文或它请求调用的工具。

    参数:
        system: 系统提示。
        messages: 历史与本次输入，OpenAI 消息格式按时间正序；最后一条是 role=user。
        tools: OpenAI function schema 列表。
        timeout_s / retries_n: 单轮超时与重试覆盖；工具循环按轮数叠加，
            调用方要用更短的预算，避免整轮回答超出前端超时。

    返回:
        {"content": str | None, "tool_calls": [{"id", "name", "arguments"}]}。
        content 为 None 表示本轮只请求了工具；arguments 是未解析的原始 JSON 字符串；
        正文与工具调用至少有一个非空。

    异常:
        AiUnavailable：未配置、请求失败，或模型既没给正文也没请求工具。
    """
    if not configured():
        raise AiUnavailable("未配置模型服务")

    payload: dict = {
        "model": model_name(),
        "messages": [{"role": "system", "content": system}, *messages],
        "tools": tools,
        "tool_choice": "auto",
        "temperature": 0.2,
        "max_tokens": MAX_TOKENS,
    }
    if _thinking_disabled():
        payload["thinking"] = {"type": "disabled"}

    started = time.perf_counter()
    resp = _post_chat(
        f"{_base_url()}/chat/completions",
        payload,
        {"Authorization": f"Bearer {_api_key()}"},
        timeout_s=timeout_s,
        retries_n=retries_n,
    )
    try:
        choice = resp.json()["choices"][0]
        message = choice["message"]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise AiUnavailable("模型响应缺少 choices 内容") from exc

    content = message.get("content")
    text = content.strip() if isinstance(content, str) else ""
    calls = _normalize_tool_calls(message)
    if not calls and not text:
        raise AiUnavailable(
            "模型既没有返回正文也没有工具调用（finish_reason="
            f"{choice.get('finish_reason')}），可调大 max_tokens 或设置 AI_THINKING=off"
        )

    logger.info(
        "工具调用对话完成 provider=openai model=%s 请求工具数=%s 耗时=%.2fs",
        payload["model"],
        len(calls),
        time.perf_counter() - started,
    )
    return {"content": text or None, "tool_calls": calls}


def extract_json(
    task: str,
    system: str,
    user: str,
    *,
    image: bytes = b"",
    mime: str = "image/png",
    hint: str = "",
) -> dict:
    """调用模型并返回解析后的 JSON 对象。

    参数:
        task: TASK_TEXT / TASK_RECEIPT / TASK_QUERY，仅用于日志区分调用来源。
        system: 系统提示，约束模型输出字段与取值。
        user: 用户输入文本；图片识别时作为附带的文字说明。
        image / mime: 非空时按视觉方式处理。
        hint: 上次输出的问题摘要。非空时追加到用户消息末尾，让模型修正后重答。

    返回:
        dict：模型输出的 JSON 对象，字段由调用方校验。

    异常:
        AiUnavailable：请求失败或返回无法解析，由路由转成 503。
        AiNotConfigured：没有可用密钥，由路由转成 400 提示配置。
    """
    if image:
        # 视觉链路单独判断：只要视觉那一套有密钥就可以识别。
        if not vision_configured():
            raise AiNotConfigured("未接入视觉模型，无法识别小票")
        model = vision_model_name()
    else:
        if not configured():
            raise AiNotConfigured("未接入大模型，无法解析文本")
        model = model_name()

    started = time.perf_counter()
    prompt = f"{user}\n\n上次输出有这些问题：{hint}\n只返回修正后的 JSON。" if hint else user
    raw = _call_openai(system, prompt, model, image, mime)

    result = _parse_json(raw)
    logger.info(
        "模型调用完成 task=%s model=%s 修复=%s 耗时=%.2fs",
        task,
        model,
        bool(hint),
        time.perf_counter() - started,
    )
    return result
