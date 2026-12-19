# SMS Relay

一个轻量、自托管的短信与邮件收件箱。Android 端可使用 [SMS Reliable Outbox](android-outbox/README.md) 或 [SmsForwarder](https://github.com/pppscn/SmsForwarder) 投递短信。网页通过中央 OAuth 登录，可查阅消息、复制验证码和管理邮箱。也可配置飞书群通知。

服务端只使用 Python 标准库，网页使用原生浏览器 API，无需前端构建工具。

## 功能

- 多个腾讯企业邮箱接码：IMAP/TLS 接收、独立游标和邮箱隔离去重，与短信共用提取、查询及通知，见 [邮箱接入配置](docs/EMAIL.md)。
- 独立的写入与只读 API Key，各为 64 个可见 ASCII 字符且不含空格，支持 `X-API-Key` 和 Bearer Header。
- SQLite 持久化；同一发送方、正文和消息类型在 60 秒设备接收时间漂移内按同一短信去重。
- 自动识别 4–8 位数字或字母数字验证码，以及 4–32 位字母数字文件提取码或解压密码；所有值均保留短信中的原始大小写。
- 自动把短信中第一个非空 `【…】` 签名提取为 `tag`，历史短信无需迁移即可返回标签。
- 根据受支持后台的 URL 精确识别小红书、快手、丁香、私域商城、微信小店和抖音商城。
- 标准 OAuth 2.0 Authorization Code + PKCE `S256`，由中央授权系统统一决定应用入口权限。
- BFF 服务端 Session：中央 access/refresh token 只保存在 SQLite，浏览器仅持有随机 opaque Cookie。
- 每次受保护访问执行短缓存 introspection；中央撤权、站点停用或服务不可用时 fail closed。
- 验证码点击复制，显示接收短信的 SIM 卡槽和手机号。
- 飞书验证码卡片可带平台标签，复制时需要登录。通知失败后按退避时间重试，每条最多尝试 10 次。
- 收件箱按类型和邮箱筛选，可在已加载的消息中搜索并继续翻页。阅读历史时，新消息提示不会打断当前阅读。
- Docker 非 root、只读根文件系统、最小权限运行。

## 架构

```text
Android / Outbox / SmsForwarder
        │ HTTPS + 写入 API Key
        ▼
Nginx / Caddy / Traefik
        │ 127.0.0.1:8000
        ▼
SMS Relay ──────► SQLite
    │
    ├───────────► IMAP/TLS（可选多邮箱接收）
    ├───────────► Central OAuth（网页登录、introspection、refresh、revoke）
    └───────────► Feishu Bot（可选群通知）
```

短信和验证码属于高敏感数据。请不要直接把应用端口暴露到公网，也不要提交 `.env`、SQLite 数据库、真实短信截图或生产反向代理配置。

## 快速开始

### 1. 准备配置

```bash
git clone https://github.com/Fortytwoo/sms-relay.git
cd sms-relay
if [ ! -e .env ] && [ ! -L .env ]; then
    (umask 077 && cp .env.example .env)
fi
```

Windows PowerShell 使用：

```powershell
if (-not (Test-Path -LiteralPath .env)) { Copy-Item -LiteralPath .env.example -Destination .env }
```

首次安装时，分别生成两个独立的 64 字符随机值，填入 `.env`：

```bash
uv run python -c "import secrets; print(secrets.token_hex(32))"
uv run python -c "import secrets; print(secrets.token_hex(32))"
```

已有安装请先核对现有配置，保留原密钥和已注册的回调地址。

| 变量 | 用途 |
| --- | --- |
| `SMS_RELAY_API_KEY` | Android 端写入 API 使用的 64 字符密钥 |
| `SMS_RELAY_READ_API_KEY` | 外部程序读取短信使用的独立 64 字符密钥 |
| `AUTH_ISSUER` | 中央认证 issuer，需与注册信息一致 |
| `AUTH_CLIENT_ID` | 已注册 public client；本项目为 `sms-relay-web` |
| `AUTH_AUDIENCE` | introspection 固定 audience；本项目为 `sms-relay-api` |
| `AUTH_SCOPES` | 必须具备的入口 scope；本项目为 `sms-relay:access` |
| `AUTH_REDIRECT_URI` | 已在中央注册的精确 HTTPS callback URI |
| `AUTH_POST_LOGOUT_REDIRECT_URI` | 已在中央注册的精确退出后 URI |
| `AUTH_BACKCHANNEL_IP` | 可选；跨云链路按SNI重置时使用的固定中央认证IP，仍严格校验公开IP SAN证书 |
| `FEISHU_APP_ID` / `FEISHU_APP_SECRET` | 可选；仅用于群机器人通知，不参与登录 |
| `FEISHU_CHAT_ID` | 可选；接收验证码通知的群 Chat ID |

### 2. 配置中央授权

按[中央认证接入](docs/AUTHENTICATION.md)核对客户端注册、授权和回调地址。先为正式用户或部门建立 grant，再为 `sms-relay-web` 启用动态授权策略。应用入口权限由中央 OAuth 决定。

`AUTH_BACKCHANNEL_IP` 默认留空。仅在现场确认域名链路异常且已验证指定 IP 的连通性和证书时使用该选项。浏览器授权地址和 issuer 保持原域名，服务端仍需校验公开 CA 和 IP SAN。

如需群通知，再在飞书开放平台启用机器人和发送群消息权限，把机器人加入目标群，并填写 `FEISHU_APP_ID`、`FEISHU_APP_SECRET` 和 `FEISHU_CHAT_ID`。这些凭据只用于消息推送，不参与网页登录，也不要提交到仓库。

### 3. 启动服务

Linux 上使用 rootful Docker 且未启用 UID 重映射时，容器以 `10001:10001` 写入 `./data`。从项目根目录执行以下命令，先创建私有目录或检查已有目录，再启动 Compose。需要 `sudo` 和 `setpriv`。

```bash
sudo sh -eu -c '
    test ! -L ./data
    if [ ! -e ./data ]; then
        mkdir -m 0700 -- ./data
        chown 10001:10001 -- ./data
    fi
    cd ./data
    exec setpriv --reuid=10001 --regid=10001 --clear-groups \
        sh -c "test -r . && test -w . && test -x ."
' && docker compose up -d --build
```

检查失败时先核对挂载路径、UID 映射和目录权限，保留现有数据和属主。Docker Desktop、rootless Docker 或启用用户命名空间的环境请按实际映射准备可写目录，随后运行 `docker compose up -d --build`。

升级前备份 SQLite、邮箱配置与原版本，并确认备份可恢复。已有数据库需允许容器用户读写数据库及 WAL 相关文件。首次启动会为历史短信补齐去重索引，数据量大时需预留磁盘和启动时间。

启动后检查服务进程。

```bash
docker compose ps
curl --fail http://127.0.0.1:8000/health
```

较旧的 Docker 环境可把 `docker compose` 替换为 `docker-compose`。默认只监听宿主机 `127.0.0.1:8000`，SQLite 数据保存在 `./data/sms-relay.db`。

预期健康响应：

```json
{"ok":true,"status":"healthy"}
```

### 4. 配置 HTTPS 反向代理

把 [nginx-location.conf](nginx-location.conf) 放进对应域名的 HTTPS `server` 块。示例假设 Nginx 直接接收客户端请求，公开路径是 `/sms-relay/`，并代理到本机的 `127.0.0.1:8000`。若还有前置代理，请先配置可信代理来源，保留浏览器访问的协议、主机和端口。示例关闭此路径的 Nginx 访问日志，避免记录 OAuth 参数、收件邮箱和平台 URL。

如果修改公开路径，请同时修改：

- Nginx location 前缀；
- `.env` 中的 `SMS_RELAY_COOKIE_PATH`；
- 中央注册表与 `.env` 中的 `AUTH_REDIRECT_URI`、`AUTH_POST_LOGOUT_REDIRECT_URI`。

应用只应通过 HTTPS 对外服务，因为浏览器会话 Cookie 带有 `Secure` 属性。

## 配置 SmsForwarder

在 SmsForwarder 中创建 Webhook 发送通道：

- 请求方式：`POST`
- URL：`https://relay.example.com/sms-relay/v1/messages`
- Header：`Content-Type: application/json`
- Header：`X-API-Key: <SMS_RELAY_API_KEY>`
- 成功响应关键字：`"ok":true`

请求正文模板：

```json
{
  "type": "sms",
  "from": "{{FROM}}",
  "content": "{{SMS}}",
  "received_at": "{{RECEIVE_TIME}}",
  "sim_info": "{{CARD_SLOT}}",
  "device_name": "android-phone",
  "app_version": "{{APP_VERSION}}"
}
```

手动配置时创建“转发全部短信”规则并选择该通道。若使用 `configure_smsforwarder.py` 更新兼容版本的 Room 数据库，请先停止 SmsForwarder，备份数据库和关联的 WAL 文件，并从受控环境传入 `SMS_RELAY_API_KEY`。脚本不会自动读取 `.env`。

```bash
uv run python configure_smsforwarder.py \
  /path/to/sms_forwarder.db \
  --webhook-url https://relay.example.com/sms-relay/v1/messages \
  --device-name android-phone
```

脚本按完整 Webhook URL 精确匹配通道。没有匹配时会创建通道和全部短信规则。若已有同名通道指向不同地址、多个通道匹配、通道被其他规则共用或已有自定义规则，脚本会停止。更换接收地址时，请先在 SmsForwarder 中核对并修改原通道。成功后密钥保存在数据库中，请妥善保护数据库及其副本。

### 可靠投递 Outbox

Android 8.0 及以上可使用 [SMS Reliable Outbox](android-outbox/README.md)。完成配置后，短信广播先写入私有 SQLite 队列。服务端返回 HTTP 2xx 且 JSON 的 `ok` 为布尔值 `true` 才确认成功。断网时保留队列，网络恢复后检查到期项。

两个转发器可并用。类型、发送方和正文完全相同，且设备接收时间可比较、相差不超过 60 秒时，重复请求复用原记录，不会再次安排通知。详见[写入幂等语义](docs/API.md#写入幂等语义)。

首次配置默认从当前收件箱建立起点。更换接收端会将待发项投递到新地址，请先核对目标和积压数量。升级需沿用原签名身份，测试签名包不能用于覆盖升级。构建、权限、设备状态及升级边界见 [Android 指南](android-outbox/README.md)。

## API

| 方法与路径 | 鉴权 | 说明 |
| --- | --- | --- |
| `GET /health` | 无 | 只返回存活状态，不返回短信数量 |
| `GET /v1/mailboxes` | 中央 OAuth 应用会话或只读 API Key | 查看邮箱同步状态，不返回凭据 |
| `GET /v1/mailboxes/config` | 中央 OAuth 应用会话 | 读取邮箱配置与状态，隐藏密码 |
| `POST /v1/mailboxes/config`、`PUT /v1/mailboxes/config/{id}`、`DELETE /v1/mailboxes/config/{id}` | 应用会话及同源 Origin | 新增、编辑和删除邮箱 |
| `POST /v1/mailboxes/config/{id}/test/receive`、`POST /v1/mailboxes/config/{id}/test/send` | 应用会话及同源 Origin | 测试收信或发信，发信测试会向该邮箱实际发送邮件 |
| `POST /v1/messages` | 写入 API Key | 接收一条短信或邮件 |
| `GET /v1/messages?limit=50&before_id=123` | 中央 OAuth 应用会话或只读 API Key | 按 ID 倒序分页读取历史消息；支持类型和邮箱筛选 |
| `GET /v1/messages?limit=50&after_id=123` | 中央 OAuth 应用会话或只读 API Key | 按 ID 正序获取游标之后的新消息；支持类型和邮箱筛选 |
| `GET /v1/messages/{id}/code` | 中央 OAuth 应用会话或只读 API Key | 复制页所需的验证码和来源摘要 |
| `GET /v1/platforms/identify?url=...` | 中央 OAuth 应用会话或只读 API Key | 根据页面 URL 返回标准平台 `tag` |
| `GET /auth/login` | 无 | 生成 state/PKCE 并跳转中央认证 |
| `GET /auth/callback` | OAuth state + issuer + transaction Cookie | 兑换中央 token 并创建 BFF Session |
| `GET /auth/session` | 中央 OAuth 应用会话 | introspection 后返回当前用户 |
| `POST /auth/logout` | 应用会话 | 先撤销中央 refresh grant，再清除应用 Session |

写入示例：

```bash
curl -X POST 'https://relay.example.com/sms-relay/v1/messages' \
  -H 'Content-Type: application/json' \
  -H 'X-API-Key: <64-character-secret>' \
  --data '{"type":"sms","from":"10086","content":"验证码：483921","sim_info":"SIM1_13800000000","device_name":"android-phone"}'
```

API Key 不支持 Query String，避免密钥进入浏览器历史和代理访问日志。

### 短信标签与平台识别

写入和读取短信时都会返回 `tag`、`sim_slot` 和 `sim_phone`。其中 `sim_phone`
是从 Android 上报的 SIM 信息中解析出的接收手机号。服务从短信正文中按顺序查找第一个非空的
`【…】`，去掉括号和首尾空白后作为标签。例如 `【小红书】验证码 483921` 的
`tag` 是 `小红书`；没有短信签名时返回空字符串。标签在读取时动态生成，因此
部署新版本后，已有历史短信也会立即带上 `tag`，不会改变正文或消息指纹。

页面 URL 可通过独立接口识别为相同口径的平台标签：

```bash
curl --get 'https://relay.example.com/sms-relay/v1/platforms/identify' \
  -H 'X-API-Key: <64-character-read-secret>' \
  --data-urlencode 'url=https://ark.xiaohongshu.com/app-order/order/query'
```

```json
{"ok":true,"recognized":true,"tag":"小红书"}
```

当前支持：

| 页面域名 | `tag` |
| --- | --- |
| `ark.xiaohongshu.com` | `小红书` |
| `s.kwaixiaodian.com` | `快手` |
| `zhaoshang.dxycare.com` | `丁香` |
| `portal.maiscrm.com` | `私域商城` |
| `store.weixin.qq.com` | `微信小店` |
| `fxg.jinritemai.com`、`doudian.douyinec.com` | `抖音商城` |

识别使用解析后的完整 hostname 精确匹配；相似域名不会命中。未知平台返回
`{"ok":true,"recognized":false,"tag":""}`。

### 增量获取新短信

客户端保存已成功处理的最后一个消息 ID，并通过 `after_id` 继续读取：

```bash
curl 'https://relay.example.com/sms-relay/v1/messages?after_id=123&limit=50' \
  -H 'X-API-Key: <64-character-read-secret>'
```

```json
{
  "ok": true,
  "count": 2,
  "messages": [
    {"id": 124, "sender": "10086", "content": "第一条新短信"},
    {"id": 125, "sender": "10086", "content": "第二条新短信"}
  ],
  "next_after_id": 125,
  "has_more": false
}
```

- 返回消息按 `id` 升序排列；`after_id=0` 可从最早消息开始读取。
- 只有整批消息处理成功后，才持久化 `next_after_id`；失败时使用原游标重试。
- `has_more=true` 时应立即使用新的游标读取下一页；否则可按业务需要轮询。
- 没有新短信时返回空数组，`next_after_id` 保持为请求中的 `after_id`。
- `after_id` 与 `before_id` 不能同时使用。

## 本地开发与测试

需要 Python 3.11+、[uv](https://docs.astral.sh/uv/)；前端语法检查还需要 Node.js。

```bash
uv run python -m unittest discover -s tests -v
node --check web/app.js
node --check web/copy.js
node --test tests/test_web_app.js
uv run python tests/check_linux_bootstrap.py
```

上述测试使用本地临时数据与外部服务替身。Android 主机测试和离线构建命令见 [Android 构建](android-outbox/README.md#构建)。Docker 构建仅包含服务端依赖的模块和静态资源，新增运行文件时请同步检查 `.dockerignore` 和 `Dockerfile`。

可选的浏览器集成检查需要本机已有 Playwright 和 Chromium。在该 Python 环境执行 `python tests/check_browser.py`，可加 `--output docs/qa/browser` 保存合成数据截图。检查使用随机回环端口、临时 SQLite 和认证、邮箱、剪贴板替身，覆盖登录、历史翻页、定时刷新、邮箱管理及复制回跳。

`check_linux_bootstrap.py` 默认只核对容器用户、挂载路径和启动命令。要验证实际文件权限，请先审阅本页的目录预检命令，再在一次性 Linux 环境以 root 运行 `python3 tests/check_linux_bootstrap.py --exercise`。该模式在临时目录执行预检，以 UID 10001 验证 SQLite WAL 写入，不启动 Compose。

项目结构：

```text
app.py                       HTTP API、BFF Session、SQLite 与飞书通知
mail_receiver.py             多邮箱 IMAP/TLS 接收、MIME 解析与持久游标
mailbox_config.py            邮箱配置存储与热更新
central_auth.py              中央 OAuth metadata、PKCE、token、introspection 与 revoke
web/                         无构建步骤的网页收件箱
tests/                       Python unittest 与 Node.js 交互回归
android-outbox/              Android 持久化 Outbox、构建脚本与 Magisk systemizer
configure_smsforwarder.py    SmsForwarder 数据库配置辅助脚本
compose.yaml                 本地安全默认的容器部署
nginx-location.conf          HTTPS 反向代理 location 示例
```

## 安全说明

- 为写入 Key 和只读 Key 使用两个独立、随机生成的 64 字符值。
- 登录入口权限只在中央授权系统配置；应用不得恢复本地 Union ID/Open ID 白名单形成双策略。
- 中央 token 只保存在服务端 SQLite，浏览器 Cookie 仅含随机句柄；中央不可用、撤权或 introspection inactive 时拒绝受保护访问。
- 仅通过 HTTPS 暴露服务，容器端口保持绑定在 loopback。
- 严格限制 `data/` 的宿主机文件权限；数据库同时包含短信与中央 token，并应制定保留、备份和删除策略。
- 发现凭据误提交时，删除文件并不足够，必须立即轮换对应凭据。

安全问题请参阅 [SECURITY.md](SECURITY.md)。

## License

[MIT](LICENSE)
