"""Apple App Store Server Notifications -> Telegram 推送

Apple 有购买/退款等事件时，会实时 POST 到本服务的 /apple/notifications，
服务用苹果官方库验签后，把关键事件转推到 Telegram。

可接多个 App（同一个地址，两个 App 的 App Information 里填同一个 URL 就行）：
服务按 Bundle ID 区分是哪个 App，消息里会标注 App 名。

只覆盖「应用内购买」：SeamSlide Pro 一次性购买会触发 ONE_TIME_CHARGE；
DiffPeek 这类付费下载没有通知，只能等 App Store Connect 日报表。

环境变量（见 .env.example）：
  APPLE_BUNDLE_IDS    各 App 的 Bundle ID，逗号分隔
  APPLE_APP_IDS       各 App 的 App Apple ID，逗号分隔，与上面按顺序对应
  APP_NAMES           各 App 的显示名，逗号分隔，与上面按顺序对应
  TELEGRAM_BOT_TOKEN  Telegram Bot token（@BotFather 创建）
  TELEGRAM_CHAT_ID    接收通知的 Telegram chat id
  TELEGRAM_PROXY      可选，如 http://127.0.0.1:7897（国内直连 api.telegram.org 不通，必须走代理）
  CERTS_DIR           苹果根证书目录，默认 ./certs
  ENABLE_ONLINE_CHECKS 是否在验签时做证书吊销在线检查（OCSP），默认 true
  PORT                监听端口，默认 8000
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import JSONResponse

from appstoreserverlibrary.models.Environment import Environment
from appstoreserverlibrary.models.InAppOwnershipType import InAppOwnershipType
from appstoreserverlibrary.models.NotificationTypeV2 import NotificationTypeV2
from appstoreserverlibrary.models.OfferType import OfferType
from appstoreserverlibrary.signed_data_verifier import (
    SignedDataVerifier,
    VerificationException,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
# httpx 的 INFO 日志会把完整请求 URL 打出来，里面有 bot token，必须压掉
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("apple-notify")

# 三组按顺序一一对应；只写一个就是单 App。
# 兼容旧版单 App 变量名（APPLE_BUNDLE_ID / APPLE_APP_ID / APP_NAME）。
def _split_env(name: str) -> list[str]:
    return [v.strip() for v in os.environ.get(name, "").split(",") if v.strip()]


@dataclass
class AppConfig:
    bundle_id: str
    app_id: int | None
    label: str


_bundle_ids = _split_env("APPLE_BUNDLE_IDS") or (
    [os.environ["APPLE_BUNDLE_ID"]] if os.environ.get("APPLE_BUNDLE_ID") else []
)
_app_ids = _split_env("APPLE_APP_IDS") or (
    [os.environ["APPLE_APP_ID"]] if os.environ.get("APPLE_APP_ID") else []
)
_labels = _split_env("APP_NAMES") or (
    [os.environ["APP_NAME"]] if os.environ.get("APP_NAME") else []
)

APPS: list[AppConfig] = []
for _i, _bid in enumerate(_bundle_ids):
    _aid = _app_ids[_i] if _i < len(_app_ids) else None
    _label = (
        _labels[_i]
        if _i < len(_labels)
        else (_bid.rsplit(".", 1)[-1] if _bid else "App")
    )
    APPS.append(AppConfig(_bid, int(_aid) if _aid else None, _label))
if not APPS:
    raise RuntimeError("未配置 APPLE_BUNDLE_IDS（或旧版 APPLE_BUNDLE_ID）")

TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
TG_PROXY = os.environ.get("TELEGRAM_PROXY", "").strip()
CERTS_DIR = Path(os.environ.get("CERTS_DIR", "./certs"))
FAILED_LOG = Path(os.environ.get("FAILED_LOG", "./failed_messages.jsonl"))
ONLINE_CHECKS = os.environ.get("ENABLE_ONLINE_CHECKS", "true").lower() not in (
    "0",
    "false",
    "no",
)
TZ = ZoneInfo("Asia/Shanghai")

# 沙盒购买是否也推送。默认推，但会打上「🧪 [沙盒]」标记；
# 设成 false 就只在日志里记，不进 Telegram（主 chat 只剩真实收入）。
FORWARD_SANDBOX = os.environ.get("FORWARD_SANDBOX", "true").lower() not in (
    "0",
    "false",
    "no",
)

# /health 是否返回详细配置（Bundle ID、App ID 等）。
# 默认关闭：公网暴露时这些信息没必要让人看到，只回 {"status":"ok"}。
DEBUG = os.environ.get("DEBUG", "false").lower() in ("1", "true", "yes")

# 只推这几类到 Telegram，其他类型只记日志
FORWARD_TYPES = {
    NotificationTypeV2.ONE_TIME_CHARGE,
    NotificationTypeV2.REFUND,
    NotificationTypeV2.REFUND_REVERSED,
    NotificationTypeV2.REVOKE,
    NotificationTypeV2.CONSUMPTION_REQUEST,
    NotificationTypeV2.TEST,
}


def load_root_certificates() -> list[bytes]:
    certs = []
    for p in sorted(CERTS_DIR.glob("*.cer")):
        certs.append(p.read_bytes())
        log.info("已加载根证书: %s", p)
    if not certs:
        raise RuntimeError(f"根证书目录 {CERTS_DIR} 为空，先下载 Apple Root CA-G3 证书")
    return certs


root_certs = load_root_certificates()


def _verifiers_for(app: AppConfig):
    verifiers = {
        Environment.SANDBOX: SignedDataVerifier(
            root_certs, ONLINE_CHECKS, Environment.SANDBOX, app.bundle_id, None,
        ),
    }
    # Production 必须带 appAppleId，缺了就只能验沙盒，启动时明确告警
    if app.app_id is None:
        log.warning(
            "%s 未配置 App Apple ID，Production 通知将无法验签（只影响线上购买，不影响沙盒测试）",
            app.label,
        )
    else:
        verifiers[Environment.PRODUCTION] = SignedDataVerifier(
            root_certs, ONLINE_CHECKS, Environment.PRODUCTION, app.bundle_id, app.app_id,
        )
    return verifiers


VERIFIERS_BY_BUNDLE = {app.bundle_id: _verifiers_for(app) for app in APPS}

STARTED_AT = datetime.now(TZ)
forward_sandbox = FORWARD_SANDBOX
RECENT_EVENTS: deque[dict[str, str]] = deque(maxlen=20)
_tg_poll_task: asyncio.Task | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _tg_poll_task
    if TG_TOKEN and TG_CHAT_ID:
        _tg_poll_task = asyncio.create_task(telegram_poll_loop())
    try:
        yield
    finally:
        if _tg_poll_task is not None:
            _tg_poll_task.cancel()
            try:
                await _tg_poll_task
            except asyncio.CancelledError:
                pass
            _tg_poll_task = None


app = FastAPI(title="apple-purchase-notify", lifespan=lifespan)


def verify_notification(signed_payload: str):
    """逐个 App、Production 先 Sandbox 后验签，返回 (通知, 所属 App, 验签环境)。"""
    last_error: Exception | None = None
    for cfg in APPS:
        verifiers = VERIFIERS_BY_BUNDLE[cfg.bundle_id]
        for env in (Environment.PRODUCTION, Environment.SANDBOX):
            verifier = verifiers.get(env)
            if verifier is None:
                continue
            try:
                return verifier.verify_and_decode_notification(signed_payload), cfg, env
            except VerificationException as e:
                last_error = e
    raise last_error  # type: ignore[misc]


def decode_transaction(signed_transaction: str, cfg: AppConfig):
    """用通知所属 App 的验签器解码交易信息，Production/Sandbox 各试一次。"""
    verifiers = VERIFIERS_BY_BUNDLE[cfg.bundle_id]
    last_error: Exception | None = None
    for verifier in verifiers.values():
        try:
            return verifier.verify_and_decode_signed_transaction(signed_transaction)
        except VerificationException as e:
            last_error = e
    raise last_error  # type: ignore[misc]


def fmt_money(txn) -> str:
    if txn.price is None:
        return ""
    return f"{txn.price / 1000:.2f} {(txn.currency or '').upper()}".strip()


def fmt_time(ms: int | None) -> str:
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S")


def _is_offer_code(txn) -> bool:
    """兑换码/优惠码兑换：交易里带 offerType，且是 OFFER_CODE（3）。"""
    return txn.offerType is not None and int(txn.offerType) == int(OfferType.OFFER_CODE)


def env_of(notification, verified_env=None):
    """通知所属环境：优先读 payload 的 environment，缺失时兜底用验签命中的环境。"""
    try:
        if notification.data and notification.data.environment is not None:
            return notification.data.environment
    except Exception:  # noqa: BLE001 - 老字段缺失也不该影响推送
        pass
    return verified_env


def is_sandbox(notification, verified_env=None) -> bool:
    """只要不是 Production 就算非生产（沙盒 / Xcode / 本地测试）。"""
    env = env_of(notification, verified_env)
    return env is not None and env != Environment.PRODUCTION


def build_message(notification, cfg: AppConfig, verified_env=None) -> str | None:
    ntype = notification.notificationType
    if ntype not in FORWARD_TYPES:
        return None

    sandbox = is_sandbox(notification, verified_env)
    if sandbox and not forward_sandbox:
        log.info("沙盒通知不推送（FORWARD_SANDBOX=false）: %s %s", cfg.label, ntype)
        return None
    mark = "🧪 [沙盒] " if sandbox else ""

    txn = None
    if notification.data and notification.data.signedTransactionInfo:
        try:
            txn = decode_transaction(notification.data.signedTransactionInfo, cfg)
        except Exception as e:  # noqa: BLE001 - 解码失败就发不带交易详情的版本
            log.warning("交易解码失败: %s", e)

    if ntype == NotificationTypeV2.TEST:
        env_line = "环境：沙盒（不是真实购买）" if sandbox else "环境：正式"
        return (
            f"{mark}✅ {cfg.label} 通知链路测试成功\n"
            f"Apple 测试通知已收到，验签通过。\n{env_line}"
        )

    lines: list[str] = []
    if ntype == NotificationTypeV2.ONE_TIME_CHARGE:
        if txn is not None and _is_offer_code(txn):
            lines.append(f"🎁 {cfg.label} 兑换码被兑换")
        else:
            lines.append(f"🛒 {cfg.label} 新购买")
    elif ntype == NotificationTypeV2.REFUND:
        lines.append(f"💸 {cfg.label} 退款")
    elif ntype == NotificationTypeV2.REFUND_REVERSED:
        lines.append(f"↩️ {cfg.label} 退款被撤销（款项已退回）")
    elif ntype == NotificationTypeV2.REVOKE:
        lines.append(f"🚫 {cfg.label} 购买访问被撤销")
    elif ntype == NotificationTypeV2.CONSUMPTION_REQUEST:
        lines.append(f"⚠️ {cfg.label} 用户申请退款（待处理）")

    # 明确标注正式或沙盒环境，避免测试购买被当成真实收入
    if sandbox and lines:
        lines[0] = mark + lines[0]
        lines.insert(1, "环境：沙盒（测试购买，不是真实收入）")
    elif lines:
        lines.insert(1, "环境：正式")

    if txn is not None:
        if txn.productId:
            lines.append(f"产品：{txn.productId}")
        money = fmt_money(txn)
        if money:
            lines.append(f"金额：{money}")
        if txn.storefront:
            lines.append(f"商店：{txn.storefront}")
        if txn.purchaseDate:
            lines.append(f"时间：{fmt_time(txn.purchaseDate)}")
        if txn.inAppOwnershipType == InAppOwnershipType.FAMILY_SHARED:
            lines.append("备注：家庭共享成员获得访问权限，非直接购买")
        if txn.transactionId:
            lines.append(f"交易号：{txn.transactionId}")
    return "\n".join(lines)


def save_failed(text: str, reason: str) -> None:
    """推送失败把内容落盘，别静默丢掉一单收入通知。"""
    try:
        FAILED_LOG.parent.mkdir(parents=True, exist_ok=True)
        with FAILED_LOG.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "at": datetime.now(TZ).isoformat(timespec="seconds"),
                        "reason": reason,
                        "text": text,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        log.warning("推送失败，已写入 %s，可手动补发", FAILED_LOG)
    except Exception as e:  # noqa: BLE001 - 落盘失败也不能影响响应
        log.error("写失败队列出错: %s", e)


async def _post_telegram(text: str) -> tuple[bool, str]:
    """发送 Telegram 消息（带 3 次重试），返回 (是否成功, 失败原因)。"""
    if not TG_TOKEN or not TG_CHAT_ID:
        log.warning("未配置 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID，跳过推送")
        return False, "missing token or chat_id"
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    # 国内直连不通，必须走代理；显式传，避免依赖系统代理设置
    proxy = TG_PROXY or None
    payload = {
        "chat_id": TG_CHAT_ID,
        "text": text,
        "disable_web_page_preview": True,
    }
    last_error = ""
    for attempt in range(1, 4):
        try:
            async with httpx.AsyncClient(timeout=15, proxy=proxy) as client:
                r = await client.post(url, json=payload)
            if r.status_code == 200:
                log.info("Telegram 推送成功")
                return True, ""
            last_error = f"HTTP {r.status_code}: {r.text[:300]}"
            # 4xx 是配置问题（token/chat id 错），重试没意义
            if 400 <= r.status_code < 500 and r.status_code != 429:
                break
        except Exception as e:  # noqa: BLE001 - 网络问题重试
            last_error = f"{type(e).__name__}: {e}"
        if attempt < 3:
            await asyncio.sleep(attempt * 2)
    return False, last_error


async def send_telegram(text: str) -> None:
    ok, err = await _post_telegram(text)
    if not ok and err != "missing token or chat_id":
        log.error("Telegram 推送失败: %s", err)
        save_failed(text, err)


def _fmt_uptime() -> str:
    secs = max(0, int((datetime.now(TZ) - STARTED_AT).total_seconds()))
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    parts.append(f"{mins}m")
    return " ".join(parts)


def _read_failed_items() -> list[dict]:
    if not FAILED_LOG.exists():
        return []
    items: list[dict] = []
    for line in FAILED_LOG.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            items.append(json.loads(line))
        except json.JSONDecodeError:
            items.append({"at": "?", "reason": "invalid json", "text": line})
    return items


def _write_failed_items(items: list[dict]) -> None:
    if not items:
        FAILED_LOG.unlink(missing_ok=True)
        return
    FAILED_LOG.parent.mkdir(parents=True, exist_ok=True)
    FAILED_LOG.write_text(
        "\n".join(json.dumps(it, ensure_ascii=False) for it in items) + "\n",
        encoding="utf-8",
    )


def _cmd_help() -> str:
    return (
        "🤖 可用指令：\n"
        "/apps - 查看已绑定的 App 列表\n"
        "/status - 查看服务运行状态\n"
        "/recent - 查看最近收到的通知\n"
        "/failed - 查看推送失败队列\n"
        "/retry - 补发失败队列中的消息\n"
        "/sandbox [on|off] - 查看或切换沙盒推送\n"
        "/help - 显示此帮助"
    )


def _cmd_apps() -> str:
    lines = [f"📱 已绑定 {len(APPS)} 个 App："]
    for i, cfg in enumerate(APPS, 1):
        vers = VERIFIERS_BY_BUNDLE.get(cfg.bundle_id, {})
        prod_ok = "✅" if Environment.PRODUCTION in vers else "⚠️ 缺 App ID"
        sbx_ok = "✅" if Environment.SANDBOX in vers else "❌"
        aid = str(cfg.app_id) if cfg.app_id is not None else "未配置"
        lines.append(
            f"\n{i}. {cfg.label}\n"
            f"   Bundle ID: {cfg.bundle_id}\n"
            f"   App ID: {aid}\n"
            f"   验签器: 正式 {prod_ok} | 沙盒 {sbx_ok}"
        )
    return "\n".join(lines)


def _cmd_status() -> str:
    failed_cnt = len(_read_failed_items())
    last_line = "暂无"
    if RECENT_EVENTS:
        ev = RECENT_EVENTS[-1]
        last_line = f"{ev['at']} | {ev['app']} | {ev['env']} | {ev['type']}"
    return (
        "📊 服务状态\n"
        f"运行时长：{_fmt_uptime()}\n"
        f"绑定 App：{len(APPS)} 个\n"
        f"沙盒推送：{'开启' if forward_sandbox else '关闭'}\n"
        f"在线证书检查：{'开启' if ONLINE_CHECKS else '关闭'}\n"
        f"Telegram 代理：{TG_PROXY or '直连'}\n"
        f"失败队列：{failed_cnt} 条\n"
        f"最近通知：{last_line}"
    )


def _cmd_recent() -> str:
    if not RECENT_EVENTS:
        return "📭 服务本次启动后暂未收到 Apple 通知。"
    lines = [f"🕒 最近 {min(10, len(RECENT_EVENTS))} 条通知："]
    for ev in list(RECENT_EVENTS)[-10:][::-1]:
        lines.append(f"• {ev['at']} | {ev['app']} | {ev['env']} | {ev['type']}")
    return "\n".join(lines)


def _cmd_failed() -> str:
    items = _read_failed_items()
    if not items:
        return "✅ 失败队列为空，没有待补发消息。"
    lines = [f"⚠️ 失败队列共 {len(items)} 条（发送 /retry 可补发）："]
    for it in items[-5:]:
        first_line = str(it.get("text", "")).splitlines()[0] if it.get("text") else ""
        lines.append(f"• {it.get('at', '?')} | {first_line}\n  原因: {it.get('reason', '?')}")
    return "\n".join(lines)


async def _handle_bot_command(text: str) -> None:
    global forward_sandbox
    parts = text.strip().split()
    if not parts:
        return
    cmd = parts[0].split("@", 1)[0].lower()
    arg = parts[1].lower() if len(parts) > 1 else ""

    if cmd in ("/start", "/help"):
        reply = _cmd_help()
    elif cmd == "/apps":
        reply = _cmd_apps()
    elif cmd == "/status":
        reply = _cmd_status()
    elif cmd == "/recent":
        reply = _cmd_recent()
    elif cmd == "/failed":
        reply = _cmd_failed()
    elif cmd == "/retry":
        items = _read_failed_items()
        if not items:
            reply = "✅ 失败队列为空，无需补发。"
        else:
            still_failed: list[dict] = []
            ok_cnt = 0
            for it in items:
                msg_text = str(it.get("text", ""))
                ok, err = await _post_telegram(msg_text)
                if ok:
                    ok_cnt += 1
                else:
                    it["reason"] = err
                    still_failed.append(it)
            _write_failed_items(still_failed)
            reply = f"🔁 补发完成：成功 {ok_cnt} 条，剩余失败 {len(still_failed)} 条。"
    elif cmd == "/sandbox":
        if arg == "on":
            forward_sandbox = True
            reply = "🧪 沙盒通知推送已开启。"
        elif arg == "off":
            forward_sandbox = False
            reply = "🧪 沙盒通知推送已关闭（仍会记入日志和 /recent）。"
        else:
            state = "开启" if forward_sandbox else "关闭"
            reply = f"🧪 当前沙盒通知推送：{state}\n用法：/sandbox on 或 /sandbox off"
    else:
        return

    await _post_telegram(reply)


async def _register_bot_commands(client: httpx.AsyncClient) -> None:
    url = f"https://api.telegram.org/bot{TG_TOKEN}/setMyCommands"
    commands = [
        {"command": "apps", "description": "查看已绑定的 App 列表"},
        {"command": "status", "description": "查看服务运行状态"},
        {"command": "recent", "description": "查看最近收到的通知"},
        {"command": "failed", "description": "查看推送失败队列"},
        {"command": "retry", "description": "补发失败队列中的消息"},
        {"command": "sandbox", "description": "查看或切换沙盒推送 (on/off)"},
        {"command": "help", "description": "显示指令帮助"},
    ]
    try:
        r = await client.post(url, json={"commands": commands})
        if r.status_code == 200:
            log.info("Telegram Bot 指令菜单已注册")
    except Exception as e:  # noqa: BLE001 - 注册菜单失败不影响轮询
        log.warning("注册 Telegram Bot 指令菜单失败: %s", e)


def _log_task_error(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("指令处理异常: %s: %s", type(exc).__name__, exc)


async def telegram_poll_loop() -> None:
    """后台长轮询 Telegram getUpdates，仅响应 TELEGRAM_CHAT_ID 发来的指令。"""
    proxy = TG_PROXY or None
    base_url = f"https://api.telegram.org/bot{TG_TOKEN}"
    offset: int | None = None
    commands_registered = False
    log.info("Telegram Bot 指令轮询已启动")
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0),
        proxy=proxy,
    ) as client:
        while True:
            try:
                if not commands_registered:
                    await _register_bot_commands(client)
                    commands_registered = True
                params: dict = {
                    "timeout": 20,
                    "allowed_updates": json.dumps(["message"]),
                }
                if offset is not None:
                    params["offset"] = offset
                r = await client.get(f"{base_url}/getUpdates", params=params)
                if r.status_code != 200:
                    log.warning("Telegram getUpdates HTTP %s: %s", r.status_code, r.text[:200])
                    await asyncio.sleep(2)
                    continue
                data = r.json()
                for upd in data.get("result", []):
                    offset = upd["update_id"] + 1
                    msg = upd.get("message") or {}
                    chat_id = str(msg.get("chat", {}).get("id", ""))
                    if chat_id != str(TG_CHAT_ID).strip():
                        continue
                    text = msg.get("text") or ""
                    if text.startswith("/"):
                        task = asyncio.create_task(_handle_bot_command(text))
                        task.add_done_callback(_log_task_error)
            except asyncio.CancelledError:
                log.info("Telegram Bot 指令轮询已停止")
                raise
            except Exception as e:  # noqa: BLE001 - 网络抖动自动重试
                log.warning("Telegram 轮询异常: %s: %s", type(e).__name__, e)
                await asyncio.sleep(1)


@app.get("/health")
async def health():
    if not DEBUG:
        return {"status": "ok"}
    return {
        "status": "ok",
        "apps": [{"label": a.label, "bundle_id": a.bundle_id, "app_id": a.app_id} for a in APPS],
        "telegram_configured": bool(TG_TOKEN and TG_CHAT_ID),
        "telegram_proxy": bool(TG_PROXY),
        "online_checks": ONLINE_CHECKS,
        "forward_sandbox": forward_sandbox,
    }


@app.get("/")
async def index():
    return {"status": "ok", "service": "apple-purchase-notify"}


@app.post("/apple/notifications")
async def apple_notifications(request: Request, background_tasks: BackgroundTasks):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)

    signed_payload = body.get("signedPayload")
    if not signed_payload:
        return JSONResponse({"error": "missing signedPayload"}, status_code=400)

    try:
        notification, cfg, verified_env = verify_notification(signed_payload)
    except Exception as e:  # noqa: BLE001 - 验签失败直接 400，Apple 重试也没用
        log.warning("通知验签失败: %s", e)
        return JSONResponse({"error": "verification failed"}, status_code=400)

    ntype = notification.notificationType
    resolved_env = env_of(notification, verified_env)
    env_label = "沙盒" if is_sandbox(notification, verified_env) else "正式"
    RECENT_EVENTS.append(
        {
            "at": datetime.now(TZ).strftime("%m-%d %H:%M:%S"),
            "app": cfg.label,
            "env": env_label,
            "type": str(ntype).removeprefix("NotificationTypeV2."),
        }
    )
    log.info("收到通知: %s %s %s", cfg.label, ntype, resolved_env)
    message = build_message(notification, cfg, verified_env)
    if message:
        background_tasks.add_task(send_telegram, message)
    return {"status": "ok"}
