"""后端端到端自检：一条命令验证主链路是否可用。

不依赖 pytest，只用标准库；适合答辩前在评审环境快速确认服务是否正常。

用法：
    python backend/selfcheck.py
    python backend/selfcheck.py --base-url http://127.0.0.1:8011

检查内容：
1. GET /health 返回 ok
2. GET /categories 支出/收入类别都能读
3. GET /transactions 列表可读
4. 写入一笔「自检」账目 → 统计里能看到 → 删除（不污染账本）
5. GET /budgets 可读
6. 已配置模型时，GET /ai/status → POST /transactions/parse 能解析一句话

退出码：0 全部通过；1 有失败项。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))


def call(base: str, method: str, path: str, payload: dict | None = None):
    """发一次 JSON 请求，返回 (status, body)；body 解析失败时返回原文。"""
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        status = exc.code
    try:
        return status, json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return status, raw


def main() -> int:
    parser = argparse.ArgumentParser(description="后端主链路自检")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    passed = 0
    failed = 0
    created_id = None

    def check(name: str, ok: bool, detail: str = "") -> None:
        nonlocal passed, failed
        if ok:
            passed += 1
            print(f"[PASS] {name}")
        else:
            failed += 1
            print(f"[FAIL] {name} {detail}".rstrip())

    try:
        status, body = call(base, "GET", "/health")
        check("/health 返回 ok", status == 200 and body.get("status") == "ok", f"status={status}")

        for direction in ("expense", "income"):
            status, body = call(base, "GET", f"/categories?direction={direction}")
            check(
                f"/categories?direction={direction} 可用",
                status == 200 and isinstance(body, list) and len(body) > 0,
                f"status={status}",
            )

        status, body = call(base, "GET", "/transactions?limit=1")
        check("/transactions 列表可读", status == 200 and "items" in body, f"status={status}")

        # 写入一笔 1.23 元的自检账目，确认统计包含它后再删除
        now = datetime.now(TZ).replace(microsecond=0)
        payload = {
            "amount_cents": 123,
            "merchant": "自检",
            "category": "其他",
            "direction": "expense",
            "occurred_at": now.isoformat(),
            "note": "selfcheck",
        }
        status, body = call(base, "POST", "/transactions", payload)
        created_id = body.get("id") if isinstance(body, dict) else None
        check("POST /transactions 写入成功", status == 201 and created_id, f"status={status}")

        month_start = now.replace(day=1, hour=0, minute=0, second=0)
        query = urllib.parse.urlencode(
            {
                "from": month_start.isoformat(),
                "to": (now + timedelta(seconds=1)).isoformat(),
                "direction": "expense",
            }
        )
        status, body = call(base, "GET", f"/stats/category?{query}")
        items = body.get("items", []) if isinstance(body, dict) else []
        seen = any(item.get("category") == "其他" for item in items)
        check("GET /stats/category 能看到自检账目", status == 200 and seen, f"status={status}")

        status, body = call(base, "GET", "/budgets?month=" + now.strftime("%Y-%m"))
        check("GET /budgets 可读", status == 200 and "items" in body, f"status={status}")

        status, body = call(base, "GET", "/ai/status")
        configured = bool(body.get("configured")) if isinstance(body, dict) else False
        if configured:
            status, body = call(base, "POST", "/transactions/parse", {"text": "自检午饭 12.5"})
            amount = body.get("amount_cents") if isinstance(body, dict) else None
            check("POST /transactions/parse 能解析一句话", status == 200 and amount, f"status={status}")
        else:
            print("[SKIP] 未配置 AI_API_KEY，跳过模型解析检查（记账/查账会返回 400）")
    finally:
        if created_id:
            status, _ = call(base, "DELETE", f"/transactions/{created_id}")
            check("DELETE /transactions/{id} 清理自检数据", status == 204, f"status={status}")

    print(f"\n结果：{passed} 项通过，{failed} 项失败")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
