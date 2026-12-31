#!/usr/bin/env python3
"""按课程配置持续监控当天直播并自动签到（Linux/macOS 通用）。

配置 config.json：
{
  "courses": [
    {"name": "统计应用(研)", "enabled": true, "view": 5},
    {"name": "量子计算和通信(研)", "enabled": true, "view": 5}
  ],
  "pollSeconds": 30,
  "restartSeconds": 5
}
仅当当天直播清单中的课程处于起止时间内才启动。每次二维码提交后若课程未结束，
进程会继续监控后续点名；signHistoryId 由签到脚本持久化去重。
"""
from datetime import datetime
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from zoneinfo import ZoneInfo

from attendance_state import update_service

ROOT = Path(__file__).resolve().parent
CONFIG = Path(os.environ.get("ATTENDANCE_CONFIG", ROOT / "config.json"))
CLASSROOM = ROOT / "scripts/classroom.py"
MONITOR = ROOT / "课堂签到提醒.py"
LOG = ROOT / "attendance.log"
MAX_LOG_BYTES = 5 * 1024 * 1024
STOP = threading.Event()
CHILDREN = {}
ACTIVE_META = {}
CHILD_LOCK = threading.Lock()
LOG_LOCK = threading.Lock()
STATUS_LOCK = threading.Lock()
STATUS = {
    "running": True,
    "pid": os.getpid(),
    "startedAt": None,
    "updatedAt": None,
    "pollOk": None,
    "lastPollAt": None,
    "lastError": "",
    "enabledCourses": [],
    "activeMonitors": [],
    "lastEvent": None,
}


def now_iso():
    return datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")


def write_status(**updates):
    with STATUS_LOCK:
        STATUS.update(updates)
        STATUS["pid"] = os.getpid()
        STATUS["updatedAt"] = now_iso()
        with CHILD_LOCK:
            STATUS["activeMonitors"] = list(ACTIVE_META.values())
        update_service(**STATUS)


class HeartbeatCoalescer:
    """Keep the first/last waiting heartbeat and emit a cumulative summary every 60s."""

    def __init__(self, message="等待平台开播。", interval=60, clock=time.monotonic):
        self.message = message
        self.interval = interval
        self.clock = clock
        self.count = 0
        self.emitted_count = 0
        self.first_at = None
        self.last_at = None
        self.last_emit = None

    def event(self, final=False):
        return {"message": self.message, "count": self.count, "firstAt": self.first_at,
                "lastAt": self.last_at, "final": final}

    def add(self):
        now = self.clock()
        self.last_at = now_iso()
        if not self.count:
            self.count = self.emitted_count = 1
            self.first_at = self.last_at
            self.last_emit = now
            return self.event()
        self.count += 1
        if now - self.last_emit >= self.interval:
            self.emitted_count = self.count
            self.last_emit = now
            return self.event()
        return None

    def finish(self):
        event = self.event(final=True) if self.count > self.emitted_count else None
        self.count = self.emitted_count = 0
        self.first_at = self.last_at = self.last_emit = None
        return event


def trim_log_if_needed():
    try:
        if LOG.exists() and LOG.stat().st_size > MAX_LOG_BYTES:
            lines = LOG.read_text(encoding="utf-8", errors="ignore").splitlines()[-2000:]
            tmp = LOG.with_suffix(".log.tmp")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            tmp.replace(LOG)
    except OSError:
        pass


def log(event, **data):
    row = {"time": now_iso(), "event": event, **data}
    with LOG_LOCK:
        trim_log_if_needed()
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def load_config():
    data = json.loads(CONFIG.read_text(encoding="utf-8"))
    data.setdefault("pollSeconds", 30)
    data.setdefault("restartSeconds", 5)
    data.setdefault("earlySeconds", 600)
    data.setdefault("courses", [])
    return data


def live_lessons():
    env = os.environ.copy()
    env["SJTU_DATA_DIR"] = str(ROOT / "data")
    result = subprocess.run([sys.executable, "-B", str(CLASSROOM), "live"], capture_output=True, text=True, timeout=75, env=env)
    stdout = (result.stdout or "").strip()
    if not stdout:
        err = (result.stderr or "").strip()[:180] or f"exit={result.returncode}"
        raise RuntimeError(f"直播清单查询无输出：{err}")
    try:
        payload = json.loads(stdout)
    except ValueError as exc:
        raise RuntimeError(f"直播清单返回非 JSON：{stdout[:120]}") from exc
    if result.returncode or not payload.get("ok"):
        raise RuntimeError(payload.get("error") or "直播清单查询失败")
    return payload.get("lessons", [])


def active(lesson, now, enabled, early_seconds=600):
    if lesson.get("name") not in enabled or not lesson.get("liveEnabled"):
        return False
    start = datetime.fromisoformat(lesson["start"]).replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    end = datetime.fromisoformat(lesson["end"]).replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    return start.timestamp() - early_seconds <= now.timestamp() < end.timestamp()


def run_monitor(lesson, view, restart_seconds):
    key = str(lesson["videoId"])
    end = datetime.fromisoformat(lesson["end"]).replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    heartbeat = HeartbeatCoalescer()

    def flush_heartbeat():
        event = heartbeat.finish()
        if event:
            log("monitor_heartbeat", course=lesson["name"], videoId=key, **event)

    with CHILD_LOCK:
        ACTIVE_META[key] = {"course": lesson["name"], "videoId": key, "view": view, "startedAt": now_iso(), "endAt": end.isoformat(timespec="seconds")}
    write_status(lastEvent={"type": "monitor_started", "time": now_iso(), "course": lesson["name"], "videoId": key})
    log("monitor_started", course=lesson["name"], videoId=key)
    if os.environ.get("ATTENDANCE_FEISHU") == "1":
        try:
            subprocess.run([sys.executable, str(ROOT / "feishu_notify.py"), "monitor_started", "--course", lesson["name"], "--history", key,
                            "--reason", "自动签到监控已启动，检测到二维码后会继续提醒"], capture_output=True, text=True, timeout=40)
        except (OSError, subprocess.SubprocessError) as error:
            log("notification_error", course=lesson["name"], videoId=key, error=str(error)[:180])
    try:
        while not STOP.is_set() and datetime.now(end.tzinfo) < end:
            remaining = max(5, min(5400, int(end.timestamp() - time.time()) + 5))
            cmd = [sys.executable, str(MONITOR), "--video", key, "--seconds", str(remaining), "--view", str(view), "--quiet", "--auto-sign"]
            ffmpeg = os.environ.get("ATTENDANCE_FFMPEG")
            if ffmpeg:
                cmd += ["--ffmpeg", ffmpeg]
            child_env = os.environ.copy()
            child_env["ATTENDANCE_COURSE_NAME"] = str(lesson["name"])
            with CHILD_LOCK:
                CHILDREN[key] = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=child_env)
            proc = CHILDREN[key]
            try:
                for line in proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    if line == heartbeat.message:
                        event = heartbeat.add()
                        if event:
                            log("monitor_heartbeat", course=lesson["name"], videoId=key, **event)
                        continue
                    flush_heartbeat()
                    try:
                        data = json.loads(line)
                    except ValueError:
                        log("monitor_message", course=lesson["name"], videoId=key, message=line[:180])
                        continue
                    if "verified" in data:
                        metrics = data.get("metrics") or {}
                        log("sign_result", course=lesson["name"], videoId=key, operationId=data.get("operationId"),
                            status=data.get("status", "unknown"), submissionAccepted=data.get("submissionAccepted"),
                            verified=data["verified"], alreadyRecorded=data.get("alreadyRecorded", False), reason=data.get("reason", ""),
                            qrToRequestMs=metrics.get("qrToRequestMs"), qrToResponseMs=metrics.get("qrToResponseMs"),
                            signCallToRequestMs=metrics.get("signCallToRequestMs"), requestMs=metrics.get("requestMs"))
                        write_status(lastEvent={"type": "sign_result", "time": now_iso(), "course": lesson["name"], "videoId": key,
                                                "operationId": data.get("operationId"), "status": data.get("status", "unknown"),
                                                "verified": bool(data["verified"]), "alreadyRecorded": bool(data.get("alreadyRecorded", False)),
                                                "metrics": metrics})
            finally:
                proc.wait()
                flush_heartbeat()
            if not STOP.is_set() and datetime.now(end.tzinfo) < end:
                time.sleep(restart_seconds)
    except Exception as error:
        log("monitor_error", course=lesson["name"], videoId=key, error=str(error)[:240])
        write_status(lastError=str(error)[:200])
    finally:
        flush_heartbeat()
        with CHILD_LOCK:
            CHILDREN.pop(key, None)
            ACTIVE_META.pop(key, None)
        write_status(lastEvent={"type": "monitor_finished", "time": now_iso(), "course": lesson["name"], "videoId": key})
        log("monitor_finished", course=lesson["name"], videoId=key)


def stop_all(*_):
    STOP.set()
    with CHILD_LOCK:
        children = list(CHILDREN.values())
    for proc in children:
        if proc.poll() is None:
            proc.terminate()
    deadline = time.monotonic() + 5
    for proc in children:
        try:
            proc.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()


def main():
    signal.signal(signal.SIGTERM, stop_all)
    signal.signal(signal.SIGINT, stop_all)
    threads = {}
    config = {"pollSeconds": 30, "restartSeconds": 5, "earlySeconds": 600, "courses": []}
    write_status(running=True, startedAt=now_iso(), lastError="")
    log("daemon_started", config=str(CONFIG))
    while not STOP.is_set():
        try:
            config = load_config()
            enabled = {c["name"]: int(c.get("view", 5)) for c in config["courses"] if c.get("enabled")}
            now = datetime.now(ZoneInfo("Asia/Shanghai"))
            for lesson in live_lessons():
                key = str(lesson["videoId"])
                if key in threads or not active(lesson, now, enabled, int(config.get("earlySeconds", 600))):
                    continue
                thread = threading.Thread(target=run_monitor, args=(lesson, enabled[lesson["name"]], int(config["restartSeconds"])), daemon=True)
                threads[key] = thread
                thread.start()
            for key, thread in list(threads.items()):
                if not thread.is_alive():
                    threads.pop(key, None)
            write_status(running=True, pollOk=True, lastPollAt=now_iso(), lastError="", enabledCourses=sorted(enabled.keys()))
        except Exception as error:
            if STOP.is_set():
                break
            log("daemon_error", error=str(error)[:240])
            write_status(running=True, pollOk=False, lastPollAt=now_iso(), lastError=str(error)[:200])
        STOP.wait(int(config.get("pollSeconds", 30)))
    for thread in list(threads.values()):
        thread.join(timeout=8)
    write_status(running=False)
    log("daemon_stopped")


if __name__ == "__main__":
    try:
        main()
    finally:
        stop_all()
