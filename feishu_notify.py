#!/usr/bin/env python3
"""Send deduplicated classroom attendance events to the owner's Feishu private chat."""
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get("ATTENDANCE_NOTIFY_STATE", ROOT / "attendance-notify-state.json"))
TITLES = {
    "monitor_started": "开始监控课程直播",
    "detected": "检测到签到二维码",
    "accepted": "接口已受理，考勤待核实",
    "success": "签到成功",
    "no_new": "未查到新增，考勤待核实",
    "query_failed": "考勤查询失败",
    "failure": "签到未完成",
}


def emit(ok, **data):
    print(json.dumps({"ok": ok, **data}, ensure_ascii=False))


def load_state():
    if not STATE.exists():
        return {"notified": []}
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except ValueError:
        return {"notified": []}


def notified(kind, history):
    data = load_state()
    return f"{kind}:{history}" in data.get("notified", [])


def save_notified(kind, history):
    data = load_state()
    values = set(data.get("notified", []))
    values.add(f"{kind}:{history}")
    data["notified"] = sorted(values)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    temporary.replace(STATE)


def send_text(text):
    target = (Path.home() / ".config" / "sjtu-campus" / "credentials" / "feishu-target").read_text().strip()
    cli = os.environ.get("LARK_CLI", str(Path.home() / ".local" / "bin" / "lark-cli"))
    env = os.environ.copy()
    local_bin = str(Path.home() / ".local" / "bin")
    if local_bin not in env.get("PATH", ""):
        env["PATH"] = f"{local_bin}:{env.get('PATH', '')}"
    result = subprocess.run([cli, "im", "+messages-send", "--as", "bot", "--user-id", target, "--text", text, "--format", "json"], capture_output=True, text=True, timeout=30, env=env)
    try:
        data = json.loads(result.stdout)
    except ValueError:
        raise RuntimeError("飞书 CLI 返回了无效结果")
    if result.returncode or not data.get("ok"):
        raise RuntimeError(f"飞书消息发送失败：{data.get('error') or data.get('msg') or result.returncode}")
    return data.get("data", {}).get("message_id")


def notify(kind, course, history, reason=""):
    if kind not in TITLES:
        raise ValueError("未知通知类型")
    if notified(kind, history):
        emit(True, alreadyNotified=True)
        return
    stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%m月%d日 %H:%M")
    lines = [f"【课堂签到】{TITLES[kind]}", f"课程：{course}", f"时间：{stamp}"]
    if kind == "detected":
        lines.append("正在自动登录并提交，稍后报告结果。")
    elif reason:
        lines.append(f"说明：{reason}")
    message_id = send_text("\n".join(lines))
    save_notified(kind, history)
    emit(True, messageId=message_id)


def test_message():
    stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%m月%d日 %H:%M")
    message_id = send_text(f"【校园助手】签到通知测试\n飞书提醒通道已连通。\n时间：{stamp}")
    emit(True, messageId=message_id)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=["monitor_started", "detected", "accepted", "success", "no_new", "query_failed", "failure", "test"])
    parser.add_argument("--course", default="课堂")
    parser.add_argument("--history", required=True)
    parser.add_argument("--reason", default="")
    args = parser.parse_args()
    try:
        if args.kind == "test":
            test_message()
        else:
            notify(args.kind, args.course, args.history, args.reason)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        emit(False, error=str(error))
        sys.exit(1)
