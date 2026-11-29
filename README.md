# Apple 购买通知 → Telegram

把 [App Store Server Notifications V2](https://developer.apple.com/documentation/appstoreservernotifications) 转成 Telegram 消息：用户在 App 内购买、退款、撤销访问时，几秒内推到手机。

```
🛒 MyApp 新购买
产品：com.example.myapp.pro
金额：4.99 USD
商店：USA
时间：2025-11-22 16:26:40
交易号：2000000123456789
```

单文件 FastAPI 应用，无数据库，验签用苹果官方库 `app-store-server-library`。

## 特性

- **真验签**：用 Apple Root CA 校验 JWS 签名链，伪造请求直接被拒（返回 400）
- **多 App 共用一个地址**：按 `bundleId` 自动区分是哪个 App，消息里标出来
- **区分沙盒和真实收入**：沙盒 / Xcode / 本地测试的通知打 `🧪 [沙盒]` 标记
- **失败不丢**：Telegram 推送失败重试 3 次，仍失败则落盘到 `failed_messages.jsonl`
- **快速响应**：先给苹果回 200，推送放到后台任务，不会拖到苹果超时
- **代理友好**：Telegram 在国内需要代理，支持显式配置
- **部署简单**：`./run.sh` 一行启动，或 Docker / launchd / systemd

## 能收到什么

| 事件 | 推送 | 说明 |
|---|---|---|
| 一次性购买（非消耗型 / 消耗型 / 非续期订阅） | ✅ | `ONE_TIME_CHARGE`，带产品、金额、商店、交易号 |
| 兑换码 / 优惠码兑换 | ✅ | 交易的 `offerType == OFFER_CODE` 时标注「兑换码被兑换」 |
| 退款 | ✅ | `REFUND` |
| 退款被撤销 | ✅ | `REFUND_REVERSED`，钱退回来了 |
| 购买访问被撤销（家长退款等） | ✅ | `REVOKE` |
| 用户申请退款 | ✅ | `CONSUMPTION_REQUEST`，需要你处理 |
| App Store Connect 测试通知 | ✅ | `TEST`，用来验证链路 |
| **付费 App 的下载** | ❌ | **苹果不会为「买断制 App 的下载」发通知**，只能看 App Store Connect 报表 |
| 订阅续订 / 升降级 | ❌（默认不推） | 加进 `FORWARD_TYPES` 即可，见「扩展」 |
| 家庭共享成员获得访问权限 | ✅ | 标注「家庭共享，非直接购买」 |

> 一个 App 只能填一个通知地址，但多个 App 可以填同一个地址 —— 本服务按 Bundle ID 区分。

## 消息长什么样

真实购买（生产环境）：

```
🛒 MyApp 新购买
产品：com.example.myapp.pro
金额：4.99 USD
商店：USA
时间：2025-11-22 16:26:40
交易号：2000000123456789
```

沙盒购买（开发测试时）：

```
🧪 [沙盒] 🛒 MyApp 新购买
环境：沙盒（测试购买，不是真实收入）
产品：com.example.myapp.pro
金额：4.99 USD
...
```

测试通知：

```
✅ MyApp 通知链路测试成功
Apple 测试通知已收到，验签通过。
```

## 工作原理

```
Apple ──POST signedPayload──▶ 本服务
                               ├─ 用 Apple Root CA 验签、解码
                               ├─ 按 bundleId 认出是哪个 App
                               ├─ 只挑关心的通知类型
                               ├─ 立刻回 200（苹果只关心这个）
                               └─ 后台任务 ──▶ Telegram Bot API
```

- 验签失败返回 400：既然不是苹果发的，让苹果重试也没意义
- 苹果收不到 200 会重试 5 次（1、12、24、48、72 小时后各一次）
- 交易信息在 `data.signedTransactionInfo` 里，是另一层 JWS，同样要验签

## 快速开始

### 1. 准备

Python 3.9+（推荐 3.11/3.12），或者 Docker。

```bash
git clone https://github.com/shenguanqing/apple-purchase-notify.git
cd apple-purchase-notify
```

### 2. 建一个 Telegram Bot

1. Telegram 搜 `@BotFather`，发 `/newbot`，按提示起名，拿到 token（形如 `123456:ABC-DEF...`）
2. 给这个 bot 发任意一条消息（不然它不能主动给你发）
3. 浏览器打开 `https://api.telegram.org/bot<token>/getUpdates`，找 `"chat":{"id": 123456789`，那个数字就是 chat id

**token 是密钥，不要提交、不要贴聊天记录。**

### 3. 写 `.env`

```bash
cp .env.example .env
```

| 变量 | 必填 | 说明 |
|---|---|---|
| `APPLE_BUNDLE_IDS` | ✅ | 各 App 的 Bundle ID，逗号分隔 |
| `APPLE_APP_IDS` | ✅（生产） | 各 App 的 App Apple ID（数字），与上一行**按顺序对应**；缺了就只能验沙盒通知 |
| `APP_NAMES` | 可选 | 消息里显示的 App 名，逗号分隔，缺省取 Bundle ID 最后一段 |
| `TELEGRAM_BOT_TOKEN` | ✅ | BotFather 给的 token |
| `TELEGRAM_CHAT_ID` | ✅ | 接收消息的 chat id |
| `TELEGRAM_PROXY` | 可选 | 如 `http://127.0.0.1:7897`。国内必须，否则连不上 `api.telegram.org` |
| `FORWARD_SANDBOX` | 可选 | 默认 `true`；设 `false` 则沙盒通知只记日志不推送 |
| `ENABLE_ONLINE_CHECKS` | 可选 | 默认 `true`，验签时做证书吊销在线检查；网络受限时可设 `false` |
| `CERTS_DIR` | 可选 | 苹果根证书目录，默认 `./certs` |
| `PORT` | 可选 | 监听端口，默认 `8000` |
| `FAILED_LOG` | 可选 | 推送失败落盘路径，默认 `./failed_messages.jsonl` |
| `DEBUG` | 可选 | 默认 `false`，`/health` 只回 `{"status":"ok"}`；设 `true` 才返回 Bundle ID / App ID 等详情 |
| `LABEL` | 可选 | macOS launchd 标签，默认 `com.example.apple-notify` |
| `MINI_HOST` | 可选 | `sync-to-mini.sh` 的目标主机，如 `me@192.168.1.20` |

> **App Apple ID 不是 Bundle ID**，在 App Store Connect → 你的 App → App Information 页面能直接看到那串数字。

### 4. 跑起来

```bash
./run.sh            # 自动建 .venv、装依赖、启动
```

或 Docker：

```bash
docker compose up -d --build
docker compose logs -f
```

验证：

```bash
curl localhost:8000/health
# {"status":"ok"}

# 想看详细配置（Bundle ID / App ID / 是否配了代理）：
DEBUG=true ./run.sh
curl localhost:8000/health
# {"status":"ok","apps":[...],"telegram_configured":true,...}
```

想单独验证 Telegram 这一段通不通（不经过苹果）：

```bash
.venv/bin/python send_test.py
```

它会依次调 `getMe` 和 `sendMessage`，并针对 401 / 400 / 403 给出具体原因。

### 5. 给它一个公网 HTTPS 地址

苹果只认 **HTTPS**，且要求几秒内返回 200。

**A. Cloudflare Tunnel（没有公网 IP 时最省事）**

```bash
# 一次性：登录 + 建隧道 + 加 DNS 记录
cloudflared tunnel login
cloudflared tunnel create my-tunnel
cloudflared tunnel route dns my-tunnel notify.example.com
```

在 `~/.cloudflared/config.yml` 里加：

```yaml
ingress:
  - hostname: notify.example.com
    service: http://127.0.0.1:8000
  - service: http_status:404      # 兜底必须放最后
```

```bash
cloudflared tunnel run my-tunnel
curl https://notify.example.com/health
```

**B. 临时通道（想马上测 App Store Connect 就用这个）**

```bash
cloudflared tunnel --config /tmp/empty.yml --url http://127.0.0.1:8000
# 输出里的 https://xxx.trycloudflare.com 就是临时地址，重启会变
```

> 本机已有 `~/.cloudflared/config.yml` 时必须带 `--config`，否则临时通道会套用那份 ingress，一律 404。

**C. 自己的服务器**

```nginx
location /apple/notifications {
    proxy_pass http://127.0.0.1:8000/apple/notifications;
}
```

Caddy 一行：`notify.example.com { reverse_proxy /apple/* 127.0.0.1:8000 }`

### 6. App Store Connect 里填地址

每个 App → App Information → App Store Server Notifications：

- 选 **Version 2**
- **Production URL**：`https://notify.example.com/apple/notifications`
- **Sandbox URL**：填同一个即可（服务里两套验签都会试）

填完点 **Send Test Notification**，Telegram 应该马上收到「通知链路测试成功」。收到了就说明整条链路通了。

> 找不到这个按钮：它在 App Information 页面的通知区块里；刚保存完 URL 需要刷新页面；只有 Account Holder / Admin 能看。也可以改用 `asc` CLI 直接发（见下）。

### 7. 用命令行触发测试通知（可选）

苹果的「发送测试通知」本质是 `POST /v1/notifications/test`，需要 In-App Purchase 密钥。下面的示例用第三方 `asc` CLI；没有它也可以自己用苹果 SDK 生成 JWT 调这个接口：

```bash
asc storekit auth login --name MyApp \
  --key-id <KEY_ID> --issuer-id <ISSUER_ID> \
  --private-key ./SubscriptionKey_<KEY_ID>.p8 --bundle-id com.example.myapp

asc storekit notifications test --environment sandbox --confirm
asc storekit notifications test-status --token <上一步返回的 token> --environment sandbox
```

`test-status` 会告诉你**苹果有没有收到 200**，比 UI 按钮给的信息多。

## 常驻部署

**macOS（launchd）**

```bash
./install-macos.sh              # 开机自启 + 崩溃自动拉起
./install-macos.sh uninstall    # 卸载
```

**systemd**

```ini
[Unit]
Description=apple-purchase-notify
After=network-online.target

[Service]
WorkingDirectory=/opt/apple-purchase-notify
ExecStart=/opt/apple-purchase-notify/.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8000
Restart=always

[Install]
WantedBy=multi-user.target
```

**Docker**：见 `docker-compose.yml`（含 healthcheck）。

**部署到另一台机器**：

```bash
# .env 里设 MINI_HOST=user@host
./sync-to-mini.sh          # rsync 过去 + 远程执行 install-macos.sh
./sync-to-mini.sh --sync   # 只同步不安装
```

## 排错

| 现象 | 原因 / 处理 |
|---|---|
| 日志 `通知验签失败 ... VERIFICATION_FAILURE` | `APPLE_BUNDLE_IDS` / `APPLE_APP_IDS` 和 App 对不上；或该通知来自另一个环境（服务会两种都试，仍失败就说明配置错了） |
| `INVALID_APP_IDENTIFIER` | `APPLE_APP_IDS` 填成了 Bundle ID，或者顺序和 `APPLE_BUNDLE_IDS` 错位 |
| 苹果一直收不到通知 | Cloudflare 的 **Bot Fight Mode** 会拦苹果的请求，对该域名关掉或加 WAF 跳过规则；也可用 `asc storekit notifications test-status` 看苹果侧的投递结果 |
| Telegram 超时 / 连不上 | 国内直连 `api.telegram.org` 不通，设 `TELEGRAM_PROXY`；Docker 里 `127.0.0.1` 是容器自己，要用 `host.docker.internal` |
| `getMe` 401 / `sendMessage` 400 | token 错 / chat id 错 / 没先给 bot 发过消息。跑 `send_test.py` 看具体原因 |
| 收不到某类通知 | 看是否在 `FORWARD_TYPES` 里；付费 App 的下载苹果本来就不发通知 |
| 想补发漏掉的通知 | 看 `failed_messages.jsonl`；或用 `asc storekit notifications history` 拉历史 |
| Intel Mac 装依赖卡在编译 Rust | `cryptography` 46+ 不再提供 Intel macOS 的 wheel，用 `.constraints.txt` 钉到 44.0.3 |

## 安全须知

- `.env` 里有 bot token 和 chat id，已在 `.gitignore` 里，**不要提交**
- 端点不做鉴权，安全性完全依赖苹果签名 —— 验签失败一律 400，所以伪造请求只会被拒
- `/health` 默认只回 `{"status":"ok"}`，不泄露 Bundle ID / App ID；只有 `DEBUG=true` 才返回详情，别在公网实例上开
- 苹果通知里只有交易信息（产品、价格、商店、交易号），没有买家姓名、邮箱等个人信息

## 已知限制

- **只覆盖应用内购买**：付费 App 的下载、App 内广告收入都不在通知范围内
- **可能重复推送**：苹果没收到 200 会重试 5 次，如果我们的 200 丢了而消息已发出，就会重复；服务未做去重
- **进程内队列**：推送在 FastAPI 后台任务里跑，进程被 kill 时在途消息会丢（已发送失败的会落盘）
- **单实例**：多副本部署时 Telegram 消息可能重复，且 `failed_messages.jsonl` 不共享
- **订阅默认不推**：需要订阅事件就把 `SUBSCRIBED` / `DID_RENEW` 等加进 `FORWARD_TYPES`

## 扩展

想加通知类型，改 `app.py` 顶部：

```python
FORWARD_TYPES = {
    NotificationTypeV2.ONE_TIME_CHARGE,
    NotificationTypeV2.REFUND,
    ...
    NotificationTypeV2.DID_RENEW,      # 加这里
}
```

再在 `build_message()` 里给它加一行文案即可。

## 目录结构

```
app.py              全部业务逻辑：验签、消息格式化、Telegram 推送
send_test.py        单独验证 Telegram 那一段（不经过苹果）
run.sh              建 venv + 启动（开发/裸机用）
install-macos.sh    装成 launchd 常驻服务
sync-to-mini.sh     同步到另一台机器并远程安装
certs/              苹果根证书
Dockerfile          Docker 镜像
docker-compose.yml  Docker Compose（含 healthcheck）
.env.example        配置模板
.constraints.txt    Intel Mac 依赖版本约束（cryptography 44.0.3）
```

## License

[MIT](LICENSE) © 2026 shenguanqing
