# SMS Relay 短信读取 API

## 服务地址

现已支持多个邮箱接码，配置与邮件投递见 [邮箱接入](EMAIL.md)。未配置邮箱时行为与原短信服务相同。

```text
https://api.midi.lizhijian.xyz/sms-relay
```

健康检查：

```http
GET /health
```

健康检查不需要鉴权，正常响应：

```json
{"ok":true,"status":"healthy"}
```

## 鉴权

短信读取接口使用独立的 64 字符只读 API Key。读写 Key 均为不含空白的可见 ASCII 字符，且彼此不同。生产环境 Key 不写入本公开文档，请通过安全渠道取得并保存到环境变量 `SMS_RELAY_READ_API_KEY`。

推荐请求头：

```http
X-API-Key: <SMS_RELAY_READ_API_KEY>
```

也支持 Bearer 鉴权：

```http
Authorization: Bearer <SMS_RELAY_READ_API_KEY>
```

API Key 不支持放入 URL Query String，避免凭据进入浏览器历史和代理访问日志。写入 Key 与只读 Key 权限隔离，写入 Key 不能调用短信读取接口。

## 增量获取新短信

```http
GET /v1/messages?after_id=0&limit=50
```

```bash
export SMS_RELAY_READ_API_KEY='<64-character-read-key>'

curl 'https://api.midi.lizhijian.xyz/sms-relay/v1/messages?after_id=0&limit=50' \
  -H "X-API-Key: ${SMS_RELAY_READ_API_KEY}"
```

参数：

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `after_id` | integer | 否 | 返回 `id` 大于该值的短信；首次增量读取使用 `0` |
| `limit` | integer | 否 | 每页数量，范围 `1-200`，默认 `50` |
| `message_type` | string | 否 | `sms` 或 `email`；不传返回所有消息 |
| `recipient` | string | 否 | 按完整接收邮箱精确筛选。域名统一小写，@ 前保留大小写。地址中的 `+` 需编码为 `%2B` |

增量响应按 `id` 升序排列：

```json
{
  "ok": true,
  "count": 1,
  "messages": [
    {
      "id": 124,
      "received_at": "2026-08-11T03:30:00+00:00",
      "message_type": "sms",
      "sender": "10690000",
      "content": "【小红书】您的验证码是 483921",
      "tag": "小红书",
      "source_received_at": "2026-08-11T11:29:58+08:00",
      "sim_info": "SIM1_13800000000",
      "device_name": "android-phone",
      "app_version": "3.3.1",
      "message_key": "...",
      "lark_push_status": "sent",
      "lark_push_attempts": 1,
      "lark_pushed_at": "2026-08-11T03:30:01+00:00",
      "verification_code": "483921",
      "sim_slot": "SIM1",
      "sim_phone": "13800000000"
    }
  ],
  "next_after_id": 124,
  "has_more": false
}
```

客户端游标规则：

1. 首次请求使用 `after_id=0`。
2. 整批短信处理成功后，持久化 `next_after_id`。
3. 下一次请求将已保存的值作为 `after_id`。
4. `has_more=true` 时立即继续读取下一页。
5. 没有新短信时返回空数组，`next_after_id` 保持为请求中的 `after_id`。

## 获取最近短信与历史翻页

飞书验证码卡片的安全复制页使用 `GET /v1/messages/<id>/code`，沿用本节同一只读 Key 或中央 OAuth 会话鉴权。消息不存在返回 `404`，未识别到唯一验证码时 `verification_code` 为空。详情见 [邮件验证码与卡片](EMAIL.md#邮件验证码与飞书卡片)。

复制页路径中的 `id` 为 1 至 18 位正整数。该接口通常返回数值型 ID，超过 JavaScript 安全整数上限 `9007199254740991` 时返回十进制字符串。复制页只展示与请求 ID 一致的响应。

不传 `after_id` 时，按 `id` 倒序返回最近短信：

```bash
curl 'https://api.midi.lizhijian.xyz/sms-relay/v1/messages?limit=20' \
  -H "X-API-Key: ${SMS_RELAY_READ_API_KEY}"
```

继续向更早记录翻页：

```bash
curl 'https://api.midi.lizhijian.xyz/sms-relay/v1/messages?before_id=100&limit=20' \
  -H "X-API-Key: ${SMS_RELAY_READ_API_KEY}"
```

`before_id` 与 `after_id` 不能同时使用，取值范围为 `0` 到 `9223372036854775807`。同一查询参数只传一次。普通历史查询的响应只包含 `ok`、`count` 和 `messages`，不包含增量游标字段。

## 短信字段

| 字段 | 说明 |
| --- | --- |
| `id` | 单调递增的短信 ID，可作为增量游标 |
| `received_at` | 服务端接收时间 |
| `message_type` | 消息类型，短信通常为 `sms` |
| `recipient` | 邮件的接收邮箱；短信为空 |
| `subject` | 邮件主题；短信为空，邮件主题也参与验证码和标签识别 |
| `source_message_id` | 邮件来源唯一标识；短信为空 |
| `sender` | 短信发送方号码或签名 |
| `content` | 短信正文 |
| `tag` | 短信正文中第一个非空 `【…】` 的内容；没有签名时为空字符串 |
| `source_received_at` | Android 上报的接收时间；内置邮件接入为邮件 Date 头，缺失或无效时为空 |
| `sim_info` | Android 端原始 SIM 信息 |
| `device_name` | 上报设备名称 |
| `app_version` | 上报应用版本 |
| `message_key` | 用于去重的消息指纹 |
| `verification_code` | 自动识别的验证码、文件提取码或解压密码，保留短信原始大小写；未识别时为空字符串 |
| `sim_slot` | 自动解析的卡槽，如 `SIM1`、`SIM2` |
| `sim_phone` | 自动解析的接收手机号 |
| `lark_push_status` | 飞书推送状态 |
| `lark_push_attempts` | 飞书推送尝试次数 |
| `lark_pushed_at` | 飞书推送成功时间 |

`POST /v1/messages` 的成功响应同样包含 `tag`、`sim_slot` 和 `sim_phone`，调用方
不需要再次读取列表即可获得本次短信的平台标签和接收手机号：

```json
{
  "ok": true,
  "id": 124,
  "duplicate": false,
  "message_key": "...",
  "tag": "小红书",
  "sim_slot": "SIM1",
  "sim_phone": "13800000000",
  "lark_push_status": "sent"
}
```

### 写入幂等语义

`POST /v1/messages` 接受 UTF-8 JSON 对象。整个请求体最多 64 KiB，正文最多 32768 个字符。拒绝重复字段、非有限数值和无效 Unicode。短信正文不得全为空白，发送方、正文及原始接收时间的首尾空白会保存。短信有多个不同验证码时不自动选取，重复出现的同一码仍可提取。文件提取码和解压密码优先。

以下 60 秒时间漂移规则只用于原短信等非邮件消息。`email` 要求 `recipient` 和 `source_message_id`，两者共同确定投递身份；不同邮箱或不同邮件标识独立保存，同一标识重试不会再次通知飞书。接口字段和完整语义见 [邮箱接入](EMAIL.md)。

同一短信由原 SmsForwarder 与可靠投递 Outbox 重复提交时，只保留一条记录。服务端按以下字段判断投递身份：

- `message_type`
- `sender`
- `content`
- `source_received_at`（可解析时间相差不超过 60 秒时视为同一接收时间）

`message_type`、`sender` 和 `content` 必须逐字一致；只有设备接收时间允许上述小幅漂移。时间为空、格式不可解析或一个带时区而另一个不带时区时，仅逐字相同才会去重。`sim_info`、`device_name` 和 `app_version` 属于投递客户端元数据，不参与重复判断。重复请求返回已有消息的 `id`、`message_key`、`duplicate=true` 和当前 `lark_push_status`，不会再次推送飞书。验证码、文件提取码及解压密码的正文和大小写均逐字保留。

首次升级会在一个事务内分批补齐旧记录的去重索引。已保存的 `message_key`、ID、通知状态和原始内容不变。此前版本已经去掉的首尾空白无法还原。如果重发旧版保存前带有首尾空白的原文，可能产生新记录。

### 通知与重试

有唯一可用码且已配置群通知时，新消息进入 `pending`。失败后从 60 秒开始逐次延长等待时间，最长 1 小时，含首次发送累计最多 10 次。重试时间随记录持久化，新消息不会使旧记录提前重试。每批最多 10 条，积压时给首次发送预留 8 个名额，给到期重试预留 2 个，空余名额可以互用。若外部已接收但本地写回失败，重试沿用原 UUID，最终去重仍取决于飞书服务。

## 平台 URL 识别

客户端可把当前页面 URL 交给服务端，获得与短信 `tag` 相同口径的平台名称：

```http
GET /v1/platforms/identify?url=<URL 编码后的页面地址>
```

```bash
curl --get 'https://api.midi.lizhijian.xyz/sms-relay/v1/platforms/identify' \
  -H "X-API-Key: ${SMS_RELAY_READ_API_KEY}" \
  --data-urlencode 'url=https://ark.xiaohongshu.com/app-order/order/query'
```

识别成功：

```json
{"ok":true,"recognized":true,"tag":"小红书"}
```

当前支持的完整 hostname 与标准 `tag`：

| hostname | `tag` |
| --- | --- |
| `ark.xiaohongshu.com` | `小红书` |
| `s.kwaixiaodian.com` | `快手` |
| `zhaoshang.dxycare.com` | `丁香` |
| `portal.maiscrm.com` | `私域商城` |
| `store.weixin.qq.com` | `微信小店` |
| `fxg.jinritemai.com`、`doudian.douyinec.com` | `抖音商城` |

未知地址返回 `{"ok":true,"recognized":false,"tag":""}`。识别按 URL 解析后的
完整 hostname 精确匹配，相似域名不会命中。缺少 `url` 时返回 `400`。

## 状态码

| HTTP 状态码 | 响应示例 | 说明 |
| --- | --- | --- |
| `200` | `{"ok":true,...}` | 请求成功 |
| `400` | `{"ok":false,"error":"invalid_query"}` | 参数格式错误，或同时传入 `before_id` 和 `after_id` |
| `401` | `{"ok":false,"error":"unauthorized"}` | API Key 缺失、错误或权限不匹配 |
| `403` | `{"ok":false,"error":"invalid_origin"}` | 配置操作或退出登录的请求来源不符合要求 |
| `404` | `{"ok":false,"error":"not_found"}` | 接口路径不存在 |
| `413` | `{"ok":false,"error":"invalid_body_size"}` | 请求体为空或超过上限 |
| `415` | `{"ok":false,"error":"content_type_must_be_application_json"}` | 写入接口要求 JSON |
| `503` | `{"ok":false,"error":"storage_unavailable"}` | 存储暂不可用，请保留原消息身份稍后重试 |

## PowerShell 示例

```powershell
$headers = @{ 'X-API-Key' = $env:SMS_RELAY_READ_API_KEY }
$uri = 'https://api.midi.lizhijian.xyz/sms-relay/v1/messages?after_id=0&limit=50'
$result = Invoke-RestMethod -Method Get -Uri $uri -Headers $headers
$result.messages
```
