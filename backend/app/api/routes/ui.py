"""模型配置页：后端自带的最小填写入口。

给部署与演示用：打开 /settings 就能填 API Key、模型和地址，不用等前端设置页。
页面只调用 /settings/ai 那组 JSON 接口，不带任何鉴权——和接口本身一样，
仅适合本机或内网单用户部署；对外暴露时要在网关层加访问控制。
"""

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

ui_router = APIRouter(tags=["运维"])

# 单页 HTML，不引外部资源：离线也能用，颜色与前端主题保持一致。
_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>模型配置 · AI 记账助手</title>
<style>
  :root { --brand: #4F46E5; --bg: #F7F8FC; --line: #E6E8F0; --text: #1F2430; --muted: #7A8299; }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font: 14px/1.6 -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif; }
  main { max-width: 720px; margin: 40px auto 64px; padding: 0 20px; }
  h1 { font-size: 20px; margin: 0 0 4px; }
  .sub { color: var(--muted); margin-bottom: 24px; }
  .card { background: #fff; border: 1px solid var(--line); border-radius: 14px;
          padding: 20px 22px; margin-bottom: 18px; }
  .card h2 { font-size: 14px; margin: 0 0 14px; color: var(--muted); font-weight: 600; }
  .row { display: flex; justify-content: space-between; padding: 7px 0;
         border-bottom: 1px dashed var(--line); }
  .row:last-child { border-bottom: 0; }
  .k { color: var(--muted); }
  .v { font-family: Consolas, monospace; }
  label { display: block; margin: 12px 0 6px; font-weight: 600; }
  input { width: 100%; padding: 9px 12px; border: 1px solid var(--line);
          border-radius: 10px; font: inherit; }
  .hint { color: var(--muted); font-size: 12px; margin-top: 6px; }
  .actions { display: flex; gap: 10px; margin-top: 18px; flex-wrap: wrap; }
  button { padding: 9px 16px; border-radius: 10px; border: 1px solid var(--line);
           background: #fff; font: inherit; cursor: pointer; }
  button.primary { background: var(--brand); border-color: var(--brand); color: #fff; }
  button.danger { color: #B91C1C; border-color: #F3C6C6; }
  #output { white-space: pre-wrap; font-family: Consolas, monospace; font-size: 13px; }
  .ok { color: #047857; } .err { color: #B91C1C; }
</style>
</head>
<body>
<main>
  <h1>模型配置</h1>
  <div class="sub">保存后立即生效，不需要重启服务。接口文档见 <a href="/docs">/docs</a>。</div>

  <section class="card">
    <h2>当前生效配置</h2>
    <div id="current"><div class="row"><span class="k">加载中…</span></div></div>
  </section>

  <section class="card">
    <h2>填写新的 API Key</h2>
    <label for="api_key">API Key</label>
    <input id="api_key" type="password" autocomplete="off" placeholder="sk-...">
    <div class="hint">后端只保存加密后的密文，页面和接口都只回显掩码。</div>

    <label for="base_url">Base URL（可选，留空沿用当前值）</label>
    <input id="base_url" type="text" placeholder="https://api.deepseek.com/v1">

    <label for="model">模型名（可选，留空沿用当前值）</label>
    <input id="model" type="text" placeholder="deepseek-flash">

    <label for="vision_model">视觉模型（可选，留空沿用当前值）</label>
    <input id="vision_model" type="text" placeholder="deepseek-flash">
    <div class="hint">小票识别使用，需要该模型支持图片输入；留空则用当前生效的视觉模型。</div>

    <div class="actions">
      <button class="primary" id="save">保存</button>
      <button id="test">测试连通性</button>
      <button class="danger" id="clear">清空数据库配置</button>
    </div>
    <div class="hint" id="output"></div>
  </section>
</main>
<script>
const $ = (id) => document.getElementById(id);
const out = (text, kind) => { $("output").textContent = text; $("output").className = kind || ""; };

async function request(method, path, body) {
  const options = { method, headers: {} };
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const text = await response.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch (e) { data = null; }
  if (!response.ok) {
    const message = (data && data.message) || text || ("HTTP " + response.status);
    throw new Error(message);
  }
  return data;
}

function render(config) {
  const rows = [
    ["是否可用", config.configured ? "是" : "否"],
    ["配置来源", { db: "数据库（页面保存）", env: "环境变量 (.env)", none: "未配置" }[config.source] || config.source],
    ["文本模型", config.model],
    ["视觉模型", config.vision_model],
    ["Base URL", config.base_url],
    ["密钥掩码", config.key_masked || "—"],
  ];
  $("current").innerHTML = rows.map(([k, v]) =>
    '<div class="row"><span class="k">' + k + '</span><span class="v">' + v + '</span></div>'
  ).join("");
}

async function load() {
  try {
    const config = await request("GET", "/settings/ai");
    render(config);
  } catch (error) {
    out("读取配置失败：" + error.message, "err");
  }
}

$("save").onclick = async () => {
  const apiKey = $("api_key").value.trim();
  if (apiKey.length < 8) { out("API Key 至少 8 位", "err"); return; }
  const payload = { api_key: apiKey };
  if ($("base_url").value.trim()) payload.base_url = $("base_url").value.trim();
  if ($("model").value.trim()) payload.model = $("model").value.trim();
  if ($("vision_model").value.trim()) payload.vision_model = $("vision_model").value.trim();
  try {
    await request("PUT", "/settings/ai", payload);
    $("api_key").value = "";
    out("已保存，配置立即生效。", "ok");
    load();
  } catch (error) {
    out("保存失败：" + error.message, "err");
  }
};

$("test").onclick = async () => {
  const apiKey = $("api_key").value.trim();
  out("测试中…");
  try {
    const result = await request("POST", "/settings/ai/test", apiKey ? { api_key: apiKey } : {});
    out(result.ok
      ? "连通正常，" + result.model + "，耗时 " + result.latency_ms + " ms"
      : "连通失败：" + (result.error || "未知原因"), result.ok ? "ok" : "err");
  } catch (error) {
    out("测试失败：" + error.message, "err");
  }
};

$("clear").onclick = async () => {
  if (!confirm("确认删除数据库里保存的配置？删除后会回落到 .env 的 AI_API_KEY。")) return;
  try {
    await request("DELETE", "/settings/ai");
    out("已清空数据库配置。", "ok");
    load();
  } catch (error) {
    out("清空失败：" + error.message, "err");
  }
};

load();
</script>
</body>
</html>
"""


@ui_router.get(
    "/settings",
    response_class=HTMLResponse,
    summary="模型配置页",
    description="后端自带的最小填写入口：填写 API Key、模型与地址，保存后立即生效。",
    include_in_schema=False,
)
def settings_page() -> HTMLResponse:
    """返回模型配置页。

    页面通过 /settings/ai 与 /settings/ai/test 读写配置，不带鉴权，
    仅用于本机或内网部署；对外提供服务时需要在外层加访问控制。
    """
    return HTMLResponse(_PAGE)
