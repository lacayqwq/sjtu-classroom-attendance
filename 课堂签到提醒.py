#!/usr/bin/env python3
"""macOS 交大课堂签到。默认识别二维码后自动登录、提交并回读考勤；--no-auto-sign 时仅提醒。

离线检查截图：python3 课堂签到提醒.py --image 截图.jpg
课前等候本地截图：python3 课堂签到提醒.py --watch-image 签到截图.png --seconds 600
直播监控：python3 课堂签到提醒.py --video 今日节次ID
默认监控 15 分钟，可用 --seconds 3600 修改；--view 指定机位（默认课件机位 5）。
依赖本机校园助手、Swift/Vision，以及 ffmpeg（可用 --ffmpeg 指定）。
"""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

CLASSROOM = Path(os.environ.get("SJTU_CLASSROOM_SCRIPT", str(Path(__file__).resolve().parent / "scripts" / "classroom.py")))
SWIFT = """
import Foundation
import Vision

@main
struct Detector {
    static func main() throws {
        let bytes = FileHandle.standardInput.readDataToEndOfFile()
        let request = VNDetectBarcodesRequest()
        request.symbologies = [.qr]
        try VNImageRequestHandler(data: bytes).perform([request])
        var payload = ""
        let found = (request.results ?? []).contains { code in
            guard let text = code.payloadStringValue, let u = URLComponents(string: text),
                  u.scheme == "https", u.host?.lowercased() == "mlearning.sjtu.edu.cn",
                  u.path.split(separator: "/").last == "forscan" else { return false }
            let matched = u.queryItems?.contains { $0.name == "rollCallToken" && !($0.value ?? "").isEmpty } == true
            if matched { payload = text }
            return matched
        }
        print(found ? payload : "none")
    }
}
"""

def detector(tmp):
    if sys.platform != "darwin":
        import cv2
        return cv2.QRCodeDetector()
    source, binary = tmp / "Detector.swift", tmp / "detector"
    source.write_text(SWIFT)
    subprocess.run(["/usr/bin/swiftc", "-parse-as-library", str(source), "-o", str(binary)], check=True)
    return binary

def _match_forscan(payload):
    if not isinstance(payload, str):
        return ""
    payload = payload.strip()
    if not payload or payload == "none":
        return ""
    from urllib.parse import parse_qs, urlparse
    parsed = urlparse(payload)
    query = parse_qs(parsed.query)
    token = (query.get("rollCallToken") or [""])[0]
    history = (query.get("signHistoryId") or [""])[0]
    course = (query.get("courseCode") or [""])[0]
    if (
        parsed.scheme == "https"
        and parsed.hostname == "mlearning.sjtu.edu.cn"
        and parsed.path.rstrip("/").endswith("/forscan")
        and token
        and history
        and course.isdigit()
    ):
        return payload
    return ""

def matches(binary, frame):
    if not frame:
        return ""
    if not isinstance(binary, Path):
        import cv2
        import numpy as np
        image = cv2.imdecode(np.frombuffer(frame, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            return ""
        candidates = []
        try:
            ok, decoded_info, _, _ = binary.detectAndDecodeMulti(image)
            if ok and decoded_info is not None:
                candidates.extend(x for x in decoded_info if isinstance(x, str) and x)
        except Exception:
            pass
        if not candidates:
            try:
                detected = binary.detectAndDecode(image)
                if isinstance(detected, tuple) and detected:
                    first = detected[0]
                    if isinstance(first, str) and first:
                        candidates.append(first)
                    elif len(detected) >= 2 and isinstance(detected[1], str) and detected[1]:
                        candidates.append(detected[1])
            except Exception:
                pass
        for item in candidates:
            matched = _match_forscan(item)
            if matched:
                return matched
        return ""
    result = subprocess.run([str(binary)], input=frame, capture_output=True, timeout=15)
    if result.returncode:
        raise RuntimeError("本机 Vision 未能分析画面。")
    return _match_forscan(result.stdout.decode("utf-8", "ignore"))

def detection_time():
    return datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")

def notify(title, message):
    if not Path("/usr/bin/osascript").exists():
        return
    safe_title = title.replace('"', "'")
    safe_message = message.replace('"', "'")
    subprocess.run(["/usr/bin/osascript", "-e", f'display notification "{safe_message}" with title "{safe_title}"'], check=True)

def _extract_history_id(payload):
    from urllib.parse import parse_qs, urlparse
    return (parse_qs(urlparse(payload).query).get("signHistoryId") or [""])[0]

def _load_verified_histories():
    path = Path(os.environ.get("ATTENDANCE_STATE_FILE", str(Path(__file__).with_name("attendance-state.json"))))
    if not path.exists():
        return set()
    try:
        return set(json.loads(path.read_text(encoding="utf-8")).get("verifiedHistoryIds", []))
    except (OSError, ValueError):
        return set()


def _load_pending_histories():
    """Keep accepted but unverified roll calls idempotent across monitor restarts."""
    path = Path(os.environ.get("ATTENDANCE_STATUS_FILE", str(Path(__file__).with_name("status.json"))))
    try:
        operations = json.loads(path.read_text(encoding="utf-8")).get("operations", [])
    except (OSError, ValueError):
        return set()
    return {str(item["signHistoryId"]) for item in operations
            if item.get("signHistoryId") and item.get("submissionAccepted")
            and item.get("status") in {"accepted", "no_new", "query_failed"}}

_SIGNER = None


def signer():
    """Reuse the authenticated session and OCR model inside this monitor process."""
    global _SIGNER
    if _SIGNER is None:
        from classroom_attendance import AttendanceClient
        _SIGNER = AttendanceClient.create()
    return _SIGNER


def warm_signer():
    return signer().warm()


def auto_sign(payload, detected_at=None, detected_monotonic=None):
    try:
        data = signer().submit(payload, detected_at=detected_at, detected_monotonic=detected_monotonic)
    except Exception as error:
        # Do not stop frame monitoring or include a QR-bearing request URL in logs.
        return {"verified": False, "status": "error", "reason": f"签到执行异常（{type(error).__name__}），请查看服务日志"}
    data.setdefault("verified", False)
    data.setdefault("reason", "未完成考勤回读确认")
    return data

def watch_image(path, seconds, binary, auto=False):
    """Only check new or changed images, so a stale image cannot produce today's event."""
    def version():
        try:
            s = path.stat()
        except FileNotFoundError:
            return None
        return (s.st_ino, s.st_size, s.st_mtime_ns)

    previous = version()
    deadline = time.monotonic() + seconds
    checked = 0
    print(f"{detection_time()} 等待新的本地截图：{path}", flush=True)
    while time.monotonic() < deadline:
        current = version()
        if current and current != previous and current[1]:
            time.sleep(0.3)
            if version() != current:
                continue
            try:
                frame = path.read_bytes()
            except FileNotFoundError:
                continue
            found = matches(binary, frame)
            previous = current
            checked += 1
            if found:
                if auto:
                    result = auto_sign(found, detected_at=detection_time(), detected_monotonic=time.monotonic())
                    print(json.dumps(result, ensure_ascii=False), flush=True)
                    if result["verified"]:
                        notify("课堂签到成功", result["reason"])
                    else:
                        notify("课堂签到待确认", result["reason"])
                else:
                    print(f"{detection_time()} 已从新截图识别到课堂签到码。考勤结果需在官方页面核对。", flush=True)
                return
        time.sleep(0.25)
    print(f"{detection_time()} 截图窗口结束，已检查 {checked} 张新图，未检出签到码。", flush=True)

def ffmpeg_path(explicit):
    if explicit:
        return explicit
    candidate = shutil.which("ffmpeg")
    if candidate:
        return candidate
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        pass
    bundled = Path(__file__).resolve().parent / ".venv" / "lib"
    for path in sorted(bundled.glob("python*/site-packages/imageio_ffmpeg/binaries/*")):
        if os.access(path, os.X_OK):
            return str(path)
    raise RuntimeError("找不到 ffmpeg，请用 --ffmpeg 指定。")

def detail(video):
    r = subprocess.run([sys.executable, "-B", str(CLASSROOM), "live", "--video", str(video),
                        "--include-urls"], capture_output=True, timeout=75)
    try:
        result = json.loads(r.stdout)
    except ValueError:
        raise RuntimeError("校园助手没有返回直播详情。") from None
    if r.returncode or not result.get("ok"):
        raise RuntimeError(result.get("error") or "校园直播查询失败。")
    return result

def monitor(args, tmp, binary):
    if args.auto_sign:
        try:
            warmed = warm_signer()
            if warmed.get("ok"):
                print(f"签到通道预热完成，耗时 {warmed.get('warmMs', 0)} 毫秒。", flush=True)
            else:
                print(f"签到登录预热未完成：{warmed.get('error', '未知原因')}；识码后仍会重试。", flush=True)
        except Exception as error:
            print(f"签到通道预热未完成（{type(error).__name__}）；识码后仍会重试。", flush=True)
    ffmpeg = ffmpeg_path(args.ffmpeg)
    end = time.monotonic() + args.seconds
    frames = 0
    retries = 0
    verified_histories = _load_verified_histories() if args.auto_sign else set()
    pending_histories = _load_pending_histories() if args.auto_sign else set()
    failed_attempts = {}
    last_attempt_at = {}
    while time.monotonic() < end:
        data = detail(args.video)
        lesson = data["lesson"]
        if not data["available"]:
            start = datetime.fromisoformat(lesson["start"]).replace(tzinfo=ZoneInfo("Asia/Shanghai"))
            finish = datetime.fromisoformat(lesson["end"]).replace(tzinfo=ZoneInfo("Asia/Shanghai"))
            now = datetime.now(start.tzinfo)
            if now >= finish or not lesson["liveEnabled"]:
                print(data["reason"], flush=True)
                return
            print("等待平台开播。", flush=True)
            time.sleep(min(20, max(0, end-time.monotonic())))
            continue
        stream = next((s for s in data["streams"] if s["view"] == args.view), None)
        if not stream:
            raise RuntimeError(f"没有机位 {args.view}，可用机位为 {[s['view'] for s in data['streams']]}。")
        frame = tmp / "current.jpg"
        frame.unlink(missing_ok=True)
        # 仅保留本机私有临时目录内的最新帧；FFmpeg 用原子替换更新。
        proc = subprocess.Popen([ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                                 "-rw_timeout", "10000000", "-i", stream["url"], "-map", "0:v:0",
                                 "-an", "-vf", f"fps={os.environ.get('ATTENDANCE_FRAME_FPS', '8')}", "-q:v", "2", "-f", "image2", "-update", "1",
                                 "-atomic_writing", "1", "-y", str(frame)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        stamp = None
        last_frame = time.monotonic()
        finish = datetime.fromisoformat(lesson["end"]).replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        end = min(end, time.monotonic()+max(0, finish.timestamp()-time.time()))
        print(f"监控 {lesson['name']}，机位 {args.view}。", flush=True)
        try:
            while time.monotonic() < end:
                if frame.exists():
                    try:
                        with frame.open("rb") as f:
                            current = os.fstat(f.fileno()).st_mtime_ns
                            raw = f.read() if current != stamp else None
                    except OSError:
                        raw = None
                    if raw is not None:
                        stamp = current
                        frames += 1
                        last_frame = time.monotonic()
                        try:
                            payload = matches(binary, raw)
                        except Exception as err:
                            print(f"单帧识别异常已跳过：{err}", flush=True)
                            payload = ""
                        if payload:
                            detected_clock = time.monotonic()
                            detected_at = detection_time()
                            if not args.auto_sign:
                                print(f"{detected_at} 识别到课堂签到码，请用微信扫码。", flush=True)
                                if not args.quiet:
                                    notify("课堂签到提醒", "请用微信扫描课堂签到码。")
                                return
                            history = _extract_history_id(payload)
                            if history and (history in verified_histories or history in pending_histories):
                                time.sleep(0.2)
                                continue
                            # 仅对明确未受理的提交有限重试；已受理但未核实时不重复提交。
                            if history:
                                if failed_attempts.get(history, 0) >= 5:
                                    time.sleep(0.2)
                                    continue
                                if time.monotonic() - last_attempt_at.get(history, 0) < 1.0:
                                    time.sleep(0.2)
                                    continue
                                last_attempt_at[history] = time.monotonic()
                            result = auto_sign(payload, detected_at=detected_at, detected_monotonic=detected_clock)
                            print(json.dumps(result, ensure_ascii=False), flush=True)
                            if not args.quiet:
                                notify("课堂签到成功" if result["verified"] else "课堂签到待确认", result["reason"])
                            if result.get("verified"):
                                if history:
                                    verified_histories.add(history)
                                    failed_attempts.pop(history, None)
                                # 继续留在当前直播流中监听同节课可能的后续点名
                            elif history and (result.get("submissionAccepted") or result.get("status") in {"no_new", "query_failed"}):
                                pending_histories.add(history)
                                failed_attempts.pop(history, None)
                            elif history:
                                failed_attempts[history] = failed_attempts.get(history, 0) + 1
                if proc.poll() is not None or time.monotonic()-last_frame > 30:
                    break
                time.sleep(0.1)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        if time.monotonic() < end:
            retries += 1
            if retries > 3:
                raise RuntimeError("直播画面多次中断，本次监控未完成。")
            time.sleep(min(3, max(0, end-time.monotonic())))
    if not frames:
        raise RuntimeError("监控时间内没有读到可检查的画面。")
    print(f"共检查 {frames} 帧，未检出匹配的签到码。", flush=True)

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--image", type=Path)
    mode.add_argument("--watch-image", type=Path, help="课前等待指定路径出现或更新的截图")
    mode.add_argument("--video", type=int)
    parser.add_argument("--view", type=int, default=5)
    parser.add_argument("--seconds", type=int, default=900)
    parser.add_argument("--ffmpeg")
    parser.add_argument("--quiet", action="store_true", help="只输出检测结果，关闭桌面通知")
    parser.add_argument("--auto-sign", action=argparse.BooleanOptionalAction, default=True, help="识别到二维码后自动登录、提交并回读考勤记录；--no-auto-sign 仅提醒")
    args = parser.parse_args()
    if args.seconds < 1 or args.view < 1:
        parser.error("--seconds 和 --view 必须为正整数")
    with tempfile.TemporaryDirectory(prefix="campus-qr-") as directory:
        tmp = Path(directory)
        binary = detector(tmp)
        if args.image:
            found = matches(binary, args.image.read_bytes())
            if found and args.auto_sign:
                result = auto_sign(found, detected_at=detection_time(), detected_monotonic=time.monotonic())
                print(json.dumps(result, ensure_ascii=False), flush=True)
                if not args.quiet:
                    notify("课堂签到成功" if result["verified"] else "课堂签到待确认", result["reason"])
            else:
                print(detection_time(), "识别到课堂签到码。" if found else "未检出匹配的签到码。")
        elif args.watch_image:
            watch_image(args.watch_image, args.seconds, binary, args.auto_sign)
        else:
            monitor(args,tmp,binary)

if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
    try:
        main()
    except (OSError, subprocess.SubprocessError, RuntimeError) as err:
        sys.exit(str(err))
