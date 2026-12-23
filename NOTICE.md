# 许可与来源说明

本项目整体采用 **GNU General Public License v3.0（GPLv3）**。

## 校园直播接口

`scripts/classroom.py` 与 `scripts/common.py` 来自用户本机的 `sjtu-campus` 插件，原项目附带 GPLv3。仓库保留了相应许可证，并对凭据读取方式做了跨平台修改，使其支持 Linux 上 mode-600 的本地凭据文件。

## 独立实现

- `classroom_attendance.py` 采用独立的 `AttendanceClient` 类结构，实现 jAccount 登录、验证码识别、签到提交与考勤回读确认。
- `attendance_daemon.py` 负责按课程时间表启动、停止和恢复监控。
- `课堂签到提醒.py` 在 macOS 上使用 Vision，在其他系统上使用 OpenCV 的 `QRCodeDetector`。
- 公开仓库中的 `Castilane/surveillance`、`404MaximWang/sjtu-canvas-cli`、`yingyx/sjtu-bridge` 和 `PlasmaPerfuma/auto-checkin` 仅用于接口行为研究，不直接复制其源代码。特别地，`sign/records` 回读确认、凭据排除、跨平台二维码识别与持久化去重均在本项目中单独实现。

## 安全边界

- 仅供账号所有者在自己的课堂点名中使用，不提供伪造考勤、批量签到或绕过账号权限的功能。
- 不把 HTTP 200 或提交接口的 `NORMAL` 视为最终成功；必须回读到新增考勤记录、总数增加或对应状态变化。
- 仓库不包含任何真实凭据、Cookie、JWT、个人课程配置、学生名单或签到历史。
