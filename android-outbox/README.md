# SMS Reliable Outbox

Android 8.0（API 26）及以上设备的短信投递组件，可与 `cn.ppps.forwarder` 共用一个接收端。

- 配置后，短信广播先进入应用私有 SQLite 队列。服务按游标补扫系统收件箱，每轮最多 100 条。应用重启或设备开机解锁后继续处理。
- 断网时保留队列。网络恢复后检查到期项，连续请求至少间隔 5 秒。请求失败按 30 秒、2 分钟、10 分钟、30 分钟、1 小时、6 小时退避。
- 仅 HTTP 2xx 且响应 JSON 中的 `ok` 为布尔值 `true` 才确认成功。发送方、正文、消息类型相同且接收时间差不超过 60 秒的请求，按[服务端去重规则](../docs/API.md)处理。
- 写入密钥由 Android Keystore 使用 AES-GCM 加密并绑定接收端。待发短信需要保留正文，确认后清空正文、发送方和 SIM 信息，已确认记录保留约 7 天。

## 构建

从仓库根目录运行，使用本地 JDK（已按 JDK 21 配置）、Android SDK Platform 34 和 Build Tools 36.0.0 自带的 D8。SDK 目录可由 `-AndroidSdk`、`ANDROID_HOME` 或 `ANDROID_SDK_ROOT` 指定。脚本运行退避测试、编译、打包和对齐检查，不连接设备。

```powershell
# 两种本地构建任选其一
.\android-outbox\build.ps1 -Unsigned
.\android-outbox\build.ps1 -TestSigning

# 可选的主机回归，使用合成短信和临时数据库
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
uv run --offline --no-project python -m unittest discover -s android-outbox/host-tests
```

产物保存在 `android-outbox/build/<模式>-<本次 ID>/dist/`，实际路径和 SHA-256 见脚本输出。未签名模式仅生成 `-unsigned.apk`。测试签名模式生成带 `-test` 后缀的 APK 和 Magisk ZIP，使用一次性签名，不能用于覆盖升级。主机投递协议测试需要 SDK Command-Line Tools 的 Gson，缺少时该组用例会跳过。

### 既有签名与升级

正式签名仅在受控环境执行 `.\android-outbox\build.ps1`。提供 `SMS_OUTBOX_STORE_PASSWORD`、`SMS_OUTBOX_KEY_PASSWORD` 和独立核准的证书指纹 `SMS_OUTBOX_CERT_SHA256`（64 位十六进制，可带冒号）。签名库默认使用 `android-outbox/signing/sms-reliable-outbox.jks`，别名为 `sms-reliable-outbox`，可用 `SMS_OUTBOX_KEYSTORE` 和 `SMS_OUTBOX_KEY_ALIAS` 指定现有身份。缺库或指纹不符时停止。旧版脚本曾包含固定口令，签名保管人应核查并轮换口令，保留原签名身份。

当前候选为 1.1.1（versionCode 5）。先核对包名和签名，再做同签名覆盖升级。数据库从 1 升到 2 时保留待发项和有效游标，清空已确认项的敏感字段。新记录按入队时区固定上报时间，旧待发项按升级时设备时区补齐，原时区无法还原。旧版无法直接使用新版数据库，升级前应准备受控回退副本。

## 设备权限

在设备的应用设置中找到 **SMS Reliable Outbox**，授予读取和接收短信权限。缺少短信权限时，可从提示通知打开应用设置。电话权限用于补充 SIM 信息，Android 13 及以上还需允许通知才能在通知栏查看状态。

普通 APK 可单独使用。可选的 Magisk 模块仅挂载 APK，权限和后台策略由设备管理，不会定时重新授权。升级后请核对旧模块和其他守护程序已停止强制授权，检查原有 AppOps 和电池策略。

短信权限被撤销时，相应的收件箱扫描或广播接收受限，已入队的短信仍可能投递。需要暂停全部转发时，请停用应用并确认其他转发器的状态。

## 配置

配置、状态和唤醒广播均要求调用方具有 `android.permission.DUMP`。仅在已授权、已解锁的目标设备上操作。下例使用测试域名，`$serial` 指定目标设备，`SMS_RELAY_API_KEY` 由受控环境提供。写入密钥必须是 64 位可见 ASCII 字符。ADB 参数可能出现在进程列表或调试记录中，勿将真实密钥写入脚本或日志。

```powershell
adb -s $serial shell am broadcast `
  -n com.fortytwoo.smsoutbox/.ConfigReceiver `
  -a com.fortytwoo.smsoutbox.CONFIGURE `
  --es endpoint 'https://api.example.com/sms-relay/v1/messages' `
  --es api_key $env:SMS_RELAY_API_KEY
```

- 首次配置默认以当前最新短信为基线。读取失败时取消配置，成功但为空时以快照时间为下限。旧安装只有凭据、缺失有效游标或存在来源不明的零游标时，默认重配可重建基线。
- 正常轮换密钥或接收端会保留已有有效游标。密钥密文、接收端和扫描边界在同一事务中保存。**切换接收端会将剩余待发项发给新接收端**，已发出的请求仍可能由原接收端确认。切换前先核对目标和积压数量。
- 仅在明确授权恢复历史短信时，添加 `--el bootstrap_after_id 515` 从指定 ID 之后开始。显式传入 `0` 会从头扫描，可能触发外部通知。负值无效。

## 状态

```powershell
adb -s $serial shell am broadcast `
  -n com.fortytwoo.smsoutbox/.ConfigReceiver `
  -a com.fortytwoo.smsoutbox.STATUS
```

`configured` 表示本地配置可以解密，`scan_ready` 表示还具备有效扫描边界。当前查询情况看 `scan_status`，无法取得的计数显示为 `-1`。当 `authorization_failed=true` 时，有待发请求收到 401 或 403。请核对写入密钥和目标地址。重新配置后，这些请求可按正常请求间隔再次投递，其他网络错误仍按原时间重试。

| 返回值 | 处理方式 |
| --- | --- |
| `invalid_https_endpoint` | 使用包含主机名的 HTTPS 地址，去除用户名、密码和片段标识。 |
| `invalid_api_key` | 核对写入密钥的长度，去除空白字符。 |
| `invalid_bootstrap_after_id` | 默认配置请省略此参数，指定恢复位置时传非负长整数。 |
| `permission_denied` / `sms_permission_denied` | 检查应用的短信权限，再查询状态或重新配置。 |
| `unavailable` / `inbox_unavailable` | 解锁设备并确认系统收件箱可用。 |
| `not_ready` / `key_storage_unavailable` | 检查密钥存储与配置，缺少扫描起点时重新执行默认配置。 |
| `configured_start_deferred` | 配置已保存。检查后台限制后，可用下方命令唤醒服务。 |
| `service_start_deferred` | 系统限制后台启动。检查后台策略并在允许启动后重试。 |

唤醒会尝试投递已到期的待发短信，操作前确认接收端。

```powershell
adb -s $serial shell am broadcast `
  -n com.fortytwoo.smsoutbox/.ConfigReceiver `
  -a com.fortytwoo.smsoutbox.KICK
```
