#!/usr/bin/env python3
"""不经过 Apple，单独验证 Telegram 这一段能不能通。

用法：.venv/bin/python send_test.py
先 cp .env.example .env 并填好 token / chat id / 代理。
"""

import asyncio
import os
import sys
from pathlib import Path


def load_env(path: Path = Path(".env")) -> None:
    if not path.exists():
        sys.exit("缺少 .env：先 cp .env.example .env 再填 token 和 chat id")
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def main() -> None:
    load_env()
    import httpx

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    proxy = os.environ.get("TELEGRAM_PROXY", "").strip() or None

    if not token or not chat_id:
        sys.exit("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 没填")
    if not proxy:
        print("提示：TELEGRAM_PROXY 为空，国内大概率连不上 api.telegram.org")

    url = f"https://api.telegram.org/bot{token}/sendMessage"

    async def go() -> int:
        try:
            async with httpx.AsyncClient(timeout=20, proxy=proxy) as c:
                me = await c.get(f"https://api.telegram.org/bot{token}/getMe")
                print(f"getMe: HTTP {me.status_code} {me.text[:200]}")
                r = await c.post(
                    url,
                    json={
                        "chat_id": chat_id,
                        "text": "✅ apple-purchase-notify 测试消息\n看到这条说明 token / chat id / 代理都通了。",
                    },
                )
        except Exception as e:  # noqa: BLE001
            print(f"网络失败：{type(e).__name__}: {e}")
            print("→ 检查代理是否开着，TELEGRAM_PROXY 是否正确（Clash 默认 http://127.0.0.1:7897）")
            return 1
        print(f"sendMessage: HTTP {r.status_code} {r.text[:300]}")
        if r.status_code == 200:
            print("成功，去 Telegram 看消息。")
            return 0
        if r.status_code == 401:
            print("→ token 不对")
        elif r.status_code == 400:
            print("→ chat id 不对，或你还没给这个 bot 发过任意一条消息")
        elif r.status_code == 403:
            print("→ bot 被你 block 了，或不在这个聊天里")
        return 1

    raise SystemExit(asyncio.run(go()))


if __name__ == "__main__":
    main()
