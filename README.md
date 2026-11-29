# Apple 购买通知 → Telegram

Apple 有购买 / 退款事件时，实时推到你的服务器，服务器验签后转推到 Telegram。

> 仓库里的域名、Bundle ID、App ID、主机名都是**占位符**（`example.com`、`com.example.*`）。真实值写在 `.env` 里，`.env` 已被 `.gitignore` 排除，不要提交。


## 能收到什么

| 事件 | 能不能推 |
|---|---|
| SeamSlide Pro 一次性购买（$4.99） | ✅ 实时推 |
| 兑换码 / 优惠码兑换 | ✅ 实时推（带 `offerType=OFFER_CODE` 时标注“兑换码被兑换”） |
| 退款 / 退款撤销 / 购买访问被撤销 | ✅ 实时推 |
| DiffPeek 付费下载（$0.99 买断） | ❌ 苹果不对付费下载发通知，只能等日报表 |

### 沙盒和真实购买怎么区分

苹果在通知的 `data.environment` 里会带上环境，服务据此加标记：

| 环境 | 消息长相 |
|---|---|
| `Production`（真实收入） | `🛒 SeamSlide 新购买` + 明细 |
| `Sandbox` / `Xcode` / `LocalTesting` | `🧪 [沙盒] 🛒 SeamSlide 新购买` + `环境：沙盒（测试购买，不是真实收入）` + 明细 |

测试通知同理：沙盒 URL 发来的会带 `🧪 [沙盒]`，生产 URL 发来的不带。

不想在主 chat 看到沙盒消息，就在 `.env` 里设 `FORWARD_SANDBOX=false`，沙盒只记日志不推送。

原理：App Store Server Notifications V2。Apple 在事件发生时向你填的地址 POST 一条带签名的通知，本服务用苹果官方库验签，确认是苹果发的，再通过 Telegram Bot 发给你。

## 现在的状态

- ✅ 服务代码、验签、消息格式化、Telegram 推送全部跑通（`send_test.py` 已实测发出消息）
- ✅ `.env` 已填 Bundle ID / App ID / Bot token / chat id
- ⬜ 还差：公网 HTTPS 地址 → App Store Connect 里填上

下面第 1、2 步选一条路走完，再做第 3 步。

## 1. 让服务跑起来

```bash
cd apple-purchase-notify
cp .env.example .env      # 已经有 .env 就跳过
# 填 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID
./run.sh                  # 前台跑，验证用
```

三种常驻方式，选一种：

**A. macOS 常驻（推荐装在家里的 Mac mini 上）**

```bash
./install-macos.sh        # 装成 LaunchAgent：开机自启、崩了自动拉起
./install-macos.sh uninstall
curl localhost:8000/health # 应返回 status: ok
```

**B. Docker**

```bash
docker compose up -d --build
docker compose logs -f
```

> 容器里 `127.0.0.1` 是容器自己，代理要指宿主机，`docker-compose.yml` 里已设成 `http://host.docker.internal:7897`，并且 Clash 要打开「允许局域网连接」，否则容器连不进 127.0.0.1 上的代理。图省事就直接用 `./run.sh` 原生跑。
> 镜像里不再联网下载苹果根证书（`apple.com/certificateauthority` 现在会返回 403，构建直接失败），证书随 `certs/` 一起打进镜像。

**C. systemd / 其它**：就是个 uvicorn 进程，`PORT` 可改。

## 2. 给一个公网 HTTPS 地址

苹果只接受 HTTPS、几秒内返回 200 的地址。

**A. 用已有的 Cloudflare 隧道（推荐，域名 `example.com` 已在用）**

在跑 cloudflared 的那台机器上改 `~/.cloudflared/config.yml`，在 `ingress:` 里兜底那条 `http_status:404` 之前加：

```yaml
  # ── Apple 购买通知 ──────────────────────────────────
  - hostname: notify.example.com
    service: http://127.0.0.1:8000   # 服务装在哪台就指哪台，比如 http://192.168.1.10:8000
```

再建 DNS 记录（只需一次）：

```bash
cloudflared tunnel route dns my-tunnel notify.example.com
```

重启隧道后验证：

```bash
curl https://notify.example.com/health
```

**B. 临时通道，想马上测 ASC 就用这个**

```bash
# 本机已存在 ~/.cloudflared/config.yml（命名隧道）时必须带 --config，否则临时通道会套用那份 ingress，一律 404
cloudflared tunnel --config /tmp/empty.yml --url http://127.0.0.1:8000
# 输出里 https://xxx.trycloudflare.com 就是临时地址，重启会变
```

**C. 自己的 VPS**

```nginx
location /apple/notifications {
    proxy_pass http://127.0.0.1:8000/apple/notifications;
}
```

Caddy 一行：`你的域名 { reverse_proxy /apple/* 127.0.0.1:8000 }`

## 3. App Store Connect 里填地址

SeamSlide 和 DiffPeek 各自的 App Information → App Store Server Notifications 都填同一个地址：

- 选 **Version 2**
- Production URL：`https://notify.example.com/apple/notifications`
- Sandbox URL：可以填同一个（服务里 Production / Sandbox 两套验签都试）

填完在同一页面点 **Send Test Notification**，Telegram 应该马上收到「✅ 通知链路测试成功」。收到了就说明整条链路通了。

## 排错

| 现象 | 原因 / 处理 |
|---|---|
| 日志 `通知验签失败: ... VERIFICATION_FAILURE` | 先确认 `APPLE_BUNDLE_IDS` / `APPLE_APP_IDS` 和 App 对得上；沙盒地址收到的通知只有 Sandbox 验签器能验，服务已自动两种都试 |
| 日志 `INVALID_APP_IDENTIFIER` | `APPLE_APP_IDS` 填错了（不是 Bundle ID，是 App Information 里的 Apple ID 数字） |
| Telegram 连不上 / 超时 | 国内直连 `api.telegram.org` 不通：macOS 开了 Clash 时 httpx 会自动走系统代理；Docker / Linux 上要显式设 `TELEGRAM_PROXY=http://127.0.0.1:7897` |
| `getMe` 401 / `sendMessage` 400 | token 错 / chat id 错 / 你还没给 bot 发过消息。先跑 `.venv/bin/python send_test.py` |
| 临时 trycloudflare 地址一直 404 | 本机有 `~/.cloudflared/config.yml` 时 `--url` 会套用它的 ingress（兜底 `http_status:404`），加 `--config /tmp/empty.yml` |
| 隧道能通但苹果一直收不到 | Cloudflare 的 **Bot Fight Mode** 会拦苹果的通知请求，对这个 hostname 关掉或加 WAF 跳过规则 |
| 想看漏推了哪些 | 推送失败会写进 `failed_messages.jsonl`（`FAILED_LOG` 可改） |

`/health` 会返回当前加载的 App、Telegram 是否配置、是否开了代理，不泄露 token。

## 注意

- 端点必须是 HTTPS，苹果要求几秒内返回 200，服务里已用后台任务发 Telegram，不会拖慢响应。
- 苹果收不到 200 会重试 5 次（1、12、24、48、72 小时后各一次）。
- 机器休眠期间收不到通知，苹果会重试，醒来后可能一次性补到。
- 一个 App 只能填一个通知地址，但两个 App 可以填同一个地址，本服务按 Bundle ID 区分并在消息里标注是哪个 App。
- DiffPeek 目前没有内购，所以不会有实时通知；以后加了内购直接填同一个地址即可，不用改服务。
- 家庭共享成员获得 Pro 访问权限时也会推一条，消息里标注「家庭共享，非直接购买」。
- 通知里只有交易信息（产品、价格、商店、交易号），没有买家姓名、邮箱等个人信息。
