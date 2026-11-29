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

app = FastAPI(title="apple-purchase-notify")


def verify_notification(signed_payload: str):
    """逐个 App、Production 先 Sandbox 后验签，返回 (通知, 所属 App)。"""
    last_error: Exception | None = None
    for cfg in APPS:
        verifiers = VERIFIERS_BY_BUNDLE[cfg.bundle_id]
        for env, verifier in verifiers.items():
            try:
                return verifier.verify_and_decode_notification(signed_payload), cfg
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


def env_of(notification):
    """通知所属环境：Production / Sandbox / Xcode / LocalTesting，读不到就是 None。"""
    try:
        return notification.data.environment if notification.data else None
    except Exception:  # noqa: BLE001 - 老字段缺失也不该影响推送
        return None


def is_sandbox(notification) -> bool:
    """只要不是 Production 就算非生产（沙盒 / Xcode / 本地测试）。"""
    env = env_of(notification)
    return env is not None and env != Environment.PRODUCTION


def build_message(notification, cfg: AppConfig) -> str | None:
    ntype = notification.notificationType
    if ntype not in FORWARD_TYPES:
        return None

    sandbox = is_sandbox(notification)
    if sandbox and not FORWARD_SANDBOX:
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
        env_line = "\n环境：沙盒（不是真实购买）" if sandbox else ""
        return (
            f"{mark}✅ {cfg.label} 通知链路测试成功\n"
            f"Apple 测试通知已收到，验签通过。{env_line}"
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

    # 沙盒 / Xcode / 本地测试：标题加 🧪，正文紧跟一行说明，避免被当成真实收入
    if sandbox and lines:
        lines[0] = mark + lines[0]
        lines.insert(1, "环境：沙盒（测试购买，不是真实收入）")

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


async def send_telegram(text: str) -> None:
    if not TG_TOKEN or not TG_CHAT_ID:
        log.warning("未配置 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID，跳过推送")
        return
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
                return
            last_error = f"HTTP {r.status_code}: {r.text[:300]}"
            # 4xx 是配置问题（token/chat id 错），重试没意义
            if 400 <= r.status_code < 500 and r.status_code != 429:
                break
        except Exception as e:  # noqa: BLE001 - 网络问题重试
            last_error = f"{type(e).__name__}: {e}"
        if attempt < 3:
            await asyncio.sleep(attempt * 2)
    log.error("Telegram 推送失败: %s", last_error)
    save_failed(text, last_error)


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
        "forward_sandbox": FORWARD_SANDBOX,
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
        notification, cfg = verify_notification(signed_payload)
    except Exception as e:  # noqa: BLE001 - 验签失败直接 400，Apple 重试也没用
        log.warning("通知验签失败: %s", e)
        return JSONResponse({"error": "verification failed"}, status_code=400)

    ntype = notification.notificationType
    log.info("收到通知: %s %s", cfg.label, ntype)
    message = build_message(notification, cfg)
    if message:
        background_tasks.add_task(send_telegram, message)
    return {"status": "ok"}
