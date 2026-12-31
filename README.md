# SJTU Classroom Attendance

面向上海交通大学课堂直播的自动签到服务：按指定课程与上课时间监控直播，识别官方二维码，完成 jAccount 登录、提交签到，并通过官方考勤记录回读确认结果。

> 仅供账号所有者在自己的课堂点名中使用。不会伪造考勤记录，也不会把 HTTP 200 或提交接口返回的 `NORMAL` 直接当作签到成功。

## 功能

- **课程监控**：按 `config.json` 中的课程名匹配当天直播清单，仅在课程起止时间内运行。
- **持续巡检**：二维码刷新后继续检查；一次点名完成后不退出整节课监控。
- **跨平台识码**：macOS 使用 Vision，Linux 使用 OpenCV `QRCodeDetector`。
- **验证码识别**：jAccount 验证码在本机通过 ddddocr 识别，失败时有限重试。
- **低延迟提交**：监控启动时预热登录态与 OCR，进程内复用客户端和身份缓存；检测通知异步发送，不阻塞签到请求。
- **快速识码**：默认每秒抽取 8 帧，检测循环最短休眠 0.1 秒；明确未受理后的重试冷却为 1 秒。
- **有界调度**：一个固定工作线程处理最多 4 个不同点名活动，不按二维码帧数创建线程；同一活动只保留最新 token。
- **超时重试**：提交阶段超时按用户选择立即使用最新 token 重试，最多 5 次，每次尝试单独记录。
- **后台回读**：受理后立即进行第一次回读，再按退避时间调度；识别线程继续监控后续点名。
- **提交确认**：提交前读取考勤基线；同次点名已有官方记录时直接报告“已有记录”，不重复提交。
- **受理先行**：接口受理后立即展示“考勤待核实”，再回读并更新最终状态；HTTP 200 本身不算签到成功。
- **幂等去重**：已回读确认或已受理待核实的 `signHistoryId` 不会被自动重复提交；待核实集合会从 `status.json` 恢复，服务重启后仍然生效。
- **操作追踪**：每次操作使用独立流水号，关联受理、回读和通知；服务健康与考勤状态分开保存。
- **隐私保护**：支持 macOS 钥匙串或 Linux mode-600 凭据文件；令牌、Cookie 和 JWT 不写入日志。
- **服务运行**：提供 systemd user service 示例，支持开机启动和异常恢复。

## 工作流程

```text
当天直播清单
  → 匹配课程与上课时间，提前预热登录态与 OCR
  → 识别线程按 signHistoryId 写入有界任务表
  → 同一活动排队期间仅保留最新 token，不新增线程
  → 固定工作线程复用登录态并提交（超时立即重试）
  → 先记录并通知“接口已受理，考勤待核实”
  → 工作线程立即回读，之后按退避时间继续查询
  → 识别线程持续监控新二维码
  → 更新为确认新增／已有记录／未新增／查询失败
```

## 环境要求

- Python 3.10 或更高版本
- macOS（Vision 识别）或 Linux（OpenCV 识别）
- 可访问 `mlearning.sjtu.edu.cn`、`jaccount.sjtu.edu.cn` 和 Canvas 的网络
- 本人的 jAccount 与 Canvas 授权

安装依赖：

```bash
./install.sh
```

也可以手动安装：

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## 配置凭据

### jAccount

在本机运行：

```bash
.venv/bin/python classroom_attendance.py configure
```

macOS 使用隐藏输入弹窗；Linux/SSH 使用终端隐藏输入。凭据只保存在：

- macOS：钥匙串服务 `kimi-sjtu-campus`
- Linux：`~/.config/sjtu-campus/credentials/jaccount-*`，文件权限 600

验证登录和身份，不提交签到：

```bash
.venv/bin/python classroom_attendance.py login
```

### Canvas Token

直播接口从以下位置读取 Token：

```text
~/.config/sjtu-campus/credentials/canvas-token
```

将文件权限设为 600。不要把 Token 写入 `config.json`、命令行或 Git 仓库。

## 指定监控课程

```bash
cp config.example.json config.json
```

编辑 `config.json`：

```json
{
  "pollSeconds": 30,
  "restartSeconds": 5,
  "earlySeconds": 600,
  "courses": [
    {"name": "课程A(研)", "enabled": true, "view": 5},
    {"name": "课程B(研)", "enabled": false, "view": 5}
  ]
}
```

- `name` 必须与当天直播清单中的课程名完全一致。
- `enabled: true` 才会监控。
- `view` 为机位编号，默认课件机位 5。
- `pollSeconds` 是直播清单检查间隔。
- `restartSeconds` 是单次识别进程结束后的重启间隔。
- `earlySeconds` 是课程开始前提前进入监控的秒数，默认 600 秒（10 分钟）；直播流未开放时仅等待，不提交签到。
- 直播默认每秒抽取 8 帧，可在服务环境中设置 `ATTENDANCE_FRAME_FPS` 调整；提高帧率会增加 CPU 与识码开销。
- 不需要手工填写节次 ID，服务会从直播清单自动获取。

启动守护进程：

```bash
.venv/bin/python attendance_daemon.py
```

## 单次签到与只读查询

只预览二维码，不提交：

```bash
.venv/bin/python classroom_attendance.py sign --url 'https://mlearning.sjtu.edu.cn/lms/mobile2/forscan/?courseCode=...'
```

提交并回读确认：

```bash
.venv/bin/python classroom_attendance.py sign --yes --url 'https://mlearning.sjtu.edu.cn/lms/mobile2/forscan/?courseCode=...'
```

也可以通过标准输入传递二维码，避免令牌进入进程参数：

```bash
printf '%s' '{"url":"https://mlearning.sjtu.edu.cn/lms/mobile2/forscan/?courseCode=..."}' | \
  .venv/bin/python classroom_attendance.py sign --yes
```

查询本人签到记录（只读）：

```bash
.venv/bin/python classroom_attendance.py records --course <courseCode>
```

最终 `status` 的含义：

| 状态 | 含义 |
|---|---|
| `accepted` | 接口已受理，正在等待官方考勤回读；不是最终成功。 |
| `confirmed_new` | 回读到新增记录或对应状态变化。 |
| `already_recorded` | 提交前已有同次点名记录，或服务端明确提示已签到。 |
| `no_new` | 查询成功但暂未发现新增；仍需在官方页面核实，不等于缺勤。 |
| `query_failed` | 回读接口失败，与“查询成功但未新增”分开处理。 |
| `rejected` | 登录或提交未被接受，未获得受理确认。 |
| `timeout` | 提交阶段发生超时；会立即使用最新 token 重试，达到上限后保留该状态。 |
| `queue_full` | 不同点名活动超过有界队列上限，需要人工核对。 |

`verified=true` 只用于已有记录或确认新增。已受理但结果为 `no_new`／`query_failed` 时，监控不会自动重复提交同一二维码。提交超时可能意味着服务器已经处理请求，因此直接重试可能产生重复请求；每次尝试都会记录，最终结果仍只由官方考勤确认。

## 截图或直播监控

默认自动签到：

```bash
.venv/bin/python 课堂签到提醒.py --video <今日节次ID> --seconds 900 --quiet
```

只提醒、不提交：

```bash
.venv/bin/python 课堂签到提醒.py --video <今日节次ID> --no-auto-sign
```

离线截图检查：

```bash
.venv/bin/python 课堂签到提醒.py --image screenshot.png
```

等待新截图：

```bash
.venv/bin/python 课堂签到提醒.py --watch-image screenshot.png --seconds 600
```

## 安装为 systemd 用户服务

```bash
cp campus-attendance.service.example ~/.config/systemd/user/campus-attendance.service
```

把文件中的 `/home/USER` 全部替换成实际 home 路径，例如 `/home/ubuntu`，然后执行：

```bash
systemctl --user daemon-reload
systemctl --user enable --now campus-attendance.service
loginctl enable-linger "$USER"
```

检查状态：

```bash
systemctl --user status campus-attendance.service
```

日志与状态：

```text
attendance.log          # 监控生命周期、异常与合并后的等待心跳
operations.jsonl        # 每次受理与最终结果的独立事件，使用 operationId 关联
status.json             # service 服务健康 + 最近 50 次 operations，eventSeq 递增
attendance-state.json   # 已回读确认的 signHistoryId
```

等待平台开播的心跳首次记录一次，之后每 60 秒最多写一次累计汇总，并保留首次、末次时间和次数。签到提交、异常与核验结果不合并。状态文件使用跨进程锁和原子替换；迟到的 `accepted` 事件不能覆盖最终确认结果。

结果中的 `metrics` 使用毫秒。提交关键路径指标为：`qrToRequestMs`（首次识码至请求发出）、`qrToResponseMs`（首次识码至收到响应）、`signCallToRequestMs`（进入提交逻辑至请求发出）和 `requestMs`（请求网络耗时）。展示与核验指标为：`responseToDisplayMs`、`verificationMs`、`logWriteMs` 和 `finalDisplayMs`。时间戳包含北京时间偏移；同进程耗时使用单调时钟测量。受理后的回读耗时不能用于推断二维码何时过期。

`.gitignore` 已排除真实配置、凭据、日志、操作流水、去重状态、虚拟环境和课程数据，不应提交到 Git。

## 飞书提醒

私聊通知覆盖：开始监控、检测到二维码、接口已受理、确认成功、未新增待核实、查询失败和提交未接受。每节课的启动提醒只发送一次，进程重启不重复发送。

准备：

1. 在 `~/.lark-cli/config.json` 的 `apps[0]` 中配置飞书应用 `appId` 和 `appSecret`。
2. 在 `~/.config/sjtu-campus/credentials/feishu-target` 写入接收人的 `open_id`。
3. 在服务环境中设置 `ATTENDANCE_FEISHU=1`。

每类通知按“通知类型 + `signHistoryId`”去重，状态保存在 `attendance-notify-state.json`。发送失败不会改变签到结果，也不会公开飞书令牌。

可用独立测试消息验证通道：

```bash
.venv/bin/python feishu_notify.py test --history test
```

## 测试

```bash
.venv/bin/python -m unittest discover -s . -v
```

测试使用脱敏离线样本，覆盖二维码校验、确认新增、手动签到已存在、未新增、查询失败、操作重放、乱序事件、服务状态隔离、心跳合并、热登录态跳过认证、持久客户端复用、OCR 预热、异步通知和二维码耗时指标。工作线程测试使用真实回放测得的 60 代 token 时间点，验证同次点名去重、最新 token 替换、有界队列、固定线程、超时立即重试、回读超时不再提交，以及第二次点名不被第一次回读窗口阻塞；不会访问学校接口或伪造真实考勤。

## 许可证与来源

项目使用 **GPLv3**，见 [LICENSE](LICENSE)。校园接口来源、独立实现范围和研究边界见 [NOTICE.md](NOTICE.md)。

## 安全说明

- 只使用本人账号和教师主动发起的有效点名，不支持批量账号、伪造二维码或伪造考勤记录。
- 提交失败、记录未更新、接口结构变化都应视为未确认，而不是成功。
- 二维码 `rollCallToken`、Cookie、JWT 和学校原始响应不得写入公开报告或仓库。
- 服务器部署前应检查凭据文件权限、网络访问范围和日志中可能包含的个人信息。
