# SJTU Classroom Attendance

面向上海交通大学课堂直播的自动签到服务：按指定课程与上课时间监控直播，识别官方二维码，完成 jAccount 登录、提交签到，并通过官方考勤记录回读确认结果。

> 仅供账号所有者在自己的课堂点名中使用。不会伪造考勤记录，也不会把 HTTP 200 或提交接口返回的 `NORMAL` 直接当作签到成功。

## 功能

- **课程监控**：按 `config.json` 中的课程名匹配当天直播清单，仅在课程起止时间内运行。
- **持续巡检**：二维码刷新后继续检查；一次点名完成后不退出整节课监控。
- **跨平台识码**：macOS 使用 Vision，Linux 使用 OpenCV `QRCodeDetector`。
- **验证码识别**：jAccount 验证码在本机通过 ddddocr 识别，失败时有限重试。
- **提交确认**：提交前读取考勤基线，提交后比较 `total`、`rollcallNum`、`state` 和 `updatedDate`。
- **幂等去重**：已回读确认的 `signHistoryId` 持久化保存，避免重复提交。
- **隐私保护**：支持 macOS 钥匙串或 Linux mode-600 凭据文件；令牌、Cookie 和 JWT 不写入日志。
- **服务运行**：提供 systemd user service 示例，支持开机启动和异常恢复。

## 工作流程

```text
当天直播清单
  → 匹配课程与上课时间
  → 抽取直播画面并识别官方二维码
  → jAccount 登录与验证码识别
  → 读取提交前考勤记录
  → 调用官方扫码签到接口
  → 再次读取考勤记录
  → 只有出现新增记录或对应状态变化才报告 verified=true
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

`verified=false` 可能表示提交未被接受，也可能只是考勤记录尚未更新；此时不会报告成功。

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
attendance.log
attendance-state.json
```

`.gitignore` 已排除真实配置、凭据、日志、去重状态、虚拟环境和课程数据，不应提交到 Git。

## 飞书提醒

服务支持四类私聊通知：开始监控、检测到二维码、签到并回读成功、提交或回读失败。每节课的启动提醒只发送一次，进程重启不重复发送。

准备：

1. 在 `~/.lark-cli/config.json` 的 `apps[0]` 中配置飞书应用 `appId` 和 `appSecret`。
2. 在 `~/.config/sjtu-campus/credentials/feishu-target` 写入接收人的 `open_id`。
3. 在服务环境中设置 `ATTENDANCE_FEISHU=1`。

每种通知按 `signHistoryId` 去重，状态保存在 `attendance-notify-state.json`。发送失败不会改变签到结果，也不会公开飞书令牌。

可用独立测试消息验证通道：

```bash
.venv/bin/python feishu_notify.py test --history test
```

## 测试

```bash
.venv/bin/python -m unittest discover -s . -v
```

测试覆盖：二维码校验、记录总数增加、记录或状态变化，以及“HTTP 200 但没有记录变化不算成功”。

## 许可证与来源

项目使用 **GPLv3**，见 [LICENSE](LICENSE)。校园接口来源、独立实现范围和研究边界见 [NOTICE.md](NOTICE.md)。

## 安全说明

- 只使用本人账号和教师主动发起的有效点名，不支持批量账号、伪造二维码或伪造考勤记录。
- 提交失败、记录未更新、接口结构变化都应视为未确认，而不是成功。
- 二维码 `rollCallToken`、Cookie、JWT 和学校原始响应不得写入公开报告或仓库。
- 服务器部署前应检查凭据文件权限、网络访问范围和日志中可能包含的个人信息。
