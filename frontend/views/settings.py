"""页面：设置（模型密钥配置与示例数据导入）。

密钥通过 /settings/ai 加密保存在后端数据库，页面只显示掩码；
示例数据导入调用 /analytics/import，直接把 CSV 写进账目表。
"""

from __future__ import annotations

import streamlit as st

from api_client import ApiError, api_delete, api_get, api_post, api_put
from components import flash


def _show_current(current: dict) -> None:
    """展示当前生效的模型配置。"""
    configured = current.get("configured")
    source = {"db": "页面保存", "env": "backend/.env", "none": "未配置"}.get(
        current.get("source"), current.get("source")
    )
    with st.container(border=True):
        col_1, col_2, col_3 = st.columns(3)
        col_1.metric("模型状态", "已配置" if configured else "未配置")
        col_2.metric("模型", current.get("model") or "-")
        col_3.metric("来源", source)
        st.caption(
            f"地址：{current.get('base_url') or '-'}　·　"
            f"密钥：{current.get('key_masked') or '未保存'}　·　"
            f"更新时间：{current.get('updated_at') or '-'}"
        )
        if not configured:
            st.info("未配置密钥时，解析、查账、小票识别与助手接口会直接报错并提示去配置。")


def _save_key(api_key: str, base_url: str, model: str) -> None:
    payload: dict = {"api_key": api_key.strip()}
    if base_url.strip():
        payload["base_url"] = base_url.strip()
    if model.strip():
        payload["model"] = model.strip()
    try:
        api_put("/settings/ai", json=payload)
    except ApiError as exc:
        st.error(f"保存失败：{exc.message}")
        return
    st.cache_data.clear()
    flash("密钥已保存，后续模型调用立即生效。")
    st.rerun()


def _test_key(api_key: str) -> None:
    payload = {"api_key": api_key.strip()} if api_key.strip() else {}
    with st.spinner("正在测试模型连通性…"):
        try:
            result = api_post("/settings/ai/test", json=payload)
        except ApiError as exc:
            st.error(f"测试失败：{exc.message}")
            return
    if result.get("ok"):
        st.success(f"连通正常，耗时 {result.get('latency_ms')} ms，模型 {result.get('model')}")
    else:
        st.error(f"连通失败：{result.get('error') or '未知原因'}")


def _clear_key() -> None:
    try:
        api_delete("/settings/ai")
    except ApiError as exc:
        st.error(f"清除失败：{exc.message}")
        return
    st.cache_data.clear()
    flash("已清除页面保存的密钥，将回退到 backend/.env 配置。")
    st.rerun()


def _import_csv(upload) -> None:
    files = {"file": (upload.name, upload.getvalue(), upload.type or "text/csv")}
    try:
        result = api_post("/analytics/import", files=files)
    except ApiError as exc:
        st.error(f"导入失败：{exc.message}")
        return
    st.cache_data.clear()
    st.success(
        f"导入完成：成功 {result.get('imported', 0)} 条，"
        f"失败 {result.get('failed', 0)} 条，共 {result.get('total', 0)} 条。"
    )
    errors = result.get("errors") or []
    if errors:
        with st.expander(f"失败明细（前 {len(errors)} 条）"):
            for item in errors:
                # 后端返回 [{row, reason}]；兼容只有字符串的情况。
                if isinstance(item, dict):
                    st.text(f"第 {item.get('row', '?')} 行：{item.get('reason', '')}")
                else:
                    st.text(str(item))


def render_settings_page() -> None:
    """页面 6：模型密钥与示例数据导入。"""
    st.header("⚙️ 设置")
    st.caption("配置模型密钥、导入示例数据；密钥加密保存在后端数据库，页面只显示掩码。")

    try:
        current = api_get("/settings/ai")
    except ApiError as exc:
        st.error(f"读取配置失败：{exc.message}")
        return
    _show_current(current)

    st.divider()
    st.subheader("配置 API Key")
    st.caption(
        "保存后立即生效，不需要重启后端。密钥需要后端 .env 里配置 APP_SECRET 才能加密保存。"
    )
    with st.form("ai_settings_form"):
        api_key = st.text_input(
            "API Key",
            type="password",
            placeholder="sk-…（留空则只测试当前已保存的密钥）",
            help="DeepSeek 或其他 OpenAI 兼容服务的密钥",
        )
        base_url = st.text_input(
            "Base URL（可选）", value=current.get("base_url") or ""
        )
        model = st.text_input("模型名（可选）", value=current.get("model") or "")
        saved = st.form_submit_button("保存密钥", type="primary")

    if saved:
        if not api_key.strip():
            st.warning("请填写 API Key 后再保存。")
        else:
            _save_key(api_key, base_url, model)

    col_test, col_clear = st.columns(2)
    with col_test:
        if st.button("测试连通性", width="stretch"):
            _test_key(api_key)
    with col_clear:
        if st.button(
            "清除已保存密钥", width="stretch", disabled=current.get("source") != "db"
        ):
            _clear_key()

    st.divider()
    st.subheader("导入示例数据")
    st.caption(
        "CSV 表头：amount, merchant, category, occurred_at（时间带时区）。"
        "可直接用仓库里的 backend/sample.csv。"
    )
    upload = st.file_uploader("选择 CSV 文件", type=["csv"], key="settings_csv")
    if st.button("开始导入", type="primary", disabled=upload is None):
        if upload is not None:
            _import_csv(upload)
